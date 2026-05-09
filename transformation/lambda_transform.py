"""
Lambda: ONS Transformation

Triggered by S3 ObjectCreated events on the raw bucket. For each new raw file:
  1. Parse the dataset_id out of the S3 key (raw/<dataset_id>/...).
  2. Look up the matching transformer in transformers.REGISTRY.
  3. Download the raw bytes, run the transformer.
  4. Write the tidy DataFrame as gzipped CSV under processed/<dataset_id>/...
  5. Write a metadata sidecar capturing row counts and warnings.

Why CSV.gz, not Parquet:
  Parquet would be smaller and faster for analytical queries, but it requires
  pyarrow (~80 MB unzipped) which significantly increases cold start time.
  Our processed files are <5 MB; CSV.gz is good enough and keeps deps small.
  When this project grows enough to hit Athena, switch to Parquet then.

The handler accepts two payload shapes for ease of testing / replay:
  • S3 event (production):    {"Records": [{"s3": {"bucket": ..., "object": {"key": ...}}}]}
  • Direct invoke (testing):  {"bucket": "...", "key": "raw/cpi/2024/03/mm23.csv"}
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

import boto3
from transformers import REGISTRY, TransformError

# ---------------------------------------------------------------------------
# Logging — same JSON-line pattern as the ingest Lambda for CloudWatch parity.
# ---------------------------------------------------------------------------
logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _log(level: str, msg: str, **kwargs: Any) -> None:
    record = {"level": level, "message": msg, "timestamp": datetime.now(UTC).isoformat(), **kwargs}
    getattr(logger, level)(json.dumps(record, default=str))


# ---------------------------------------------------------------------------
# Event parsing
# ---------------------------------------------------------------------------

# Matches keys produced by the ingest Lambda: raw/<id>/<yyyy>/<mm>/<filename>
RAW_KEY_PATTERN = re.compile(r"^raw/([^/]+)/(\d{4})/(\d{2})/([^/]+)$")


def parse_event(event: dict) -> list[tuple[str, str]]:
    """
    Extract (bucket, key) pairs from either an S3 event or a direct-invoke payload.
    Skips the .meta.json sidecars the ingest Lambda also writes — we don't
    want to recursively trigger ourselves on metadata uploads.
    """
    pairs: list[tuple[str, str]] = []

    if "Records" in event:
        for record in event["Records"]:
            s3 = record.get("s3", {})
            bucket = s3.get("bucket", {}).get("name")
            key = s3.get("object", {}).get("key")
            if bucket and key:
                pairs.append((bucket, key))
    elif "bucket" in event and "key" in event:
        pairs.append((event["bucket"], event["key"]))

    # Filter out metadata sidecars — they're not data.
    return [(b, k) for (b, k) in pairs if not k.endswith(".meta.json")]


def parse_dataset_id(key: str) -> str | None:
    """Extract dataset_id from a raw/<id>/... key, or None if the key doesn't match."""
    match = RAW_KEY_PATTERN.match(key)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# S3 I/O
# ---------------------------------------------------------------------------

def fetch_raw(s3_client: Any, bucket: str, key: str) -> bytes:
    response = s3_client.get_object(Bucket=bucket, Key=key)
    return response["Body"].read()


def write_processed(
    s3_client: Any,
    bucket: str,
    raw_key: str,
    dataset_id: str,
    csv_text: str,
) -> str:
    """
    Compress the CSV and upload to processed/<dataset_id>/<yyyy>/<mm>/data.csv.gz.

    Mirrors the year/month partitioning of the raw key so it's easy to find
    the source file for any processed file (and vice versa).
    """
    match = RAW_KEY_PATTERN.match(raw_key)
    if not match:
        raise ValueError(f"Cannot derive processed key — raw key '{raw_key}' has unexpected shape.")
    _, year, month, _filename = match.groups()

    processed_key = f"processed/{dataset_id}/{year}/{month}/data.csv.gz"

    # gzip in-memory — files are small (<5 MB uncompressed) so no need to stream.
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=6) as gz:
        gz.write(csv_text.encode("utf-8"))

    s3_client.put_object(
        Bucket=bucket,
        Key=processed_key,
        Body=buffer.getvalue(),
        ContentType="text/csv",
        ContentEncoding="gzip",
    )
    _log("info", "Wrote processed file", bucket=bucket, key=processed_key, size_bytes=buffer.tell())
    return processed_key


