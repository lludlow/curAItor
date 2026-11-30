"""
Library service - model scanning, file operations, hashing, upload handling.
"""
import hashlib
import logging
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Optional

from .. import config
from .civitai import is_civitai_url
from .huggingface import parse_hf_url
from .model_types import category_from_path, find_archive_manifest
from ..utils import get_now, to_iso, safe_resolve, sanitize_filename
from ..schemas.model import ModelMetadata, ModelSource
from .metadata import (
    ensure_metadata_dir,
    is_library_initialized,
    initialize_library,
    load_all_models,
    save_model,
    load_model,
    delete_model_metadata,
    rebuild_index,
    load_categories,
    get_library_config,
)

logger = logging.getLogger(__name__)


def cleanup_empty_parents(filepath: Path, stop_at: Path) -> None:
    """Remove empty parent directories from filepath up to (not including) stop_at."""
    parent = filepath.parent
    while parent != stop_at and parent.is_relative_to(stop_at):
        try:
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
            else:
                break
        except OSError:
            break


def get_library_status() -> dict:
    """Get current library status."""
    lib_path = config.LIBRARY_PATH
    initialized = is_library_initialized()

    result = {
        "path": str(lib_path),
        "exists": lib_path.exists(),
        "initialized": initialized,
        "status": "initialized" if initialized else "not_initialized",
    }

    if initialized:
        lib_config = get_library_config()
        if lib_config:
            result["name"] = lib_config.name
        models = load_all_models()
        result["model_count"] = len(models)

        # Disk space
        try:
            stat = os.statvfs(str(lib_path))
            result["disk_total"] = stat.f_blocks * stat.f_frsize
            result["disk_free"] = stat.f_bavail * stat.f_frsize
        except OSError:
            pass

    return result


def suggest_file_format(filename: str) -> Optional[dict]:
    """Format suggestion for a standalone file from its name only; empty stays None."""
    from .packages import suggest_format
    return suggest_format([filename]) or None


def scan_library() -> dict:
    """Scan for uncataloged payloads and portable-metadata issues.

    Reads sidecars and markers only: no hashing, network, or metadata rewrites.
    """
    from .portable_catalog import scan_state
    lib_path = config.LIBRARY_PATH
    state = scan_state()

    existing_models = load_all_models()
    tracked_paths = {m.relative_path for m in existing_models}
    by_id = {m.id: m for m in existing_models}
    issues = list(state.issues)
    from .portable_catalog import bundle_for
    from .portable import read_document
    for model in existing_models:
        if not model.portable:
            continue
        try:
            bundle = bundle_for(model)
        except ValueError:
            continue
        if bundle.anchor.exists() and read_document(bundle).status == "missing":
            issues.append({"type": "missing-sidecar", "path": str(bundle.metadata.relative_to(lib_path)), "id": model.id,
                           "message": "Portable metadata is missing; rebuild the catalog to recreate it"})

    untracked = []
    all_categories = load_categories()
    category_ids = {category.id for category in all_categories}
    manifest_cache = {}
    for item in state.payloads:
        filepath = item.path
        rel_path = item.relative_path
        if rel_path in tracked_paths:
            continue
        filename = filepath.name
        ext = filepath.suffix.lower()

        guessed_category = category_from_path(rel_path, all_categories)
        suggested_name = None
        portable = None
        if item.sidecar.status in ("native", "future"):
            doc = item.sidecar.doc
            meta = doc.get("metadata") or {}
            portable = {"status": item.sidecar.status, "id": doc.get("id"),
                        "name": meta.get("name"), "category": meta.get("category")}
            if doc.get("id") in by_id:
                portable["relocated_from"] = by_id[doc["id"]].relative_path
            suggested_name = meta.get("name")
            if meta.get("category"):
                guessed_category = meta["category"]
        elif item.sidecar.exists:
            portable = {"status": item.sidecar.status, "errors": item.sidecar.errors}
        else:
            archive = find_archive_manifest(rel_path, manifest_cache)
            if archive:
                from .archive_import import category_for_manifest
                manifest_path, manifest = archive
                entry_path = str(filepath.relative_to(manifest_path.parent))
                entry = next((f for f in manifest["files"] if f.get("path") == entry_path), None)
                if entry is not None:
                    # Tokenizer/config binaries are supporting material, not models.
                    if entry.get("role") != "weights":
                        continue
                    category = category_for_manifest(manifest)
                    if category in category_ids and category != "other":
                        guessed_category = category
                    suggested_name = manifest.get("name")

        untracked.append({
            "filename": filename,
            "relative_path": rel_path,
            "size": item.size,
            "extension": ext,
            "guessed_category": guessed_category,
            "suggested_name": suggested_name,
            "parent_folder": filepath.parent.name,
            "portable": portable,
        })

    logger.info(f"Scan found {len(untracked)} untracked model files and {len(issues)} issues")
    return {"untracked": untracked, "issues": issues}


