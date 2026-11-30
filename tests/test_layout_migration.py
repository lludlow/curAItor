"""A reversible offline move must retain every byte and every personal catalog edit."""
import hashlib
import json
from pathlib import Path

import pytest

from backend.migrate_layout import make_plan, apply_plan, rollback_plan


def build_library(root, ids=('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',)):
    metadata = root / '.curaitor/models'
    metadata.mkdir(parents=True)
    models = []
    for index, model_id in enumerate(ids):
        entry = root / f'library/vae/source/model-{index}/v1'
        (entry / 'files').mkdir(parents=True)
        (entry / 'source').mkdir()
        payload = b'original weights ' + str(index).encode()
        (entry / 'files/model.safetensors').write_bytes(payload)
        (entry / 'source/description.html').write_text('<p>Original source and instructions</p>')
        files = []
        for path, role in [('files/model.safetensors', 'weights'), ('source/description.html', 'model-card')]:
            data = (entry / path).read_bytes()
            files.append({'path': path, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
                          'role': role, 'upstream_digest': {'sha256': hashlib.sha256(data).hexdigest()}})
        manifest = {'schema_version': 2, 'id': f'vae/source/model-{index}/v1', 'kind': 'vae', 'name': 'Original name',
                    'source': {'host': 'huggingface', 'repo': 'org/repo', 'commit': 'a' * 40},
                    'license': {'id': 'MIT'}, 'files': files}
        (entry / 'archive.json').write_text(json.dumps(manifest))
        (entry / 'README.md').write_text('Generated historical readme')
        (entry / 'SHA256SUMS').write_text('Original checksum record')
        # Preserve even files omitted from the old manifest.
        (entry / 'source/extra.txt').write_text('Extra original metadata')
        model = {'id': model_id, 'name': f'My personal name {index}', 'description': 'My personal notes',
                 'tags': ['mine'], 'category': 'vae', 'filename': 'model.safetensors',
                 'relative_path': str((entry / 'files/model.safetensors').relative_to(root)),
                 'size': len(payload), 'hash': {'sha256': files[0]['sha256']},
                 'source': {'provider': 'huggingface', 'url': 'https://example.com/my-custom-link', 'repo_id': 'org/repo',
                            'commit': 'a' * 40, 'filename': 'files/model.safetensors'},
                 'archive_snapshot': manifest, 'archive_manifest_path': str((entry / 'archive.json').relative_to(root))}
        (metadata / (model_id + '.json')).write_text(json.dumps(model))
        models.append(model)
    (root / '.curaitor/index.json').write_text(json.dumps(models))
    return models


