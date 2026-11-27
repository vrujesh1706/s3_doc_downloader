# S3 Document Downloader — Development Guide

For setup and everyday use, see the [user guide](USERGUIDE_README.md). This file covers implementation and maintenance.

## 1. Stack and files

Python 3.10+; FastAPI/Uvicorn; SQLAlchemy/PyMySQL; boto3; plain HTML, CSS, and JavaScript. There is no frontend build step. The client query requires a database with window-function support, such as MySQL 8+.

| File | Responsibility |
| --- | --- |
| `app/main.py` | HTTP routes, validation, metadata routing, download jobs, and cleanup. |
| `app/config.py` | Load `.env`, validate settings, and build database URLs. |
| `app/database.py` | Cached engines and client database discovery. |
| `app/models.py` | Request models, file types, environments, and date presets. |
| `app/query_service.py` | Client SQL, file labels, result IDs, and document grouping. |
| `app/metadata_service.py` | Metadata filters, date windows, dropdowns, and client aliases. |
| `app/search_cache.py` | Saved search results in memory, so Download needs no second query. |
| `app/download_service.py` | S3 paths, filenames, deduplication, size-based ZIP parts, and Stop. |
| `app/static/index.html` | Page layout and controls. |
| `app/static/app.js` | Search, selection, pagination, progress, and theme behavior. |
| `app/static/styles.css` | Theme tokens, components, and responsive layout. |
| `tests/test_safety.py` | Offline regression checks with mocked database/S3 access. |
| `.env.example` / `requirements.txt` | Configuration template / pinned dependencies. |

## 2. Data flow

**Direct:** browser → selected environment's `CAPC_APIGATEWAY_<client>` database → document paths, saved in memory → selected environment's S3 bucket → ZIP.

**Metadata:** browser → shared `overall_data` table → encounter IDs grouped by client → direct query in each client database → S3 → ZIP. Metadata contains no S3 paths. Production/Staging changes the client database and bucket; commonDb is shared.

Client discovery uses `SHOW DATABASES`, excluding `SYSTEM` and `TEST`. The client query joins account, encounter, document, and processing tables; requires active accounts/encounters; and selects the latest processing records. It orders document rows by account rank, then service date, before applying the row limit. It fetches one row more than the limit, so a cut-off result is reported as `truncated`.

### Saved searches

Each search with results is saved in RAM (`app/search_cache.py`) under a random `search_id`, with its environment and document rows. Download sends that ID and reads the saved rows, so the database is queried only once. An entry is removed when it is `SEARCH_CACHE_TTL_SECONDS` old (counted from the search, not extended by use), or when `MAX_STORED_SEARCHES` is reached and it is the oldest. A search that sends `replaces_search_id` deletes that tab's previous result. A download job holds its own reference to the rows, so a running download is not affected when its saved search is removed. A missing or expired ID returns 410, "Your search expired. Please search again." Saved searches are lost on restart.

At 150-character S3 paths, a full 10,000-row result is roughly 25 MB, so 10 saved searches are about 250 MB. This was estimated from fake rows, not measured on real data.

Direct requests require exactly one nonempty account/encounter list. Values are trimmed and deduplicated. Database values use bound parameters. Results group by an ID derived from account number, encounter ID, client ID, facility ID, and service date; this is not a global encounter-ID key.

### Metadata behavior

- `MONTH_WINDOW = 3` limits the indexed `month` field to the current month and previous two months. Direct lookup has no explicit date-window filter.
- Date filters use `last_coding_date`. Custom dates must be a pair; the upper SQL bound is midnight after the final day. Presets use the server's local date.
- Different filter fields use AND; multiple values within a list use IN. Document types match either `enc_doc_code` or `enc_doc_type`.
- Metadata results have no `ORDER BY`. `metadata_truncated` is true when the metadata row count reaches the cap. `MAX_SEARCH_ROWS` is also a total across the client queries: each client gets the remaining budget, and querying stops once it is used up (`truncated`).
- Client dropdown values come from recent `overall_data` rows. Facilities come from the client's lowercase rollup table, filtered on `coding_date`; missing rollup tables fall back to `client_facility_info`.
- Rollup table names must exist in the `SHOW TABLES` cache before interpolation. Dropdown/table caches last for the process lifetime; restart to refresh them.
- commonDb is contacted lazily. Connection failures return 503, so direct lookup can still work. Empty metadata searches may report the latest coding date for the non-date filters.

