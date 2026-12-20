#!/usr/bin/env python3
"""Validate generated snapshot files before they are ever published.

Standalone use validates a whole snapshot directory and writes
manifest.json + quotes.json. run_producer.py imports validate_file()
to validate one tier's files at a time and maintain manifest/quotes
incrementally, instead of rescanning the whole ~4.6 GB snapshot after
every tier.
"""
import argparse
import hashlib
import json
from pathlib import Path

REQUIRED = {"symbol", "source", "fetched", "candles", "vols", "bars5m", "bars1h"}

def valid_bar(bar, time_type):
    return (isinstance(bar, dict) and isinstance(bar.get("time"), time_type)
            and all(isinstance(bar.get(k), (int, float)) and bar[k] > 0
                    for k in ("open", "high", "low", "close")))

def validate_file(path):
    """Validate one symbol file; return (manifest entry, quote pair).

    Raises ValueError on any shape problem. The manifest entry matches
    the historical manifest.json format exactly.
    """
    raw = path.read_bytes()
    payload = json.loads(raw)
    missing = REQUIRED - set(payload)
    if missing or not payload["candles"] or not all(
            valid_bar(x, str) for x in payload["candles"]):
        raise ValueError(f"missing={sorted(missing)} or invalid daily bars")
    if not all(valid_bar(x, int) for x in payload["bars5m"] + payload["bars1h"]):
        raise ValueError("invalid intraday bars")
    closes = [x["close"] for x in payload["candles"]]
    quote = [closes[-1], closes[-2] if len(closes) > 1 else closes[-1]]
    entry = {"symbol": payload["symbol"], "file": path.name,
             "bytes": len(raw),
             "sha256": hashlib.sha256(raw).hexdigest(),
             "daily_bars": len(payload["candles"])}
    return entry, quote

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="build/data")
    parser.add_argument("--manifest", default="build/manifest.json")
    args = parser.parse_args()
    data_dir = Path(args.data_dir)
    errors, files, quotes = [], [], {}
    for path in sorted(data_dir.glob("*.json")):
        if path.name == "quotes.json":
            continue
        try:
            entry, quote = validate_file(path)
            quotes[entry["symbol"]] = quote
            files.append(entry)
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    if errors or not files:
        raise SystemExit("Snapshot validation failed:\n" + "\n".join(errors or ["no JSON files"]))
    manifest = Path(args.manifest)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"schema_version": 1, "symbols": len(files), "files": files},
                                   indent=2, sort_keys=True) + "\n")
    (data_dir / "quotes.json").write_text(json.dumps(quotes, separators=(",", ":")) + "\n")
    print(f"Validated {len(files)} files, wrote {manifest} and quotes.json")

if __name__ == "__main__":
    main()
