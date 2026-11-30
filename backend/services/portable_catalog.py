"""Connect portable sidecars and package manifests to catalog operations.

Rules carried from the portable library specification:
- A published native sidecar or manifest is authoritative; the catalog is a
  rebuildable projection.
- Durable metadata is written beside the payload before the catalog cache.
- Legacy catalog-only records keep working until explicitly exported.
- Scans never hash weights, fetch sources, or rewrite metadata.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .. import config
from ..schemas.library import CategoryDefinition
from ..schemas.model import ModelMetadata
from ..utils import get_now, safe_resolve, to_iso
from . import metadata
from .portable import (
    ASSETS_SUFFIX, MANIFEST_NAME, MARKER_SUFFIX, PACKAGE_ASSETS, SCHEMA, Bundle, PortableConflict,
    PortableError, SidecarRead, StaleRevision, assets_path, build_document, check_relative,
    file_bundle, is_sidecar_name, marker_path, model_fields_from_document, package_bundle,
    read_document, read_manifest, read_sidecar, resolve_asset, resolve_member, sanitize,
    sanitize_bytes, sidecar_path, supporting_ref, write_document, write_sidecar, _raise_write_error,
)
from .thumbnails import CLIP_MEDIA_TYPES

logger = logging.getLogger(__name__)

THUMBNAIL_ASSET = "previews/thumbnail.webp"
THUMBNAIL_VIDEO_ASSET_STEM = "previews/thumbnail"  # + .mp4 or .webm
ARCHIVE_MANIFEST_ASSET = "archive/original-manifest.json"
_active_markers: set[str] = set()


def _lib() -> Path:
    return config.LIBRARY_PATH


def _rel(path: Path) -> str:
    return str(path.relative_to(_lib()))


def transfers_dir() -> Path:
    path = _lib() / config.METADATA_DIR_NAME / "transfers"
    path.mkdir(parents=True, exist_ok=True)
    return path


def bundle_for(model: ModelMetadata) -> Bundle:
    anchor = safe_resolve(_lib(), model.relative_path)
    return package_bundle(anchor) if model.kind == "package" else file_bundle(anchor)


def _move(src: Path, dst: Path) -> None:
    """Rename without replacing an existing destination; copy across filesystems."""
    if os.path.lexists(dst):
        raise PortableConflict(f"{dst.name} already exists; refusing to replace it")
    try:
        os.rename(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.move(str(src), str(dst))


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    """Remove empty directories from ``start`` upward, never removing ``stop``."""
    current = start
    while current != stop and current.is_relative_to(stop):
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


# --- Verification ------------------------------------------------------------

def _verification_status(published: str | None, sha256: str) -> str:
    published = (published or "").lower()
    return "no-published-hash" if not published else "verified" if published == sha256.lower() else "mismatch"


def record_verification(model: ModelMetadata, sha256: str, stat: os.stat_result,
                        published: str | None = None) -> str:
    """Persist a historical observation of local bytes and derive the current status."""
    published = published or (model.source.published_sha256 if model.source else None)
    status = _verification_status(published, sha256)
    now = to_iso(get_now())
    previous = (model.hash or {}).get("sha256")
    model.hash = {"sha256": sha256.lower()}
    recorded = {"status": status, "checked_at": now, "observed_size": stat.st_size,
                "observed_mtime_ns": stat.st_mtime_ns}
    if previous and previous.lower() != sha256.lower():
        recorded["previous_sha256"] = previous.lower()
    model.verification = {"recorded": recorded, "current": status}
    return status


def record_member_verification(member: dict, sha256: str, stat: os.stat_result) -> str:
    """Record a package member's observed hash against its own published hash."""
    status = _verification_status((member.get("published_hashes") or {}).get("sha256"), sha256)
    now = to_iso(get_now())
    previous = (member.get("hashes") or {}).get("sha256")
    member["size"] = stat.st_size
    member["hashes"] = {"sha256": sha256.lower(), "hashed_at": now}
    recorded = {"status": status, "checked_at": now, "observed_size": stat.st_size,
                "observed_mtime_ns": stat.st_mtime_ns}
    if previous and previous.lower() != sha256.lower():
        recorded["previous_sha256"] = previous.lower()
    member["verification"] = recorded
    return status


def _fresh(status: str, recorded: dict, path: Path) -> str:
    if status in ("verified", "mismatch"):
        try:
            stat = path.stat()
        except OSError:
            return "unverified"
        if recorded.get("observed_size") is not None and stat.st_size != recorded["observed_size"]:
            return "unverified"
        if recorded.get("observed_mtime_ns") is not None and stat.st_mtime_ns != recorded["observed_mtime_ns"]:
            return "unverified"
    return status


def current_verification(model: ModelMetadata) -> str | None:
    """Changed size/mtime invalidates a current claim; unchanged stats are only a hint."""
    verification = model.verification or {}
    if not verification:
        return None
    try:
        path = safe_resolve(_lib(), model.relative_path)
    except ValueError:
        return "unverified"
    return _fresh(verification.get("current") or "unverified", verification.get("recorded") or {}, path)


