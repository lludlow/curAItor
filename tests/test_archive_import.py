"""Import real files in place, preserve provenance, and avoid destructive reimports."""
import hashlib
import json

import pytest

from backend import config
from backend.services import archive_import, metadata
from backend.services.library import update_model_metadata


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_PATH", tmp_path)
    for name, relative in {"METADATA_DIR": ".curaitor", "MODELS_DIR": ".curaitor/models",
                           "THUMBNAILS_DIR": ".curaitor/thumbnails", "INDEX_FILE": ".curaitor/index.json",
                           "CONFIG_FILE": ".curaitor/config.json", "CATEGORIES_FILE": ".curaitor/categories.json"}.items():
        monkeypatch.setattr(metadata, name, tmp_path / relative)
    entry = tmp_path / "library/lora/example/v1"
    entry.mkdir(parents=True)
    (entry / "model.safetensors").write_bytes(b"weights")
    (entry / "README.md").write_text("Original author guidance")
    manifest = {"schema_version": 2, "id": "lora/example/v1", "kind": "lora", "name": "Example",
                "source": {"host": "huggingface", "repo": "org/repo", "commit": "a" * 40},
                "usage": {"activation": {"trigger_words": ["exact trigger"]}},
                "license": {"id": "MIT"}, "files": [
                    {"path": "model.safetensors", "role": "weights", "size": 7, "sha256": hashlib.sha256(b"weights").hexdigest()},
                    {"path": "README.md", "role": "model-card"}]}
    path = entry / "archive.json"
    path.write_text(json.dumps(manifest))
    return path, manifest


def test_preview_does_not_write_metadata(archive):
    result = archive_import.import_archive_manifests()
    assert result["imported"] == 1
    assert not metadata.METADATA_DIR.exists()


def test_import_preserves_files_metadata_and_personal_edits(archive):
    path, manifest = archive
    before = path.read_bytes()
    result = archive_import.import_archive_manifests(False)
    assert result["errors"] == []
    model = metadata.load_all_models()[0]
    assert model.category == "loras"
    assert model.archive_snapshot == manifest
    assert model.source.commit == "a" * 40
    assert "exact trigger" in model.description
    assert "Original author guidance" in model.description
    assert (config.LIBRARY_PATH / model.relative_path).read_bytes() == b"weights"
    update_model_metadata(model.id, {"name": "Personal name"})
    assert archive_import.import_archive_manifests(False)["skipped"] == 1
    assert metadata.load_model(model.id).name == "Personal name"
    assert path.read_bytes() == before


@pytest.mark.parametrize("unsafe", ["../../../../../outside.gguf", "/etc/passwd"])
def test_rejects_payload_escape(archive, unsafe):
    path, manifest = archive
    manifest["files"][0]["path"] = unsafe
    path.write_text(json.dumps(manifest))
    result = archive_import.import_archive_manifests(False)
    assert len(result["errors"]) == 1
    assert metadata.load_all_models() == []


def test_missing_payload_is_reported_without_partial_import(archive):
    path, _ = archive
    (path.parent / "model.safetensors").unlink()
    result = archive_import.import_archive_manifests(False)
    assert len(result["errors"]) == 1
    assert metadata.load_all_models() == []


def test_archive_import_api_defaults_to_preview(archive, client):
    metadata.initialize_library()
    result = client.post("/api/library/import-archive", json={})
    assert result.status_code == 200
    assert result.json()["dry_run"] is True
    assert metadata.load_all_models() == []
    assert client.post("/api/library/import-archive", json={"dry_run": False}).json()["imported"] == 1


def test_supporting_download_is_manifest_scoped(archive, client):
    archive_import.import_archive_manifests(False)
    model = metadata.load_all_models()[0]
    url = f"/api/models/{model.id}/archive-files/"
    response = client.get(url + "README.md")
    assert response.status_code == 200
    assert response.text == "Original author guidance"
    assert response.headers["content-disposition"].startswith("attachment")
    assert client.get(url + "archive.json").status_code == 404
    outside = archive[0].parent / "unlisted.txt"
    outside.write_text("not part of this model")
    assert client.get(url + "unlisted.txt").status_code == 404


