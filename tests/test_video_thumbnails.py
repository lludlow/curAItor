"""Video LoRAs publish mp4 previews; cards get a still poster plus a small looping clip.

Every scenario runs in a temporary library with a mocked network.
"""

import asyncio
import hashlib
import shutil
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from backend import config
from backend.schemas.model import ModelMetadata, ModelSource
from backend.services import (
    civitai,
    metadata,
    portable_catalog,
    preservation,
    retrieval,
    thumbnails,
)

PAYLOAD = b"verified video lora weights"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
DOWNLOAD = "https://civitai.com/api/download/models/20?fileId=30"
CDN = "https://image.civitai.com/xKey/5ad0918a-20ea-4ee0-bd6d-e2fc3193b1d5"
ORIGINAL = f"{CDN}/original=true/150302144.mp4"
SMALL_CLIP = f"{CDN}/transcode=true,width=450/150302144.mp4"
POSTER = f"{CDN}/anim=false,transcode=true,width=450/150302144.jpeg"
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
BIG_MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x01" * 4096


def jpeg(size=(800, 400)):
    buffer = BytesIO()
    Image.new("RGB", size, "teal").save(buffer, format="JPEG")
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def lib(tmp_path, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    monkeypatch.setattr(config, "LIBRARY_PATH", root)
    monkeypatch.setattr(config, "CIVITAI_API_KEY", "")
    monkeypatch.setattr(config, "HUGGINGFACE_TOKEN", "")
    for name, relative in {
        "METADATA_DIR": ".curaitor",
        "MODELS_DIR": ".curaitor/models",
        "THUMBNAILS_DIR": ".curaitor/thumbnails",
        "INDEX_FILE": ".curaitor/index.json",
        "CONFIG_FILE": ".curaitor/config.json",
        "CATEGORIES_FILE": ".curaitor/categories.json",
    }.items():
        monkeypatch.setattr(metadata, name, root / relative)
    monkeypatch.setattr(retrieval, "THUMBNAILS_DIR", root / ".curaitor/thumbnails")
    from backend.routers import models as models_router

    monkeypatch.setattr(models_router, "THUMBNAILS_DIR", root / ".curaitor/thumbnails")
    metadata.initialize_library()
    return root


@pytest.fixture
def source(monkeypatch):
    model = {
        "id": 10,
        "name": "Nostalgic Cinema",
        "description": "<p>Guidance.</p>",
        "type": "LORA",
        "modelVersions": [],
    }
    version = {
        "id": 20,
        "modelId": 10,
        "name": "v1",
        "baseModel": "MiniMax H3",
        "description": "",
        "trainedWords": [],
        "images": [
            {"url": ORIGINAL, "type": "video", "meta": {"prompt": "a film still"}}
        ],
        "files": [
            {
                "id": 30,
                "name": "cinema.safetensors",
                "type": "Model",
                "sizeKB": 1,
                "hashes": {"SHA256": DIGEST},
                "downloadUrl": DOWNLOAD,
            }
        ],
    }
    model["modelVersions"] = [version]
    monkeypatch.setattr(civitai, "get_model_raw", AsyncMock(return_value=model))
    monkeypatch.setattr(civitai, "get_version_raw", AsyncMock(return_value=version))
    return model, version


@pytest.fixture
def network(monkeypatch):
    """Serve the Civitai CDN variants and record every URL requested."""
    seen = []
    routes = {ORIGINAL: BIG_MP4, SMALL_CLIP: MP4, POSTER: jpeg()}

    def respond(request):
        url = str(request.url)
        seen.append(url)
        if url in routes:
            return httpx.Response(200, content=routes[url])
        if request.url.host == "civitai.com":
            return httpx.Response(200, content=PAYLOAD)
        return httpx.Response(404)

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw),
    )
    monkeypatch.setattr(preservation, "validate_public_url", lambda url: None)
    return routes, seen


def test_civitai_variants_rewrite_only_the_options_segment():
    assert thumbnails.civitai_variants(ORIGINAL) == (SMALL_CLIP, POSTER)
    assert thumbnails.civitai_variants(f"{CDN}/150302144.mp4") == (SMALL_CLIP, POSTER)
    assert (
        thumbnails.civitai_variants(
            "https://image.civitai.red/k/g/original=true/1.mp4"
        )[0]
        == "https://image.civitai.red/k/g/transcode=true,width=450/1.mp4"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://image.civitai.com.evil.test/k/g/o/1.mp4",
        "http://image.civitai.com/k/g/o/1.mp4",
        "https://example.com/k/g/o/1.mp4",
        "https://civitai.com/k/g/o/1.mp4",
        "https://image.civitai.com/1.mp4",
    ],
)
def test_civitai_variants_refuse_other_hosts_and_shapes(url):
    assert thumbnails.civitai_variants(url) is None


