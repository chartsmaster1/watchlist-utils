# lists — monthly dataset pipeline

The monthly list-membership pipeline: Python preparers that download or read
financial data (index constituents, ETF holdings, market caps, coins) and
write frontend-ready JSON/CSV datasets to `../public/data/`.

- Runs on **GitHub Actions** (`.github/workflows/refresh-data.yml`, 1st of
  the month 12:30 UTC + manual dispatch): refresh, validate, commit
  `public/data`, deploy Firebase Hosting, email a run summary.
- `main.py` orchestrates all jobs; `prep_*.py` are individual source
  adapters; `validate_data.py` validates and rewrites the manifest;
  `notify_run.py` sends the run-summary email (see
  `docs/brevo-smtp-email-setup.md`); shared helpers live in `common/`.
- Not to be confused with `../producer/`, the daily charts-data producer
  that runs on Google Cloud Run. This folder is list membership; that one
  is price history.
- `public/` holds only served content (datasets + static site) — no code
  lives there anymore.

### sources
#### S&P 500 / Dow: SPDR fund holdings (spy/dia datasets)
#### NASDAQ-100 / Russell 1000: Wikipedia list pages (schema-selected)
#### CRYPTO: 'https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest'
#### ETFs: financedatabase python library, SEC N-PORT filings (SCHD/QQQ/Russell 2000), ARK CSV

### manual downloads
#### companies market cap: scraped live; if the scrape is blocked, export the CSV from [https://companiesmarketcap.com/] and save it as `public/data/stocks.csv` — a refresh whose scrape fails rebuilds `stocks.json` from it (a successful scrape overwrites it)
