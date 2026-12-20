# Source: live scrape of https://companiesmarketcap.com (see common/marketcap_live.py).
# Writes stocks.json and stocks.csv with the same columns. stocks.csv is also
# the fallback input when the live scrape fails: it holds the last successful
# scrape, or save a CSV exported from companiesmarketcap.com as
# public/data/stocks.csv (the export's Symbol/marketcap/country layout is
# accepted) and both files are rebuilt from it.
# keep_default_na=False so ("Nano Labs","NA") is not read as NaN.


import json
import pandas as pd
import logging
from pathlib import Path

from common.marketcap_live import scrape_companies

logging.basicConfig(filename='error.log', filemode='w', format='%(levelname)s - %(message)s')

DATA_DIR = Path(__file__).resolve().parent.parent / 'public' / 'data'
JSON_PATH = DATA_DIR / 'stocks.json'
CSV_PATH = DATA_DIR / 'stocks.csv'
COLUMNS = ['Rank', 'Name', 'Ticker', 'MarketCap', 'Country']
# Column names in companiesmarketcap.com's own CSV export.
EXPORT_COLUMNS = {'Symbol': 'Ticker', 'marketcap': 'MarketCap', 'country': 'Country'}

# The full list is ~11,000 companies. A shorter list means a page in the
# middle came back without rows (block/captcha page), which ends the scrape
# early; refuse it so neither stocks.json nor stocks.csv is truncated.
MIN_ROWS = 9000


def normalize(df, source):
    df = df.rename(columns=EXPORT_COLUMNS)
    missing = set(COLUMNS) - set(df.columns)
    if missing:
        raise ValueError(f'{source} is missing columns: {sorted(missing)}')
    df = df[COLUMNS].copy()
    df['Ticker'] = df['Ticker'].astype(str).str.strip()
    df['Rank'] = pd.to_numeric(df['Rank'], errors='coerce')
    df['MarketCap'] = pd.to_numeric(df['MarketCap'], errors='coerce')
    df = df[(df['Ticker'] != '') & df['Rank'].notna() & (df['MarketCap'] > 0)]
    deduped = (
        df.sort_values('Rank')
        .drop_duplicates(subset=['Ticker'], keep='first')
        .reset_index(drop=True)
    )
    if len(deduped) < len(df):
        logging.warning(f'Dropped {len(df) - len(deduped)} duplicate ticker rows from {source}.')
    # The site labels US companies 'USA'; the app uses 'United States'
    # (the Top 100 US card filters on it).
    deduped['Country'] = deduped['Country'].replace({'USA': 'United States'})
    deduped['Rank'] = deduped['Rank'].astype('int64')
    deduped['MarketCap'] = deduped['MarketCap'].astype('int64')
    if len(deduped) < MIN_ROWS:
        raise ValueError(f'{source} has only {len(deduped)} rows; expected at least {MIN_ROWS}')
    return deduped


def write_outputs(df):
    res_list = [
        {'Rank': int(row['Rank']), 'Name': row['Name'], 'Ticker': row['Ticker'],
         'MarketCap': int(row['MarketCap']), 'Country': row['Country']}
        for row in df.to_dict(orient='records')
    ]
    with open(JSON_PATH, 'w') as write_file:
        json.dump(res_list, write_file)
    df.to_csv(CSV_PATH, index=False, encoding='utf-8-sig', lineterminator='\n')


def build_from_csv():
    df_raw = pd.read_csv(CSV_PATH, keep_default_na=False, encoding='utf-8-sig')
    write_outputs(normalize(df_raw, CSV_PATH.name))
    print(f'Companies market cap data rebuilt from {CSV_PATH.name}.')


def read_prep_companies_market_cap(use_live=True):
    if not use_live:
        build_from_csv()
        return

    # Scrape through the end of the site, with a 200-page safety cap.
    live_pages, live_delay = 200, 1.0
    try:
        print(f'Scraping companiesmarketcap.com (up to {live_pages} pages)...')
        df_live = scrape_companies(max_pages=live_pages, delay=live_delay)
        print(f'Live scrape OK: {len(df_live)} rows.')
        df_new = normalize(df_live, 'scrape')
    except Exception as e:
        print(f'Live scrape failed ({e}), falling back to {CSV_PATH.name}...')
        logging.warning(f'Live scrape failed ({e}), falling back to {CSV_PATH.name}.')
        build_from_csv()
        # stocks.csv holds the last successful scrape (or a manual export),
        # not today's data: fail the job so the run reports it.
        raise RuntimeError(
            f'live scrape failed ({e}); stocks.json rebuilt from {CSV_PATH.name} '
            f'(last successful scrape or a manual export)') from e

    write_outputs(df_new)
    print('Companies market cap data read was successfull.')


if __name__ == '__main__':

    read_prep_companies_market_cap()
