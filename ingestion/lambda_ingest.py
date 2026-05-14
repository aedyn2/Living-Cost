"""
Lambda: ONS Ingestion

Triggered monthly by EventBridge. Downloads each registered ONS dataset and
uploads the raw file to S3 unchanged, alongside a JSON metadata sidecar.

S3 layout:
    raw/{dataset_id}/{year}/{month:02d}/{filename}          ← raw data file
    raw/{dataset_id}/{year}/{month:02d}/{filename}.meta.json ← download metadata

Keeping raw files unmodified is intentional — if a transformer bug corrupts data
we can always re-process from the original source stored here.

Environment variables (set in Terraform / Lambda config):
    RAW_BUCKET   — S3 bucket name for raw storage (required)
    HTTP_TIMEOUT — seconds before an ONS download times out (default: 60)
"""

import json
import logging
import os
import time
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import boto3
import requests
from ons_sources import SOURCES, ONSDataset

# ---------------------------------------------------------------------------
# Structured JSON logging — CloudWatch Insights can query these fields
# ---------------------------------------------------------------------------
logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _log(level: str, msg: str, **kwargs: Any) -> None:
    record = {"level": level, "message": msg, "timestamp": datetime.now(UTC).isoformat(), **kwargs}
    # default=str so we never crash the Lambda over a value we forgot to coerce
    # (e.g. a datetime, a Decimal, or a stray bytes object). Logging is auxiliary —
    # it must never take down the actual ingestion run.
    getattr(logger, level)(json.dumps(record, default=str))


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------

def _discover_download_url(dataset: ONSDataset, timeout: int) -> str:
    """
    Scrape the ONS landing page to find the current data file download URL.

    Used for datasets where ONS publishes under dated sub-paths (e.g. HPI),
    making a stable /current/ URL impossible. We fetch the landing page HTML
    and return the first link that looks like an ONS file download.

    Raises ValueError if no suitable link is found.
    """
    import re as _re

    _log("info", "Discovering download URL from landing page",
         dataset_id=dataset.id, landing_page=dataset.landing_page_url)

    response = requests.get(dataset.landing_page_url, timeout=timeout)
    response.raise_for_status()

    html = response.text
    # ONS file download links follow the pattern /file?uri=/.../.xlsx or .csv
    pattern = _re.compile(r'href="(/file\?uri=[^"]+\.(?:xlsx|csv))"', _re.IGNORECASE)
    matches = pattern.findall(html)

    if not matches:
        raise ValueError(
            f"Could not find a download link on the ONS landing page for '{dataset.id}'. "
            f"Check {dataset.landing_page_url} manually and update ons_sources.py."
        )

    # First match is the most recent release (ONS lists newest first)
    relative = matches[0]
    url = f"https://www.ons.gov.uk{relative}"
    _log("info", "Discovered download URL", dataset_id=dataset.id, url=url)
    return url


def download_dataset(dataset: ONSDataset, timeout: int) -> tuple[bytes, dict]:
    """
    Fetch a single ONS dataset URL.

    Three modes, tried in order:
      1. series_ids set → download each CDID individually via the ONS generator
         and merge into a single mm23-style CSV (see _download_multi_series).
      2. landing_page_url set → scrape the page to find the current file URL.
      3. url set → fetch directly.

    Returns (file_bytes, http_metadata).
    Raises requests.HTTPError on non-2xx status.
    """
    if dataset.series_ids:
        return _download_multi_series(dataset, timeout)

    url = _discover_download_url(dataset, timeout) if dataset.landing_page_url else dataset.url

    _log("info", "Downloading dataset", dataset_id=dataset.id, url=url)

    start = time.monotonic()
    response = requests.get(url, timeout=timeout, stream=True)
    response.raise_for_status()

    content = response.content
    elapsed = round(time.monotonic() - start, 2)

    # ONS occasionally returns an HTML "service unavailable" page with a 200 status.
    content_type = response.headers.get("Content-Type", "")
    if "text/html" in content_type or content[:5] == b"<html":
        raise ValueError(
            f"ONS returned an HTML page instead of a data file for '{dataset.id}'. "
            "The URL may have changed — check ons_sources.py."
        )

    http_meta = {
        "url": url,
        "status_code": response.status_code,
        "content_type": content_type,
        "content_length_bytes": len(content),
        "download_elapsed_seconds": elapsed,
        "etag": response.headers.get("ETag"),
        "last_modified": response.headers.get("Last-Modified"),
    }

    _log("info", "Download complete", dataset_id=dataset.id, **http_meta)
    return content, http_meta


