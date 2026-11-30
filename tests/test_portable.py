"""Portable standalone sidecars (increment 1 of docs/portable-library-spec.md).

Every scenario runs in a temporary library; nothing touches a real library.
"""
import asyncio
import hashlib
import json
import os
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from backend import config
from backend.services import civitai, library, metadata, portable, portable_catalog, preservation, retrieval

PAYLOAD = b'verified lora weights'
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
DOWNLOAD = 'https://civitai.com/api/download/models/20?fileId=30'


def point_at(root: Path, monkeypatch):
    monkeypatch.setattr(config, 'LIBRARY_PATH', root)
    for name, relative in {'METADATA_DIR': '.curaitor', 'MODELS_DIR': '.curaitor/models',
                           'THUMBNAILS_DIR': '.curaitor/thumbnails', 'INDEX_FILE': '.curaitor/index.json',
                           'CONFIG_FILE': '.curaitor/config.json', 'CATEGORIES_FILE': '.curaitor/categories.json'}.items():
        monkeypatch.setattr(metadata, name, root / relative)
    monkeypatch.setattr(retrieval, 'THUMBNAILS_DIR', root / '.curaitor/thumbnails')


@pytest.fixture(autouse=True)
def lib(tmp_path, monkeypatch):
    root = tmp_path / 'library'
    root.mkdir()
    point_at(root, monkeypatch)
    monkeypatch.setattr(config, 'CIVITAI_API_KEY', '')
    monkeypatch.setattr(config, 'HUGGINGFACE_TOKEN', '')
    metadata.initialize_library()
    return root


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError('network access during an offline operation')
    monkeypatch.setattr(httpx, 'AsyncClient', refuse)
    monkeypatch.setattr(httpx, 'Client', refuse)


@pytest.fixture
def source(monkeypatch):
    model = {'id': 10, 'name': 'Example', 'description': '<p>Model guidance.</p>', 'modelVersions': []}
    version = {'id': 20, 'modelId': 10, 'baseModel': 'Example family', 'description': '<p>Version guidance.</p>',
               'trainedWords': ['sksstyle'], 'images': [],
               'files': [{'id': 30, 'name': 'model.safetensors', 'type': 'Model', 'sizeKB': 1,
                          'hashes': {'SHA256': DIGEST}, 'downloadUrl': DOWNLOAD}]}
    model['modelVersions'] = [version]
    monkeypatch.setattr(civitai, 'get_model_raw', AsyncMock(return_value=model))
    monkeypatch.setattr(civitai, 'get_version_raw', AsyncMock(return_value=version))
    return model, version


def serve(monkeypatch, content=PAYLOAD):
    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=content))
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client_type(transport=transport, **kw))


def put(root: Path, relative: str, data: bytes = b'weights') -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def discard_catalog(root: Path):
    shutil.rmtree(root / '.curaitor')
    metadata.initialize_library()
    return portable_catalog.rebuild_catalog()


def sidecar(root: Path, relative: str) -> dict:
    return json.loads((root / (relative + '.json')).read_text())


# 1. Complete-filename sidecars round-trip; same stem stays distinct.
def test_formats_round_trip_and_same_stem_files_are_distinct(lib):
    for relative in ('loras/style.safetensors', 'llm/style.gguf', 'checkpoints/old.ckpt'):
        put(lib, relative, relative.encode())
    put(lib, 'loras/style.gguf', b'other bytes')
    made = {r: library.catalog_model(r, Path(r).stem.title(), Path(r).parts[0], preserve_path=True)
            for r in ('loras/style.safetensors', 'loras/style.gguf', 'llm/style.gguf', 'checkpoints/old.ckpt')}
    assert (lib / 'loras/style.safetensors.json').is_file() and (lib / 'loras/style.gguf.json').is_file()
    assert sidecar(lib, 'loras/style.gguf')['files'][0]['path'] == 'style.gguf'
    assert sidecar(lib, 'loras/style.safetensors')['id'] != sidecar(lib, 'loras/style.gguf')['id']
    result = discard_catalog(lib)
    assert result['imported'] == 4 and not result['issues']
    rebuilt = {m.relative_path: m for m in metadata.load_all_models()}
    for relative, original in made.items():
        assert rebuilt[relative].id == original.id
        assert rebuilt[relative].portable


