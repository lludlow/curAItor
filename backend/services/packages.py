"""Packages: multi-file models with explicit variants (increment 2 of the portable spec).

A package is one directory with a ``model.json`` manifest. Every Hugging Face
acquisition creates or extends the package for its source repository. Members keep
their repository-relative paths; variants are explicit member lists. Folders and
filenames only drive *proposals* that the user adjusts before download.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from pathlib import Path, PurePosixPath
from typing import Callable, Optional
from urllib.parse import quote

import httpx

from .. import config
from ..schemas.model import ModelMetadata, ModelSource
from ..utils import get_now, safe_resolve, sanitize_filename, to_iso
from . import huggingface, metadata
from .portable import (
    MANIFEST_NAME, PACKAGE_ASSETS, PortableConflict, PortableError, StaleRevision,
    build_package_document, check_member_path, package_bundle, read_manifest, resolve_member,
    sanitize, write_document,
)
from .portable_catalog import (
    _ensure_categories, _move, _prune_empty_dirs, _rel, persist_model, record_member_verification,
    transfers_dir,
)

logger = logging.getLogger(__name__)

SHARD_RE = re.compile(r"^(?P<stem>.+)-(?P<part>\d{5})-of-(?P<parts>\d{5})(?P<ext>\.[A-Za-z0-9]+)$")
# Publisher quant labels, preserved exactly as written in a filename or folder.
_PRECISION_RE = re.compile(
    r"(?<![A-Za-z0-9])((?:UD-)?(?:I?Q[1-8](?:_[A-Z0-9]+)+|Q[1-8]_[0-9]|TQ[12]_[0-9])|BF16|FP16|F16|F32|FP32|FP8|MXFP4|NVFP4)(?![A-Za-z0-9])",
    re.IGNORECASE)
_QUANT_TOKENS = {"qns": "qns"}  # filename tokens that name a quantization method explicitly
_RUNTIME_TOKENS = {"strata": "strata", "llama.cpp": "llama.cpp", "llamacpp": "llama.cpp", "ollama": "ollama",
                   "vllm": "vllm", "exllamav2": "exllamav2", "exllamav3": "exllamav3", "sglang": "sglang"}
_FILE_FORMATS = {".gguf": "gguf", ".ggml": "ggml", ".safetensors": "safetensors", ".bin": "pytorch",
                 ".pt": "pytorch", ".pth": "pytorch", ".ckpt": "pytorch", ".onnx": "onnx"}
_TRANSFORMERS_QUANT = {"gptq": "gptq", "awq": "awq", "exl2": "exl2", "exl3": "exl3"}
MAX_SUPPORTING_BYTES = 32 * 1024 * 1024


# --- Roles and proposals -------------------------------------------------------

def member_role(path: str) -> str:
    from .preservation import _hf_kind
    name = PurePosixPath(path).name.lower()
    suffix = PurePosixPath(name).suffix
    if suffix in config.MODEL_EXTENSIONS and "mmproj" in name:
        return "vision-projector"
    if suffix in config.MODEL_EXTENSIONS and not name.endswith(".index.json"):
        if name in ("training_args.bin", "optimizer.pt", "scheduler.pt", "rng_state.pth"):
            return "other"
        return "weights"
    kind = _hf_kind(path)
    return {"license": "license", "shard-index": "shard-index", "chat-template": "chat-template",
            "tokenizer": "tokenizer", "config": "config"}.get(kind, "other")


def precision_label(*texts: str) -> str | None:
    """The publisher's exact quant label from filenames or folders, never computed."""
    for text in texts:
        match = _PRECISION_RE.search(text or "")
        if match:
            return match.group(1)
    return None


def runtime_claims(repo_id: str, tags: list[str] | None = None) -> list[dict]:
    """Runtimes the publisher names explicitly in the repository name or tags."""
    claims = []
    name = repo_id.lower()
    for token, runtime in _RUNTIME_TOKENS.items():
        if re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", name):
            claims.append({"runtime": runtime, "basis": "publisher", "evidence": "Repository name"})
        elif any((tag or "").lower() == token for tag in tags or []):
            claims.append({"runtime": runtime, "basis": "publisher", "evidence": "Repository tag"})
    unique = {}
    for claim in claims:
        unique.setdefault(claim["runtime"], claim)
    return list(unique.values())


def suggest_format(weight_paths: list[str], *, config_data: dict | None = None,
                   tags: list[str] | None = None, runtimes: list[dict] | None = None) -> dict:
    """Format suggestions from local evidence; unknown fields stay absent."""
    suffixes = {PurePosixPath(p).suffix.lower() for p in weight_paths}
    file_formats = {_FILE_FORMATS[s] for s in suffixes if s in _FILE_FORMATS}
    result: dict = {}
    if len(file_formats) == 1:
        result["file_format"] = next(iter(file_formats))
    labels = [*(PurePosixPath(p).name for p in weight_paths), *(str(PurePosixPath(p).parent) for p in weight_paths)]
    tokens = {t for p in weight_paths for t in re.split(r"[^a-z0-9]+", PurePosixPath(p).name.lower())}
    explicit_quant = next((_QUANT_TOKENS[t] for t in tokens if t in _QUANT_TOKENS), None)
    if file_formats == {"gguf"}:
        result.update(model_format="gguf", quantization_method=explicit_quant or "gguf")
        label = precision_label(*labels)
        if label:
            result["precision"] = label
    elif file_formats == {"onnx"}:
        result.update(model_format="onnx")
    elif file_formats & {"safetensors", "pytorch"}:
        quant = (config_data or {}).get("quantization_config") if isinstance(config_data, dict) else None
        lowered_tags = {t.lower() for t in tags or []}
        if "mlx" in lowered_tags or (isinstance(config_data, dict) and isinstance(config_data.get("quantization"), dict)):
            result.update(model_format="mlx", quantization_method="mlx")
        elif isinstance(quant, dict) and quant.get("quant_method"):
            method = str(quant["quant_method"]).lower()
            result.update(model_format=_TRANSFORMERS_QUANT.get(method, "hf"), quantization_method=method)
        elif isinstance(config_data, dict):
            result.update(model_format="hf", quantization_method="none")
        dtype = (config_data or {}).get("torch_dtype") if isinstance(config_data, dict) else None
        label = precision_label(*labels)
        if label:
            result["precision"] = label
        elif isinstance(dtype, str) and dtype:
            result["precision"] = dtype
    if explicit_quant and "quantization_method" not in result:
        result["quantization_method"] = explicit_quant
    if runtimes:
        result["compatible_runtimes"] = copy.deepcopy(runtimes)
    return result