def test_resolve_reports_preview_type(source, network):
    resolved = asyncio.run(
        retrieval.resolve_url("https://civitai.com/models/10?modelVersionId=20")
    )
    assert (resolved["preview_url"], resolved["preview_type"]) == (ORIGINAL, "video")
    assert resolved["model_info"]["versions"][0]["images"] == [
        {"url": ORIGINAL, "type": "video"}
    ]


def test_download_with_video_preview_stores_poster_and_small_clip(
    source, network, lib, client
):
    _, seen = network
    model = asyncio.run(
        retrieval.download_model(
            DOWNLOAD,
            "cinema.safetensors",
            "loras",
            provider="civitai",
            thumbnail_url=ORIGINAL,
            thumbnail_type="video",
        )
    )
    assert model.thumbnail == f"thumbnails/{model.id}.webp"
    assert model.thumbnail_video == f"thumbnails/{model.id}.mp4"
    with Image.open(lib / ".curaitor" / model.thumbnail) as poster:
        assert poster.format == "WEBP" and max(poster.size) <= 400
    assert (lib / ".curaitor" / model.thumbnail_video).read_bytes() == MP4
    assert SMALL_CLIP in seen and POSTER in seen
    # The card clip is portable beside the poster.
    assets = lib / "loras/cinema.safetensors.assets/previews"
    assert (assets / "thumbnail.mp4").read_bytes() == MP4 and (
        assets / "thumbnail.webp"
    ).is_file()

    response = client.get(f"/api/models/{model.id}/thumbnail/video")
    assert (
        response.status_code == 200 and response.headers["content-type"] == "video/mp4"
    )
    assert response.content == MP4
    listed = next(m for m in metadata.load_index() if m["id"] == model.id)
    assert listed["thumbnail_video"] == model.thumbnail_video


def test_video_type_is_inferred_from_the_url(source, network):
    model = asyncio.run(
        retrieval.download_model(
            DOWNLOAD,
            "cinema.safetensors",
            "loras",
            provider="civitai",
            thumbnail_url=ORIGINAL,
        )
    )
    assert model.thumbnail and model.thumbnail_video


def test_non_civitai_video_keeps_a_clip_without_poster(source, network):
    routes, _ = network
    routes["https://example.com/preview.mp4"] = MP4
    model = asyncio.run(
        retrieval.download_model(
            DOWNLOAD,
            "cinema.safetensors",
            "loras",
            provider="civitai",
            thumbnail_url="https://example.com/preview.mp4",
        )
    )
    assert model.thumbnail is None and model.thumbnail_video.endswith(".mp4")


def test_bytes_that_are_not_a_video_leave_no_card(source, network):
    routes, _ = network
    routes[SMALL_CLIP] = b"<html>not a video</html>"
    model = asyncio.run(
        retrieval.download_model(
            DOWNLOAD,
            "cinema.safetensors",
            "loras",
            provider="civitai",
            thumbnail_url=ORIGINAL,
        )
    )
    assert (model.thumbnail, model.thumbnail_video) == (None, None)
    assert (
        model.relative_path == "loras/cinema.safetensors"
    )  # the download itself still succeeded


def test_image_previews_are_unchanged(source, network):
    routes, _ = network
    routes["https://image.civitai.com/k/g/original=true/1.jpeg"] = jpeg()
    model = asyncio.run(
        retrieval.download_model(
            DOWNLOAD,
            "cinema.safetensors",
            "loras",
            provider="civitai",
            thumbnail_url="https://image.civitai.com/k/g/original=true/1.jpeg",
            thumbnail_type="image",
        )
    )
    assert model.thumbnail and model.thumbnail_video is None


