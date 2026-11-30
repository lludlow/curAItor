"""
JSON metadata service - atomic reads/writes for model metadata on network shares.

Strategy:
- Individual {uuid}.json files per model (safe writes on NFS/SMB)
- Compiled index.json cache for fast reads
- Atomic writes via temp file + rename
- Self-healing: index can always be rebuilt from individual files
"""
import json
import os
import tempfile
import threading
import logging
from pathlib import Path
from typing import Optional

from ..schemas.model import ModelMetadata
from ..schemas.library import CategoryDefinition, LibraryConfig, DEFAULT_CATEGORIES
from ..utils import validate_model_id
from .. import config

logger = logging.getLogger(__name__)

# Serializes metadata writes and index rebuilds so concurrent syncs/edits don't
# publish a stale index snapshot or lose an update (reentrant for compound ops). (#5)
metadata_write_lock = threading.RLock()

METADATA_DIR = config.LIBRARY_PATH / config.METADATA_DIR_NAME
MODELS_DIR = METADATA_DIR / "models"
THUMBNAILS_DIR = METADATA_DIR / "thumbnails"
INDEX_FILE = METADATA_DIR / "index.json"
CONFIG_FILE = METADATA_DIR / "config.json"
CATEGORIES_FILE = METADATA_DIR / "categories.json"


def _atomic_write_json(path: Path, data: dict | list) -> None:
    """Write JSON atomically: write to temp file then rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, default=str)
        # Ensure readable permissions (mkstemp creates 0o600 by default)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, str(path))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> Optional[dict | list]:
    """Read a JSON file, returning None if it doesn't exist or is corrupt."""
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        if isinstance(e, json.JSONDecodeError):
            logger.warning(f"Corrupt JSON file: {path}")
        return None
    except PermissionError:
        logger.warning(f"Permission denied reading: {path}")
        return None
    except OSError as e:
        logger.warning(f"OS error reading {path}: {e}")
        return None


def ensure_metadata_dir() -> bool:
    """Ensure the .curaitor directory structure exists. Returns True if it was freshly created."""
    fresh = not METADATA_DIR.exists()
    METADATA_DIR.mkdir(parents=True, exist_ok=True)
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
    return fresh


def is_library_initialized() -> bool:
    """Check if the library metadata directory exists and has a config."""
    return CONFIG_FILE.exists()


def initialize_library(name: str = "Model Library", template: str = "default") -> LibraryConfig:
    """Initialize library metadata structure with default categories."""
    ensure_metadata_dir()
    lib_config = LibraryConfig(name=name, categories_template=template)
    _atomic_write_json(CONFIG_FILE, lib_config.model_dump())
    save_categories(DEFAULT_CATEGORIES)
    rebuild_index()
    logger.info(f"Library initialized: {name}")
    return lib_config


def get_library_config() -> Optional[LibraryConfig]:
    """Read library configuration."""
    data = _read_json(CONFIG_FILE)
    if data:
        return LibraryConfig(**data)
    return None


def save_library_config(lib_config: LibraryConfig) -> None:
    """Save library configuration."""
    _atomic_write_json(CONFIG_FILE, lib_config.model_dump())


# --- Category operations ---

def load_categories() -> list[CategoryDefinition]:
    """Load category definitions."""
    data = _read_json(CATEGORIES_FILE)
    if data and isinstance(data, list):
        return [CategoryDefinition(**c) for c in data]
    return list(DEFAULT_CATEGORIES)


def save_categories(categories: list[CategoryDefinition]) -> None:
    """Save category definitions."""
    _atomic_write_json(CATEGORIES_FILE, [c.model_dump() for c in categories])


def add_category(category: CategoryDefinition) -> list[CategoryDefinition]:
    """Add a new category."""
    cats = load_categories()
    if any(c.id == category.id for c in cats):
        raise ValueError(f"Category '{category.id}' already exists")
    cats.append(category)
    save_categories(cats)
    return cats


def update_category(category_id: str, updates: dict) -> list[CategoryDefinition]:
    """Update an existing category."""
    cats = load_categories()
    for i, c in enumerate(cats):
        if c.id == category_id:
            data = c.model_dump()
            data.update(updates)
            cats[i] = CategoryDefinition(**data)
            save_categories(cats)
            return cats
    raise ValueError(f"Category '{category_id}' not found")


