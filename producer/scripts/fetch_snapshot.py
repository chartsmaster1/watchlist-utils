#!/usr/bin/env python3
"""Fetch normalized OHLCV snapshot files, preserving prior intraday archives.

Batch mode: yf.download() in chunks of CHUNK symbols per interval
(daily, 5m 60d, 1h 730d). At the expanded ~3,650-symbol universe
the old one-ticker-at-a-time loop would take hours and invite Yahoo
429s; batching brings a full refresh to tens of minutes and the
scheduled daily-only refresh to ~10 minutes. Symbols missing from a
batch get one sequential fallback attempt, then carry forward their
last good snapshot if one exists.

Daily bars are incremental: a symbol with a usable previous file gets
a short WINDOW (1mo) that replaces the prior candles/vols from the
window's first date on. Yahoo's daily history is split-adjusted even
with auto_adjust=False, so appending across a split (or a
dividend/data revision) would leave a cliff in the chart. A symbol
therefore takes the full FULL_PERIOD (10y) path, batched after the
incremental pass, when it has no or too few prior candles, its window
has a stock split, is empty or ends before the prior file, or an
overlapping close differs by more than CLOSE_TOLERANCE; --full-daily
(run_producer.py: FULL_DAILY, weekly by default) sends every symbol.

Intraday archives are incremental the same way (5m: 5d instead of
60d, 1h: 1mo instead of 730d, first bar dropped as a range can start
mid-bar), merged into the prior bars as before. A window that does
not overlap the prior archive or changes an overlapping close sends
the symbol to the full path, which refetches 60d/730d; so do the
daily reasons above (a split adjusts intraday history too).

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
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

ALIASES = {"BF.B": "BF-B", "BRK.B": "BRK-B", "SQ": "XYZ"}
UP, DOWN = "rgba(38,166,154,0.5)", "rgba(239,83,80,0.5)"
CHUNK = 100
FULL_PERIOD = "10y"
FULL_YEARS = 10  # FULL_PERIOD, for trimming incrementally merged history
WINDOW = "1mo"
MIN_BARS = 10
MIN_PRIOR_CANDLES = 30  # fewer: refetch fully, the short history is cheap
MIN_OVERLAP = 3  # comparable closes the window must share with the prior
CLOSE_TOLERANCE = 0.005
# (payload key, interval, full period, incremental window)
INTRADAY = (("bars5m", "5m", "60d", "5d"), ("bars1h", "1h", "730d", "1mo"))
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


def price_step(price):
    """quantize()'s rounding step at this price."""
    if price >= 1:
        return 0.01
    if price >= 0.01:
        return 0.0001
    if price >= 0.0001:
        return 0.000001
    return 0.00000001


def usable_prior(prior):
    candles, vols = prior.get("candles"), prior.get("vols")
    if not (isinstance(candles, list) and isinstance(vols, list)
            and len(candles) >= MIN_PRIOR_CANDLES
            and len(vols) == len(candles)):
        return False
    try:
        return all(c["time"] == v["time"] and positive(c["close"])
                   for c, v in zip(candles, vols))
    except (KeyError, TypeError):
        return False


def has_split(frame):
    """True when the window's Stock Splits column (actions=True) has one."""
    if frame is None or frame.empty:
        return False
    columns = [c[0] if isinstance(c, tuple) else c for c in frame.columns]
    if "Stock Splits" not in columns:
        return False
    splits = frame.iloc[:, columns.index("Stock Splits")].to_numpy(dtype=float)
    return bool(((splits != 0) & (splits == splits)).any())  # NaN != NaN


def full_history_start(today=None):
    """Oldest date a FULL_PERIOD fetch run today returns (YYYY-MM-DD)."""
    today = pd.Timestamp(today or datetime.now(timezone.utc).date())
    return (today - pd.DateOffset(years=FULL_YEARS)).strftime("%Y-%m-%d")


def incremental_daily(prior, frame, start):
    """Merge a WINDOW frame into prior candles/vols.

    Returns ((candles, vols), None), or (None, reason) when the symbol
    must be refetched in full. The window is authoritative for its
    whole date range, exactly as a full fetch would be: prior bars from
    the window's first date on are replaced, so a session Yahoo drops
    (a blank close) or adds back (a gap) matches the full history. The
    prior's newest bar is never compared (it may be a partial session:
    crypto's UTC day, Asia mid-session); the window overwrites it.
    """
    if has_split(frame):
        return None, "split in window"
    candles, vols = daily_bars(frame)
    if not candles:
        return None, "empty window"
    last_old = prior["candles"][-1]["time"]
    first_new = candles[0]["time"]
    if candles[-1]["time"] < last_old:
        return None, "window ends before prior"
    old_close = {c["time"]: c["close"] for c in prior["candles"]
                 if first_new <= c["time"] < last_old}
    compared = 0
    for c in candles:
        old = old_close.get(c["time"])
        if old is None:
            continue
        if abs(c["close"] - old) > max(CLOSE_TOLERANCE * old, price_step(old)) + 1e-12:
            return None, "close changed"
        compared += 1
    if compared < MIN_OVERLAP:
        return None, "no overlap"
    return ([c for c in prior["candles"] if start <= c["time"] < first_new] + candles,
            [v for v in prior["vols"] if start <= v["time"] < first_new] + vols), None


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