# 2/3. The Civitai reset scenario, then a move to another library root.
def test_civitai_download_survives_catalog_reset_and_library_move(source, monkeypatch, lib, tmp_path):
    serve(monkeypatch)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    doc = sidecar(lib, 'loras/model.safetensors')
    member = doc['files'][0]
    assert doc['sources']['primary']['model_id'] == 10 and doc['sources']['primary']['version_id'] == 20
    assert member['file_id'] == 30 and member['published_hashes']['sha256'] == DIGEST
    assert member['hashes']['sha256'] == DIGEST and member['verification']['status'] == 'verified'
    assert all(s['path'].startswith('model.safetensors.assets/') for s in doc['supporting'] if 'path' in s)
    assert (lib / 'loras/model.safetensors.assets/source/version.json').is_file()
    assert not (lib / '.curaitor/supporting').exists()

    library.update_model_metadata(model.id, {'name': 'My LoRA', 'description': 'Mine', 'tags': ['personal']})
    discard_catalog(lib)
    rebuilt = metadata.load_model(model.id)
    assert (rebuilt.name, rebuilt.description, rebuilt.tags) == ('My LoRA', 'Mine', ['personal'])
    assert {'name', 'description', 'tags'} <= set(rebuilt.overrides)
    assert (rebuilt.source.model_id, rebuilt.source.version_id, rebuilt.source.file_id) == (10, 20, 30)
    assert rebuilt.preservation['usage']['activation']['trigger_words'] == ['sksstyle']
    view = preservation.preservation_view(rebuilt)
    assert view['current_verification'] == 'unverified'  # rebuilt evidence is historical
    captured = [f for f in view['files'] if f['status'] == 'captured']
    assert captured and all((lib / f['path']).is_file() for f in captured)
    asyncio.run(preservation.refresh_material(model.id))
    refreshed = metadata.load_model(model.id)
    assert refreshed.name == 'My LoRA' and refreshed.description == 'Mine'
    assert portable_catalog.current_verification(refreshed) == 'verified'

    # Move the complete bundle to a different root: scan and import need no network.
    other = tmp_path / 'elsewhere'
    (other / 'loras').mkdir(parents=True)
    for name in ('model.safetensors', 'model.safetensors.json', 'model.safetensors.assets'):
        shutil.move(str(lib / 'loras' / name), str(other / 'loras' / name))
    point_at(other, monkeypatch)
    metadata.initialize_library()
    refuse = lambda *a, **k: (_ for _ in ()).throw(AssertionError('network during scan'))
    monkeypatch.setattr(httpx, 'AsyncClient', refuse)
    assert portable_catalog.rebuild_catalog()['imported'] == 1
    moved = metadata.load_model(model.id)
    assert moved.name == 'My LoRA' and (other / moved.relative_path).is_file()
    assert str(lib) not in (other / 'loras/model.safetensors.json').read_text()
    serve(monkeypatch)
    asyncio.run(preservation.refresh_material(model.id))
    assert metadata.load_model(model.id).name == 'My LoRA'


# 8. Refresh keeps blank overrides and unknown fields; failures retain the record.
def test_refresh_preserves_blank_overrides_unknown_fields_and_failed_state(source, monkeypatch, lib):
    serve(monkeypatch)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    library.update_model_metadata(model.id, {'description': ''})
    path = lib / 'loras/model.safetensors.json'
    doc = json.loads(path.read_text())
    doc['x_custom'] = {'kept': True}
    doc['metadata']['x_rating'] = 5
    path.write_text(json.dumps(doc))
    portable_catalog.rebuild_catalog()  # load the external edit before app edits resume
    asyncio.run(preservation.refresh_material(model.id))
    doc = json.loads(path.read_text())
    assert doc['x_custom'] == {'kept': True} and doc['metadata']['x_rating'] == 5
    assert doc['metadata']['description'] == '' and 'description' in doc['metadata']['overrides']

    before = path.read_bytes()
    monkeypatch.setattr(civitai, 'get_version_raw', AsyncMock(side_effect=httpx.ConnectError('offline')))
    with pytest.raises(httpx.ConnectError):
        asyncio.run(preservation.refresh_material(model.id))
    assert path.read_bytes() == before


def test_hash_mismatch_after_success_clears_current_verification(source, monkeypatch, lib):
    serve(monkeypatch)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    assert portable_catalog.current_verification(metadata.load_model(model.id)) == 'verified'
    (lib / 'loras/model.safetensors').write_bytes(b'tampered')
    assert portable_catalog.current_verification(metadata.load_model(model.id)) == 'unverified'
    with pytest.raises(ValueError, match='does not match'):
        asyncio.run(preservation.refresh_material(model.id))
    current = metadata.load_model(model.id)
    assert portable_catalog.current_verification(current) == 'mismatch'
    member = sidecar(lib, 'loras/model.safetensors')['files'][0]
    assert member['verification']['status'] == 'mismatch'
    assert member['verification']['previous_sha256'] == DIGEST
    assert member['published_hashes']['sha256'] == DIGEST
    assert current.preservation  # prior source evidence retained


