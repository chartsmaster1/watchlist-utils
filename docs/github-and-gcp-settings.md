# GitHub and Google Cloud settings to change

These gaps can't be closed in code. Each one needs a setting changed in
GitHub or Google Cloud. They were found while reviewing `producer/` on
2026-12-20. The checks marked "verify" were not run against live accounts.

## 1. GitHub: enforce review for code that reaches production

**Why it matters.** A merge to `main` that touches `producer/**` triggers
Cloud Build. The next nightly Cloud Run job then runs that code with
`storage.objectAdmin` on `gs://watchlist101-charts-data`. The monthly
lists workflow (`.github/workflows/refresh-data.yml`) also runs from
`main` with the Firebase deploy key and repo secrets. `CODEOWNERS`
names `@chartsmaster1` for `/producer/`, `/lists/` and
`/.github/workflows/`, but GitHub only enforces that when a ruleset
requires it.

**Current state (2026-12-20):**

- The repository is **public**.
- `main` has one ruleset, `protect-main-minimal`. It blocks deletion
  and force pushes only. It does not require pull requests or reviews.
- Two collaborators have **write** access: `HamidM6` and
  `abcgiga-droid`. Either can push straight to `main`.
- PRs #1–#3 (which added the producer and moved the lists pipeline)
  were merged with no reviews.

**What to change:**

1. Edit the `protect-main-minimal` ruleset (Settings → Rules → Rulesets)
   and add **Require a pull request before merging**, with:
   - Required approvals: `0`
   - **Require review from Code Owners**: on
   - Dismiss stale approvals when new commits are pushed: on

   With approvals at 0, only PRs that touch files listed in
   `CODEOWNERS` need an owner's approval. A PR that changes only
   `public/data` (the monthly data refresh) needs none, which is why
   `CODEOWNERS` deliberately leaves `public/data` out.
2. Decide how the sole code owner merges their own PRs, since GitHub
   doesn't let an author approve their own PR. Either:
   - add a second code owner to `CODEOWNERS` (e.g. `@HamidM6`) so the
     two review each other, or
   - add the **Repository admin** role as a bypass actor set to
     "For pull requests only", so the admin can merge their own PRs
     but cannot push directly.
3. Keep the monthly data refresh working. Today the workflow's commit
   step pushes the data commit straight to `main`, which a
   pull-request rule would reject. Switch that step to open a PR and
   merge it in the same run, for example:

   ```bash
   git switch -c data/refresh-$GITHUB_RUN_ID
   git commit -m 'Refresh market data'
   git push origin HEAD
   gh pr create --fill --base main
   gh pr merge --squash --delete-branch
   ```

   This needs:
   - `permissions: pull-requests: write` in the workflow
   - Settings → Actions → General → **Allow GitHub Actions to create
     and approve pull requests** turned on
   - `GH_TOKEN: ${{ github.token }}` set for the step

   Make this workflow change in the same change as the ruleset;
   otherwise the next monthly run fails at the push.
4. Review whether both write collaborators still need write access.

**Verify:** push a test commit directly to `main` (it should be
rejected). Open a PR that touches `producer/` (it should wait for a code
owner). Open a PR that touches only `public/data` (it should be
mergeable without review).

## 2. Google Cloud: alert when the producer job fails

**Why it matters.** `producer/scripts/run_producer.py` exits nonzero
when:

- a tier fails its success threshold, validation or upload
- the global count gate blocks deletions
- the universe came from the previous run's fallback
- another run holds the lock

The job runs with max retries 0, deliberately, so a failed night shows
up only as a failed Cloud Run execution. Nothing notifies anyone, and
the README's "a failed night alerts" assumes an alert policy that
doesn't exist yet.

**What to set up** (project `watchlist101`):

1. Create an email notification channel (Monitoring → Alerting → Edit
   notification channels), or:

   ```bash
   gcloud beta monitoring channels create --display-name="producer alerts" \
     --type=email --channel-labels=email_address=YOU@example.com
   ```

2. Create an alert policy for **failed executions** of the job
   `charts-data-producer`:
   - Metric: `run.googleapis.com/job/completed_execution_count`
     (verify the name in Metrics Explorer)
   - Filter: `resource.labels.job_name = "charts-data-producer"` and
     `metric.labels.result = "failed"`
   - Condition: count > 0 over a 5-minute window
   - Notify: the channel from step 1
3. Create an alert policy for **missing runs**. Schedulers can be
   paused or deleted, and a job that never starts never fails. Use the
   same metric with `result = "succeeded"` and a metric-absence
   condition of about 30 hours: the job runs every day, weekdays with
   `TIERS=all` and weekends with `TIERS=crypto`.
4. Optional: a log-based alert on the text
   `producer run finished WITH FAILURES`. Its log line names the failed
   tiers, which makes the email more useful than the bare
   execution-failed metric.

**Verify:** run the job once with `PREFIX=charts-data-test` and a
deliberately failing setting (for example `TIERS=crypto` with
`GATE_CRYPTO_TOP100=1.01`) and confirm the email arrives.

## Already handled in code (no setting needed)

- Overlapping runs: the job takes `<META_PREFIX>/producer.lock`
  (create-only) and refuses to start while another run holds it.
- Universe source down: the job falls back to the previous run's
  `symbols.txt`/`tiers.json`.

## Setup items from `producer/README.md` to confirm at cutover

These are documented in the README but not yet confirmed as configured:

- Bucket versioning plus a lifecycle rule deleting noncurrent versions
  after 7 days. **Confirmed configured 2026-12-29** (shortened from 30
  days).
- Job sizing: 4 vCPU and 16 GiB. The work directory holds about 2
  snapshots (~9 GB) now that tier files are moved, not copied.
- Least-privilege service accounts for runtime, scheduler and Cloud
  Build, as listed in the README.
