# Upstream note: recording origin for dated imports

Feature request: [NousResearch/hermes-agent#177179](https://github.com/NousResearch/hermes-agent/issues/177179). This request is separate from any plugin catalog submission.

## What works today

This plugin writes through the documented storage interface, `maintenance.import_sessions`. It preserves session start and end times and per-message timestamps, and it skips a session whose ID already exists. The plugin derives each session ID from the platform and the original conversation or branch ID, so repeating an import adds nothing.

## What is missing

Hermes has two import paths, and neither does both jobs:

| | `import_sessions` | `import_foreign_history` |
|---|---|---|
| Original timestamps | Yes | No, uses import time |
| Records origin (`origin_json.imported_from`) | No | Yes |
| Recognised by `find_foreign_import` | No | Yes |

Because `import_sessions` cannot record origin:

- Provenance (original IDs, branch grouping, fingerprint, hidden opening context) lives in a plugin-owned manifest beside the profile. It does not travel with a session that is exported or moved to another profile.
- Hermes's own duplicate check does not recognise these sessions. A second importer using `import_foreign_history` for the same conversation would create a duplicate.
- The plugin cannot tell that a session was deleted in Hermes until the import is refused.

## Request

Either of these would remove the manifest:

- Let `import_sessions` accept an origin for each session and store it as `origin_json`, with the same lookup `find_foreign_import` uses.
- Let `import_foreign_history` accept optional session start and end times and a timestamp per turn.

Useful extras: bounded, inert provenance beyond the three origin fields, and a per-session outcome so one refused session does not fail a whole batch.

## Transition plan for this plugin

When a release supports recording origin, switch new imports to it and backfill origin for sessions listed in the manifest, if Hermes offers a supported way to do that. Existing sessions must not need re-importing. Verify on disposable profiles first: a fresh profile, one seeded by this version, and a repeat pass. Compare timestamps, titles, source, branch identities and search hits.
