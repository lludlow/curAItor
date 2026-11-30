# Portable model library specification

Status: council-reviewed design. Increments 1 (standalone sidecars, export, authoritative
reads/writes, refresh, offline rebuild) and 2 (packages, variants, shards, projectors,
selective acquisition, Create package, format metadata) are implemented. Increment 3
(portable host sync, including the sync parts of criteria 4, 6, and 11) is not.
Review disposition: [Council review](../code-review-2026-11-29.md).

## Purpose

A model must remain identifiable and usable when its files are copied to another
machine or the application's `.curaitor` directory is deleted. Model metadata lives
beside its payload. `.curaitor` holds the application's catalog projection and
operational state, not the only copy of model information.

The library is editable. Files can be renamed, moved, replaced, and removed.
Exact acquisition identity remains recorded: Hugging Face downloads pin full
commits, and Civitai downloads identify the model, version, and selected file.
Portability does not impose an immutable archive or the former archive layout.

## Storage contract

### Standalone files

Append `.json` to the **complete payload filename**, preserving its extension:

```text
loras/
  sci-fi-environments-krea-2-base.safetensors
  sci-fi-environments-krea-2-base.safetensors.json
  sci-fi-environments-krea-2-base.safetensors.assets/
    source/model.json
    source/version.json
    previews/example.webp
llm/
  example-Q4_K_M.gguf
  example-Q4_K_M.gguf.json
```

The assets directory is optional. Its name is `<complete-filename>.assets`.
Sidecar references resolve relative to the sidecar's directory. Copy the payload,
sidecar, and referenced assets together to preserve the complete entry. Two files
with the same stem and different extensions have distinct sidecars and assets.

### Model packages

A package is a directory with a `model.json` manifest and its member files:

```text
llm/example-vision/
  model.json
  example-Q4_K_M-00001-of-00002.gguf
  example-Q4_K_M-00002-of-00002.gguf
  mmproj-example-f16.gguf
  model.json.assets/source/README.md
llm/example-transformers/
  model.json
  config.json
  tokenizer.json
  tokenizer_config.json
  model.safetensors.index.json
  model-00001-of-00003.safetensors
  model-00002-of-00003.safetensors
  model-00003-of-00003.safetensors
```

Package supporting material lives in `model.json.assets/`, following the same
`<complete-filename>.assets` convention as standalone files, so it never collides
with a publisher's own `assets/` folder. Package members do not need individual sidecars. The package manifest is their
metadata authority. Preserve publisher filenames, relative paths, and native shard
indexes. Do not rewrite tokenizer/config files to add catalog information.

`model.json` is recognized as our manifest only when it carries the schema marker
below. An unrelated publisher file with that name is never overwritten; report
the collision and require a different package boundary or explicit resolution.
Version 1 disallows nested managed packages and membership outside the package.

## Metadata format, version 1

Standalone sidecars and package manifests share one envelope. Required fields are
`schema`, `schema_version`, `kind`, `id`, `metadata`, and `files`. Packages also
require `variants`. JSON is UTF-8. IDs are UUIDs generated once and retained across
renames, refreshes, syncs, and catalog reconstruction.

```json
{
  "schema": "portable-model",
  "schema_version": 1,
  "kind": "package",
  "id": "c7af48cd-1028-42a5-a2b9-dca947c2d6b6",
  "metadata": {
    "name": "Example vision model",
    "category": "llm",
    "description": "My preferred local description.",
    "tags": ["vision"],
    "base_model": null,
    "notes": "",
    "overrides": ["name", "description", "tags"]
  },
  "sources": {
    "weights-source": {
      "provider": "huggingface",
      "url": "https://huggingface.co/example/vision-gguf",
      "repo_id": "example/vision-gguf",
      "commit": "0123456789abcdef0123456789abcdef01234567"
    }
  },
  "files": [
    {
      "id": "weights-1",
      "path": "example-Q4_K_M-00001-of-00002.gguf",
      "role": "weights",
      "source": "weights-source",
      "source_path": "example-Q4_K_M-00001-of-00002.gguf",
      "part": 1,
      "parts": 2
    },
    {
      "id": "weights-2",
      "path": "example-Q4_K_M-00002-of-00002.gguf",
      "role": "weights",
      "source": "weights-source",
      "source_path": "example-Q4_K_M-00002-of-00002.gguf",
      "part": 2,
      "parts": 2
    },
    {
      "id": "projector",
      "path": "mmproj-example-f16.gguf",
      "role": "vision-projector",
      "source": "weights-source",
      "source_path": "mmproj-example-f16.gguf"
    }
  ],
  "variants": [
    {
      "id": "q4_k_m",
      "name": "Q4_K_M with vision",
      "entrypoint": "weights-1",
      "weights": ["weights-1", "weights-2"],
      "required": ["projector"],
      "optional": [],
      "relationships": [
        {
          "role": "vision-projector",
          "file": "projector",
          "basis": "user-selected"
        }
      ]
    }
  ]
}
```

