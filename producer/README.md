# Charts-data producer (Google-run)

Nightly OHLCV history for Watchlist101 charts: one JSON per symbol
(`{symbol, source, fetched, candles, vols, bars5m, bars1h}`) plus
`quotes.json`, published to `gs://watchlist101-charts-data/charts-data/`
with `manifest.json` / `fetch-report.json` / `symbols.txt` in
`charts-data-meta/`. The Watchlist101 backend serves it via `/api/bars/`.

Moved here 2026-12-20 from `chartsmaster1/watchlist-charts`, where it
ran as a GitHub Actions workflow with WIF + the staging deploy service
account. Now the code lives in this (public) data repo, but **Google
runs it**: no GitHub Actions, no secrets or Google identity in GitHub.

## Architecture

```
merge to main (producer/**)          nightly 03:17 UTC
        │                                    │
        ▼                                    ▼
Cloud Build trigger ──► image ──► Cloud Run Job ◄── Cloud Scheduler
 (build SA)            Artifact    (runtime SA:      (scheduler SA:
                        Registry    bucket-only)      run job only)
                                        │
              data.watchlist101.com ────┤ universe (sync_symbols.py)
              Yahoo via yfinance ───────┤ OHLCV (fetch_snapshot.py)
                                        ▼
                        gs://watchlist101-charts-data/charts-data/
```

Run steps (`scripts/run_producer.py`, the job entrypoint):

1. `sync_symbols.py` — universe = union of the datasets Watchlist101
   chart pages show, fetched live from data.watchlist101.com, plus
   `extra_symbols.txt`. (The old producer also unioned the dismantled
   charts app's `app/markets.js`; that added 34 Top-100-World symbols,
   so `top100_world` is now a dataset here and the universe is
   unchanged: 3,802 symbols measured 2026-12-20.)
2. Download the previous snapshot from the bucket (merge input:
   intraday archives are merged forward, Yahoo failures carry forward
   their last good file).
3. `fetch_snapshot.py --retry-failed` — batched `yf.download`
   (daily 10y, 5m 60d, 1h 730d; 100 symbols/chunk), sequential
   fallback, publish gate at ≥90% success.
4. `validate_snapshot.py` — shape check, writes manifest + quotes.json.
5. Sanity gates — abort before publish if the file count drops >10%
   vs the previous snapshot, or SPY/AAPL's last daily bar is >5
   calendar days old.
6. Publish — upload changed files only (md5 compare, like the old
   `gcloud storage rsync`), delete objects no longer produced
   (`--delete-unmatched-destination-objects` semantics), meta last.

Semantic differences vs the Actions version: bucket I/O uses the
`google-cloud-storage` client instead of `gcloud` CLI (same objects,
`application/json` content type; upload order is alphabetical with
deletions after uploads and meta last, where rsync interleaved);
sanity gates in step 5 are new; a limited/pilot run refuses to publish
to the production prefix.

## Configuration (job env vars)

| Var | Default | Notes |
|---|---|---|
| `BUCKET` | `watchlist101-charts-data` | `gs://` prefix ok |
| `PREFIX` | `charts-data` | pilot: `charts-data-test` |
| `META_PREFIX` | `charts-data-meta` | derived `<PREFIX>-meta` for other prefixes |
| `DAILY_ONLY` | `false` | full intraday refresh nightly, as scheduled Actions runs do today |
| `SYMBOL_LIMIT` | — | pilot only; blocked from prod prefix |
| `MIN_SUCCESS_RATE` | `0.90` | fetch gate |
| `MAX_COUNT_DROP_PCT` | `10` | sanity gate |
| `MAX_STALE_DAYS` | `5` | sanity gate (calendar days) |
| `SANITY_SYMBOLS` | `SPY,AAPL` | sanity gate |
| `WORK_DIR` | `/tmp/producer-work` | ephemeral; previous+new ≈ 9 GB |
| `PRODUCER_DRY_RUN` | `false` | local test: no bucket read/write |

Proposed job sizing: 2 vCPU, 16 GiB memory (Cloud Run `/tmp` is
memory-backed unless an ephemeral disk volume is attached; previous
snapshot ~4.6 GB + new snapshot ~4.6 GB + pandas), task timeout 2 h,
max retries 0 (a failed night alerts; retrying doubles Yahoo load),
parallelism 1. Scheduler: `17 3 * * 1-5` UTC, matching today.

