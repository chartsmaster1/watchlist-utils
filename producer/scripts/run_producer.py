#!/usr/bin/env python3
"""Cloud Run Job entrypoint: one full charts-data refresh.

Reproduces the old watchlist-charts GitHub Actions workflow
(refresh-charts-data.yml) inside Google Cloud:

  1. sync_symbols.py    build the universe from data.watchlist101.com
  2. download previous  snapshot from gs://$BUCKET/$PREFIX (merge input:
                        intraday archives + carry-forward for failures)
  3. fetch_snapshot.py  Yahoo OHLCV via yfinance (--retry-failed)
  4. validate_snapshot.py
  5. sanity gates       file-count drop + SPY/AAPL freshness (below)
  6. publish            upload changed files, delete unmatched objects
                        (rsync --delete-unmatched-destination-objects
                        semantics), then meta files to $META_PREFIX

Bucket access uses the google-cloud-storage client with the job's
attached service account (ADC). No keys, no GitHub identity.

Environment:
  BUCKET               default watchlist101-charts-data (gs:// ok)
  PREFIX               default charts-data; pilot: charts-data-test
  META_PREFIX          default <PREFIX>-meta, except the production
                       prefix charts-data maps to charts-data-meta
  WORK_DIR             default /tmp/producer-work (ephemeral; size the
                       job's memory/disk for ~2x the snapshot, ~9 GB)
  DAILY_ONLY           "true" preserves intraday archives (default
                       false = full refresh, matching the scheduled
                       Actions runs today)
  SYMBOL_LIMIT         optional pilot limit; publishing a limited run
                       to the production prefix is refused unless
                       ALLOW_LIMITED_PUBLISH=true
  MIN_SUCCESS_RATE     passed to fetch_snapshot (default 0.90)
  MAX_COUNT_DROP_PCT   abort if new file count drops more than this
                       percent vs previous (default 10; skipped when
                       there is no previous snapshot or a limit is set)
  MAX_STALE_DAYS       abort if a sanity symbol's last daily bar is
                       older than this many calendar days (default 5)
  SANITY_SYMBOLS       default "SPY,AAPL"
  PRODUCER_DRY_RUN     "true" skips bucket download and publish
                       (local testing; previous snapshot = empty)
"""
import base64
import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
PROD_PREFIX = "charts-data"


def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes")


def run_script(name, *args, cwd):
    cmd = [sys.executable, str(SCRIPTS / name), *args]
    print(f"+ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def bucket_client(bucket_name):
    from google.cloud import storage
    return storage.Client().bucket(bucket_name)


def download_previous(bucket, prefix, dest):
    """Download <prefix>/*.json into dest; return symbol-file count."""
    dest.mkdir(parents=True, exist_ok=True)
    blobs = [b for b in bucket.list_blobs(prefix=prefix + "/")
             if b.name.endswith(".json") and "/" not in b.name[len(prefix) + 1:]]
    print(f"previous snapshot: {len(blobs)} objects under "
          f"gs://{bucket.name}/{prefix}/")

    def fetch(blob):
        blob.download_to_filename(str(dest / Path(blob.name).name))

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(fetch, blobs))
    return sum(1 for b in blobs if Path(b.name).name != "quotes.json")


def sanity_gates(data_dir, previous_count, requested, limit):
    files = [p for p in data_dir.glob("*.json") if p.name != "quotes.json"]
    max_drop = float(os.getenv("MAX_COUNT_DROP_PCT", "10"))
    if previous_count and not limit:
        drop = 100.0 * (previous_count - len(files)) / previous_count
        print(f"file count: previous={previous_count} new={len(files)} "
              f"drop={drop:.1f}% (limit {max_drop}%)")
        if drop > max_drop:
            raise SystemExit(
                f"SANITY GATE: file count dropped {drop:.1f}% "
                f"({previous_count} -> {len(files)}); refusing to publish")
    max_stale = int(os.getenv("MAX_STALE_DAYS", "5"))
    today = datetime.now(timezone.utc).date()
    for symbol in os.getenv("SANITY_SYMBOLS", "SPY,AAPL").split(","):
        symbol = symbol.strip().upper()
        if not symbol or symbol not in requested:
            continue
        path = data_dir / f"{symbol}.json"
        if not path.exists():
            raise SystemExit(
                f"SANITY GATE: {symbol} requested but no file produced")
        candles = json.loads(path.read_text())["candles"]
        last = date.fromisoformat(candles[-1]["time"])
        age = (today - last).days
        print(f"freshness: {symbol} last daily bar {last} ({age}d old, "
              f"limit {max_stale}d)")
        if age > max_stale:
            raise SystemExit(
                f"SANITY GATE: {symbol} last bar {last} is {age} days "
                f"old; refusing to publish")