The example omits optional hashes, sizes, usage, and supporting material for
readability. Its repository and commit are illustrative.

### Field rules

| Field | Contract |
|---|---|
| `kind` | `file` or `package`. A file sidecar lists exactly one payload, whose path equals the sidecar filename without its final `.json`. |
| `metadata` | Effective editable name, category, description, tags, base model, and notes. `overrides` lists fields personally set, including deliberate empty values. |
| `sources` | Optional map of source identities. Every non-null file source reference must resolve here. Different members may use different repositories/providers. |
| `files[].id` | Unique within the document; relationships use these IDs so a path rename does not break links. |
| `files[].path` | Unique relative member path. No absolute paths, parent traversal, or symlinks escaping the managed boundary. |
| `files[].role` | `weights`, `vision-projector`, `config`, `tokenizer`, `chat-template`, `shard-index`, `license`, or `other`. Preserve unfamiliar roles when reading. |
| `files[].size` | Optional current byte size, refreshed when a file changes. |
| `files[].hashes` | Optional `sha256` of observed local bytes, with `hashed_at`. Separate from the publisher's hash. |
| `files[].published_hashes` | Optional publisher hashes, including `sha256`, tied to that file's source identity. |
| `files[].verification` | Recorded `status`: `verified`, `mismatch`, `unverified`, or `no-published-hash`; optional `checked_at`, `observed_size`, and `observed_mtime_ns`. These describe a historical observation; current verification is derived separately. |
| `files[].source_path` | Original source-relative filename, independent of an editable local path. |
| `files[].file_id` | Optional exact Civitai file ID; model/version IDs belong to the referenced source. |
| `files[].part`, `parts` | Optional positive shard ordinals. Shard ordinals are scoped to each variant’s `weights` list, which represents one weight set. Split sets must contain unique ordinals `1..parts` with consistent totals; never combine shards across variants. |
| `variants` | Package selections. Each has an entrypoint and explicit weights, required, and optional member IDs. An entrypoint may identify the first GGUF shard or a Transformers config. |
| `format`, `variants[].format` | Optional model format and runtime compatibility: on the document for a standalone file, per variant in a package. See *Model format and runtime compatibility*. |
| `variants[].relationships` | Links such as a projector, with `basis` of `publisher` or `user-selected` and optional source evidence. |
| `usage` | Optional base family, activation, recommended settings, and training details. Activation distinguishes `published`, `explicit-none`, and `not-published`. |
| `source_metadata` | Optional normalized publisher values and raw response/document references, separate from personal edits. |
| `supporting` | Optional list of local relative paths with roles, origin URLs, and available/unavailable status. Unavailable records include a reason rather than a fictitious local path. |
| `extensions` | Optional integration-specific data. Preserve unknown fields throughout the document on read/edit/write. |

Sources use a provider and public URL. Hugging Face sources require repository ID
and a full resolved commit for managed acquisitions. Civitai sources require model
and version IDs after resolution; selected files retain their own exact file IDs
and published hashes. Manual imports may omit source identity. Record missing
information as unknown rather than guessing it from a display name.

For a split variant, every weights member declares `part` and `parts`. Unsplit
variants omit both. An entrypoint must belong to the selected weights or required
files. Relationship targets must be included in those selections.

Timestamps, when present, are ISO 8601 with a timezone. No secrets, authorization
headers, machine mount paths, or expiring credential-bearing URLs enter portable
metadata. Public canonical URLs replace signed download URLs.

