"""Identify model categories from directory structure rather than ambiguous suffixes."""
import json
import logging
from pathlib import Path

from .. import config
from ..schemas.library import CategoryDefinition
from ..utils import safe_resolve

logger = logging.getLogger(__name__)

FOLDER_ALIASES = {
    "checkpoint": "checkpoints", "lora": "loras", "adapter": "loras",
    "text_encoder": "text_encoders", "textual_inversion": "embeddings",
    "upscaler": "upscale_models", "upscalers": "upscale_models",
    "mmproj": "llm", "control_net": "controlnet",
}


def _folder_key(value: str) -> str:
    return value.casefold().replace("-", "_").replace(" ", "_")


def category_from_path(relative_path: str, categories: list[CategoryDefinition]) -> str:
    """Prefer known directory names, including aliases, at any nesting depth.

    Shared extensions such as safetensors, bin, and pt cannot identify a type.
    Use an extension only when it belongs to exactly one configured category.
    """
    folders = {_folder_key(c.id): c.id for c in categories}
    folders.update({_folder_key(c.label): c.id for c in categories})
    ids = {c.id for c in categories}
    for alias, target in FOLDER_ALIASES.items():
        if target in ids:
            folders.setdefault(alias, target)
    parts = Path(relative_path).parts
    # The first structural category wins over family/repository subfolder names.
    for directory in parts[:-1]:
        category = folders.get(_folder_key(directory))
        if category and category != "other":
            return category
    suffix = Path(relative_path).suffix.lower()
    matches = {c.id for c in categories if c.id != "other" and suffix in c.extensions}
    return matches.pop() if len(matches) == 1 else "other"


def find_archive_manifest(relative_path: str, cache: dict | None = None) -> tuple[Path, dict] | None:
    """Find the nearest v2 manifest inside the library, caching reads for scans."""
    root = config.LIBRARY_PATH.resolve()
    payload = safe_resolve(root, relative_path)
    directory = payload.parent
    while directory.is_relative_to(root):
        path = directory / "archive.json"
        if cache is not None and path in cache:
            manifest = cache[path]
        else:
            manifest = None
            if path.is_file():
                try:
                    safe_path = safe_resolve(root, str(path.relative_to(root)))
                    data = json.loads(safe_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("schema_version") == 2 and data.get("id") and isinstance(data.get("files"), list) and all(isinstance(item, dict) for item in data["files"]):
                        manifest = data
                except (ValueError, OSError) as exc:
                    logger.warning("Could not read archive manifest %s: %s", path, exc)
            if cache is not None:
                cache[path] = manifest
        if manifest is not None:
            return path, manifest
        if directory == root:
            break
        directory = directory.parent
    return None