## Identities (least privilege, all in GCP)

- **Runtime SA** (`charts-data-producer@watchlist101...`): 
  `storage.objectAdmin` on `gs://watchlist101-charts-data` only
  (objectAdmin because publish deletes unmatched objects). No
  project-level roles. Attached to the job; ADC, no keys.
- **Scheduler SA**: permission to run this one job only
  (`roles/run.invoker` scoped to the job resource — verify the exact
  job-run permission at setup).
- **Cloud Build SA** (trigger): `artifactregistry.writer` on the
  `watchlist101-producer` repository only; update this one Cloud Run
  Job (`run.jobs.update`, scoped by IAM condition on the job resource
  if possible, else `roles/run.developer`); `iam.serviceAccounts.actAs`
  on the runtime SA only; `logging.logWriter`.
- Bucket: enable **versioning** with a lifecycle rule deleting
  noncurrent versions after ~30 days, so a bad publish is recoverable.

## Pilot procedure (before cutover)

1. Create the job with `PREFIX=charts-data-test` (meta goes to
   `charts-data-test-meta`), no scheduler yet.
2. Execute once manually. This is also the Yahoo-from-Google-IP test:
   watch for 429s / empty batches in the logs and the fetch report's
   success rate (healthy ≈ ≥95% of universe published, gate is 90%).
3. Compare against production prefix: object count, total bytes,
   SPY/AAPL last-bar dates, spot-check a coin (BTC-USD) and a foreign
   listing (NESN.SW). Expect near-identical counts; `fetched`
   timestamps and the newest bars will differ.
4. Execute a second time to prove the merge-with-previous path and
   the unchanged-file skip.
5. Delete the test prefixes after cutover.

## Cutover and rollback

Cutover (after Monday 2026-12-21's first Actions write to the new
bucket verifies — don't change runner and bucket in the same step):

1. Point the job at `PREFIX=charts-data`, create/enable the scheduler.
2. Disable the `refresh-charts-data.yml` schedule in watchlist-charts
   (keep the workflow for one manual rollback run), watch the first
   two Google runs end-to-end (logs, manifest count, prod chart).
3. Then archive `chartsmaster1/watchlist-charts` and delete the old
   rollback copy in the chartsmaster bucket.

Rollback at any point: disable the scheduler, re-enable the Actions
schedule (or dispatch it manually) — it publishes to the same bucket
prefix, and bucket versioning covers a bad Google publish.

## Cost estimate

Assumes a ~45-minute full run, 22 weekday runs/month (actual runtime
to confirm in the pilot; the fetch docstring says tens of minutes):

- Cloud Run Job 2 vCPU × 45 min × 22 ≈ 119k vCPU-seconds — inside the
  240k/month free tier (shared across the billing account).
- Memory 16 GiB × 45 min × 22 ≈ 950k GiB-seconds; free tier 450k,
  excess ≈ 500k × $0.000002 ≈ **$1.00/month**.
- Cloud Scheduler: $0.10/month (3 free jobs already used).
- Storage operations: ~7k Class A/B ops/run ≈ dimes/month.
  Same-region bucket traffic is not egress-billed.
- Cloud Build + Artifact Registry: builds only on producer merges;
  pennies.

Total ≈ **$1–2/month**, versus free-but-private-minutes-burning
Actions today. If runtime is ~20 minutes, ≈ $0.10/month.

## Risks

- **Yahoo from a Google IP**: yfinance is unofficial; datacenter IPs
  can be throttled/blocked where GitHub runner IPs work. The pilot
  run is the test. Mitigations if throttled: smaller chunks / longer
  sleeps (fetch_snapshot `--chunk`), `DAILY_ONLY` weeknights with a
  weekly full run, or fall back to Actions+WIF in this repo.
- **Merge-to-main = code execution with bucket write** on the next
  scheduled run, in any design. Branch protection + CODEOWNERS review
  for `producer/` is load-bearing (see ../NOTES.md).
- **Snapshot size growth**: intraday archives only grow; revisit job
  memory/ephemeral disk when the bucket passes ~6 GB.
