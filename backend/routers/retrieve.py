"""
External model retrieval API endpoints.
"""
import asyncio
import logging
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional

from .. import config
from ..services import huggingface, civitai
from ..services.retrieval import detect_provider, resolve_url, download_model
from ..services.tasks import task_manager

router = APIRouter()
logger = logging.getLogger(__name__)


class ResolveRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    filename: str
    category: str
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[list[str]] = None
    provider: Optional[str] = None
    thumbnail_url: Optional[str] = None
    thumbnail_type: Optional[str] = None  # "image" or "video"
    model_type: Optional[str] = None
    subfolder: Optional[str] = None
    base_model: Optional[str] = None
    page_url: Optional[str] = None
    civitai_model_id: Optional[int] = None
    civitai_version_id: Optional[int] = None
    civitai_file_id: Optional[int] = None


@router.get("/providers")
async def list_providers():
    """List supported providers and their configuration status."""
    return {
        "providers": [
            {
                "id": "huggingface",
                "name": "Hugging Face",
                "configured": bool(config.HUGGINGFACE_TOKEN),
            },
            {
                "id": "civitai",
                "name": "CivitAI",
                "configured": bool(config.CIVITAI_API_KEY),
            },
            {
                "id": "url",
                "name": "Direct URL",
                "configured": True,
            },
        ]
    }


@router.post("/resolve")
async def resolve_url_endpoint(req: ResolveRequest):
    """Parse and resolve a URL to show available files/versions."""
    try:
        result = await resolve_url(req.url)
        if result.get("error"):
            raise HTTPException(status_code=400, detail=result["error"])
        return result
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Failed to resolve URL: {e}")
        raise HTTPException(status_code=502, detail="Failed to resolve URL")


@router.post("/download")
async def download_model_endpoint(req: DownloadRequest):
    """Start a model download as a background task with progress tracking."""
    from ..services.tasks import CancelledByUser

    provider = req.provider or detect_provider(req.url) or "url"
    display_name = req.name or req.filename

    task_id = task_manager.create_task("download", f"Downloading {display_name}")

    async def _do_download():
        try:
            def progress_cb(downloaded, total):
                task_manager.update_progress(task_id, downloaded, total)

            model = await download_model(
                url=req.url,
                filename=req.filename,
                category=req.category,
                name=req.name,
                description=req.description,
                tags=req.tags,
                provider=provider,
                progress_callback=progress_cb,
                thumbnail_url=req.thumbnail_url,
                thumbnail_type=req.thumbnail_type,
                subfolder=req.subfolder,
                base_model=req.base_model,
                page_url=req.page_url,
                civitai_model_id=req.civitai_model_id,
                civitai_version_id=req.civitai_version_id,
                civitai_file_id=req.civitai_file_id,
            )
            task_manager.complete_task(
                task_id,
                f"Downloaded {model.name} to {req.category}",
            )
        except (CancelledByUser, asyncio.CancelledError):
            logger.info(f"Download cancelled: {display_name}")
            # The download pipeline removes its own unique staging file on cancellation.
        except Exception as e:
            logger.error(f"Download task failed: {e}")
            task_manager.fail_task(task_id, str(e))

    atask = asyncio.create_task(_do_download())
    task_manager.set_asyncio_task(task_id, atask)
    return {"task_id": task_id, "status": "started"}


@router.get("/hf/{repo_id:path}/files")
async def list_hf_files(repo_id: str):
    """List files in a HuggingFace repository."""
    try:
        files = await huggingface.list_repo_files(repo_id)
        return {"files": files, "repo_id": repo_id}
    except Exception as e:
        logger.error(f"Failed to list HF files: {e}")
        raise HTTPException(status_code=502, detail="Failed to list files")


