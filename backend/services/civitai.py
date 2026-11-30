"""
CivitAI integration - search models, resolve URLs, download.
"""
import logging
import re
from typing import Optional
from urllib.parse import urlsplit, parse_qs

import httpx

from .. import config

logger = logging.getLogger(__name__)

CIVITAI_API_BASE = "https://civitai.com/api/v1"
# civitai.red (adult) and civitai.green (SFW) are front ends over the same model
# and version IDs; all API and download calls still go to civitai.com.
CIVITAI_HOSTS = frozenset({"civitai.com", "civitai.red", "civitai.green"})


def is_civitai_host(hostname: str | None) -> bool:
    hostname = (hostname or "").lower()
    return hostname in CIVITAI_HOSTS or any(hostname == "www." + host for host in CIVITAI_HOSTS)


def is_civitai_url(url: str | None) -> bool:
    try:
        return is_civitai_host(urlsplit((url or "").strip()).hostname)
    except ValueError:
        return False

_client: httpx.AsyncClient | None = None
_client_key: str | None = None


def _get_client() -> httpx.AsyncClient:
    """Get or create a shared httpx client for CivitAI API calls.
    Recreates client if API key has changed."""
    global _client, _client_key
    current_key = config.CIVITAI_API_KEY
    if _client is None or current_key != _client_key:
        _client = httpx.AsyncClient(timeout=15, headers=_get_headers())
        _client_key = current_key
    return _client


def _get_headers() -> dict:
    """Build auth headers if API key is available."""
    key = config.CIVITAI_API_KEY
    if key:
        return {"Authorization": f"Bearer {key}"}
    return {}


def parse_civitai_url(url: str) -> Optional[dict]:
    parsed = urlsplit(url.strip())
    if (parsed.scheme != "https" or not is_civitai_host(parsed.hostname)
            or parsed.port not in (None, 443) or parsed.username or parsed.password):
        return None
    query = parse_qs(parsed.query)
    model = re.fullmatch(r"/models/(\d+)(?:/[^/]*)?/?", parsed.path)
    version = re.fullmatch(r"/api/(?:download/models|v1/model-versions)/(\d+)/?", parsed.path)
    if not model and not version:
        return None
    return {"model_id": model.group(1) if model else None,
            "version_id": version.group(1) if version else query.get("modelVersionId", [None])[0],
            "file_id": query.get("fileId", [None])[0]}


def _raise_for_status(response: httpx.Response) -> None:
    # Civitai hides adult (civitai.red) models from anonymous API calls, so a
    # keyless 401/403/404 most likely means "needs a key", not "does not exist".
    if response.status_code in (401, 403, 404) and not config.CIVITAI_API_KEY:
        raise ValueError("Civitai did not return this model without an API key. Adult (civitai.red) "
                         "models require one: set CIVITAI_API_KEY and restart curAItor, then try again.")
    response.raise_for_status()


async def get_model_raw(model_id: str) -> dict:
    response = await _get_client().get(f"{CIVITAI_API_BASE}/models/{model_id}", headers=_get_headers())
    _raise_for_status(response)
    data = response.json()
    if str(data.get("id")) != str(model_id):
        raise ValueError("Civitai returned a different model")
    return data


async def get_version_raw(version_id: str) -> dict:
    response = await _get_client().get(f"{CIVITAI_API_BASE}/model-versions/{version_id}", headers=_get_headers())
    _raise_for_status(response)
    data = response.json()
    if str(data.get("id")) != str(version_id):
        raise ValueError("Civitai returned a different version")
    return data


