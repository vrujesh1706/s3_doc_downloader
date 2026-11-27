from __future__ import annotations

import logging
import posixpath
import re
import tempfile
import uuid
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

import boto3

from .config import get_settings
from .models import FolderStructure
from .query_service import selected_file_columns

logger = logging.getLogger(__name__)

# The number of S3 objects fetched in parallel is DOWNLOAD_CONCURRENCY in .env.
# The network is the bottleneck, so fetching in parallel is much faster than
# one-at-a-time; the ZIP itself is still written from a single thread (zipfile
# isn't thread-safe).

NOT_DOWNLOADED_NAME = "NOT_DOWNLOADED.txt"


@dataclass(frozen=True)
class ZipResult:
    path: Path
    directory: tempfile.TemporaryDirectory
    file_count: int
    skipped_count: int

    def cleanup(self) -> None:
        self.directory.cleanup()


@dataclass(frozen=True)
class ZipProgress:
    encounters_done: int
    encounters_total: int
    files_done: int
    files_total: int
    file_count: int
    skipped_count: int


def is_blank(value: Any) -> bool:
    if value is None:
        return True
    text = str(value).strip()
    return text == "" or text.lower() in {"nan", "none", "null"}


_S3_URI = re.compile(r"^s3://[^/]+/")


def clean_s3_key(value: Any, bucket: str) -> str:
    """Normalise a stored path into a plain S3 key.

    Values are normally bare keys, but a few are stored as a full `s3://bucket/…`
    URI or with the bucket name in front; strip whichever wrapper is present so
    that the prefixing below sees the real key.
    """
    key = _S3_URI.sub("", str(value).strip())
    for prefix in (f"{bucket}/", "ezdi-production-bucket/", "ezdi-staging-bucket/"):
        if key.startswith(prefix):
            key = key[len(prefix) :]
            break
    return key.lstrip("/")


# `document_mst.path` and `document_mst.orignal_path` are stored *relative to*
# the `ezcapc/` root, while every processing column (`*_s3_path`) already carries
# it. So the two document paths must be prefixed or the object is simply not
# there -- this is the `'ezcapc/' + orignal_path` the download notebooks do by
# hand before fetching. Rows that already include the prefix are left alone.
EZCAPC_PREFIX = "ezcapc/"
DOCUMENT_PATH_COLUMNS = {"filePath", "orignal_path"}


def s3_key(column: str, value: Any, bucket: str) -> str:
    key = clean_s3_key(value, bucket)
    if column in DOCUMENT_PATH_COLUMNS and key and not key.startswith(EZCAPC_PREFIX):
        return f"{EZCAPC_PREFIX}{key}"
    return key


def safe_part(value: Any, fallback: str) -> str:
    if is_blank(value):
        return fallback
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value).strip())
    text = text.strip("._-")
    return text or fallback


def facility_folder(row: dict[str, Any]) -> str:
    file_path = str(row.get("filePath") or "")
    parts = file_path.split("/")
    if len(parts) > 2 and parts[2]:
        return safe_part(parts[2], "unknown_facility")
    return safe_part(row.get("facility_id"), "unknown_facility")


def output_folder(row: dict[str, Any], folder_structure: FolderStructure) -> str:
    account_number = safe_part(row.get("account_number"), "unknown_account")
    encounter_id = safe_part(row.get("encounter_id"), "unknown_encounter")
    account_folder = f"{encounter_id}_{account_number}"
    if folder_structure == "single_folder":
        return account_folder
    return f"{facility_folder(row)}/{account_folder}"


def unique_zip_name(zip_name: str, used_names: set[str]) -> str:
    if zip_name not in used_names:
        used_names.add(zip_name)
        return zip_name

    folder, _, filename = zip_name.rpartition("/")
    stem, dot, suffix = filename.rpartition(".")
    if not dot:
        stem = filename
        suffix = ""

    counter = 2
    while True:
        new_filename = f"{stem}_{counter}.{suffix}" if suffix else f"{stem}_{counter}"
        candidate = f"{folder}/{new_filename}" if folder else new_filename
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate
        counter += 1


