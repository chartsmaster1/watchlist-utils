#!/usr/bin/env python3
"""Build the chart data universe.

Every list Watchlist101 shows on its chart pages, read live from
data.watchlist101.com (index/sector/ETF-group constituents, the
top-100 ETFs by market cap, and the top-500 non-stablecoin coins),
plus any manual additions in producer/extra_symbols.txt.

History: in watchlist-charts this unioned in the dismantled charts
app's priceSymbols (app/markets.js). Measured 2026-12-20, markets.js
contributed 34 symbols beyond the datasets below, and all 34 were
Top-100-World foreign listings; adding "top100_world" to
FULL_DATASETS reproduces the exact same 3,802-symbol universe
(markets 3,792 + datasets 3,768, union 3,802) with no markets.js.

This is the test universe for replacing Watchlist101's TradingView
widgets with our own Lightweight Charts + data feed: if a ticker can
appear in a Watchlist101 list, its OHLCV file should exist here.
Arbitrary user-added / earnings tickers outside these lists are NOT
covered by precomputation; they need the on-demand fetch endpoint.

Coin tickers arrive as BTCUSD and are normalized to the Yahoo/charts
form BTC-USD. Dot tickers (BRK.B) keep their dot; the fetcher aliases
them to Yahoo's hyphen form.

The universe is also partitioned into priority tiers (tiers.json),
fetched and published independently by run_producer.py so problems in
low-market-cap names or obscure coins cannot block higher-cap data:

  sp500          SPY + spy dataset constituents, dataset order
  equities_rest  every other equity/ETF, alphabetical
  crypto_top100  first 100 coins by dataset (market-cap) order
  crypto_rest    remaining coins, dataset order

Tiers partition the universe exactly: no overlaps, counts sum to the
universe total. extra_symbols.txt entries land in crypto_rest when
-USD suffixed, else equities_rest (unless already in a higher tier).
"""
import argparse
import json
import os
import re
import time
from pathlib import Path

DATA_BASE = os.getenv("WATCHLIST_DATA_BASE", "https://data.watchlist101.com/data")
EXTRA_FILE = Path(__file__).resolve().parent.parent / "extra_symbols.txt"
SYMBOL_RE = re.compile(r'"([A-Z0-9.\-]{1,12})"')
VALID_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")

# Datasets whose every row is a Watchlist101 list member.
FULL_DATASETS = [
    "spy", "dia", "nasdaq", "qqq", "russell_1000", "russell_2000",
    "schd", "berkshire", "mdy", "spsm", "arkk",
    "arkf", "arkg", "arkq", "arkw", "arkx",
    "smh", "soxx", "xbi", "kre", "iyr", "gdx", "icln",
    "divaristocrats", "top100_us", "top100_world",
]
# The funds behind the constituent lists are chart symbols too.
FUND_TICKERS = {"SPY", "DIA", "QQQ", "IWM", "IWB", "SCHD", "MDY",
                "SPSM", "ARKK", "ARKF", "ARKG", "ARKQ", "ARKW", "ARKX",
                "SMH", "SOXX", "XBI", "KRE", "IYR", "GDX", "ICLN"}
ETF_TOP_N = 100     # HomePage shows top-100 ETFs by market cap
COIN_TOP_N = 500    # HomePage coin list: top 500, stablecoins removed
# Coins TradingView doesn't support / delisted (CryptoWatch dropList).
COIN_DROP = {"MIOTAUSD", "BORAUSD", "$MICROUSD", "BTWUSD", "RWUSD",
             "RAINUSD", "GROWUSD", "DHNUSD", "PEARLUSD"}


def fetch_json(name):
    url = f"{DATA_BASE}/{name}.json"
    last_exc = None
    for attempt in range(4):
        try:
            import requests
            response = requests.get(url, timeout=60, headers={
                "User-Agent": "watchlist-utils-producer/1.0"})
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001 - retry, then surface
            last_exc = exc
            time.sleep(2 ** attempt)
    raise RuntimeError(f"could not fetch {url}: {last_exc}")


# Datasets disagree on share-class punctuation (BRK-B vs BRK.B);
# the dot form is canonical for our files.
CANONICAL = {"BRK-B": "BRK.B", "BF-B": "BF.B"}


def clean(symbol):
    symbol = str(symbol or "").strip().upper()
    symbol = CANONICAL.get(symbol, symbol)
    if not VALID_RE.match(symbol) or not any(c.isalpha() for c in symbol):
        return None
    return symbol


def coin_symbol(ticker):
    ticker = str(ticker or "").strip().upper()
    if ticker in COIN_DROP:
        return None
    if ticker.endswith("USD") and len(ticker) > 3:
        ticker = ticker[:-3] + "-USD"
    return clean(ticker)


def symbols_from_extra_file(path):
    """Manual universe additions, one symbol per line, # comments."""
    if not path.exists():
        return set()
    found = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and clean(line):
            found.add(clean(line))
    return found


TIER_ORDER = ["sp500", "equities_rest", "crypto_top100", "crypto_rest"]
CRYPTO_TOP_N = 100