def delete_category(category_id: str) -> list[CategoryDefinition]:
    """Delete a category. Blocks deletion if models still use it."""
    from .library import load_all_models
    models_in_cat = [m for m in load_all_models() if m.category == category_id]
    if models_in_cat:
        raise ValueError(
            f"Cannot delete category '{category_id}': {len(models_in_cat)} model(s) still assigned to it. "
            "Move or delete them first."
        )
    cats = load_categories()
    cats = [c for c in cats if c.id != category_id]
    save_categories(cats)
    return cats


def rename_category(old_id: str, new_id: str, new_label: str) -> list[CategoryDefinition]:
    """Rename a category: update metadata, rename folder, update all affected models."""
    from ..utils import safe_resolve

    cats = load_categories()
    found = False
    for i, c in enumerate(cats):
        if c.id == old_id:
            data = c.model_dump()
            data["id"] = new_id
            data["label"] = new_label
            cats[i] = CategoryDefinition(**data)
            found = True
            break
    if not found:
        raise ValueError(f"Category '{old_id}' not found")

    if any(c.id == new_id for c in cats if c.id != old_id and c is not cats[i]):
        # Check if a different category already has the new_id
        id_counts = {}
        for c in cats:
            id_counts[c.id] = id_counts.get(c.id, 0) + 1
        if id_counts.get(new_id, 0) > 1:
            raise ValueError(f"Category '{new_id}' already exists")

    # Rename the physical folder if it exists
    old_dir = safe_resolve(config.LIBRARY_PATH, old_id)
    new_dir = safe_resolve(config.LIBRARY_PATH, new_id)
    if old_dir.exists():
        if new_dir.exists() and old_id != new_id:
            raise ValueError(f"Target folder '{new_id}' already exists on disk")
        if old_id != new_id:
            os.rename(str(old_dir), str(new_dir))

    # Update all models in this category. Sidecars and assets moved with the
    # folder; rewrite their category and library-relative capture paths.
    from .portable_catalog import _rebase_preservation, persist_model
    models = load_all_models()
    for model in models:
        if model.category == old_id:
            model.category = new_id
            model.relative_path = model.relative_path.replace(f"{old_id}/", f"{new_id}/", 1)
            model.preservation = _rebase_preservation(model.preservation, old_id, new_id)
            persist_model(model, rebuild=False)

    save_categories(cats)
    rebuild_index()
    return cats


# --- Model metadata operations ---

def save_model(model: ModelMetadata) -> None:
    """Save a single model's metadata."""
    model_file = MODELS_DIR / f"{model.id}.json"
    with metadata_write_lock:
        _atomic_write_json(model_file, model.model_dump())


def load_model(model_id: str) -> Optional[ModelMetadata]:
    """Load a single model's metadata by ID."""
    validate_model_id(model_id)
    model_file = MODELS_DIR / f"{model_id}.json"
    data = _read_json(model_file)
    if data:
        return ModelMetadata(**data)
    return None


def delete_model_metadata(model_id: str) -> bool:
    """Delete a model's metadata file. Returns True if deleted."""
    validate_model_id(model_id)
    model_file = MODELS_DIR / f"{model_id}.json"
    try:
        with metadata_write_lock:
            model_file.unlink()
        return True
    except FileNotFoundError:
        return False


def load_all_models() -> list[ModelMetadata]:
    """Load all model metadata from individual files."""
    models = []
    if not MODELS_DIR.exists():
        return models
    for f in MODELS_DIR.glob("*.json"):
        data = _read_json(f)
        if data:
            try:
                models.append(ModelMetadata(**data))
            except Exception as e:
                logger.warning(f"Skipping invalid model metadata {f.name}: {e}")
    return models


# --- Index operations ---

def rebuild_index() -> list[dict]:
    """Rebuild index.json from individual model files."""
    with metadata_write_lock:
        models = load_all_models()
        index_data = [m.model_dump() for m in models]
        _atomic_write_json(INDEX_FILE, index_data)
    logger.info(f"Index rebuilt with {len(index_data)} models")
    return index_data


def load_index() -> list[dict]:
    """Load the cached index. Rebuilds if missing."""
    data = _read_json(INDEX_FILE)
    if data is not None and isinstance(data, list):
        return data
    return rebuild_index()