@dataclass(frozen=True)
class DownloadItem:
    encounter: str
    folder: str
    key: str
    column: str
    filename: str


def download_filename(row: dict[str, Any], column: str, key: str) -> str:
    if column == "filePath":
        fields = ("account_number", "encounter_id", "facility_code", "worktype", "document_id")
        return "_".join(safe_part(row.get(field), f"unknown_{field}") for field in fields) + ".txt"
    return posixpath.basename(key) or f"{column}.dat"


def collect_download_items(
    rows: list[dict[str, Any]],
    file_columns: list[str],
    bucket: str,
    folder_structure: FolderStructure,
) -> list[DownloadItem]:
    """Flatten rows into the distinct files that will land in the ZIP.

    Encounter-level columns (e.g. the *_request/_result JSONs) repeat the same S3
    path on every document row of a multi-document encounter, so we dedup per
    folder: the ZIP keeps every unique per-document file but only one copy of each
    shared encounter-level file. This is also what makes the totals known up front,
    so download progress can be reported per encounter (with files as the smooth
    underlying measure).
    """
    seen_keys: set[tuple[str, str]] = set()
    items: list[DownloadItem] = []
    originals_only = folder_structure == "single_folder" and set(file_columns) == {"filePath"}
    for row in rows:
        encounter = str(row.get("id") or row.get("encounter_id") or "")
        encounter_folder = output_folder(row, folder_structure)
        folder = "files" if originals_only else encounter_folder
        for column in file_columns:
            if is_blank(row.get(column)):
                continue
            key = s3_key(column, row[column], bucket)
            # Keep each encounter's files even when all encounters share a folder.
            dedup_id = (encounter_folder, key)
            if dedup_id in seen_keys:
                continue
            seen_keys.add(dedup_id)
            items.append(
                DownloadItem(encounter=encounter, folder=folder, key=key, column=column,
                             filename=download_filename(row, column, key))
            )
    return items


def download_totals(
    rows: list[dict[str, Any]],
    selected_files: list[str],
    folder_structure: FolderStructure = "single_folder",
    environment: str = "production",
) -> tuple[int, int]:
    """Return (encounters_total, files_total) for the pending download."""
    settings = get_settings()
    env = settings.environment(environment)
    file_columns = selected_file_columns(selected_files)
    items = collect_download_items(rows, file_columns, env.s3_bucket, folder_structure)
    encounters = len({item.encounter for item in items})
    return encounters, len(items)


CHUNK_SIZE = 1024 * 1024


def _fetch_object(
    s3: Any, bucket: str, item: DownloadItem, zip_name: str, original_name: str,
    directory: str, max_bytes: int,
) -> tuple[DownloadItem, str, str, Path | None, int, str | None]:
    """Stream to disk in fixed-size chunks; never retain full objects in RAM."""
    path = Path(directory) / uuid.uuid4().hex
    body = None
    size = 0
    try:
        body = s3.get_object(Bucket=bucket, Key=item.key)["Body"]
        with path.open("wb") as output:
            while chunk := body.read(CHUNK_SIZE):
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("File is larger than MAX_DOWNLOAD_BYTES.")
                output.write(chunk)
        return item, zip_name, original_name, path, size, None
    except Exception as exc:  # per-file failures still produce a note in the ZIP
        path.unlink(missing_ok=True)
        logger.warning("S3 fetch failed (%s) s3://%s/%s: %s", item.column, bucket, item.key, exc)
        return item, zip_name, original_name, None, 0, str(exc)
    finally:
        if body is not None:
            body.close()


class _Part:
    """One ZIP being written, in its own temporary directory."""

    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="s3-download-")
        self.path = Path(self.directory.name) / "documents.zip"
        self.archive = zipfile.ZipFile(self.path, mode="w", compression=zipfile.ZIP_DEFLATED)
        self.bytes = 0
        self.file_count = 0
        self.skipped_count = 0

    def finish(self) -> ZipResult:
        self.archive.close()
        return ZipResult(self.path, self.directory, self.file_count, self.skipped_count)

    def discard(self) -> None:
        self.archive.close()
        self.directory.cleanup()