def test_refresh_builds_the_card_from_the_small_transcode(source, network, lib):
    _, seen = network
    path = lib / "loras/cinema.safetensors"
    path.parent.mkdir()
    path.write_bytes(PAYLOAD)
    model = ModelMetadata(
        name="cinema",
        filename=path.name,
        relative_path="loras/" + path.name,
        category="loras",
        source=ModelSource(
            provider="civitai", url="https://civitai.com/models/10?modelVersionId=20"
        ),
    )
    metadata.save_model(model)
    asyncio.run(preservation.refresh_material(model.id))
    current = metadata.load_model(model.id)
    assert current.thumbnail and current.thumbnail_video
    assert (lib / ".curaitor" / current.thumbnail_video).read_bytes() == MP4
    # The full original is still preserved as source material.
    preview = next(
        f
        for f in current.preservation["files"]
        if f["kind"] == "preview" and f["status"] == "captured"
    )
    assert (lib / preview["path"]).read_bytes() == BIG_MP4
    assert seen.count(ORIGINAL) == 1  # once for preservation, never for the card

    # The clip survives losing the catalog.
    shutil.rmtree(lib / ".curaitor")
    metadata.initialize_library()
    portable_catalog.rebuild_catalog()
    rebuilt = metadata.load_model(model.id)
    assert rebuilt.thumbnail_video == f"thumbnails/{model.id}.mp4"
    assert (lib / ".curaitor" / rebuilt.thumbnail_video).read_bytes() == MP4


def test_refresh_honors_video_type_on_a_jpeg_named_preview(source, network, lib):
    """Civitai can publish a video preview under a .jpeg URL; the type field decides."""
    routes, seen = network
    jpeg_named = f"{CDN}/original=true/150302144.jpeg"
    routes[jpeg_named] = BIG_MP4
    source[1]["images"] = [{"url": jpeg_named, "type": "video", "meta": {}}]
    path = lib / "loras/cinema.safetensors"
    path.parent.mkdir()
    path.write_bytes(PAYLOAD)
    model = ModelMetadata(
        name="cinema",
        filename=path.name,
        relative_path="loras/" + path.name,
        category="loras",
        source=ModelSource(
            provider="civitai", url="https://civitai.com/models/10?modelVersionId=20"
        ),
    )
    metadata.save_model(model)
    asyncio.run(preservation.refresh_material(model.id))
    current = metadata.load_model(model.id)
    preview = next(f for f in current.preservation["files"] if f["kind"] == "preview")
    assert preview["status"] == "captured" and preview["path"].endswith(".mp4")
    assert (lib / ".curaitor" / current.thumbnail_video).read_bytes() == MP4
    assert current.thumbnail and SMALL_CLIP in seen


def test_refresh_falls_back_to_a_small_local_original(source, network, lib):
    routes, _ = network
    del routes[SMALL_CLIP]
    path = lib / "loras/cinema.safetensors"
    path.parent.mkdir()
    path.write_bytes(PAYLOAD)
    model = ModelMetadata(
        name="cinema",
        filename=path.name,
        relative_path="loras/" + path.name,
        category="loras",
        source=ModelSource(
            provider="civitai", url="https://civitai.com/models/10?modelVersionId=20"
        ),
    )
    metadata.save_model(model)
    asyncio.run(preservation.refresh_material(model.id))
    current = metadata.load_model(model.id)
    assert current.thumbnail is None
    assert (lib / ".curaitor" / current.thumbnail_video).read_bytes() == BIG_MP4


def test_uploading_or_removing_a_thumbnail_drops_the_clip(source, network, lib, client):
    model = asyncio.run(
        retrieval.download_model(
            DOWNLOAD,
            "cinema.safetensors",
            "loras",
            provider="civitai",
            thumbnail_url=ORIGINAL,
        )
    )
    response = client.post(
        f"/api/models/{model.id}/thumbnail",
        files={"file": ("still.jpg", jpeg((40, 40)), "image/jpeg")},
    )
    assert response.status_code == 200, response.text
    current = metadata.load_model(model.id)
    assert current.thumbnail and current.thumbnail_video is None
    assert not (lib / f".curaitor/thumbnails/{model.id}.mp4").exists()
    assert not (lib / "loras/cinema.safetensors.assets/previews/thumbnail.mp4").exists()
    assert client.get(f"/api/models/{model.id}/thumbnail/video").status_code == 404

    assert client.delete(f"/api/models/{model.id}/thumbnail").status_code == 200
    current = metadata.load_model(model.id)
    assert (current.thumbnail, current.thumbnail_video) == (None, None)
    assert "thumbnail" in current.overrides