def scan_for_untracked() -> list[dict]:
    """Scan library for model files that have no metadata entry."""
    return scan_library()["untracked"]


def catalog_model(
    relative_path: str,
    name: str,
    category: str = "other",
    description: str = "",
    tags: Optional[list[str]] = None,
    source_provider: str = "manual",
    target_subfolder: str = "",
    _defer_index: bool = False,
    preserve_path: bool = False,
) -> ModelMetadata:
    """Create a metadata entry for an existing file in the library.
    preserve_path keeps scan results in place; legacy callers may request relocation."""
    from .portable_catalog import import_payload_sidecar, publish_initial_sidecar
    filepath = safe_resolve(config.LIBRARY_PATH, relative_path)

    if not filepath.exists():
        raise FileNotFoundError(f"File not found: {relative_path}")

    if preserve_path:
        # Rescanning a stale result must not duplicate or overwrite personal edits.
        existing = next((m for m in load_all_models() if m.relative_path == relative_path), None)
        if existing:
            return existing
    # Existing native metadata is authoritative over the request's initial choices;
    # invalid or foreign JSON at the sidecar path raises instead of being replaced.
    imported = import_payload_sidecar(relative_path)
    if imported is not None:
        return imported

    if preserve_path:
        archive = find_archive_manifest(relative_path)
        if archive:
            from .archive_import import model_from_archive
            manifest_path, manifest = archive
            entry_path = str(filepath.relative_to(manifest_path.parent))
            item = next((f for f in manifest["files"] if f.get("path") == entry_path), None)
            if item is not None:
                if item.get("role") != "weights":
                    raise ValueError("Supporting files belong to their model, not separate catalog entries")
                model = model_from_archive(manifest_path, manifest, item)
                existing = load_model(model.id)
                if existing:
                    return existing
                model.name = name
                model.category = category
                save_model(model)
                if not _defer_index:
                    rebuild_index()
                return model

    # Determine if file needs to be moved
    rel_parts = Path(relative_path).parts
    current_parent = rel_parts[0] if len(rel_parts) > 1 else ""
    needs_move = not preserve_path and ((current_parent != category) or target_subfolder)

    if needs_move:
        if target_subfolder:
            new_dir = safe_resolve(config.LIBRARY_PATH, f"{category}/{target_subfolder}")
        else:
            new_dir = safe_resolve(config.LIBRARY_PATH, category)
        new_dir.mkdir(parents=True, exist_ok=True)
        new_path = new_dir / filepath.name
        if new_path.exists() and new_path != filepath:
            raise ValueError(f"A file named '{filepath.name}' already exists in target location")
        if new_path != filepath:
            shutil.move(str(filepath), str(new_path))
            cleanup_empty_parents(filepath, config.LIBRARY_PATH)
            filepath = new_path
            relative_path = str(filepath.relative_to(config.LIBRARY_PATH))

    stat = filepath.stat()
    now = to_iso(get_now())

    model = ModelMetadata(
        id=str(uuid.uuid4()),
        name=name,
        filename=filepath.name,
        category=category,
        relative_path=relative_path,
        size=stat.st_size,
        source=ModelSource(provider=source_provider),
        description=description,
        tags=tags or [],
        created_at=now,
        updated_at=now,
    )

    # Durable metadata first: a bare payload becomes portable when cataloged.
    model.format = suggest_file_format(model.filename)
    publish_initial_sidecar(model)
    save_model(model)
    if not _defer_index:
        rebuild_index()
    logger.info(f"Cataloged model: {name} ({relative_path})")
    return model