def package_status(model: ModelMetadata) -> dict:
    """Per-member presence and current verification, and per-variant completeness.

    Recorded verification in a manifest is historical: it counts as current only
    when this running catalog recorded it (``package.current``) and stats still match.
    """
    bundle = bundle_for(model)
    package = model.package or {}
    current = package.get("current") or {}
    members = {}
    for item in package.get("files") or []:
        try:
            path = resolve_member(bundle, item["path"])
            present = path.is_file()
        except PortableError:
            path, present = None, False
        recorded = item.get("verification") or {}
        status = None
        if present and recorded:
            status = _fresh(current.get(item["id"], "unverified"), recorded, path)
        members[item["id"]] = {"path": item["path"], "present": present, "verification": status}
    variants = []
    for variant in package.get("variants") or []:
        needed = [*variant.get("weights", []), *variant.get("required", [])]
        missing = [members[m]["path"] if m in members else m for m in needed
                   if not members.get(m, {}).get("present")]
        statuses = [members[m]["verification"] for m in variant.get("weights", []) if m in members]
        variants.append({"id": variant["id"], "complete": not missing, "missing": missing,
                         "verified": bool(statuses) and all(s == "verified" for s in statuses)})
    return {"members": members, "variants": variants}


def catalog_view(model: ModelMetadata) -> dict:
    """API shape: the stored record plus derived current verification and package status."""
    data = model.model_dump()
    if model.verification:
        data["verification"] = {**model.verification, "current": current_verification(model)}
    if model.kind == "package":
        data["package_status"] = package_status(model)
    return data


# --- Metadata writes ------------------------------------------------------------

def _sync_thumbnail(model: ModelMetadata, bundle: Bundle) -> str | None:
    """Keep a portable copy of the catalog thumbnail inside the assets directory."""
    return _sync_card_asset(bundle, model.thumbnail, THUMBNAIL_ASSET)


def _sync_thumbnail_video(model: ModelMetadata, bundle: Bundle) -> str | None:
    """Keep a portable copy of the looping card clip (video previews) beside the thumbnail."""
    current = Path(model.thumbnail_video).suffix.lower() if model.thumbnail_video else None
    reference = None
    for suffix in CLIP_MEDIA_TYPES:
        result = _sync_card_asset(bundle, model.thumbnail_video if suffix == current else None,
                                  THUMBNAIL_VIDEO_ASSET_STEM + suffix)
        reference = reference or result
    return reference


def _sync_card_asset(bundle: Bundle, catalog_path: str | None, asset_name: str) -> str | None:
    reference = f"{bundle.assets_name}/{asset_name}"
    if bundle.assets.is_symlink():
        raise PortableError("The assets directory is a symlink; refusing to write into it")
    asset = bundle.root / reference
    if catalog_path:
        source = metadata.THUMBNAILS_DIR / Path(catalog_path).name
        if source.is_file():
            data = source.read_bytes()
            if not asset.is_file() or asset.read_bytes() != data:
                try:
                    asset.parent.mkdir(parents=True, exist_ok=True)
                    resolve_asset(bundle, reference)
                    tmp = asset.with_name("." + asset.name + f".{uuid.uuid4().hex}.tmp")
                    tmp.write_bytes(data)
                    os.replace(tmp, asset)
                except OSError as exc:
                    _raise_write_error(exc, asset)
            return reference
        return reference if asset.is_file() else None
    if asset.is_file():
        resolve_asset(bundle, reference)
        asset.unlink()
        for parent in (asset.parent, bundle.assets):
            try:
                parent.rmdir()
            except OSError:
                break
    return None


def _reflect_document(model: ModelMetadata, doc: dict) -> None:
    """Apply redactions made while writing back onto the catalog projection."""
    meta = doc["metadata"]
    model.name = meta["name"]
    model.description = meta.get("description", "")
    model.tags = list(meta.get("tags") or [])
    model.base_model = meta.get("base_model")
    model.notes = meta.get("notes", "")
    if model.kind == "package":
        model.package = {**(model.package or {}), "sources": doc.get("sources") or {},
                         "files": doc["files"], "variants": doc.get("variants") or []}
        return
    source = (doc.get("sources") or {}).get("primary")
    if source and model.source:
        model.source.url = source.get("url")
        model.source.download_url = source.get("download_url")


def write_model_sidecar(model: ModelMetadata, *, create: bool = False, existing_doc: dict | None = None) -> None:
    """Publish ``model``'s durable metadata (sidecar or manifest). Callers hold the write lock."""
    bundle = bundle_for(model)
    expected = (model.portable or {}).get("digest")
    current = read_document(bundle)
    if not create and current.status == "native" and current.digest != expected:
        raise StaleRevision(f"{bundle.metadata.name} changed outside curAItor; rescan the library to load it before editing")
    if existing_doc is None and current.status == "native":
        existing_doc = current.doc
    thumbnail = _sync_thumbnail(model, bundle)
    clip = _sync_thumbnail_video(model, bundle)
    doc, _changed = sanitize(build_document(model, existing_doc, thumbnail_ref=thumbnail, thumbnail_video_ref=clip))
    digest = write_document(bundle, doc, expected, create=create)
    _reflect_document(model, doc)
    model.portable = {"digest": digest}


def persist_model(model: ModelMetadata, *, rebuild: bool = True) -> ModelMetadata:
    """Write durable metadata first, then the catalog cache.

    Legacy catalog-only records are saved to the catalog as before.
    """
    with metadata.metadata_write_lock:
        if model.portable:
            if model.portable.get("read_only"):
                raise PortableConflict("This model's metadata uses an unsupported schema version and is read-only")
            write_model_sidecar(model)
        try:
            metadata.save_model(model)
            if rebuild:
                metadata.rebuild_index()
        except OSError as exc:
            if model.portable:
                raise PortableError("Metadata was saved beside the model, but the catalog cache could not be "
                                    "updated; rescan the library to recover") from exc
            raise
    return model