Every local reference follows the same containment policy: a standalone sidecar
may reference only its paired payload and its exact `.assets/` directory; all
package references remain inside the package directory. Apply this to supporting
files, raw-response references, previews, shard-index entries, imported names, and
rewritten host destinations. Reject absolute paths, parent traversal, escaping
symlinks, and references that alias metadata/assets with payload paths. Recheck
containment when reading, writing, copying, downloading, or deleting, including
destination parent symlinks.

Imported URLs are inert until an explicit download, refresh, capture, or hash-lookup
action. Preserve the existing public HTTPS host allowlist, per-redirect validation,
primary-host credential scoping, and bounded capture limits. A provider name in
JSON never authorizes sending a token to an arbitrary URL. Render descriptions
without active HTML and reject active URL schemes in links.

The secret-free rule also applies to raw responses and unknown
fields. Preserve their content except transport credentials and machine-specific
paths: sanitize those before writing portable assets, record that sanitization
occurred, and do not copy an unredacted original into the bundle. Unknown fields
that violate this rule are redacted rather than blindly retained.

### Model format and runtime compatibility

Names like GGUF, MLX, GPTQ, or EXL2 mix file formats, quantization methods, and the
software that runs them. Record them as separate fields so each stays accurate:

```json
"format": {
  "model_format": "gguf",
  "file_format": "gguf",
  "quantization_method": "gguf",
  "precision": "UD-Q4_K_XL",
  "compatible_runtimes": [
    {"runtime": "strata", "basis": "publisher", "evidence": "Repository name and model card"},
    {"runtime": "llama.cpp", "basis": "user-verified"}
  ]
}
```

| Field | Meaning | Suggested values (open vocabulary) |
|---|---|---|
| `model_format` | The ecosystem or packaging family; the one-dropdown label | `hf` (Transformers), `gguf`, `mlx`, `gptq`, `awq`, `exl2`, `exl3`, `onnx`, `other` |
| `file_format` | How tensors are stored on disk | `safetensors`, `gguf`, `pytorch`, `onnx` |
| `quantization_method` | How weights were quantized | `none`, `gguf`, `mlx`, `gptq`, `awq`, `exl2`, `exl3`, `compressed-tensors`, `bitsandbytes`, `qns` |
| `precision` | The publisher's exact label, never normalized; empty when none is provided | `BF16`, `FP8`, `Q4_K_M`, `UD-Q4_K_XL`, `IQ3_S`, `4.0bpw`, `W4A8` |
| `compatible_runtimes` | Runtimes that can load it, each with a `basis` | `basis`: `publisher` (stated by the source, with evidence) or `user-verified` |

Rules:

- All fields are optional and any string is accepted; suggested values are not a
  closed list. Unknown values are left empty rather than guessed. An absent
  `compatible_runtimes` entry means compatibility is unknown, not unsupported.
- `precision` is recorded only from an explicit publisher label (a quant label in a
  filename or folder, a GGUF header file-type name, or a declared dtype). It is
  never computed from bit counts, file sizes, or the quantization method. Files of any
  category may carry them; they are most useful for LLMs.
- A `.safetensors` extension alone never implies a quantization method; Safetensors
  is a storage format.
- Acquisition and import fill **suggestions** from local evidence only: file
  extension; a GGUF header's file type; `config.json` `quantization_config` (for
  example `quant_method` and bits) or `torch_dtype`; repository tags such as `mlx`;
  and the publisher's quant label from the filename or folder. Suggestions never
  require reading whole weight files or making network requests during a scan.
- `compatible_runtimes` is never inferred from the format. A `publisher` entry
  requires an explicit statement from the source (model card, repository name or
  tag) and records that evidence. A `user-verified` entry is a personal edit.
- Personal edits set overrides (`format.<field>` in `metadata.overrides` for a file,
  `variants[].overrides` for a package variant). Refresh may update suggestions for
  fields without overrides; it never replaces personal values.
- Variants in one package may differ: a repository can hold `BF16` safetensors and
  several GGUF quants side by side.
