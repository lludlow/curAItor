# Council review: portable model library specification

## Review summary

- Scope: [Portable library specification](docs/portable-library-spec.md).
- Reviewers: independent coherence, feasibility, and security reviewers.
- Initial verdict: REQUEST_CHANGES.
- Final verdict: APPROVE from all three reviewers after revision and recheck.
- Risk: medium for the design; future implementation includes filesystem mutation
  and must satisfy its own tests before deployment.
- Changes: specification and this review record only. No runtime or live library changes.

## Findings and disposition

| Reviewer | Finding | Resolution |
|---|---|---|
| Coherence, feasibility | Manifest-last publication exposes unfinished payloads to scan. | Excluded acquisition staging, standalone publication markers, package directory publication, and recoverable package replacement rules. |
| Coherence | Verification invalidation lacks persisted observations and rebuild semantics. | Persist historical observations; treat current bytes as unverified after rebuild until rehashed. Stats are freshness hints, not proof. |
| Coherence | Retaining prior capture after failure could leave a false verified claim after mismatch. | Distinguish capture failures from confirmed mismatch; invalidate current verification while retaining source evidence and edits. |
| Coherence | Several quantizations have ambiguous shard ordinals. | Scope complete shard sets to each variant's weights list. |
| Feasibility | Existing loose groups and package creation have no defined transition. | Explicit Create package action, preserved legacy associations, package-aware catalog dispatch, and no automatic dependency inference or weight moves. |
| Feasibility | Export can strand the old catalog if assets are moved partway through. | Copy assets, publish portable metadata, leave existing catalog/assets intact; cleanup is separate. |
| Security | Supporting references and destination paths lack explicit containment rules. | Shared boundaries cover every reference, shard index, operation, and host destination, including escaping symlinks. |
| Security | Imported source URLs could bypass existing fetch restrictions. | Inert imported URLs; explicit operations retain public-host, redirect, credential, capture-limit, and rendering restrictions. |
| Security | Raw foreign metadata can leak paths or signed credentials despite a clean normalized sidecar. | Apply redaction to portable raw assets and unknown fields; preserve foreign originals in place without copying their sensitive fields. |

## Additional clarifications

- Initial import precedence is distinct from editing an existing authoritative record.
- Digest checks detect stale observations but do not promise atomic coordination
  with uncoordinated external writers. Version 1 supports one application writer.
- Read-only portable records remain browsable without sidecar rewrites.
- Three delivery increments establish standalone portability before package handling
  and then host/compatibility integration. Full completion requires all increments.
- Acceptance criteria increased from 12 to 19 to cover the identified scenarios.

## Validation and limits

The revised JSON example was parsed, and source/member/variant references were
checked. Markdown links and whitespace were checked. These checks validate the
document, not the planned software behavior.

Each reviewer reread the revised document and reported no remaining blockers in
their assigned area. Application tests, container builds, source downloads, and
live library mutations were not run for this documentation-only review. Runtime
correctness and security remain subject to the specification's acceptance gates.