Client aliases in `CLIENT_CODE_ALIASES` are merged before querying webdb:

| Metadata code | Webdb client |
| --- | --- |
| `CHS_ED`, `CHS_HOSPITAL` | `CHS` |
| `PH_ANESTHESIA` | `PH` |

Missing client databases appear in `clients_skipped`. Add new service-line mappings in `app/metadata_service.py`.

## 3. Configuration and running

Use [`.env.example`](.env.example) as the full setting reference. `.env` loads automatically; existing process environment values take precedence. Both `PROD_*` and `STAGING_*` require database user, password, host, and bucket. `COMMON_DB_USER`, `COMMON_DB_HOST`, and `COMMON_DB_NAME` are required; set `COMMON_DB_PASSWORD` as needed by the server.

Client database ports default to 3306 and TLS defaults to enabled. The commonDb engine does not apply the client TLS setting. Credentials use SQLAlchemy `URL.create`, so special characters are handled without manual URL escaping.

S3 uses boto3's credential chain. For an AWS profile or role, remove placeholder access keys from `.env`; temporary credentials also need `AWS_SESSION_TOKEN`. The identity needs read access to the selected bucket's objects. Database access needs the SELECT and discovery operations used above.

| Setting | Default | Effect |
| --- | --- | --- |
| `MAX_SEARCH_ROWS` | `10000` | Document rows per search, in total across clients; also caps the metadata query. |
| `MAX_STORED_SEARCHES` | `10` | Search results kept in RAM for Download; the oldest is removed when full. |
| `SEARCH_CACHE_TTL_SECONDS` | `600` | How long after a search it can still be downloaded. |
| `MAX_DOWNLOAD_BYTES` | `1073741824` | Source data per ZIP (1 GiB), before compression. Further files go into the next part. A single larger file is skipped. There is no file-count limit. |
| `MAX_DOWNLOAD_JOBS` | `5` | Outstanding jobs, including completed ZIPs awaiting retrieval. |
| `DOWNLOAD_JOB_TTL_SECONDS` | `600` | Completed/failed job retention; expiry sweeps run every minute. |
| `DOWNLOAD_CONCURRENCY` | `8` | S3 files fetched in parallel per job. |

All numeric settings must be positive. Restart the app after changing them. Run from the project root because static paths are relative. After activating the virtual environment:

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Use reload only for development: restarting loses jobs. Run **one worker** because job state is in memory. For shared operation, omit reload and follow the user guide's shared-access instructions. The app has no built-in authentication.

Temporary storage uses the system temp directory (`TMPDIR` can override it). Only one finished ZIP per job is kept; allow roughly twice the byte limit per outstanding job, plus ZIP overhead. Server files are streamed; the browser still collects the final ZIP as a Blob before saving it.

## 4. API

