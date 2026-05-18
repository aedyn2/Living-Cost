"""
Lambda: Supabase Loader

Triggered by S3 ObjectCreated events on the processed/ prefix. For each
processed CSV.gz file:
  1. Parse the dataset_id from the S3 key.
  2. Look up the target Supabase table.
  3. Stream the file from S3, gunzip it, and parse with stdlib csv.
  4. UPSERT into the table — INSERT … ON CONFLICT DO UPDATE on the PK.
  5. Log a summary; let unhandled errors propagate so Lambda retries.

Why upsert instead of append:
  Re-running ingest+transform on the same month must be idempotent. ONS
  occasionally republishes a month with corrections (e.g. revised CPI), and
  we want those revisions to overwrite the original cleanly.

Connection management:
  The DB URL is fetched from SSM Parameter Store at module import (cold start)
  and cached in a module-level variable. The Postgres connection itself is
  opened per invocation — we rely on Supabase's transaction-mode pooler
  (PgBouncer) to handle the churn of short-lived Lambda connections.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import logging
import os
import re
import ssl
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import boto3
import pg8000.dbapi

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _log(level: str, msg: str, **kwargs: Any) -> None:
    record = {"level": level, "message": msg, "timestamp": datetime.now(UTC).isoformat(), **kwargs}
    getattr(logger, level)(json.dumps(record, default=str))


# ---------------------------------------------------------------------------
# Schema mapping — must stay in sync with loading/schema.sql.
# ---------------------------------------------------------------------------

# Maps dataset_id (from the S3 key) → (table_name, primary_key_columns).
# The PK columns drive both the ON CONFLICT clause and the equality check
# in the SET clause of the UPDATE.
TABLE_BY_DATASET: dict[str, tuple[str, tuple[str, ...]]] = {
    "cpi":   ("cpi_observations",   ("date", "series_id")),
    "hpi":   ("hpi_observations",   ("date", "region_name")),
    "wages": ("wages_observations", ("date", "series_id")),
}

# Match keys produced by the transform Lambda: processed/<id>/<yyyy>/<mm>/data.csv.gz
PROCESSED_KEY_PATTERN = re.compile(r"^processed/([^/]+)/\d{4}/\d{2}/data\.csv\.gz$")


# ---------------------------------------------------------------------------
# Cold-start configuration
# ---------------------------------------------------------------------------

DB_URL_PARAM = os.environ.get("DB_URL_PARAM", "/living-cost/supabase/db-url")
INSERT_BATCH_SIZE = int(os.environ.get("INSERT_BATCH_SIZE", "500"))


def _load_db_url() -> str:
    """
    Read the Supabase connection URL from SSM Parameter Store.

    Stored as a SecureString → SSM transparently decrypts with our IAM identity.
    Cached at module load so we pay this lookup once per cold start, not per
    invocation. Only fetched lazily on first use to keep tests cheap.
    """
    ssm = boto3.client("ssm")
    response = ssm.get_parameter(Name=DB_URL_PARAM, WithDecryption=True)
    return response["Parameter"]["Value"]


# Lazy module-level cache. _DB_URL is None until the first invocation.
_DB_URL: str | None = None


def _get_db_url() -> str:
    global _DB_URL
    if _DB_URL is None:
        _DB_URL = _load_db_url()
    return _DB_URL


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def _connect(db_url: str):
    """Open a pg8000 connection from a postgresql:// URL."""
    parsed = urllib.parse.urlparse(db_url)
    if parsed.scheme not in ("postgresql", "postgres"):
        raise ValueError(f"Expected postgresql:// URL, got scheme '{parsed.scheme}'")

    # Supabase requires TLS; pg8000 honours ssl_context only when given one.
    # Supabase's transaction-mode pooler (PgBouncer) presents a self-signed
    # intermediate certificate that fails Python's default CA bundle verification.
    # We require encryption but skip certificate chain validation — acceptable
    # for a managed platform where we own the credentials and the host is fixed.
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    return pg8000.dbapi.connect(
        host=parsed.hostname,
        port=parsed.port or 5432,
        user=urllib.parse.unquote(parsed.username or ""),
        password=urllib.parse.unquote(parsed.password or ""),
        database=parsed.path.lstrip("/") or "postgres",
        ssl_context=ssl_ctx,
    )


def _build_upsert_sql(table: str, columns: list[str], pk_columns: tuple[str, ...]) -> str:
    """
    Build an INSERT … ON CONFLICT DO UPDATE statement.

    Generated dynamically from the CSV header so adding/removing a column in a
    transformer doesn't require a code change here — only a schema migration.
    """
    placeholders = ", ".join(["%s"] * len(columns))
    column_list = ", ".join(_quote(c) for c in columns)
    update_clause = ", ".join(
        f"{_quote(c)} = EXCLUDED.{_quote(c)}"
        for c in columns
        if c not in pk_columns
    )
    pk_list = ", ".join(_quote(c) for c in pk_columns)

    if not update_clause:
        # Table is all-PK columns — no non-PK fields to update on conflict.
        # DO NOTHING means re-runs are still idempotent.
        return f"INSERT INTO {_quote(table)} ({column_list}) VALUES ({placeholders}) ON CONFLICT ({pk_list}) DO NOTHING"

    return (
        f"INSERT INTO {_quote(table)} ({column_list}) VALUES ({placeholders}) "
        f"ON CONFLICT ({pk_list}) DO UPDATE SET {update_clause}"
    )