# 14. Rebuild shows historical evidence as unverified until rehashed.
def test_rebuild_is_unverified_until_explicit_rehash(lib):
    put(lib, 'llm/model.gguf', PAYLOAD)
    model = library.catalog_model('llm/model.gguf', 'Model', 'llm', preserve_path=True)
    library.compute_hash(model.id)
    assert portable_catalog.current_verification(metadata.load_model(model.id)) == 'no-published-hash'
    discard_catalog(lib)
    rebuilt = metadata.load_model(model.id)
    assert rebuilt.hash == {'sha256': DIGEST}
    assert portable_catalog.current_verification(rebuilt) == 'unverified'
    library.compute_hash(model.id)
    assert portable_catalog.current_verification(metadata.load_model(model.id)) == 'no-published-hash'


# 9. Bad metadata stays untouched and produces visible issues.
def test_invalid_foreign_future_duplicate_and_orphan_sidecars_are_reported(lib):
    put(lib, 'loras/broken.safetensors')
    (lib / 'loras/broken.safetensors.json').write_text('{not json')
    put(lib, 'loras/foreign.safetensors')
    (lib / 'loras/foreign.safetensors.json').write_text('{"modelId": 1}')
    put(lib, 'loras/future.safetensors')
    future = {'schema': 'portable-model', 'schema_version': 9, 'kind': 'file',
              'id': '11111111-1111-4111-8111-111111111111', 'metadata': {'name': 'Future'},
              'files': [{'id': 'payload', 'path': 'future.safetensors'}]}
    (lib / 'loras/future.safetensors.json').write_text(json.dumps(future))
    put(lib, 'loras/a.safetensors')
    original = library.catalog_model('loras/a.safetensors', 'A', 'loras', preserve_path=True)
    put(lib, 'copy/a.safetensors')
    shutil.copy(lib / 'loras/a.safetensors.json', lib / 'copy/a.safetensors.json')
    (lib / 'loras/gone.safetensors.json').write_text((lib / 'loras/a.safetensors.json').read_text()
                                                     .replace('"a.safetensors"', '"gone.safetensors"'))
    snapshots = {p: p.read_bytes() for p in lib.rglob('*.json') if '.curaitor' not in p.parts}

    result = library.scan_library()
    kinds = {issue['type'] for issue in result['issues']}
    assert {'invalid-sidecar', 'foreign-sidecar', 'future-schema', 'duplicate-id', 'orphan-sidecar'} <= kinds
    for relative in ('loras/broken.safetensors', 'loras/foreign.safetensors'):
        with pytest.raises(portable.PortableConflict):
            library.catalog_model(relative, 'Replacement', 'loras', preserve_path=True)
    rebuilt = portable_catalog.rebuild_catalog()
    assert any(i['type'] == 'duplicate-id' for i in rebuilt['issues'])
    future_model = next(m for m in metadata.load_all_models() if m.name == 'Future')
    assert future_model.portable['read_only']
    with pytest.raises(portable.PortableConflict):
        library.update_model_metadata(future_model.id, {'name': 'Edited'})
    assert metadata.load_model(original.id).relative_path == 'loras/a.safetensors'
    assert {p: p.read_bytes() for p in snapshots} == snapshots  # nothing rewritten


# 16. Supporting references cannot escape the assets boundary.
@pytest.mark.parametrize('reference', ['../secret.txt', '/etc/passwd', 'x.safetensors.assets/../../y',
                                       'other.safetensors.assets/a.json', 'x.safetensors'])
def test_supporting_references_are_contained(reference):
    doc = {'schema': 'portable-model', 'schema_version': 1, 'kind': 'file',
           'id': '22222222-2222-4222-8222-222222222222', 'metadata': {'name': 'x'},
           'files': [{'id': 'payload', 'path': 'x.safetensors'}],
           'supporting': [{'path': reference, 'status': 'available'}]}
    assert portable.validate_document(doc, 'x.safetensors')


def test_symlinked_asset_cannot_escape(lib, tmp_path):
    payload = put(lib, 'loras/x.safetensors')
    (lib / 'loras/x.safetensors.assets').mkdir()
    outside = tmp_path / 'outside.txt'
    outside.write_text('secret')
    (lib / 'loras/x.safetensors.assets/leak.txt').symlink_to(outside)
    with pytest.raises(portable.PortableError):
        portable.resolve_asset(portable.file_bundle(payload), 'x.safetensors.assets/leak.txt')


