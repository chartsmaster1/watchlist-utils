#!/usr/bin/env python3
"""Email a summary of a scheduled refresh run (success or failure).

Runs as the final step of .github/workflows/refresh-data.yml. Recipients and
SMTP credentials come from environment variables (repo secrets in the
workflow) or the gitignored root ``config.json`` for local tests (environment
wins), so no secret is ever committed:

    SMTP_HOST             e.g. smtp.gmail.com
    SMTP_PORT             587 for starttls, 465 for ssl (defaults per SMTP_TLS)
    SMTP_USER             login user (leave unset for an unauthenticated relay)
    SMTP_PASS             app password / API key
    EMAIL_FROM            defaults to SMTP_USER
    EMAIL_TO              comma-separated recipients; required to send
    SMTP_TLS              starttls (default) | ssl | none
    EMAIL_SUBJECT_PREFIX  defaults to [watchlist-utils]

The workflow passes the job's overall status as --exit-code, each step's
outcome as --step NAME=OUTCOME, the data commit made by the commit step as
--data-commit (a SHA, or "none" when there were no data changes) and the
deploy outcome as --deploy:

    python3 public/src/notify_run.py --exit-code 0 --step refresh=success \\
        --step validate=success --step commit=success --step deploy=success \\
        --data-commit abc1234 --deploy success
    python3 public/src/notify_run.py --exit-code 1 --dry-run   # print, send nothing

The per-dataset failure report (refresh-failures.json, written by main.py
and appended by validate_data.py) is read when present: datasets that
failed to populate are listed in the email even though the run itself
succeeds — a failed dataset never fails the run, it only gets reported.

Exit codes: 0 = sent (or dry-run), 2 = not configured, 3 = send failed.
"""

import argparse
import json
import os
import smtplib
import socket
import ssl
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
REPO_ROOT = SRC_DIR.parent.parent
CONFIG_PATH = REPO_ROOT / 'config.json'
SUMMARY_PATH = REPO_ROOT / 'logs' / 'last-run-summary.txt'
DEFAULT_FAILURES = REPO_ROOT / 'refresh-failures.json'
# Must match the cron in .github/workflows/refresh-data.yml ('30 12 1 * *').
SCHEDULE_DAY, SCHEDULE_HOUR, SCHEDULE_MINUTE = 1, 12, 30

SETTING_KEYS = (
    'SMTP_HOST',
    'SMTP_PORT',
    'SMTP_USER',
    'SMTP_PASS',
    'EMAIL_FROM',
    'EMAIL_TO',
    'SMTP_TLS',
    'EMAIL_SUBJECT_PREFIX',
)
DEFAULT_SUBJECT_PREFIX = '[watchlist-utils]'


def load_settings():
    """Collect SMTP/email settings; key names only, secrets are never printed."""
    try:
        config = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}

    settings = {}
    for key in SETTING_KEYS:
        value = os.environ.get(key) or config.get(key)
        if value is None:
            continue
        value = str(value).strip()
        if value:
            settings[key] = value
    return settings


