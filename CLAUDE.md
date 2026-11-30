# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) and other coding agents when working with code in this repository. `AGENTS.md` is a symlink to this file.

## Project

curAItor is a self-hosted, Docker-based web UI for managing local AI model files. A **library** on a NAS is the source of truth, and selected files are synced to one or more **hosts** (inference machines). It was forked from gAItor (`kernelkaribou/gaitor`) and is now a separate project.

## Project rules

- This is a flexible local library for preserving and using models. Do not introduce mandatory immutable publication. Do not make the former AI Archive schema a prerequisite for ordinary model management.
- Retain exact Hugging Face commits for acquisition. Pinning source provenance does not prevent editing local files or metadata.
- Preserve existing metadata when adding fields.
- Import existing archives in place. Keep their original metadata snapshots, and do not overwrite personal edits on reimport.
- Original archive manifests remain historical source records with path maps. Do not require their old directory structure for new acquisition.
- Host destinations are independent of the library layout.
- Do not mutate a real library or inference host as part of tests. Use temporary directories.
- Run `make test` and `make build` before committing.
- Never commit credentials, local library inventories, private paths, model payloads, or environment files.
- Per-model action history was evaluated and deliberately removed as not worth the overhead for a single-user tool. Do not re-add it.

### Canonical managed layout

- Weights live at `<category>/<filename>` beneath the mounted library root.
- Durable model metadata lives beside each payload in `<filename>.json`, with supporting material in `<filename>.assets/`. The format is specified in `docs/portable-library-spec.md`.
- `.curaitor/` is a rebuildable catalog cache.
- Catalog-only models keep `.curaitor/supporting/` until explicitly exported.

### Offline layout migration

- Use `python -m backend.migrate_layout` only for approved offline normalization of old imported packages.
- Generate a plan first and stop the application before applying it.
- Preserve the catalog backups and journals, and verify all bytes.
- Never auto-migrate on startup.

## Commands

```bash
make setup-backend        # .venv + requirements.txt + pytest/pip-tools
make setup-frontend       # npm install in frontend/
make test                 # backend: .venv/bin/python -m pytest tests/ -v
make build                # frontend: node --test tests/*.test.js, then vite build
make dev-backend          # uvicorn backend.app:app on :8487 with --reload
make dev-frontend         # vite dev server
make lock-deps            # pip-compile requirements.in -> requirements.txt
make docker-dev           # docker-compose.dev.yml with ./test-library and ./test-dest

# Single test file / test
.venv/bin/python -m pytest tests/test_portable.py -v
.venv/bin/python -m pytest tests/test_sync.py::TestClassName::test_name -v
.venv/bin/python -m pytest tests/ -k "sidecar" -v
```

`make build` also runs the frontend tests. There is no linter configured.

For a local server, set `LIBRARY_PATH` and `HOSTS_ROOT` to scratch directories. They default to `/library` and `/hosts`.

Always use `.venv/` and never install packages globally. Node.js is only needed for frontend development and builds. Add Python dependencies to `requirements.in`, then run `make lock-deps`. Never edit `requirements.txt` by hand.

## Architecture

The FastAPI backend (Python 3.13, Pydantic schemas) serves:
- the REST API under `/api/`, with OpenAPI docs at `/docs`;
- a WebSocket at `/ws/tasks` for task progress;
- a health check at `/health` and a version check at `/api/settings/version`;
- the built Svelte 5 + Vite + Tailwind SPA from `frontend/dist`, at `/` with an SPA fallback. Production has no Node.js.

There is no database. Everything is JSON on the library mount, because SQLite file locking breaks on NFS/SMB. Writing one file per model keeps write conflicts small.

File transfers run server-side, directly between Docker volume mounts, because models can be 10–50 GB or more. The browser only receives progress over the WebSocket.

### Key concepts