def _download_multi_series(dataset: ONSDataset, timeout: int) -> tuple[bytes, dict]:
    """
    Download one CSV per CDID from the ONS time series generator and merge
    them side-by-side into a single mm23-style multi-column CSV.

    ONS stopped providing mm23.csv as a bulk flat-file download (2026).
    The generator still serves individual series at stable URLs, so we fetch
    each one and stitch them together, reproducing the mm23 column structure
    that the CPI transformer already knows how to parse.
    """
    import csv as _csv
    import io as _io

    # Header rows we preserve in the combined output (in this order).
    HEADER_FIELDS = (
        "Title", "CDID", "Source dataset ID",
        "PreUnit", "Unit", "Release date", "Next release", "Important notes",
    )

    # {cdid: {field: value}} for header rows
    series_headers: dict[str, dict[str, str]] = {}
    # {cdid: {period_label: value}} for data rows
    series_data: dict[str, dict[str, str]] = {}
    # All period labels seen, preserving the order from the first series.
    period_order: list[str] = []
    period_seen: set[str] = set()

    first_meta: dict = {}
    total_bytes = 0
    start = time.monotonic()

    for cdid in dataset.series_ids:
        url = dataset.series_base_url.format(cdid=cdid.lower())
        _log("info", "Downloading series", dataset_id=dataset.id, cdid=cdid, url=url)

        # Pause between series requests — ONS rate-limits aggressive bursts.
        time.sleep(2)
        resp = requests.get(url, timeout=timeout, stream=True)
        resp.raise_for_status()
        content = resp.content
        total_bytes += len(content)

        ct = resp.headers.get("Content-Type", "")
        if "text/html" in ct or content[:5] == b"<html":
            raise ValueError(f"ONS returned HTML for series {cdid} of '{dataset.id}'.")

        if not first_meta:
            first_meta = {
                "url": url,
                "status_code": resp.status_code,
                "content_type": ct,
                "etag": resp.headers.get("ETag"),
                "last_modified": resp.headers.get("Last-Modified"),
            }

        text = content.decode("utf-8-sig")
        rows = list(_csv.reader(_io.StringIO(text)))

        headers: dict[str, str] = {}
        data: dict[str, str] = {}
        for row in rows:
            if not row:
                continue
            key = row[0].strip()
            val = row[1].strip() if len(row) > 1 else ""
            if key in HEADER_FIELDS:
                headers[key] = val
            elif key:
                data[key] = val
                if key not in period_seen:
                    period_seen.add(key)
                    period_order.append(key)

        series_headers[cdid] = headers
        series_data[cdid] = data

    # Build combined multi-column CSV matching mm23 layout.
    buf = _io.StringIO()
    writer = _csv.writer(buf, quoting=_csv.QUOTE_ALL)

    for field in HEADER_FIELDS:
        writer.writerow([field] + [series_headers.get(c, {}).get(field, "") for c in dataset.series_ids])

    for period in period_order:
        writer.writerow([period] + [series_data[c].get(period, "") for c in dataset.series_ids])

    combined = buf.getvalue().encode("utf-8")
    elapsed = round(time.monotonic() - start, 2)

    http_meta = {
        **first_meta,
        "content_length_bytes": total_bytes,
        "download_elapsed_seconds": elapsed,
        "series_count": len(dataset.series_ids),
    }

    _log("info", "Multi-series download complete", dataset_id=dataset.id,
         series=dataset.series_ids, total_bytes=total_bytes, elapsed=elapsed)

    # Extra cooldown after a burst of series requests so subsequent datasets
    # in the same run don't immediately hit the ONS rate limit.
    time.sleep(10)

    return combined, http_meta


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_dataset(dataset: ONSDataset, content: bytes) -> list[str]:
    """
    Lightweight sanity checks on the raw bytes before we store them.
    Returns a list of warning strings (empty = all clear).
    Validation is *non-blocking* — warnings are logged but we still store the file.
    """
    warnings = []

    if len(content) < 512:
        warnings.append(f"File is suspiciously small ({len(content)} bytes).")

    if not dataset.sentinel_columns:
        return warnings

    # XLSX files are binary ZIP archives — decoding them as text produces
    # garbage and will always "miss" column names, causing false-positive
    # warnings. Skip the text-based sentinel check for binary formats.
    if dataset.file_format == "xlsx":
        return warnings

    # Decode a chunk of the file to check for expected column headers
    try:
        sample = content[:8192].decode("utf-8", errors="ignore")
    except Exception:
        return warnings

    missing = [col for col in dataset.sentinel_columns if col not in sample]
    if missing:
        warnings.append(
            f"Expected columns not found in file header: {missing}. "
            "ONS may have changed the file format — verify ons_sources.py sentinel_columns."
        )

    return warnings


# ---------------------------------------------------------------------------
# S3 upload
# ---------------------------------------------------------------------------

def s3_key(dataset_id: str, filename: str, now: datetime) -> str:
    """
    Produces a date-partitioned S3 key.
    Example: raw/cpi/2024/03/mm23.csv
    """
    return f"raw/{dataset_id}/{now.year}/{now.month:02d}/{filename}"


def upload_to_s3(
    s3_client: Any,
    bucket: str,
    key: str,
    body: bytes,
    content_type: str,
) -> None:
    s3_client.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
    _log("info", "Uploaded to S3", bucket=bucket, key=key, size_bytes=len(body))