def iter_zip_parts(
    rows: list[dict[str, Any]],
    selected_files: list[str],
    folder_structure: FolderStructure = "single_folder",
    environment: str = "production",
    progress_callback: Callable[[ZipProgress], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Iterator[tuple[ZipResult, bool]]:
    """Yield (zip, is_last) until every planned file has been attempted.

    Parts are split by size only: each ZIP holds at most MAX_DOWNLOAD_BYTES of
    source data (before compression), and a file is never split across parts.
    The next part is not built until the caller asks for it, and the caller
    owns (and must clean up) every ZIP it receives.

    When `should_stop` returns true, the files already being fetched are
    finished, nothing further is fetched, and the current ZIP is closed as the
    last one with NOT_DOWNLOADED.txt listing every file left out.
    """
    settings = get_settings()
    env = settings.environment(environment)
    bucket = env.s3_bucket
    concurrency = settings.download_concurrency
    file_columns = selected_file_columns(selected_files)

    items = collect_download_items(rows, file_columns, bucket, folder_structure)
    files_total = len(items)
    encounters_total = len({item.encounter for item in items})

    # Reserve every ZIP entry name up front, in stable item order, so that
    # parallel (out-of-order) completion still produces deterministic names.
    used_names: set[str] = set()
    plan: list[tuple[DownloadItem, str, str]] = []
    for item in items:
        original_name = item.filename
        zip_name = unique_zip_name(f"{item.folder}/{original_name}", used_names)
        plan.append((item, zip_name, original_name))

    file_count = 0
    skipped_count = 0
    files_done = 0
    encounters_done = 0
    encounters_remaining: Counter[str] = Counter(item.encounter for item in items)

    def report() -> None:
        if progress_callback is not None:
            progress_callback(
                ZipProgress(
                    encounters_done=encounters_done,
                    encounters_total=encounters_total,
                    files_done=files_done,
                    files_total=files_total,
                    file_count=file_count,
                    skipped_count=skipped_count,
                )
            )

    staging = tempfile.TemporaryDirectory(prefix="s3-staging-")
    part: _Part | None = None
    s3 = None
    try:
        s3 = boto3.client("s3")
        report()
        part = _Part()
        stopped_at: int | None = None
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            # At most one batch of objects is staged on disk at a time.
            for offset in range(0, len(plan), concurrency):
                if should_stop is not None and should_stop():
                    stopped_at = offset
                    break
                futures = [
                    executor.submit(
                        _fetch_object, s3, bucket, item, zip_name, original_name,
                        staging.name, settings.max_download_bytes,
                    )
                    for item, zip_name, original_name in plan[offset:offset + concurrency]
                ]
                for future in as_completed(futures):
                    item, zip_name, original_name, path, size, error = future.result()
                    if part.bytes and part.bytes + size > settings.max_download_bytes:
                        result, part = part.finish(), None
                        yield result, False
                        part = _Part()
                    if error is None and path is not None:
                        part.archive.write(path, zip_name)
                        path.unlink()
                        part.bytes += size
                        part.file_count += 1
                        file_count += 1
                    else:
                        part.skipped_count += 1
                        skipped_count += 1
                        failed_name = unique_zip_name(
                            f"{item.folder}/FAILED_{original_name}.txt", used_names
                        )
                        part.archive.writestr(failed_name, f"{item.column}\n{item.key}\n{error}\n")
                    files_done += 1
                    encounters_remaining[item.encounter] -= 1
                    if encounters_remaining[item.encounter] == 0:
                        encounters_done += 1
                    report()

        if stopped_at is not None:
            remaining = plan[stopped_at:]
            lines = [f"{len(remaining)} file(s) were not downloaded because the download was stopped.", ""]
            lines += [f"{zip_name}\t{item.column}\t{item.key}" for item, zip_name, _ in remaining]
            part.archive.writestr(
                unique_zip_name(NOT_DOWNLOADED_NAME, used_names), "\n".join(lines) + "\n"
            )
        result, part = part.finish(), None
        yield result, True
    finally:
        if part is not None:
            part.discard()
        staging.cleanup()
        if s3 is not None:
            s3.close()
