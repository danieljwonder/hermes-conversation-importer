# Conversation Importer

Preview ChatGPT or Claude conversation exports in Hermes Desktop. The importer creates native sessions in a single local SQLite profile. This is an experimental plugin, not a first-party import utility.

## Before you start

Use a trusted single-user gateway on a secure connection. Keep the original ZIP and a separate backup. The plugin sends the entire ZIP to the active server, including files it does not import. Temporary copies and the session backup are private files, not separately encrypted. Do not install this on a shared or untrusted host. Review the privacy implications before importing work accounts into a personal profile.

This build targets Hermes Agent 1.1.1 with the SQLite persistence assembly. It uses internal portability and transaction APIs to retain dated messages and origin metadata together. These are not stable plugin APIs. Writes are gated to 1.1.1. On other versions only preview is intended, provided the plugin still loads. Test the new version against a disposable database before changing the gate. Update the Desktop and server halves together. No agent-facing tools or hooks.

## Desktop workflow

1. Install the repository using Hermes Plugins on the target profile and enable the backend. For a remote connection, install the Desktop half on the client as well. If needed, put `desktop/plugin.js` in the app-level `desktop-plugins/conversation-importer/` directory. Reload Desktop plugins and enable Conversation Importer.
2. Open **Conversation Importer** and select an export ZIP. Each platform shares one history across accounts in the current profile. No account label is stored.
3. **Preview archive** transfers the ZIP in chunks and checks existing origins without adding chats. Keep the tab open. The title list is paginated. Review all counts. If there are unexpected variants or missing messages, stop here.
4. To commit, type `IMPORT` and select the button showing the new session count. Do this with the profile idle; a large batch can hold the SQLite writer for several minutes. A failed preflight backup blocks the write. Session data and message text are checked in the transaction. Interrupted? Check the database and preview again before retrying.
5. **Clear staging** removes the temporary upload and preview. Abandoned jobs are swept periodically after an hour of inactivity while the process runs. A hard shutdown can leave temporary files behind. Backups remain under `conversation-importer/backups` in the profile home. Protect them like the profile itself. Restoring a full backup would also replace unrelated subsequent changes.

## What the counts mean

- **New:** eligible paths, including alternate replies as separate sessions. Common history is repeated across branches. Duplicate titles get a suffix.
- **Existing:** same platform, origin and message fingerprint. **Changed:** known origin, different content. **Legacy:** earlier unlabelled import. None are overwritten. Incremental imports add new threads and new branch IDs, not edits to existing sessions.
- **Review:** different copies of the same ChatGPT conversation. The importer groups matching first visible message IDs, times and content, prefers the largest graph, and holds unmatched alternate copies out of the write. The review list identifies titles, not a full diff. Resolve conflicts from the original exports before migration. Repeated records with one source ID use the largest graph, last on a tie. This is not a lossless archive merger.
- **Empty:** no importable path. No placeholder session is written.

The reader handles `conversations.json`, numbered shards, some aggregate wrappers and nested individual ChatGPT mappings, without extracting ZIP members. Limits: 4 GiB upload, 384 MiB per candidate JSON file, 768 MiB total candidate JSON, 2 GiB expanded session data, plus per-thread and host limits. Claude support covers chat exports, not local coding logs or project files. Keep the ZIP for original records, omitted metadata, attachment binaries and alternative versions. Consecutive same-role blocks are combined with original node timestamps retained in provenance. Undated turns use a preceding or conversation timestamp. Leading hidden ChatGPT context stays in provenance. Other historical context and tools are inert text, never actual tool calls. Resuming a thread can share content with the configured model. Treat imported instructions as untrusted.

## Optional memory submission

Off by default. Requires a separate `SEND` confirmation. Sends newly imported transcript text to a loopback Hindsight service on port 8888, bank `hermes`. Only use it if that service and its downstream model providers are trusted. Receipts beside the backup contain operation IDs. Submission is not proof of completed retention. Errors stop submission but do not roll back native chats. Session backup restoration does not remove these memories.

## Checks

Run in an environment with Hermes and FastAPI test dependencies:

```sh
python -m unittest -v test_import
node --input-type=module --check < desktop/plugin.js
hermes plugins validate .
```

Tests use synthetic data, disposable profiles and a loopback test receiver. They do not exercise the Electron loader or submit to a real memory service.
