"""
Host management API endpoints.
"""
import asyncio
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
import logging

from ..services.sync import (
    list_hosts,
    get_host_models,
    get_sync_status,
    get_model_host_status,
    sync_model_to_host,
    remove_from_host,
    apply_rename_on_host,
    scan_host,
    link_host_model,
    import_from_host,
    add_ignore_pattern,
    get_ignore_patterns,
    remove_ignore_pattern,
    delete_unmanaged_file,
    validate_sync_readiness,
    classify_sync_error,
)
from ..services.metadata import load_model, load_all_models
from ..services.tasks import task_manager
from ..utils import validate_host_id as _validate_host_id

router = APIRouter()
logger = logging.getLogger(__name__)


def _check_host_id(host_id: str) -> str:
    """Validate host_id at router level, raise 400 on invalid."""
    try:
        return _validate_host_id(host_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid host ID")


class SyncRequest(BaseModel):
    model_id: str


class BulkSyncRequest(BaseModel):
    model_ids: list[str]

    def model_post_init(self, __context):
        if len(self.model_ids) > 100:
            raise ValueError("Bulk sync limited to 100 models at a time")


class RemoveRequest(BaseModel):
    model_id: str


class LinkRequest(BaseModel):
    relative_path: str
    library_model_id: str


class ImportRequest(BaseModel):
    relative_path: str
    name: str
    category: str = "other"
    description: str = ""
    tags: list[str] = []


class BulkLinkRequest(BaseModel):
    links: list[LinkRequest]

    def model_post_init(self, __context):
        if len(self.links) > 100:
            raise ValueError("Bulk link limited to 100 models at a time")


class IgnoreRequest(BaseModel):
    pattern: str = Field(max_length=500)


class DeleteFileRequest(BaseModel):
    relative_path: str


class ProfileImportRequest(BaseModel):
    """Import a host profile — list of model IDs to sync + ignore patterns."""
    model_ids: list[str] = []
    ignore_patterns: list[str] = []

    def model_post_init(self, __context):
        if len(self.model_ids) > 500:
            raise ValueError("Profile import limited to 500 models")


@router.get("/")
async def list_hosts_endpoint():
    """List all available hosts."""
    hosts = await asyncio.to_thread(list_hosts)
    return {"hosts": hosts, "count": len(hosts)}


@router.get("/{host_id}/models")
async def host_models(host_id: str):
    """List synced models on a host."""
    host_id = _check_host_id(host_id)
    try:
        models = await asyncio.to_thread(get_host_models, host_id)
        return {"models": models, "count": len(models)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{host_id}/status")
async def host_sync_status(host_id: str):
    """Get sync status comparing library with a host."""
    host_id = _check_host_id(host_id)
    try:
        status = await asyncio.to_thread(get_sync_status, host_id)
        return {"status": status, "count": len(status)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{host_id}/sync")
async def sync_model(host_id: str, req: SyncRequest):
    """Sync a single model to a host with progress tracking."""
    host_id = _check_host_id(host_id)
    model = load_model(req.model_id)
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")

    task_id = task_manager.create_task("sync", f"Syncing {model.name} to {host_id}")

    async def _do_sync():
        try:
            def progress_cb(copied, total):
                task_manager.update_progress(task_id, copied, total)
            result = await asyncio.to_thread(
                sync_model_to_host, req.model_id, host_id, progress_cb
            )
            task_manager.complete_task(task_id, f"Synced {model.name} to {host_id}")
            return result
        except Exception as e:
            task_manager.fail_task(task_id, str(e))
            raise

    atask = asyncio.create_task(_do_sync())
    task_manager.set_asyncio_task(task_id, atask)
    return {"task_id": task_id, "message": f"Sync started for {model.name}"}


@router.post("/{host_id}/sync/bulk")
async def bulk_sync(host_id: str, req: BulkSyncRequest):
    """Sync multiple models to a host with progress tracking."""
    host_id = _check_host_id(host_id)
    task_id = task_manager.create_task("sync", f"Bulk sync {len(req.model_ids)} models to {host_id}")

    async def _do_bulk_sync():
        succeeded = []
        failed = []
        total_models = len(req.model_ids)
        try:
            for i, model_id in enumerate(req.model_ids):
                model = load_model(model_id)
                model_name = model.name if model else model_id
                try:
                    def progress_cb(copied, total, idx=i):
                        overall = int(((idx + copied / max(total, 1)) / total_models) * 100)
                        task_manager.update_percent(task_id, overall,
                                                   f"Syncing {idx + 1}/{total_models}: {model_name}")
                    result = await asyncio.to_thread(
                        sync_model_to_host, model_id, host_id, progress_cb
                    )
                    succeeded.append({"model_id": model_id, "name": model_name})
                except Exception as e:
                    error_code, error_msg = classify_sync_error(e)
                    failed.append({
                        "model_id": model_id, "name": model_name,
                        "error_code": error_code, "error": error_msg,
                    })
                    logger.warning(f"Bulk sync failed for {model_id}: {e}")

            metadata = {"succeeded": succeeded, "failed": failed}
            msg = f"Synced {len(succeeded)}/{total_models} models"

            if not succeeded and failed:
                msg += " — all failed"
                task_manager.fail_task(task_id, msg, metadata)
            elif failed:
                msg += f" ({len(failed)} failed)"
                task_manager.complete_task_partial(task_id, msg, metadata)
            else:
                task_manager.complete_task(task_id, msg)
        except Exception as e:
            task_manager.fail_task(task_id, f"Bulk sync error: {e}")

    atask = asyncio.create_task(_do_bulk_sync())
    task_manager.set_asyncio_task(task_id, atask)
    return {"task_id": task_id, "message": f"Bulk sync started for {len(req.model_ids)} models"}


@router.post("/{host_id}/remove")
async def remove_model(host_id: str, req: RemoveRequest):
    """Remove a synced model from a host."""
    host_id = _check_host_id(host_id)
    try:
        result = await asyncio.to_thread(remove_from_host, req.model_id, host_id)
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{host_id}/apply-rename")
async def apply_rename(host_id: str, req: SyncRequest):
    """Apply a pending library rename on a host."""
    host_id = _check_host_id(host_id)
    try:
        result = await asyncio.to_thread(apply_rename_on_host, req.model_id, host_id)
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{host_id}/scan")
async def scan_host_endpoint(host_id: str):
    """Scan a host for unmanaged model files and match against library."""
    host_id = _check_host_id(host_id)
    try:
        result = await asyncio.to_thread(scan_host, host_id)
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{host_id}/link")
async def link_model_endpoint(host_id: str, req: LinkRequest):
    """Link an existing host file to a library model (hash verified)."""
    host_id = _check_host_id(host_id)
    try:
        result = await asyncio.to_thread(
            link_host_model, host_id, req.relative_path, req.library_model_id
        )
        return result
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        detail = str(e)
        status = 409 if "Hash mismatch" in detail else 404
        raise HTTPException(status_code=status, detail=detail)


@router.post("/{host_id}/link/bulk")
async def bulk_link_endpoint(host_id: str, req: BulkLinkRequest):
    """Link multiple existing host files to library models."""
    host_id = _check_host_id(host_id)
    task_id = task_manager.create_task("link", f"Linking {len(req.links)} models on {host_id}")

    async def _do_bulk_link():
        results = []
        errors = []
        for item in req.links:
            try:
                result = await asyncio.to_thread(
                    link_host_model, host_id, item.relative_path, item.library_model_id
                )
                results.append(result)
            except Exception as e:
                errors.append({"relative_path": item.relative_path, "error": str(e)})
        task_manager.complete_task(
            task_id, f"Linked {len(results)}/{len(req.links)} models"
        )
        return {"linked": results, "errors": errors}

    atask = asyncio.create_task(_do_bulk_link())
    task_manager.set_asyncio_task(task_id, atask)
    return {"task_id": task_id, "message": f"Linking {len(req.links)} models on {host_id}"}


@router.post("/{host_id}/import")
async def import_model_endpoint(host_id: str, req: ImportRequest):
    """Import a model from a host into the library (reverse sync)."""
    host_id = _check_host_id(host_id)
    task_id = task_manager.create_task("import", f"Importing {req.name} from {host_id}")

    async def _do_import():
        try:
            def progress_cb(copied, total):
                task_manager.update_progress(task_id, copied, total)
            result = await asyncio.to_thread(
                import_from_host,
                host_id, req.relative_path, req.name,
                req.category, req.description, req.tags,
                progress_cb,
            )
            task_manager.complete_task(task_id, f"Imported {req.name}")
            return result
        except Exception as e:
            task_manager.fail_task(task_id, str(e))
            raise

    atask = asyncio.create_task(_do_import())
    task_manager.set_asyncio_task(task_id, atask)
    return {"task_id": task_id, "message": f"Importing {req.name} from {host_id}"}


@router.post("/{host_id}/ignore")
async def ignore_pattern_endpoint(host_id: str, req: IgnoreRequest):
    """Add a pattern to the host's .curaitor-ignore file."""
    host_id = _check_host_id(host_id)
    try:
        result = await asyncio.to_thread(add_ignore_pattern, host_id, req.pattern)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Failed to write ignore file: {e}")


@router.get("/{host_id}/ignore")
async def list_ignore_patterns_endpoint(host_id: str):
    """List all ignore patterns for a host."""
    host_id = _check_host_id(host_id)
    try:
        patterns = await asyncio.to_thread(get_ignore_patterns, host_id)
        return {"patterns": patterns}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{host_id}/ignore")
async def remove_ignore_pattern_endpoint(host_id: str, req: IgnoreRequest):
    """Remove a pattern from the host's .curaitor-ignore file."""
    host_id = _check_host_id(host_id)
    try:
        result = await asyncio.to_thread(remove_ignore_pattern, host_id, req.pattern)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Failed to update ignore file: {e}")


@router.post("/{host_id}/delete-file")
async def delete_file_endpoint(host_id: str, req: DeleteFileRequest):
    """Delete an unmanaged file from a host."""
    host_id = _check_host_id(host_id)
    try:
        result = await asyncio.to_thread(delete_unmanaged_file, host_id, req.relative_path)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete file: {e}")


@router.get("/{host_id}/profile/export")
async def export_host_profile(host_id: str):
    """Export a host profile — all synced models and ignore patterns as JSON."""
    host_id = _check_host_id(host_id)
    try:
        host_models = await asyncio.to_thread(get_host_models, host_id)
        ignore = await asyncio.to_thread(get_ignore_patterns, host_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    now = datetime.now(timezone.utc)
    version = "unknown"
    try:
        with open("VERSION") as f:
            version = f.read().strip()
    except OSError:
        pass

    # Build model entries from sidecar data
    models = []
    for hm in host_models:
        models.append({
            "library_model_id": hm["library_model_id"],
            "library_name": hm.get("library_name", ""),
            "library_relative_path": hm.get("library_relative_path", ""),
            "current_filename": hm.get("current_filename", ""),
            "synced_at": hm.get("synced_at", ""),
        })

    timestamp = now.strftime("%Y%m%d%H%M%S")
    filename = f"{host_id}_{timestamp}_curaitor_export.json"

    profile = {
        "curaitor_profile_version": 1,
        "curaitor_version": version,
        "host_id": host_id,
        "exported_at": now.isoformat(),
        "models": models,
        "ignore_patterns": ignore,
    }

    return JSONResponse(
        content=profile,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{host_id}/profile/preview")
async def preview_profile_import(host_id: str, profile: dict):
    """Validate a profile against the current library and return what can be synced."""
    host_id = _check_host_id(host_id)

    # Verify host exists and get current state
    try:
        host_models = await asyncio.to_thread(get_host_models, host_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    profile_models = profile.get("models", [])
    if not isinstance(profile_models, list):
        raise HTTPException(status_code=400, detail="Invalid profile: models must be a list")
    if len(profile_models) > 500:
        raise HTTPException(status_code=400, detail="Profile exceeds 500 model limit")

    # Validate ignore_patterns type
    raw_patterns = profile.get("ignore_patterns", [])
    ignore_patterns = raw_patterns if isinstance(raw_patterns, list) else []

    all_models = await asyncio.to_thread(load_all_models)
    library_models = {m.id: m for m in all_models}

    # Build set of model IDs already synced on this host
    synced_ids = {
        hm["library_model_id"]
        for hm in host_models
        if hm.get("file_exists", False)
    }

    items = []
    for pm in profile_models:
        if not isinstance(pm, dict):
            continue
        model_id = pm.get("library_model_id", "")
        lib_model = library_models.get(model_id)
        already_synced = model_id in synced_ids

        # Status: already_synced > available (needs sync) > missing from library
        if not lib_model:
            status = "missing"
        elif already_synced:
            status = "synced"
        else:
            status = "available"

        items.append({
            "library_model_id": model_id,
            "profile_name": pm.get("library_name", ""),
            "profile_path": pm.get("library_relative_path", ""),
            "status": status,
            "available": lib_model is not None,
            "current_name": lib_model.name if lib_model else None,
            "current_category": lib_model.category if lib_model else None,
            "size": lib_model.size if lib_model else None,
        })

    return {
        "host_id": host_id,
        "profile_host_id": profile.get("host_id", ""),
        "exported_at": profile.get("exported_at", ""),
        "items": items,
        "ignore_patterns": ignore_patterns,
        "available_count": sum(1 for i in items if i["status"] == "available"),
        "synced_count": sum(1 for i in items if i["status"] == "synced"),
        "missing_count": sum(1 for i in items if i["status"] == "missing"),
    }


class ProfileValidateRequest(BaseModel):
    """Validate models before import — list of model IDs to check."""
    model_ids: list[str] = []

    def model_post_init(self, __context):
        if len(self.model_ids) > 500:
            raise ValueError("Validation limited to 500 models")


@router.post("/{host_id}/profile/validate")
async def validate_profile_import(host_id: str, req: ProfileValidateRequest):
    """Validate that selected models can be synced to a host.

    Checks source file existence, destination directory writability,
    and whether files already exist. Does not copy any data.
    """
    host_id = _check_host_id(host_id)

    if not req.model_ids:
        raise HTTPException(status_code=400, detail="No model IDs to validate")

    results = await asyncio.to_thread(validate_sync_readiness, req.model_ids, host_id)

    summary = {
        "ready": sum(1 for r in results if r["status"] == "ready"),
        "exists": sum(1 for r in results if r["status"] == "exists"),
        "error": sum(1 for r in results if r["status"] == "error"),
    }

    return {"results": results, "summary": summary}


@router.post("/{host_id}/profile/import")
async def import_host_profile(host_id: str, req: ProfileImportRequest):
    """Import a profile: bulk sync selected models and restore ignore patterns."""
    host_id = _check_host_id(host_id)

    # Verify host exists before creating background tasks
    try:
        await asyncio.to_thread(get_host_models, host_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # Validate all model IDs exist in library
    valid_ids = []
    for model_id in req.model_ids:
        try:
            model = load_model(model_id)
            if model:
                valid_ids.append(model_id)
        except ValueError:
            pass

    if not valid_ids and not req.ignore_patterns:
        raise HTTPException(status_code=400, detail="No valid models or patterns to import")

    # Restore ignore patterns (additive merge)
    patterns_added = 0
    for pattern in req.ignore_patterns:
        try:
            result = add_ignore_pattern(host_id, pattern)
            if result.get("added"):
                patterns_added += 1
        except (ValueError, OSError):
            pass

    if not valid_ids:
        return {
            "message": f"Restored {patterns_added} ignore patterns, no models to sync",
            "patterns_added": patterns_added,
        }

    # Bulk sync as a background task
    task_id = task_manager.create_task(
        "sync", f"Profile import: {len(valid_ids)} models to {host_id}"
    )

    async def _do_profile_sync():
        succeeded = []
        failed = []
        total = len(valid_ids)
        try:
            for i, model_id in enumerate(valid_ids):
                model = load_model(model_id)
                model_name = model.name if model else model_id
                try:
                    def progress_cb(copied, file_total, idx=i):
                        overall = int(((idx + copied / max(file_total, 1)) / total) * 100)
                        task_manager.update_percent(task_id, overall,
                                                   f"Syncing {idx + 1}/{total}: {model_name}")
                    result = await asyncio.to_thread(
                        sync_model_to_host, model_id, host_id, progress_cb
                    )
                    succeeded.append({"model_id": model_id, "name": model_name})
                except Exception as e:
                    error_code, error_msg = classify_sync_error(e)
                    failed.append({
                        "model_id": model_id, "name": model_name,
                        "error_code": error_code, "error": error_msg,
                    })
                    logger.warning(f"Profile import sync failed for {model_id}: {e}")

            metadata = {"succeeded": succeeded, "failed": failed}
            msg = f"Synced {len(succeeded)}/{total} models"

            if not succeeded and failed:
                msg += f" — all failed"
                task_manager.fail_task(task_id, msg, metadata)
            elif failed:
                msg += f" ({len(failed)} failed)"
                task_manager.complete_task_partial(task_id, msg, metadata)
            else:
                task_manager.complete_task(task_id, msg)
        except Exception as e:
            task_manager.fail_task(task_id, f"Import error: {e}")

    atask = asyncio.create_task(_do_profile_sync())
    task_manager.set_asyncio_task(task_id, atask)
    return {
        "task_id": task_id,
        "message": f"Syncing {len(valid_ids)} models to {host_id}",
        "patterns_added": patterns_added,
    }


class HostLayoutRequest(BaseModel):
    mappings: dict[str, str] = Field(default_factory=dict)


@router.get("/{host_id}/layout")
async def get_host_layout(host_id: str):
    from ..services.host_layouts import load_layout
    try:
        return {"mappings": await asyncio.to_thread(load_layout, _check_host_id(host_id))}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/{host_id}/layout")
async def set_host_layout(host_id: str, req: HostLayoutRequest):
    from ..services.host_layouts import save_layout
    try:
        mappings = await asyncio.to_thread(save_layout, _check_host_id(host_id), req.mappings)
        return {"mappings": mappings}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