def publish(bucket, prefix, meta_prefix, work):
    """Upload changed files, delete unmatched, then meta. rsync-like:
    unchanged objects (md5 match) are skipped, as gcloud rsync did."""
    data_dir = work / "build" / "data"
    local = {p.name: p for p in data_dir.glob("*.json")}
    existing = {Path(b.name).name: b
                for b in bucket.list_blobs(prefix=prefix + "/")
                if "/" not in b.name[len(prefix) + 1:]}
    uploaded = skipped = 0
    for name, path in sorted(local.items()):
        blob = existing.get(name)
        if blob is not None and blob.md5_hash:
            local_md5 = base64.b64encode(
                hashlib.md5(path.read_bytes()).digest()).decode()
            if local_md5 == blob.md5_hash:
                skipped += 1
                continue
        target = bucket.blob(f"{prefix}/{name}")
        target.upload_from_filename(str(path),
                                    content_type="application/json")
        uploaded += 1
    deleted = 0
    for name, blob in existing.items():
        if name not in local:
            blob.delete()
            deleted += 1
    for name in ("manifest.json", "fetch-report.json", "symbols.txt"):
        path = work / "build" / name
        bucket.blob(f"{meta_prefix}/{name}").upload_from_filename(
            str(path),
            content_type=("application/json" if name.endswith(".json")
                          else "text/plain"))
    print(f"published to gs://{bucket.name}/{prefix}/: "
          f"{uploaded} uploaded, {skipped} unchanged, {deleted} deleted; "
          f"meta to {meta_prefix}/")


def main():
    bucket_name = os.getenv("BUCKET", "watchlist101-charts-data")
    bucket_name = bucket_name.removeprefix("gs://").strip("/")
    prefix = os.getenv("PREFIX", PROD_PREFIX).strip("/")
    meta_prefix = os.getenv("META_PREFIX") or (
        "charts-data-meta" if prefix == PROD_PREFIX else f"{prefix}-meta")
    work = Path(os.getenv("WORK_DIR", "/tmp/producer-work"))
    dry_run = env_bool("PRODUCER_DRY_RUN")
    limit = os.getenv("SYMBOL_LIMIT") or None
    if limit and prefix == PROD_PREFIX and not dry_run \
            and not env_bool("ALLOW_LIMITED_PUBLISH"):
        raise SystemExit(
            "Refusing to publish a SYMBOL_LIMIT run to the production "
            "prefix; use PREFIX=charts-data-test for pilots")
    print(f"bucket=gs://{bucket_name} prefix={prefix} "
          f"meta={meta_prefix} dry_run={dry_run} limit={limit}")
    (work / "build").mkdir(parents=True, exist_ok=True)

    run_script("sync_symbols.py", "--output", "build/symbols.txt", cwd=work)
    requested = [line.strip() for line in
                 (work / "build" / "symbols.txt").read_text().splitlines()
                 if line.strip()]
    if limit:
        requested = requested[:int(limit)]

    bucket = None
    previous_count = 0
    if dry_run:
        print("dry run: skipping previous-snapshot download")
        (work / "previous" / "data").mkdir(parents=True, exist_ok=True)
    else:
        bucket = bucket_client(bucket_name)
        previous_count = download_previous(
            bucket, prefix, work / "previous" / "data")

    fetch_args = ["--previous-dir", "previous/data", "--retry-failed",
                  "--min-success-rate",
                  os.getenv("MIN_SUCCESS_RATE", "0.90")]
    if env_bool("DAILY_ONLY"):
        fetch_args.append("--daily-only")
    if limit:
        fetch_args += ["--limit", limit]
    run_script("fetch_snapshot.py", *fetch_args, cwd=work)
    run_script("validate_snapshot.py", cwd=work)
    sanity_gates(work / "build" / "data", previous_count,
                 set(requested), limit)

    if dry_run:
        print("dry run: skipping publish")
    else:
        publish(bucket, prefix, meta_prefix, work)
    print("producer run complete")


if __name__ == "__main__":
    main()
