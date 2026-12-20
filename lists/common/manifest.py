"""Row counts + refresh date for the data-site index page (manifest.json)."""

import json
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent.parent / 'public' / 'data'
MANIFEST_EXCLUDE = {'cusip_tickers.json', 'manifest.json'}


def count_rows(data):
    # Sector grouping file: rows are the holdings inside each sector.
    # ETF groups file: rows are the tickers inside each group.
    if isinstance(data, list):
        if data and all(isinstance(row, dict) and isinstance(row.get('Comps'), list) for row in data):
            return sum(len(row['Comps']) for row in data)
        if data and all(isinstance(row, dict) and isinstance(row.get('Items'), list) for row in data):
            return sum(len(row['Items']) for row in data)
        return len(data)
    if isinstance(data, dict):
        return len(data)
    return None


def write_manifest(data_dir=DATA_DIR):
    # Written by main.py after the refresh jobs and rewritten by
    # validate_data.py after validation, so files that validation
    # restored or removed are counted as they will ship. A failed job's
    # previous file is counted under the new date; which datasets are
    # stale is disclosed by refresh-failures.json, not the manifest.
    datasets = []
    for path in sorted(Path(data_dir).glob('*.json')):
        if path.name in MANIFEST_EXCLUDE:
            continue
        with path.open() as data_file:
            rows = count_rows(json.load(data_file))
        if rows is not None:
            datasets.append({'file': path.name, 'rows': rows})
    manifest = {
        'generatedAt': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'datasets': datasets,
    }
    with (Path(data_dir) / 'manifest.json').open('w') as manifest_file:
        json.dump(manifest, manifest_file, indent=2)
    print(f'manifest.json: {len(datasets)} datasets')