# 10. App moves carry assets; stale revisions and read-only libraries are reported.
def test_rename_and_move_carry_sidecar_and_assets(source, monkeypatch, lib):
    serve(monkeypatch)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    library.update_model_metadata(model.id, {'filename': 'renamed', 'subfolder': 'styles'})
    moved = metadata.load_model(model.id)
    assert moved.relative_path == 'loras/styles/renamed.safetensors'
    assert not list((lib / 'loras').glob('model.safetensors*'))
    doc = sidecar(lib, moved.relative_path)
    assert doc['files'][0]['path'] == 'renamed.safetensors'
    assert all(f['path'].startswith('loras/styles/renamed.safetensors.assets/')
               for f in moved.preservation['files'] if f.get('path'))
    assert all((lib / f['path']).is_file() for f in moved.preservation['files'] if f.get('path'))
    discard_catalog(lib)
    assert metadata.load_model(model.id).relative_path == 'loras/styles/renamed.safetensors'


def test_stale_revision_and_read_only_library_never_report_false_success(lib):
    put(lib, 'loras/x.safetensors')
    model = library.catalog_model('loras/x.safetensors', 'X', 'loras', preserve_path=True)
    path = lib / 'loras/x.safetensors.json'
    external = json.loads(path.read_text())
    external['metadata']['name'] = 'Edited elsewhere'
    path.write_text(json.dumps(external))
    with pytest.raises(portable.StaleRevision):
        library.update_model_metadata(model.id, {'name': 'App edit'})
    assert json.loads(path.read_text())['metadata']['name'] == 'Edited elsewhere'
    assert portable_catalog.rebuild_catalog()['updated'] == 1
    assert metadata.load_model(model.id).name == 'Edited elsewhere'

    if os.geteuid() == 0:
        pytest.skip('root ignores directory permissions')
    os.chmod(lib / 'loras', 0o555)
    try:
        with pytest.raises(portable.ReadOnlyLibrary):
            library.update_model_metadata(model.id, {'name': 'Unsaved'})
    finally:
        os.chmod(lib / 'loras', 0o755)
    assert metadata.load_model(model.id).name == 'Edited elsewhere'
    assert json.loads(path.read_text())['metadata']['name'] == 'Edited elsewhere'


# 13. Publication never exposes partial payloads; abandoned markers are reported.
def test_marked_payloads_are_ignored_and_abandoned_markers_reported(source, monkeypatch, lib):
    put(lib, 'loras/partial.safetensors')
    (lib / 'loras/partial.safetensors.importing').write_text('')
    result = library.scan_library()
    assert not any(u['relative_path'] == 'loras/partial.safetensors' for u in result['untracked'])
    assert any(i['type'] == 'incomplete-acquisition' for i in result['issues'])

    observed = []
    original_move = portable_catalog._move
    def watch(src, dst):
        original_move(src, dst)
        observed.append(library.scan_for_untracked())
    monkeypatch.setattr(portable_catalog, '_move', watch)
    serve(monkeypatch)
    asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    assert observed and all(not any(u['relative_path'] == 'loras/model.safetensors' for u in scan) for scan in observed)


def test_failed_publication_removes_the_bundle(source, monkeypatch, lib):
    serve(monkeypatch)
    monkeypatch.setattr(metadata, 'save_model', lambda model: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):
        asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    assert not [p for p in (lib / 'loras').iterdir()]
    assert not list((lib / '.curaitor/transfers').iterdir())


# 12/17/19. Export of an existing catalog.
def legacy_model(lib, relative='loras/old.safetensors', capture_text=None):
    put(lib, relative, PAYLOAD)
    model_id = '33333333-3333-4333-8333-333333333333'
    gen = lib / '.curaitor/supporting' / model_id / 'gen1'
    gen.mkdir(parents=True)
    (gen / 'version.json').write_text(capture_text or json.dumps({'id': 20}))
    (gen / 'preview.webp').write_bytes(b'RIFFimage')
    from backend.schemas.model import ModelMetadata, ModelSource
    model = ModelMetadata(id=model_id, name='Old', filename=Path(relative).name, category='custom_family',
                          relative_path=relative, hash={'sha256': DIGEST}, description='Personal',
                          source=ModelSource(provider='civitai', model_id=10, version_id=20, file_id=30),
                          group_id='44444444-4444-4444-8444-444444444444',
                          preservation={'provider': 'civitai', 'usage': {'base_family': 'Fam'}, 'files': [
                              {'kind': 'metadata', 'label': 'Version', 'status': 'captured',
                               'path': f'.curaitor/supporting/{model_id}/gen1/version.json'},
                              {'kind': 'preview', 'label': 'Preview', 'status': 'captured',
                               'path': f'.curaitor/supporting/{model_id}/gen1/preview.webp'},
                              {'kind': 'license', 'label': 'License', 'status': 'unavailable', 'reason': 'None published'}]})
    metadata.save_model(model)
    metadata.rebuild_index()
    return model