def download_chunk(yahoo_symbols, period, interval, actions=False):
    """One batched download; returns {yahoo_symbol: frame}. Retries once."""
    last_exc = None
    for attempt in range(2):
        try:
            frame = yf.download(
                yahoo_symbols, period=period, interval=interval,
                group_by="ticker", auto_adjust=False, actions=actions,
                threads=True, progress=False)
            if frame is None or frame.empty:
                raise RuntimeError("empty batch response")
            # group_by="ticker" keys columns by symbol even for a
            # one-symbol batch; a flat frame belongs to that symbol.
            if isinstance(frame.columns, pd.MultiIndex):
                tickers = set(frame.columns.get_level_values(0))
                return {sym: frame[sym] for sym in yahoo_symbols
                        if sym in tickers}
            return {yahoo_symbols[0]: frame} if len(yahoo_symbols) == 1 else {}
        except Exception as exc:  # noqa: BLE001 - retry, then surface
            last_exc = exc
            time.sleep(10 + random.uniform(0, 5))
    raise RuntimeError(f"batch {period}/{interval} failed: {last_exc}")


def daily_frames(symbols, period, actions=False):
    """{yahoo_symbol: daily frame}, newest blank closes filled."""
    frames = download_chunk([yahoo_symbol(s) for s in symbols],
                            period, "1d", actions=actions)
    fill_blank_closes(frames)
    return frames


def intraday(symbols, short=False):
    """{symbol: {"bars5m": [...], "bars1h": [...]}}, the incremental
    windows when short, else the full periods. Downloaded only for
    intraday symbols: all symbols on a full run, or just the ones with
    no prior snapshot on a daily-only run (new universe members get
    their intraday archive immediately instead of waiting for a manual
    full refresh).
    """
    if not symbols:
        return {}
    yahoo = [yahoo_symbol(s) for s in symbols]
    out = {s: {} for s in symbols}
    for key, interval, full, window in INTRADAY:
        frames = download_chunk(yahoo, window if short else full, interval)
        for s in symbols:
            out[s][key] = intraday_bars(frames.get(yahoo_symbol(s)))
    return out


def incremental_intraday(prior_bars, bars):
    """None when the window's bars can be merged into prior_bars as a
    full-period fetch would be, else the reason to refetch in full."""
    prior_bars = prior_bars if isinstance(prior_bars, list) else []
    if not bars or not prior_bars:
        # Nothing new, or no archive to line up with: merge as is. Some
        # symbols (ANRO, ARDT, AS) get no 1h bars from Yahoo for 730d
        # but do for 1mo; the weekly full refresh backfills the rest.
        return None
    last_old = prior_bars[-1]["time"]
    if bars[0]["time"] > last_old:
        return "gap"
    if bars[-1]["time"] < last_old:
        return "window ends before prior"
    old_close = {}
    for b in reversed(prior_bars):  # merge() keeps bars sorted
        if b["time"] < bars[0]["time"]:
            break
        if b["time"] < last_old:
            old_close[b["time"]] = b["close"]
    compared = 0
    for b in bars:
        old = old_close.get(b["time"])
        if old is None:
            continue
        if abs(b["close"] - old) > max(CLOSE_TOLERANCE * old, price_step(old)) + 1e-12:
            return "close changed"
        compared += 1
    return None if compared >= MIN_OVERLAP else "no overlap"