async def resolve_file(url: str, model_id=None, version_id=None, file_id=None, local_sha256=None) -> dict:
    """Resolve exact server-side source identity; never fall back to another version."""
    parsed = parse_civitai_url(url)
    if not parsed:
        raise ValueError("An official Civitai model or version URL is required")
    values = {"model_id": model_id, "version_id": version_id, "file_id": file_id}
    for key, value in values.items():
        if value is not None and parsed[key] is not None and str(value) != str(parsed[key]):
            raise ValueError(f"Civitai {key} does not match the selected URL")
        values[key] = str(value or parsed[key]) if value or parsed[key] else None
    model_id, version_id, file_id = (values[k] for k in ("model_id", "version_id", "file_id"))
    model = await get_model_raw(model_id) if model_id else None
    if not version_id and local_sha256 and model:
        matches = [(v, f) for v in model.get("modelVersions", []) for f in v.get("files", [])
                   if (f.get("hashes", {}).get("SHA256") or "").lower() == local_sha256.lower()]
        if len(matches) != 1:
            raise ValueError("Cannot identify one exact Civitai version/file from the local hash")
        version_id, file_id = str(matches[0][0]["id"]), str(matches[0][1]["id"])
    if not version_id:
        raise ValueError("Choose an exact Civitai version and file before downloading")
    version = await get_version_raw(version_id)
    if model_id and str(version.get("modelId")) != model_id:
        raise ValueError("Civitai version does not belong to the selected model")
    model_id = str(version["modelId"])
    model = model or await get_model_raw(model_id)
    files = version.get("files", [])
    if file_id:
        selected = next((f for f in files if str(f.get("id")) == file_id), None)
    elif local_sha256:
        selected = next((f for f in files if (f.get("hashes", {}).get("SHA256") or "").lower() == local_sha256.lower()), None)
    else:
        selected = None
    if selected is None:
        raise ValueError("Choose an exact Civitai file; it was not found in the selected version")
    expected = (selected.get("hashes", {}).get("SHA256") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Civitai did not publish a valid SHA-256 for this file")
    if local_sha256 and expected != local_sha256.lower():
        raise ValueError("Local file does not match the published Civitai SHA-256")
    return {"model": model, "version": version, "file": selected, "sha256": expected,
            "download_url": f"https://civitai.com/api/download/models/{version_id}?fileId={selected['id']}"}


async def get_model_info(model_id: str) -> dict:
    """Fetch model details from CivitAI."""
    data = await get_model_raw(model_id)

    versions = data.get("modelVersions", [])
    return {
        "id": data.get("id"),
        "name": data.get("name", ""),
        "type": data.get("type", ""),
        "description": data.get("description", ""),
        "tags": data.get("tags", []),
        "stats": data.get("stats", {}),
        "creator": data.get("creator", {}).get("username", ""),
        "versions": [
            {
                "id": v.get("id"),
                "name": v.get("name", ""),
                "base_model": v.get("baseModel", ""),
                "files": [
                    {
                        "id": f.get("id"),
                        "sha256": f.get("hashes", {}).get("SHA256"),
                        "name": f.get("name", ""),
                        "size": f.get("sizeKB", 0) * 1024,
                        "type": f.get("type", ""),
                        "format": f.get("metadata", {}).get("format", ""),
                        "download_url": f.get("downloadUrl", ""),
                    }
                    for f in v.get("files", [])
                ],
                "images": [
                    {"url": img["url"], "type": img.get("type") or "image"}
                    for img in v.get("images", [])[:3] if img.get("url")
                ],
            }
            for v in versions
        ],
    }


async def get_download_url(model_id: str, version_id: Optional[str] = None) -> dict:
    """Get the primary download URL for a model version."""
    info = await get_model_info(model_id)
    versions = info.get("versions", [])
    if not versions:
        raise ValueError(f"No versions found for model {model_id}")

    version = versions[0]
    if version_id:
        version = next((v for v in versions if str(v["id"]) == str(version_id)), None)
        if version is None:
            raise ValueError("The requested Civitai version was not found")

    files = version.get("files", [])
    if not files:
        raise ValueError(f"No files found for version {version['id']}")

    primary = files[0]
    return {
        "download_url": primary["download_url"],
        "filename": primary["name"],
        "size": primary["size"],
        "version_name": version["name"],
        "model_name": info["name"],
    }


async def search_models(query: str, limit: int = 20, model_type: Optional[str] = None) -> list[dict]:
    """Search CivitAI models."""
    params = {"query": query, "limit": limit, "sort": "Most Downloaded"}
    if model_type:
        params["types"] = model_type

    client = _get_client()
    resp = await client.get(
        f"{CIVITAI_API_BASE}/models",
        params=params,
        headers=_get_headers(),
    )
    resp.raise_for_status()
    data = resp.json()

    return [
        {
            "id": item.get("id"),
            "name": item.get("name", ""),
            "type": item.get("type", ""),
            "creator": item.get("creator", {}).get("username", ""),
            "tags": item.get("tags", [])[:5],
            "stats": item.get("stats", {}),
        }
        for item in data.get("items", [])
    ]