def test_export_publishes_independent_records_without_moving_weights(lib):
    model = legacy_model(lib)
    plan = portable_catalog.export_catalog(dry_run=True)
    assert plan['planned'] and not (lib / 'loras/old.safetensors.json').exists()
    result = portable_catalog.export_catalog(dry_run=False)
    assert result['exported'] == 1 and not result['errors']
    assert (lib / 'loras/old.safetensors').read_bytes() == PAYLOAD
    assert (lib / '.curaitor/supporting').is_dir()  # old assets left intact
    doc = sidecar(lib, 'loras/old.safetensors')
    assert doc['extensions']['legacy_group_id'] == model.group_id
    assert {s['status'] for s in doc['supporting']} == {'available', 'unavailable'}
    assert (lib / 'loras/old.safetensors.assets/source/preview.webp').read_bytes() == b'RIFFimage'

    shutil.rmtree(lib / '.curaitor')
    metadata.initialize_library()
    portable_catalog.rebuild_catalog()
    rebuilt = metadata.load_model(model.id)
    assert (rebuilt.name, rebuilt.description, rebuilt.group_id) == ('Old', 'Personal', model.group_id)
    assert rebuilt.source.file_id == 30 and rebuilt.preservation['usage'] == {'base_family': 'Fam'}
    assert any(c.id == 'custom_family' for c in metadata.load_categories())
    assert all((lib / f['path']).is_file() for f in rebuilt.preservation['files'] if f.get('path'))


def test_export_sanitizes_portable_copies_only(lib):
    secret = {'url': 'https://cdn.example.com/x.safetensors?X-Amz-Signature=abc&token=t0k&keep=1',
              'local': '/Users/someone/models/x.safetensors', 'Authorization': 'Bearer hunter2'}
    model = legacy_model(lib, capture_text=json.dumps(secret))
    original = lib / '.curaitor/supporting' / model.id / 'gen1/version.json'
    portable_catalog.export_catalog(dry_run=False)
    copied = (lib / 'loras/old.safetensors.assets/source/version.json').read_text()
    for leaked in ('abc', 't0k', '/Users/someone', 'hunter2'):
        assert leaked not in copied
    assert 'keep=1' in copied
    assert json.loads(original.read_text()) == secret
    entry = next(s for s in sidecar(lib, 'loras/old.safetensors')['supporting'] if s.get('label') == 'Version')
    assert entry['sanitized'] is True


def test_failed_export_leaves_catalog_usable(lib, monkeypatch):
    model = legacy_model(lib)
    monkeypatch.setattr(portable_catalog, 'write_document', lambda *a, **k: (_ for _ in ()).throw(OSError('boom')))
    result = portable_catalog.export_catalog(dry_run=False)
    assert result['errors'] and result['exported'] == 0
    assert not (lib / 'loras/old.safetensors.json').exists()
    assert not (lib / 'loras/old.safetensors.assets').exists()
    current = metadata.load_model(model.id)
    assert current.portable is None and current.preservation == model.preservation


def test_export_reports_existing_metadata_instead_of_overwriting(lib):
    legacy_model(lib)
    (lib / 'loras/old.safetensors.json').write_text('{"someone": "else"}')
    result = portable_catalog.export_catalog(dry_run=False)
    assert result['conflicts'] and result['exported'] == 0
    assert json.loads((lib / 'loras/old.safetensors.json').read_text()) == {'someone': 'else'}


def test_redaction_of_unknown_fields_on_write(lib):
    put(lib, 'loras/x.safetensors')
    model = library.catalog_model('loras/x.safetensors', 'X', 'loras', preserve_path=True)
    path = lib / 'loras/x.safetensors.json'
    doc = json.loads(path.read_text())
    doc['extensions']['tool'] = {'api_key': 'sk-123', 'origin': 'https://a.example/f?sig=zz'}
    path.write_text(json.dumps(doc))
    portable_catalog.rebuild_catalog()
    library.update_model_metadata(model.id, {'notes': 'kept in /home/me/stuff'})
    written = path.read_text()
    assert 'sk-123' not in written and 'sig=zz' not in written and '/home/me' not in written
    assert json.loads(written)['extensions']['tool']['origin'] == 'https://a.example/f'