def ordered_unique(items):
    seen, out = set(), []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def build_tiers(symbols, spy_ordered, coins_ordered, extra):
    """Partition the universe into priority tiers (see module docstring).

    Priority on overlap: sp500 > crypto > equities_rest. symbols is the
    full universe set including extra; spy_ordered/coins_ordered are the
    dataset-ordered constituent lists.
    """
    sp500 = ordered_unique(["SPY"] + list(spy_ordered))
    sp500 = [s for s in sp500 if s in symbols]
    claimed = set(sp500)
    coins = [s for s in ordered_unique(coins_ordered)
             if s in symbols and s not in claimed]
    claimed |= set(coins)
    crypto_top100 = coins[:CRYPTO_TOP_N]
    crypto_rest = coins[CRYPTO_TOP_N:]
    # Everything else: equities/ETFs, except manual -USD additions,
    # which join crypto_rest.
    equities_rest = []
    for symbol in sorted(symbols - claimed):
        if symbol in extra and symbol.endswith("-USD"):
            crypto_rest.append(symbol)
        else:
            equities_rest.append(symbol)
    tiers = {"sp500": sp500, "equities_rest": equities_rest,
             "crypto_top100": crypto_top100, "crypto_rest": crypto_rest}
    flat = [s for name in TIER_ORDER for s in tiers[name]]
    if not len(flat) == len(set(flat)) == len(symbols):
        raise ValueError(
            f"tier partition broken: {len(flat)} tiered, "
            f"{len(set(flat))} unique, universe {len(symbols)}")
    return tiers


def symbols_from_watchlist101():
    symbols = set(FUND_TICKERS)
    counts = {"fund_tickers": len(FUND_TICKERS)}
    spy_ordered, coins_ordered = [], []
    for name in FULL_DATASETS:
        rows = fetch_json(name)
        found = {s for s in (clean(r.get("Ticker")) for r in rows
                             if isinstance(r, dict)) if s}
        counts[name] = len(found)
        symbols |= found
        if name == "spy":
            spy_ordered = ordered_unique(
                clean(r.get("Ticker")) for r in rows
                if isinstance(r, dict))
    found = set()
    for sector in fetch_json("spysectors"):
        if clean(sector.get("Ticker")):
            found.add(clean(sector["Ticker"]))
        for comp in sector.get("Comps", []):
            if clean(comp.get("Ticker")):
                found.add(clean(comp["Ticker"]))
    counts["spysectors"] = len(found)
    symbols |= found
    found = set()
    for group in fetch_json("etfgrouped"):
        for item in group.get("Items", []):
            if clean(item):
                found.add(clean(item))
    counts["etfgrouped"] = len(found)
    symbols |= found
    rows = fetch_json("etfs_market_cap")[:ETF_TOP_N]
    found = {s for s in (clean(r.get("Ticker")) for r in rows) if s}
    counts[f"etfs_top{ETF_TOP_N}"] = len(found)
    symbols |= found
    rows = [r for r in fetch_json("coins")[:COIN_TOP_N]
            if not r.get("Stablecoin")]
    coins_ordered = ordered_unique(coin_symbol(r.get("Ticker"))
                                   for r in rows)
    found = set(coins_ordered)
    counts[f"coins_top{COIN_TOP_N}"] = len(found)
    symbols |= found
    return symbols, counts, spy_ordered, coins_ordered


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--extra-file", default=str(EXTRA_FILE),
                        help="manual additions, one symbol per line")
    parser.add_argument("--output", default="build/symbols.txt")
    parser.add_argument("--tiers-output", default=None,
                        help="default: tiers.json next to --output")
    args = parser.parse_args()

    symbols, counts, spy_ordered, coins_ordered = symbols_from_watchlist101()
    for name, count in counts.items():
        print(f"  {name}: {count}")
    print(f"Watchlist101 lists union: {len(symbols)}")
    extra = symbols_from_extra_file(Path(args.extra_file))
    if extra:
        print(f"extra_symbols.txt: {len(extra)} "
              f"({len(extra - symbols)} new)")
        symbols |= extra
    if not symbols:
        raise SystemExit("No symbols supplied; refusing to publish an empty universe.")
    tiers = build_tiers(symbols, spy_ordered, coins_ordered, extra)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(sorted(symbols)) + "\n", encoding="utf-8")
    print(f"Wrote {len(symbols)} symbols to {output}")
    tiers_output = (Path(args.tiers_output) if args.tiers_output
                    else output.parent / "tiers.json")
    tiers_output.write_text(json.dumps({
        "schema_version": 1,
        "total": len(symbols),
        "counts": {name: len(tiers[name]) for name in TIER_ORDER},
        "tiers": {name: tiers[name] for name in TIER_ORDER},
    }, indent=2) + "\n", encoding="utf-8")
    print("Tiers: " + ", ".join(
        f"{name}={len(tiers[name])}" for name in TIER_ORDER)
        + f" -> {tiers_output}")


if __name__ == "__main__":
    main()
