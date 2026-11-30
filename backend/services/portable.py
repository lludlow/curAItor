"""Portable model metadata: sidecar format, validation, containment, and redaction.

A standalone payload ``<name>`` carries its durable metadata in ``<name>.json`` and
optional supporting material in ``<name>.assets/``. The sidecar is authoritative;
``.curaitor`` holds a catalog projection that can be rebuilt from sidecars alone.

This module knows nothing about the catalog store. ``portable_catalog`` connects it
to library operations.
"""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import jsonschema

from .. import config

SCHEMA = "portable-model"
SCHEMA_VERSION = 1
SIDECAR_SUFFIX = ".json"
ASSETS_SUFFIX = ".assets"
MARKER_SUFFIX = ".importing"
MANIFEST_NAME = "model.json"
PACKAGE_ASSETS = MANIFEST_NAME + ASSETS_SUFFIX
RELATIONSHIP_BASES = {"publisher", "user-selected"}
PRIMARY_SOURCE = "primary"
PAYLOAD_FILE_ID = "payload"
CARD_ROLES = {"thumbnail", "thumbnail-video"}  # catalog card images, not source material
FILE_ROLES = {"weights", "vision-projector", "config", "tokenizer", "chat-template",
              "shard-index", "license", "other"}
VERIFICATION_STATUSES = {"verified", "mismatch", "unverified", "no-published-hash"}
REDACTED = "[redacted]"
REDACTED_PATH = "[redacted-path]"


class PortableError(ValueError):
    """A portable-metadata failure that should reach the user with a clear status."""
    status = 422


class PortableConflict(PortableError):
    status = 409


class StaleRevision(PortableConflict):
    pass


class ReadOnlyLibrary(PortableError):
    status = 409


# --- Paths -----------------------------------------------------------------

def sidecar_path(payload: Path) -> Path:
    return payload.with_name(payload.name + SIDECAR_SUFFIX)


def assets_path(payload: Path) -> Path:
    return payload.with_name(payload.name + ASSETS_SUFFIX)


def marker_path(payload: Path) -> Path:
    return payload.with_name(payload.name + MARKER_SUFFIX)


def payload_for_sidecar(sidecar: Path) -> Path:
    return sidecar.with_name(sidecar.name[: -len(SIDECAR_SUFFIX)])


def is_sidecar_name(name: str) -> bool:
    """``x.safetensors.json`` pairs with a payload; ``model.safetensors.index.json`` does not."""
    if not name.endswith(SIDECAR_SUFFIX):
        return False
    return PurePosixPath(name[: -len(SIDECAR_SUFFIX)]).suffix.lower() in config.MODEL_EXTENSIONS


def check_relative(reference: str) -> PurePosixPath:
    """Lexical containment: relative POSIX paths without traversal or drive letters."""
    if not isinstance(reference, str) or not reference or "\x00" in reference or "\\" in reference:
        raise PortableError(f"Invalid local reference: {reference!r}")
    path = PurePosixPath(reference)
    if path.is_absolute() or re.match(r"^[A-Za-z]:", reference) or any(p in ("..", "") for p in reference.split("/")):
        raise PortableError(f"Local reference escapes its boundary: {reference!r}")
    if any(part == "." for part in path.parts):
        raise PortableError(f"Local reference is not normalized: {reference!r}")
    return path


@dataclass(frozen=True)
class Bundle:
    """Where a model's metadata, assets, and references live.

    A standalone file anchors on its payload; references resolve against the
    payload's directory. A package anchors on its directory, which is also the
    reference root.
    """
    kind: str  # "file" | "package"
    anchor: Path  # payload file or package directory (the catalog relative_path)
    root: Path  # directory that local references resolve against
    metadata: Path  # <payload>.json or <dir>/model.json
    assets: Path  # <payload>.assets or <dir>/model.json.assets

    @property
    def assets_name(self) -> str:
        return self.assets.name


def file_bundle(payload: Path) -> Bundle:
    return Bundle("file", payload, payload.parent, sidecar_path(payload), assets_path(payload))


def package_bundle(directory: Path) -> Bundle:
    return Bundle("package", directory, directory, directory / MANIFEST_NAME, directory / PACKAGE_ASSETS)


def asset_reference_ok(assets_name: str, reference: str) -> bool:
    try:
        path = check_relative(reference)
    except PortableError:
        return False
    return len(path.parts) > 1 and path.parts[0] == assets_name


