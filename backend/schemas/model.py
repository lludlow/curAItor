"""
Pydantic schemas for model metadata.
"""
from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
import uuid


class ModelSource(BaseModel):
    """Where a model was originally obtained from."""
    url: Optional[str] = None
    provider: Optional[str] = None  # "huggingface", "civitai", "upload", "manual"
    downloaded_at: Optional[str] = None
    model_id: Optional[int] = None
    version_id: Optional[int] = None
    file_id: Optional[int] = None
    published_sha256: Optional[str] = None
    repo_id: Optional[str] = None
    commit: Optional[str] = None
    filename: Optional[str] = None
    download_url: Optional[str] = None


class ModelMetadata(BaseModel):
    """Full metadata for a library model. Stored as {uuid}.json."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    filename: str
    category: str = "other"
    relative_path: str  # Path relative to library root
    size: int = 0
    hash: Optional[dict] = None  # {"sha256": "abc123..."}
    source: ModelSource = Field(default_factory=ModelSource)
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    base_model: Optional[str] = None  # Associated base model (e.g. "SDXL 1.0" for a LoRA)
    preservation: Optional[dict] = None
    archive_manifest_path: Optional[str] = None
    archive_snapshot: Optional[dict] = None  # Original imported metadata, retained after edits
    group_id: Optional[str] = None  # Shared UUID linking related models (e.g. LLM + mmproj)
    preview_image: Optional[str] = None
    thumbnail: Optional[str] = None  # Relative path to thumbnail within .curaitor/thumbnails/
    thumbnail_video: Optional[str] = None  # Looping card clip (mp4/webm) beside the thumbnail, for video previews
    kind: str = "file"  # "file" (standalone payload) or "package" (directory with model.json)
    # Package members, variants, and sources exactly as recorded in model.json.
    package: Optional[dict] = None
    # Model format and runtime compatibility for a standalone file (packages: per variant).
    format: Optional[dict] = None
    notes: str = ""
    overrides: list[str] = Field(default_factory=list)  # Fields personally set, including blanks
    # Recorded hash observation plus the derived current status (never trusted after rebuild).
    verification: Optional[dict] = None
    # Set once the model's sidecar is published and authoritative: {"digest", "read_only"?}.
    # None means a legacy catalog-only record awaiting explicit export.
    portable: Optional[dict] = None
    created_at: str = ""
    updated_at: str = ""


class SyncMetadata(BaseModel):
    """Sidecar metadata placed alongside a model on a host."""
    library_model_id: str
    library_name: str
    library_relative_path: str
    current_filename: str
    synced_at: str
    hash: Optional[str] = None