def _slug(text: str, used: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.").lower() or "variant"
    candidate, counter = base, 2
    while candidate in used:
        candidate, counter = f"{base}-{counter}", counter + 1
    used.add(candidate)
    return candidate


def _projector_suggestions(variant_id: str, variant_name: str, folder: PurePosixPath, projectors: list[str],
                           *, existing: bool = False) -> list[dict]:
    """Projectors beside a variant's weights. When exactly one fits, it is recommended
    (preselected for confirmation) but still never attached without the user."""
    fits = [p for p in projectors
            if PurePosixPath(p).parent in (folder, PurePosixPath(".")) or folder.is_relative_to(PurePosixPath(p).parent)]
    suggestions = []
    for projector in fits:
        suggestion = {"variant": variant_id, "variant_name": variant_name, "file": projector,
                      "role": "vision-projector", "recommended": len(fits) == 1,
                      "reason": ("The only projector beside these weights at this commit" if len(fits) == 1
                                 else "Projector found beside these weights; confirm before attaching")}
        if existing:
            suggestion["existing"] = True
        suggestions.append(suggestion)
    return suggestions


def propose_variants(files: list[dict], *, repo_id: str = "", tags: list[str] | None = None,
                     taken_ids: set[str] | None = None, package_projectors: list[str] | None = None) -> dict:
    """Group selected files into proposed variants. The user adjusts before download.

    ``files`` items carry ``path`` and optional ``size``/``sha256``. Numbered shard
    sets become one variant (entrypoint shard 1); a non-root folder's remaining
    weights become one variant; root weights are one variant each. Projectors are
    suggested, never attached. ``package_projectors`` are projectors already in the
    target package, offered to new variants without downloading them again.
    """
    roles = {f["path"]: member_role(f["path"]) for f in files}
    weights = sorted(p for p, r in roles.items() if r == "weights")
    used_ids = set(taken_ids or ())
    runtimes = runtime_claims(repo_id, tags)
    shard_parts: dict[str, tuple[int, int]] = {}
    groups: list[tuple[str, list[str], str]] = []  # (label, weights, entrypoint)

    sharded: dict[tuple, list[tuple[int, str]]] = {}
    for path in weights:
        match = SHARD_RE.match(PurePosixPath(path).name)
        if match:
            key = (str(PurePosixPath(path).parent), match["stem"], int(match["parts"]), match["ext"].lower())
            sharded.setdefault(key, []).append((int(match["part"]), path))
    in_sets = set()
    for (folder, stem, parts, _ext), items in sorted(sharded.items()):
        items.sort()
        paths = [p for _, p in items]
        in_sets.update(paths)
        for part, path in items:
            shard_parts[path] = (part, parts)
        label = stem if folder == "." else f"{folder}/{stem}" if PurePosixPath(folder).name not in stem else folder
        groups.append((label, paths, paths[0]))

    by_folder: dict[str, list[str]] = {}
    for path in weights:
        if path not in in_sets:
            by_folder.setdefault(str(PurePosixPath(path).parent), []).append(path)
    sizes = {f["path"]: f.get("size") or 0 for f in files}
    for folder, paths in sorted(by_folder.items()):
        if folder == ".":
            for path in paths:
                groups.append((PurePosixPath(path).stem, [path], path))
        else:
            groups.append((folder, sorted(paths), max(paths, key=lambda p: (sizes.get(p, 0), p))))

    projectors = sorted({*(p for p, r in roles.items() if r == "vision-projector"), *(package_projectors or [])})
    variants, suggestions = [], []
    for label, paths, entrypoint in groups:
        folder = PurePosixPath(paths[0]).parent
        companions = sorted(p for p, r in roles.items()
                            if r in ("config", "tokenizer", "chat-template", "shard-index")
                            and PurePosixPath(p).parent in (folder, folder / "tokenizer"))
        is_transformers = any(PurePosixPath(p).suffix.lower() in (".safetensors", ".bin") for p in paths)
        required = companions if is_transformers else []
        config_path = next((p for p in companions if PurePosixPath(p).name == "config.json"), None)
        variant_id = _slug(label, used_ids)
        variants.append({"id": variant_id, "name": label,
                         "entrypoint": config_path if (is_transformers and config_path) else entrypoint,
                         "weights": paths, "required": required, "optional": [], "relationships": [],
                         "format": suggest_format(paths, tags=tags, runtimes=runtimes)})
        suggestions.extend(_projector_suggestions(variant_id, label, folder, projectors))
    members = []
    for item in sorted(files, key=lambda f: f["path"]):
        member = {"id": item["path"], "path": item["path"], "role": roles[item["path"]]}
        if item["path"] in shard_parts:
            member["part"], member["parts"] = shard_parts[item["path"]]
        members.append(member)
    return {"members": members, "variants": variants, "suggestions": suggestions}


# --- Repository inspection -----------------------------------------------------------

def find_repo_packages(repo_id: str) -> list[ModelMetadata]:
    return [m for m in metadata.load_all_models()
            if m.kind == "package" and any(s.get("provider") == "huggingface" and s.get("repo_id") == repo_id
                                           for s in ((m.package or {}).get("sources") or {}).values())]


def _member_commit(package: dict, member: dict) -> str | None:
    return ((package.get("sources") or {}).get(member.get("source")) or {}).get("commit")


def _existing_summary(model: ModelMetadata) -> dict:
    package = model.package or {}
    return {"id": model.id, "name": model.name, "relative_path": model.relative_path,
            "variants": [{"id": v["id"], "name": v.get("name") or v["id"]} for v in package.get("variants") or []],
            "members": {f["path"]: {"sha256": (f.get("published_hashes") or {}).get("sha256"),
                                    "commit": _member_commit(package, f)} for f in package.get("files") or []}}


async def inspect_repo(url: str) -> dict:
    """Pin a repository revision and list every file, with a preselection from the URL."""
    parsed = huggingface.parse_hf_url(url)
    if not parsed:
        raise ValueError("An official Hugging Face repository, folder, or file URL is required")
    info = await huggingface.get_repo_info(parsed["repo_id"], parsed["revision"])
    files = await huggingface.list_repo_files(parsed["repo_id"], info["commit"])
    raw = info.get("raw") or {}
    card = raw.get("cardData") or {}
    preselected = []
    if parsed.get("filename"):
        target = parsed["filename"].rstrip("/")
        preselected = [f["filename"] for f in files
                       if f["filename"] == target or f["filename"].startswith(target + "/")]
    elif "/tree/" in url:
        folder = url.split("/tree/", 1)[1].split("/", 1)
        if len(folder) == 2 and folder[1].strip("/"):
            prefix = folder[1].strip("/") + "/"
            preselected = [f["filename"] for f in files if f["filename"].startswith(prefix)]
    return {
        "provider": "huggingface", "repo_id": parsed["repo_id"], "commit": info["commit"],
        "requested_revision": parsed["revision"],
        "files": [{"path": f["filename"], "size": f.get("size") or 0, "sha256": f.get("sha256"),
                   "role": member_role(f["filename"])} for f in files],
        "preselected": preselected,
        "suggested_name": parsed["repo_id"].split("/", 1)[1],
        "base_model": _card_base_model(card),
        "tags": info.get("tags") or [],
        "pipeline_tag": raw.get("pipeline_tag"),
        "existing": [_existing_summary(m) for m in find_repo_packages(parsed["repo_id"])],
    }


# --- Acquisition --------------------------------------------------------------------

def _source_key(repo_id: str, commit: str) -> str:
    return f"hf:{repo_id}@{commit[:12]}"


def _collisions(existing: ModelMetadata, selected: dict[str, dict], commit: str) -> tuple[list[str], set[str]]:
    """Paths that would change content (collisions) and paths reusable as-is."""
    package = existing.package or {}
    members = {f["path"]: f for f in package.get("files") or []}
    collisions, reuse = [], set()
    for path, info in selected.items():
        member = members.get(path)
        if member is None:
            continue
        old_hash = (member.get("published_hashes") or {}).get("sha256")
        new_hash = info.get("sha256")
        if (old_hash and new_hash and old_hash.lower() == new_hash.lower()) or _member_commit(package, member) == commit:
            reuse.add(path)
        else:
            collisions.append(path)
    return collisions, reuse


class RevisionCollision(PortableConflict):
    def __init__(self, paths: list[str], package: ModelMetadata):
        self.paths = paths
        self.package_id = package.id
        super().__init__(
            f"{len(paths)} selected file(s) already exist in '{package.name}' with different content from "
            f"another revision ({', '.join(paths[:3])}{'…' if len(paths) > 3 else ''}). The existing variants were "
            "left intact; download this selection as a separate revision instead.")


def _validate_variants(variants: list[dict], available: set[str], taken: set[str],
                       parts: dict[str, tuple[int, int]] | None = None) -> None:
    """Reject bad variants before any bytes are downloaded."""
    parts = parts or {}
    seen = set()
    for variant in variants:
        if not variant.get("id") or variant["id"] in seen or variant["id"] in taken:
            raise PortableError(f"Variant ID {variant.get('id')!r} is missing or already used")
        seen.add(variant["id"])
        listed = [*variant.get("weights", []), *variant.get("required", []), *variant.get("optional", [])]
        unknown = [m for m in listed if m not in available]
        if unknown:
            raise PortableError(f"Variant {variant['id']} lists files that are not selected: {', '.join(unknown[:3])}")
        if not variant.get("weights"):
            raise PortableError(f"Variant {variant['id']} needs at least one weight file")
        if variant.get("entrypoint") not in set(variant["weights"]) | set(variant.get("required") or []):
            raise PortableError(f"Variant {variant['id']}: the entrypoint must be one of its weights or required files")
        split = [parts[w] for w in variant["weights"] if w in parts]
        stems = {(str(PurePosixPath(w).parent), SHARD_RE.match(PurePosixPath(w).name)["stem"])
                 for w in variant["weights"] if SHARD_RE.match(PurePosixPath(w).name)}
        if len(stems) > 1:
            raise PortableError(f"Variant {variant['id']} mixes shards from different sets; "
                                "a variant may not borrow shards from another set")
        if split:
            totals = {total for _part, total in split}
            ordinals = sorted(part for part, _total in split)
            if len(split) != len(variant["weights"]) or len(totals) != 1 or ordinals != list(range(1, next(iter(totals)) + 1)):
                expected = next(iter(totals)) if len(totals) == 1 else "?"
                raise PortableError(f"Variant {variant['id']} needs a complete shard set (1..{expected}); "
                                    f"it has {len(split)} shard(s) and may not borrow shards from another set")
        for rel in variant.get("relationships") or []:
            if rel.get("basis") not in ("publisher", "user-selected"):
                raise PortableError("Projector relationships must be confirmed (publisher or user-selected)")


async def plan_acquisition(repo_id: str, commit: str, paths: list[str], *, separate_revision: bool = False) -> dict:
    """Resolve exact files at a full commit and decide where they will be published."""
    commit = huggingface._full_commit(commit)
    if not paths:
        raise PortableError("Select at least one file to download")
    for path in paths:
        check_member_path(path)
    listing = {f["filename"]: f for f in await huggingface.list_repo_files(repo_id, commit)}
    missing = [p for p in paths if p not in listing]
    if missing:
        raise PortableError(f"Not present at commit {commit[:12]}: {', '.join(missing[:3])}")
    if any(p == MANIFEST_NAME for p in listing) and MANIFEST_NAME in paths:
        raise PortableError("The repository has its own model.json; it cannot be stored as a package member")
    selected = {p: {"size": listing[p].get("size") or 0, "sha256": listing[p].get("sha256"),
                    "download_url": listing[p]["download_url"]} for p in dict.fromkeys(paths)}
    target = None
    reuse: set[str] = set()
    if not separate_revision:
        candidates = find_repo_packages(repo_id)
        # Prefer a package already holding this commit, else the first for the repo.
        candidates.sort(key=lambda m: not any(s.get("commit") == commit for s in (m.package or {}).get("sources", {}).values()))
        if candidates:
            target = candidates[0]
            collisions, reuse = _collisions(target, selected, commit)
            if collisions:
                raise RevisionCollision(collisions, target)
    return {"repo_id": repo_id, "commit": commit, "files": selected, "target": target, "reuse": reuse,
            "separate_revision": separate_revision, "listing": set(listing)}


def _existing_projector_suggestions(target: ModelMetadata, selected: list[str]) -> list[dict]:
    """Selected projectors that could serve variants already in the package."""
    projectors = sorted(p for p in selected if member_role(p) == "vision-projector")
    suggestions = []
    for variant in (target.package or {}).get("variants") or []:
        if any(r.get("role") == "vision-projector" for r in variant.get("relationships") or []):
            continue
        weights = variant.get("weights") or []
        if not weights:
            continue
        folder = PurePosixPath(weights[0]).parent
        suggestions.extend(_projector_suggestions(variant["id"], variant.get("name") or variant["id"], folder,
                                                  projectors, existing=True))
    return suggestions


def _validate_attachments(attachments: list[dict], target: ModelMetadata | None, available: set[str]) -> None:
    """Projector links onto variants already in the package, confirmed by the user."""
    if not attachments:
        return
    if target is None:
        raise PortableError("Projectors can only be attached to variants of an existing package")
    existing = {v["id"] for v in (target.package or {}).get("variants") or []}
    for item in attachments:
        if item.get("variant") not in existing:
            raise PortableError(f"Variant {item.get('variant')!r} is not in {target.name}")
        if item.get("file") not in available:
            raise PortableError(f"{item.get('file')!r} is neither selected nor already in the package")
        if member_role(item["file"]) != "vision-projector":
            raise PortableError(f"{item['file']} is not a vision projector")


def _apply_attachments(package: dict, attachments: list[dict]) -> None:
    for item in attachments:
        variant = next(v for v in package["variants"] if v["id"] == item["variant"])
        listed = {*variant.get("weights", []), *variant.get("required", []), *variant.get("optional", [])}
        if item["file"] not in listed:
            variant["required"] = [*variant.get("required", []), item["file"]]
        relationships = variant.setdefault("relationships", [])
        if not any(r.get("file") == item["file"] for r in relationships):
            relationships.append({"role": "vision-projector", "file": item["file"], "basis": "user-selected"})


def prepare_variants(plan: dict, variants: list[dict] | None, tags: list[str] | None = None,
                     attachments: list[dict] | None = None) -> tuple[dict, list[dict]]:
    """Proposal plus validated variants for a plan; fails fast before downloading."""
    target: ModelMetadata | None = plan["target"]
    existing_files = (target.package or {}).get("files", []) if target else []
    taken_variants = {v["id"] for v in (target.package or {}).get("variants", [])} if target else set()
    package_projectors = [f["id"] for f in existing_files if f.get("role") == "vision-projector"]
    proposal = propose_variants([{"path": p, **plan["files"][p]} for p in plan["files"]], repo_id=plan["repo_id"],
                                tags=tags, taken_ids=taken_variants, package_projectors=package_projectors)
    if target is not None:
        proposal["suggestions"].extend(_existing_projector_suggestions(target, list(plan["files"])))
    chosen = copy.deepcopy(variants) if variants is not None else proposal["variants"]
    if target is None and not chosen:
        raise PortableError("A new package needs at least one variant with weight files; "
                            "select the model weights as well as any supporting files")
    parts = {m["path"]: (m["part"], m["parts"]) for m in proposal["members"] if "part" in m}
    parts.update({f["path"]: (f["part"], f["parts"]) for f in existing_files if "part" in f})
    available = set(plan["files"]) | {f["id"] for f in existing_files}
    _validate_variants(chosen, available, taken_variants, parts)
    _validate_attachments(attachments or [], target, available)
    return proposal, chosen


async def _stream(url: str, dest: Path, expected: str | None, progress: Callable[[int], None]) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    headers = {"Authorization": f"Bearer {config.HUGGINGFACE_TOKEN}"} if config.HUGGINGFACE_TOKEN else {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=600), follow_redirects=True) as client:
        async with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            with open(dest, "wb") as handle:
                async for chunk in response.aiter_bytes(chunk_size=config.COPY_BUFFER_SIZE):
                    handle.write(chunk)
                    digest.update(chunk)
                    progress(len(chunk))
    value = digest.hexdigest()
    if expected and value != expected.lower():
        raise ValueError(f"{dest.name} does not match the published SHA-256")
    return value