def write_metadata(
    s3_client: Any,
    bucket: str,
    processed_key: str,
    raw_key: str,
    dataset_id: str,
    row_count: int,
    warnings: list[str],
    now: datetime,
) -> None:
    meta = {
        "dataset_id": dataset_id,
        "transformed_at": now.isoformat(),
        "raw_s3_key": raw_key,
        "processed_s3_key": processed_key,
        "row_count": row_count,
        "warnings": warnings,
    }
    meta_key = f"{processed_key}.meta.json"
    s3_client.put_object(
        Bucket=bucket,
        Key=meta_key,
        Body=json.dumps(meta, indent=2).encode(),
        ContentType="application/json",
    )


# ---------------------------------------------------------------------------
# Per-file orchestration
# ---------------------------------------------------------------------------

def process_one(s3_client: Any, bucket: str, key: str, now: datetime) -> dict:
    """Transform a single raw file. Never raises — errors flow back as a result."""
    result: dict[str, Any] = {"raw_key": key, "status": "unknown"}

    dataset_id = parse_dataset_id(key)
    if dataset_id is None:
        msg = f"Key '{key}' does not match raw/<id>/<yyyy>/<mm>/<file> — skipping."
        _log("warning", msg)
        return {**result, "status": "skipped", "reason": msg}

    transformer = REGISTRY.get(dataset_id)
    if transformer is None:
        msg = f"No transformer registered for dataset_id '{dataset_id}' — skipping."
        _log("warning", msg, dataset_id=dataset_id)
        return {**result, "status": "skipped", "reason": msg, "dataset_id": dataset_id}

    try:
        raw_bytes = fetch_raw(s3_client, bucket, key)
        _log("info", "Fetched raw file", bucket=bucket, key=key, size_bytes=len(raw_bytes))

        transform_result = transformer(raw_bytes)

        # DataFrame → CSV in memory. For our row counts (~10k max) this is
        # well under Lambda's 10 GB memory ceiling and avoids /tmp I/O.
        csv_buffer = io.StringIO()
        transform_result.dataframe.to_csv(csv_buffer, index=False)

        processed_key = write_processed(
            s3_client, bucket, key, dataset_id, csv_buffer.getvalue()
        )
        write_metadata(
            s3_client, bucket, processed_key, key, dataset_id,
            transform_result.row_count, transform_result.warnings, now,
        )

        for w in transform_result.warnings:
            _log("warning", w, dataset_id=dataset_id)

        return {
            **result,
            "status": "success",
            "dataset_id": dataset_id,
            "processed_key": processed_key,
            "row_count": transform_result.row_count,
            "warning_count": len(transform_result.warnings),
        }

    except TransformError as exc:
        # Bad data, not a code bug. Don't retry — log and move on.
        msg = f"Transform failed for {dataset_id}: {exc}"
        _log("error", msg, dataset_id=dataset_id)
        return {**result, "status": "error", "dataset_id": dataset_id, "error": str(exc)}

    except Exception as exc:  # noqa: BLE001
        # Unknown failure — let it propagate so Lambda's retry kicks in.
        # (Lambda retries async invocations twice by default before sending
        # to the dead-letter queue, if configured.)
        _log("error", f"Unexpected error: {exc}", dataset_id=dataset_id, key=key)
        raise


# ---------------------------------------------------------------------------
# Lambda handler
# ---------------------------------------------------------------------------

def handler(event: dict, context: Any) -> dict:
    now = datetime.now(UTC)
    s3_client = boto3.client("s3")

    pairs = parse_event(event)
    if not pairs:
        _log("warning", "No (bucket, key) pairs found in event", event=event)
        return {"processed": 0, "results": []}

    _log("info", "Transform run started", file_count=len(pairs))

    results = [process_one(s3_client, bucket, key, now) for (bucket, key) in pairs]

    summary = {
        "processed": len(results),
        "succeeded": sum(1 for r in results if r["status"] == "success"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "errors": sum(1 for r in results if r["status"] == "error"),
        "results": results,
    }
    _log("info", "Transform run complete", **{k: v for k, v in summary.items() if k != "results"})
    return summary