def publish_initial_sidecar(model: ModelMetadata) -> None:
    """Create the first sidecar for a bare payload. Requires write access."""
    with metadata.metadata_write_lock:
        model.portable = {}
        try:
            write_model_sidecar(model, create=True)
        except Exception:
            model.portable = None
            raise


# --- Bundle moves and deletes --------------------------------------------------

def _rebase_preservation(preservation: dict | None, old_prefix: str, new_prefix: str) -> dict | None:
    if not preservation:
        return preservation
    rebased = dict(preservation)
    files = []
    for item in preservation.get("files") or []:
        item = dict(item)
        path = item.get("path")
        if path and (path == old_prefix or path.startswith(old_prefix + "/")):
            item["path"] = new_prefix + path[len(old_prefix):]
        files.append(item)
    rebased["files"] = files
    return rebased


def _relocate_package(model: ModelMetadata, new_dir: Path) -> list[str]:
    old_dir = safe_resolve(_lib(), model.relative_path)
    if os.path.lexists(new_dir):
        raise PortableConflict(f"{new_dir.name} already exists at the destination")
    if new_dir.is_relative_to(old_dir):
        raise PortableError("A package cannot be moved inside itself")
    current = read_manifest(old_dir)
    if current.status != "native" or current.digest != (model.portable or {}).get("digest"):
        raise StaleRevision(f"{_rel(old_dir)}/{MANIFEST_NAME} changed outside curAItor; rescan before moving")
    new_dir.parent.mkdir(parents=True, exist_ok=True)
    updated = model.model_copy(deep=True)
    updated.preservation = _rebase_preservation(model.preservation, _rel(old_dir), _rel(new_dir))
    updated.filename = new_dir.name
    updated.relative_path = _rel(new_dir)
    _move(old_dir, new_dir)
    try:
        write_model_sidecar(updated)
    except BaseException:
        try:
            os.rename(new_dir, old_dir)
        except OSError:
            raise PortableError(f"Move failed and could not be reverted; the package is now at {_rel(new_dir)}")
        raise
    for name in type(model).model_fields:
        setattr(model, name, getattr(updated, name))
    return []


def relocate_bundle(model: ModelMetadata, new_anchor: Path) -> list[str]:
    """Move a model with its metadata and assets and rewrite local references.

    A standalone file moves payload, sidecar, and assets; a package moves its whole
    directory. Returns warnings for leftovers. Callers hold the lock and save the
    catalog afterwards. ``model`` is updated only on success.
    """
    if model.kind == "package":
        return _relocate_package(model, new_anchor)
    old_payload = safe_resolve(_lib(), model.relative_path)
    new_payload = new_anchor
    if old_payload == new_payload:
        return []
    for target in (new_payload, sidecar_path(new_payload), assets_path(new_payload), marker_path(new_payload)):
        if os.path.lexists(target):
            raise PortableConflict(f"{target.name} already exists at the destination")
    current = read_sidecar(old_payload)
    if current.status != "native" or current.digest != (model.portable or {}).get("digest"):
        raise StaleRevision(f"{sidecar_path(old_payload).name} changed outside curAItor; rescan before moving")
    old_assets = assets_path(old_payload)
    if old_assets.is_symlink():
        raise PortableError("The assets directory is a symlink; refusing to move it")
    new_payload.parent.mkdir(parents=True, exist_ok=True)

    updated = model.model_copy(deep=True)
    updated.preservation = _rebase_preservation(model.preservation, _rel(old_assets), _rel(assets_path(new_payload)))
    updated.filename = new_payload.name
    updated.relative_path = _rel(new_payload)
    moved: list[tuple[Path, Path]] = []
    had_assets = old_assets.is_dir()
    try:
        if had_assets:
            _move(old_assets, assets_path(new_payload))
            moved.append((old_assets, assets_path(new_payload)))
        _move(old_payload, new_payload)
        moved.append((old_payload, new_payload))
        write_model_sidecar(updated, create=True, existing_doc=current.doc)
    except BaseException:
        remaining = []
        for src, dst in reversed(moved):
            try:
                os.rename(dst, src)
            except OSError:
                remaining.append(_rel(dst))
        if not had_assets and os.path.lexists(assets_path(new_payload)):
            try:
                _remove(assets_path(new_payload))  # created by thumbnail sync
            except OSError:
                remaining.append(_rel(assets_path(new_payload)))
        if remaining:
            raise PortableError("Move failed and could not be fully reverted; files now at: " + ", ".join(remaining))
        raise
    warnings = []
    try:
        sidecar_path(old_payload).unlink()
    except OSError as exc:
        warnings.append(f"Old sidecar {_rel(sidecar_path(old_payload))} could not be removed: {exc.strerror or exc}")
    for name in type(model).model_fields:
        setattr(model, name, getattr(updated, name))
    return warnings


