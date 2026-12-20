#!/usr/bin/env python3
"""Cloud Run Job entrypoint: tiered charts-data refresh.

The universe is fetched and published in priority tiers so problems
in low-market-cap names or obscure coins cannot block higher-cap
data (user direction 2026-12-20):

  1. sp500          SPY + S&P 500 constituents
  2. equities_rest  all remaining equities/ETFs
  3. crypto_top100  top 100 coins by market cap
  4. crypto_rest    remaining ~350 coins

Each tier fetches independently, must pass its own fresh-fetch
success gate, and only then merges into the snapshot and publishes
(its changed files + regenerated quotes/manifest/meta). A tier that
fails its gate publishes nothing — its previous files stay in the
bucket — later tiers still run, and the job exits nonzero at the end
if any tier failed. Deletions of unmatched objects happen only on a
full-universe run, as a final global cleanup.

Meta consistency: build/data is seeded from the previous snapshot
(hardlinks), and a manifest/quotes index is maintained incrementally
— loaded from the previous meta files when they match the bucket,
else built by one scan of the previous snapshot. Per tier only that
tier's files are validated and folded into the index, so quotes.json
and manifest.json in the bucket always match bucket contents after
each tier publish, without rescanning ~4.6 GB per tier.

Bucket access uses the google-cloud-storage client with the job's
attached service account (ADC). No keys, no GitHub identity.

Environment:
  BUCKET               default watchlist101-charts-data (gs:// ok)
  PREFIX               default charts-data; pilot: charts-data-test
  META_PREFIX          default <PREFIX>-meta, except the production
                       prefix charts-data maps to charts-data-meta
  TIERS                all (default) | stocks | crypto | comma list
                       of tier names (sp500,equities_rest,
                       crypto_top100,crypto_rest)
  GATE_SP500 etc.      per-tier fresh-fetch success gates
                       (defaults calibrated 2026-12-20, see README)
  MIN_SUCCESS_RATE     legacy: if set, overrides every tier gate
  WORK_DIR             default /tmp/producer-work (ephemeral; size the
                       job's memory/disk for ~2x the snapshot, ~9 GB)
  DAILY_ONLY           "true" preserves intraday archives (default
                       false = full refresh, matching the scheduled
                       Actions runs today)
  SYMBOL_LIMIT         optional pilot limit across selected tiers in
                       priority order; publishing a limited run to
                       the production prefix is refused unless
                       ALLOW_LIMITED_PUBLISH=true
  MAX_COUNT_DROP_PCT   per-tier (and global, full runs) file-count
                       drop limit vs previous (default 10)
  MAX_STALE_DAYS       sp500 freshness: SPY/AAPL last daily bar age
                       limit in calendar days (default 5)
  SANITY_SYMBOLS       default "SPY,AAPL"
  PRODUCER_DRY_RUN     "true" skips bucket download and publish
                       (local testing; previous snapshot = empty)
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from validate_snapshot import validate_file  # noqa: E402

PROD_PREFIX = "charts-data"
TIER_ORDER = ["sp500", "equities_rest", "crypto_top100", "crypto_rest"]
TIER_GROUPS = {
    "all": TIER_ORDER,
    "stocks": ["sp500", "equities_rest"],
    "crypto": ["crypto_top100", "crypto_rest"],
}
# Fresh-fetch success gates, calibrated from the latest production
# fetch-report (2026-12-20, GitHub Actions run; see README table).
# Observed fresh rates: sp500 100%, equities_rest 97.8%,
# crypto_top100 76.0%, crypto_rest 74.2%. Most crypto/equities
# failures are persistent known-no-data symbols (no prior file to
# carry), so gates sit well below observed rates: they exist to
# catch run-level breakage (Yahoo throttling/blocking), not to
# re-litigate known gaps every night.
DEFAULT_GATES = {
    "sp500": 0.98,
    "equities_rest": 0.95,
    "crypto_top100": 0.65,
    "crypto_rest": 0.60,
}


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


def select_tiers(raw):
    raw = (raw or "all").strip().lower()
    if raw in TIER_GROUPS:
        return list(TIER_GROUPS[raw])
    names = [n.strip() for n in raw.split(",") if n.strip()]
    unknown = [n for n in names if n not in TIER_ORDER]
    if unknown or not names:
        raise SystemExit(
            f"TIERS={raw!r} invalid; use all, stocks, crypto, or a "
            f"comma list of {TIER_ORDER}")
    return [n for n in TIER_ORDER if n in names]


def tier_gate(name):
    legacy = os.getenv("MIN_SUCCESS_RATE")
    if legacy:
        return float(legacy)
    return float(os.getenv(f"GATE_{name.upper()}", DEFAULT_GATES[name]))


def apply_limit(tiers, limit):
    """Cap total symbols across selected tiers, priority order first."""
    if not limit:
        return tiers
    remaining, out = int(limit), {}
    for name in TIER_ORDER:
        if name not in tiers:
            continue
        out[name] = tiers[name][:remaining]
        remaining -= len(out[name])
    return {n: s for n, s in out.items() if s}


def download_previous(bucket, prefix, meta_prefix, work, wanted=None):
    """Download previous snapshot files + meta.

    wanted=None downloads everything (full run: merge/carry-forward
    needs every file). A tier-filtered run passes its symbols and
    downloads only those — a weekend crypto run should not pull the
    full ~4.6 GB snapshot to refresh 449 coins. Returns
    (total symbol objects in bucket, md5 map, bucket symbol set).
    """
    dest = work / "previous" / "data"
    dest.mkdir(parents=True, exist_ok=True)
    blobs = [b for b in bucket.list_blobs(prefix=prefix + "/")
             if "/" not in b.name[len(prefix) + 1:]]
    bucket_symbols = {Path(b.name).stem for b in blobs
                      if Path(b.name).name != "quotes.json"}
    to_fetch = [b for b in blobs
                if Path(b.name).name != "quotes.json"
                and (wanted is None or Path(b.name).stem in wanted)]
    print(f"previous snapshot: {len(bucket_symbols)} symbol objects under "
          f"gs://{bucket.name}/{prefix}/, downloading {len(to_fetch)}")

    def fetch(blob):
        blob.download_to_filename(str(dest / Path(blob.name).name))

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(fetch, to_fetch))
    existing_md5 = {Path(b.name).name: b.md5_hash for b in blobs}
    blob_sizes = {Path(b.name).stem: b.size for b in blobs
                  if Path(b.name).name != "quotes.json"}
    meta_dir = work / "previous-meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    # manifest.json lives in the meta prefix; quotes.json is published
    # to the data prefix (the backend reads it there).
    for name, source in (("manifest.json", f"{meta_prefix}/manifest.json"),
                         ("quotes.json", f"{prefix}/quotes.json")):
        try:
            bucket.blob(source).download_to_filename(
                str(meta_dir / name))
        except Exception:
            print(f"previous meta: no {source} (ok on pilot)")
    return len(bucket_symbols), existing_md5, bucket_symbols, blob_sizes


def seed_build_data(work):
    """Seed build/data from previous snapshot (hardlinks when possible)."""
    build_data = work / "build" / "data"
    build_data.mkdir(parents=True, exist_ok=True)
    seeded = set()
    for path in sorted((work / "previous" / "data").glob("*.json")):
        if path.name == "quotes.json":
            continue
        target = build_data / path.name
        try:
            os.link(path, target)
        except OSError:
            shutil.copyfile(path, target)
        seeded.add(path.stem)
    return seeded


class MetaIndex:
    """Manifest entries + quotes for everything currently in build/data.

    Loaded from previous meta when it exactly matches the seeded
    snapshot; otherwise built by scanning the seeded files once.
    Updated per tier with only that tier's validated files.
    """

    def __init__(self, work, seeded, bucket_symbols=None, blob_sizes=None):
        # bucket_symbols: every symbol object in the bucket (superset
        # of seeded on tier-filtered runs, which download a subset).
        bucket_symbols = seeded if bucket_symbols is None else bucket_symbols
        self.entries = {}
        self.quotes = {}
        manifest_path = work / "previous-meta" / "manifest.json"
        quotes_path = work / "previous-meta" / "quotes.json"
        loaded = False
        if manifest_path.exists() and quotes_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text())
                quotes = json.loads(quotes_path.read_text())
                entries = {f["symbol"]: f for f in manifest["files"]}
                sizes_match = blob_sizes is None or all(
                    entries[s].get("bytes") == blob_sizes.get(s)
                    for s in entries)
                if set(entries) == bucket_symbols \
                        and set(quotes) == bucket_symbols \
                        and sizes_match:
                    self.entries, self.quotes = entries, quotes
                    loaded = True
                    print(f"meta index: loaded previous manifest/quotes "
                          f"({len(entries)} symbols, no rescan)")
            except Exception as exc:  # noqa: BLE001 - fall back to scan
                print(f"meta index: previous meta unusable ({exc}); scanning")
        if not loaded and seeded != bucket_symbols:
            # Tier-filtered run with unusable previous meta: the index
            # would not match bucket contents, and publishing meta
            # would corrupt it. Refuse; a full run rebuilds the index
            # by scanning.
            raise SystemExit(
                "previous manifest/quotes do not match bucket contents; "
                "run all tiers once to rebuild meta before tier-filtered "
                "runs")
        if not loaded:
            for symbol in sorted(seeded):
                entry, quote = validate_file(
                    work / "build" / "data" / f"{symbol}.json")
                self.entries[symbol] = entry
                self.quotes[symbol] = quote
            print(f"meta index: scanned previous snapshot "
                  f"({len(self.entries)} symbols)")

    def update(self, symbol, entry, quote):
        self.entries[symbol] = entry
        self.quotes[symbol] = quote

    def remove(self, symbol):
        self.entries.pop(symbol, None)
        self.quotes.pop(symbol, None)

    def write(self, work):
        files = [self.entries[s] for s in sorted(self.entries)]
        (work / "build" / "manifest.json").write_text(json.dumps(
            {"schema_version": 1, "symbols": len(files), "files": files},
            indent=2, sort_keys=True) + "\n")
        (work / "build" / "data" / "quotes.json").write_text(
            json.dumps(self.quotes, separators=(",", ":")) + "\n")


class Publisher:
    """md5-skip uploads to the data prefix + meta prefix."""

    def __init__(self, bucket, prefix, meta_prefix, existing_md5):
        self.bucket = bucket
        self.prefix = prefix
        self.meta_prefix = meta_prefix
        self.existing_md5 = dict(existing_md5)

    def upload(self, local_path, dest_name, prefix=None,
               content_type="application/json"):
        prefix = prefix or self.prefix
        local_md5 = base64.b64encode(
            hashlib.md5(local_path.read_bytes()).digest()).decode()
        if prefix == self.prefix and \
                self.existing_md5.get(dest_name) == local_md5:
            return False
        self.bucket.blob(f"{prefix}/{dest_name}").upload_from_filename(
            str(local_path), content_type=content_type)
        if prefix == self.prefix:
            self.existing_md5[dest_name] = local_md5
        return True

    def publish_tier(self, work, tier_files):
        uploaded = skipped = 0
        for path in tier_files:
            if self.upload(path, path.name):
                uploaded += 1
            else:
                skipped += 1
        quotes = work / "build" / "data" / "quotes.json"
        if self.upload(quotes, "quotes.json"):
            uploaded += 1
        else:
            skipped += 1
        self.publish_meta(work)
        print(f"published tier: {uploaded} uploaded, {skipped} unchanged; "
              f"meta to {self.meta_prefix}/")
        return uploaded, skipped

    def publish_meta(self, work):
        for name in ("manifest.json", "fetch-report.json",
                     "symbols.txt", "tiers.json"):
            path = work / "build" / name
            if path.exists():
                self.upload(path, name, prefix=self.meta_prefix,
                            content_type=("application/json"
                                          if name.endswith(".json")
                                          else "text/plain"))

    def delete(self, name):
        self.bucket.blob(f"{self.prefix}/{name}").delete()
        self.existing_md5.pop(name, None)


def freshness_check(tier_data_dir, build_data_dir, requested):
    """SPY/AAPL last-bar freshness for the sp500 tier. Returns error or None."""
    max_stale = int(os.getenv("MAX_STALE_DAYS", "5"))
    today = datetime.now(timezone.utc).date()
    for symbol in os.getenv("SANITY_SYMBOLS", "SPY,AAPL").split(","):
        symbol = symbol.strip().upper()
        if not symbol or symbol not in requested:
            continue
        path = tier_data_dir / f"{symbol}.json"
        if not path.exists():
            path = build_data_dir / f"{symbol}.json"
        if not path.exists():
            return f"{symbol} requested but no file produced"
        candles = json.loads(path.read_text())["candles"]
        last = date.fromisoformat(candles[-1]["time"])
        age = (today - last).days
        print(f"freshness: {symbol} last daily bar {last} ({age}d old, "
              f"limit {max_stale}d)")
        if age > max_stale:
            return f"{symbol} last bar {last} is {age} days old"
    return None


def main(bucket=None, script_runner=None):
    script_runner = script_runner or run_script
    bucket_name = os.getenv("BUCKET", "watchlist101-charts-data")
    bucket_name = bucket_name.removeprefix("gs://").strip("/")
    prefix = os.getenv("PREFIX", PROD_PREFIX).strip("/")
    meta_prefix = os.getenv("META_PREFIX") or (
        "charts-data-meta" if prefix == PROD_PREFIX else f"{prefix}-meta")
    work = Path(os.getenv("WORK_DIR", "/tmp/producer-work"))
    dry_run = env_bool("PRODUCER_DRY_RUN")
    limit = os.getenv("SYMBOL_LIMIT") or None
    selected = select_tiers(os.getenv("TIERS"))
    if limit and prefix == PROD_PREFIX and not dry_run \
            and not env_bool("ALLOW_LIMITED_PUBLISH"):
        raise SystemExit(
            "Refusing to publish a SYMBOL_LIMIT run to the production "
            "prefix; use PREFIX=charts-data-test for pilots")
    print(f"bucket=gs://{bucket_name} prefix={prefix} meta={meta_prefix} "
          f"tiers={selected} dry_run={dry_run} limit={limit}")
    for sub in ("build/data", "build/tier-data", "build/reports",
                "build/tier-symbols", "previous/data", "previous-meta"):
        path = work / sub
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True, exist_ok=True)

    script_runner("sync_symbols.py", "--output", "build/symbols.txt",
                  cwd=work)
    universe = [line.strip() for line in
                (work / "build" / "symbols.txt").read_text().splitlines()
                if line.strip()]
    tiers_all = json.loads(
        (work / "build" / "tiers.json").read_text())["tiers"]
    tiers = apply_limit({n: tiers_all[n] for n in selected}, limit)
    full_run = selected == TIER_ORDER and not limit

    previous_count, existing_md5, bucket_symbols, blob_sizes = 0, {}, set(), {}
    if dry_run:
        print("dry run: skipping previous-snapshot download")
    else:
        bucket = bucket or bucket_client(bucket_name)
        # All-tiers runs download the full previous snapshot even when
        # SYMBOL_LIMIT caps fetching, so meta can be rebuilt by scan.
        wanted = None if selected == TIER_ORDER else {
            s for symbols in tiers.values() for s in symbols}
        (previous_count, existing_md5, bucket_symbols,
         blob_sizes) = download_previous(
            bucket, prefix, meta_prefix, work, wanted=wanted)
    seeded = seed_build_data(work)
    if dry_run:
        bucket_symbols = seeded
    index = MetaIndex(work, seeded, bucket_symbols, blob_sizes)
    publisher = None if dry_run else Publisher(
        bucket, prefix, meta_prefix, existing_md5)
    max_drop = float(os.getenv("MAX_COUNT_DROP_PCT", "10"))

    combined = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scope": {"tiers": selected, "limit": int(limit) if limit else None,
                  "prefix": prefix},
        "requested": 0, "succeeded": 0, "fresh_succeeded": 0,
        "failed": [], "carried": [], "tiers": {},
    }

    def write_combined():
        combined["failed"] = sorted(combined["failed"])
        combined["carried"] = sorted(combined["carried"])
        if combined["requested"]:
            combined["success_rate"] = (
                combined["succeeded"] / combined["requested"])
            combined["fresh_success_rate"] = (
                combined["fresh_succeeded"] / combined["requested"])
        (work / "build" / "fetch-report.json").write_text(
            json.dumps(combined, indent=2) + "\n")

    failed_tiers = []
    for name in TIER_ORDER:
        if name not in tiers:
            continue
        symbols = tiers[name]
        gate = tier_gate(name)
        print(f"\n=== tier {name}: {len(symbols)} symbols, "
              f"fresh-fetch gate {gate:.0%} ===", flush=True)
        symbols_file = work / "build" / "tier-symbols" / f"{name}.txt"
        symbols_file.write_text("\n".join(symbols) + "\n")
        tier_data = work / "build" / "tier-data" / name
        report_file = work / "build" / "reports" / f"{name}.json"
        fetch_args = ["--symbols-file", f"build/tier-symbols/{name}.txt",
                      "--output-dir", f"build/tier-data/{name}",
                      "--previous-dir", "previous/data",
                      "--retry-failed", "--min-success-rate", "0",
                      "--report-file", f"build/reports/{name}.json"]
        if env_bool("DAILY_ONLY"):
            fetch_args.append("--daily-only")
        error = None
        try:
            script_runner("fetch_snapshot.py", *fetch_args, cwd=work)
        except Exception as exc:  # noqa: BLE001 - tier fails, others run
            error = f"fetch crashed: {exc}"
        report = None
        if report_file.exists():
            report = json.loads(report_file.read_text())
        if report is None:
            error = error or "fetch produced no report"
            report = {"requested": len(symbols), "succeeded": 0,
                      "fresh_succeeded": 0, "failed": list(symbols),
                      "carried": [], "fresh_success_rate": 0.0}
        fresh_rate = report.get("fresh_success_rate", 0.0)
        tier_result = {
            "status": "failed", "gate": gate,
            "requested": report["requested"],
            "succeeded": report["succeeded"],
            "fresh_succeeded": report.get("fresh_succeeded", 0),
            "fresh_success_rate": fresh_rate,
            "failed": report["failed"], "carried": report["carried"],
            "elapsed_seconds": report.get("elapsed_seconds"),
        }
        if error is None and fresh_rate < gate:
            error = (f"fresh-fetch rate {fresh_rate:.1%} below "
                     f"gate {gate:.0%}")
        validated = {}
        if error is None and name == "sp500":
            error = freshness_check(tier_data, work / "build" / "data",
                                    set(symbols))
        if error is None:
            # Validate every file this tier produced before merging any.
            try:
                for path in sorted(tier_data.glob("*.json")):
                    entry, quote = validate_file(path)
                    if entry["symbol"] != path.stem:
                        raise ValueError(
                            f"{path.name}: payload symbol "
                            f"{entry['symbol']} != filename")
                    validated[path.stem] = (path, entry, quote)
            except Exception as exc:  # noqa: BLE001 - tier fails
                error = f"validation failed: {exc}"
        if error is None and not limit:
            previous_tier = {s for s in symbols if s in seeded}
            merged_tier = previous_tier | set(validated)
            if previous_tier:
                drop = 100.0 * (len(previous_tier) - len(merged_tier)) \
                    / len(previous_tier)
                print(f"tier file count: previous={len(previous_tier)} "
                      f"merged={len(merged_tier)} drop={drop:.1f}% "
                      f"(limit {max_drop}%)")
                if drop > max_drop:
                    error = f"tier file count dropped {drop:.1f}%"
        combined["requested"] += report["requested"]
        combined["succeeded"] += report["succeeded"]
        combined["fresh_succeeded"] += report.get("fresh_succeeded", 0)
        combined["failed"] += report["failed"]
        combined["carried"] += report["carried"]
        if error is not None:
            tier_result["error"] = error
            combined["tiers"][name] = tier_result
            write_combined()
            failed_tiers.append(name)
            print(f"TIER {name} FAILED GATE: {error} — publishing "
                  f"nothing for this tier; previous files stay. "
                  f"Continuing with later tiers.", flush=True)
            continue
        # Merge tier files into build/data, fold into meta index.
        merged_files = []
        for symbol, (path, entry, quote) in sorted(validated.items()):
            target = work / "build" / "data" / path.name
            tmp = target.with_suffix(".json.tmp")
            shutil.copyfile(path, tmp)
            tmp.replace(target)
            index.update(symbol, entry, quote)
            merged_files.append(target)
        index.write(work)
        tier_result["status"] = "dry-run" if dry_run else "published"
        combined["tiers"][name] = tier_result
        write_combined()
        if dry_run:
            print(f"tier {name}: dry run, {len(merged_files)} files "
                  f"merged locally, publish skipped")
        else:
            publisher.publish_tier(work, merged_files)
        print(f"tier {name} {tier_result['status']}: fresh {fresh_rate:.1%} "
              f"(gate {gate:.0%}), {len(report['failed'])} failed, "
              f"{len(report['carried'])} carried")

    cleanup_failed = False
    if full_run and not dry_run:
        stale = sorted(bucket_symbols - set(universe))
        final_count = len(index.entries) - len(
            [s for s in stale if s in index.entries])
        drop = (100.0 * (previous_count - final_count) / previous_count
                if previous_count else 0.0)
        print(f"\nglobal file count: previous={previous_count} "
              f"final={final_count} drop={drop:.1f}% (limit {max_drop}%)")
        if previous_count and drop > max_drop:
            cleanup_failed = True
            print("GLOBAL COUNT GATE: skipping deletions; "
                  "investigate before next run", flush=True)
        elif stale:
            for symbol in stale:
                publisher.delete(f"{symbol}.json")
                index.remove(symbol)
                local = work / "build" / "data" / f"{symbol}.json"
                if local.exists():
                    local.unlink()
            print(f"cleanup: deleted {len(stale)} unmatched objects")
            index.write(work)
            publisher.upload(work / "build" / "data" / "quotes.json",
                             "quotes.json")
    if not dry_run:
        write_combined()
        publisher.publish_meta(work)
    print("\n=== summary ===")
    for name in TIER_ORDER:
        if name in combined["tiers"]:
            r = combined["tiers"][name]
            print(f"  {name}: {r['status']} fresh "
                  f"{r['fresh_succeeded']}/{r['requested']} "
                  f"({r['fresh_success_rate']:.1%}, gate {r['gate']:.0%})")
    if failed_tiers or cleanup_failed:
        print(f"producer run finished WITH FAILURES: "
              f"tiers={failed_tiers} cleanup_failed={cleanup_failed}")
        return 1
    print("producer run complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
