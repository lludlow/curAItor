"""Independent post-migration inventory and SHA-256 audit (no model execution).

GNU sha256sum verifies every supporting file and a bounded weight sample, in
addition to the migration's full before/after hashes of every weight. Non-migrated
catalog records and payloads are also checked unchanged. Run on Linux with the
application still stopped. Report JSON contains counts, not personal catalog data.
"""
import argparse
import json
import subprocess
from collections import Counter
from pathlib import Path


def checksum(path):
    data = subprocess.check_output(['sha256sum', '--zero', '--', str(path)])
    return data.split(b' ', 1)[0].decode('ascii')


def verify(root, plan):
    journal = root / '.curaitor/migrations' / plan['migration_id']
    state = json.loads((journal / 'state.json').read_text())
    assert state['status'] == 'complete', 'Migration has not completed'
    models = {path.stem: json.loads(path.read_text()) for path in (root / '.curaitor/models').glob('*.json')}
    assert sorted(models) == plan['catalog_ids']
    index = {model['id']: model for model in json.loads((root / '.curaitor/index.json').read_text())}
    assert index == models
    moved = {item['id'] for item in plan['models']}
    samples = set()
    for item in sorted(plan['models'], key=lambda item: next(f['size'] for f in item['files'] if f['kind'] == 'weights')):
        if item['before']['category'] not in samples or item['collision']:
            samples.add(item['id'])
            samples.add(item['before']['category'])
    weights_checked = support_checked = unmigrated_checked = 0
    for item in plan['models']:
        model = models[item['id']]
        assert model['relative_path'] == item['target']
        assert model['filename'] == Path(item['target']).name
        for key, value in item['before'].items():
            if key not in ('relative_path', 'filename', 'archive_manifest_path', 'preservation'):
                assert model[key] == value, 'Personal/source metadata changed: ' + key
        original_manifest = root / model['archive_manifest_path']
        assert json.loads(original_manifest.read_text()) == item['before']['archive_snapshot']
        for record in item['files']:
            old, new = root / record['source'], root / record['destination']
            assert not old.exists(), 'Legacy duplicate remains'
            assert new.is_file() and new.stat().st_size == record['size']
            assert new.stat().st_uid == plan['owner']['uid'] and new.stat().st_gid == plan['owner']['gid']
            assert new.stat().st_mode & 0o200, 'Managed file is not owner-writable'
            if record['kind'] != 'weights' or item['id'] in samples:
                assert checksum(new) == record['sha256'], 'Independent checksum mismatch'
                if record['kind'] == 'weights':
                    weights_checked += 1
                else:
                    support_checked += 1
        mapping = json.loads((root / item['supporting'] / 'path-map.json').read_text())
        assert mapping['files'] == [{'from': record['source'], 'to': record['destination'], 'sha256': record['sha256']} for record in item['files']]
        for record in model['preservation']['files']:
            assert (root / record['path']).is_file(), 'Preserved source link is broken'
    for model_id in models.keys() - moved:
        before = json.loads((journal / 'backup/models' / (model_id + '.json')).read_text())
        assert models[model_id] == before, 'A non-migrated catalog record changed'
        assert checksum(root / before['relative_path']) == before['hash']['sha256']
        unmigrated_checked += 1
    assert not (root / 'library').exists(), 'Legacy model layout remains'
    return {'status': 'verified', 'catalog_entries': len(models), 'migrated_models': len(moved),
            'weight_bytes': plan['weight_bytes'], 'support_bytes': plan['support_bytes'],
            'all_files_verified_before_and_after_by_migration': state['files_verified'],
            'support_files_independently_verified_with_sha256sum': support_checked,
            'weight_samples_independently_verified_with_sha256sum': weights_checked,
            'new_downloads_verified_unchanged': unmigrated_checked,
            'personal_metadata_and_source_snapshots_preserved': True,
            'legacy_layout_removed': True,
            'categories': dict(Counter(model['category'] for model in models.values()))}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path('/library'))
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    report = verify(args.root.resolve(), json.loads(args.plan.read_text()))
    args.report.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report), flush=True)