Open [Swagger UI](http://localhost:8000/docs) on a running local server for request schemas and interactive calls. Schema JSON is at `/openapi.json`.

| Method | Route | Purpose |
| --- | --- | --- |
| GET | `/api/clients?environment=production` | Clients in the chosen environment. |
| GET | `/api/file-types` | Supported output keys and labels. |
| GET | `/api/metadata/clients` | Recent metadata client codes. |
| GET | `/api/metadata/facilities?client_code=CODE` | Facility values and labels. |
| POST | `/api/search` | Direct search. |
| POST | `/api/metadata/search` | Metadata search. |
| POST | `/api/download/start` | Start a download from a saved search (either tab). |
| POST | `/api/download/stop/{job_id}` | Stop a running download and send what is ready. |
| GET | `/api/download/progress/{job_id}` | Job status, counts, and errors. |
| GET | `/api/download/file/{job_id}` | Retrieve the completed ZIP. |

Direct requests contain `environment`, `client`, one of `account_numbers` / `encounter_ids`, and nonempty `selected_files`. Metadata requests contain `environment`, `filters`, and nonempty `selected_files`.

Metadata API filters also accept account numbers, encounter IDs, document types, and multiple client/facility codes. The browser exposes single client/facility choices and dates. Empty API lists mean unrestricted; at least one real filter is required. The browser's explicit client/facility selection requirement is a UI rule.

Search requests may include `replaces_search_id`. Search responses include `search_id` (null when nothing matched), `count`, `document_count`, grouped `rows`, `truncated`, and `limit`. Metadata adds match counts, matched/skipped clients, queried webdb clients, `metadata_truncated`, and sometimes `latest_coding_date`.

Download requests contain `search_id`, `result_ids` (search row IDs), nonempty `selected_files`, and `folder_structure` (`single_folder` or `facility_wise`). The environment is the one the search ran in. An empty API `result_ids` list downloads all saved rows; the browser requires a selection. Download does not query the database; it uses the saved search. Poll the returned job ID. On `part_ready`, fetch the ZIP and keep polling (`part` numbers it; the next one is built after delivery). On `done`, fetch the last ZIP; on `error`, stop. Successful full delivery of the last ZIP removes the job; interrupted transfers remain retryable until expiry. Polling an errored job removes it.

**Stop:** `POST /api/download/stop/{job_id}` sets `stop_requested` on a running job. The files being fetched are finished, nothing more is fetched, and the current ZIP is closed as the last part (status `done`) with `NOT_DOWNLOADED.txt` at its root, listing each missing file's ZIP path, column, and S3 key. If the job is waiting for a part to be collected, that part is delivered first and a final ZIP with the list follows. If no file had been downloaded, the status becomes `stopped` with no ZIP, and the next progress poll removes the job.

## 5. File handling

- `filePath` means Original document (`document_mst.path`); `orignal_path` means PDF document. Keep the existing spelling in API/schema fields.
- Document paths receive `ezcapc/` if missing. Stored S3 URI/bucket prefixes are stripped; retrieval always uses the configured environment bucket.
- Original filenames use account, encounter, facility code, worktype, and document ID, ending in `.txt`. Bytes are unchanged. Unsafe name characters become underscores; missing fields use `unknown_<field>`.
- Facility folders use the third segment of the stored original path, falling back to facility ID. See the user guide for ZIP layouts.
- Deduplication uses encounter folder plus normalized S3 key. Original-only flat downloads preserve copies belonging to different encounter folders. Filename collisions get numeric suffixes.
- `DOWNLOAD_CONCURRENCY` S3 fetches (default 8) run in parallel, streaming in 1 MiB chunks. One thread writes the ZIP; only a batch of objects is staged at a time.
- Fetch failures produce `FAILED_*.txt` notes and logs. If no files succeed, the job fails and its archive is removed.
- Temporary files are cleaned after failure, expiry, or full delivery. Active transfers are protected from expiry; partial/range requests do not consume the archive.

## 6. UI and design

The page uses a neutral light/dark palette, with red for errors. Colors live in CSS variables; update both dark-theme blocks when changing the palette. The theme follows system preference until the user chooses one, then saves that choice in `localStorage`.

Client/facility comboboxes match code prefixes and label-word prefixes. Hidden selects store values, with a `MutationObserver` syncing options and disabled state. Keep keyboard selection and focus behavior when editing these controls.

Selections live in a JavaScript `Set` across pages; new results start fully selected. Progress polls every 250 ms. Responsive styles and reduced-motion rules live in `styles.css`. Bump the `?v=` values in `index.html` after changing JS/CSS so browsers refresh cached assets.

## 7. Validation

From the project root, with the virtual environment active:

```bash
python -m unittest discover -s tests -v
```

Tests block network connections and mock databases/S3. They cover direct-filter validation, environment routing, streaming, names, deduplication, download limits, expiry, and transfer cleanup. They do not validate live credentials, database schemas, bucket contents, or browser interactions.

For a UI change, manually check both search tabs, dropdown keyboard use, paging/selection, ZIP layouts, and light/dark themes with team-approved test data. Keep usage changes in the user guide and implementation changes here.