def _contained(root: Path, target: Path) -> Path:
    resolved = target.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise PortableError(f"Reference escapes its boundary: {target.name}")
    return resolved


def resolve_asset(bundle: Bundle, reference: str) -> Path:
    """Resolve a supporting reference into the bundle's exact assets directory.

    Rejects traversal, references outside the assets directory, and symlinks that
    escape it (including a symlinked assets directory or parent).
    """
    if not asset_reference_ok(bundle.assets_name, reference):
        raise PortableError(f"Supporting reference must stay inside {bundle.assets_name}/: {reference!r}")
    if bundle.assets.is_symlink():
        raise PortableError("The assets directory is a symlink; refusing to follow it")
    resolved = (bundle.root / reference).resolve()
    if not resolved.is_relative_to(bundle.assets.resolve()) or resolved == bundle.assets.resolve():
        raise PortableError(f"Supporting reference escapes its assets directory: {reference!r}")
    return resolved


def check_member_path(reference: str) -> PurePosixPath:
    """A package member path: relative, contained, and not aliasing metadata or assets."""
    path = check_relative(reference)
    if path.parts[0] in (MANIFEST_NAME, PACKAGE_ASSETS) or path.parts[0] == config.METADATA_DIR_NAME:
        raise PortableError(f"Member path {reference!r} collides with package metadata")
    if path.name.endswith(MARKER_SUFFIX):
        raise PortableError(f"Member path {reference!r} uses a reserved suffix")
    return path


def resolve_member(bundle: Bundle, reference: str) -> Path:
    """Resolve a package member, rejecting symlinks that escape the package."""
    check_member_path(reference)
    return _contained(bundle.root, bundle.root / reference)


# --- Redaction -------------------------------------------------------------

_SECRET_KEYS = {"authorization", "proxy-authorization", "cookie", "set-cookie", "api_key", "apikey",
                "api-key", "x-api-key", "access_token", "refresh_token", "token", "auth_token",
                "password", "passwd", "secret", "client_secret", "private_key", "bearer"}
_SECRET_PARAMS = {"token", "access_token", "auth", "auth_token", "api_key", "apikey", "key", "sig",
                  "signature", "password", "secret", "expires", "policy", "key-pair-id", "se", "sp",
                  "sv", "sr", "st", "skoid", "sktid", "credential", "security-token"}
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.I)
_PATH_ROOTS = ("Users", "home", "Volumes", "mnt", "media", "private", "root", "srv", "library", "hosts", "data", "share")
_POSIX_PATH_RE = re.compile(r"(?<![\w/:.~-])/(?:%s)/[^\s\"'<>|]*" % "|".join(_PATH_ROOTS))
_WINDOWS_PATH_RE = re.compile(r"(?<![\w])[A-Za-z]:\\[^\s\"'<>|]*")
_UNC_PATH_RE = re.compile(r"(?<![\w\\])\\\\[\w.$-]+\\[^\s\"'<>|]*")


def _scrub_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        kept = [(k, v) for k, v in pairs
                if k.lower() not in _SECRET_PARAMS and not k.lower().startswith(("x-amz-", "x-goog-"))]
        if len(kept) != len(pairs):
            query = urlencode(kept)
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _scrub_text(text: str) -> str:
    text = _URL_RE.sub(lambda m: _scrub_url(m.group(0)), text)
    machine_roots = {str(config.LIBRARY_PATH), str(config.HOSTS_ROOT), str(Path.home())}
    for root in sorted(machine_roots, key=len, reverse=True):
        if len(root) > 1:
            text = text.replace(root, REDACTED_PATH)
    text = _POSIX_PATH_RE.sub(REDACTED_PATH, text)
    text = _WINDOWS_PATH_RE.sub(REDACTED_PATH, text)
    return _UNC_PATH_RE.sub(REDACTED_PATH, text)


def sanitize(value):
    """Return ``(clean_value, changed)`` with credentials and machine paths removed."""
    if isinstance(value, dict):
        changed = False
        out = {}
        for key, item in value.items():
            if isinstance(key, str) and key.lower() in _SECRET_KEYS and item not in (None, "", REDACTED):
                out[key] = REDACTED
                changed = True
                continue
            out[key], item_changed = sanitize(item)
            changed |= item_changed
        return out, changed
    if isinstance(value, list):
        changed = False
        out = []
        for item in value:
            clean, item_changed = sanitize(item)
            out.append(clean)
            changed |= item_changed
        return out, changed
    if isinstance(value, str):
        clean = _scrub_text(value)
        return clean, clean != value
    return value, False


