"""Exercise source pinning and hash verification through the download pipeline."""
import asyncio
import hashlib
from unittest.mock import AsyncMock

import httpx
import pytest

from backend import config
from backend.services import huggingface, metadata, retrieval

COMMIT = "a" * 40
OTHER = "b" * 40
PAYLOAD = b"a small model"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_PATH", tmp_path)
    for name, relative in {"METADATA_DIR": ".curaitor", "MODELS_DIR": ".curaitor/models",
                           "THUMBNAILS_DIR": ".curaitor/thumbnails", "INDEX_FILE": ".curaitor/index.json",
                           "CONFIG_FILE": ".curaitor/config.json", "CATEGORIES_FILE": ".curaitor/categories.json"}.items():
        monkeypatch.setattr(metadata, name, tmp_path / relative)
    return tmp_path


@pytest.mark.parametrize("url", ["https://evil.test/huggingface.co/a/b", "https://huggingface.co.evil.test/a/b", "http://huggingface.co/a/b", "https://user@huggingface.co/a/b"])
def test_rejects_unofficial_hf_urls(url):
    assert huggingface.parse_hf_url(url) is None


def test_parse_preserves_requested_revision_and_nested_file():
    parsed = huggingface.parse_hf_url("https://huggingface.co/org/repo/blob/release%2Fv1/sub/model.gguf?download=true")
    assert parsed == {"repo_id": "org/repo", "revision": "release/v1", "filename": "sub/model.gguf"}


def test_resolution_lists_files_at_commit_not_moving_branch(monkeypatch):
    info = AsyncMock(return_value={"repo_id": "org/repo", "commit": COMMIT})
    files = AsyncMock(return_value=[{"filename": "model.gguf", "is_model": True}])
    monkeypatch.setattr(huggingface, "get_repo_info", info)
    monkeypatch.setattr(huggingface, "list_repo_files", files)
    result = asyncio.run(retrieval.resolve_url("https://huggingface.co/org/repo/tree/release"))
    info.assert_awaited_once_with("org/repo", "release")
    files.assert_awaited_once_with("org/repo", COMMIT)
    assert result["commit"] == COMMIT


def test_file_listing_uses_returned_commit_and_upstream_digest(monkeypatch):
    digest = hashlib.sha256(PAYLOAD).hexdigest()
    def respond(request):
        assert request.url.path.endswith("/revision/release")
        return httpx.Response(200, json={"sha": COMMIT, "siblings": [{"rfilename": "sub/model.gguf", "size": len(PAYLOAD), "lfs": {"sha256": digest}}]})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr(huggingface, "_get_client", lambda: client)
            return await huggingface.list_repo_files("org/repo", "release")
    result = asyncio.run(run())[0]
    assert f"/resolve/{COMMIT}/sub/model.gguf" in result["download_url"]
    assert result["sha256"] == digest


@pytest.mark.parametrize("bad_hash", [False, True])
def test_download_pins_and_rejects_corrupt_bytes(env, monkeypatch, bad_hash):
    digest = hashlib.sha256(PAYLOAD).hexdigest()
    info = AsyncMock(return_value={"commit": COMMIT})
    pinned = f"https://huggingface.co/org/repo/resolve/{COMMIT}/model.gguf"
    files = AsyncMock(return_value=[{"filename": "model.gguf", "download_url": pinned, "sha256": "0" * 64 if bad_hash else digest}])
    monkeypatch.setattr(huggingface, "get_repo_info", info)
    monkeypatch.setattr(huggingface, "list_repo_files", files)
    requests = []
    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(200, content=PAYLOAD)
    client_type = httpx.AsyncClient
    monkeypatch.setattr(retrieval.httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs))
    async def run():
        return await retrieval.download_model("https://huggingface.co/org/repo/resolve/release/model.gguf", "model.gguf", "llm")
    if bad_hash:
        with pytest.raises(ValueError, match="SHA-256"):
            asyncio.run(run())
        assert not (env / "llm/model.gguf").exists()
        assert not list(env.rglob("*.downloading*"))
        assert metadata.load_all_models() == []
    else:
        model = asyncio.run(run())
        # Every Hugging Face download is a package; the file keeps its repo path.
        assert model.kind == "package" and model.relative_path == "llm/repo"
        assert (env / model.relative_path / "model.gguf").read_bytes() == PAYLOAD
        assert metadata.load_model(model.id).source.commit == COMMIT
        assert model.source.repo_id == "org/repo"
        member = model.package["files"][0]
        assert member["hashes"]["sha256"] == digest
        assert member["verification"]["status"] == "verified"
        assert model.package["variants"][0]["entrypoint"] == "model.gguf"
    assert requests == [pinned]
    files.assert_awaited_once_with("org/repo", COMMIT)


def test_missing_commit_is_rejected():
    with pytest.raises(ValueError, match="full commit"):
        huggingface.get_download_url("org/repo", "model.gguf", "main")


def test_cancelled_download_removes_its_staging_file(env, monkeypatch):
    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=PAYLOAD))
    monkeypatch.setattr(retrieval.httpx, "AsyncClient", lambda **kwargs: client_type(transport=transport, **kwargs))
    def cancel(downloaded, total):
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(retrieval.download_model("https://example.test/model.gguf", "model.gguf", "llm", progress_callback=cancel))
    assert not list(env.rglob("*.downloading*"))
    assert not (env / "llm/model.gguf").exists()
