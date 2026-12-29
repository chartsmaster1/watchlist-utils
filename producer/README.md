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
merge to main (producer/**)     Tue-Sat 03:17 UTC: TIERS=all
        │                       Sun-Mon 03:17 UTC: TIERS=crypto
        ▼                                    │
Cloud Build trigger ──► image ──► Cloud Run Job ◄── Cloud Scheduler x2
 (build SA)            Artifact    (runtime SA:      (scheduler SA:
                        Registry    bucket-only)      run job only)
                                        │
              data.watchlist101.com ────┤ universe+tiers (sync_symbols.py)
              Yahoo via yfinance ───────┤ OHLCV per tier (fetch_snapshot.py)
                                        ▼
                        gs://watchlist101-charts-data/charts-data/
```

Run steps (`scripts/run_producer.py`, the job entrypoint):

1. `sync_symbols.py` — universe = union of the datasets Watchlist101
   chart pages show, fetched live from data.watchlist101.com, plus
   `extra_symbols.txt`; also emits `tiers.json`, partitioning the
   universe into priority tiers (below). (The old producer also
   unioned the dismantled charts app's `app/markets.js`; that added
   34 Top-100-World symbols, so `top100_world` is now a dataset here
   and the universe is unchanged: 3,802 symbols measured 2026-12-20.)
   If data.watchlist101.com is unreachable, the previous run's
   `symbols.txt`/`tiers.json` from the meta prefix are used instead;
   that run deletes nothing and exits nonzero so it is noticed.
2. Download the previous snapshot from the bucket (merge input:
   intraday archives are merged forward, Yahoo failures carry forward
   their last good file). Tier-filtered runs download only their
   tiers' files. `build/data` is seeded from the previous snapshot
   (hardlinks) and a manifest/quotes index is loaded from the
   previous meta files — verified against the bucket listing — or
   built by one scan if meta is absent/mismatched (first pilot).
3. Per tier, in priority order: `fetch_snapshot.py --retry-failed`
   (batched `yf.download`, incremental windows: daily 1mo / 5m 5d /
   1h 1mo, full 10y / 60d / 730d when needed,
   100 symbols/chunk, sequential fallback — details below), then the tier's fresh-fetch
   gate, validation of the tier's files (and SPY/AAPL freshness for
   sp500). At 03:17 UTC Yahoo still has the newest session's daily
   close blank (NaN); `fetch_snapshot.py` fills it from Yahoo's spark
   metadata (`regularMarketPrice`, the official close; one call per
   20 such symbols), else that day was dropped and the files and
   `quotes.json` ended a session early. Pass → move the tier's files into the snapshot (moved,
   not copied, so `/tmp` holds ~2 snapshots, not 3), fold into the
   meta index, publish the tier's changed files + regenerated
   `quotes.json`, then meta (`manifest.json`, combined
   `fetch-report.json`, `symbols.txt`, `tiers.json`).
   Fail (gate, validation, or upload error) → publish nothing more
   for that tier, previous files stay, later tiers still run, job
   exits nonzero at the end.
4. Full-universe runs only: final global count-drop check (guards
   deletions), then delete bucket objects no longer in the universe
   and republish meta. Tier-filtered/limited runs delete nothing.

One run at a time: the job creates `<META_PREFIX>/producer.lock`
only if it does not exist, so a manual execution cannot overlap a
scheduled one. A lock older than `LOCK_STALE_HOURS` (a run that
crashed before releasing it) is taken over.

Meta is maintained incrementally (per-tier validation only), never
by rescanning the whole ~4.6 GB snapshot per tier — the old
`validate_snapshot.py` full scan would have cost that parse four
times a night. It remains as a standalone checker; the entrypoint
imports its per-file validator. After each tier publish, bucket
`manifest.json`/`quotes.json` match bucket contents exactly.

Daily bars are fetched incrementally (since 2026-12-23; before that
every run downloaded 10 years for every symbol). A symbol with a
usable previous file (≥ 30 candles) gets a batched 1mo window
(`actions=True`, which only keeps the split/dividend columns Yahoo
already sends) that replaces its candles/vols from the window's first
date on; older candles are kept, trimmed to the same 10-year start a
full fetch returns. Yahoo's daily history is split-adjusted even with
`auto_adjust=False`, so appending across a split or a revision would
leave a price cliff. A symbol is queued for the full 10y fetch
(batched after the incremental pass) when it has no or too few prior
candles, its window has a stock split, is empty or ends before the
prior file, shares fewer than 3 closes with it, or an overlapping
close differs by more than 0.5% (one rounding step for sub-dollar
prices). The prior's newest bar is never compared (it may be a
partial session) and is always overwritten. Every symbol is refetched
in full weekly (`FULL_DAILY`, default Saturday UTC — the last
all-tiers run of the week; Sunday/Monday runs are crypto-only; the
weekly refresh covers intraday too). Each
tier's fetch log and `fetch-report.json` give the counts
(`daily_paths`: incremental/full/fallback) and `full_reasons`.
Measured 2026-12-23: per 100-symbol batch the window costs ~3.5 s
(download + parse) vs ~11 s for 10y, and Yahoo returns ~100x fewer
rows; on 161 production symbols the merged candles were identical to
a full fetch except the live newest bar.

Intraday archives are incremental the same way (since 2026-12-23):
5m uses a 5d window instead of 60d and 1h a 1mo window instead of
730d, merged into the prior `bars5m`/`bars1h` exactly as the full
periods were. The window's first bar is dropped (a range can start
mid-bar: APO's first 1h bar came back with a moved open and volume
0). A symbol takes the full path (daily 10y + 60d/730d) for any daily
reason above, or when an intraday window starts after the prior
archive's last bar (gap, e.g. a symbol carried forward for days), ends
before it, shares fewer than 3 bars with it, or changes an overlapping
close by more than 0.5%. A symbol with no prior bars just merges the
window: some (ANRO, ARDT, AS) get no 1h bars from Yahoo for 730d but
do for 1mo. `intraday_paths` in the fetch report counts both paths.
Measured 2026-12-23 (per 100 symbols): ~7 s for both windows vs ~35 s
for the full periods. On 128 production symbols the incremental run
took 57-65 s vs 138 s for the full one, and its files matched the
full fetch except live bars and ~0.02% of older bars whose volume
Yahoo aggregates differently per range (no older price differences).

Semantic differences vs the Actions version: bucket I/O uses the
`google-cloud-storage` client instead of `gcloud` CLI (same objects,
`application/json` content type); publish is per tier instead of
all-or-nothing; sanity gates are new; a limited/pilot run refuses to
publish to the production prefix.

## Tiers and failure gates

| Tier | Contents | Size* | Observed fresh† | Gate |
|---|---|---|---|---|
| `sp500` | SPY + S&P 500 constituents | 504 | 504/504 = 100% | **98%** |
| `equities_rest` | all other equities/ETFs | 2,849 | 2,786/2,849 = 97.8% | **95%** |
| `crypto_top100` | top 100 coins | 100 | 76/100 = 76.0% | **65%** |
| `crypto_rest` | remaining coins | 349 | 259/349 = 74.2% | **60%** |

* 2026-12-20 universe; sizes drift with the datasets.
† Latest production fetch-report at calibration time (Actions run,
3,802 requested, 3,625 fresh, 3 carried, 174 failed, 2,425 s).
"Fresh" excludes carry-forwards, which mask Yahoo outages.

Gate rationale: most failures are persistent known-no-data symbols
— every failed symbol in that report had no prior file to carry
(e.g. SUI/TAO/PEPE-USD, WBD, KVUE; only 3 symbols carried, all in
equities_rest). So gates sit well below observed rates, especially
for crypto where ~1/4 of the universe simply has no Yahoo history:
they exist to catch run-level breakage (Yahoo throttling/blocking
from the Google IP, a broken universe sync), not to re-litigate
known gaps nightly. sp500 gets a tight gate because it is
demonstrably clean and highest-value; a drop below 98% there means
something systemic. Gates are env-overridable (`GATE_SP500` etc.);
recalibrate after the pilot's Google-IP run gives a second data
point, and revisit if the known-no-data set shrinks (second source).

Scheduler design: two Cloud Scheduler jobs against the same Cloud
Run Job — Tue–Sat 03:17 UTC `TIERS=all` (after the Mon–Fri sessions),
Sun–Mon 03:17 UTC `TIERS=crypto` (crypto trades 24/7; before this its stored history
aged from Friday night to Monday night). The job's env is set per
execution via scheduler job overrides, or run two job definitions
from one image if overrides prove awkward.

## Configuration (job env vars)

| Var | Default | Notes |
|---|---|---|
| `BUCKET` | `watchlist101-charts-data` | `gs://` prefix ok |
| `PREFIX` | `charts-data` | pilot: `charts-data-test` |
| `META_PREFIX` | `charts-data-meta` | derived `<PREFIX>-meta` for other prefixes |
| `TIERS` | `all` | `all` / `stocks` / `crypto` / comma list of tier names |
| `GATE_SP500` / `GATE_EQUITIES_REST` / `GATE_CRYPTO_TOP100` / `GATE_CRYPTO_REST` | `0.98` / `0.95` / `0.65` / `0.60` | per-tier fresh-fetch gates (table above) |
| `DAILY_ONLY` | `false` | full intraday refresh nightly, as scheduled Actions runs do today |
| `FULL_DAILY` | `sat` | full history refetch (daily 10y, 5m 60d, 1h 730d): `true` every run, `false` never, or a UTC weekday (weekly); other runs are incremental |
| `SYMBOL_LIMIT` | — | pilot only, caps selected tiers in priority order; blocked from prod prefix |
| `MIN_SUCCESS_RATE` | — | legacy: if set, overrides every tier gate |
| `MAX_COUNT_DROP_PCT` | `10` | full runs: skip deletions if the final file count would drop more than this |
| `LOCK_STALE_HOURS` | `3` | take over a run lock older than this (task timeout is 2 h) |
| `MAX_STALE_DAYS` | `5` | sanity gate (calendar days) |
| `SANITY_SYMBOLS` | `SPY,AAPL` | sanity gate |
| `WORK_DIR` | `/tmp/producer-work` | ephemeral; previous+new ≈ 9 GB |
| `PRODUCER_DRY_RUN` | `false` | local test: no bucket read/write |

Job sizing: 4 vCPU, 16 GiB memory — Cloud Run requires 4 CPU for 16 GiB (2 CPU caps at 8 GiB), and `/tmp` is
memory-backed unless an ephemeral disk volume is attached; previous
snapshot ~4.6 GB + new snapshot ~4.6 GB + pandas; task timeout 2 h,
max retries 0 (a failed night should alert — the alert policy is not
set up yet, see ../docs/github-and-gcp-settings.md; retrying doubles Yahoo load),
parallelism 1. Schedulers: `17 3 * * 2-6` UTC `TIERS=all` plus
`17 3 * * 0,1` UTC `TIERS=crypto`.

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
  noncurrent versions after 7 days, so a bad publish is recoverable for a
  week. (Was ~30 days until 2026-12-29; each nightly run rewrites ~3,600
  files, so 30 days kept ~36 GiB of old versions.)

## Pilot procedure (before cutover)

1. Create the job with `PREFIX=charts-data-test` (meta goes to
   `charts-data-test-meta`), no scheduler yet.
2. Execute once manually. This is also the Yahoo-from-Google-IP test:
   watch for 429s / empty batches in the logs and compare each
   tier's fresh rate in the combined fetch-report against the
   calibration table above — that comparison is the second
   calibration point for the gates.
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

1. Point the job at `PREFIX=charts-data`, create/enable both
   schedulers (weekday `TIERS=all`, weekend `TIERS=crypto`).
2. Disable the `refresh-charts-data.yml` schedule in watchlist-charts
   (keep the workflow for one manual rollback run), watch the first
   two Google runs end-to-end (logs, manifest count, prod chart).
3. Then archive `chartsmaster1/watchlist-charts` and delete the old
   rollback copy in the chartsmaster bucket.

Rollback at any point: disable the schedulers, re-enable the Actions
schedule (or dispatch it manually) — it publishes to the same bucket
prefix, and bucket versioning covers a bad Google publish.

## Cost estimate

Assumes a ~45-minute full run, 22 weekday runs/month (actual runtime
to confirm in the pilot; the fetch docstring says tens of minutes):

- Cloud Run Job 4 vCPU × 45 min × 22 ≈ 238k vCPU-seconds — at the edge of the
  240k/month free tier (shared across the billing account).
- Memory 16 GiB × 45 min × 22 ≈ 950k GiB-seconds; free tier 450k,
  excess ≈ 500k × $0.000002 ≈ **$1.00/month**.
- Weekend crypto runs: 449/3,802 symbols and a subset previous
  download, roughly 1/8 of a full run each (~$0.05–0.10/month for
  ~8–9 runs, mostly inside the free tier).
- Cloud Scheduler: $0.20/month for two jobs (3 free jobs already
  used).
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
  for `producer/` is load-bearing — and not yet enforced; see
  [../docs/github-and-gcp-settings.md](../docs/github-and-gcp-settings.md).
- **Snapshot size growth**: intraday archives only grow; revisit job
  memory/ephemeral disk when the bucket passes ~6 GB.
- **Tier gate calibration** rests on one production run plus the
  pilot; if Yahoo's known-no-data set shifts (new listings, source
  changes), a tier could start failing its gate nightly while
  publishing nothing. The combined fetch-report keeps per-tier
  failed lists, so drift is visible before it bites.