def test_delete_removes_the_whole_bundle(source, monkeypatch, lib):
    serve(monkeypatch)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    assert (lib / 'loras/model.safetensors.assets').is_dir()
    result = library.delete_library_model(model.id)
    assert result['file_deleted']
    leftovers = list((lib / 'loras').glob('model.safetensors*')) if (lib / 'loras').exists() else []
    assert leftovers == []


@pytest.mark.parametrize('tamper', ['reassigned', 'corrupt'])
def test_delete_refuses_a_standalone_model_whose_sidecar_belongs_elsewhere(source, monkeypatch, lib, tmp_path, tamper):
    serve(monkeypatch)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    hosts = tmp_path / 'hosts'
    monkeypatch.setattr(config, 'HOSTS_ROOT', hosts)
    (hosts / 'gpu').mkdir(parents=True)
    from backend.services import sync
    sync.sync_model_to_host(model.id, 'gpu')
    meta_path = lib / 'loras/model.safetensors.json'
    if tamper == 'reassigned':
        doc = json.loads(meta_path.read_text())
        doc['id'] = '99999999-9999-4999-8999-999999999999'
        meta_path.write_text(json.dumps(doc))
    else:
        meta_path.write_text('{not json')
    with pytest.raises(portable.PortableConflict, match='does not belong'):
        library.delete_library_model(model.id)
    assert (lib / 'loras/model.safetensors').read_bytes() == PAYLOAD
    assert (lib / 'loras/model.safetensors.assets').is_dir()
    assert (hosts / 'gpu/loras/model.safetensors').exists(), 'a refused delete must not clean hosts first'
    assert metadata.load_model(model.id) is not None


def test_delete_still_removes_a_standalone_model_with_no_sidecar(source, monkeypatch, lib):
    serve(monkeypatch)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    (lib / 'loras/model.safetensors.json').unlink()
    result = library.delete_library_model(model.id)
    assert result['file_deleted'] and not (lib / 'loras/model.safetensors').exists()


def test_api_scan_reports_issues_and_reinitialize_imports_sidecars(lib):
    from fastapi.testclient import TestClient
    from backend.app import app
    client = TestClient(app)
    upload = client.post('/api/models/upload', data={'name': 'Test', 'category': 'loras'},
                         files={'file': ('x.safetensors', b'abc')}).json()
    assert client.put(f"/api/models/{upload['id']}", json={'name': 'Edited', 'notes': 'n'}).status_code == 200
    shutil.rmtree(lib / '.curaitor')
    response = client.post('/api/library/initialize', json={})
    assert response.status_code == 200 and response.json()['portable']['imported'] == 1
    restored = client.get(f"/api/models/{upload['id']}").json()
    assert (restored['name'], restored['notes'], restored['verification']['current']) == ('Edited', 'n', 'unverified')
    (lib / 'loras/x.safetensors.json').write_text('{"name": "foreign"}')
    assert client.put(f"/api/models/{upload['id']}", json={'name': 'Again'}).status_code == 409
    scan = client.post('/api/library/scan').json()
    assert any(issue['type'] == 'foreign-sidecar' for issue in scan['issues'])


def test_cataloging_a_copied_bundle_reports_duplicate_id(lib):
    put(lib, 'loras/a.safetensors')
    library.catalog_model('loras/a.safetensors', 'A', 'loras', preserve_path=True)
    put(lib, 'copy/a.safetensors')
    shutil.copy(lib / 'loras/a.safetensors.json', lib / 'copy/a.safetensors.json')
    with pytest.raises(portable.PortableConflict, match='already cataloged'):
        library.catalog_model('copy/a.safetensors', 'Copy', 'loras', preserve_path=True)
    assert len(metadata.load_all_models()) == 1