- Format and runtime fields are descriptive. They never drive package boundaries,
  variant membership, layout, or sync behavior; a runtime such as Strata is a
  compatibility entry, not a special case.

## Split files, projectors, and full repository downloads

One package can contain several quantizations. Each variant lists its complete
weight set and dependencies. A compatible projector can be referenced by several
variants without duplicating it. Cross-package dependencies are outside version 1;
copy the required projector into each independently portable package when needed.

Filenames and embedded metadata can suggest a relationship in the UI. They cannot
establish projector compatibility by themselves. Store a confirmed publisher
relationship or an explicit user choice. Unconfirmed suggestions remain separate
from usable variants.

Hugging Face acquisitions always create or extend a package, one package per source
repository, even when the first selection is a single file; other single-file
acquisitions (for example a Civitai LoRA) remain standalone. Different repositories
are different models, even when they share a base model: an original checkpoint, a
third-party GGUF quant of it, and a fine-tuned derivative are separate packages
related through `metadata.base_model` (taken from the model card when published).

Acquisition is selective. The user browses the repository at a pinned full commit
and chooses files or folders; nothing obliges downloading every quantization. A
variant is an explicit list of member files; folders and filenames are only grouping
hints. Shared dependencies, such as a projector, are single members referenced by
several variants. The application proposes variants for the user to adjust before
download: a numbered shard set (`-00001-of-0000N`) is one variant whose entrypoint
is shard 1; a folder of related files (for example `UD-Q4_K_XL/` or `S/` holding a
main file and a `-dense` companion) is one variant; a root projector is offered as a
dependency to confirm, never attached automatically. A variant's weights need not be
numbered shards; unnumbered companions are listed as weights or required files.

Selecting more files from a repository that already has a package adds variants to
it. Stage and verify the new members, move them into the package directory, and
publish the updated manifest last. Bytes required by already published variants are
never copied, overwritten, or moved for an addition; a member whose source commit
differs records its own source identity. Replacing or removing existing members uses
the controlled replacement described under *Downloads and source refresh*.

Package members keep their original repository-relative paths, not only their
filenames. The application never renames or flattens them, locally or on hosts,
because runtimes locate shards and companions by name and position.

Revision collisions are explicit. When a selection from a different commit includes
a path that already exists in the package with different content (a different
published hash, or an unknown hash at a different commit), never overwrite it and
never mix revisions inside a variant. Keep the existing variant intact and offer the
selection as a separate package for that revision. A path whose published hash is
identical across commits is the same content and is reused.

Verification is recorded honestly per member. With a published SHA-256, the download
must match it and is recorded as `verified`. Without one (for example a small file
stored in git rather than LFS), record the locally calculated SHA-256 with status
`no-published-hash`, usable for later integrity checks but never presented as
verification against the publisher.

For a full source download, record every selected downloaded file and preserve the
repository tree. Use native shard indexes to discover required weight files and
validate their presence. Include configs, tokenizer assets, chat templates, and
other declared dependencies in the variant. Unknown repository files remain
recorded as `other`; selecting the complete package includes them. The application
does not execute repository code or claim that successful sync proves inference.

### Creating packages from existing files

Provide an explicit **Create package** action. Preview selected members, destination
folder, variant definitions, and projector relationships before the requested
moves. The user may adopt an existing directory in place when it satisfies the
package boundary. Do not implicitly package a shared category directory.

Existing `group_id` associations remain loose associations, not dependency claims.
Export each member's association under `extensions.legacy_group_id` so it survives
rebuild without inferring compatibility or moving weights. Converting loose groups
requires the explicit package action. Preserve member source identity, edits, and
original IDs in `extensions.legacy_members` during conversion; a new package gets
a new ID. After successful publication, retire superseded standalone catalog entries
and sidecars so the package has one authority. Partial conversion reports actual
remaining paths and blocks conflicting import until resolved.

Package-aware catalog records point to the manifest, expose the members and variants,
and sum member sizes without pretending the directory is one payload. Existing
single-file edit, download, delete, source-refresh, and sync handlers must dispatch
by kind or reject unsupported operations clearly. Package refresh verifies members
against their respective sources; package edits apply at package level, and
per-file identities remain independent.

## Authority, scanning, and recovery