def test_normal_scan_uses_manifest_type_and_name(archive):
    from backend.services.library import scan_for_untracked
    path, manifest = archive
    manifest['kind'] = 'text-encoder'
    path.write_text(json.dumps(manifest))
    result = scan_for_untracked()
    assert len(result) == 1
    assert result[0]['guessed_category'] == 'text_encoders'
    assert result[0]['suggested_name'] == 'Example'
    assert metadata.load_all_models() == []


def test_scan_catalog_retains_archive_context(archive, client):
    from backend.services.library import scan_for_untracked
    path, manifest = archive
    result = scan_for_untracked()[0]
    response = client.post('/api/models/catalog/bulk', json={'models': [{
        'relative_path': result['relative_path'], 'name': result['suggested_name'],
        'category': result['guessed_category'], 'preserve_path': True,
    }]})
    assert response.status_code == 200
    assert response.json()['errors'] == []
    model = metadata.load_all_models()[0]
    assert model.archive_snapshot == manifest
    assert model.source.commit == 'a' * 40
    assert model.category == 'loras'
    assert 'exact trigger' in model.description
    assert (path.parent / 'model.safetensors').read_bytes() == b'weights'
    assert client.get(f'/api/models/{model.id}/archive-files/README.md').status_code == 200
    assert archive_import.import_archive_manifests(False)['skipped'] == 1


def test_tokenizer_binary_is_not_a_separate_scanned_model(archive):
    from backend.services.library import scan_for_untracked
    path, manifest = archive
    (path.parent / 'tokenizer.bin').write_bytes(b'config')
    manifest['files'].append({'path': 'tokenizer.bin', 'role': 'tokenizer', 'size': 6})
    path.write_text(json.dumps(manifest))
    result = scan_for_untracked()
    assert [item['filename'] for item in result] == ['model.safetensors']


def test_scan_cannot_overwrite_a_previously_moved_import(archive):
    from backend.services.library import catalog_model
    path, _ = archive
    archive_import.import_archive_manifests(False)
    model = metadata.load_all_models()[0]
    original = config.LIBRARY_PATH / model.relative_path
    renamed = original.with_name('renamed.safetensors')
    original.rename(renamed)
    model.relative_path = str(renamed.relative_to(config.LIBRARY_PATH))
    model.filename = renamed.name
    model.name = 'Personal name'
    metadata.save_model(model)
    # An old source copy reappearing must not overwrite the edited catalog record.
    original.write_bytes(b'weights')
    result = catalog_model(str(original.relative_to(config.LIBRARY_PATH)), 'Old name', 'loras', preserve_path=True)
    assert result.name == 'Personal name'
    assert result.relative_path == model.relative_path
    assert len(metadata.load_all_models()) == 1


def test_restart_repairs_untouched_descriptions_and_keeps_name_tweaks(archive):
    from backend.services.archive_import import _legacy_description, repair_imported_descriptions
    path, _ = archive
    archive_import.import_archive_manifests(False)
    model = metadata.load_all_models()[0]
    model.name = 'My tweaked name'
    model.description = _legacy_description(model.archive_snapshot, path.parent)
    metadata.save_model(model)
    assert 'trigger_words' in model.description
    assert repair_imported_descriptions() == 1
    repaired = metadata.load_model(model.id)
    assert repaired.name == 'My tweaked name'
    assert 'trigger_words' not in repaired.description
    assert 'exact trigger' in repaired.description
    assert 'Original author guidance' in repaired.description
    assert repair_imported_descriptions() == 0


def test_restart_preserves_personally_edited_description(archive):
    from backend.services.archive_import import repair_imported_descriptions
    archive_import.import_archive_manifests(False)
    model = metadata.load_all_models()[0]
    model.description = 'My own notes and corrections.'
    metadata.save_model(model)
    assert repair_imported_descriptions() == 0
    assert metadata.load_model(model.id).description == 'My own notes and corrections.'
