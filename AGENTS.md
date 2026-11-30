# curAItor

Forked from gAItor (`kernelkaribou/gaitor`), now a separate project.

Read `.copilot-instructions.md` for architecture and development conventions.
Feature branches target `dev`; keep the upstream remote for fetching original changes.

This is a flexible local library for models to preserve and use. Do not introduce
mandatory immutable publication or make the former AI Archive schema a prerequisite
for ordinary model management. Retain exact Hugging Face commits for acquisition;
pinning source provenance does not prevent editing local files or metadata.

Preserve existing metadata when adding fields. Import existing archives in place,
keep their original metadata snapshots, and do not overwrite personal edits on
reimport. Host destinations are independent of library layout. Do not mutate a
real library or inference host as part of tests; use temporary directories.

Run `make test` and `make build` before committing. Never commit credentials,
local library inventories, private paths, model payloads, or environment files.


Canonical managed layout: weights live at `<category>/<filename>` beneath the
mounted library root. Durable model metadata lives beside each payload in
`<filename>.json` with supporting material in `<filename>.assets/`
(see `docs/portable-library-spec.md`); `.curaitor/` is a rebuildable catalog cache.
Catalog-only models keep `.curaitor/supporting/` until explicitly exported.
Use `python -m backend.migrate_layout` for approved offline normalization of old
imported packages. Generate a plan first, stop the application, preserve catalog
backups and journals, and verify all bytes. Never auto-migrate on startup. Original
archive manifests remain historical source records with path maps; do not require
their old directory structure for new acquisition.