def test_format_metadata_validates_and_survives_edits(lib):
    put(lib, 'llm/q.gguf')
    model = library.catalog_model('llm/q.gguf', 'Q', 'llm', preserve_path=True)
    path = lib / 'llm/q.gguf.json'
    doc = json.loads(path.read_text())
    doc['format'] = {'model_format': 'gguf', 'file_format': 'gguf', 'quantization_method': 'gguf',
                     'precision': 'UD-Q4_K_XL',
                     'compatible_runtimes': [{'runtime': 'strata', 'basis': 'publisher', 'evidence': 'model card'}]}
    assert portable.validate_document(doc, 'q.gguf') == []
    path.write_text(json.dumps(doc))
    portable_catalog.rebuild_catalog()
    library.update_model_metadata(model.id, {'name': 'Renamed'})
    assert json.loads(path.read_text())['format'] == doc['format']
    doc['format']['compatible_runtimes'] = [{'runtime': 'strata', 'basis': 'rumour'}]
    assert portable.validate_document(doc, 'q.gguf')


def test_deleted_sidecar_is_reported_and_restored_by_rebuild(lib):
    put(lib, 'loras/x.safetensors')
    model = library.catalog_model('loras/x.safetensors', 'X', 'loras', preserve_path=True)
    library.update_model_metadata(model.id, {'name': 'Kept edit'})
    (lib / 'loras/x.safetensors.json').unlink()
    issues = library.scan_library()['issues']
    assert any(i['type'] == 'missing-sidecar' and i['id'] == model.id for i in issues)
    preview = portable_catalog.rebuild_catalog(dry_run=True)
    assert any(i['type'] == 'missing-sidecar' for i in preview['issues'])
    assert not (lib / 'loras/x.safetensors.json').exists()  # dry run writes nothing
    result = portable_catalog.rebuild_catalog()
    assert result['restored'] == ['loras/x.safetensors.json']
    assert json.loads((lib / 'loras/x.safetensors.json').read_text())['metadata']['name'] == 'Kept edit'
    library.update_model_metadata(model.id, {'name': 'Editable again'})  # no StaleRevision
    assert not library.scan_library()['issues']


def test_rebuild_never_replaces_foreign_metadata_at_a_tracked_path(lib):
    put(lib, 'loras/x.safetensors')
    library.catalog_model('loras/x.safetensors', 'X', 'loras', preserve_path=True)
    (lib / 'loras/x.safetensors.json').write_text('{"someone": "else"}')
    result = portable_catalog.rebuild_catalog()
    assert result['restored'] == []
    assert json.loads((lib / 'loras/x.safetensors.json').read_text()) == {'someone': 'else'}


def test_refresh_on_catalog_only_model_matches_a_download(source, monkeypatch, lib):
    """Your flow: an old catalog entry, add its Civitai URL, refresh. Nothing else."""
    from io import BytesIO
    from PIL import Image
    from backend.schemas.model import ModelMetadata, ModelSource
    buffer = BytesIO()
    Image.new('RGB', (64, 48), 'teal').save(buffer, format='PNG')
    png = buffer.getvalue()
    source[0]['name'] = 'Sci-Fi Environments'
    source[1]['images'] = [{'url': 'https://image.civitai.com/x/preview.png', 'type': 'image', 'meta': {'seed': 1}}]
    client_type = httpx.AsyncClient
    respond = lambda request: httpx.Response(200, content=png if request.url.path.endswith('.png') else PAYLOAD)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)

    put(lib, 'loras/sci-fi-environments.safetensors', PAYLOAD)
    legacy = ModelMetadata(id='66666666-6666-4666-8666-666666666666', name='sci fi environments',
                           filename='sci-fi-environments.safetensors', category='loras',
                           relative_path='loras/sci-fi-environments.safetensors', size=len(PAYLOAD),
                           base_model='Krea 2', overrides=['base_model'], source=ModelSource(provider='manual'))
    metadata.save_model(legacy)  # catalog-only, as cataloged before portable metadata
    metadata.rebuild_index()

    library.update_model_metadata(legacy.id, {'source_url': 'https://civitai.com/models/10?modelVersionId=20'})
    asyncio.run(preservation.refresh_material(legacy.id))

    model = metadata.load_model(legacy.id)
    assert model.portable  # no separate export step needed
    doc = sidecar(lib, 'loras/sci-fi-environments.safetensors')
    assert doc['files'][0]['file_id'] == 30 and doc['files'][0]['verification']['status'] == 'verified'
    assert (lib / 'loras/sci-fi-environments.safetensors.assets/source/version.json').is_file()
    assert all(f['path'].startswith('loras/sci-fi-environments.safetensors.assets/')
               for f in model.preservation['files'] if f.get('path'))
    # Filled like a download, without touching personal values.
    assert model.name == 'Sci-Fi Environments'
    assert model.base_model == 'Krea 2'
    assert model.description and 'guidance' in model.description.lower()
    assert model.source.download_url == DOWNLOAD and model.source.filename == 'model.safetensors'
    assert model.format == {'file_format': 'safetensors'}
    assert model.thumbnail and (lib / '.curaitor' / model.thumbnail).is_file()
    assert (lib / 'loras/sci-fi-environments.safetensors.assets/previews/thumbnail.webp').is_file()
    assert portable_catalog.current_verification(model) == 'verified'

    # And it survives losing the catalog, which is the point.
    discard_catalog(lib)
    rebuilt = metadata.load_model(legacy.id)
    assert (rebuilt.name, rebuilt.base_model, rebuilt.source.file_id) == ('Sci-Fi Environments', 'Krea 2', 30)
    assert rebuilt.thumbnail