def assert_deletable(model: ModelMetadata, bundle: Bundle | None = None) -> SidecarRead:
    """Refuse deletion when durable metadata on disk belongs to something else.

    The catalog is a rebuildable cache, so it alone never authorizes deleting files
    whose sidecar was replaced, corrupted, or reassigned outside curAItor. A standalone
    model with no sidecar at all may still be deleted; a package always needs its manifest.
    """
    bundle = bundle or bundle_for(model)
    current = read_document(bundle)
    owned = current.status in ("native", "future") and (current.doc or {}).get("id") == model.id
    if owned or (current.status == "missing" and model.kind != "package"):
        return current
    raise PortableConflict(f"{_rel(bundle.metadata)} does not belong to this model; nothing was deleted")


def delete_bundle(model: ModelMetadata) -> list[str]:
    """Delete a model's files, native metadata, and assets. Returns removed library paths.

    For a package, only listed members are removed; unlisted files are left and the
    directory remains if anything is still inside it.
    """
    bundle = bundle_for(model)
    removed = []
    current = assert_deletable(model, bundle)
    if model.kind == "package":
        for item in (current.doc or {}).get("files") or []:
            try:
                path = resolve_member(bundle, item["path"])
            except PortableError:
                continue
            if path.is_file():
                path.unlink()
                removed.append(_rel(path))
                _prune_empty_dirs(path.parent, bundle.root)
    elif bundle.anchor.is_file():
        bundle.anchor.unlink()
        removed.append(_rel(bundle.anchor))
    if current.status != "missing":
        if os.path.lexists(bundle.assets):
            _remove(bundle.assets)
            removed.append(_rel(bundle.assets))
        bundle.metadata.unlink(missing_ok=True)
        removed.append(_rel(bundle.metadata))
    if model.kind == "package":
        _prune_empty_dirs(bundle.root, _lib())
    return removed


# --- Staged publication ----------------------------------------------------------

def free_destination(directory: Path, filename: str) -> Path:
    """Pick a name whose payload, sidecar, assets, and marker are all unused."""
    candidate = directory / filename
    stem, suffix = Path(filename).stem, Path(filename).suffix
    counter = 1
    while any(os.path.lexists(p) for p in (candidate, sidecar_path(candidate), assets_path(candidate), marker_path(candidate))):
        candidate = directory / f"{stem}_{counter}{suffix}"
        counter += 1
    return candidate


def publish_staged_bundle(model: ModelMetadata, staged_payload: Path, staged_assets: Path | None = None) -> None:
    """Publish a verified standalone acquisition behind a ``.importing`` marker.

    The marker exists before any final-name file and is removed last, so scans
    never treat a partial bundle as a manual import. Failure removes everything
    this publication created.
    """
    dest = safe_resolve(_lib(), model.relative_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    marker = marker_path(dest)
    with metadata.metadata_write_lock:
        try:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.close(fd)
        except FileExistsError:
            raise PortableConflict(f"Another acquisition is already publishing {dest.name}")
        except OSError as exc:
            _raise_write_error(exc, marker)
        _active_markers.add(str(marker))
        created: list[Path] = []
        try:
            for target in (dest, sidecar_path(dest), assets_path(dest)):
                if os.path.lexists(target):
                    raise PortableConflict(f"{target.name} already exists; refusing to replace a completed download")
            created.append(assets_path(dest))  # thumbnail sync may create it as well
            if staged_assets is not None and staged_assets.is_dir():
                _move(staged_assets, assets_path(dest))
            model.portable = {}
            write_model_sidecar(model, create=True)
            created.append(sidecar_path(dest))
            _move(staged_payload, dest)
            created.append(dest)
            metadata.save_model(model)
            metadata.rebuild_index()
        except BaseException:
            for path in reversed(created):
                try:
                    if os.path.lexists(path):
                        _remove(path)
                except OSError:
                    logger.exception("Could not remove %s after failed publication", path)
            model.portable = None
            raise
        finally:
            _active_markers.discard(str(marker))
            marker.unlink(missing_ok=True)


# --- Scanning ----------------------------------------------------------------

@dataclass
class PayloadState:
    path: Path  # payload file or package directory
    relative_path: str
    size: int
    sidecar: SidecarRead  # sidecar or manifest classification
    kind: str = "file"

    @property
    def bundle(self) -> Bundle:
        return package_bundle(self.path) if self.kind == "package" else file_bundle(self.path)


@dataclass
class ScanState:
    payloads: list[PayloadState] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)
    duplicate_ids: set[str] = field(default_factory=set)


def _issue(kind: str, path: str, message: str, **extra) -> dict:
    return {"type": kind, "path": path, "message": message, **extra}


def _inspect_package(directory: Path, read: SidecarRead, state: ScanState) -> int:
    """Report missing members, nested metadata, and unlisted model files. Returns size."""
    bundle = package_bundle(directory)
    listed = set()
    size = 0
    for item in read.doc.get("files") or []:
        listed.add(item.get("path"))
        try:
            path = resolve_member(bundle, item["path"])
        except (PortableError, KeyError) as exc:
            state.issues.append(_issue("unsafe-member", _rel(directory), str(exc)))
            continue
        if path.is_file():
            size += path.stat().st_size
        else:
            state.issues.append(_issue("missing-member", f"{_rel(directory)}/{item['path']}",
                                       "Package member is missing; variants that need it are incomplete",
                                       package=_rel(directory)))
    for dirpath, dirs, files in os.walk(directory):
        current = Path(dirpath)
        dirs[:] = [d for d in dirs if not (current == directory and d == PACKAGE_ASSETS)]
        for name in files:
            path = current / name
            relative = str(path.relative_to(directory))
            if current != directory and name == MANIFEST_NAME:
                nested = read_manifest(current)
                if nested.status in ("native", "future") or (nested.doc or {}).get("schema") == SCHEMA:
                    state.issues.append(_issue("nested-package", _rel(path),
                                               "Packages cannot contain other packages; resolve the boundary"))
            elif is_sidecar_name(name):
                nested = read_sidecar(path.with_name(name[: -len(".json")]))
                if nested.status in ("native", "future"):
                    state.issues.append(_issue("sidecar-in-package", _rel(path),
                                               "A standalone sidecar sits inside a package; the manifest is the authority"))
            elif (relative not in listed and Path(name).suffix.lower() in config.MODEL_EXTENSIONS
                  and not (current == directory and name == MANIFEST_NAME)):
                state.issues.append(_issue("unlisted-file", _rel(path),
                                           "Model file inside a package is not listed in its manifest",
                                           package=_rel(directory)))
    return size