- **Library**: the single source of truth for models, mounted at `/library`.
- **Hosts**: each host is a volume mount under `/hosts/`. Every synced model gets a `.{filename}.curaitor.json` sidecar there, so hosts describe themselves.
- **Categories**: ComfyUI-inspired model types (checkpoints, LoRAs, VAE, CLIP, and so on). Users can customize them.
- **Bookmarks**: metadata-only references to models, with no files stored. They are kept as `{uuid}.json` in `.curaitor/bookmarks/` with an `index_bookmarks.json` cache, and can be promoted to library models by downloading.

### Backend layout

`backend/routers/` holds thin HTTP layers: library, models, hosts, retrieve, bookmarks and settings. `frontend/src/lib/api.js` must match their endpoints.

The logic lives in `backend/services/`. These modules interlock:

- **`metadata.py`**: the `.curaitor/` catalog store. It keeps a per-model `{uuid}.json` plus a compiled `index.json`, written atomically. This catalog is a cache that can be rebuilt; it is not the authority.
- **`portable.py`**: the sidecar format (`<filename>.json` + `<filename>.assets/`), plus validation, containment and redaction. The schema is `backend/schemas/portable-model.schema.json`. This module knows nothing about the catalog.
- **`portable_catalog.py`**: connects sidecars and package manifests to the catalog.
  - Persist durable model metadata through `portable_catalog.persist_model`, which writes the sidecar first and then the catalog. Do not call `metadata.save_model` alone.
  - Never overwrite foreign or invalid sidecars, and keep unknown sidecar fields.
  - Legacy records with `portable: null` stay catalog-only until explicitly exported.
- **`packages.py`**: multi-file models (`kind: "package"`). A package is a directory with a `model.json` manifest and explicit variants. Every Hugging Face acquisition creates or extends one.
- **`preservation.py`**, **`civitai.py`**, **`huggingface.py`**: capture upstream source material separately from the editable metadata. That material includes API responses, original descriptions, previews and licenses. Civitai downloads require a published SHA-256 match. Captures go to `<filename>.assets/source/`.
- **`retrieval.py`**: the download pipeline.
- **`sync.py`**: library-to-host copies. Sync refuses to overwrite unmanaged host files.
- **`host_layouts.py`**: maps each category to a host folder, independently of the library layout.
- **`tasks.py`**: the background task manager. Worker threads broadcast progress over the WebSocket through the event loop recorded at startup.
- **`archive_import.py`**: imports AI Archive v2 `archive.json` manifests in place. `repair_imported_descriptions` runs at startup in the `app.py` lifespan.

### Docker

The Dockerfile is multi-stage and builds multi-arch images (amd64/arm64). `entrypoint.sh` applies PUID/PGID so file ownership works on NAS mounts. The default port is 8487 ("GATR" on a phone keypad).

## Testing notes

- `tests/conftest.py` only provides a `client` fixture.
- Each test module that touches the library defines its own autouse `temp_library` fixture (see `tests/test_library.py`). That fixture:
  - monkeypatches `config.LIBRARY_PATH`;
  - reassigns the module-level paths in `backend.services.metadata` (`METADATA_DIR`, `MODELS_DIR`, `INDEX_FILE`, ...), because those are computed at import.
- Copy that pattern for new test modules. Patching only `config` would leave the tests writing to the real paths.
- CI (`.github/workflows/build.yml`) runs pytest on Python 3.13, then builds the Docker image. The dev and feature workflows publish images to ghcr.io.

## Conventions

- **Branches:**
  - `main` is release-only and is updated by manual merge and tag from `dev`.
  - `dev` is the integration branch; pushes to it build the `:dev` image.
  - Feature branches are named `feature/{phase}-{short-description}` and target `dev`.
  - Keep the `upstream` remote (kernelkaribou/gaitor) for fetching original changes.
- **Commits:** use conventional commits (`feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`).
- **Version:** `VERSION` is read by the app and CI. Keep `frontend/package.json` in step with it.
- **API changes:** update the Pydantic schemas in `backend/schemas/` when API shapes change.
- **Metadata changes:** keep them backward compatible with existing `.curaitor/` directories and portable sidecars.
