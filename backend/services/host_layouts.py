"""Per-host category destinations, independent of library paths."""
import json
from pathlib import Path

from .. import config
from ..schemas.model import ModelMetadata
from ..utils import safe_resolve, validate_host_id
from . import metadata


def _host_path(host_id: str) -> Path:
    validate_host_id(host_id)
    host = safe_resolve(config.HOSTS_ROOT, host_id)
    if not host.is_dir():
        raise ValueError("Host not found")
    return host


def load_layout(host_id: str) -> dict[str, str]:
    _host_path(host_id)
    path = metadata.METADATA_DIR / "host-layouts" / f"{host_id}.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_layout(host_id: str, mappings: dict[str, str]) -> dict[str, str]:
    host = _host_path(host_id)
    categories = {c.id for c in metadata.load_categories()}
    for category, directory in mappings.items():
        if category not in categories:
            raise ValueError(f"Unknown category: {category}")
        if (not directory or directory.startswith(("/", "\\")) or "\\" in directory
                or any(p in ("", ".", "..", config.METADATA_DIR_NAME) for p in directory.split("/"))):
            raise ValueError("Destination must be a relative directory inside the host")
        safe_resolve(host, directory)
    metadata._atomic_write_json(metadata.METADATA_DIR / "host-layouts" / f"{host_id}.json", mappings)
    return mappings


def destination_for(model: ModelMetadata, host_id: str) -> Path:
    host = _host_path(host_id)
    mapping = load_layout(host_id)
    directory = mapping.get(model.category)
    relative = f"{directory}/{model.filename}" if directory else model.relative_path
    if Path(model.filename).name != model.filename or "\\" in model.filename:
        raise ValueError("Invalid model filename")
    return safe_resolve(host, relative)
