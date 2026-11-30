"""Tests for library and metadata services."""
import json
import os
import pytest
from pathlib import Path

from backend.services.metadata import (
    _atomic_write_json,
    _read_json,
    ensure_metadata_dir,
    is_library_initialized,
    initialize_library,
    load_categories,
    save_categories,
    add_category,
    delete_category,
    save_model,
    load_model,
    delete_model_metadata,
    load_all_models,
    rebuild_index,
    load_index,
    METADATA_DIR,
    MODELS_DIR,
    CONFIG_FILE,
)
from backend.services.library import (
    get_library_status,
    scan_for_untracked,
    catalog_model,
    update_model_metadata,
    rename_model,
    delete_library_model,
)
from backend.schemas.model import ModelMetadata
from backend.schemas.library import CategoryDefinition
from backend import config


@pytest.fixture(autouse=True)
def temp_library(tmp_path, monkeypatch):
    """Use a temp directory as the library for each test."""
    monkeypatch.setattr(config, "LIBRARY_PATH", tmp_path / "library")
    config.LIBRARY_PATH.mkdir()

    # Update metadata module paths
    import backend.services.metadata as meta
    meta.METADATA_DIR = config.LIBRARY_PATH / config.METADATA_DIR_NAME
    meta.MODELS_DIR = meta.METADATA_DIR / "models"
    meta.THUMBNAILS_DIR = meta.METADATA_DIR / "thumbnails"
    meta.INDEX_FILE = meta.METADATA_DIR / "index.json"
    meta.CONFIG_FILE = meta.METADATA_DIR / "config.json"
    meta.CATEGORIES_FILE = meta.METADATA_DIR / "categories.json"


class TestMetadata:
    def test_atomic_write_and_read(self, tmp_path):
        path = tmp_path / "test.json"
        data = {"key": "value"}
        _atomic_write_json(path, data)
        assert _read_json(path) == data

    def test_read_missing_file(self, tmp_path):
        assert _read_json(tmp_path / "missing.json") is None

    def test_ensure_metadata_dir(self):
        import backend.services.metadata as meta
        fresh = ensure_metadata_dir()
        assert fresh is True
        assert meta.METADATA_DIR.exists()
        assert meta.MODELS_DIR.exists()
        assert meta.THUMBNAILS_DIR.exists()

        # Second call should not be fresh
        fresh2 = ensure_metadata_dir()
        assert fresh2 is False

    def test_initialize_library(self):
        lib_config = initialize_library(name="Test Library")
        assert lib_config.name == "Test Library"
        assert is_library_initialized()
        cats = load_categories()
        assert len(cats) > 0
        assert any(c.id == "checkpoints" for c in cats)

    def test_categories_crud(self):
        initialize_library()
        cats = load_categories()
        initial_count = len(cats)

        new_cat = CategoryDefinition(id="flux", label="Flux Models", extensions=[".safetensors"], description="Flux")
        cats = add_category(new_cat)
        assert len(cats) == initial_count + 1
        assert any(c.id == "flux" for c in cats)

        # Duplicate should fail
        with pytest.raises(ValueError):
            add_category(new_cat)

        cats = delete_category("flux")
        assert not any(c.id == "flux" for c in cats)

    def test_model_save_load_delete(self):
        ensure_metadata_dir()
        model = ModelMetadata(
            name="Test Model",
            filename="test.safetensors",
            relative_path="checkpoints/test.safetensors",
            size=1000,
        )
        save_model(model)
        loaded = load_model(model.id)
        assert loaded is not None
        assert loaded.name == "Test Model"
        assert loaded.filename == "test.safetensors"

        assert delete_model_metadata(model.id)
        assert load_model(model.id) is None

    def test_load_all_models_and_index(self):
        initialize_library()
        for i in range(3):
            model = ModelMetadata(
                name=f"Model {i}",
                filename=f"model_{i}.safetensors",
                relative_path=f"checkpoints/model_{i}.safetensors",
                size=1000 * (i + 1),
            )
            save_model(model)

        all_models = load_all_models()
        assert len(all_models) == 3

        index = rebuild_index()
        assert len(index) == 3

        cached = load_index()
        assert len(cached) == 3


