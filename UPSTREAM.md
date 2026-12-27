# Upstream proposal (draft, not submitted)

## Support dated, idempotent imports through a documented plugin interface

The foreign history writer in `persistence/sqlite/housekeeping/_portability.py` takes role and content per turn. It records foreign origin and prevents duplicate adoption, but cannot represent original turn dates. The general session importer accepts timestamps but does not expose the same origin-based adoption contract. Can Hermes expose both behaviours together to plugins without requiring a private SQLite writer?

Example: import a thread started on 2023-12-31 at 23:59 UTC with a reply on 2024-01-01 at 00:01 UTC. The messages should remain on their respective days. Replaying the same source and foreign ID should return the existing session. Two unrelated conversations with the same title should both survive.

Proposed scope:

- Keep provider-specific parsing and archive handling outside core. Expose a documented, profile-scoped import operation with optional session start/end and turn timestamps. Retain current defaults when omitted.
- Record source, stable foreign ID and bounded, inert provenance. Support looking up existing origins for preview without raw database reads. Do not activate imported system instructions or tools.
- Validate before writing. Keep title collision handling, search indexing, deletion protections, duplicate detection and transaction ownership in core. Return per-session outcomes. Specify batch limits and failure semantics.
- Preserve compatibility for existing foreign import callers. Test timestamp boundaries, duplicate submissions, invalid payload rollback and isolation across profiles.

## Reader and writer transition

Keep the version-gated writer in the private build only. Once a supported release reaches the target host, verify its actual contract against disposable profiles. Include a profile seeded with previous imports, a fresh profile, and a repeat pass. Compare timestamps, titles, source, branch identities, search hits, backup integrity and failure behaviour. Existing chats must not require re-import. If supported provenance is narrower, define how to preserve the remaining metadata before switching.

For the catalog build remove private imports, direct storage access and fallback writes. Declare a tested minimum Hermes version. Validate a clean checkout, test actual Desktop installation and review privacy disclosures before any publication. Do not require a separate history viewer.