def test_refresh_keeps_a_name_you_chose(source, monkeypatch, lib):
    serve(monkeypatch)
    put(lib, 'loras/x.safetensors', PAYLOAD)
    model = library.catalog_model('loras/x.safetensors', 'My own name', 'loras', preserve_path=True)
    library.update_model_metadata(model.id, {'source_url': 'https://civitai.com/models/10?modelVersionId=20'})
    asyncio.run(preservation.refresh_material(model.id))
    assert metadata.load_model(model.id).name == 'My own name'


def _legacy_lora(lib, **fields):
    from backend.schemas.model import ModelMetadata, ModelSource
    put(lib, 'loras/old.safetensors', PAYLOAD)
    model = ModelMetadata(id='77777777-7777-4777-8777-777777777777', name='old', filename='old.safetensors',
                          category='loras', relative_path='loras/old.safetensors', size=len(PAYLOAD),
                          source=ModelSource(provider='civitai', url='https://civitai.com/models/10?modelVersionId=20'),
                          **fields)
    metadata.save_model(model)
    metadata.rebuild_index()
    return model


def test_failed_capture_leaves_catalog_only_model_untouched(source, monkeypatch, lib):
    serve(monkeypatch)
    legacy = _legacy_lora(lib)
    monkeypatch.setattr(preservation, 'capture_material', AsyncMock(side_effect=OSError('No space left on device')))
    with pytest.raises(OSError):
        asyncio.run(preservation.refresh_material(legacy.id))
    assert metadata.load_model(legacy.id).portable is None
    assert not (lib / 'loras/old.safetensors.json').exists()
    assert not (lib / 'loras/old.safetensors.assets').exists()


def test_failure_after_adoption_rolls_the_adoption_back(source, monkeypatch, lib):
    serve(monkeypatch)
    legacy = _legacy_lora(lib)
    calls = {'n': 0}
    real = portable_catalog.persist_model
    def failing(model, **kw):
        calls['n'] += 1
        raise OSError('catalog write failed')
    monkeypatch.setattr(portable_catalog, 'persist_model', failing)
    with pytest.raises(OSError):
        asyncio.run(preservation.refresh_material(legacy.id))
    assert calls['n'] == 1
    restored = metadata.load_model(legacy.id)
    assert restored.portable is None and restored.preservation is None
    assert not (lib / 'loras/old.safetensors.json').exists()
    assert not (lib / 'loras/old.safetensors.assets').exists()
    assert not list((lib / '.curaitor/transfers').iterdir())


def test_refresh_respects_cleared_format_and_deleted_thumbnail(source, monkeypatch, lib):
    from io import BytesIO
    from PIL import Image
    buffer = BytesIO()
    Image.new('RGB', (8, 8)).save(buffer, format='PNG')
    source[1]['images'] = [{'url': 'https://image.civitai.com/x/p.png', 'type': 'image'}]
    client_type = httpx.AsyncClient
    respond = lambda r: httpx.Response(200, content=buffer.getvalue() if r.url.path.endswith('.png') else PAYLOAD)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    put(lib, 'loras/x.safetensors', PAYLOAD)
    model = library.catalog_model('loras/x.safetensors', 'X', 'loras', preserve_path=True)
    library.update_model_metadata(model.id, {'source_url': 'https://civitai.com/models/10?modelVersionId=20'})
    from fastapi.testclient import TestClient
    from backend.app import app
    client = TestClient(app)
    assert client.put(f'/api/models/{model.id}/format', json={'file_format': None}).status_code == 200
    library.update_model_metadata(model.id, {'thumbnail': None})  # what the thumbnail DELETE endpoint does
    asyncio.run(preservation.refresh_material(model.id))
    refreshed = metadata.load_model(model.id)
    assert refreshed.format is None and 'format.file_format' in refreshed.overrides
    assert refreshed.thumbnail is None and 'thumbnail' in refreshed.overrides