def upload_model(
    filename: str,
    category: str,
    name: str,
    data_stream,
    description: str = "",
    tags: Optional[list[str]] = None,
    subfolder: Optional[str] = None,
    base_model: Optional[str] = None,
) -> ModelMetadata:
    """Stream an upload into staging, hash it, and publish it with its sidecar."""
    from .portable_catalog import free_destination, publish_staged_bundle, record_verification, transfers_dir
    ensure_metadata_dir()

    # Sanitize filename to prevent path traversal
    safe_name = sanitize_filename(Path(filename).stem, Path(filename).suffix)

    # Validate category and subfolder stay within library
    sub_path = f"{category}/{subfolder}" if subfolder else category
    dest_dir = safe_resolve(config.LIBRARY_PATH, sub_path)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Avoid overwriting a payload or another model's sidecar/assets.
    dest_path = free_destination(dest_dir, safe_name)

    stage = transfers_dir() / f"upload-{uuid.uuid4().hex}"
    stage.mkdir()
    tmp_path = stage / "payload"
    total_size = 0
    digest = hashlib.sha256()
    try:
        with open(tmp_path, "wb") as f:
            while True:
                chunk = data_stream.read(config.COPY_BUFFER_SIZE)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > config.MAX_UPLOAD_SIZE:
                    raise ValueError(f"Upload exceeds maximum size ({config.MAX_UPLOAD_SIZE} bytes)")
                f.write(chunk)
                digest.update(chunk)

        relative_path = str(dest_path.relative_to(config.LIBRARY_PATH))
        now = to_iso(get_now())
        model = ModelMetadata(
            id=str(uuid.uuid4()),
            name=name or dest_path.stem,
            filename=dest_path.name,
            category=category,
            relative_path=relative_path,
            size=total_size,
            source=ModelSource(provider="upload"),
            description=description,
            tags=tags or [],
            base_model=base_model or None,
            created_at=now,
            updated_at=now,
        )
        record_verification(model, digest.hexdigest(), tmp_path.stat())
        model.format = suggest_file_format(model.filename)
        publish_staged_bundle(model, tmp_path)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    logger.info(f"Uploaded model: {name} ({relative_path}, {total_size} bytes)")
    return model


EDITABLE_FIELDS = ("name", "description", "category", "tags", "base_model", "notes")


