# S3 Document Downloader — User Guide

Use this app to find encounter documents and save selected files from S3 as a ZIP. No coding knowledge is needed to use the browser page.

[Setup](#1-setup-once) · [Run and access](#2-run-and-access) · [Search](#3-search) · [Search rules](#4-search-rules) · [Download](#5-download) · [Help](#6-common-problems)

**Already have a shared app URL?** Open it and go straight to [Search](#3-search). You do not need Python or a local `.env` file.

## 1. Setup once

You need the project folder, Python 3.10 or newer, and network access to the company databases and S3. Get the database/AWS settings from the project owner; connect to the company VPN if required.

Open a terminal inside the `s3_doc_downloader` folder. Use the commands for your system.

**Linux / macOS**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Copy `.env.example` only for a new setup; keep your existing `.env` if you already have one. Open `.env` in a text editor and replace the sample values:

| Settings | What to enter |
| --- | --- |
| `PROD_*` | Production database connection and S3 bucket. |
| `STAGING_*` | Staging database connection and S3 bucket. |
| `COMMON_DB_*` | Shared metadata database connection. |
| `AWS_*` | AWS credentials and region supplied by your team. |
| Optional limits | Keep the defaults unless the project owner asks you to change them. |

Fill in both environments and the shared database settings, even if you plan to use only direct lookup. Keep credentials private; do not commit or share your `.env` in the project handoff.

## 2. Run and access

Run from the project folder each time.

**Linux / macOS**

```bash
source .venv/bin/activate
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```


Open **[http://localhost:8000](http://localhost:8000)** in your browser. Keep the terminal running; press **Ctrl+C** to stop. The app loads `.env` automatically; restart after changing settings.

**Shared access:** the person hosting the app uses `--host 0.0.0.0` instead. Colleagues open `http://SERVER_IP:8000` using that computer's IP address, on the same reachable network/VPN. The host must allow port 8000 through its firewall. The app has no login, so shared access should stay on the team's private network.

## 3. Search

First choose **Production** or **Staging**, then use one of these tabs:

| Tab | Steps |
| --- | --- |
| **Direct client lookup** | Choose a client. Paste account numbers **or** encounter IDs into one box. Separate values with commas, spaces, or new lines. |
| **Find by metadata** | Choose a client, then a facility or **All facilities**. Optionally choose a coding date range or enter both **From** and **To**. |

Select at least one **File output**, then click **Search**. Available outputs: Original document, PDF document, PCS XML result, CDP XML result, E/M request/result, CPT request/result, and CMCS result.

Type the start of a client code or a word in a facility label to narrow its dropdown, then click an option or press Enter to select it.

## 4. Search rules

| Rule | What it means |
| --- | --- |
| Use one direct lookup box | Account numbers allow letters, digits, and hyphens; encounter IDs allow digits only. Other characters are removed. Clear the filled box to enable the other. |
| Metadata filters narrow together | A client, facility, and date range must all match. |
| Choose client and facility explicitly | Use **All clients** / **All facilities** when needed. **All clients** selects **All facilities** automatically and requires a date filter. |
| Custom dates come first | Fill both **From** and **To**. They include both days and replace the preset. Clear both to use the preset again. |
| Dates mean coding dates | They refer to when an encounter was last coded. **Service date** in the results is a different date. Last 7/30 days includes today; last week means the previous Monday–Sunday. |
| Metadata has a limited window | Searches cover the current calendar month and previous two months, even with **Any date**. |
| Large searches may be incomplete | A search returns at most 10,000 documents by default (`MAX_SEARCH_ROWS`), in total across clients, and the page warns when it is cut off. The last encounter shown may be missing some documents. Narrow the filters or split direct ID lists into smaller batches. |
| "Your search expired. Please search again." | Results can be downloaded for 10 minutes after a search (`SEARCH_CACHE_TTL_SECONDS`). Only the 10 most recent searches from all users are kept (`MAX_STORED_SEARCHES`), so a busy period can remove yours sooner. A restart also clears them. Search again. |

## 5. Download

1. Review the results. **Multi-doc** shows encounters with several documents; **Files to download** lists the selected outputs found in the database.
2. Uncheck anything you do not need. **All results start selected**, including other pages. The table's top checkbox selects or clears every page; your selection stays when paging.
3. Choose the folder structure below, then click **Download ZIP**. Keep the page open until it finishes.
4. Save `s3_document_downloads.zip` and check the final downloaded/skipped counts. Your browser controls the save location.

| Folder structure | Inside the ZIP |
| --- | --- |
| **One folder** + only **Original document** | All originals together in `files/`. |
| **One folder** + any other output selection | A folder per encounter: `encounter_account/`. |
| **Facility wise** | `facility/encounter_account/`. |

Original documents are named `account_encounter_facility_worktype_documentID.txt`; their contents are unchanged. Other outputs keep their S3 filenames. Duplicate paths within an encounter folder are included once; name clashes get numbered suffixes.

Download uses the results of your last search, without querying the database again, so run **Search** again after changing filters. Download within 10 minutes of searching. Each ZIP holds up to 1 GiB of documents, measured before compression; there is no file-count limit. Larger downloads arrive as several ZIPs (`s3_document_downloads_part1.zip`, `_part2.zip`, …); allow multiple downloads if your browser asks, and keep the page open until the status says **Done**. A single file larger than the size limit is skipped.

**Stop** appears while a download runs. It finishes the files in progress, then saves what is ready as the last ZIP, with `NOT_DOWNLOADED.txt` listing what was left out, and frees the download slot. Parts already saved stay on your computer. There is no resume: downloading again starts from the beginning. Closing the page is not the same as Stop; the slot stays busy until the job times out.

## 6. Common problems

| Problem | What to do |
| --- | --- |
| Page will not open | Check the terminal is running and the URL/port is correct. For a shared URL, check VPN/network access with the host. |
| Missing settings or database connection error | Check `.env`, credentials, and VPN; restart the app. Ask the project owner if access is still denied. |
| Metadata unavailable | Use **Direct client lookup** with known IDs. Click the metadata tab again to retry later. |
| No results | Check environment, client, IDs, and dates. If shown, use the latest available coding date to adjust your range. |
| Client skipped | That client has no matching database in the selected environment. Check with the project owner. |
| Files skipped or unavailable | Check the `FAILED_*.txt` notes in the ZIPs. If every file fails, the app shows an error instead of a ZIP. |
| Download capacity full | Wait for other downloads to finish. Default capacity is five outstanding jobs (`MAX_DOWNLOAD_JOBS`); unclaimed ZIPs expire after 10 minutes (`DOWNLOAD_JOB_TTL_SECONDS`). |
| Unknown or expired job | Start the download again. Server restarts also clear pending jobs. |
| Port 8000 already in use | Run with `--port 8001` and open `http://localhost:8001`. |

For code or configuration changes, see the [development guide](DEVELOPMENT.md).
