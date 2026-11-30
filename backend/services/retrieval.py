"""
Retrieval service - download pipeline for external model sources.
Handles URL detection, downloading with progress, and cataloging into the library.
"""
import asyncio
import hashlib
import logging
from urllib.parse import urlsplit, quote
import os
import shutil
import uuid
from io import BytesIO
from pathlib import Path
from typing import Optional, Callable

import httpx
from PIL import Image

Image.MAX_IMAGE_PIXELS = 25_000_000  # ~5000x5000, prevent decompression bombs

from .. import config
from ..utils import get_now, to_iso, safe_resolve, sanitize_filename
from ..schemas.model import ModelMetadata, ModelSource
from .metadata import ensure_metadata_dir, THUMBNAILS_DIR
from .portable import assets_path, marker_path, sidecar_path
from .portable_catalog import publish_staged_bundle, record_verification, transfers_dir
from . import huggingface, civitai
from .preservation import capture_material
from .descriptions import _prose

logger = logging.getLogger(__name__)


def detect_provider(url: str) -> Optional[str]:
    """Auto-detect which provider a URL belongs to."""
    hostname = urlsplit(url).hostname
    if hostname == "huggingface.co":
        return "huggingface"
    if civitai.is_civitai_host(hostname):
        return "civitai"
    return None


async def resolve_url(url: str) -> dict:
    """Parse a URL and return structured info about what it points to.

    For known providers (HuggingFace, CivitAI), returns rich metadata.
    For unknown URLs, returns a generic direct-download structure.
    """
    provider = detect_provider(url)

    if provider == "huggingface":
        parsed = huggingface.parse_hf_url(url)
        if not parsed:
            return {"provider": "huggingface", "error": "Could not parse HuggingFace URL"}

        repo_info = await huggingface.get_repo_info(parsed["repo_id"], parsed["revision"])
        files = await huggingface.list_repo_files(parsed["repo_id"], repo_info["commit"])
        model_files = [f for f in files if f["is_model"]]

        return {
            "provider": "huggingface",
            "repo_id": parsed["repo_id"],
            "repo_info": repo_info,
            "commit": repo_info["commit"],
            "files": model_files,
            "suggested_file": parsed.get("filename"),
            "description": repo_info.get("description", ""),
            "tags": repo_info.get("tags", []),
        }

    elif provider == "civitai":
        parsed = civitai.parse_civitai_url(url)
        if not parsed:
            return {"provider": "civitai", "error": "Could not parse CivitAI URL"}

        if not parsed["model_id"]:
            version = await civitai.get_version_raw(parsed["version_id"])
            parsed["model_id"] = str(version["modelId"])
        info = await civitai.get_model_info(parsed["model_id"])
        if parsed.get("version_id"):
            info["versions"] = [v for v in info["versions"] if str(v["id"]) == str(parsed["version_id"])]
            if not info["versions"]:
                raise ValueError("The selected Civitai version is not present in the model response")

        # Extract first preview image if available
        preview_url = None
        model_type = info.get("type", "")
        for v in info.get("versions", []):
            for img_url in v.get("images", []):
                if img_url:
                    preview_url = img_url
                    break
            if preview_url:
                break

        return {
            "provider": "civitai",
            "model_id": parsed["model_id"],
            "version_id": parsed.get("version_id"),
            "model_info": info,
            "preview_url": preview_url,
            "model_type": model_type,
            "description": _prose(info.get("description") or ""),
            "tags": info.get("tags", []),
        }

    else:
        # Generic URL - attempt to resolve filename and size from HEAD request
        filename = url.rsplit("/", 1)[-1].split("?")[0] if "/" in url else "model"
        size = 0
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                resp = await client.head(url)
                size = int(resp.headers.get("content-length", 0))
                cd = resp.headers.get("content-disposition", "")
                if "filename=" in cd:
                    fn = cd.split("filename=")[-1].strip('"').strip("'")
                    # Sanitize: strip path components and control chars
                    fn = fn.split("/")[-1].split("\\")[-1].strip()
                    if fn and not any(c in fn for c in ('\x00', '\n', '\r')):
                        filename = fn
        except Exception:
            pass

        return {
            "provider": "url",
            "files": [{
                "filename": filename,
                "size": size,
                "download_url": url,
                "is_model": True,
            }],
        }