_TEXT_SUFFIXES = {".html", ".htm", ".md", ".txt", ".yaml", ".yml", ".jinja", ".jinja2", ".csv", ".info"}


def sanitize_bytes(name: str, data: bytes) -> tuple[bytes, bool]:
    """Sanitize a portable asset copy. Binary data is copied unchanged."""
    suffix = PurePosixPath(name).suffix.lower()
    if suffix == ".json":
        try:
            parsed = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            parsed = None
        if parsed is not None:
            clean, changed = sanitize(parsed)
            if changed:
                return (json.dumps(clean, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), True
            return data, False
        suffix = ".txt"
    if suffix in _TEXT_SUFFIXES:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return data, False
        clean = _scrub_text(text)
        return (clean.encode("utf-8"), True) if clean != text else (data, False)
    return data, False


# --- Reading and validation --------------------------------------------------

@lru_cache(maxsize=1)
def _validator():
    schema = json.loads((Path(__file__).resolve().parent.parent / "schemas" / "portable-model.schema.json").read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _validate_variants(doc: dict) -> list[str]:
    errors = []
    by_id = {f["id"]: f for f in doc["files"]}
    variant_ids = [v["id"] for v in doc.get("variants") or []]
    if len(variant_ids) != len(set(variant_ids)):
        errors.append("variants: IDs must be unique")
    for variant in doc.get("variants") or []:
        label = f"variants/{variant['id']}"
        weights = variant.get("weights") or []
        required = variant.get("required") or []
        optional = variant.get("optional") or []
        if not weights:
            errors.append(f"{label}: weights must list at least one member")
        for ref in [*weights, *required, *optional]:
            if ref not in by_id:
                errors.append(f"{label}: member {ref!r} is not in files")
        if len(set(weights) | set(required) | set(optional)) != len(weights) + len(required) + len(optional):
            errors.append(f"{label}: a member is listed more than once")
        if variant.get("entrypoint") not in set(weights) | set(required):
            errors.append(f"{label}: entrypoint must be one of its weights or required files")
        selected = set(weights) | set(required) | set(optional)
        for rel in variant.get("relationships") or []:
            if rel.get("file") not in selected:
                errors.append(f"{label}: relationship target {rel.get('file')!r} is not selected by the variant")
            if rel.get("basis") not in RELATIONSHIP_BASES:
                errors.append(f"{label}: relationship basis must be publisher or user-selected")
        # Shard ordinals are scoped to this variant's weight set.
        parted = [by_id[w] for w in weights if w in by_id and ("part" in by_id[w] or "parts" in by_id[w])]
        if parted:
            if len(parted) != len(weights):
                errors.append(f"{label}: a split weight set declares part/parts on every member")
            totals = {f.get("parts") for f in parted}
            ordinals = sorted(f.get("part") for f in parted if isinstance(f.get("part"), int))
            if len(totals) != 1 or None in totals:
                errors.append(f"{label}: shard totals are inconsistent")
            elif ordinals != list(range(1, next(iter(totals)) + 1)):
                errors.append(f"{label}: shards must be exactly 1..{next(iter(totals))}")
    # A shard belongs to exactly one weight set: every variant using it has the same weights.
    weight_sets: dict[str, frozenset] = {}
    for variant in doc.get("variants") or []:
        weights = frozenset(variant.get("weights") or [])
        for ref in weights:
            if ref in by_id and "part" in by_id[ref]:
                if weight_sets.setdefault(ref, weights) != weights:
                    errors.append(f"variants/{variant['id']}: shard {ref!r} belongs to a different weight set")
    return errors


def validate_document(doc: dict, payload_name: str | None = None) -> list[str]:
    """Schema plus semantic rules. ``payload_name`` is required for file sidecars."""
    errors = [f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}"
              for e in sorted(_validator().iter_errors(doc), key=lambda e: list(map(str, e.absolute_path)))]
    if errors:
        return errors
    files = doc["files"]
    ids = [f["id"] for f in files]
    if len(ids) != len(set(ids)):
        errors.append("files: member IDs must be unique")
    paths = [f["path"] for f in files]
    if len(paths) != len(set(paths)):
        errors.append("files: member paths must be unique")
    for item in files:
        try:
            check_member_path(item["path"]) if doc["kind"] == "package" else check_relative(item["path"])
        except PortableError as exc:
            errors.append(f"files/{item['id']}: {exc}")
        ref = item.get("source")
        if ref is not None and ref not in (doc.get("sources") or {}):
            errors.append(f"files/{item['id']}: source {ref!r} is not defined in sources")
    if doc["kind"] == "file":
        if len(files) != 1:
            errors.append("A file sidecar lists exactly one payload")
        elif payload_name is not None and files[0]["path"] != payload_name:
            errors.append(f"Sidecar payload path {files[0]['path']!r} does not match {payload_name!r}")
        assets_name = (payload_name or (files[0]["path"] if files else "")) + ASSETS_SUFFIX
    else:
        assets_name = PACKAGE_ASSETS
        errors.extend(_validate_variants(doc))
    for index, item in enumerate(doc.get("supporting") or []):
        if "path" in item and not asset_reference_ok(assets_name, item["path"]):
            errors.append(f"supporting/{index}: {item['path']!r} must stay inside {assets_name}/")
    return errors


@dataclass
class SidecarRead:
    """Classification of whatever sits at a payload's sidecar path."""
    status: str  # missing | native | future | foreign | invalid | unreadable
    doc: dict | None = None
    digest: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def exists(self) -> bool:
        return self.status != "missing"


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_sidecar(payload: Path) -> SidecarRead:
    return read_document(file_bundle(payload))


def read_manifest(directory: Path) -> SidecarRead:
    return read_document(package_bundle(directory))


def read_document(bundle: Bundle) -> SidecarRead:
    """Classify a sidecar or manifest without modifying anything.

    Foreign or malformed JSON is never treated as ours merely because of its name.
    """
    path = bundle.metadata
    if path.is_symlink():
        return SidecarRead("invalid", errors=["Sidecar is a symlink; refusing to follow it"])
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return SidecarRead("missing")
    except OSError as exc:
        return SidecarRead("unreadable", errors=[f"Cannot read sidecar: {exc.strerror or exc}"])
    digest = digest_bytes(data)
    try:
        doc = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return SidecarRead("invalid", digest=digest, errors=[f"Malformed JSON: {exc}"])
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return SidecarRead("foreign", doc=doc if isinstance(doc, dict) else None, digest=digest,
                           errors=["JSON at the sidecar path is not portable-model metadata"])
    version = doc.get("schema_version")
    if isinstance(version, int) and not isinstance(version, bool) and version > SCHEMA_VERSION:
        return SidecarRead("future", doc=doc, digest=digest,
                           errors=[f"Schema version {version} is newer than supported version {SCHEMA_VERSION}; read-only"])
    if doc.get("kind") != bundle.kind:
        return SidecarRead("invalid", doc=doc, digest=digest,
                           errors=[f"Expected kind {bundle.kind!r} at {path.name}, found {doc.get('kind')!r}"])
    errors = validate_document(doc, bundle.anchor.name if bundle.kind == "file" else None)
    if errors:
        return SidecarRead("invalid", doc=doc, digest=digest, errors=errors)
    return SidecarRead("native", doc=doc, digest=digest)


# --- Writing ---------------------------------------------------------------

def _raise_write_error(exc: OSError, path: Path):
    if exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM):
        raise ReadOnlyLibrary(f"The library is not writable; metadata was not saved ({path.name})") from exc
    raise PortableError(f"Could not write metadata {path.name}: {exc.strerror or exc}") from exc


