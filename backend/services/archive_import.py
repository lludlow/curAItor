"""Catalog existing AI Archive manifests in place without changing their files."""
import json
import logging
import uuid
from pathlib import Path
from html.parser import HTMLParser

from .. import config
from ..schemas.model import ModelMetadata, ModelSource
from ..utils import get_now, safe_resolve, to_iso
from .metadata import load_all_models, metadata_write_lock, rebuild_index, save_model
from .descriptions import build_description

logger = logging.getLogger(__name__)

KIND_CATEGORIES = {
    "lora": "loras", "adapter": "loras", "vae": "vae",
    "text-encoder": "text_encoders", "controlnet": "controlnet",
    "upscaler": "upscale_models", "textual-inversion": "embeddings", "mmproj": "llm",
}


def category_for_manifest(manifest: dict) -> str:
    if manifest.get("kind") in KIND_CATEGORIES:
        return KIND_CATEGORIES[manifest["kind"]]
    tasks = manifest.get("tasks", [])
    if "text-generation" in tasks:
        return "llm"
    if any(t in tasks for t in ("image-upscaling", "video-upscaling")):
        return "upscale_models"
    if any(t in tasks for t in ("image-generation", "image-editing", "video-generation", "text-to-image", "image-to-image", "text-to-video", "image-to-video")):
        return "diffusion_models"
    return "other"


class _CardText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _legacy_description(manifest: dict, entry: Path) -> str:
    sections = []
    for name in ("usage", "license", "requires"):
        value = manifest.get(name)
        if value:
            sections.append(name.capitalize() + ":\n" + json.dumps(value, ensure_ascii=False, indent=2))
    for item in manifest.get("files", []):
        if item.get("role") == "model-card" and Path(item["path"]).suffix.lower() in (".md", ".txt", ".html"):
            card = safe_resolve(entry, item["path"])
            if card.is_file() and card.stat().st_size <= 2 * 1024 * 1024:
                text = card.read_text(encoding="utf-8", errors="replace")
                if card.suffix.lower() == ".html":
                    parser = _CardText()
                    parser.feed(text)
                    text = " ".join(parser.parts)
                if text.strip():
                    sections.append(text)
                    break
    return "\n\n".join(sections)


def model_from_archive(manifest_path: Path, manifest: dict, item: dict) -> ModelMetadata:
    """Build a catalog record for one existing weight, retaining its source context."""
    root = config.LIBRARY_PATH.resolve()
    entry = manifest_path.parent
    payload = safe_resolve(entry, item["path"])
    relative = str(payload.relative_to(root))
    if not payload.is_file() or payload.stat().st_size != item["size"]:
        raise ValueError(f"Missing payload or size mismatch: {item['path']}")
    source = manifest.get("source", {})
    category = category_for_manifest(manifest)
    description = build_description(manifest, entry)
    group_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "ai-archive:" + manifest["id"]))
    now = to_iso(get_now())
    return ModelMetadata(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, group_id + ":" + item["path"])),
        name=manifest.get("name", payload.stem), filename=payload.name,
        category=category, relative_path=relative, size=payload.stat().st_size,
        hash={"sha256": item["sha256"]}, description=description,
        tags=list(dict.fromkeys([manifest.get("kind", "other"), *manifest.get("tasks", [])])),
        base_model=manifest.get("compatibility", {}).get("family"),
        source=ModelSource(url=source.get("url"), provider=source.get("host"),
                           downloaded_at=manifest.get("acquired_at"),
                           repo_id=source.get("repo"), commit=source.get("commit"),
                           filename=item["path"]),
        group_id=group_id, archive_snapshot=manifest,
        archive_manifest_path=str(manifest_path.relative_to(root)),
        created_at=now, updated_at=now,
    )


def import_archive_manifests(dry_run: bool = True) -> dict:
    """Discover archive.json under the mounted library; skip already cataloged paths.

    Stored hashes are imported claims, not a new scrub. Check payload existence and
    size, but do not read hundreds of GB of weights during catalog import.
    """
    root = config.LIBRARY_PATH.resolve()
    result = {"dry_run": dry_run, "manifests": 0, "imported": 0, "skipped": 0, "errors": []}
    with metadata_write_lock:
        existing = load_all_models()
        tracked = {m.relative_path for m in existing}
        imported_keys = {(m.archive_snapshot.get("id"), m.source.filename)
                         for m in existing if m.archive_snapshot}
        for manifest_path in sorted(root.rglob("archive.json")):
            if config.METADATA_DIR_NAME in manifest_path.relative_to(root).parts:
                continue
            result["manifests"] += 1
            try:
                manifest_path = safe_resolve(root, str(manifest_path.relative_to(root)))
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest.get("schema_version") != 2 or not manifest.get("id"):
                    raise ValueError("Expected an AI Archive v2 manifest with an ID")
                entry = manifest_path.parent
                candidates = []
                for item in manifest["files"]:
                    if item.get("role") != "weights":
                        continue
                    payload = safe_resolve(entry, item["path"])
                    relative = str(payload.relative_to(root))
                    if relative in tracked or (manifest["id"], item["path"]) in imported_keys:
                        result["skipped"] += 1
                        continue
                    candidates.append(model_from_archive(manifest_path, manifest, item))
                for model in candidates:
                    if not dry_run:
                        save_model(model)
                    tracked.add(model.relative_path)
                    result["imported"] += 1
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                result["errors"].append({"manifest": str(manifest_path.relative_to(root)), "error": str(exc)})
        if not dry_run:
            rebuild_index()
    return result


def repair_imported_descriptions() -> int:
    """Upgrade only untouched generated descriptions, retaining personal edits."""
    updated = 0
    with metadata_write_lock:
        for model in load_all_models():
            # Portable sidecars are authoritative; startup never rewrites them.
            if not model.archive_snapshot or not model.archive_manifest_path or model.portable:
                continue
            try:
                entry = safe_resolve(config.LIBRARY_PATH, model.archive_manifest_path).parent
                legacy = _legacy_description(model.archive_snapshot, entry)
                if model.description != legacy:
                    continue
                description = build_description(model.archive_snapshot, entry)
                if description != model.description:
                    model.description = description
                    save_model(model)
                    updated += 1
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                logger.warning("Could not refresh imported description for %s: %s", model.id, exc)
        if updated:
            rebuild_index()
    return updated