@router.get("/civitai/{model_id}")
async def get_civitai_model(model_id: str):
    """Get CivitAI model details."""
    try:
        info = await civitai.get_model_info(model_id)
        return info
    except Exception as e:
        logger.error(f"Failed to get CivitAI model: {e}")
        raise HTTPException(status_code=502, detail="Failed to get model info")


# --- Hugging Face packages -------------------------------------------------------

class InspectRequest(BaseModel):
    url: str


class PackagePlanRequest(BaseModel):
    repo_id: str
    commit: str
    paths: list[str]
    separate_revision: bool = False


class PackageDownloadRequest(PackagePlanRequest):
    category: str = "llm"
    variants: Optional[list[dict]] = None
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[list[str]] = None
    base_model: Optional[str] = None
    attachments: Optional[list[dict]] = None  # projectors onto variants already in the package


def _collision_response(exc):
    return JSONResponse(status_code=409, content={"detail": str(exc), "collisions": exc.paths,
                                                  "package_id": exc.package_id})


@router.post("/hf/inspect")
async def inspect_hf_repo(req: InspectRequest):
    """Pin a repository to its full commit and list every file for selection."""
    from ..services.packages import inspect_repo
    try:
        return await inspect_repo(req.url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Failed to inspect Hugging Face repository: {e}")
        raise HTTPException(status_code=502, detail="Failed to read the Hugging Face repository")


@router.post("/hf/propose")
async def propose_hf_package(req: PackagePlanRequest):
    """Where a selection would go, which files are reused, and the proposed variants."""
    from ..services.packages import RevisionCollision, plan_acquisition, prepare_variants
    from ..services.portable import PortableError
    try:
        plan = await plan_acquisition(req.repo_id, req.commit, req.paths, separate_revision=req.separate_revision)
        info = await huggingface.get_repo_info(req.repo_id, plan["commit"])
        proposal, _variants = prepare_variants(plan, None, info.get("tags") or [])
    except RevisionCollision as exc:
        return _collision_response(exc)
    except PortableError as exc:
        # A proposal is only a starting point; report what the user must adjust.
        raise HTTPException(status_code=exc.status, detail=str(exc))
    target = plan["target"]
    return {"commit": plan["commit"], "proposal": proposal, "reuse": sorted(plan["reuse"]),
            "target": {"id": target.id, "name": target.name, "relative_path": target.relative_path} if target else None,
            "download_bytes": sum(f["size"] for p, f in plan["files"].items() if p not in plan["reuse"])}


@router.post("/hf/package")
async def download_hf_package(req: PackageDownloadRequest):
    """Validate a selection and its variants, then download it as a background task."""
    from ..services.tasks import CancelledByUser
    from ..services.packages import RevisionCollision, acquire, plan_acquisition, prepare_variants
    from ..services.portable import PortableError
    try:
        plan = await plan_acquisition(req.repo_id, req.commit, req.paths, separate_revision=req.separate_revision)
        prepare_variants(plan, req.variants, attachments=req.attachments)  # fail before any bytes move
    except RevisionCollision as exc:
        return _collision_response(exc)
    except PortableError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    label = req.name or req.repo_id
    task_id = task_manager.create_task("download", f"Downloading {len(req.paths)} file(s) from {label}")

    async def _run():
        try:
            def progress(done, total):
                task_manager.update_progress(task_id, done, total)
            model = await acquire(plan, variants=req.variants, category=req.category, name=req.name,
                                  description=req.description, tags=req.tags, base_model=req.base_model,
                                  progress_callback=progress, attachments=req.attachments)
            task_manager.complete_task(task_id, f"Saved {model.name} ({len(req.paths)} file(s))")
        except (CancelledByUser, asyncio.CancelledError):
            logger.info(f"Package download cancelled: {label}")
        except Exception as e:
            logger.error(f"Package download failed: {e}")
            task_manager.fail_task(task_id, str(e))

    task_manager.set_asyncio_task(task_id, asyncio.create_task(_run()))
    return {"task_id": task_id, "status": "started"}