def scan_state() -> ScanState:
    """Read sidecars, manifests, and markers without hashing weights or using the network."""
    root = _lib()
    state = ScanState()
    if not root.exists():
        return state
    for dirpath, dirs, files in os.walk(root):
        directory = Path(dirpath)
        names = set(files)
        if MANIFEST_NAME in names and directory != root:
            manifest = read_manifest(directory)
            if manifest.status in ("native", "future"):
                size = _inspect_package(directory, manifest, state)
                state.payloads.append(PayloadState(directory, _rel(directory), size, manifest, "package"))
                if manifest.status == "future":
                    state.issues.append(_issue("future-schema", _rel(directory / MANIFEST_NAME), manifest.errors[0]))
                dirs[:] = []
                continue
            if (manifest.doc or {}).get("schema") == SCHEMA:
                # Our manifest, but invalid: leave it and its members untouched.
                state.issues.append(_issue("invalid-manifest", _rel(directory / MANIFEST_NAME),
                                           "; ".join(manifest.errors) or "Manifest cannot be used"))
                dirs[:] = []
                continue
            # An unrelated publisher model.json: scan the directory normally.
        dirs[:] = [d for d in dirs if d != config.METADATA_DIR_NAME and not (
            d.endswith(ASSETS_SUFFIX) and (d[: -len(ASSETS_SUFFIX)] in names
                                           or d[: -len(ASSETS_SUFFIX)] + ".json" in names))]
        for name in sorted(files):
            path = directory / name
            if name.endswith(MARKER_SUFFIX):
                payload_name = name[: -len(MARKER_SUFFIX)]
                if Path(payload_name).suffix.lower() in config.MODEL_EXTENSIONS and str(path) not in _active_markers:
                    state.issues.append(_issue("incomplete-acquisition", _rel(directory / payload_name),
                                               "An acquisition stopped before publication finished; its files are ignored until resolved"))
                continue
            if is_sidecar_name(name):
                payload_name = name[: -len(".json")]
                if payload_name not in names and payload_name + MARKER_SUFFIX not in names:
                    orphan = read_sidecar(directory / payload_name)
                    if orphan.status in ("native", "future") or (orphan.doc or {}).get("schema") == SCHEMA:
                        state.issues.append(_issue("orphan-sidecar", _rel(path),
                                                   "Sidecar has no payload; relink it or restore the file",
                                                   id=(orphan.doc or {}).get("id")))
                continue
            if Path(name).suffix.lower() not in config.MODEL_EXTENSIONS or path.is_symlink():
                continue
            if name + MARKER_SUFFIX in names:
                continue
            sidecar = read_sidecar(path)
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            rel = _rel(path)
            state.payloads.append(PayloadState(path, rel, size, sidecar))
            if sidecar.status in ("invalid", "foreign", "unreadable"):
                state.issues.append(_issue(f"{sidecar.status}-sidecar", _rel(sidecar_path(path)),
                                           "; ".join(sidecar.errors) or "Sidecar cannot be used",
                                           payload=rel))
            elif sidecar.status == "future":
                state.issues.append(_issue("future-schema", _rel(sidecar_path(path)), sidecar.errors[0], payload=rel))
    by_id = defaultdict(list)
    for item in state.payloads:
        if item.sidecar.status in ("native", "future"):
            by_id[item.sidecar.doc.get("id")].append(item.relative_path)
    for model_id, paths in by_id.items():
        if len(paths) > 1:
            state.duplicate_ids.add(model_id)
            state.issues.append(_issue("duplicate-id", paths[0], "The same model ID appears at several locations; "
                                       "records were not merged", id=model_id, paths=paths))
    return state


def enclosing_package(path: Path) -> Path | None:
    """The package directory containing ``path``, if any (native or future manifest)."""
    root = _lib().resolve()
    directory = path.parent
    while directory != root and directory.is_relative_to(root):
        if (directory / MANIFEST_NAME).is_file() and read_manifest(directory).status in ("native", "future"):
            return directory
        directory = directory.parent
    return None


# --- Import and rebuild ----------------------------------------------------------