1. A valid native sidecar/package manifest is authoritative for durable metadata.
   `.curaitor` is a projection, never a competing metadata authority.
2. Scan reads metadata without hashing all weights or making network requests.
   It reports candidates, missing members, invalid manifests, and conflicts.
   Catalog import/rebuild materializes those records without fetching sources.
3. Recognized package members produce one package entry, not independent shard
   entries. Conflicting native sidecars inside a package are reported for
   resolution, not silently ignored or merged.
4. A foreign or malformed JSON file is never treated as our metadata merely
   because of its filename. Invalid native metadata stays untouched and produces
   a repairable issue, rather than a fresh empty sidecar over the top of it.
5. A bare payload remains importable as a manual entry. Cataloging writes its
   initial native sidecar. Recover existing portable metadata on read-only mounts
   without rewriting it; creating a sidecar for a bare payload requires write access. Category detection uses known paths and available
   metadata; ambiguous formats require review instead of defaulting to checkpoint.
6. Duplicate IDs at separate locations are conflicts. Exact source/hash matches
   can suggest duplicate content, but never silently merge records or delete files.
7. External moves retaining sidecars/package structure require only a rescan.
   An orphan sidecar after an external filename-only rename needs relinking;
   filename similarity alone never establishes ownership.
8. Retain recorded hash/verification evidence on rebuild, but report current local
   bytes as unverified until explicitly rehashed. A copied `verified` claim is
   never trusted as current proof. Within a running catalog, changed size/mtime
   invalidates current verification; unchanged stats are only a freshness hint,
   not proof against same-size or timestamp-preserving edits.
9. Custom category IDs survive in model metadata. Rebuild creates missing category
   definitions with fallback labels. Category presentation settings are separate.

Deleting `.curaitor` must not lose cataloged model names, edits, source identities,
hash records, usage, supporting material, or package relationships. Host mount
configuration, task progress, bookmarks without local payloads, and library UI
preferences are outside this model-portability guarantee. They are operational or
library-level data and are not reconstructed from model files.

## Lifecycle behavior

### Downloads and source refresh

Stage acquisitions under `.curaitor/transfers/`, which scans exclude. Verify
published hashes before marking acquisition complete. Publish a complete package
with a same-filesystem directory rename. For standalone payload/sidecar/assets
publication, first create `<complete-filename>.importing` at the destination,
publish the bundle, and remove the marker last. Scan ignores marked payloads and
reports abandoned markers as incomplete acquisitions after a restart. Transfer
state is operational; removing it during an active download is unsupported. A
failed publication must not expose final-name payloads as ordinary manual imports.
For updates to an existing package, stage new members and retain the prior valid
manifest until required new files are verified. Never overwrite bytes required by
the published version in place: publish a replacement package directory through a
controlled swap, retaining the old directory until success. Report/reconcile an
interrupted swap before scanning either copy as a separate completed package.

Refresh uses exact stored identities and verifies the local bytes against the
selected source file. It updates source metadata, usage, supporting material, and
verification results without changing payload bytes or personal overrides. Blank
personal values count as edits. Network/capture failures retain previous source
material and personal edits and report the failed operation. A confirmed local
hash mismatch is a separate outcome: persist the new observation and mismatch,
invalidate current verification, and retain prior source/hash evidence without
continuing to display a current verified claim. If persistence fails, mark the
active catalog entry unverified and surface the write failure. Offline rebuild
already treats historical verification as unverified until rehashed. A manual entry prompts for a source URL or offers hash lookup; it must
not show only a generic unsupported-provider error.

Civitai hash lookup can recover missing identity when the user invokes it. Accept
only an exact published file hash match. No automatic source choice from filenames
or model names. Hugging Face recovery requires an exact source selection and full
resolved commit. The original test LoRA can be repaired from its known version URL
and verified local hash; metadata erased earlier cannot be recovered offline from
the weights unless embedded metadata supplies it.

### Edits, moves, and writes

Write durable metadata before reporting success, then update the catalog cache.
Use a temporary file in the same directory and atomic replacement. Serialize
application writes per document and reject stale revisions using a content digest
to detect external edits observed before replacement. Version 1 supports one
application writer; a digest check cannot eliminate races with an uncoordinated
external writer during the final check/replace interval. External editors must
finish before application edits resume. A cache failure after successful
metadata publication is recoverable through rescan.

