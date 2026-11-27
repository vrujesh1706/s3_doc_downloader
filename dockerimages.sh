#!/usr/bin/env bash
# Build and export the S3 Document Downloader Docker image.
# Usage: bash build-share-image.sh [amd64|arm64]

set -Eeuo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
architecture="${1:-amd64}"

case "$architecture" in
    amd64|arm64) ;;
    *)
        echo "Usage: bash build-share-image.sh [amd64|arm64]" >&2
        exit 1
        ;;
esac

image_tag="s3-doc-downloader:local-${architecture}"
output_dir="$project_dir/dist"
archive="$output_dir/s3-doc-downloader-${architecture}.tar.gz"
build_dir=""
temporary_archive=""

log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

cleanup() {
    [[ -z "$build_dir" ]] || rm -rf -- "$build_dir"
    [[ -z "$temporary_archive" ]] || rm -f -- "$temporary_archive"
}
trap cleanup EXIT

fail() {
    log "ERROR: $*"
    exit 1
}

# --------------------------------------------------
# 1. Validate prerequisites
# --------------------------------------------------

# command -v docker >/dev/null 2>&1 ||
#     fail "Docker is not installed."

# command -v python3 >/dev/null 2>&1 ||
#     fail "python3 is required to prepare the build context."

# command -v git >/dev/null 2>&1 ||
#     fail "Git is required to collect tracked application files."

# git -C "$project_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1 ||
#     fail "Project directory is not inside a Git repository."

# [[ -f "$project_dir/requirements.txt" ]] ||
#     fail "requirements.txt not found in $project_dir."

# docker info >/dev/null 2>&1 ||
#     fail "Docker is not running or your user cannot access it."

# log "Docker is available."
# log "Target architecture: linux/$architecture"
# log "Image tag: $image_tag"

# --------------------------------------------------
# 2. Prepare a clean build context
# --------------------------------------------------

build_dir="$(mktemp -d)"

log "Collecting tracked application source files."

python3 - "$project_dir" "$build_dir" <<'PY'
from pathlib import Path
import shutil
import subprocess
import sys

project, destination = map(Path, sys.argv[1:])

result = subprocess.run(
    ["git", "-C", str(project), "ls-files", "-z", "--", "app"],
    check=True,
    stdout=subprocess.PIPE,
)

names = result.stdout.decode().split("\0")
copied = 0

for name in names:
    if not name:
        continue

    source = project / name

    if source.is_symlink():
        raise SystemExit(f"Refusing to package symlink: {name}")

    if not source.is_file():
        continue

    if source.suffix not in {".py", ".html", ".css", ".js"}:
        continue

    target = destination / name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    copied += 1

if copied == 0:
    raise SystemExit(
        "No tracked Python/HTML/CSS/JS files found under app/. "
        "Check that the files are committed or tracked by Git."
    )

shutil.copyfile(
    project / "requirements.txt",
    destination / "requirements.txt",
)

print(f"Copied {copied} application source files.")
PY

# --------------------------------------------------
# 3. Create Dockerfile
# --------------------------------------------------

cat > "$build_dir/Dockerfile" <<'DOCKERFILE'
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./

# Optional package index for restricted networks or internal mirrors.
ARG PIP_INDEX_URL

RUN set -eu; \
    if [ -n "${PIP_INDEX_URL:-}" ]; then \
        python -m pip install --no-cache-dir \
            --index-url "$PIP_INDEX_URL" -r requirements.txt; \
    else \
        python -m pip install --no-cache-dir -r requirements.txt; \
    fi; \
    groupadd --gid 10001 app; \
    useradd --uid 10001 --gid app --create-home app

COPY app/ ./app/

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s \
    --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/file-types', timeout=3).close()"]

CMD ["python", "-m", "uvicorn", "app.main:app", \
     "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
DOCKERFILE

# --------------------------------------------------
# 4. Configure optional network settings
# --------------------------------------------------

build_args=()

# Forward proxy settings if they are configured in your shell.
# Docker recognizes these proxy build arguments.
for variable in HTTP_PROXY HTTPS_PROXY FTP_PROXY ALL_PROXY NO_PROXY \
                http_proxy https_proxy ftp_proxy all_proxy no_proxy; do
    if [[ -n "${!variable:-}" ]]; then
        build_args+=(--build-arg "$variable=${!variable}")
    fi
done

# Use an internal or alternate PyPI index if configured.
if [[ -n "${PIP_INDEX_URL:-}" ]]; then
    build_args+=(--build-arg "PIP_INDEX_URL=${PIP_INDEX_URL}")
fi

# --------------------------------------------------
# 5. Build using the host network on Linux
# --------------------------------------------------

log "Building image with host networking for build steps."
log "This can help when Docker bridge DNS is the problem."

if ! docker build \
    --network=host \
    --platform "linux/$architecture" \
    --tag "$image_tag" \
    "${build_args[@]}" \
    "$build_dir"; then
    fail "Docker build failed. Check DNS, proxy settings, and package access."
fi

log "Docker image built successfully."

# --------------------------------------------------
# 6. Verify application imports and expected routes
# --------------------------------------------------

log "Running application smoke test."

if ! docker run --rm \
    --platform "linux/$architecture" \
    --entrypoint python \
    "$image_tag" \
    -c 'from app.main import file_types, index; assert len(file_types()) == 9, f"Unexpected file types: {len(file_types())}"; assert "S3 Document Downloader" in index(); print("Image smoke check passed")'; then
    fail "Smoke test failed. Check app imports and application configuration."
fi

# --------------------------------------------------
# 7. Export image as a compressed archive
# --------------------------------------------------

mkdir -p -- "$output_dir"

temporary_archive="$(mktemp "$output_dir/.s3-doc-image.XXXXXX")"

log "Exporting image to a compressed archive."

if ! docker image save "$image_tag" | gzip -c > "$temporary_archive"; then
    fail "Failed to export Docker image."
fi

mv -- "$temporary_archive" "$archive"
temporary_archive=""

log "Image archive created successfully."
printf '\nImage:   %s\n' "$image_tag"
printf 'Archive: %s\n\n' "$archive"

cat <<EOF
On the receiving laptop:

1. Copy the archive and prepare a separate .env file.

2. Load the image:
   docker load -i $(basename "$archive")

3. Start the container:
   docker run -d \\
     --name s3-doc-downloader \\
     --restart unless-stopped \\
     -p 127.0.0.1:8000:8000 \\
     --env-file .env \\
     $image_tag

4. Open:
   http://localhost:8000

The receiving laptop does not need to rebuild the image or
install Python packages. Runtime access to company S3,
database, VPN, and other required services may still be needed.
EOF

log "Build and export completed."