def test_dry_run_does_not_move_or_change_files(tmp_path):
    original = build_library(tmp_path)[0]
    before = {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    plan = make_plan(tmp_path, 'test')
    assert len(plan['models']) == 1
    assert plan['models'][0]['target'] == 'vae/model.safetensors'
    assert {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


def test_migration_and_rollback_preserve_every_original_byte(tmp_path):
    original = build_library(tmp_path)[0]
    before = {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    plan = make_plan(tmp_path, 'test')
    result = apply_plan(tmp_path, plan)
    assert result['status'] == 'complete'
    current = json.loads((tmp_path / '.curaitor/models' / (original['id'] + '.json')).read_text())
    for field in ('id', 'name', 'description', 'tags', 'category', 'source', 'archive_snapshot'):
        assert current[field] == original[field]
    assert current['relative_path'] == 'vae/model.safetensors'
    assert current['preservation']['verification']['status'] == 'matched-upstream'
    assert not (tmp_path / 'library').exists()
    assert (tmp_path / current['archive_manifest_path']).read_bytes() == before[original['archive_manifest_path']]
    for record in plan['models'][0]['files']:
        assert (tmp_path / record['destination']).read_bytes() == before[record['source']]
    assert rollback_plan(tmp_path, plan)['status'] == 'rolled-back'
    for path, data in before.items():
        assert (tmp_path / path).read_bytes() == data


def test_collision_gets_hash_suffix_and_never_overwrites(tmp_path):
    build_library(tmp_path, ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'))
    plan = make_plan(tmp_path, 'test')
    assert len({item['target'] for item in plan['models']}) == 2
    assert sum(item['collision'] for item in plan['models']) == 1
    apply_plan(tmp_path, plan)
    for item in plan['models']:
        weight = next(file for file in item['files'] if file['kind'] == 'weights')
        assert hashlib.sha256((tmp_path / item['target']).read_bytes()).hexdigest() == weight['sha256']


def test_existing_new_download_stays_untouched(tmp_path):
    build_library(tmp_path)
    (tmp_path / 'vae').mkdir()
    (tmp_path / 'vae/model.safetensors').write_bytes(b'new download already here')
    plan = make_plan(tmp_path, 'test')
    assert plan['models'][0]['collision'] is True
    apply_plan(tmp_path, plan)
    assert (tmp_path / 'vae/model.safetensors').read_bytes() == b'new download already here'


def test_corrupt_source_aborts_without_moving_that_file(tmp_path):
    original = build_library(tmp_path)[0]
    plan = make_plan(tmp_path, 'test')
    payload = tmp_path / original['relative_path']
    payload.write_bytes(b'x' * payload.stat().st_size)
    with pytest.raises(ValueError, match='verification failed'):
        apply_plan(tmp_path, plan)
    assert payload.exists()
    assert not (tmp_path / 'vae/model.safetensors').exists()


def test_resume_after_interrupted_move(tmp_path, monkeypatch):
    build_library(tmp_path)
    plan = make_plan(tmp_path, 'test')
    original = Path.rename
    moved = []
    def interrupted(self, target):
        result = original(self, target)
        if 'files/model.safetensors' in str(self):
            moved.append(str(self))
            raise OSError('simulated process failure after rename')
        return result
    monkeypatch.setattr(Path, 'rename', interrupted)
    with pytest.raises(OSError, match='simulated'):
        apply_plan(tmp_path, plan)
    assert moved
    monkeypatch.setattr(Path, 'rename', original)
    assert apply_plan(tmp_path, plan)['status'] == 'complete'
    assert apply_plan(tmp_path, plan)['status'] == 'complete'


def test_rollback_refuses_to_overwrite_later_personal_edits(tmp_path):
    original = build_library(tmp_path)[0]
    plan = make_plan(tmp_path, 'test')
    apply_plan(tmp_path, plan)
    catalog = tmp_path / '.curaitor/models' / (original['id'] + '.json')
    edited = json.loads(catalog.read_text())
    edited['description'] = 'New notes after migration'
    catalog.write_text(json.dumps(edited))
    with pytest.raises(ValueError, match='edited after migration'):
        rollback_plan(tmp_path, plan)
    assert (tmp_path / 'vae/model.safetensors').exists()


def test_unclaimed_legacy_data_is_reported_not_removed(tmp_path):
    build_library(tmp_path)
    (tmp_path / 'library/unclaimed.txt').write_text('Do not lose me')
    with pytest.raises(ValueError, match='Uncataloged legacy files'):
        make_plan(tmp_path, 'test')


def test_symlink_is_rejected(tmp_path):
    original = build_library(tmp_path)[0]
    entry = (tmp_path / original['archive_manifest_path']).parent
    (entry / 'source/linked.txt').symlink_to('/etc/passwd')
    with pytest.raises(ValueError, match='symlink'):
        make_plan(tmp_path, 'test')


def test_tampered_plan_is_rejected_before_any_backup_or_move(tmp_path):
    original = build_library(tmp_path)[0]
    plan = make_plan(tmp_path, 'test')
    plan['migration_id'] = '../../outside'
    with pytest.raises(ValueError, match='unsafe migration plan'):
        apply_plan(tmp_path, plan)
    assert (tmp_path / original['relative_path']).exists()
    assert not (tmp_path / '.curaitor/migrations').exists()


def test_independent_audit_checks_new_layout_and_existing_download(tmp_path):
    import shutil
    if not shutil.which('sha256sum'):
        pytest.skip('GNU sha256sum is required for the independent audit')
    from scripts.verify_layout_migration import verify
    models = build_library(tmp_path, ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'))
    new_payload = tmp_path / 'loras/new.safetensors'
    new_payload.parent.mkdir()
    new_payload.write_bytes(b'Already downloaded')
    current = {'id': 'cccccccc-cccc-cccc-cccc-cccccccccccc', 'name': 'New model', 'category': 'loras',
               'relative_path': 'loras/new.safetensors', 'hash': {'sha256': hashlib.sha256(new_payload.read_bytes()).hexdigest()}}
    (tmp_path / '.curaitor/models' / (current['id'] + '.json')).write_text(json.dumps(current))
    (tmp_path / '.curaitor/index.json').write_text(json.dumps(models + [current]))
    plan = make_plan(tmp_path, 'test')
    apply_plan(tmp_path, plan)
    report = verify(tmp_path, plan)
    assert report['status'] == 'verified'
    assert report['catalog_entries'] == 3
    assert report['migrated_models'] == 2
    assert report['new_downloads_verified_unchanged'] == 1
    assert report['weight_samples_independently_verified_with_sha256sum'] == 2
