"""S&P 500 Dividend Aristocrats from the ProShares NOBL fund's SEC
Form N-PORT filing (ProShares Trust, CIK 0001174610), read through
common/nport.py — the same primary-source machinery used for SCHD and
Russell 2000. NOBL tracks the S&P 500 Dividend Aristocrats index
(companies that raised dividends for 25+ straight years, about 60-70
names), so its common-stock holdings are the membership list.

Public N-PORT filings lag ~60 days after period end, so membership is
quarter-end rather than live; the report date is printed on every run.

Output keeps the existing divaristocrats schema and order: Rank / Name /
Ticker / Sector / MarketCap, sorted by MarketCap descending, nulls
last. Name, Sector and MarketCap are enriched from the local datasets
(stocks.json and the sector-carrying lists) via nport.load_enrichment.
Raises on failure so main.py records the job.
"""

import json
import logging
from pathlib import Path

import pandas as pd

from common import nport

logging.basicConfig(filename='error.log', filemode='w', format='%(levelname)s - %(message)s')

EDGAR_CIK = '0001174610'
SERIES_NAME = 'ProShares S&P 500 Dividend Aristocrats ETF'


def read_prep_dividend_aristocrats():
    data_dir = Path(__file__).resolve().parent.parent / 'public' / 'data'
    file_name = 'divaristocrats'
    file_path = data_dir / (file_name + '.json')

    accession, primary_doc, report_date = nport.find_filing(
        EDGAR_CIK, SERIES_NAME)
    holdings = nport.fetch_stock_holdings(EDGAR_CIK, accession, primary_doc)
    print(f'NOBL N-PORT filing {accession}, report date {report_date}: '
          f'{len(holdings)} common-stock holdings')
    if len(holdings) < 50:
        raise ValueError(
            f'NOBL N-PORT lists only {len(holdings)} stocks (expected ~60-70)')

    # Strict: an unresolved holding would silently drop a constituent,
    # so fail the dataset (keeping the previous file) instead.
    tickers, _ = nport.resolve_tickers(holdings, data_dir)

    stocks, sectors = nport.load_enrichment(data_dir)
    records, missing_caps, missing_sectors = nport.build_records(
        holdings, tickers, stocks, sectors)
    if missing_caps:
        print(f'Dividend Aristocrats: no market cap in stocks.json for: '
              f'{", ".join(missing_caps)}')
    if missing_sectors:
        print(f'Dividend Aristocrats: no sector in the other datasets for: '
              f'{", ".join(missing_sectors)}')

    res_list = []
    for record in records:
        ticker = record['Ticker']
        stock = stocks.get(ticker) or {}
        res_list.append({
            'Name': stock.get('Name') or record['Name'],
            'Ticker': ticker,
            'Sector': record.get('Sector'),
            'MarketCap': (int(record['MarketCap'])
                          if record.get('MarketCap') else None),
        })
    res_list.sort(key=lambda r: (r['MarketCap'] is None,
                                 -(r['MarketCap'] or 0)))
    for i, row in enumerate(res_list):
        row['Rank'] = i + 1
    # Rank first, matching the existing file's key order.
    res_list = [{'Rank': r['Rank'], 'Name': r['Name'], 'Ticker': r['Ticker'],
                 'Sector': r['Sector'], 'MarketCap': r['MarketCap']}
                for r in res_list]
    if len(res_list) < 50:
        raise ValueError(f'Dividend Aristocrats produced only {len(res_list)} rows')

    with file_path.open('w') as f:
        json.dump(res_list, f)
    df = pd.DataFrame(res_list)
    df.to_csv(data_dir / (file_name + '.csv'), index=False, encoding='utf-8-sig')
    print(f'Dividend Aristocrats: {len(res_list)} rows, top {res_list[0]["Ticker"]}')


if __name__ == '__main__':
    read_prep_dividend_aristocrats()
