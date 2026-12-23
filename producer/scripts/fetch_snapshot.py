#!/usr/bin/env python3
"""Fetch normalized OHLCV snapshot files, preserving prior intraday archives.

Batch mode: yf.download() in chunks of CHUNK symbols per interval
(daily 10y, 5m 60d, 1h 730d). At the expanded ~3,650-symbol universe
the old one-ticker-at-a-time loop would take hours and invite Yahoo
429s; batching brings a full refresh to tens of minutes and the
scheduled daily-only refresh to ~10 minutes. Symbols missing from a
batch get one sequential fallback attempt, then carry forward their
last good snapshot if one exists.

Yahoo leaves the newest session's daily close blank (NaN) for hours
after the close, which covers the 03:17 UTC run: that row was dropped,
so files (and quotes.json, built from them) ended a session early.
Such a close is filled from Yahoo's spark metadata (regularMarketPrice,
the official close), see fill_blank_closes().
"""
import argparse
import json
import random
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

ALIASES = {"BF.B": "BF-B", "BRK.B": "BRK-B", "SQ": "XYZ"}
UP, DOWN = "rgba(38,166,154,0.5)", "rgba(239,83,80,0.5)"
CHUNK = 100
SPARK_URL = "https://query1.finance.yahoo.com/v7/finance/spark"
SPARK_BATCH = 20  # Yahoo's limit per call
SPARK_TIMEOUT = 15
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def yahoo_symbol(symbol):
    # Yahoo writes share classes with a hyphen (BRK-B, HEI-A); our
    # files keep the dataset dot form (BRK.B). Foreign exchange
    # suffixes keep their dot (005930.KS, NESN.SW).
    if symbol in ALIASES:
        return ALIASES[symbol]
    base, dot, suffix = symbol.rpartition(".")
    if dot and len(suffix) == 1:
        return f"{base}-{suffix}"
    return symbol


def as_utc_epoch(value):
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    else:
        stamp = stamp.tz_convert("UTC")
    return int(stamp.timestamp())


def quantize(price):
    """Round adaptively so sub-cent crypto prices don't collapse to 0.0."""
    if price >= 1:
        return round(price, 2)
    if price >= 0.01:
        return round(price, 4)
    if price >= 0.0001:
        return round(price, 6)
    return round(price, 8)


def clean_ohlc(o, h, l, c):
    try:
        o, h, l, c = float(o), float(h), float(l), float(c)
    except (TypeError, ValueError):
        return None
    if not (o > 0 and h > 0 and l > 0 and c > 0):
        return None
    if any(v != v or v in (float("inf"), float("-inf")) for v in (o, h, l, c)):
        return None
    qo, qh, ql, qc = quantize(o), quantize(h), quantize(l), quantize(c)
    if not (qo > 0 and qh > 0 and ql > 0 and qc > 0):
        return None
    return qo, qh, ql, qc


def frame_rows(frame):
    """Yield (timestamp, o, h, l, c, volume) for valid rows of a frame.

    Vectorized column extraction: iterrows() over ~11k bars/symbol is
    the bottleneck at 3,650 symbols, this is ~50x faster.
    """
    if frame is None or frame.empty:
        return
    try:
        frame = frame.copy()
        frame.columns = [c[0] if isinstance(c, tuple) else c
                         for c in frame.columns]
        opens = frame["Open"].to_numpy(dtype=float)
        highs = frame["High"].to_numpy(dtype=float)
        lows = frame["Low"].to_numpy(dtype=float)
        closes = frame["Close"].to_numpy(dtype=float)
        volumes = (frame["Volume"].to_numpy(dtype=float)
                   if "Volume" in frame else [0.0] * len(frame))
    except Exception:
        return
    for timestamp, o, h, l, c, volume in zip(
            frame.index, opens, highs, lows, closes, volumes):
        cleaned = clean_ohlc(o, h, l, c)
        if cleaned is None:
            continue
        try:
            volume = int(volume or 0)
        except (TypeError, ValueError):
            volume = 0
        yield timestamp, cleaned, volume