Standalone renames move the payload, sidecar, and associated assets and update all
local references. Moving a package moves its complete directory. Partial member
deletion/relocation must identify affected variants and require explicit handling;
never silently claim the remaining package is complete. Preflight collisions and
report partial filesystem failures with actual remaining paths. Multi-file moves
are not represented as a single atomic filesystem operation.

Unknown fields survive ordinary edits. Unsupported future schema versions are
visible but read-only until supported. Read-only libraries remain browsable;
metadata edits/import publication fail clearly without pretending to persist.
Do not rewrite weight headers merely to save catalog edits.

### Sync to inference hosts

Standalone sync includes its native sidecar and referenced assets. Package sync
offers a variant or the complete package. Variant sync includes all selected
weights, required files, available optional files, and supporting material needed
by its portable manifest. Missing required files block sync with their names.

Keep a package under its own directory beneath the host category destination to
avoid config/tokenizer collisions. Preserve member-relative paths. A variant-only
copy gets a manifest containing just the included files and variant; it retains
the package ID and is labeled as that selection. Rescanning multiple copies with
the same ID still uses the duplicate-ID conflict rule.

Host transfer status belongs in host/application state, separate from portable
model metadata. The existing `.{filename}.curaitor.json` host tracking files are
legacy operational records; they do not replace portable sidecars. Replace or
adapt that mechanism without dropping host sync detection during rollout.

## Compatibility and rollout

Importing other tools' metadata formats (for example SwarmUI or ComfyUI-Lora-Manager
sidecars) is out of scope; those projects informed this design only. Their files are
left alone: JSON at a sidecar path that lacks our schema marker is reported, never
interpreted as our metadata, and never overwritten. Embedded weight headers are
never rewritten.

Explicit edits to an existing native record are normal edits and set overrides.
For initial import, precedence is explicit import choices, then path-derived
defaults. Existing native metadata bypasses this initial-import precedence unless
the user explicitly edits it. Never assign ownership by directory enumeration order.

Existing catalogs need an explicit metadata export/adoption operation before their
`.curaitor` directory can be discarded safely. It copies referenced supporting assets beside their models, sanitizes portable
copies, and atomically publishes sidecars/manifests with rewritten references,
and verifies referenced files exist before declaring export complete. It neither
relocates weights nor requires old archive manifests. Existing native metadata
conflicts are reported, not overwritten. Scans and startup never perform destructive
layout migrations. Export leaves the old catalog and source assets intact; cleanup
is a separate explicit reset/removal operation. No migration journals, automatic
cleanup, or weight relocation are needed for export. There is no requirement to reconstruct discarded development
catalogs or retain historical capture generations.

Implementation should add JSON Schema validation and shared read/write/path helpers,
then connect acquisition, catalog import, metadata edits/refresh, package handling,
and host sync. Update the current README and architecture instructions when the
behavior ships; their `.curaitor`-only storage description remains current until then.
Retire the abandoned offline layout migration rather than making it a prerequisite.

Deliver in three increments, each keeping existing library behavior usable:

1. Standalone sidecars, metadata adoption/export, authoritative reads/writes, source
   refresh, and offline rebuild. Prove the original LoRA reset scenario first.
2. Explicit packages, legacy-group preservation, shards, projector relationships,
   full source acquisition, and package-aware catalog/UI operations.
3. Portable host sync for standalone bundles and package/variant selections.
   Do not claim this full specification complete
   until all three increments and their acceptance gates are delivered.

During transition, legacy entries may continue using their existing catalog records
until explicitly adopted. Never switch an entry to portable authority until its
sidecar/manifest and referenced assets have been published successfully.

## Acceptance criteria

All filesystem scenarios run in temporary test libraries. Live deployment testing
is separate and must not delete an actual library as part of an automated test.

1. A safetensors file, GGUF file, and another supported format each round-trip
   through their complete-filename sidecars. Same-stem files remain distinct.
2. Download the exact Civitai test version, store IDs and published/local SHA-256,
   edit its name/description/tags, delete test `.curaitor`, and import again. All
   identity, edits, usage, and supporting references return; refresh succeeds.