def model_from_document(read: SidecarRead, bundle: Bundle, relative_path: str,
                        existing: ModelMetadata | None = None) -> ModelMetadata:
    try:
        fields = model_fields_from_document(read.doc, relative_path)
        model = ModelMetadata(**fields)
    except (KeyError, TypeError, IndexError, ValueError) as exc:
        raise PortableError(f"Cannot read metadata from {bundle.metadata.name}: {exc}") from exc
    if model.kind == "file":
        try:
            model.size = bundle.anchor.stat().st_size
        except OSError:
            pass
    model.portable = {"digest": read.digest}
    if read.status == "future":
        model.portable["read_only"] = True
    snapshot_ref = supporting_ref(read.doc, "archive-manifest")
    if snapshot_ref:
        try:
            model.archive_snapshot = json.loads(resolve_asset(bundle, snapshot_ref).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Archive snapshot for %s is unavailable: %s", model.id, exc)
    thumbnail_ref = supporting_ref(read.doc, "thumbnail")
    if thumbnail_ref:
        try:
            data = resolve_asset(bundle, thumbnail_ref).read_bytes()
            metadata.THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
            target = metadata.THUMBNAILS_DIR / f"{model.id}.webp"
            if not target.is_file() or target.read_bytes() != data:
                target.write_bytes(data)
            model.thumbnail = f"thumbnails/{model.id}.webp"
        except (OSError, PortableError) as exc:
            logger.warning("Thumbnail for %s is unavailable: %s", model.id, exc)
    clip_ref = supporting_ref(read.doc, "thumbnail-video")
    suffix = Path(clip_ref).suffix.lower() if clip_ref else None
    if suffix in CLIP_MEDIA_TYPES:
        try:
            data = resolve_asset(bundle, clip_ref).read_bytes()
            metadata.THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
            target = metadata.THUMBNAILS_DIR / f"{model.id}{suffix}"
            if not target.is_file() or target.read_bytes() != data:
                target.write_bytes(data)
            model.thumbnail_video = f"thumbnails/{model.id}{suffix}"
        except (OSError, PortableError) as exc:
            logger.warning("Thumbnail clip for %s is unavailable: %s", model.id, exc)
    if existing is not None:
        model.archive_manifest_path = existing.archive_manifest_path
        if (existing.verification and model.verification
                and existing.verification.get("recorded") == model.verification.get("recorded")):
            # Same running catalog: carry the current status; freshness checks still apply.
            model.verification["current"] = existing.verification.get("current") or "unverified"
        if model.kind == "package" and existing.package:
            old = {f["id"]: f.get("verification") for f in existing.package.get("files") or []}
            carried = {member_id: status for member_id, status in (existing.package.get("current") or {}).items()
                       if any(f["id"] == member_id and f.get("verification") == old.get(member_id)
                              for f in model.package["files"])}
            if carried:
                model.package["current"] = carried
    return model


def model_from_sidecar(read: SidecarRead, payload: Path, relative_path: str,
                       existing: ModelMetadata | None = None) -> ModelMetadata:
    return model_from_document(read, file_bundle(payload), relative_path, existing)


def _materialize(item: PayloadState, by_id: dict, by_path: dict) -> tuple[str, ModelMetadata | None]:
    doc_id = item.sidecar.doc.get("id")
    existing = by_id.get(doc_id)
    owner = by_path.get(item.relative_path)
    if owner is not None and owner.id != doc_id:
        raise PortableConflict(f"{item.relative_path} is cataloged as a different model ({owner.id}); resolve before importing")
    if existing is not None and existing.relative_path != item.relative_path:
        if (_lib() / existing.relative_path).exists():
            raise PortableConflict(f"Model {doc_id} is already cataloged at {existing.relative_path}, which still exists")
        kind = "relocated"
    elif existing is not None:
        if existing.portable and existing.portable.get("digest") == item.sidecar.digest:
            return "unchanged", existing
        kind = "updated"
    else:
        kind = "imported"
    return kind, model_from_document(item.sidecar, item.bundle, item.relative_path, existing)


def _ensure_categories(category_ids: set[str]) -> list[str]:
    categories = metadata.load_categories()
    known = {c.id for c in categories}
    added = []
    for category_id in sorted(category_ids - known):
        if not category_id:
            continue
        categories.append(CategoryDefinition(id=category_id, label=category_id.replace("_", " ").replace("-", " ").title(),
                                             description="Restored from portable model metadata"))
        added.append(category_id)
    if added:
        metadata.save_categories(categories)
        for category_id in added:
            try:
                safe_resolve(_lib(), category_id).mkdir(parents=True, exist_ok=True)
            except (OSError, ValueError):
                pass
    return added


def import_payload_sidecar(relative_path: str) -> ModelMetadata | None:
    """Catalog one payload from its sidecar. Returns None for a bare payload."""
    payload = safe_resolve(_lib(), relative_path)
    package = enclosing_package(payload)
    if package is not None:
        raise PortableConflict(f"{relative_path} belongs to the package at {_rel(package)}; it is not a separate model")
    if payload.is_dir():
        read = read_manifest(payload)
        if read.status not in ("native", "future"):
            raise PortableConflict(f"{relative_path} is a folder without a usable package manifest")
        bundle_kind = "package"
    else:
        read = read_sidecar(payload)
        bundle_kind = "file"
    if read.status == "missing":
        return None
    if read.status not in ("native", "future"):
        raise PortableConflict(f"{sidecar_path(payload).name} is {read.status}: {'; '.join(read.errors)}. "
                               "It was left untouched; repair or move it before cataloging")
    with metadata.metadata_write_lock:
        # No library walk per file: a second copy of a cataloged ID is rejected by
        # _materialize because the first copy's path still exists.
        models = metadata.load_all_models()
        state = PayloadState(payload, relative_path, 0 if bundle_kind == "package" else payload.stat().st_size,
                             read, bundle_kind)
        _kind, model = _materialize(state, {m.id: m for m in models}, {m.relative_path: m for m in models})
        metadata.save_model(model)
        _ensure_categories({model.category})
        metadata.rebuild_index()
    return model


def rebuild_catalog(dry_run: bool = False) -> dict:
    """Materialize catalog records from native sidecars without fetching or hashing."""
    result = {"dry_run": dry_run, "imported": 0, "updated": 0, "relocated": 0, "unchanged": 0,
              "categories_added": [], "issues": [], "conflicts": []}
    with metadata.metadata_write_lock:
        state = scan_state()
        result["issues"] = list(state.issues)
        models = metadata.load_all_models()
        by_id = {m.id: m for m in models}
        by_path = {m.relative_path: m for m in models}
        seen = set()
        categories = set()
        for item in state.payloads:
            if item.sidecar.status not in ("native", "future"):
                continue
            doc_id = item.sidecar.doc.get("id")
            seen.add(doc_id)
            if doc_id in state.duplicate_ids:
                continue
            try:
                kind, model = _materialize(item, by_id, by_path)
            except PortableError as exc:
                result["conflicts"].append({"path": item.relative_path, "id": doc_id, "error": str(exc)})
                continue
            result[kind] += 1
            if kind == "unchanged":
                continue
            categories.add(model.category)
            if not dry_run:
                metadata.save_model(model)
        result["restored"] = []
        for model in models:
            if not model.portable or model.id in seen:
                continue
            if not (_lib() / model.relative_path).exists():
                result["issues"].append(_issue("missing-payload", model.relative_path,
                                               "Cataloged portable model is missing from disk", id=model.id))
                continue
            bundle = bundle_for(model)
            current = read_document(bundle)
            if current.status != "missing":
                continue  # invalid/foreign/duplicate metadata is reported by the scan, never replaced
            # The payload is tracked but its sidecar/manifest was deleted. Recreate it from the
            # catalog record: create-only, so nothing that exists can be overwritten.
            if dry_run or model.portable.get("read_only"):
                result["issues"].append(_issue("missing-sidecar", _rel(bundle.metadata),
                                               "Portable metadata is missing; rebuild recreates it from the catalog",
                                               id=model.id))
                continue
            try:
                write_model_sidecar(model, create=True)
                metadata.save_model(model)
                result["restored"].append(_rel(bundle.metadata))
            except PortableError as exc:
                result["issues"].append(_issue("missing-sidecar", _rel(bundle.metadata),
                                               f"Portable metadata is missing and could not be recreated: {exc}",
                                               id=model.id))
        if dry_run:
            known = {c.id for c in metadata.load_categories()}
            result["categories_added"] = sorted(c for c in categories - known if c)
        else:
            result["categories_added"] = _ensure_categories(categories)
            metadata.rebuild_index()
    return result


# --- Export / adoption -------------------------------------------------------------

def _asset_destination(path: str, model_id: str, used: set[str]) -> str:
    parts = PurePosixPath(path).parts
    prefix = (config.METADATA_DIR_NAME, "supporting", model_id)
    if parts[:3] == prefix and len(parts) > 4:
        relative = PurePosixPath(*parts[4:])  # drop the capture generation
    elif parts[:3] == prefix and len(parts) > 3:
        relative = PurePosixPath(*parts[3:])
    else:
        relative = PurePosixPath(parts[-1])
    candidate = str(PurePosixPath("source") / relative)
    counter = 1
    while candidate in used:
        candidate = str(PurePosixPath("source") / relative.parent / f"{relative.stem}-{counter}{relative.suffix}")
        counter += 1
    used.add(candidate)
    return candidate


def _export_plan(model: ModelMetadata) -> dict:
    from .preservation import preservation_view
    payload = safe_resolve(_lib(), model.relative_path)
    if payload.is_symlink() or not payload.is_file():
        raise PortableError("Payload is missing from the library")
    existing = read_sidecar(payload)
    if existing.exists:
        hint = " Rebuild adopts a native sidecar." if existing.status == "native" else ""
        raise PortableConflict(f"{sidecar_path(payload).name} already exists ({existing.status}); it was not overwritten.{hint}")
    for target in (assets_path(payload), marker_path(payload)):
        if os.path.lexists(target):
            raise PortableConflict(f"{target.name} already exists; resolve it before exporting")
    assets_rel = _rel(assets_path(payload))
    copies: list[tuple[Path | bytes, str, dict]] = []
    used: set[str] = set()
    preservation = None
    if model.preservation:
        preservation = json.loads(json.dumps(model.preservation))
        for item in preservation.get("files") or []:
            if item.get("status") != "captured" or not item.get("path"):
                continue
            try:
                source = safe_resolve(_lib(), item["path"])
            except ValueError:
                source = None
            if source is None or not source.is_file():
                item.update(status="unavailable", reason="Missing from the catalog's supporting store at export")
                item.pop("path", None)
                continue
            destination = _asset_destination(item["path"], model.id, used)
            copies.append((source, destination, item))
            item["path"] = f"{assets_rel}/{destination}"
    elif model.archive_snapshot and model.archive_manifest_path:
        view = preservation_view(model) or {}
        preservation = {key: value for key, value in view.items()
                        if key not in ("settings_markdown", "training_markdown", "permissions_markdown")}
        manifest_dir = safe_resolve(_lib(), model.archive_manifest_path).parent
        files = []
        for item in view.get("files") or []:
            item = {k: v for k, v in item.items() if k != "origin"}
            try:
                relative = str(check_relative(item.get("path") or ""))
                source = safe_resolve(manifest_dir, relative)
            except ValueError:
                source = None
            if source is None or not source.is_file():
                item.update(status="unavailable", reason="Missing from the archive directory at export")
                item.pop("path", None)
            else:
                destination = "archive/" + relative
                used.add(destination)
                copies.append((source, destination, item))
                item["path"] = f"{assets_rel}/{destination}"
            files.append(item)
        preservation["files"] = files
    if model.archive_snapshot:
        preservation = preservation or {"files": []}
        record = {"kind": "archive-manifest", "label": "Original archive manifest", "status": "captured",
                  "path": f"{assets_rel}/{ARCHIVE_MANIFEST_ASSET}"}
        preservation["files"].append(record)
        copies.append((json.dumps(model.archive_snapshot, ensure_ascii=False, indent=2).encode("utf-8") + b"\n",
                       ARCHIVE_MANIFEST_ASSET, record))
    return {"payload": payload, "copies": copies, "preservation": preservation}


def _export_one(model: ModelMetadata, plan: dict) -> ModelMetadata:
    payload = plan["payload"]
    assets = assets_path(payload)
    stage = transfers_dir() / f"export-{uuid.uuid4().hex}"
    created_assets = False
    created_sidecar = None
    try:
        for source, destination, record in plan["copies"]:
            data = source if isinstance(source, bytes) else source.read_bytes()
            data, changed = sanitize_bytes(destination, data)
            target = stage / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if changed:
                record["sanitized"] = True
                record["size"] = len(data)
                record.pop("sha256", None)
        if plan["copies"]:
            _move(stage, assets)
            created_assets = True
        exported = model.model_copy(deep=True)
        exported.preservation = plan["preservation"]
        exported.portable = {}
        created_assets = created_assets or not os.path.lexists(assets)
        write_model_sidecar(exported, create=True)
        created_sidecar = exported.portable["digest"]
        written = read_sidecar(payload)
        for entry in written.doc.get("supporting") or []:
            if entry.get("status") == "available" and not resolve_asset(file_bundle(payload), entry["path"]).is_file():
                raise PortableError(f"Exported reference {entry['path']} is missing")
        metadata.save_model(exported)
        return exported
    except BaseException:
        if created_sidecar and read_sidecar(payload).digest == created_sidecar:
            sidecar_path(payload).unlink(missing_ok=True)
        if created_assets and os.path.lexists(assets):
            _remove(assets)
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def export_catalog(dry_run: bool = True) -> dict:
    """Publish independent portable records for legacy catalog entries.

    Copies supporting assets beside each model and leaves the old catalog
    and source assets intact. Never relocates weights or overwrites metadata.
    """
    result = {"dry_run": dry_run, "exported": 0, "already_portable": 0, "planned": [],
              "conflicts": [], "errors": []}
    with metadata.metadata_write_lock:
        for model in sorted(metadata.load_all_models(), key=lambda m: m.relative_path):
            if model.portable:
                result["already_portable"] += 1
                continue
            try:
                plan = _export_plan(model)
            except PortableConflict as exc:
                result["conflicts"].append({"id": model.id, "path": model.relative_path, "error": str(exc)})
                continue
            except (PortableError, ValueError, OSError) as exc:
                result["errors"].append({"id": model.id, "path": model.relative_path, "error": str(exc)})
                continue
            if dry_run:
                result["planned"].append({"id": model.id, "path": model.relative_path,
                                          "sidecar": _rel(sidecar_path(plan["payload"])),
                                          "assets": len(plan["copies"])})
                continue
            try:
                _export_one(model, plan)
                result["exported"] += 1
            except (PortableError, ValueError, OSError) as exc:
                result["errors"].append({"id": model.id, "path": model.relative_path, "error": str(exc)})
        if result["exported"]:
            metadata.rebuild_index()
    return result


def adopt_model(model_id: str) -> ModelMetadata:
    """Export one catalog-only model: publish its sidecar and copy its material beside it.

    Same path as the library-wide export, scoped to one model. Weights never move and
    the catalog's original source assets are left intact.
    """
    with metadata.metadata_write_lock:
        model = metadata.load_model(model_id)
        if model is None:
            raise ValueError("Model not found")
        if model.portable:
            return model
        exported = _export_one(model, _export_plan(model))
        metadata.rebuild_index()
        return exported


def unadopt_model(legacy: ModelMetadata) -> None:
    """Undo ``adopt_model`` after a failed refresh: the model returns to catalog-only.

    Removes only what the adoption published (verified by the sidecar's model ID) and
    restores the previous catalog record; the catalog's own source assets were never moved.
    """
    with metadata.metadata_write_lock:
        payload = safe_resolve(_lib(), legacy.relative_path)
        current = read_sidecar(payload)
        if current.status == "native" and (current.doc or {}).get("id") == legacy.id:
            sidecar_path(payload).unlink(missing_ok=True)
            if os.path.lexists(assets_path(payload)):
                _remove(assets_path(payload))
        metadata.save_model(legacy)
        metadata.rebuild_index()
