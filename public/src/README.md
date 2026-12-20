# watchlist-utils

###### This repository contains a few python files to read S&P500, NASDAQ, and DOW components from Wikipedia and save them as JSON files.
###### It also populates a JSON file of companies market cap. This is information is downloaded and saved as csv manually.

### sources
#### S&P 500: 'https://en.wikipedia.org/wiki/List_of_S%26P_500_companies'
#### NASDAQ: 'https://en.wikipedia.org/wiki/Nasdaq-100'
#### DOW: 'https://en.wikipedia.org/wiki/Dow_Jones_Industrial_Average'
#### CRYPTO: 'https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest'
#### ETFs: financedatabase python library

### manual downloads
#### companies market cap: scraped live; if the scrape is blocked, export the CSV from [https://companiesmarketcap.com/] and save it as `public/data/stocks.csv` — a refresh whose scrape fails rebuilds `stocks.json` from it (a successful scrape overwrites it)