def fetch_single(symbol, include_intraday):
    """Sequential fallback for symbols a batch missed."""
    ticker = yf.Ticker(yahoo_symbol(symbol))
    frames = {yahoo_symbol(symbol): ticker.history(
        period=FULL_PERIOD, interval="1d", auto_adjust=False)}
    fill_blank_closes(frames)
    candles, vols = daily_bars(frames[yahoo_symbol(symbol)])
    if len(candles) < MIN_BARS:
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
    parser.add_argument("--full-daily", action="store_true",
                        help=f"fetch the full history ({FULL_PERIOD} daily, "
                             "60d 5m, 730d 1h) for every symbol instead of "
                             "incremental windows")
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
    paths, intraday_paths, full_reasons = Counter(), Counter(), Counter()
    full_queue = {}
    start = full_history_start()

    def queue_full(symbol, reason):
        full_queue[symbol] = reason
        full_reasons[reason] += 1

    def chunked(items):
        return [items[i:i + args.chunk] for i in range(0, len(items), args.chunk)]

    def progress(label, number, total, ok, size):
        print(f"{label} chunk {number}/{total}: {ok}/{size} ok, "
              f"{len(done)}/{len(symbols)} total, "
              f"{time.time() - started:.0f}s elapsed", flush=True)
        time.sleep(2)

    if args.full_daily:
        print(f"Full refresh: full history for all {len(symbols)} symbols")
    candidates = []
    for symbol in symbols:
        if args.full_daily:
            queue_full(symbol, "full refresh requested")
        elif (previous_dir / f"{symbol}.json").exists():
            candidates.append(symbol)
        else:
            queue_full(symbol, "no prior file")

    # Incremental pass: a WINDOW of daily bars (and the short intraday
    # windows) merged into the prior file.
    chunks = chunked(candidates)
    for number, chunk in enumerate(chunks, 1):
        try:
            frames = daily_frames(chunk, WINDOW, actions=True)
            intra = intraday([s for s in chunk if s in intraday_symbols],
                             short=True)
        except Exception as exc:  # noqa: BLE001 - whole chunk to full pass
            print(f"window chunk {number}/{len(chunks)} batch failed: {exc}")
            for symbol in chunk:
                queue_full(symbol, "window batch failed")
            progress("window", number, len(chunks), 0, len(chunk))
            continue
        ok = 0
        for symbol in chunk:
            prior = previous(previous_dir / f"{symbol}.json")
            if not usable_prior(prior):
                reason = "too few prior candles"
            elif yahoo_symbol(symbol) not in frames:
                reason = "missing from window batch"
            else:
                daily, reason = incremental_daily(
                    prior, frames[yahoo_symbol(symbol)], start)
            # A short window's first intraday bar can be cut off at the
            # range start (APO 1h: open moved, volume 0); the prior has it.
            bars = {key: b[1:] for key, b in intra.get(symbol, {}).items()}
            for key in bars:
                if not reason:
                    why = incremental_intraday(prior.get(key), bars[key])
                    reason = f"{key} {why}" if why else None
            if reason:
                queue_full(symbol, reason)
                continue
            write_payload(output_dir, symbol, *daily, bars.get("bars5m", []),
                          bars.get("bars1h", []), prior)
            done.add(symbol)
            paths["incremental"] += 1
            intraday_paths["incremental"] += bool(bars)
            ok += 1
        progress("window", number, len(chunks), ok, len(chunk))

    # Full pass: FULL_PERIOD (and full intraday periods) for everything
    # the windows could not update, still batched.
    queued = [s for s in symbols if s in full_queue]
    for reason, count in full_reasons.most_common():
        names = [s for s in queued if full_queue[s] == reason]
        print(f"full fetch: {count} {reason}: "
              + " ".join(names[:10]) + (" ..." if count > 10 else ""))
    chunks = chunked(queued)
    for number, chunk in enumerate(chunks, 1):
        try:
            frames = daily_frames(chunk, FULL_PERIOD)
            intra = intraday([s for s in chunk if s in intraday_symbols])
        except Exception as exc:  # noqa: BLE001 - whole chunk to fallback
            print(f"full chunk {number}/{len(chunks)} batch failed: {exc}")
            frames, intra = {}, {}
        ok = 0
        for symbol in chunk:
            candles, vols = daily_bars(frames.get(yahoo_symbol(symbol)))
            if len(candles) < MIN_BARS:
                missing.append(symbol)
                continue
            bars = intra.get(symbol, {})
            prior = previous(previous_dir / f"{symbol}.json")
            write_payload(output_dir, symbol, candles, vols,
                          bars.get("bars5m", []), bars.get("bars1h", []), prior)
            done.add(symbol)
            paths["full"] += 1
            intraday_paths["full"] += bool(bars)
            ok += 1
        progress("full", number, len(chunks), ok, len(chunk))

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
                paths["fallback"] += 1
                intraday_paths["full"] += symbol in intraday_symbols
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
              "daily_paths": {key: paths[key] for key in
                              ("incremental", "full", "fallback")},
              "intraday_paths": {key: intraday_paths[key] for key in
                                 ("incremental", "full")},
              "full_reasons": dict(full_reasons.most_common()),
              "elapsed_seconds": round(time.time() - started)}
    report_path = Path(args.report_file)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    print(f"daily paths: {paths['incremental']} incremental ({WINDOW}), "
          f"{paths['full']} full ({FULL_PERIOD}), "
          f"{paths['fallback']} sequential fallback; intraday paths: "
          f"{intraday_paths['incremental']} incremental, "
          f"{intraday_paths['full']} full")
    print(json.dumps({k: v for k, v in report.items() if k != "failed"}))
    print(f"failed ({len(failed)}): {sorted(failed)[:50]}")
    if rate < args.min_success_rate:
        raise SystemExit(f"success rate {rate:.1%} is below {args.min_success_rate:.1%}")


if __name__ == "__main__":
    main()