3. Move that complete standalone bundle to a different library root. Import and
   refresh work without any original absolute path or network access during scan.
4. A split GGUF package imports as one entry. Its variant syncs every shard plus
   its confirmed projector. Removing one shard or projector blocks that variant.
5. Two quantizations can share one projector inside a package. Unconfirmed
   filename-based pairing never becomes a confirmed dependency automatically.
6. A full source LLM package retains config/tokenizer/chat-template files, native
   shard indexes, unknown source files, and the full pinned commit. Complete and
   variant syncs emit accurate manifests with no dangling references.
7. JSON from another tool at a sidecar path is reported, not interpreted, and never
   overwritten. No publisher file is overwritten.
8. Refresh preserves intentional empty overrides and unknown fields. Failed
   refreshes retain the last usable record; hash mismatches are never verified.
9. Malformed JSON, future versions, duplicate IDs, path escape attempts, unrelated
   `model.json`, missing members, and conflicting manifests produce visible issues
   without data loss or traversal outside the managed boundary.
10. App-managed moves/renames carry metadata/assets. Interrupted writes, stale
    revisions, cache failures, and read-only mounts report accurate outcomes;
    recovery never replaces intact metadata with empty defaults.
11. Host sync copies portable metadata, honors category destinations, and retains
    existing host status behavior. A fresh catalog can import the host copy.
12. Exporting an existing catalog creates independent portable records and assets
    without moving weights. After removing only the test catalog, rebuilding
    reproduces its durable model metadata.

13. Scan during each download publication step never imports partial payloads.
    Restart with an abandoned standalone marker reports an incomplete acquisition.
14. Rebuild keeps historical hashes but shows current verification as unverified;
    explicit rehash can verify it. A mismatch after prior success clears the
    current verified claim even when supporting capture also fails.
15. Two split quantizations validate as separate complete shard sets; neither can
    borrow a missing shard from the other.
16. Malicious supporting references, native shard-index paths, and host destination
    symlinks cannot escape boundaries. Imported internal/redirecting URLs cannot
    bypass fetch policy or receive provider credentials.
17. Supporting material and unknown fields containing absolute paths and
    credential-bearing URLs produce sanitized portable metadata/assets; unredacted
    sources stay untouched.

18. Explicit packaging of loose GGUF/projector entries previews and performs only
    requested moves, preserves member metadata, and leaves one catalog authority.
    Ordinary group export never moves weights or assumes compatibility.
19. A failed export leaves the existing catalog/source assets usable. Interrupted
    package update preserves a recoverable old package and never appears as a
    successful mixed-version acquisition.
20. Selecting one numbered-shard quant folder, then later a BF16 file, from the same
    repository yields one package with two variants. The addition copies or rewrites
    no previously published bytes, and each variant's shard set validates alone.
21. A repository whose variants are a main file plus an unnumbered companion, with a
    shared root projector, produces variants listing both files; the projector is
    attached only after confirmation.
22. Format suggestions come from local evidence without network access during scan;
    unrecognized formats stay empty; personal format edits and `user-verified`
    runtimes survive refresh and rebuild; a `publisher` runtime records its evidence.

## References and borrowed patterns

- [SwarmUI model support](https://github.com/mcmonkeyprojects/SwarmUI/blob/64d50eb252a3f8ba7b3cd7452e333247f4aae235/docs/Model%20Support.md): embedded ModelSpec metadata, legacy metadata import, JSON sidecars.
- [SwarmUI settings](https://github.com/mcmonkeyprojects/SwarmUI/blob/64d50eb252a3f8ba7b3cd7452e333247f4aae235/src/Core/Settings.cs): sidecar edits can avoid rewriting model content.
- [ComfyUI-Lora-Manager metadata schema](https://github.com/willmiao/ComfyUI-Lora-Manager/blob/11a728659149121ee20c953d7db21b9175f049eb/docs/metadata-json-schema.md): alongside storage, full provider responses, usage information, editable fields, unknown-field preservation.

These are design references, not a claim of format equivalence. Our complete-filename
sidecars, relative paths, and package/variant relationships are specified here.