def _quote(identifier: str) -> str:
    """
    Quote a SQL identifier defensively. Schema column/table names are under
    our control (defined in schema.sql), but quoting is cheap insurance against
    a future column name like "index" that collides with a reserved word.
    """
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", identifier):
        raise ValueError(f"Refusing to quote suspicious identifier: {identifier!r}")
    return f'"{identifier}"'


def _upsert_rows(conn, sql: str, rows: list[tuple]) -> int:
    """Execute the upsert in batches; commit once at the end."""
    if not rows:
        return 0

    cursor = conn.cursor()
    try:
        for i in range(0, len(rows), INSERT_BATCH_SIZE):
            batch = rows[i : i + INSERT_BATCH_SIZE]
            cursor.executemany(sql, batch)
        conn.commit()
        return len(rows)
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()


# ---------------------------------------------------------------------------
# S3 → CSV
# ---------------------------------------------------------------------------

def _download_and_decompress(s3_client: Any, bucket: str, key: str) -> str:
    response = s3_client.get_object(Bucket=bucket, Key=key)
    compressed = response["Body"].read()
    return gzip.decompress(compressed).decode("utf-8")


def _parse_csv(text: str) -> tuple[list[str], list[tuple]]:
    """Return (header, rows) where rows are tuples of strings (no type coercion)."""
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return [], []
    rows = [tuple(row) for row in reader]
    return header, rows


def _coerce_empty_to_none(rows: list[tuple]) -> list[tuple]:
    """
    Replace empty strings with None so they map to SQL NULL.

    Postgres and pg8000 distinguish '' from NULL — without this, NUMERIC
    columns reject empty strings and the whole batch fails.
    """
    return [tuple(None if cell == "" else cell for cell in row) for row in rows]


# ---------------------------------------------------------------------------
# Event parsing
# ---------------------------------------------------------------------------

def parse_event(event: dict) -> list[tuple[str, str]]:
    """Same pattern as the transform Lambda — supports S3 events and direct invokes."""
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
    return [(b, k) for (b, k) in pairs if not k.endswith(".meta.json")]


def parse_dataset_id(key: str) -> str | None:
    match = PROCESSED_KEY_PATTERN.match(key)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# Per-file orchestration
# ---------------------------------------------------------------------------

def load_one(s3_client: Any, conn, bucket: str, key: str) -> dict:
    """Load one processed CSV.gz into Supabase. Returns a result dict."""
    result: dict[str, Any] = {"key": key, "status": "unknown"}

    dataset_id = parse_dataset_id(key)
    if dataset_id is None:
        msg = f"Key '{key}' does not match processed/<id>/<yyyy>/<mm>/data.csv.gz — skipping."
        _log("warning", msg)
        return {**result, "status": "skipped", "reason": msg}

    if dataset_id not in TABLE_BY_DATASET:
        msg = f"No table mapping for dataset_id '{dataset_id}' — skipping."
        _log("warning", msg, dataset_id=dataset_id)
        return {**result, "status": "skipped", "reason": msg, "dataset_id": dataset_id}

    table, pk_cols = TABLE_BY_DATASET[dataset_id]

    csv_text = _download_and_decompress(s3_client, bucket, key)
    header, rows = _parse_csv(csv_text)
    rows = _coerce_empty_to_none(rows)

    if not header:
        msg = f"File {key} parsed but contained no header — skipping."
        _log("warning", msg)
        return {**result, "status": "skipped", "reason": msg}

    sql = _build_upsert_sql(table, header, pk_cols)
    inserted = _upsert_rows(conn, sql, rows)

    _log(
        "info",
        "Loaded rows into Supabase",
        dataset_id=dataset_id, table=table, rows=inserted, key=key,
    )
    return {**result, "status": "success", "dataset_id": dataset_id, "table": table, "rows": inserted}


# ---------------------------------------------------------------------------
# Lambda handler
# ---------------------------------------------------------------------------

def handler(event: dict, context: Any) -> dict:
    pairs = parse_event(event)
    if not pairs:
        _log("warning", "No actionable (bucket, key) pairs in event", event=event)
        return {"loaded": 0, "results": []}

    s3_client = boto3.client("s3")
    db_url = _get_db_url()

    results: list[dict] = []
    conn = _connect(db_url)
    try:
        for bucket, key in pairs:
            try:
                results.append(load_one(s3_client, conn, bucket, key))
            except Exception as exc:  # noqa: BLE001
                # Log and re-raise — Lambda's async retry will pick it up.
                # We'd rather retry the whole event than swallow a DB error.
                _log("error", f"Loader failed on {key}: {exc}", key=key)
                raise
    finally:
        conn.close()

    summary = {
        "loaded": len(results),
        "succeeded": sum(1 for r in results if r["status"] == "success"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "results": results,
    }
    _log("info", "Load run complete", **{k: v for k, v in summary.items() if k != "results"})
    return summary