def upload_metadata(
    s3_client: Any,
    bucket: str,
    data_key: str,
    dataset: ONSDataset,
    http_meta: dict,
    warnings: list[str],
    now: datetime,
) -> None:
    meta = {
        "dataset_id": dataset.id,
        "dataset_name": dataset.name,
        "ingested_at": now.isoformat(),
        "s3_key": data_key,
        "http": http_meta,
        "validation_warnings": warnings,
    }
    meta_key = f"{data_key}.meta.json"
    s3_client.put_object(
        Bucket=bucket,
        Key=meta_key,
        Body=json.dumps(meta, indent=2).encode(),
        ContentType="application/json",
    )
    _log("info", "Uploaded metadata sidecar", bucket=bucket, key=meta_key)


# ---------------------------------------------------------------------------
# Filename extraction
# ---------------------------------------------------------------------------

def _filename_from_url(url: str, fallback: str) -> str:
    """
    Extract the bare filename from an ONS download URL.

    ONS uses two URL patterns:
      1. Query-param form (most datasets):
            https://www.ons.gov.uk/file?uri=/path/to/filename.xlsx
         The filename is the last segment of the `uri` query parameter.
      2. Plain path form (rare / other sources):
            https://example.com/path/to/filename.csv
         The filename is the last segment of the URL path.

    Returns `fallback` if neither pattern yields a non-empty string.
    """
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    uri_path = qs.get("uri", [""])[0]
    if uri_path:
        name = uri_path.rstrip("/").split("/")[-1]
        if name:
            return name
    name = parsed.path.rstrip("/").split("/")[-1]
    return name if name else fallback


# ---------------------------------------------------------------------------
# Per-dataset orchestration
# ---------------------------------------------------------------------------

_CONTENT_TYPES = {"csv": "text/csv", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def ingest_dataset(s3_client: Any, bucket: str, dataset: ONSDataset, timeout: int, now: datetime) -> dict:
    """
    Download, validate, and store one dataset.
    Returns a result dict suitable for the Lambda response summary.
    Never raises — errors are caught and returned in the result.
    """
    result = {"dataset_id": dataset.id, "status": "unknown"}

    try:
        content, http_meta = download_dataset(dataset, timeout)

        warnings = validate_dataset(dataset, content)
        for w in warnings:
            _log("warning", w, dataset_id=dataset.id)

        # Derive filename. For multi-series downloads the "url" in http_meta is
        # a generator URL whose path yields "mm23" (no extension) — use the
        # dataset id as the filename instead. For single-file downloads, extract
        # from the URL (handles the ONS ?uri= query-param pattern).
        if dataset.series_ids:
            filename = f"{dataset.id}.{dataset.file_format}"
        else:
            resolved_url = http_meta["url"]
            filename = _filename_from_url(resolved_url, fallback=f"{dataset.id}.{dataset.file_format}")
        key = s3_key(dataset.id, filename, now)
        content_type = _CONTENT_TYPES.get(dataset.file_format, "application/octet-stream")

        upload_to_s3(s3_client, bucket, key, content, content_type)
        upload_metadata(s3_client, bucket, key, dataset, http_meta, warnings, now)

        result.update({
            "status": "success",
            "s3_key": key,
            "size_bytes": len(content),
            "warnings": warnings,
        })

    except requests.Timeout:
        msg = f"Timed out downloading {dataset.id} after {timeout}s."
        _log("error", msg, dataset_id=dataset.id)
        result.update({"status": "error", "error": msg})

    except requests.HTTPError as exc:
        msg = f"HTTP {exc.response.status_code} for {dataset.id}: {exc}"
        _log("error", msg, dataset_id=dataset.id)
        result.update({"status": "error", "error": msg})

    except Exception as exc:  # noqa: BLE001
        msg = f"Unexpected error ingesting {dataset.id}: {exc}"
        _log("error", msg, dataset_id=dataset.id)
        result.update({"status": "error", "error": msg})

    return result


# ---------------------------------------------------------------------------
# Lambda handler
# ---------------------------------------------------------------------------

def handler(event: dict, context: Any) -> dict:
    """
    Lambda entry point.

    EventBridge passes a scheduled event; the payload is ignored — we always
    ingest all registered datasets on each invocation.
    """
    bucket = os.environ["RAW_BUCKET"]
    timeout = int(os.environ.get("HTTP_TIMEOUT", "60"))
    now = datetime.now(UTC)

    _log("info", "Ingestion run started", bucket=bucket, dataset_count=len(SOURCES), triggered_at=now.isoformat())

    s3_client = boto3.client("s3")
    results = [ingest_dataset(s3_client, bucket, ds, timeout, now) for ds in SOURCES]

    successes = [r for r in results if r["status"] == "success"]
    errors = [r for r in results if r["status"] == "error"]
    warnings_total = sum(len(r.get("warnings", [])) for r in successes)

    summary = {
        "run_date": now.date().isoformat(),
        "total": len(results),
        "succeeded": len(successes),
        "failed": len(errors),
        "warnings": warnings_total,
        "results": results,
    }

    _log(
        "error" if errors else "info",
        "Ingestion run complete",
        succeeded=len(successes),
        failed=len(errors),
        warnings=warnings_total,
    )

    # Returning a non-2xx status via the response body won't automatically retry
    # the Lambda — EventBridge retries are configured in Terraform (see eventbridge.tf).
    # We return the full summary so it's visible in CloudWatch Logs Insights.
    return summary
