"""Tests for sync service - host management and model syncing."""
import json
import pytest
from pathlib import Path

from backend.services.metadata import (
    ensure_metadata_dir,
    initialize_library,
    save_model,
    load_model,
    rebuild_index,
)
from backend.services.library import catalog_model
from backend.services.sync import (
    list_hosts,
    get_host_models,
    get_sync_status,
    sync_model_to_host,
    remove_from_host,
    apply_rename_on_host,
    SIDECAR_SUFFIX,
)
from backend.services.library import rename_model
from backend.schemas.model import ModelMetadata
from backend import config


@pytest.fixture(autouse=True)
def temp_env(tmp_path, monkeypatch):
    """Set up temp library and host directories."""
    lib = tmp_path / "library"
    lib.mkdir()
    monkeypatch.setattr(config, "LIBRARY_PATH", lib)
    monkeypatch.setattr(config, "HOSTS_ROOT", tmp_path / "hosts")
    (tmp_path / "hosts").mkdir()

    import backend.services.metadata as meta
    meta.METADATA_DIR = lib / config.METADATA_DIR_NAME
    meta.MODELS_DIR = meta.METADATA_DIR / "models"
    meta.THUMBNAILS_DIR = meta.METADATA_DIR / "thumbnails"
    meta.INDEX_FILE = meta.METADATA_DIR / "index.json"
    meta.CONFIG_FILE = meta.METADATA_DIR / "config.json"
    meta.CATEGORIES_FILE = meta.METADATA_DIR / "categories.json"


@pytest.fixture
def setup_library():
    """Initialize library and return the path."""
    initialize_library()
    return config.LIBRARY_PATH


@pytest.fixture
def host_path():
    """Create a host and return its path."""
    d = config.HOSTS_ROOT / "test-gpu"
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
def sample_model(setup_library):
    """Create a cataloged model in the library."""
    filepath = config.LIBRARY_PATH / "checkpoints" / "sdxl.safetensors"
    filepath.parent.mkdir(parents=True, exist_ok=True)
    filepath.write_bytes(b"model-data" * 100)

    model = catalog_model(
        relative_path="checkpoints/sdxl.safetensors",
        name="SDXL Base",
        category="checkpoints",
    )
    return model


class TestListHosts:
    def test_no_hosts(self):
        hosts = list_hosts()
        assert hosts == []

    def test_finds_hosts(self, host_path):
        hosts = list_hosts()
        assert len(hosts) == 1
        assert hosts[0]["id"] == "test-gpu"
        assert hosts[0]["name"] == "test-gpu"

    def test_multiple_hosts(self):
        (config.HOSTS_ROOT / "gpu-a").mkdir()
        (config.HOSTS_ROOT / "gpu-b").mkdir()
        hosts = list_hosts()
        assert len(hosts) == 2
        names = {d["id"] for d in hosts}
        assert names == {"gpu-a", "gpu-b"}


class TestGetHostModels:
    def test_missing_host(self):
        with pytest.raises(ValueError, match="not found"):
            get_host_models("nonexistent")

    def test_empty_host(self, host_path):
        models = get_host_models("test-gpu")
        assert models == []

    def test_reads_sidecar(self, host_path):
        # Manually place a sidecar
        sidecar = {
            "library_model_id": "abc-123",
            "library_name": "Test Model",
            "current_filename": "test.safetensors",
            "synced_at": "2025-01-01T00:00:00Z",
            "hash": "sha256:deadbeef",
        }
        (host_path / "checkpoints").mkdir()
        (host_path / "checkpoints" / "test.safetensors").write_bytes(b"x" * 50)
        with open(host_path / "checkpoints" / f".test.safetensors{SIDECAR_SUFFIX}", "w") as f:
            json.dump(sidecar, f)

        models = get_host_models("test-gpu")
        assert len(models) == 1
        assert models[0]["library_model_id"] == "abc-123"
        assert models[0]["file_exists"] is True
        assert models[0]["file_size"] == 50


