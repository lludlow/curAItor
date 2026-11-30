"""
HuggingFace integration - browse repos, resolve files, download models.
"""
import logging
import re
from urllib.parse import quote, unquote, urlsplit
from typing import Optional

import httpx

from .. import config

logger = logging.getLogger(__name__)

HF_API_BASE = "https://huggingface.co/api"

_client: httpx.AsyncClient | None = None
_client_token: str | None = None


def _get_client() -> httpx.AsyncClient:
    """Get or create a shared httpx client for HuggingFace API calls.
    Recreates client if auth token has changed."""
    global _client, _client_token
    current_token = config.HUGGINGFACE_TOKEN
    if _client is None or current_token != _client_token:
        _client = httpx.AsyncClient(timeout=15, headers=_get_headers())
        _client_token = current_token
    return _client


def _get_headers() -> dict:
    """Build auth headers if token is available."""
    token = config.HUGGINGFACE_TOKEN
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


def parse_hf_url(url: str) -> Optional[dict]:
    """Parse an official HF model URL, retaining its requested revision."""
    parsed = urlsplit(url.strip())
    if (parsed.scheme != "https" or parsed.hostname != "huggingface.co"
            or parsed.port not in (None, 443) or parsed.username or parsed.password):
        return None
    parts = parsed.path.strip("/").split("/")
    if len(parts) < 2 or not all(parts[:2]):
        return None
    result = {"repo_id": "/".join(parts[:2]), "revision": "main", "filename": None}
    if len(parts) > 2:
        if parts[2] not in ("blob", "resolve", "tree") or len(parts) < 4 or not parts[3]:
            return None
        result["revision"] = unquote(parts[3])
        if parts[2] != "tree":
            if len(parts) < 5:
                return None
            result["filename"] = unquote("/".join(parts[4:]))
    return result


def _full_commit(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{40}", value or ""):
        raise ValueError("Hugging Face did not return a full commit SHA")
    return value.lower()


async def get_repo_info(repo_id: str, revision: str = "main") -> dict:
    """Fetch repository metadata from HuggingFace."""
    client = _get_client()
    resp = await client.get(
        f"{HF_API_BASE}/models/{repo_id}/revision/{quote(revision, safe='')}",
        headers=_get_headers(),
    )
    resp.raise_for_status()
    data = resp.json()
    return {
        "raw": data,
        "repo_id": data.get("modelId", repo_id),
        "commit": _full_commit(data.get("sha")),
        "author": data.get("author", ""),
        "description": data.get("description", ""),
        "tags": data.get("tags", []),
        "downloads": data.get("downloads", 0),
        "likes": data.get("likes", 0),
        "last_modified": data.get("lastModified", ""),
        "private": data.get("private", False),
        "gated": data.get("gated", False),
    }


async def list_repo_files(repo_id: str, revision: str = "main") -> list[dict]:
    """List files in a HuggingFace repo, filtered to model-relevant extensions."""
    client = _get_client()
    resp = await client.get(
        f"{HF_API_BASE}/models/{repo_id}/revision/{quote(revision, safe='')}",
        params={"blobs": True},
        headers=_get_headers(),
    )
    resp.raise_for_status()
    data = resp.json()

    commit = _full_commit(data.get("sha"))
    siblings = data.get("siblings", [])
    files = []
    for s in siblings:
        fname = s.get("rfilename", "")
        size = s.get("size", 0)
        ext = "." + fname.rsplit(".", 1)[-1] if "." in fname else ""
        is_model = ext.lower() in config.MODEL_EXTENSIONS
        files.append({
            "filename": fname,
            "size": size,
            "extension": ext,
            "is_model": is_model,
            "download_url": get_download_url(repo_id, fname, commit),
            "commit": commit,
            "sha256": (s.get("lfs") or {}).get("sha256"),
        })

    return files


def get_download_url(repo_id: str, filename: str, commit: str) -> str:
    """Build the direct download URL for a file."""
    return f"https://huggingface.co/{repo_id}/resolve/{_full_commit(commit)}/{quote(filename, safe='/')}"


async def search_models(query: str, limit: int = 20) -> list[dict]:
    """Search HuggingFace models by keyword."""
    client = _get_client()
    resp = await client.get(
        f"{HF_API_BASE}/models",
        params={"search": query, "limit": limit, "sort": "downloads", "direction": -1},
        headers=_get_headers(),
    )
    resp.raise_for_status()
    results = resp.json()

    return [
        {
            "repo_id": r.get("modelId", ""),
            "author": r.get("author", ""),
            "downloads": r.get("downloads", 0),
            "likes": r.get("likes", 0),
            "tags": r.get("tags", [])[:5],
            "last_modified": r.get("lastModified", ""),
        }
        for r in results
    ]