class TestLibraryService:
    def test_get_library_status_uninitialized(self):
        status = get_library_status()
        assert status["exists"] is True
        assert status["initialized"] is False

    def test_get_library_status_initialized(self):
        initialize_library()
        status = get_library_status()
        assert status["initialized"] is True
        assert status["model_count"] == 0

    def test_scan_for_untracked(self):
        initialize_library()

        # Create some model files
        checkpoints = config.LIBRARY_PATH / "checkpoints"
        checkpoints.mkdir()
        (checkpoints / "model_a.safetensors").write_bytes(b"x" * 100)
        (checkpoints / "model_b.ckpt").write_bytes(b"y" * 200)
        (checkpoints / "readme.txt").write_bytes(b"not a model")

        untracked = scan_for_untracked()
        assert len(untracked) == 2
        names = {u["filename"] for u in untracked}
        assert "model_a.safetensors" in names
        assert "model_b.ckpt" in names
        assert "readme.txt" not in names

    def test_catalog_model(self):
        initialize_library()
        filepath = config.LIBRARY_PATH / "checkpoints" / "test.safetensors"
        filepath.parent.mkdir(parents=True, exist_ok=True)
        filepath.write_bytes(b"model data" * 100)

        model = catalog_model(
            relative_path="checkpoints/test.safetensors",
            name="Test Model",
            category="checkpoints",
            description="A test model",
            tags=["test"],
        )

        assert model.name == "Test Model"
        assert model.category == "checkpoints"
        assert model.size == 1000

    def test_update_model_metadata(self):
        initialize_library()
        filepath = config.LIBRARY_PATH / "test.safetensors"
        filepath.write_bytes(b"x" * 100)

        model = catalog_model(relative_path="test.safetensors", name="Original")
        updated = update_model_metadata(model.id, {"name": "Renamed", "description": "Updated desc"})
        assert updated.name == "Renamed"
        assert updated.description == "Updated desc"

    def test_rename_model(self):
        initialize_library()
        filepath = config.LIBRARY_PATH / "old_name.safetensors"
        filepath.write_bytes(b"x" * 100)

        model = catalog_model(relative_path="old_name.safetensors", name="Old Name")
        renamed = rename_model(model.id, "New Name", rename_file=True)

        assert renamed.name == "New Name"
        assert "New_Name" in renamed.filename
        # Old file should be gone, new file should exist
        assert not filepath.exists()
        new_path = config.LIBRARY_PATH / renamed.relative_path
        assert new_path.exists()

    def test_delete_library_model(self):
        initialize_library()
        filepath = config.LIBRARY_PATH / "to_delete.safetensors"
        filepath.write_bytes(b"x" * 100)

        model = catalog_model(relative_path="to_delete.safetensors", name="Delete Me")
        result = delete_library_model(model.id, delete_file=True)

        assert result["file_deleted"] is True
        assert result["metadata_deleted"] is True
        assert not filepath.exists()
        assert load_model(model.id) is None


class TestScanCategories:
    @pytest.mark.parametrize('relative_path,category', [
        ('library/lora/huggingface/org/repo/v1/files/model.safetensors', 'loras'),
        ('AI-Archive/library/text-encoder/org/repo/v1/files/model.safetensors', 'text_encoders'),
        ('ComfyUI/models/LoRAs/model.safetensors', 'loras'),
        ('models/VAE/model.pt', 'vae'),
        ('library/controlnet/org/repo/files/model.safetensors', 'controlnet'),
        ('library/upscaler/org/repo/files/model.pth', 'upscale_models'),
        ('models/textual-inversion/model.pt', 'embeddings'),
        ('models/CLIP Vision/model.safetensors', 'clip_vision'),
        ('library/lora/org/checkpoints/model.safetensors', 'loras'),
        ('models/LLM/model.safetensors', 'llm'),
        ('unknown/model.gguf', 'llm'),
        ('model.safetensors', 'other'),
        ('unknown/model.pt', 'other'),
        ('unknown/model.bin', 'other'),
        ('a_lora_name.safetensors', 'other'),
    ])
    def test_nested_path_is_enough_to_classify(self, relative_path, category):
        initialize_library()
        payload = config.LIBRARY_PATH / relative_path
        payload.parent.mkdir(parents=True, exist_ok=True)
        payload.write_bytes(b'model')
        result = scan_for_untracked()
        assert len(result) == 1
        assert result[0]['guessed_category'] == category
        assert payload.read_bytes() == b'model'

    def test_scan_catalog_keeps_nested_files_in_place(self, client):
        initialize_library()
        relative = 'library/lora/org/repo/v1/files/model.safetensors'
        payload = config.LIBRARY_PATH / relative
        payload.parent.mkdir(parents=True)
        payload.write_bytes(b'model')
        response = client.post('/api/models/catalog/bulk', json={'models': [{
            'relative_path': relative, 'name': 'Model', 'category': 'loras',
            'preserve_path': True,
        }]})
        assert response.status_code == 200
        assert response.json()['errors'] == []
        model = response.json()['cataloged'][0]
        assert model['relative_path'] == relative
        assert model['category'] == 'loras'
        assert payload.read_bytes() == b'model'
        assert not (config.LIBRARY_PATH / 'loras').exists()
        assert scan_for_untracked() == []

    def test_recatalog_does_not_duplicate_or_overwrite_edits(self):
        initialize_library()
        relative = 'nested/loras/model.safetensors'
        payload = config.LIBRARY_PATH / relative
        payload.parent.mkdir(parents=True)
        payload.write_bytes(b'model')
        model = catalog_model(relative, 'Personal name', 'loras', preserve_path=True)
        again = catalog_model(relative, 'Old scan name', 'checkpoints', preserve_path=True)
        assert again.id == model.id
        assert again.name == 'Personal name'
        assert again.category == 'loras'
        assert len(load_all_models()) == 1

    def test_custom_category_label_inside_nested_path(self):
        initialize_library()
        add_category(CategoryDefinition(id='special', label='Custom Models', extensions=['.safetensors']))
        payload = config.LIBRARY_PATH / 'nested/Custom Models/model.safetensors'
        payload.parent.mkdir(parents=True)
        payload.write_bytes(b'model')
        assert scan_for_untracked()[0]['guessed_category'] == 'special'

    def test_outside_symlink_does_not_break_scan(self, tmp_path):
        initialize_library()
        target = tmp_path / 'outside.safetensors'
        target.write_bytes(b'outside')
        (config.LIBRARY_PATH / 'link.safetensors').symlink_to(target)
        assert scan_for_untracked() == []