def encode_document(doc: dict) -> bytes:
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_sidecar(payload: Path, doc: dict, expected_digest: str | None, *, create: bool = False) -> str:
    return write_document(file_bundle(payload), doc, expected_digest, create=create)


def write_document(bundle: Bundle, doc: dict, expected_digest: str | None, *, create: bool = False) -> str:
    """Atomically publish a sidecar or manifest, rejecting stale revisions. Returns the digest.

    ``expected_digest`` is the digest of the revision the caller last observed.
    ``create`` requires the document to be absent. Callers must serialize writes.
    """
    path = bundle.metadata
    current = read_document(bundle)
    if create:
        if current.exists:
            raise PortableConflict(f"{path.name} already exists; refusing to overwrite it")
    else:
        if current.status in ("foreign", "invalid", "future", "unreadable"):
            raise PortableConflict(f"{path.name} is not writable portable metadata ({current.status}); it was left untouched")
        if current.digest != expected_digest:
            raise StaleRevision(f"{path.name} changed outside curAItor; rescan the library to load it before editing")
    errors = validate_document(doc, bundle.anchor.name if bundle.kind == "file" else None)
    if errors:
        raise PortableError("Refusing to write invalid portable metadata: " + "; ".join(errors[:5]))
    data = encode_document(doc)
    try:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    except OSError as exc:
        _raise_write_error(exc, path)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        if create:
            # Never replace a sidecar that appeared after the check.
            os.link(tmp, path)
            os.unlink(tmp)
        else:
            os.replace(tmp, path)
    except FileExistsError:
        os.unlink(tmp)
        raise PortableConflict(f"{path.name} appeared during publication; refusing to overwrite it")
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        _raise_write_error(exc, path)
    return digest_bytes(data)