def intraday_bars(frame):
    return [{"time": as_utc_epoch(ts), "open": o, "high": h, "low": l,
             "close": c, "volume": volume}
            for ts, (o, h, l, c), volume in frame_rows(frame)]


def daily_bars(frame):
    candles, vols = [], []
    for ts, (o, h, l, c), volume in frame_rows(frame):
        day = pd.Timestamp(ts).strftime("%Y-%m-%d")
        candles.append({"time": day, "open": o, "high": h,
                        "low": l, "close": c})
        vols.append({"time": day, "value": volume,
                     "color": UP if c >= o else DOWN})
    return candles, vols


def merge(old, new):
    by_time = {item["time"]: item for item in (old or [])}
    by_time.update({item["time"]: item for item in (new or [])})
    return [by_time[key] for key in sorted(by_time)]


def previous(path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def positive(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if 0 < value < float("inf") else None  # NaN fails both


def blank_last_close(frame):
    """Position of the newest traded row when its Close is blank, else
    None. A batch's index is the union of its symbols' sessions, so rows
    after a symbol's newest session are all NaN: skipped."""
    if frame is None or frame.empty:
        return None
    try:
        columns = [c[0] if isinstance(c, tuple) else c for c in frame.columns]
        values = {name: frame.iloc[:, columns.index(name)].to_numpy(dtype=float)
                  for name in ("Open", "High", "Low", "Close")}
    except Exception:
        return None
    for pos in range(len(frame) - 1, -1, -1):
        if any(positive(values[name][pos]) for name in values):
            return None if positive(values["Close"][pos]) else pos
    return None


def spark_meta(yahoo_symbols):
    """{yahoo_symbol: meta} from Yahoo's spark endpoint, 20 symbols a
    call. A failed call only leaves its symbols out (their blank row is
    dropped, as before)."""
    metas = {}
    for start in range(0, len(yahoo_symbols), SPARK_BATCH):
        chunk = yahoo_symbols[start:start + SPARK_BATCH]
        try:
            resp = requests.get(
                SPARK_URL,
                params={"symbols": ",".join(chunk), "range": "1d", "interval": "1d"},
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=SPARK_TIMEOUT)
            resp.raise_for_status()
            results = (resp.json().get("spark") or {}).get("result") or []
        except Exception as exc:  # noqa: BLE001 - these symbols keep the old behaviour
            print(f"spark meta failed for {chunk[0]}.. ({len(chunk)}): {exc}")
            continue
        for item in results:
            response = (item.get("response") or [None])[0] or {}
            if isinstance(response.get("meta"), dict):
                metas[item.get("symbol")] = response["meta"]
    return metas


def fill_last_close(frame, pos, meta):
    """A copy of frame with row pos's blank close filled from spark meta
    when meta's regularMarketTime falls on that row's date (exchange
    time); else frame itself."""
    if not isinstance(meta, dict):
        return frame
    price = positive(meta.get("regularMarketPrice"))
    at = meta.get("regularMarketTime")
    if not price or not isinstance(at, (int, float)):
        return frame
    offset = meta.get("gmtoffset") if isinstance(meta.get("gmtoffset"), (int, float)) else 0
    session = datetime.fromtimestamp(at + offset, timezone.utc).strftime("%Y-%m-%d")
    if pd.Timestamp(frame.index[pos]).strftime("%Y-%m-%d") != session:
        return frame
    frame = frame.copy()
    frame.columns = [c[0] if isinstance(c, tuple) else c for c in frame.columns]
    row = frame.iloc[pos]
    pick = lambda fn, *values: fn(v for v in map(positive, values) if v)
    fills = {
        "Close": price,
        "Open": positive(row.get("Open")) or price,
        "High": pick(max, row.get("High"), meta.get("regularMarketDayHigh"), price),
        "Low": pick(min, row.get("Low"), meta.get("regularMarketDayLow"), price),
    }
    for name, value in fills.items():
        if name in frame.columns:
            frame.iat[pos, frame.columns.get_loc(name)] = value
    return frame


def fill_blank_closes(frames):
    """Fill blank newest daily closes in {yahoo_symbol: frame} in place;
    returns how many were filled."""
    blanks = {}
    for key, frame in frames.items():
        pos = blank_last_close(frame)
        if pos is not None:
            blanks[key] = pos
    if not blanks:
        return 0
    metas = spark_meta(sorted(blanks))
    filled = 0
    for key, pos in blanks.items():
        frame = fill_last_close(frames[key], pos, metas.get(key))
        if frame is not frames[key]:
            frames[key] = frame
            filled += 1
    print(f"blank newest daily close: {filled}/{len(blanks)} filled from spark meta")
    return filled


def download_chunk(yahoo_symbols, period, interval):
    """One batched download; returns {yahoo_symbol: frame}. Retries once."""
    last_exc = None
    for attempt in range(2):
        try:
            frame = yf.download(
                yahoo_symbols, period=period, interval=interval,
                group_by="ticker", auto_adjust=False, threads=True,
                progress=False)
            if frame is None or frame.empty:
                raise RuntimeError("empty batch response")
            if len(yahoo_symbols) == 1:
                return {yahoo_symbols[0]: frame}
            return {sym: frame[sym] for sym in yahoo_symbols
                    if sym in frame.columns.get_level_values(0)}
        except Exception as exc:  # noqa: BLE001 - retry, then surface
            last_exc = exc
            time.sleep(10 + random.uniform(0, 5))
    raise RuntimeError(f"batch {period}/{interval} failed: {last_exc}")


def fetch_chunk(symbols, intraday_symbols):
    """Return {symbol: (candles, vols, bars5m, bars1h)} for a chunk.

    Intraday is downloaded only for intraday_symbols: all symbols on a
    full run, or just the ones with no prior snapshot on a daily-only
    run (new universe members get their intraday archive immediately
    instead of waiting for a manual full refresh).
    """
    yahoo = [yahoo_symbol(s) for s in symbols]
    daily = download_chunk(yahoo, "10y", "1d")
    fill_blank_closes(daily)
    intra = [yahoo_symbol(s) for s in symbols if s in intraday_symbols]
    five = download_chunk(intra, "60d", "5m") if intra else {}
    hourly = download_chunk(intra, "730d", "1h") if intra else {}
    results = {}
    for symbol in symbols:
        key = yahoo_symbol(symbol)
        candles, vols = daily_bars(daily.get(key))
        if len(candles) < 10:
            continue
        results[symbol] = (candles, vols,
                           intraday_bars(five.get(key)),
                           intraday_bars(hourly.get(key)))
    return results


def fetch_single(symbol, include_intraday):
    """Sequential fallback for symbols a batch missed."""
    ticker = yf.Ticker(yahoo_symbol(symbol))
    frames = {yahoo_symbol(symbol): ticker.history(
        period="10y", interval="1d", auto_adjust=False)}
    fill_blank_closes(frames)
    candles, vols = daily_bars(frames[yahoo_symbol(symbol)])
    if len(candles) < 10:
        raise RuntimeError(f"too few daily bars ({len(candles)})")
    five = hourly = []
    if include_intraday:
        try:
            five = intraday_bars(ticker.history(
                period="60d", interval="5m", auto_adjust=False))
        except Exception:
            pass
        try:
            hourly = intraday_bars(ticker.history(
                period="730d", interval="1h", auto_adjust=False))
        except Exception:
            pass
    return candles, vols, five, hourly


def write_payload(output_dir, symbol, candles, vols, fresh5m, fresh1h, prior):
    payload = {"symbol": symbol, "source": "yfinance",
               "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "candles": candles, "vols": vols,
               "bars5m": merge(prior.get("bars5m"), fresh5m),
               "bars1h": merge(prior.get("bars1h"), fresh1h)}
    target = output_dir / f"{symbol}.json"
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, separators=(",", ":")))
    temporary.replace(target)
    return payload


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbols-file", default="build/symbols.txt")
    parser.add_argument("--output-dir", default="build/data")
    parser.add_argument("--previous-dir", default="previous/data")
    parser.add_argument("--daily-only", action="store_true")
    parser.add_argument("--limit", type=int)
    # Standalone gate on published rate (fresh + carried). Tiered runs
    # pass --min-success-rate 0 and gate per tier on fresh_success_rate
    # in run_producer.py, so one tier's failures cannot block others.
    parser.add_argument("--min-success-rate", type=float, default=0.90)
    parser.add_argument("--retry-failed", action="store_true",
                        help="sequential fallback pass over batch misses")
    parser.add_argument("--chunk", type=int, default=CHUNK)
    parser.add_argument("--report-file", default="build/fetch-report.json",
                        help="per-tier runs write build/reports/<tier>.json")
    args = parser.parse_args()
    symbols = [line.strip().upper() for line in
               Path(args.symbols_file).read_text().splitlines()
               if line.strip() and not line.startswith("#")]
    if args.limit:
        symbols = symbols[:args.limit]
    if not symbols:
        raise SystemExit("No symbols supplied.")
    output_dir, previous_dir = Path(args.output_dir), Path(args.previous_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    include_intraday = not args.daily_only
    if include_intraday:
        intraday_symbols = set(symbols)
    else:
        intraday_symbols = {
            s for s in symbols
            if not (previous_dir / f"{s}.json").exists()}
        if intraday_symbols:
            print(f"Daily-only run: {len(intraday_symbols)} new symbols "
                  "also get intraday archives")
    started = time.time()
    done, carried, missing = set(), [], []

    chunks = [symbols[i:i + args.chunk]
              for i in range(0, len(symbols), args.chunk)]
    for number, chunk in enumerate(chunks, 1):
        try:
            results = fetch_chunk(chunk, intraday_symbols)
        except Exception as exc:  # noqa: BLE001 - whole chunk to fallback
            print(f"chunk {number}/{len(chunks)} batch failed: {exc}")
            results = {}
        for symbol, (candles, vols, five, hourly) in results.items():
            prior = previous(previous_dir / f"{symbol}.json")
            write_payload(output_dir, symbol, candles, vols, five, hourly, prior)
            done.add(symbol)
        missing.extend(s for s in chunk if s not in results)
        print(f"chunk {number}/{len(chunks)}: {len(results)}/{len(chunk)} ok, "
              f"{len(done)}/{len(symbols)} total, "
              f"{time.time() - started:.0f}s elapsed", flush=True)
        if number < len(chunks):
            time.sleep(2)

    if missing and args.retry_failed:
        print(f"Sequential fallback for {len(missing)} batch misses...")
        still_missing = []
        for symbol in missing:
            try:
                candles, vols, five, hourly = fetch_single(
                    symbol, symbol in intraday_symbols)
                prior = previous(previous_dir / f"{symbol}.json")
                write_payload(output_dir, symbol, candles, vols,
                              five, hourly, prior)
                done.add(symbol)
            except Exception as exc:  # noqa: BLE001 - record and continue
                print(f"  {symbol} FAILED: {exc}")
                still_missing.append(symbol)
            time.sleep(0.5)
        missing = still_missing

    failed = []
    for symbol in missing:
        prior = previous(previous_dir / f"{symbol}.json")
        if isinstance(prior.get("candles"), list) and len(prior["candles"]) >= 10:
            target = output_dir / f"{symbol}.json"
            temporary = target.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(prior, separators=(",", ":")))
            temporary.replace(target)
            carried.append(symbol)
            done.add(symbol)
        else:
            failed.append(symbol)

    rate = len(done) / len(symbols)
    fresh = len(done) - len(carried)
    report = {"requested": len(symbols), "succeeded": len(done),
              "fresh_succeeded": fresh,
              "failed": sorted(failed), "carried": sorted(carried),
              "success_rate": rate,
              "fresh_success_rate": fresh / len(symbols),
              "elapsed_seconds": round(time.time() - started)}
    report_path = Path(args.report_file)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "failed"}))
    print(f"failed ({len(failed)}): {sorted(failed)[:50]}")
    if rate < args.min_success_rate:
        raise SystemExit(f"success rate {rate:.1%} is below {args.min_success_rate:.1%}")


if __name__ == "__main__":
    main()