class TestSyncModel:
    def test_sync_creates_file_and_sidecar(self, sample_model, host_path):
        result = sync_model_to_host(sample_model.id, "test-gpu")
        assert result["host"] == "test-gpu"
        assert result["size"] == 1000

        host_file = host_path / "checkpoints" / "sdxl.safetensors"
        assert host_file.exists()
        assert host_file.stat().st_size == 1000

        sidecar_file = host_path / "checkpoints" / f".sdxl.safetensors{SIDECAR_SUFFIX}"
        assert sidecar_file.exists()
        with open(sidecar_file) as f:
            data = json.load(f)
        assert data["library_model_id"] == sample_model.id
        assert data["current_filename"] == "sdxl.safetensors"

    def test_sync_refuses_to_overwrite_an_unmanaged_host_file(self, sample_model, host_path):
        existing = host_path / "checkpoints" / "sdxl.safetensors"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"someone else's weights")
        with pytest.raises(ValueError, match="not managed by curAItor"):
            sync_model_to_host(sample_model.id, "test-gpu")
        assert existing.read_bytes() == b"someone else's weights"
        assert not (host_path / "checkpoints" / f".sdxl.safetensors{SIDECAR_SUFFIX}").exists()

    def test_resync_over_its_own_managed_copy_is_allowed(self, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")
        (host_path / "checkpoints" / "sdxl.safetensors").write_bytes(b"stale")
        sync_model_to_host(sample_model.id, "test-gpu")
        assert (host_path / "checkpoints" / "sdxl.safetensors").stat().st_size == 1000

    def test_sync_updates_timestamp(self, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")
        updated = load_model(sample_model.id)
        assert updated.updated_at is not None

    def test_sync_missing_model(self, setup_library, host_path):
        with pytest.raises(ValueError, match="Invalid model ID format"):
            sync_model_to_host("nonexistent-id", "test-gpu")

    def test_sync_missing_host(self, sample_model):
        with pytest.raises(ValueError, match="not found"):
            sync_model_to_host(sample_model.id, "no-such-host")

    def test_sync_with_progress(self, sample_model, host_path):
        progress_calls = []
        def on_progress(copied, total):
            progress_calls.append((copied, total))

        sync_model_to_host(sample_model.id, "test-gpu", progress_callback=on_progress)
        assert len(progress_calls) > 0
        assert progress_calls[-1][0] == progress_calls[-1][1]  # 100%


class TestSyncStatus:
    def test_not_synced(self, sample_model, host_path):
        status = get_sync_status("test-gpu")
        assert len(status) == 1
        assert status[0]["status"] == "not_synced"
        assert status[0]["model_id"] == sample_model.id

    def test_synced(self, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")
        status = get_sync_status("test-gpu")
        assert len(status) == 1
        assert status[0]["status"] == "synced"

    def test_rename_pending(self, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")
        rename_model(sample_model.id, "Renamed Model", rename_file=True)
        status = get_sync_status("test-gpu")
        matched = [s for s in status if s["model_id"] == sample_model.id]
        assert len(matched) == 1
        assert matched[0]["status"] == "rename_pending"

    def test_orphaned(self, setup_library, host_path):
        # Place a sidecar referencing a model that doesn't exist in library
        sidecar = {
            "library_model_id": "deleted-model-id",
            "library_name": "Ghost Model",
            "current_filename": "ghost.safetensors",
            "synced_at": "2025-01-01T00:00:00Z",
            "hash": None,
        }
        (host_path / "checkpoints").mkdir()
        (host_path / "checkpoints" / "ghost.safetensors").write_bytes(b"x")
        with open(host_path / "checkpoints" / f".ghost.safetensors{SIDECAR_SUFFIX}", "w") as f:
            json.dump(sidecar, f)

        status = get_sync_status("test-gpu")
        orphaned = [s for s in status if s["status"] == "orphaned"]
        assert len(orphaned) == 1
        assert orphaned[0]["model_name"] == "Ghost Model"


class TestRemoveFromHost:
    def test_remove_synced_model(self, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")

        host_file = host_path / "checkpoints" / "sdxl.safetensors"
        sidecar_file = host_path / "checkpoints" / f".sdxl.safetensors{SIDECAR_SUFFIX}"
        assert host_file.exists()
        assert sidecar_file.exists()

        result = remove_from_host(sample_model.id, "test-gpu")
        assert result["file_deleted"] is True
        assert result["sidecar_deleted"] is True
        assert not host_file.exists()
        assert not sidecar_file.exists()

    def test_remove_nonexistent(self, setup_library, host_path):
        with pytest.raises(ValueError, match="not found"):
            remove_from_host("no-such-model", "test-gpu")


class TestApplyRename:
    def test_apply_rename(self, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")
        rename_model(sample_model.id, "Better Name", rename_file=True)

        result = apply_rename_on_host(sample_model.id, "test-gpu")
        assert result["old_filename"] == "sdxl.safetensors"
        assert "better_name" in result["new_filename"].lower()

        updated_model = load_model(sample_model.id)
        new_host_file = host_path / "checkpoints" / updated_model.filename
        assert new_host_file.exists()

        new_sidecar = host_path / "checkpoints" / f".{updated_model.filename}{SIDECAR_SUFFIX}"
        assert new_sidecar.exists()
        with open(new_sidecar) as f:
            data = json.load(f)
        assert data["current_filename"] == updated_model.filename

    def test_apply_rename_missing_model(self, setup_library, host_path):
        with pytest.raises(ValueError, match="Invalid model ID format"):
            apply_rename_on_host("no-such-model", "test-gpu")


class TestScanHost:
    def test_scan_empty_host(self, setup_library, host_path):
        from backend.services.sync import scan_host
        result = scan_host("test-gpu")
        assert result["count"] == 0
        assert result["already_managed"] == 0
        assert result["unmanaged"] == []

    def test_scan_finds_unmanaged_model(self, setup_library, host_path):
        from backend.services.sync import scan_host
        # Place a model file on the host without a sidecar
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        (model_dir / "test_model.safetensors").write_bytes(b"data" * 50)

        result = scan_host("test-gpu")
        assert result["count"] == 1
        assert result["already_managed"] == 0
        item = result["unmanaged"][0]
        assert item["filename"] == "test_model.safetensors"
        assert item["guessed_category"] == "checkpoints"
        assert item["match"] is None

    def test_scan_skips_managed_files(self, sample_model, host_path):
        from backend.services.sync import scan_host
        # Sync a model to create a sidecar
        sync_model_to_host(sample_model.id, "test-gpu")

        result = scan_host("test-gpu")
        assert result["count"] == 0
        assert result["already_managed"] == 1

    def test_scan_matches_library_model(self, sample_model, host_path):
        from backend.services.sync import scan_host
        # Place an identical file on the host (same name and size)
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        (model_dir / "sdxl.safetensors").write_bytes(b"model-data" * 100)

        result = scan_host("test-gpu")
        assert result["count"] == 1
        item = result["unmanaged"][0]
        assert item["match"] is not None
        assert item["match"]["library_model_id"] == sample_model.id
        assert item["match"]["match_type"] == "filename_and_size"
        assert item["match"]["confidence"] == "high"

    def test_scan_filename_only_match(self, sample_model, host_path):
        from backend.services.sync import scan_host
        # Same filename but different size
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        (model_dir / "sdxl.safetensors").write_bytes(b"different-data")

        result = scan_host("test-gpu")
        assert result["count"] == 1
        item = result["unmanaged"][0]
        assert item["match"] is not None
        assert item["match"]["match_type"] == "filename"
        assert item["match"]["confidence"] == "medium"

    def test_scan_skips_non_model_files(self, setup_library, host_path):
        from backend.services.sync import scan_host
        (host_path / "readme.txt").write_text("not a model")
        (host_path / "config.yaml").write_text("config: true")

        result = scan_host("test-gpu")
        assert result["count"] == 0


class TestLinkHostModel:
    def test_link_matching_file(self, sample_model, host_path):
        from backend.services.sync import link_host_model
        from backend.services.metadata import load_model as _load
        # Place identical file on host
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        host_file = model_dir / "sdxl.safetensors"
        host_file.write_bytes(b"model-data" * 100)

        result = link_host_model("test-gpu", "checkpoints/sdxl.safetensors", sample_model.id)
        assert result["hash_verified"] is True
        assert result["model_id"] == sample_model.id

        # Check sidecar was created
        sidecar = model_dir / f".sdxl.safetensors{SIDECAR_SUFFIX}"
        assert sidecar.exists()
        with open(sidecar) as f:
            data = json.load(f)
        assert data["library_model_id"] == sample_model.id

        # Check library model was updated
        updated = _load(sample_model.id)
        assert updated.updated_at is not None

    def test_link_hash_mismatch(self, sample_model, host_path):
        from backend.services.sync import link_host_model
        # Place file with different content
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        (model_dir / "sdxl.safetensors").write_bytes(b"totally-different")

        with pytest.raises(ValueError, match="Hash mismatch"):
            link_host_model("test-gpu", "checkpoints/sdxl.safetensors", sample_model.id)

    def test_link_file_not_found(self, sample_model, host_path):
        from backend.services.sync import link_host_model
        with pytest.raises(FileNotFoundError):
            link_host_model("test-gpu", "checkpoints/nonexistent.safetensors", sample_model.id)


class TestImportFromHost:
    def test_import_model(self, setup_library, host_path):
        from backend.services.sync import import_from_host
        from backend.services.metadata import load_model as _load
        # Place a model on the host
        model_dir = host_path / "loras"
        model_dir.mkdir()
        host_file = model_dir / "my_lora.safetensors"
        host_file.write_bytes(b"lora-data" * 50)

        result = import_from_host(
            "test-gpu", "loras/my_lora.safetensors",
            name="My LoRA", category="loras", description="A test lora",
        )
        assert result["library_path"] == "loras/my_lora.safetensors"
        assert result["model_id"] is not None

        # Check file was copied to library
        lib_file = config.LIBRARY_PATH / "loras" / "my_lora.safetensors"
        assert lib_file.exists()
        assert lib_file.read_bytes() == b"lora-data" * 50

        # Check library metadata was created
        model = _load(result["model_id"])
        assert model.name == "My LoRA"
        assert model.category == "loras"
        assert model.source.provider == "host_import"

        # Check sidecar was created on host
        sidecar = model_dir / f".my_lora.safetensors{SIDECAR_SUFFIX}"
        assert sidecar.exists()

    def test_import_duplicate_fails(self, setup_library, host_path):
        from backend.services.sync import import_from_host
        # Create file in both places
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        (model_dir / "dup.safetensors").write_bytes(b"data")
        lib_dir = config.LIBRARY_PATH / "checkpoints"
        lib_dir.mkdir(parents=True, exist_ok=True)
        (lib_dir / "dup.safetensors").write_bytes(b"other-data")

        with pytest.raises(ValueError, match="already exists"):
            import_from_host(
                "test-gpu", "checkpoints/dup.safetensors",
                name="Dup", category="checkpoints",
            )

    def test_import_file_not_found(self, setup_library, host_path):
        from backend.services.sync import import_from_host
        with pytest.raises(FileNotFoundError):
            import_from_host(
                "test-gpu", "loras/nonexistent.safetensors",
                name="Missing", category="loras",
            )


class TestIgnorePatterns:
    def test_add_and_list_patterns(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern, get_ignore_patterns
        result = add_ignore_pattern("test-gpu", "vae/model.pth")
        assert result["added"] is True

        patterns = get_ignore_patterns("test-gpu")
        assert "vae/model.pth" in patterns

    def test_add_duplicate_pattern(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern
        add_ignore_pattern("test-gpu", "vae/model.pth")
        result = add_ignore_pattern("test-gpu", "vae/model.pth")
        assert result["added"] is False

    def test_remove_pattern(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern, remove_ignore_pattern, get_ignore_patterns
        add_ignore_pattern("test-gpu", "vae/model.pth")
        result = remove_ignore_pattern("test-gpu", "vae/model.pth")
        assert result["removed"] is True
        assert "vae/model.pth" not in get_ignore_patterns("test-gpu")

    def test_remove_nonexistent_pattern(self, setup_library, host_path):
        from backend.services.sync import remove_ignore_pattern
        result = remove_ignore_pattern("test-gpu", "no/such.pth")
        assert result["removed"] is False

    def test_rejects_newline_in_pattern(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern
        with pytest.raises(ValueError, match="newline"):
            add_ignore_pattern("test-gpu", "file.bin\nevil.pth")

    def test_rejects_carriage_return_in_pattern(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern
        with pytest.raises(ValueError, match="newline"):
            add_ignore_pattern("test-gpu", "file.bin\revil.pth")

    def test_rejects_comment_pattern(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern
        with pytest.raises(ValueError, match="comment"):
            add_ignore_pattern("test-gpu", "#this is a comment")

    def test_rejects_control_chars(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern
        with pytest.raises(ValueError, match="control"):
            add_ignore_pattern("test-gpu", "file\x00.bin")

    def test_rejects_empty_pattern(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern
        with pytest.raises(ValueError, match="empty"):
            add_ignore_pattern("test-gpu", "   ")

    def test_scan_skips_ignored_files(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern, scan_host
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        (model_dir / "ignored.safetensors").write_bytes(b"data" * 50)
        (model_dir / "visible.safetensors").write_bytes(b"data" * 50)

        add_ignore_pattern("test-gpu", "checkpoints/ignored.safetensors")
        result = scan_host("test-gpu")
        filenames = [u["filename"] for u in result["unmanaged"]]
        assert "ignored.safetensors" not in filenames
        assert "visible.safetensors" in filenames

    def test_literal_bracket_in_filename_ignored(self, setup_library, host_path):
        from backend.services.sync import add_ignore_pattern, scan_host
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        (model_dir / "model[v2].safetensors").write_bytes(b"data" * 50)

        add_ignore_pattern("test-gpu", "checkpoints/model[v2].safetensors")
        result = scan_host("test-gpu")
        filenames = [u["filename"] for u in result["unmanaged"]]
        assert "model[v2].safetensors" not in filenames


class TestDeleteUnmanagedFile:
    def test_delete_unmanaged_file(self, setup_library, host_path):
        from backend.services.sync import delete_unmanaged_file
        target = host_path / "checkpoints" / "old_model.safetensors"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"data")

        result = delete_unmanaged_file("test-gpu", "checkpoints/old_model.safetensors")
        assert result["deleted"] == "checkpoints/old_model.safetensors"
        assert not target.exists()

    def test_refuses_managed_file(self, sample_model, host_path):
        from backend.services.sync import delete_unmanaged_file
        sync_model_to_host(sample_model.id, "test-gpu")

        with pytest.raises(ValueError, match="sidecar-managed"):
            delete_unmanaged_file("test-gpu", "checkpoints/sdxl.safetensors")

    def test_refuses_nonexistent_file(self, setup_library, host_path):
        from backend.services.sync import delete_unmanaged_file
        with pytest.raises(ValueError, match="not found"):
            delete_unmanaged_file("test-gpu", "no/such/file.bin")


class TestGetModelHostCounts:
    def test_empty_hosts(self, setup_library, host_path):
        from backend.services.sync import get_model_host_counts
        counts = get_model_host_counts()
        assert counts == {}

    def test_counts_synced_models(self, sample_model, host_path):
        from backend.services.sync import get_model_host_counts
        sync_model_to_host(sample_model.id, "test-gpu")
        counts = get_model_host_counts()
        assert counts[sample_model.id] == 1

    def test_counts_multiple_hosts(self, sample_model):
        from backend.services.sync import get_model_host_counts
        (config.HOSTS_ROOT / "gpu-a").mkdir()
        (config.HOSTS_ROOT / "gpu-b").mkdir()
        sync_model_to_host(sample_model.id, "gpu-a")
        sync_model_to_host(sample_model.id, "gpu-b")
        counts = get_model_host_counts()
        assert counts[sample_model.id] == 2

    def test_excludes_missing_files(self, sample_model, host_path):
        from backend.services.sync import get_model_host_counts
        sync_model_to_host(sample_model.id, "test-gpu")
        # Delete the actual file but leave the sidecar
        (host_path / "checkpoints" / "sdxl.safetensors").unlink()
        counts = get_model_host_counts()
        assert sample_model.id not in counts


class TestHostProfileExport:
    """Tests for host profile export endpoint."""

    def test_export_empty_host(self, client, host_path):
        resp = client.get("/api/hosts/test-gpu/profile/export")
        assert resp.status_code == 200
        data = resp.json()
        assert data["curaitor_profile_version"] == 1
        assert data["host_id"] == "test-gpu"
        assert data["models"] == []
        assert isinstance(data["ignore_patterns"], list)
        assert "exported_at" in data

    def test_export_with_synced_models(self, client, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")
        resp = client.get("/api/hosts/test-gpu/profile/export")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["models"]) == 1
        assert data["models"][0]["library_model_id"] == sample_model.id
        assert data["models"][0]["library_name"] == "SDXL Base"

    def test_export_includes_ignore_patterns(self, client, host_path):
        from backend.services.sync import add_ignore_pattern
        add_ignore_pattern("test-gpu", "*.txt")
        resp = client.get("/api/hosts/test-gpu/profile/export")
        data = resp.json()
        assert "*.txt" in data["ignore_patterns"]

    def test_export_has_content_disposition(self, client, host_path):
        resp = client.get("/api/hosts/test-gpu/profile/export")
        cd = resp.headers.get("content-disposition", "")
        assert "curaitor_export.json" in cd
        assert "test-gpu" in cd

    def test_export_invalid_host(self, client):
        resp = client.get("/api/hosts/nonexistent/profile/export")
        assert resp.status_code == 404


class TestHostProfilePreview:
    """Tests for profile import preview endpoint."""

    def test_preview_all_available(self, client, sample_model, host_path):
        profile = {
            "curaitor_profile_version": 1,
            "host_id": "old-gpu",
            "models": [{"library_model_id": sample_model.id, "library_name": "SDXL Base", "library_relative_path": "checkpoints/sdxl.safetensors"}],
            "ignore_patterns": ["*.log"],
        }
        resp = client.post("/api/hosts/test-gpu/profile/preview", json=profile)
        assert resp.status_code == 200
        data = resp.json()
        assert data["available_count"] == 1
        assert data["missing_count"] == 0
        assert data["synced_count"] == 0
        assert data["items"][0]["status"] == "available"
        assert data["items"][0]["current_name"] == "SDXL Base"

    def test_preview_already_synced(self, client, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")
        profile = {
            "curaitor_profile_version": 1,
            "models": [{"library_model_id": sample_model.id, "library_name": "SDXL Base", "library_relative_path": "checkpoints/sdxl.safetensors"}],
            "ignore_patterns": [],
        }
        resp = client.post("/api/hosts/test-gpu/profile/preview", json=profile)
        assert resp.status_code == 200
        data = resp.json()
        assert data["synced_count"] == 1
        assert data["available_count"] == 0
        assert data["items"][0]["status"] == "synced"

    def test_preview_missing_model(self, client, host_path, setup_library):
        import uuid
        fake_id = str(uuid.uuid4())
        profile = {
            "curaitor_profile_version": 1,
            "models": [{"library_model_id": fake_id, "library_name": "Gone Model", "library_relative_path": "gone/model.safetensors"}],
            "ignore_patterns": [],
        }
        resp = client.post("/api/hosts/test-gpu/profile/preview", json=profile)
        assert resp.status_code == 200
        data = resp.json()
        assert data["available_count"] == 0
        assert data["missing_count"] == 1
        assert data["items"][0]["status"] == "missing"

    def test_preview_includes_ignore_patterns(self, client, host_path, setup_library):
        profile = {
            "curaitor_profile_version": 1,
            "models": [],
            "ignore_patterns": ["*.tmp", "*.log"],
        }
        resp = client.post("/api/hosts/test-gpu/profile/preview", json=profile)
        data = resp.json()
        assert data["ignore_patterns"] == ["*.tmp", "*.log"]


class TestHostProfileImport:
    """Tests for profile import execution endpoint."""

    def test_import_syncs_models(self, client, sample_model, host_path):
        resp = client.post("/api/hosts/test-gpu/profile/import", json={
            "model_ids": [sample_model.id],
            "ignore_patterns": [],
        })
        assert resp.status_code == 200
        data = resp.json()
        assert "task_id" in data

    def test_import_restores_ignore_patterns(self, client, host_path, setup_library):
        resp = client.post("/api/hosts/test-gpu/profile/import", json={
            "model_ids": [],
            "ignore_patterns": ["*.tmp", "*.log"],
        })
        assert resp.status_code == 200
        from backend.services.sync import get_ignore_patterns
        patterns = get_ignore_patterns("test-gpu")
        assert "*.tmp" in patterns
        assert "*.log" in patterns

    def test_import_skips_invalid_models(self, client, host_path, setup_library):
        import uuid
        fake_id = str(uuid.uuid4())
        resp = client.post("/api/hosts/test-gpu/profile/import", json={
            "model_ids": [fake_id],
            "ignore_patterns": ["*.log"],
        })
        assert resp.status_code == 200
        data = resp.json()
        assert "patterns_added" in data

    def test_import_empty_rejected(self, client, host_path, setup_library):
        resp = client.post("/api/hosts/test-gpu/profile/import", json={
            "model_ids": [],
            "ignore_patterns": [],
        })
        assert resp.status_code == 400


class TestProfileValidation:
    """Tests for the profile validation endpoint."""

    def test_validate_ready(self, client, sample_model, host_path):
        resp = client.post("/api/hosts/test-gpu/profile/validate", json={
            "model_ids": [sample_model.id],
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["summary"]["ready"] == 1
        assert data["summary"]["error"] == 0
        assert data["results"][0]["status"] == "ready"
        assert data["results"][0]["name"] == "SDXL Base"
        assert "dest_path" in data["results"][0]

    def test_validate_already_exists(self, client, sample_model, host_path):
        sync_model_to_host(sample_model.id, "test-gpu")
        resp = client.post("/api/hosts/test-gpu/profile/validate", json={
            "model_ids": [sample_model.id],
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["summary"]["exists"] == 1
        assert data["results"][0]["status"] == "exists"

    def test_validate_source_missing(self, client, setup_library, host_path):
        import uuid
        fake_id = str(uuid.uuid4())
        resp = client.post("/api/hosts/test-gpu/profile/validate", json={
            "model_ids": [fake_id],
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["summary"]["error"] == 1
        assert data["results"][0]["status"] == "error"
        assert data["results"][0]["error_code"] == "source_missing"

    def test_validate_permission_denied(self, client, sample_model, host_path):
        import os
        # Make host directory read-only
        host_path.chmod(0o555)
        try:
            resp = client.post("/api/hosts/test-gpu/profile/validate", json={
                "model_ids": [sample_model.id],
            })
            assert resp.status_code == 200
            data = resp.json()
            assert data["summary"]["error"] == 1
            assert data["results"][0]["error_code"] == "permission_denied"
        finally:
            host_path.chmod(0o755)

    def test_validate_empty_rejected(self, client, host_path, setup_library):
        resp = client.post("/api/hosts/test-gpu/profile/validate", json={
            "model_ids": [],
        })
        assert resp.status_code == 400

    def test_validate_invalid_host(self, client, setup_library):
        resp = client.post("/api/hosts/nonexistent/profile/validate", json={
            "model_ids": ["some-id"],
        })
        assert resp.status_code == 200
        data = resp.json()
        # All models should show as errors since host path doesn't exist
        assert data["summary"]["error"] == 1
        assert data["results"][0]["error_code"] == "host_path_error"


class TestErrorClassification:
    """Tests for classify_sync_error."""

    def test_permission_error(self):
        from backend.services.sync import classify_sync_error
        code, msg = classify_sync_error(PermissionError("access denied"))
        assert code == "permission_denied"
        assert "Permission" in msg

    def test_disk_full(self):
        import errno
        from backend.services.sync import classify_sync_error
        exc = OSError(errno.ENOSPC, "No space left on device")
        code, msg = classify_sync_error(exc)
        assert code == "disk_full"

    def test_value_error_host(self):
        from backend.services.sync import classify_sync_error
        code, msg = classify_sync_error(ValueError("Host not found: gpu-1"))
        assert code == "host_path_error"

    def test_value_error_model(self):
        from backend.services.sync import classify_sync_error
        code, msg = classify_sync_error(ValueError("Model not found: abc"))
        assert code == "source_missing"

    def test_unknown_error(self):
        from backend.services.sync import classify_sync_error
        code, msg = classify_sync_error(RuntimeError("weird"))
        assert code == "unknown"


class TestTaskMetadata:
    """Tests for TaskManager metadata and partial completion."""

    def test_complete_task_partial(self):
        from backend.services.tasks import task_manager
        task_id = task_manager.create_task("sync", "test partial")
        metadata = {"succeeded": [{"model_id": "a"}], "failed": [{"model_id": "b", "error": "x"}]}
        task_manager.complete_task_partial(task_id, "1/2 synced", metadata)
        task = task_manager.get_task(task_id)
        assert task["status"] == "completed_with_errors"
        assert task["metadata"] == metadata
        assert task["message"] == "1/2 synced"

    def test_fail_task_with_metadata(self):
        from backend.services.tasks import task_manager
        task_id = task_manager.create_task("sync", "test fail")
        metadata = {"succeeded": [], "failed": [{"model_id": "a", "error": "perm"}]}
        task_manager.fail_task(task_id, "all failed", metadata)
        task = task_manager.get_task(task_id)
        assert task["status"] == "failed"
        assert task["metadata"] == metadata

    def test_get_task_endpoint(self, client):
        from backend.services.tasks import task_manager
        task_id = task_manager.create_task("sync", "endpoint test")
        task_manager.complete_task(task_id, "done")
        resp = client.get(f"/api/tasks/{task_id}")
        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"

    def test_get_task_not_found(self, client):
        resp = client.get("/api/tasks/nonexistent-123")
        assert resp.status_code == 404


class TestSyncIntegrity:
    """Regression tests for hash-aware resync, safe relocate, and sidecar hardening."""

    def test_resync_skips_when_content_unchanged(self, sample_model, host_path):
        # First sync copies the file.
        calls1 = []
        sync_model_to_host(sample_model.id, "test-gpu",
                           progress_callback=lambda c, t: calls1.append(c))
        assert calls1, "first sync should copy"

        # Second sync with identical content must NOT re-copy (no progress).
        calls2 = []
        sync_model_to_host(sample_model.id, "test-gpu",
                           progress_callback=lambda c, t: calls2.append(c))
        assert calls2 == [], "unchanged content should not be re-copied"

    def test_resync_recopies_when_library_content_changes(self, sample_model, host_path):
        from backend.services.library import compute_hash
        # Give the model a real hash and sync it.
        compute_hash(sample_model.id)
        sync_model_to_host(sample_model.id, "test-gpu")

        host_file = host_path / "checkpoints" / "sdxl.safetensors"
        # Change the library file content (same length) and refresh the hash.
        lib_file = config.LIBRARY_PATH / "checkpoints" / "sdxl.safetensors"
        lib_file.write_bytes(b"CHANGED123" * 100)
        compute_hash(sample_model.id)

        calls = []
        sync_model_to_host(sample_model.id, "test-gpu",
                           progress_callback=lambda c, t: calls.append(c))
        assert calls, "changed content should trigger a re-copy"
        assert host_file.read_bytes() == b"CHANGED123" * 100

        # Sidecar hash should now match the new library hash.
        sidecar = host_file.parent / f".sdxl.safetensors{SIDECAR_SUFFIX}"
        updated = load_model(sample_model.id)
        with open(sidecar) as f:
            data = json.load(f)
        assert data["hash"] == f"sha256:{updated.hash['sha256']}"

    def test_remove_ignores_traversal_sidecar(self, setup_library, host_path):
        # A tampered sidecar pointing outside its own directory must not delete
        # the referenced file, and the model should read as "not found".
        secret = config.HOSTS_ROOT / "test-gpu" / "secret.bin"
        secret.write_bytes(b"do-not-delete")
        model_dir = host_path / "checkpoints"
        model_dir.mkdir()
        sidecar = {
            "library_model_id": "abc-123",
            "library_name": "Evil",
            "current_filename": "../secret.bin",
            "synced_at": "2025-01-01T00:00:00Z",
            "hash": None,
        }
        with open(model_dir / f".evil.safetensors{SIDECAR_SUFFIX}", "w") as f:
            json.dump(sidecar, f)

        with pytest.raises(ValueError, match="not found"):
            remove_from_host("abc-123", "test-gpu")
        assert secret.exists(), "traversal sidecar must not delete files outside its dir"


class TestHostLayouts:
    def test_mapping_sync_status_and_relocation(self, sample_model, host_path):
        from backend.services.host_layouts import save_layout
        save_layout("test-gpu", {"checkpoints": "ComfyUI/models/checkpoints"})
        sync_model_to_host(sample_model.id, "test-gpu")
        dest = host_path / "ComfyUI/models/checkpoints/sdxl.safetensors"
        assert dest.read_bytes() == b"model-data" * 100
        assert get_sync_status("test-gpu")[0]["status"] == "synced"
        from backend.services.sync import get_model_host_status
        assert get_model_host_status(sample_model.id)[0]["status"] == "synced"
        save_layout("test-gpu", {"checkpoints": "models/checkpoints"})
        assert get_sync_status("test-gpu")[0]["status"] == "outdated"
        sync_model_to_host(sample_model.id, "test-gpu")
        assert not dest.exists()
        assert (host_path / "models/checkpoints/sdxl.safetensors").is_file()
        assert get_sync_status("test-gpu")[0]["status"] == "synced"

    @pytest.mark.parametrize("path", ["../escape", "/absolute", "a/../../escape", ".curaitor/models", "a\\b"])
    def test_rejects_unsafe_destinations(self, host_path, path):
        from backend.services.host_layouts import save_layout
        with pytest.raises(ValueError):
            save_layout("test-gpu", {"checkpoints": path})

    def test_rejects_symlink_escape(self, host_path, tmp_path):
        from backend.services.host_layouts import save_layout
        (host_path / "escape").symlink_to(tmp_path)
        with pytest.raises(ValueError):
            save_layout("test-gpu", {"checkpoints": "escape/models"})

    def test_collision_does_not_overwrite_another_model(self, sample_model, host_path):
        from backend.services.host_layouts import save_layout
        save_layout("test-gpu", {"checkpoints": "models"})
        sync_model_to_host(sample_model.id, "test-gpu")
        other = sample_model.model_copy(update={"id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"})
        save_model(other)
        with pytest.raises(ValueError, match="another library model"):
            sync_model_to_host(other.id, "test-gpu")
        assert (host_path / "models/sdxl.safetensors").read_bytes() == b"model-data" * 100

    def test_layout_api_and_validation_use_same_destination(self, sample_model, host_path, client):
        response = client.put("/api/hosts/test-gpu/layout", json={"mappings": {"checkpoints": "models/checkpoints"}})
        assert response.status_code == 200
        assert client.get("/api/hosts/test-gpu/layout").json() == response.json()
        from backend.services.sync import validate_sync_readiness
        result = validate_sync_readiness([sample_model.id], "test-gpu")[0]
        assert result["dest_path"] == "models/checkpoints/sdxl.safetensors"
        assert result["status"] == "ready"


def test_host_scan_recognizes_nested_model_directories(host_path):
    from backend.services.sync import scan_host
    payload = host_path / 'ComfyUI/models/loras/family/model.safetensors'
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b'model')
    result = scan_host('test-gpu')
    assert result['unmanaged'][0]['guessed_category'] == 'loras'