def update_model_metadata(
    model_id: str,
    updates: dict,
) -> ModelMetadata:
    """Update a model's metadata. Handles category/subfolder moves and file renames.

    Portable models write their sidecar before the catalog and move their payload,
    sidecar, and assets together.
    """
    from .metadata import metadata_write_lock
    from .portable import PortableConflict
    from .portable_catalog import persist_model, relocate_bundle
    model = load_model(model_id)
    if not model:
        raise ValueError(f"Model not found: {model_id}")
    if (model.portable or {}).get("read_only"):
        raise PortableConflict("This model's metadata uses an unsupported schema version and is read-only")

    now = to_iso(get_now())
    changed_fields = {}

    for field in EDITABLE_FIELDS:
        if field in updates:
            new_val = updates[field]
            if field == "base_model" and not new_val:
                new_val = None
            if getattr(model, field) != new_val:
                changed_fields[field] = {
                    "from": getattr(model, field),
                    "to": new_val,
                }
                setattr(model, field, new_val)
                if field not in model.overrides:
                    # Blank values count: refresh must never repopulate them.
                    model.overrides.append(field)

    # Handle source_url
    if "source_url" in updates:
        old_url = model.source.url if model.source else None
        new_url = updates["source_url"] or None
        if old_url != new_url:
            if not model.source:
                model.source = ModelSource()
            model.source.url = new_url
            if new_url:
                parsed_hf = parse_hf_url(new_url)
                if parsed_hf:
                    model.source.provider = "huggingface"
                    revision = parsed_hf["revision"]
                    # A new HF source replaces the old identity; only a full SHA counts as a pin.
                    model.source.repo_id = parsed_hf["repo_id"]
                    model.source.commit = revision.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", revision) else None
                    model.source.filename = parsed_hf["filename"]
                    model.source.download_url = None
                    # The previous provider's identity and digest no longer describe this source.
                    model.source.model_id = model.source.version_id = model.source.file_id = None
                    model.source.published_sha256 = None
                elif "huggingface.co" in new_url or "hf.co" in new_url:
                    model.source.provider = "huggingface"
                elif is_civitai_url(new_url):
                    model.source.provider = "civitai"
                elif not model.source.provider or model.source.provider == "manual":
                    model.source.provider = None
            changed_fields["source_url"] = {"from": old_url, "to": new_url}

    # Handle thumbnail separately
    if "thumbnail" in updates:
        model.thumbnail = updates["thumbnail"]
        model.thumbnail_video = updates.get("thumbnail_video")
        if "thumbnail" not in model.overrides:
            model.overrides.append("thumbnail")  # uploads and deletions are personal
        model.updated_at = now
        return persist_model(model)

    # Handle filename rename
    new_filename = None
    if model.kind == "package" and updates.get("filename") and updates["filename"].strip() != model.filename:
        raise PortableConflict("Package members keep their publisher filenames; rename the package instead")
    if model.kind != "package" and "filename" in updates and updates["filename"] is not None:
        raw = updates["filename"].strip()
        if raw and raw != model.filename:
            old_ext = model.filename.rsplit(".", 1)[-1] if "." in model.filename else ""
            base = raw.rsplit(".", 1)[0] if "." in raw else raw
            safe_base = sanitize_filename(base, "")
            new_filename = f"{safe_base}.{old_ext}" if old_ext else safe_base
            if new_filename != model.filename:
                changed_fields["filename"] = {"from": model.filename, "to": new_filename}
            else:
                new_filename = None

    # Determine current subfolder from relative_path
    rel_parts = Path(model.relative_path).parts
    current_subfolder = str(Path(*rel_parts[1:-1])) if len(rel_parts) > 2 else ""

    target_category = model.category
    target_subfolder = current_subfolder
    target_filename = new_filename or model.filename

    if "subfolder" in updates and updates["subfolder"] is not None:
        requested_sub = updates["subfolder"].strip().strip("/")
        if requested_sub != current_subfolder:
            changed_fields["subfolder"] = {"from": current_subfolder or "(root)", "to": requested_sub or "(root)"}
            target_subfolder = requested_sub

    # Build target path and move file if needed
    if target_subfolder:
        target_dir = safe_resolve(config.LIBRARY_PATH, f"{target_category}/{target_subfolder}")
    else:
        target_dir = safe_resolve(config.LIBRARY_PATH, target_category)
    target_path = target_dir / target_filename

    old_path = safe_resolve(config.LIBRARY_PATH, model.relative_path)
    movable = old_path.is_dir() if model.kind == "package" else old_path.is_file()
    with metadata_write_lock:
        if movable and target_path != old_path:
            if model.portable:
                model.updated_at = now
                relocate_bundle(model, target_path)
            else:
                target_dir.mkdir(parents=True, exist_ok=True)
                if target_path.exists():
                    raise ValueError(f"A file named '{target_filename}' already exists at target location")
                shutil.move(str(old_path), str(target_path))
                model.filename = target_filename
                model.relative_path = str(target_path.relative_to(config.LIBRARY_PATH))
            cleanup_empty_parents(old_path, config.LIBRARY_PATH)
        elif new_filename:
            model.filename = target_filename
            model.relative_path = str(target_path.relative_to(config.LIBRARY_PATH))

        if changed_fields:
            model.updated_at = now
            persist_model(model)

    return model