# --- Mapping between documents and catalog records ----------------------------

_SOURCE_FIELDS = ("provider", "url", "repo_id", "commit", "model_id", "version_id", "downloaded_at", "download_url")
_METADATA_FIELDS = ("name", "category", "description", "tags", "base_model", "notes")


def _drop_none(mapping: dict) -> dict:
    return {k: v for k, v in mapping.items() if v is not None}


def reference_base(kind: str, relative_path: str) -> str:
    """Library-relative directory that a document's local references resolve against."""
    return relative_path if kind == "package" else str(PurePosixPath(relative_path).parent)


def _join(base: str, reference: str) -> str:
    return reference if base in ("", ".") else f"{base}/{reference}"


def supporting_from_preservation(preservation: dict | None, base: str) -> list[dict]:
    """Convert library-relative capture records into document-relative supporting entries."""
    if not preservation:
        return []
    base_path = PurePosixPath(base)
    out = []
    for item in preservation.get("files") or []:
        entry = _drop_none({"role": item.get("kind"), "label": item.get("label"),
                            "origin_url": item.get("source_url") or item.get("url"),
                            "size": item.get("size"), "sha256": item.get("sha256"),
                            "verification": item.get("verification"), "sanitized": item.get("sanitized")})
        if item.get("status") == "captured" and item.get("path"):
            path = PurePosixPath(item["path"])
            if base not in ("", ".") and not path.is_relative_to(base_path):
                raise PortableError(f"Supporting file {item['path']!r} is outside the model's bundle; export it first")
            entry["path"] = str(path.relative_to(base_path)) if base not in ("", ".") else str(path)
            entry["status"] = "available"
        else:
            entry["status"] = "unavailable"
            entry["reason"] = item.get("reason") or "Not available"
        out.append(entry)
    return out


def preservation_from_document(doc: dict, base: str) -> dict | None:
    """Rebuild the catalog's capture view with library-relative paths."""
    supporting = [s for s in doc.get("supporting") or [] if s.get("role") not in CARD_ROLES]
    meta = doc.get("source_metadata") or {}
    if not supporting and not meta and not doc.get("usage"):
        return None
    files = []
    for item in supporting:
        record = _drop_none({"kind": item.get("role"), "label": item.get("label") or item.get("path"),
                             "size": item.get("size"), "sha256": item.get("sha256"),
                             "verification": item.get("verification"), "sanitized": item.get("sanitized")})
        if item.get("status") == "available" and item.get("path"):
            record["status"] = "captured"
            record["path"] = _join(base, item["path"])
            if item.get("origin_url"):
                record["source_url"] = item["origin_url"]
        else:
            record["status"] = "unavailable"
            record["reason"] = item.get("reason") or "Not available"
            if item.get("origin_url"):
                record["url"] = item["origin_url"]
        files.append(record)
    view = {"provider": meta.get("provider"), "captured_at": meta.get("captured_at"),
            "identity": meta.get("identity") or {}, "permissions": meta.get("permissions") or {},
            "verification": meta.get("capture_verification") or {}, "usage": doc.get("usage") or {},
            "files": files}
    if meta.get("generation"):
        view["generation"] = meta["generation"]
    return view


