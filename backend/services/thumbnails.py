"""Model card thumbnails: a still poster image and, for video previews, a short looping clip.

Video LoRAs (Wan, Hunyuan, H3, ...) publish mp4 previews. The card shows a small
looping clip; the poster is the still frame shown while it loads. Civitai's image
CDN transcodes on request, so neither needs ffmpeg:

* ``.../<uuid>/transcode=true,width=450/<name>.mp4``          small mp4 clip
* ``.../<uuid>/anim=false,transcode=true,width=450/<name>.jpeg`` still first frame
"""

import logging
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from PIL import Image

from . import metadata
from .civitai import is_civitai_host

logger = logging.getLogger(__name__)

THUMB_SIZE = (400, 400)
CLIP_WIDTH = 450
MAX_STILL_BYTES = 12 * 1024 * 1024
MAX_CLIP_BYTES = 8 * 1024 * 1024
VIDEO_SUFFIXES = (".mp4", ".webm")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
CLIP_MEDIA_TYPES = {".mp4": "video/mp4", ".webm": "video/webm"}


def is_video_url(url: str | None, media_type: str | None = None) -> bool:
    """True when a preview URL (or its published type) is a video."""
    if media_type == "video":
        return True
    try:
        return Path(urlsplit(url or "").path).suffix.lower() in VIDEO_SUFFIXES
    except ValueError:
        return False


def civitai_variants(url: str) -> tuple[str, str] | None:
    """(small clip URL, still poster URL) for a Civitai CDN video, else None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or not host.startswith("image.")
        or not is_civitai_host(host[len("image.") :])
    ):
        return None
    segments = [s for s in parts.path.split("/") if s]
    # /<key>/<uuid>/<name> or /<key>/<uuid>/<options>/<name>
    if len(segments) not in (3, 4):
        return None
    key, guid, name = segments[0], segments[1], segments[-1]
    stem = name.rsplit(".", 1)[0]

    def build(options: str, filename: str) -> str:
        return urlunsplit(
            (parts.scheme, parts.netloc, f"/{key}/{guid}/{options}/{filename}", "", "")
        )

    return (
        build(f"transcode=true,width={CLIP_WIDTH}", f"{stem}.mp4"),
        build(f"anim=false,transcode=true,width={CLIP_WIDTH}", f"{stem}.jpeg"),
    )


def clip_suffix(data: bytes) -> str | None:
    """The container suffix for clip bytes, or None when they are not a playable video."""
    if data[4:8] == b"ftyp":
        return ".mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    return None


def poster_webp(data: bytes) -> bytes:
    """Downscale image bytes to the 400x400 WebP card thumbnail."""
    Image.MAX_IMAGE_PIXELS = 25_000_000
    with Image.open(BytesIO(data)) as image:
        image.thumbnail(THUMB_SIZE, Image.LANCZOS)
        mode = "RGBA" if image.mode in ("RGBA", "LA", "P") else "RGB"
        buffer = BytesIO()
        image.convert(mode).save(buffer, format="WEBP", quality=85)
    return buffer.getvalue()


async def _fetch(client: httpx.AsyncClient, url: str, limit: int) -> bytes:
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        if int(response.headers.get("content-length", 0)) > limit:
            raise ValueError("Thumbnail response too large")
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError("Thumbnail response too large")
    return bytes(data)


async def fetch_card(
    url: str, media_type: str | None = None
) -> tuple[bytes | None, bytes | None]:
    """Fetch a preview and return ``(poster_webp, clip)``. Either may be None.

    Raises when nothing usable could be produced.
    """
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15, read=60), follow_redirects=True
    ) as client:
        if not is_video_url(url, media_type):
            return poster_webp(await _fetch(client, url, MAX_STILL_BYTES)), None
        variants = civitai_variants(url)
        clip_url, poster_url = variants if variants else (url, None)
        clip = await _fetch(client, clip_url, MAX_CLIP_BYTES)
        if not clip_suffix(clip):
            raise ValueError("Video preview response is not an mp4 or webm clip")
        poster = None
        if poster_url:
            try:
                poster = poster_webp(await _fetch(client, poster_url, MAX_STILL_BYTES))
            except Exception as exc:  # a clip without a poster still plays
                logger.warning("Poster frame for %s unavailable: %s", url, exc)
        return poster, clip


async def card_from_capture(
    captured: dict, root: Path, prefix: str
) -> tuple[bytes | None, bytes | None]:
    """Build the card from the first captured preview in a staged source capture.

    ``root`` is the staging directory whose files are recorded under ``prefix``.
    Video previews prefer Civitai's small transcode over the full original.
    """
    previews = sorted(
        (
            item
            for item in captured.get("files", [])
            if item.get("kind") == "preview" and item.get("status") == "captured"
        ),
        key=lambda item: item["path"],
    )
    for item in previews:
        local = root / item["path"][len(prefix) :].lstrip("/")
        suffix = local.suffix.lower()
        try:
            if suffix in IMAGE_SUFFIXES:
                return poster_webp(local.read_bytes()), None
            if suffix not in VIDEO_SUFFIXES:
                continue
            if item.get("source_url") and civitai_variants(item["source_url"]):
                try:
                    return await fetch_card(item["source_url"], "video")
                except Exception as exc:
                    logger.warning(
                        "Small preview clip unavailable, using the original: %s", exc
                    )
            if local.stat().st_size <= MAX_CLIP_BYTES:
                data = local.read_bytes()
                if clip_suffix(data):
                    return None, data
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
    return None, None


def store_card(model_id: str, poster: bytes | None, clip: bytes | None) -> dict:
    """Replace the catalog thumbnail files for a model; return the model field values."""
    directory = metadata.THUMBNAILS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    remove_card(model_id)
    fields = {"thumbnail": None, "thumbnail_video": None}
    if poster:
        (directory / f"{model_id}.webp").write_bytes(poster)
        fields["thumbnail"] = f"thumbnails/{model_id}.webp"
    if clip:
        suffix = clip_suffix(clip) or ".mp4"
        (directory / f"{model_id}{suffix}").write_bytes(clip)
        fields["thumbnail_video"] = f"thumbnails/{model_id}{suffix}"
    return fields


def remove_card(model_id: str) -> None:
    for old in metadata.THUMBNAILS_DIR.glob(f"{model_id}.*"):
        old.unlink(missing_ok=True)
