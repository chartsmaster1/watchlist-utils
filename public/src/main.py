
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(filename='error.log', filemode='w', format='%(levelname)s - %(message)s')

# Failure report for the workflow's email step: every job that fails to
# populate is listed here (job name + one-line error) so the admin gets
# an email naming the failed datasets. Written on every run, even a
# clean one (empty list), and never committed — the workflow only
# commits public/data. Lives at the repo root, next to error.log.
FAILURES_PATH = Path(__file__).resolve().parent.parent.parent / 'refresh-failures.json'


def short_error(e):
    # One line, so the email stays readable.
    text = str(e).splitlines()[0][:300] if str(e) else type(e).__name__
    return text


def write_failures(failures):
    report = {
        'generatedAt': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'failures': failures,
    }
    with FAILURES_PATH.open('w') as report_file:
        json.dump(report, report_file, indent=2)

# local scripts
import prep_nasdaq
import prep_sandp_sectors
import prep_companies_market_cap
import prep_coins_market_cap
import prep_etfs_market_cap
import prep_etf_groups
import prep_russell_1000
import prep_arkk
import prep_ark
import prep_schd
import prep_qqq
import prep_russell_2000
import prep_global_etfs
import prep_grouping_etfs
import prep_top100
import prep_dividend_aristocrats
import prep_spdr
import prep_berkshire
import validate_data
from common.manifest import write_manifest


def dataset_stamps():
    """mtime of each validated dataset's JSON + CSV, to see what a job wrote."""
    stamps = {}
    for filename in validate_data.LIST_FILES:
        paths = (validate_data.DATA_DIR / filename,
                 validate_data.DATA_DIR / validate_data.csv_name_for(filename))
        stamps[filename] = tuple(p.stat().st_mtime_ns if p.exists() else None for p in paths)
    return stamps


def gate_written_datasets(name, before, failures):
    # Validate every dataset the job just wrote, before later jobs read
    # it: a bad stocks.json or spy.json is put back to its previous good
    # version here, so downstream jobs never build from it.
    after = dataset_stamps()
    for filename in validate_data.LIST_FILES:
        if after[filename] == before[filename]:
            continue
        try:
            validate_data.validate_dataset(filename)
        except Exception as e:
            error = short_error(e)
            print(f'{name}: {filename} failed validation: {error} (restoring previous files)')
            failures.append({'job': f'{name} ({filename})', 'error': error})
            validate_data.restore_file(filename)
            validate_data.restore_file(validate_data.csv_name_for(filename))


def main():
    # Market-cap data must exist before index preparers sort against it.
    # SPDR runs second so fresh spy.json/dia.json exist before the jobs
    # that enrich sectors from them (SCHD/QQQ/Russell 2000/Berkshire)
    # and before the sectors job, which is built from the sector SPDR lists.
    # Every job is optional: a failure is recorded (job name + one-line
    # error) and the rest keep running, so one bad source never stops the
    # other lists from updating. A failed job writes nothing, so its
    # previous file stays in place and the manifest, commit and deploy
    # still run. Failures are reported at the end of the run instead of
    # aborting it — see refresh-failures.json and the workflow's notify
    # step (notify_run.py). Downstream jobs that enrich from a failed
    # job's files build from the previous month's files; they do not
    # fail, and only the job that actually failed is listed.
    # Every dataset a job writes is validated right after that job
    # (gate_written_datasets); a file that fails is restored to its
    # previous good version before any later job reads it.
    jobs = [
        ('companies', prep_companies_market_cap.read_prep_companies_market_cap),
        ('SPDR ETFs', prep_spdr.read_prep_spdr),
        ('nasdaq', prep_nasdaq.read_prep_nasdaq),
        ('ETFs', prep_etfs_market_cap.read_prep_etfs_market_cap),
        ('coins', prep_coins_market_cap.read_prep_coins),
        ('Russell 1000', prep_russell_1000.read_prep_russell),
        ('Top 100', prep_top100.read_prep_top100),
        ('Dividend Aristocrats', prep_dividend_aristocrats.read_prep_dividend_aristocrats),
        ('ARKK', prep_arkk.read_prep_arkk),
        ('ARKW', prep_ark.read_prep_arkw),
        ('ARKG', prep_ark.read_prep_arkg),
        ('ARKF', prep_ark.read_prep_arkf),
        ('ARKX', prep_ark.read_prep_arkx),
        ('ARKQ', prep_ark.read_prep_arkq),
        ('SCHD', prep_schd.read_prep_schd),
        ('QQQ', prep_qqq.read_prep_qqq),
        ('Russell 2000', prep_russell_2000.read_prep_russell_2000),
        ('MSCI ACWI', prep_global_etfs.read_prep_acwi),
        ('MSCI EAFE', prep_global_etfs.read_prep_efa),
        ('MSCI Emerging Markets', prep_global_etfs.read_prep_eem),
        ('SMH Semiconductors', prep_grouping_etfs.read_prep_smh),
        ('SOXX Semiconductors', prep_grouping_etfs.read_prep_soxx),
        ('IYR Real Estate', prep_grouping_etfs.read_prep_iyr),
        ('GDX Gold Miners', prep_grouping_etfs.read_prep_gdx),
        ('XBI Biotech', prep_grouping_etfs.read_prep_xbi),
        ('KRE Regional Banks', prep_grouping_etfs.read_prep_kre),
        ('ICLN Clean Energy', prep_grouping_etfs.read_prep_icln),
        ('s&p sectors', prep_sandp_sectors.prep_spy_sectors),
        ('Berkshire Hathaway', prep_berkshire.read_prep_berkshire),
        ('ETF groups', prep_etf_groups.read_prep_etf_groups),
    ]
    failures = []
    for name, job in jobs:
        before = dataset_stamps()
        try:
            job()
        except Exception as e:
            error = short_error(e)
            print(f'{name} failed: {error}')
            failures.append({'job': name, 'error': error})
        gate_written_datasets(name, before, failures)

    write_manifest()
    write_failures(failures)
    if failures:
        print(f'{len(failures)} dataset(s) failed: '
              f'{", ".join(f["job"] for f in failures)} (see refresh-failures.json)')


if __name__ == '__main__':
    main()


# # save json files to frontend
# file_list = os.listdir('data/')

# for f in file_list:

#     try:
#         src_dir = os.path.join('data/', f)
#         des_dir = os.path.join('../frontend/src/data/', f)
#         shutil.copyfile(src_dir, des_dir)
#         print(f)

#     except Exception as e:
#         print(e)