def _overlay_common(doc: dict, model, thumbnail_ref: str | None, thumbnail_video_ref: str | None = None) -> None:
    """Fields shared by sidecars and manifests: metadata, supporting, usage, extensions."""
    metadata = dict(doc.get("metadata") or {})
    metadata.update(name=model.name, category=model.category, description=model.description or "",
                    tags=list(model.tags or []), base_model=model.base_model, notes=model.notes or "",
                    overrides=sorted(set(model.overrides or [])))
    doc["metadata"] = metadata

    # The catalog's capture record carries every supporting entry except the
    # thumbnail (rebuild projects them all back into it), so regenerate the list.
    preservation = model.preservation
    supporting = supporting_from_preservation(preservation, reference_base(model.kind, model.relative_path))
    if thumbnail_ref:
        supporting.append({"role": "thumbnail", "label": "Thumbnail", "path": thumbnail_ref, "status": "available"})
    if thumbnail_video_ref:
        supporting.append({"role": "thumbnail-video", "label": "Thumbnail clip", "path": thumbnail_video_ref,
                           "status": "available"})
    if supporting:
        doc["supporting"] = supporting
    else:
        doc.pop("supporting", None)

    if preservation:
        doc["usage"] = preservation.get("usage") or {}
        doc["source_metadata"] = _drop_none({
            **(doc.get("source_metadata") or {}),
            "provider": preservation.get("provider"), "captured_at": preservation.get("captured_at"),
            "generation": preservation.get("generation"), "identity": preservation.get("identity"),
            "permissions": preservation.get("permissions"),
            "capture_verification": preservation.get("verification")})
    else:
        doc.pop("usage", None)
        doc.pop("source_metadata", None)

    extensions = dict(doc.get("extensions") or {})
    if model.group_id:
        extensions["legacy_group_id"] = model.group_id
    else:
        extensions.pop("legacy_group_id", None)
    curaitor = dict(extensions.get("curaitor") or {})
    curaitor.update(_drop_none({"created_at": model.created_at or None, "updated_at": model.updated_at or None,
                              "preview_image": model.preview_image}))
    extensions["curaitor"] = curaitor
    doc["extensions"] = extensions


def build_document(model, existing: dict | None, *, thumbnail_ref: str | None = None,
                   thumbnail_video_ref: str | None = None) -> dict:
    """Overlay a catalog record onto an existing document, preserving unknown fields."""
    if model.kind == "package":
        return build_package_document(model, existing, thumbnail_ref=thumbnail_ref,
                                      thumbnail_video_ref=thumbnail_video_ref)
    doc = copy.deepcopy(existing) if existing else {}
    doc["schema"] = SCHEMA
    doc["schema_version"] = SCHEMA_VERSION
    doc["kind"] = "file"
    doc["id"] = model.id

    sources = dict(doc.get("sources") or {})
    src = model.source
    has_identity = bool(src and (src.url or src.repo_id or src.model_id or src.version_id
                                 or (src.provider and src.provider not in ("manual", "upload"))))
    if has_identity:
        entry = dict(sources.get(PRIMARY_SOURCE) or {})
        for key in _SOURCE_FIELDS:
            value = getattr(src, key)
            if value is not None:
                entry[key] = value
            else:
                entry.pop(key, None)
        sources[PRIMARY_SOURCE] = entry
    else:
        sources.pop(PRIMARY_SOURCE, None)
    if sources:
        doc["sources"] = sources
    else:
        doc.pop("sources", None)

    files = doc.get("files") if isinstance(doc.get("files"), list) else []
    member = dict(files[0]) if len(files) == 1 and isinstance(files[0], dict) else {}
    member["id"] = member.get("id") or PAYLOAD_FILE_ID
    member["path"] = model.filename
    member["role"] = member.get("role") or "weights"
    member["size"] = model.size or 0
    member["source"] = PRIMARY_SOURCE if has_identity else None
    for key, value in (("source_path", src.filename if src else None), ("file_id", src.file_id if src else None)):
        if value is not None:
            member[key] = value
        else:
            member.pop(key, None)
    published = dict(member.get("published_hashes") or {})
    if src and src.published_sha256:
        published["sha256"] = src.published_sha256.lower()
    else:
        published.pop("sha256", None)
    if published:
        member["published_hashes"] = published
    else:
        member.pop("published_hashes", None)
    sha = (model.hash or {}).get("sha256")
    recorded = (model.verification or {}).get("recorded")
    if sha:
        hashes = dict(member.get("hashes") or {})
        if hashes.get("sha256") != sha.lower():
            hashes.pop("hashed_at", None)
        hashes["sha256"] = sha.lower()
        if recorded and recorded.get("checked_at"):
            hashes["hashed_at"] = recorded["checked_at"]
        member["hashes"] = hashes
    else:
        member.pop("hashes", None)
    if recorded:
        member["verification"] = _drop_none(dict(recorded))
    doc["files"] = [member]
    if model.format:
        doc["format"] = model.format
    else:
        doc.pop("format", None)
    _overlay_common(doc, model, thumbnail_ref, thumbnail_video_ref)
    return doc