def rename_model(model_id: str, new_name: str, rename_file: bool = True) -> ModelMetadata:
    """Rename a model - updates metadata and optionally the physical file."""
    from .metadata import metadata_write_lock
    from .portable_catalog import persist_model, relocate_bundle
    model = load_model(model_id)
    if not model:
        raise ValueError(f"Model not found: {model_id}")

    old_name = model.name
    now = to_iso(get_now())

    model.name = new_name
    if "name" not in model.overrides:
        model.overrides.append("name")
    model.updated_at = now

    with metadata_write_lock:
        if rename_file:
            old_path = safe_resolve(config.LIBRARY_PATH, model.relative_path)
            ext = "" if model.kind == "package" else old_path.suffix
            new_filename = sanitize_filename(new_name, ext)
            new_path = old_path.parent / new_filename

            # Verify new path stays within library
            if not new_path.resolve().is_relative_to(config.LIBRARY_PATH.resolve()):
                raise ValueError("Rename would escape library directory")

            if model.portable and (old_path.is_dir() if model.kind == "package" else old_path.is_file()):
                if new_path != old_path:
                    relocate_bundle(model, new_path)
            else:
                try:
                    if new_path.exists() and new_path != old_path:
                        raise FileExistsError
                    os.rename(str(old_path), str(new_path))
                    model.filename = new_filename
                    model.relative_path = str(new_path.relative_to(config.LIBRARY_PATH))
                except FileNotFoundError:
                    pass  # source gone, just update metadata
                except FileExistsError:
                    raise ValueError(f"A file named '{new_filename}' already exists")

        persist_model(model)
    logger.info(f"Renamed model: {old_name} → {new_name}")
    return model


def delete_library_model(model_id: str, delete_file: bool = True) -> dict:
    """Delete a model from the library and cascade-remove from all hosts."""
    from .sync import list_hosts, get_host_models, remove_from_host
    from .portable_catalog import assert_deletable, delete_bundle

    model = load_model(model_id)
    if not model:
        raise ValueError(f"Model not found: {model_id}")
    if delete_file and model.portable:
        # Check before touching hosts so a refusal leaves everything in place.
        assert_deletable(model)

    result = {
        "id": model.id,
        "name": model.name,
        "filename": model.filename,
        "file_deleted": False,
        "metadata_deleted": False,
        "hosts_cleaned": [],
        "hosts_failed": [],
    }

    # Cascade-remove from all hosts first
    for host in list_hosts():
        host_id = host["id"]
        try:
            host_models = get_host_models(host_id)
            if any(hm.get("library_model_id") == model_id for hm in host_models):
                remove_from_host(model_id, host_id)
                result["hosts_cleaned"].append(host_id)
        except Exception as e:
            logger.warning(f"Failed to remove {model.name} from host {host_id}: {e}")
            result["hosts_failed"].append(host_id)

    if delete_file:
        filepath = safe_resolve(config.LIBRARY_PATH, model.relative_path)
        if model.portable:
            removed = delete_bundle(model)
            result["file_deleted"] = bool(removed) if model.kind == "package" else model.relative_path in removed
            result["removed_paths"] = removed
            cleanup_empty_parents(filepath, config.LIBRARY_PATH)
        elif filepath.exists():
            filepath.unlink()
            result["file_deleted"] = True
            logger.info(f"Deleted model file: {filepath}")
            cleanup_empty_parents(filepath, config.LIBRARY_PATH)

    result["metadata_deleted"] = delete_model_metadata(model_id)
    rebuild_index()
    logger.info(f"Deleted model from library: {model.name}")
    return result


def compute_hash(model_id: str) -> Optional[str]:
    """Hash local bytes and record the observation (and verification) durably."""
    from .metadata import metadata_write_lock
    from .portable_catalog import persist_model, record_verification
    model = load_model(model_id)
    if not model:
        return None
    if model.kind == "package":
        from .packages import hash_package
        hash_package(model_id)
        return "package"

    filepath = safe_resolve(config.LIBRARY_PATH, model.relative_path)
    if not filepath.exists():
        return None

    before = filepath.stat()
    sha256 = hashlib.sha256()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(config.COPY_BUFFER_SIZE)
            if not chunk:
                break
            sha256.update(chunk)

    hash_value = sha256.hexdigest()
    with metadata_write_lock:
        # Reload so a concurrent edit is not overwritten by the copy read before hashing.
        fresh = load_model(model_id)
        if fresh is None or fresh.relative_path != model.relative_path:
            return None
        after = filepath.stat()
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise ValueError("Model bytes changed while hashing; retry")
        record_verification(fresh, hash_value, after)
        fresh.updated_at = to_iso(get_now())
        persist_model(fresh)
    logger.info(f"Computed hash for {model.name}: {hash_value[:16]}...")
    return hash_value
