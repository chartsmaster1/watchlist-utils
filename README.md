# watchlist-utils

## Routine Refresh

Data refreshes automatically on the 1st of every month via GitHub Actions (`.github/workflows/refresh-data.yml`): it refreshes all datasets, validates the generated files, commits only `public/data` to `main`, deploys Firebase Hosting, and emails a run summary. To refresh on demand, open **Actions → Refresh market data monthly → Run workflow**.

To refresh locally without committing or deploying, run from the repository root (needs `CMC_API_KEY` in the gitignored `config.json` for coins):

```bash
python3 lists/main.py
python3 lists/validate_data.py
```

Repository layout: `lists/` is the monthly dataset pipeline (GitHub Actions, this README's refresh flow); `producer/` is the daily charts-data producer (Google Cloud Run); `public/` is served content only — datasets plus the static site, no code.

###### This repository contains a few python files to read S&P500, NASDAQ, and DOW components from Wikipedia and save them as JSON files.
###### It also populates a JSON file of companies market cap. This is information is downloaded and saved as csv manually.

## Firebase Hosting

This is a static site. There is no frontend build step; Firebase serves the `public/` directory directly.

Install and authenticate the Firebase CLI once:

```bash
npm install -g firebase-tools
firebase login
firebase use watchlist-static-files
```

Test locally with the hosting emulator:

```bash
firebase emulators:start --only hosting
```

Deploy from the repository root:

```bash
firebase deploy --only hosting
```

The default URL is `https://watchlist-static-files.web.app`. The deployment contains only static files under `public/`; local `config.json` is ignored and must never be deployed because it contains the CoinMarketCap API key.