def build_package_document(model, existing: dict | None, *, thumbnail_ref: str | None = None,
                           thumbnail_video_ref: str | None = None) -> dict:
    """Manifest from a package's catalog record; members and variants are stored verbatim."""
    doc = copy.deepcopy(existing) if existing else {}
    doc["schema"] = SCHEMA
    doc["schema_version"] = SCHEMA_VERSION
    doc["kind"] = "package"
    doc["id"] = model.id
    package = model.package or {}
    if package.get("sources"):
        doc["sources"] = copy.deepcopy(package["sources"])
    else:
        doc.pop("sources", None)
    doc["files"] = copy.deepcopy(package.get("files") or [])
    doc["variants"] = copy.deepcopy(package.get("variants") or [])
    _overlay_common(doc, model, thumbnail_ref, thumbnail_video_ref)
    return doc


def primary_package_source(doc: dict) -> dict:
    """The source most weights come from, for display and refresh."""
    counts: dict[str, int] = {}
    for item in doc.get("files") or []:
        if item.get("source"):
            counts[item["source"]] = counts.get(item["source"], 0) + (2 if item.get("role") == "weights" else 1)
    if not counts:
        return {}
    key = max(counts, key=lambda k: counts[k])
    return (doc.get("sources") or {}).get(key) or {}


def model_fields_from_document(doc: dict, relative_path: str) -> dict:
    """Catalog fields for ``ModelMetadata`` from a native document."""
    metadata = doc.get("metadata") or {}
    extensions = doc.get("extensions") or {}
    curaitor = extensions.get("curaitor") or {}
    kind = doc.get("kind", "file")
    common = {
        "id": doc["id"],
        "kind": kind,
        "category": metadata.get("category") or "other",
        "relative_path": relative_path,
        "description": metadata.get("description") or "",
        "tags": list(metadata.get("tags") or []),
        "base_model": metadata.get("base_model"),
        "notes": metadata.get("notes") or "",
        "overrides": list(metadata.get("overrides") or []),
        "preservation": preservation_from_document(doc, reference_base(kind, relative_path)),
        "group_id": extensions.get("legacy_group_id"),
        "preview_image": curaitor.get("preview_image"),
        "created_at": curaitor.get("created_at") or "",
        "updated_at": curaitor.get("updated_at") or "",
    }
    if kind == "package":
        source = primary_package_source(doc)
        return {**common,
                "name": metadata.get("name") or PurePosixPath(relative_path).name,
                "filename": PurePosixPath(relative_path).name,
                "size": sum(f.get("size") or 0 for f in doc["files"]),
                "source": {k: source.get(k) for k in _SOURCE_FIELDS},
                "package": {"sources": copy.deepcopy(doc.get("sources") or {}),
                            "files": copy.deepcopy(doc["files"]),
                            "variants": copy.deepcopy(doc.get("variants") or [])}}
    member = doc["files"][0]
    source = (doc.get("sources") or {}).get(member.get("source")) or {} if member.get("source") else {}
    hashes = member.get("hashes") or {}
    recorded = member.get("verification")
    return {**common,
            "name": metadata.get("name") or member["path"],
            "filename": member["path"],
            "size": member.get("size") or 0,
            "hash": {"sha256": hashes["sha256"]} if hashes.get("sha256") else None,
            "source": {**{k: source.get(k) for k in _SOURCE_FIELDS},
                       "file_id": member.get("file_id"), "filename": member.get("source_path"),
                       "published_sha256": (member.get("published_hashes") or {}).get("sha256")},
            "format": copy.deepcopy(doc.get("format")) if doc.get("format") else None,
            "verification": {"recorded": recorded, "current": "unverified"} if recorded else None}


def supporting_ref(doc: dict, role: str) -> str | None:
    return next((s["path"] for s in doc.get("supporting") or []
                 if s.get("role") == role and s.get("status") == "available" and s.get("path")), None)