def git(*args):
    """Run a read-only git command in the repo; return stdout or ''."""
    try:
        result = subprocess.run(
            ['git', *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    return result.stdout.strip() if result.returncode == 0 else ''


def load_failures(path):
    """Read the refresh failure report (refresh-failures.json).

    Returns the list of {'job', 'error'} entries, [] when the run was
    clean, and None when the report is missing or unreadable — the
    refresh step crashed before it could write one.
    """
    try:
        report = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    failures = report.get('failures') if isinstance(report, dict) else None
    if not isinstance(failures, list):
        return None
    return [f for f in failures if isinstance(f, dict) and f.get('job')]


def parse_steps(values):
    """--step NAME=OUTCOME pairs, in workflow order. Steps that never ran
    (an earlier step failed) arrive with an empty outcome."""
    steps = []
    for value in values or []:
        name, _, outcome = value.partition('=')
        if name.strip():
            steps.append((name.strip(), outcome.strip() or 'not run'))
    return steps


def failed_steps(steps):
    return [name for name, outcome in steps if outcome in ('failure', 'cancelled')]


def run_url():
    server = os.environ.get('GITHUB_SERVER_URL')
    repo = os.environ.get('GITHUB_REPOSITORY')
    run_id = os.environ.get('GITHUB_RUN_ID')
    if server and repo and run_id:
        return f'{server}/{repo}/actions/runs/{run_id}'
    return ''


def build_subject(status, exit_code, entries, settings, failures, steps, data_commit):
    prefix = settings.get('EMAIL_SUBJECT_PREFIX') or DEFAULT_SUBJECT_PREFIX
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    total = sum(e['json'] for e in entries if e['json'] is not None)
    if status == 'SUCCESS':
        commit = data_commit if data_commit not in ('', 'none') else 'no data changes'
        if failures:
            return (f'{prefix} data refresh OK with {len(failures)} failed '
                    f'dataset(s) - {total} rows, {commit} ({stamp})')
        return f'{prefix} data refresh OK - {total} rows, {commit} ({stamp})'
    failed = failed_steps(steps)
    where = f'at {", ".join(failed)}' if failed else f'exit {exit_code}'
    return f'{prefix} data refresh FAILED {where} ({stamp})'


def build_body(status, exit_code, entries, problems, failures, deploy_status, steps, data_commit):
    now = datetime.now(timezone.utc)
    total_rows = sum(e['json'] for e in entries if e['json'] is not None)
    url = run_url()

    lines = [f'watchlist-utils scheduled refresh: {status}', '']
    lines.append('Run')
    lines.append(f'  Exit code     : {exit_code}')
    if os.environ.get('GITHUB_EVENT_NAME'):
        lines.append(f'  Trigger       : {os.environ["GITHUB_EVENT_NAME"]}')
    if url:
        lines.append(f'  Workflow run  : {url}')
    lines.append(f'  Host / branch : {socket.gethostname()} / {git("branch", "--show-current") or "unknown"}')
    lines.append(f'  Reported at   : {now.strftime("%Y-%m-%d %H:%M:%S UTC")}')
    lines.append(f'  Next run      : {next_occurrence().strftime("%Y-%m-%d %H:%M UTC")} (monthly)')
    if steps:
        lines.append('  Steps         : ' + ', '.join(f'{name} {outcome}' for name, outcome in steps))

    lines.append('')
    lines.append('Git')
    if data_commit == 'none':
        lines.append('  Data changes  : none detected (no commit needed)')
    elif data_commit:
        lines.append(f'  Commit        : {git("log", "-1", "--format=%h %s (%ci)", data_commit) or data_commit}')
        changed = [p for p in git('show', '--name-only', '--format=', data_commit).splitlines() if p.strip()]
        if changed:
            lines.append(f'  Files changed : {len(changed)}')
            for path in changed:
                lines.append(f'                  {path}')
        lines.append('  Push          : pushed to origin/main')
    else:
        lines.append('  Data commit   : none - the commit step did not complete, nothing was pushed')

    lines.append('')
    lines.append(f'Data ({total_rows} JSON rows total)')
    for entry in entries:
        json_count = entry['json'] if entry['json'] is not None else 'error'
        csv_count = entry['csv'] if entry['csv'] is not None else 'error'
        lines.append(f'  {entry["name"]:<22} {json_count:>6} JSON / {csv_count:>6} CSV')
    if problems:
        lines.append(f'  Validation    : FAILED ({len(problems)} problem(s))')
        for problem in problems:
            lines.append(f'                  {problem}')
    else:
        lines.append('  Validation    : passed (all datasets)')

    if failures:
        lines.append('')
        lines.append(f'Failed datasets ({len(failures)})')
        for failure in failures:
            lines.append(f"  {failure['job']}: {failure.get('error') or 'failed'}")
        lines.append('  These datasets were left at their previous version;')
        lines.append('  every other dataset updated as usual.')

    lines.append('')
    lines.append('Deploy')
    if deploy_status == 'success':
        lines.append('  Firebase      : released')
    elif deploy_status == 'failure':
        lines.append('  Firebase      : FAILED (see the workflow run)')
    elif deploy_status == 'skipped':
        lines.append('  Firebase      : skipped (no release this run)')
    else:
        lines.append('  Firebase      : not run (an earlier step failed)')

    if status != 'SUCCESS':
        lines.append('')
        lines.append('Next steps')
        lines.append('  Nothing retries automatically. Open the workflow run, fix the')
        lines.append('  failing step, then re-run it: Actions -> Refresh market data')
        lines.append('  monthly -> Run workflow.')
        if url:
            lines.append(f'  {url}')
    return '\n'.join(lines)


def next_occurrence():
    """Next scheduled run (the workflow cron, in UTC)."""
    now = datetime.now(timezone.utc)
    occurrence = now.replace(day=SCHEDULE_DAY, hour=SCHEDULE_HOUR, minute=SCHEDULE_MINUTE,
                             second=0, microsecond=0)
    if now < occurrence:
        return occurrence
    return (occurrence.replace(day=28) + timedelta(days=4)).replace(day=SCHEDULE_DAY)


def dataset_rows():
    """Reuse validate_data so the email reports the numbers the run checked."""
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    entries = []
    problems = []
    try:
        import validate_data
    except Exception as exc:
        return entries, [f'could not load validate_data: {exc}']

    for filename, ticker_field in validate_data.LIST_FILES.items():
        csv_name = validate_data.csv_name_for(filename)
        entry = {'name': filename, 'csv_name': csv_name, 'json': None, 'csv': None}
        try:
            entry['json'] = validate_data.validate_json(filename, ticker_field)
        except Exception as exc:
            problems.append(f'{filename}: {exc}')
        try:
            entry['csv'] = validate_data.validate_csv(csv_name)
        except Exception as exc:
            problems.append(f'{csv_name}: {exc}')
        entries.append(entry)
    return entries, problems


def send_email(subject, body, settings):
    """Send via SMTP; returns (outcome, detail) without ever echoing secrets."""
    host = settings.get('SMTP_HOST')
    recipients = [a.strip() for a in settings.get('EMAIL_TO', '').split(',') if a.strip()]
    if not host or not recipients:
        return 'not-configured', 'Email not configured (SMTP_HOST and EMAIL_TO are required).'

    tls = (settings.get('SMTP_TLS') or 'starttls').lower()
    if tls not in ('starttls', 'ssl', 'none'):
        return 'error', f'SMTP_TLS must be starttls, ssl or none (got {tls!r}).'
    try:
        port = int(settings.get('SMTP_PORT') or (465 if tls == 'ssl' else 587))
    except ValueError:
        return 'error', 'SMTP_PORT is not a number.'

    user = settings.get('SMTP_USER') or ''
    password = settings.get('SMTP_PASS') or ''
    sender = settings.get('EMAIL_FROM') or user or 'watchlist-utils@localhost'

    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = sender
    message['To'] = ', '.join(recipients)
    message.set_content(body)

    try:
        if tls == 'ssl':
            with smtplib.SMTP_SSL(host, port, timeout=30,
                                  context=ssl.create_default_context()) as server:
                if user:
                    server.login(user, password)
                server.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=30) as server:
                if tls == 'starttls':
                    server.ehlo()
                    server.starttls(context=ssl.create_default_context())
                    server.ehlo()
                if user:
                    server.login(user, password)
                server.send_message(message)
    except (smtplib.SMTPException, ssl.SSLError, socket.error, OSError) as exc:
        return 'error', f'SMTP send failed: {type(exc).__name__}: {exc}'

    return 'sent', f'Email sent to {", ".join(recipients)} via {host}:{port} ({tls}).'


def main():
    parser = argparse.ArgumentParser(description='Email a summary of a scheduled refresh run.')
    parser.add_argument('--exit-code', type=int, default=0,
                        help='overall job status from the workflow (0 = success)')
    parser.add_argument('--step', action='append', default=[], metavar='NAME=OUTCOME',
                        help='a workflow step outcome (repeatable, in run order)')
    parser.add_argument('--data-commit', default='',
                        help='SHA of the data commit, "none" when there were no data '
                             'changes, empty when the commit step did not complete')
    parser.add_argument('--dry-run', action='store_true',
                        help='print the email and skip sending')
    parser.add_argument('--to', help='override EMAIL_TO recipients')
    parser.add_argument('--failures-file', default=str(DEFAULT_FAILURES),
                        help='failure report written by main.py (refresh-failures.json)')
    parser.add_argument('--deploy', default='',
                        help='deploy outcome from the workflow (success, failure, skipped)')
    args = parser.parse_args()

    settings = load_settings()
    if args.to:
        settings['EMAIL_TO'] = args.to

    status = 'SUCCESS' if args.exit_code == 0 else 'FAILURE'
    steps = parse_steps(args.step)
    data_commit = args.data_commit.strip()
    entries, problems = dataset_rows()
    failures = load_failures(args.failures_file)
    if failures is None:
        # No report: the refresh step crashed before it could write one.
        # Only worth reporting when the refresh step itself failed (or, with
        # no step outcomes given, when the run failed).
        refresh_outcome = dict(steps).get('refresh')
        refresh_failed = (refresh_outcome in ('failure', 'cancelled') if refresh_outcome
                          else args.exit_code != 0)
        failures = [] if not refresh_failed else [
            {'job': 'refresh', 'error': 'the refresh step failed before it could write its failure report'}
        ]
    subject = build_subject(status, args.exit_code, entries, settings, failures, steps, data_commit)
    body = build_body(status, args.exit_code, entries, problems, failures, args.deploy,
                      steps, data_commit)

    try:
        SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
        SUMMARY_PATH.write_text(f'Subject: {subject}\n\n{body}\n')
        print(f'Run summary written to {SUMMARY_PATH}')
    except OSError as exc:
        print(f'Could not write {SUMMARY_PATH}: {exc}')

    print(f'Subject: {subject}')
    if args.dry_run:
        print('--- dry run: email not sent ---')
        print(body)
        return 0

    outcome, detail = send_email(subject, body, settings)
    print(detail)
    if outcome == 'sent':
        return 0
    if outcome == 'not-configured':
        print(f'Add SMTP_HOST, SMTP_USER, SMTP_PASS and EMAIL_TO to {CONFIG_PATH}')
        print('(gitignored) or export them in the job environment to enable email.')
        print('The refresh run is unaffected; the summary above is always written to disk.')
        return 2
    print('The refresh run is unaffected; see the message above.')
    return 3


if __name__ == '__main__':
    sys.exit(main())