# Map CivitAI model types to our category IDs
CIVITAI_TYPE_MAP = {
    "Checkpoint": "checkpoints",
    "LORA": "loras",
    "TextualInversion": "embeddings",
    "Hypernetwork": "hypernetworks",
    "AestheticGradient": "embeddings",
    "Controlnet": "controlnet",
    "Poses": "other",
    "Upscaler": "upscale_models",
    "VAE": "vae",
    "LoCon": "loras",
    "DoRA": "loras",
    "Wildcards": "other",
    "Workflows": "other",
    "MotionModule": "animatediff_models",
}


async def download_model(
    url: str,
    filename: str,
    category: str,
    name: Optional[str] = None,
    description: Optional[str] = None,
    tags: Optional[list[str]] = None,
    provider: Optional[str] = None,
    progress_callback: Optional[Callable] = None,
    thumbnail_url: Optional[str] = None,
    subfolder: Optional[str] = None,
    base_model: Optional[str] = None,
    page_url: Optional[str] = None,
    civitai_model_id: Optional[int] = None,
    civitai_version_id: Optional[int] = None,
    civitai_file_id: Optional[int] = None,
) -> ModelMetadata:
    """Download a model file from an external URL into the library.

    1. Stream download to category folder
    2. Optionally download thumbnail
    3. Create metadata entry
    4. Return the cataloged model
    """
    # Resolve on the server even for direct API requests. Never download HF main.
    source_details = {}
    expected_sha256 = None
    context = None
    preservation = None
    catalog_id = str(uuid.uuid4())
    if provider == "huggingface" or detect_provider(url) == "huggingface":
        # Every Hugging Face acquisition creates or extends the repository's package.
        from . import packages
        parsed = huggingface.parse_hf_url(url)
        if not parsed or not parsed["filename"]:
            raise ValueError("A Hugging Face file URL is required")
        info = await huggingface.get_repo_info(parsed["repo_id"], parsed["revision"])
        plan = await packages.plan_acquisition(parsed["repo_id"], info["commit"], [parsed["filename"]])
        return await packages.acquire(plan, variants=None, category=category, name=name, description=description,
                                      tags=tags, base_model=base_model, progress_callback=progress_callback)
    elif provider == "civitai" or detect_provider(url) == "civitai":
        context = await civitai.resolve_file(url, civitai_model_id, civitai_version_id, civitai_file_id)
        provider = "civitai"
        url = context["download_url"]
        expected_sha256 = context["sha256"]
        version, source_model, selected = (context[key] for key in ("version", "model", "file"))
        source_details = {"model_id": source_model["id"], "version_id": version["id"],
                          "file_id": selected["id"], "published_sha256": expected_sha256,
                          "filename": selected["name"], "download_url": url}
        if not base_model:
            base_model = version.get("baseModel")
    ensure_metadata_dir()

    # Sanitize filename and validate path stays within library
    safe_name = sanitize_filename(Path(filename).stem, Path(filename).suffix)
    sub_path = f"{category}/{subfolder}" if subfolder else category
    category_dir = safe_resolve(config.LIBRARY_PATH, sub_path)
    category_dir.mkdir(parents=True, exist_ok=True)
    dest_path = category_dir / safe_name

    for existing in (dest_path, sidecar_path(dest_path), assets_path(dest_path), marker_path(dest_path)):
        if os.path.lexists(existing):
            raise ValueError(f"File already exists: {existing.relative_to(config.LIBRARY_PATH)}")

    # Stage everything under .curaitor/transfers (excluded from scans) until verified.
    stage = transfers_dir() / catalog_id
    stage.mkdir()
    tmp_path = stage / "payload.part"
    staged_assets = stage / "assets"
    relative_path = str(dest_path.relative_to(config.LIBRARY_PATH))
    assets_rel = str(assets_path(dest_path).relative_to(config.LIBRARY_PATH))
    total_size = 0
    downloaded = 0
    digest = hashlib.sha256()

    headers = {}
    if provider == "huggingface" and config.HUGGINGFACE_TOKEN:
        headers["Authorization"] = f"Bearer {config.HUGGINGFACE_TOKEN}"
    elif provider == "civitai" and config.CIVITAI_API_KEY:
        headers["Authorization"] = f"Bearer {config.CIVITAI_API_KEY}"

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=600), follow_redirects=True) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                resp.raise_for_status()
                total_size = int(resp.headers.get("content-length", 0))

                with open(tmp_path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=config.COPY_BUFFER_SIZE):
                        f.write(chunk)
                        digest.update(chunk)
                        downloaded += len(chunk)
                        if progress_callback:
                            progress_callback(downloaded, total_size)

        if expected_sha256 and digest.hexdigest() != expected_sha256.lower():
            raise ValueError("Downloaded file does not match the upstream SHA-256")
        if context is not None:
            preservation = await capture_material(staged_assets / "source", f"{assets_rel}/source",
                                                  provider, context, digest.hexdigest())

        model_id = catalog_id
        now = to_iso(get_now())

        # Download thumbnail if provided (convert to max 400x400 webp)
        thumb_rel = None
        if thumbnail_url:
            try:
                MAX_THUMB_DOWNLOAD = 12 * 1024 * 1024  # 12MB
                async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
                    resp = await client.get(thumbnail_url)
                    resp.raise_for_status()
                    if len(resp.content) > MAX_THUMB_DOWNLOAD:
                        raise ValueError("Thumbnail response too large")
                    THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
                    img = Image.open(BytesIO(resp.content))
                    img.thumbnail((400, 400), Image.LANCZOS)
                    buf = BytesIO()
                    img.save(buf, format="WEBP", quality=85)
                    thumb_path = THUMBNAILS_DIR / f"{model_id}.webp"
                    thumb_path.write_bytes(buf.getvalue())
                    thumb_rel = f"thumbnails/{model_id}.webp"
            except Exception as e:
                logger.warning(f"Failed to download thumbnail: {e}")

        # Use page_url (human-readable) for source, fall back to download url
        source_url = page_url or url
        if provider == "civitai":
            source_url = f"https://civitai.com/models/{source_details['model_id']}?modelVersionId={source_details['version_id']}"
        elif provider == "huggingface":
            source_url = f"https://huggingface.co/{source_details['repo_id']}/blob/{source_details['commit']}/{quote(source_details['filename'], safe='/')}"
        if description is None and preservation:
            from .descriptions import build_description
            # Captured paths name the final bundle; read the staged copies.
            description = build_description({"files": [{"path": "assets" + item['path'][len(assets_rel):], "role": "model-card"}
                                                       for item in preservation['files'] if item['kind'] == 'description' and item['status'] == 'captured']},
                                            stage)

        model = ModelMetadata(
            id=model_id,
            name=name or filename.rsplit(".", 1)[0],
            filename=safe_name,
            category=category,
            relative_path=relative_path,
            size=tmp_path.stat().st_size,
            description=description or "",
            preservation=preservation,
            tags=tags or [],
            base_model=base_model or None,
            thumbnail=thumb_rel,
            source=ModelSource(
                url=source_url,
                provider=provider or detect_provider(url) or "url",
                downloaded_at=now,
                **source_details,
            ),
            created_at=now,
            updated_at=now,
        )
        record_verification(model, digest.hexdigest(), tmp_path.stat(), published=expected_sha256)
        from .library import suggest_file_format
        model.format = suggest_file_format(safe_name)
        # Marker first, bundle next, marker removed last; failure removes the bundle.
        publish_staged_bundle(model, tmp_path, staged_assets)
    except (Exception, asyncio.CancelledError):
        (THUMBNAILS_DIR / f"{catalog_id}.webp").unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    logger.info(f"Retrieved model: {model.name} from {url}")
    return model