def _check_shard_indexes(root: Path, members: dict[str, dict], package_paths: set[str]) -> None:
    """Native shard indexes (read from ``root``) must reference files in the package."""
    for path, member in members.items():
        if member.get("role") != "shard-index" or not path.endswith(".json"):
            continue
        try:
            data = json.loads((root / path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        weight_map = data.get("weight_map") if isinstance(data, dict) else None
        if not isinstance(weight_map, dict):
            continue
        folder = PurePosixPath(path).parent
        for name in sorted(set(weight_map.values())):
            try:
                relative = str(check_member_path(str(folder / name)) if str(folder) != "." else check_member_path(name))
            except PortableError:
                raise PortableError(f"Shard index {path} references an unsafe path: {name!r}")
            if relative not in package_paths:
                raise PortableError(f"Shard index {path} needs {relative}, which was not selected")


def _card_base_model(card: dict) -> str | None:
    """A model card's base_model, which Hugging Face allows as a string or a list."""
    value = card.get("base_model")
    if isinstance(value, list):
        value = value[0] if value else None
    return value if isinstance(value, str) and value else None


async def _capture_card(repo_id: str, commit: str, listing_paths: set[str], selected: set[str],
                        stage_assets: Path, final_assets_rel: str, info: dict) -> dict:
    """Preserve the model card, license, and repository response as package assets."""
    from .preservation import fetch_document
    source = stage_assets / "source"
    source.mkdir(parents=True, exist_ok=True)
    files = []
    raw = info.get("raw") or info
    data = json.dumps(raw, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    (source / "repository.json").write_bytes(data)
    files.append({"kind": "metadata", "label": "Pinned repository API response", "status": "captured",
                  "path": f"{final_assets_rel}/source/repository.json", "size": len(data),
                  "sha256": hashlib.sha256(data).hexdigest()})
    for name in sorted(listing_paths):
        lower = name.lower()
        if "/" in name or name in selected or not lower.startswith(("readme", "license", "licence")):
            continue
        kind = "description" if lower.startswith("readme") else "license"
        url = huggingface.get_download_url(repo_id, name, commit)
        try:
            body = await fetch_document(url, "huggingface")
        except (httpx.HTTPError, ValueError, OSError) as exc:
            files.append({"kind": kind, "label": name, "status": "unavailable", "reason": str(exc) or "Download failed", "url": url})
            continue
        (source / name).write_bytes(body)
        files.append({"kind": kind, "label": name, "status": "captured", "path": f"{final_assets_rel}/source/{name}",
                      "size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "source_url": url})
    card = raw.get("cardData") or {}
    permissions = {k: card[k] for k in ("license", "license_name", "license_link") if card.get(k)}
    return {"provider": "huggingface", "captured_at": to_iso(get_now()),
            "identity": {"repo_id": repo_id, "commit": commit}, "permissions": permissions,
            "usage": {"base_family": _card_base_model(card)},
            "verification": {}, "files": files}


def _package_directory(category: str, repo_id: str, commit: str, separate: bool) -> Path:
    owner, name = repo_id.split("/", 1)
    base = sanitize_filename(name)
    if separate:
        base = f"{base}@{commit[:7]}"
    directory = safe_resolve(config.LIBRARY_PATH, category) / base
    if os.path.lexists(directory):
        directory = directory.with_name(sanitize_filename(f"{owner}--{name}") + (f"@{commit[:7]}" if separate else ""))
    if os.path.lexists(directory):
        raise PortableConflict(f"{_rel(directory)} already exists and is not this repository's package")
    return directory


def _apply_formats(variants: list[dict], stage_root: Path, members: dict[str, dict], tags: list[str],
                   runtimes: list[dict]) -> None:
    """Refine suggestions with local evidence; user-set fields (overrides) win."""
    for variant in variants:
        config_data = None
        for ref in variant.get("required") or []:
            if PurePosixPath(ref).name == "config.json" and (stage_root / ref).is_file():
                try:
                    config_data = json.loads((stage_root / ref).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    config_data = None
        suggestion = suggest_format(variant["weights"], config_data=config_data, tags=tags, runtimes=runtimes)
        chosen = variant.get("format") or {}
        overrides = [f for f in variant.get("overrides") or [] if f.startswith("format.")]
        merged = dict(suggestion)
        for name in overrides:
            key = name.split(".", 1)[1]
            if chosen.get(key) in (None, "", []):
                merged.pop(key, None)
            else:
                merged[key] = chosen[key]
        if merged:
            variant["format"] = merged
        else:
            variant.pop("format", None)
        if overrides:
            variant["overrides"] = sorted(set(overrides))
        else:
            variant.pop("overrides", None)


async def acquire(plan: dict, *, variants: list[dict] | None, category: str, name: str | None = None,
                  description: str | None = None, tags: list[str] | None = None,
                  base_model: str | None = None, progress_callback: Optional[Callable] = None,
                  attachments: list[dict] | None = None) -> ModelMetadata:
    """Download, verify, and publish a planned selection as a new package or an addition."""
    repo_id, commit, selected = plan["repo_id"], plan["commit"], plan["files"]
    target: ModelMetadata | None = plan["target"]
    reuse: set[str] = plan["reuse"]
    info = await huggingface.get_repo_info(repo_id, commit)
    if info["commit"] != commit:
        raise PortableError("Hugging Face returned a different commit than planned")
    repo_tags = info.get("tags") or []
    runtimes = runtime_claims(repo_id, repo_tags)
    source_key = _source_key(repo_id, commit)
    to_download = [p for p in selected if p not in reuse]
    attachments = copy.deepcopy(attachments or [])
    proposal, chosen = prepare_variants(plan, variants, repo_tags, attachments)

    stage = transfers_dir() / f"package-{uuid.uuid4().hex}"
    stage_root = stage / "pkg"
    stage_root.mkdir(parents=True)
    total = sum(selected[p]["size"] for p in to_download)
    done = 0

    def advance(count: int):
        nonlocal done
        done += count
        if progress_callback:
            progress_callback(done, total)

    try:
        observed = {}
        for path in to_download:
            dest = stage_root / path
            observed[path] = await _stream(selected[path]["download_url"], dest, selected[path]["sha256"], advance)

        roles = {m["path"]: m for m in proposal["members"]}
        new_members = {}
        for path in to_download:
            member = {"id": path, "path": path, "role": roles[path]["role"], "source": source_key,
                      "source_path": path}
            if "part" in roles[path]:
                member["part"], member["parts"] = roles[path]["part"], roles[path]["parts"]
            if selected[path].get("sha256"):
                member["published_hashes"] = {"sha256": selected[path]["sha256"].lower()}
            stat = (stage_root / path).stat()
            record_member_verification(member, observed[path], stat)
            new_members[path] = member
        existing_members = {f["path"]: f for f in (target.package or {}).get("files", [])} if target else {}
        all_members = {**existing_members, **new_members}
        _check_shard_indexes(stage_root, new_members, set(all_members))
        _apply_formats(chosen, stage_root, all_members, repo_tags, runtimes)
        for variant in chosen:
            variant.setdefault("required", [])
            variant.setdefault("optional", [])
            variant.setdefault("relationships", [])
        source_entry = {"provider": "huggingface", "repo_id": repo_id, "commit": commit,
                        "url": f"https://huggingface.co/{repo_id}/tree/{commit}"}

        if target is None:
            return await _publish_new(repo_id, commit, info, plan["listing"], selected, stage_root, new_members, chosen,
                                      source_key, source_entry, category, name, description, tags, base_model,
                                      plan["separate_revision"])
        return _publish_addition(target, stage_root, new_members, chosen, source_key, source_entry, selected, commit,
                                 attachments)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


async def _publish_new(repo_id, commit, info, listing, selected, stage_root, members, variants, source_key,
                       source_entry, category, name, description, tags, base_model, separate) -> ModelMetadata:
    from .descriptions import build_description
    directory = _package_directory(category, repo_id, commit, separate)
    relative = _rel(directory)
    preservation = await _capture_card(repo_id, commit, listing, set(selected), stage_root / PACKAGE_ASSETS,
                                       f"{relative}/{PACKAGE_ASSETS}", info)
    card_base = _card_base_model((info.get("raw") or {}).get("cardData") or {})
    if description is None:
        cards = [{"path": f"{PACKAGE_ASSETS}/source/{Path(item['path']).name}", "role": "model-card"}
                 for item in preservation["files"] if item["kind"] == "description" and item["status"] == "captured"]
        description = build_description({"files": cards}, stage_root) if cards else ""
    now = to_iso(get_now())
    model = ModelMetadata(
        id=str(uuid.uuid4()), kind="package", name=name or repo_id.split("/", 1)[1], filename=directory.name,
        category=category, relative_path=relative, size=sum(m.get("size") or 0 for m in members.values()),
        source=ModelSource(provider="huggingface", repo_id=repo_id, commit=commit,
                           url=source_entry["url"], downloaded_at=now),
        description=description or "", tags=list(tags or []),
        base_model=base_model or card_base,
        preservation=preservation,
        package={"sources": {source_key: source_entry}, "files": list(members.values()), "variants": variants,
                 "current": {m["id"]: m["verification"]["status"] for m in members.values()}},
        created_at=now, updated_at=now)
    doc, _ = sanitize(build_package_document(model, None))
    with metadata.metadata_write_lock:
        if os.path.lexists(directory):
            raise PortableConflict(f"{relative} appeared during download; refusing to replace it")
        digest = write_document(package_bundle(stage_root), doc, None, create=True)
        directory.parent.mkdir(parents=True, exist_ok=True)
        _move(stage_root, directory)  # one directory rename publishes the complete package
        model.portable = {"digest": digest}
        try:
            metadata.save_model(model)
            _ensure_categories({category})
            metadata.rebuild_index()
        except OSError as exc:
            raise PortableError(f"The package was published at {relative}, but the catalog could not be updated; "
                                "rescan the library to recover") from exc
    logger.info("Published package %s (%d files)", relative, len(members))
    return model


def _publish_addition(target: ModelMetadata, stage_root: Path, members: dict[str, dict], variants: list[dict],
                      source_key: str, source_entry: dict, selected: dict, commit: str,
                      attachments: list[dict] | None = None) -> ModelMetadata:
    """Move verified new members into place, then publish the manifest last."""
    with metadata.metadata_write_lock:
        current = metadata.load_model(target.id)
        if current is None:
            raise PortableError("The package was removed during download")
        bundle = package_bundle(safe_resolve(config.LIBRARY_PATH, current.relative_path))
        manifest = read_manifest(bundle.root)
        if manifest.status != "native" or manifest.digest != (current.portable or {}).get("digest"):
            raise StaleRevision(f"{current.relative_path}/{MANIFEST_NAME} changed outside curAItor; rescan and retry")
        collisions, _reuse = _collisions(current, {p: selected[p] for p in members}, commit)
        if collisions:
            raise RevisionCollision(collisions, current)
        moved: list[tuple[Path, Path]] = []
        try:
            for path in members:
                dest = resolve_member(bundle, path)
                if os.path.lexists(dest):
                    raise PortableConflict(f"{path} already exists inside the package but is not listed; resolve it first")
                dest.parent.mkdir(parents=True, exist_ok=True)
                resolve_member(bundle, path)  # recheck containment after creating parents
                _move(stage_root / path, dest)
                moved.append((stage_root / path, dest))
            package = copy.deepcopy(current.package or {})
            package.setdefault("sources", {})[source_key] = source_entry
            package["files"] = [*package.get("files", []), *members.values()]
            package["variants"] = [*package.get("variants", []), *variants]
            _validate_attachments(attachments or [], current, {f["id"] for f in package["files"]})
            _apply_attachments(package, attachments or [])
            package["current"] = {**package.get("current", {}),
                                  **{m["id"]: m["verification"]["status"] for m in members.values()}}
            current.package = package
            current.size = sum(f.get("size") or 0 for f in package["files"])
            current.updated_at = to_iso(get_now())
            persist_model(current)  # manifest last
        except BaseException:
            for src, dst in reversed(moved):
                try:
                    os.rename(dst, src)
                    _prune_empty_dirs(dst.parent, bundle.root)
                except OSError:
                    logger.exception("Could not withdraw %s after a failed package addition", dst)
            raise
    logger.info("Added %d files to package %s", len(members), current.relative_path)
    return current


# --- Hashing and refresh -------------------------------------------------------------

def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(config.COPY_BUFFER_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_package(model_id: str, published: dict[str, str] | None = None) -> dict:
    """Hash present members locally and record honest per-member verification."""
    model = metadata.load_model(model_id)
    if model is None or model.kind != "package":
        raise ValueError("Package not found")
    bundle = package_bundle(safe_resolve(config.LIBRARY_PATH, model.relative_path))
    observed = {}
    for member in (model.package or {}).get("files") or []:
        path = resolve_member(bundle, member["path"])
        if path.is_file():
            before = path.stat()
            value = _hash_file(path)
            observed[member["id"]] = (value, before)
    with metadata.metadata_write_lock:
        current = metadata.load_model(model_id)
        if current is None or current.relative_path != model.relative_path:
            raise ValueError("Package moved or was removed while hashing; retry")
        package = copy.deepcopy(current.package or {})
        statuses = dict(package.get("current") or {})
        for member in package.get("files") or []:
            if published and published.get(member["path"]) and not (member.get("published_hashes") or {}).get("sha256"):
                member["published_hashes"] = {"sha256": published[member["path"]].lower()}
            if member["id"] not in observed:
                continue
            value, before = observed[member["id"]]
            after = resolve_member(bundle, member["path"]).stat()
            if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                raise ValueError(f"{member['path']} changed while hashing; retry")
            statuses[member["id"]] = record_member_verification(member, value, after)
        package["current"] = statuses
        current.package = package
        current.size = sum(f.get("size") or 0 for f in package.get("files") or [])
        current.updated_at = to_iso(get_now())
        persist_model(current)
    return {m: s for m, s in statuses.items() if m in observed}


async def refresh_package(model_id: str) -> dict:
    """Fetch published hashes at each member's exact commit, then rehash members."""
    model = metadata.load_model(model_id)
    if model is None or model.kind != "package":
        raise ValueError("Package not found")
    package = model.package or {}
    published = {}
    for key, source in (package.get("sources") or {}).items():
        if source.get("provider") != "huggingface" or not source.get("repo_id") or not source.get("commit"):
            continue
        listing = {f["filename"]: f for f in await huggingface.list_repo_files(source["repo_id"], source["commit"])}
        for member in package.get("files") or []:
            if member.get("source") == key and listing.get(member.get("source_path") or member["path"], {}).get("sha256"):
                published[member["path"]] = listing[member.get("source_path") or member["path"]]["sha256"]
    statuses = await asyncio.to_thread(hash_package, model_id, published)
    mismatched = [m for m, s in statuses.items() if s == "mismatch"]
    if mismatched:
        raise ValueError(f"{len(mismatched)} member(s) do not match the published SHA-256: {', '.join(mismatched[:3])}")
    return statuses


def set_variant_format(model_id: str, variant_id: str, values: dict) -> ModelMetadata:
    """Personal format edits on a variant; each edited field becomes an override."""
    allowed = {"model_format", "file_format", "quantization_method", "precision", "compatible_runtimes"}
    unknown = set(values) - allowed
    if unknown:
        raise PortableError(f"Unknown format fields: {', '.join(sorted(unknown))}")
    with metadata.metadata_write_lock:
        model = metadata.load_model(model_id)
        if model is None or model.kind != "package":
            raise ValueError("Package not found")
        package = copy.deepcopy(model.package or {})
        variant = next((v for v in package.get("variants") or [] if v["id"] == variant_id), None)
        if variant is None:
            raise ValueError(f"Variant {variant_id} not found")
        fmt = dict(variant.get("format") or {})
        overrides = set(variant.get("overrides") or [])
        for key, value in values.items():
            if value in (None, "", []):
                fmt.pop(key, None)
            else:
                fmt[key] = value
            overrides.add(f"format.{key}")
        if fmt:
            variant["format"] = fmt
        else:
            variant.pop("format", None)
        variant["overrides"] = sorted(overrides)
        model.package = package
        model.updated_at = to_iso(get_now())
        return persist_model(model)


def set_variant_projector(model_id: str, variant_id: str, file_id: str | None) -> ModelMetadata:
    """Attach a projector already in the package to a variant, replacing any previous
    one, or detach it with ``None``. The link is the user's choice (``user-selected``)."""
    with metadata.metadata_write_lock:
        model = metadata.load_model(model_id)
        if model is None or model.kind != "package":
            raise ValueError("Package not found")
        package = copy.deepcopy(model.package or {})
        variant = next((v for v in package.get("variants") or [] if v["id"] == variant_id), None)
        if variant is None:
            raise ValueError(f"Variant {variant_id} not found")
        if file_id is not None:
            member = next((f for f in package.get("files") or [] if f["id"] == file_id), None)
            if member is None:
                raise PortableError(f"{file_id} is not in this package")
            if member.get("role") != "vision-projector":
                raise PortableError(f"{member['path']} is not a vision projector")
        previous = [r["file"] for r in variant.get("relationships") or [] if r.get("role") == "vision-projector"]
        variant["relationships"] = [r for r in variant.get("relationships") or [] if r.get("role") != "vision-projector"]
        variant["required"] = [m for m in variant.get("required") or [] if m not in previous]
        if file_id is not None:
            _apply_attachments(package, [{"variant": variant_id, "file": file_id}])
        model.package = package
        model.updated_at = to_iso(get_now())
        return persist_model(model)


# --- Create package from existing files ---------------------------------------------

def _member_source(model: ModelMetadata) -> tuple[str | None, dict | None]:
    src = model.source
    if not src or not (src.repo_id or src.model_id or src.version_id or src.url):
        return None, None
    entry = {k: getattr(src, k) for k in ("provider", "url", "repo_id", "commit", "model_id", "version_id", "downloaded_at")
             if getattr(src, k) is not None}
    return f"member:{model.id[:8]}", entry


def plan_create_package(model_ids: list[str], name: str, category: str, subfolder: str = "") -> dict:
    """Preview members, destination, moves, and proposed variants. Changes nothing."""
    from .portable_catalog import enclosing_package
    from .portable import assets_path, read_sidecar, sidecar_path
    root = config.LIBRARY_PATH
    conflicts, models = [], []
    for model_id in dict.fromkeys(model_ids):
        model = metadata.load_model(model_id)
        if model is None:
            conflicts.append(f"Model {model_id} not found")
            continue
        if model.kind == "package":
            conflicts.append(f"{model.name} is already a package")
            continue
        payload = safe_resolve(root, model.relative_path)
        if not payload.is_file():
            conflicts.append(f"{model.relative_path} is missing")
            continue
        if not model.portable:
            conflicts.append(f"{model.name} has catalog-only metadata; export it first so its source material moves with it")
            continue
        current = read_sidecar(payload)
        if current.status != "native" or current.digest != model.portable.get("digest"):
            conflicts.append(f"{sidecar_path(payload).name} changed outside curAItor; rescan first")
        if enclosing_package(payload) is not None:
            conflicts.append(f"{model.relative_path} is already inside a package")
        models.append(model)
    if len(models) < 1:
        conflicts.append("Choose at least one model file")
    names = [m.filename for m in models]
    if len(names) != len(set(names)):
        conflicts.append("Two selected files share a filename; rename one first")

    parents = {safe_resolve(root, m.relative_path).parent for m in models}
    adopt_dir = next(iter(parents)) if len(parents) == 1 else None
    if adopt_dir is not None:
        depth = len(adopt_dir.relative_to(root).parts) if adopt_dir != root else 0
        others = [p for p in adopt_dir.iterdir()
                  if p.is_file() and p.suffix.lower() in config.MODEL_EXTENSIONS and p.name not in names]
        if depth < 2 or others or (adopt_dir / MANIFEST_NAME).exists():
            adopt_dir = None  # never package a shared category directory implicitly
    if adopt_dir is not None:
        destination = adopt_dir
    else:
        base = safe_resolve(root, f"{category}/{subfolder}".rstrip("/")) if subfolder else safe_resolve(root, category)
        destination = base / sanitize_filename(name)
        if os.path.lexists(destination):
            conflicts.append(f"{_rel(destination)} already exists")
    moves = []
    for model in models:
        payload = safe_resolve(root, model.relative_path)
        if adopt_dir is None:
            moves.append({"from": model.relative_path, "to": _rel(destination / model.filename)})
        if assets_path(payload).is_dir():
            moves.append({"from": _rel(assets_path(payload)),
                          "to": _rel(destination / PACKAGE_ASSETS / "legacy" / assets_path(payload).name)})
    proposal = propose_variants([{"path": m.filename, "size": m.size} for m in models])
    return {"destination": _rel(destination), "adopt_in_place": adopt_dir is not None, "moves": moves,
            "members": [{"model_id": m.id, "name": m.name, "path": m.filename} for m in models],
            "proposal": proposal, "conflicts": conflicts, "_models": models}


def create_package(model_ids: list[str], name: str, category: str, subfolder: str = "",
                   variants: list[dict] | None = None, description: str = "") -> dict:
    """Perform exactly the previewed moves, publish the manifest, then retire old records."""
    from .portable import assets_path, sidecar_path
    with metadata.metadata_write_lock:
        plan = plan_create_package(model_ids, name, category, subfolder)
        if plan["conflicts"]:
            raise PortableConflict("; ".join(plan["conflicts"]))
        models: list[ModelMetadata] = plan["_models"]
        proposal = plan["proposal"]
        chosen = copy.deepcopy(variants) if variants is not None else proposal["variants"]
        if not chosen:
            raise PortableError("A package needs at least one variant with weight files")
        parts = {m["path"]: (m["part"], m["parts"]) for m in proposal["members"] if "part" in m}
        _validate_variants(chosen, {m.filename for m in models}, set(), parts)
        root = config.LIBRARY_PATH
        destination = safe_resolve(root, plan["destination"])
        created_dir = not destination.exists()
        moved: list[tuple[Path, Path]] = []
        try:
            destination.mkdir(parents=True, exist_ok=True)
            for move in plan["moves"]:
                src, dst = safe_resolve(root, move["from"]), safe_resolve(root, move["to"])
                dst.parent.mkdir(parents=True, exist_ok=True)
                _move(src, dst)
                moved.append((src, dst))
            roles = {m["path"]: m for m in proposal["members"]}
            sources, files, legacy = {}, [], []
            preservation_files = []
            for model in models:
                key, entry = _member_source(model)
                if key:
                    sources[key] = entry
                member = {"id": model.filename, "path": model.filename, "role": roles[model.filename]["role"],
                          "size": model.size, "source": key}
                if "part" in roles[model.filename]:
                    member["part"], member["parts"] = roles[model.filename]["part"], roles[model.filename]["parts"]
                if model.source and model.source.filename:
                    member["source_path"] = model.source.filename
                if model.source and model.source.file_id:
                    member["file_id"] = model.source.file_id
                if model.source and model.source.published_sha256:
                    member["published_hashes"] = {"sha256": model.source.published_sha256.lower()}
                if (model.hash or {}).get("sha256"):
                    member["hashes"] = {"sha256": model.hash["sha256"]}
                if (model.verification or {}).get("recorded"):
                    member["verification"] = dict(model.verification["recorded"])
                if model.format:
                    member["format"] = model.format
                files.append(member)
                old_assets = _rel(assets_path(safe_resolve(root, model.relative_path)))
                new_assets = f"{plan['destination']}/{PACKAGE_ASSETS}/legacy/{Path(old_assets).name}"
                for item in (model.preservation or {}).get("files") or []:
                    item = dict(item, label=f"{model.name}: {item.get('label') or ''}".rstrip(": "))
                    if item.get("path", "").startswith(old_assets + "/"):
                        item["path"] = new_assets + item["path"][len(old_assets):]
                    preservation_files.append(item)
                legacy.append({k: v for k, v in {
                    "id": model.id, "name": model.name, "filename": model.filename, "category": model.category,
                    "description": model.description, "tags": model.tags, "base_model": model.base_model,
                    "notes": model.notes, "overrides": model.overrides, "group_id": model.group_id,
                    "source": model.source.model_dump(exclude_none=True) if model.source else None,
                    "usage": (model.preservation or {}).get("usage")}.items() if v not in (None, "", [])})
            now = to_iso(get_now())
            package_model = ModelMetadata(
                id=str(uuid.uuid4()), kind="package", name=name, filename=destination.name, category=category,
                relative_path=plan["destination"], size=sum(f["size"] or 0 for f in files),
                source=ModelSource(**next(iter(sources.values()))) if sources else ModelSource(),
                description=description, tags=sorted({t for m in models for t in m.tags}),
                base_model=next((m.base_model for m in models if m.base_model), None),
                preservation={"files": preservation_files} if preservation_files else None,
                package={"sources": sources, "files": files, "variants": chosen}, created_at=now, updated_at=now)
            for variant in chosen:
                variant.setdefault("required", [])
                variant.setdefault("optional", [])
                variant.setdefault("relationships", [])
            doc, _ = sanitize(build_package_document(package_model, {"extensions": {"legacy_members": legacy}}))
            package_model.portable = {"digest": write_document(package_bundle(destination), doc, None, create=True)}
        except BaseException:
            for src, dst in reversed(moved):
                try:
                    os.rename(dst, src)
                except OSError:
                    logger.exception("Could not move %s back after a failed package creation", dst)
            if created_dir:
                shutil.rmtree(destination / PACKAGE_ASSETS, ignore_errors=True)
                _prune_empty_dirs(destination, root)
            raise
        # The manifest is published: retire superseded standalone authority.
        warnings = []
        for model in models:
            old_payload = safe_resolve(root, model.relative_path)
            try:
                sidecar_path(old_payload).unlink(missing_ok=True)
            except OSError as exc:
                warnings.append(f"{_rel(sidecar_path(old_payload))} could not be removed: {exc.strerror or exc}")
            metadata.delete_model_metadata(model.id)
            if old_payload.parent != destination:
                _prune_empty_dirs(old_payload.parent, root)
        metadata.save_model(package_model)
        _ensure_categories({category})
        metadata.rebuild_index()
    return {"model": package_model, "warnings": warnings}
