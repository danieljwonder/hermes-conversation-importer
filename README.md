# Conversation Importer

Years of your thinking are sitting in ChatGPT and Claude. Conversation Importer brings them into Hermes, so your history lives in one place that you control.

Upload the official export ZIP in Hermes Desktop, check what will come across, and import. Each conversation becomes an ordinary Hermes session under its original date: searchable, readable, and ready to pick up again with whichever model you use now.

![The review screen: nine conversations ready to import](docs/screenshots/review.png)

## What you get

- **Your history, on its real dates.** A chat from March 2023 sits in March 2023, not on the day you imported it.
- **Chats that read like chats.** The transcript holds what you saw: your messages, the replies, links and code. Reasoning summaries, the web pages a search returned and which model answered are tucked under the reply's reasoning.
- **Pictures and files, inline.** Optionally bring the images, PDFs and audio from a ChatGPT export, shown with the messages they were sent in.
- **Every version you wrote.** Edited prompts and regenerated replies come across as their own sessions, so nothing you explored is lost.
- **Codex Cloud tasks.** Each one becomes a readable conversation with its pull requests and diffs.
- **Safe to run again.** A later export adds only what is new. It can update chats you imported before, never rolls one back to an older copy, and leaves alone any chat you have continued in Hermes.
- **A backup first.** Your Hermes history is copied before anything is written, and the export goes only to your own Hermes server.

![The finish screen after an import](docs/screenshots/finish.png)

## Look back on it with On This Day

Once your history is in Hermes, it is worth revisiting. I also built [On This Day](https://github.com/danieljwonder/hermes-on-this-day), a free companion plugin that shows the conversations you had on today's date in earlier years. Imported chats appear there on the right days, next to your Hermes ones.

The importer works on its own. On This Day gives all that history a way to resurface.

## Get started

1. Request your data export from ChatGPT or Claude in that product's settings, and download the ZIP when it arrives.
2. Install the plugin and restart Hermes:

   ```bash
   hermes plugins install danieljwonder/hermes-conversation-importer --enable
   ```

3. Open **Conversation Importer** from the sidebar in Hermes Desktop and drop in the ZIP.
4. Review what will come across, choose whether to include pictures and files, and import.

Needs Hermes 1.1.1 or later. The rest of this page is the detail: exactly what transfers, where things are stored and what the plugin touches.

## Which importer should I use?

- **ChatGPT or Claude web conversations:** Use this plugin with an export ZIP.
- **Codex Cloud tasks:** Included when the ChatGPT export contains `codex.json`. Each task becomes a `codex-cloud` session.
- **Local Codex CLI or Claude Code sessions:** Use Hermes's built-in `hermes sessions import --from codex` or `hermes sessions import --from claude`. Those read local session logs (`~/.codex/sessions`, `~/.claude/projects`), not export ZIPs.

The built-in picker reads files on the machine running the command. If Hermes runs remotely, copy the session JSONL securely to that host and run `hermes sessions import --from codex /path/to/session.jsonl` in the destination profile.

## What transfers and what does not

Plan on the ZIP being gone one day. Anything this plugin does not carry across is listed in the preview with a count before you import.

| In the export | In Hermes after import |
|---|---|
| Conversation text, in order | Yes, as a native session with the platform as its source |
| Original session and message dates | Yes |
| Edited prompts and regenerated replies | Yes. Each alternate branch is a separate, complete session. Shared earlier messages repeat in each branch |
| Codex Cloud tasks | Yes: the conversation, each pull request with its summary and diff, and the branch and files read in the reasoning. Missing dates can be inferred from matching task and turn IDs. Otherwise `[Undated]` tasks sort by import time |
| Web citations | Yes, as ordinary links in the reply |
| Model reasoning summaries | Yes, as the reply's reasoning, not in its text |
| Web pages a search returned | Yes, as a list of links in the reply's reasoning (first 100 per reply) |
| Which model answered | Yes, noted in the reasoning of the first reply and wherever the model changes. The session's own model setting is left alone, so resuming a chat uses your Hermes model |
| Memory updates | Yes, as a "Saved to memory" line in the reply |
| Image generation prompts | Yes, in the reasoning of the reply that carries the picture |
| Code the assistant ran, its output, and canvas documents | Yes, as code blocks and text in the reply. Never as live tool calls |
| Voice messages | The transcript, plus the audio file if you include files |
| Search calls, fetched web pages, memory writes, custom instructions and other internal records | No. The transcript holds what you saw in the chat |
| Attachment files (images, PDFs, audio) | Optional. Off by default. Shown with the message in new sessions. See below |
| Hidden opening context, original IDs, branch grouping, per-message source IDs | In the import manifest, not in the session |
| Copies of a conversation that add no visible message or file | No. Counted as **duplicate** |
| A conversation above Hermes's limit for one session (5 MiB or 10,000 messages) | No. Counted as **oversized** |
| Group chats (`group_chats.json`) | No. Counted |
| Files in the ZIP that no imported conversation refers to (for example the ChatGPT library) | No. Counted |
| Claude project files and local coding logs | No |

Claude exports contain attachment text but not the files, so the files option applies to ChatGPT exports.

## Before you start

This is a community plugin. It is not affiliated with OpenAI or Anthropic, and it is not a first-party Hermes import tool.

Use a trusted single-user Hermes on a secure connection. The plugin sends the entire ZIP to the connected Hermes server, including files it does not import. Temporary copies, the manifest, copied attachments and the session backup are private files, not separately encrypted. Do not install this on a shared or untrusted host. Review the privacy implications before importing work accounts into a personal profile.

Requires Hermes Agent 1.1.1 or later with the default SQLite session store. Tested on 1.1.1. Update the Desktop and server halves together. The plugin adds no agent-facing tools or hooks.

## The import, step by step

1. Install the repository using Hermes Plugins on the target profile and enable it. For a remote connection, install the Desktop half on the client as well. If needed, put `desktop/plugin.js` in the app-level `desktop-plugins/conversation-importer/` directory. Reload Desktop plugins and enable Conversation Importer.
2. Open **Conversation Importer** and select an export ZIP. Each platform shares one history across accounts in the current profile. No account label is stored.
3. **Continue** sends the ZIP to your Hermes server in chunks and compares it with what the profile already holds. Nothing is written. Keep the page open.
4. The review screen shows how many conversations are new, the period they cover and how many are already in Hermes. "What will not come across" lists everything left behind, with counts. You can browse the conversations if you want to.
5. Optionally tick **Include pictures and files**. If the export holds a newer version of a conversation you imported before, you can also tick **Update conversations already in Hermes**. Then select **Import**. Do this with the profile idle. The page shows each stage as it runs: backup, files, conversations.
6. When the import is verified, the uploaded ZIP and preview are removed from the server. **Cancel** on the review screen does the same. Abandoned uploads are swept after an hour of inactivity while the process runs. A hard shutdown can leave temporary files behind.

**Codex Cloud dates.** The review counts dates supplied by the export, inferred from IDs and unavailable. Results count only tasks actually saved. The manifest records the source for the task and each turn. Explicit dates take priority. Inference is a heuristic, not an OpenAI guarantee: only matching `task_e_` and role-specific turn IDs with the observed version and variant, plausible times since May 2025, an initial turn within five minutes and chronological turns qualify. A turn time indicates creation, not completion. If only a later turn has a usable date, the review identifies that approximation separately. Without a reliable date, the task keeps its `[Undated]` label and import-time position.

**Repairing an earlier import.** Review the same ZIP and select Update. Hermes has no session date setter, so after the usual backup the plugin uses a direct SQLite transaction per eligible task to adjust only the title, session bounds and active message timestamps. The original session and message IDs stay intact. It checks ownership, the import record, original title, transcript and activity under safeguards, and skips unsafe matches. A title collision can add a short suffix. Keep the original ZIP and backup: installing an older plugin does not undo a date repair.

An import can be repeated safely. Sessions already in Hermes are skipped. They are only replaced if you tick the update option, and then only if you have not continued the chat in Hermes: the session keeps its id and, except for Codex date repairs, its dates, and its transcript is replaced with the version in the export. If an import is interrupted, some sessions may already be written. Start again with the same ZIP to import the rest.

## What the counts mean

- **New:** sessions that will be written, including alternate branches. A title already in use gets a short suffix. Titles longer than Hermes allows are shortened; the full title is kept in the manifest.
- **Existing:** already in this profile with the same content. **Changed:** already in this profile, but the export holds a different version. Left alone unless you tick the update option. **Older:** already in this profile, and the copy in Hermes ends later than the one in this export. Never written or edited, so an old export cannot roll a conversation back. **Legacy:** imported earlier by another tool under the bare conversation ID. Never written or edited.
- **Unrecorded:** already in this profile, but missing from the manifest. Importing writes the missing manifest entry and leaves the session alone.
- **Duplicate:** another copy of a ChatGPT conversation that adds no visible message or file to the sessions being imported. Copies are grouped by their first visible message. Differences in hidden metadata or ordering alone do not make a copy distinct.
- **Oversized:** above Hermes's import limit for a single session. Not written.
- **Empty:** no importable path. No placeholder session is written.

A chat you deleted in Hermes stays deleted. The preview shows it as new, Hermes refuses it at import, and the result reports it as refused. Other sessions are unaffected.

## Upgrading and rolling back

After installing or updating the plugin, restart Hermes. The running server keeps the previous backend until it restarts, even when the installer reports that no restart is needed. If the import screens look new but the results do not match this README, that is the cause.

Each release is tagged (`v0.3.1`, `v0.4.0`, ...). A newer release can render conversations differently. When it does, the preview reports chats you imported earlier as having a newer version, and the update option rewrites them in place.

To go back: install the earlier tag with `hermes plugins install <repo> --ref <commit> --force`, restart Hermes, and run the same export through the update option again. The earlier release sees its own rendering as the newer version and restores it. Every update also takes a full backup of the session database first, listed under `conversation-importer/backups/`.

## Where things are stored

All paths are under the Hermes profile home.

- **Sessions:** in the Hermes session store, written through Hermes's own session importer. They remain if you remove this plugin.
- **`conversation-importer/manifest.jsonl`:** one line per imported session with the platform, original conversation and branch IDs, original title, content fingerprint, hidden opening context, source message IDs with their timestamps, and any copied files. The import is not reported as complete unless this is written. If the file is lost, nothing is re-imported, because a session's ID is derived from its platform and original ID, but that detail is gone. Back it up with the profile.
- **`images/conversation-importer/` and `attachments/conversation-importer/`:** copied attachment files, when you choose that option. Pictures (PNG, JPEG, GIF, WebP, BMP, checked by content) go under `images/`, everything else under `attachments/`. These are the folders Hermes keeps chat media in and serves to its apps. Files are stored once per content hash under their original names, so branches share one copy. Files are copied only. They are never opened, converted or run.
- **How files show up in a chat:** in new sessions, the message that carried a file gets one reference line per file, in the forms Hermes writes itself: `@image:<path>` for a picture you sent, `MEDIA:<path>` for other files and for anything in a reply. Hermes Desktop shows these with the message. The lines are text. Resuming an imported chat does not send the files to the model. Sessions already in Hermes get their files when you tick the update option.
- **`conversation-importer/backups/`:** a full copy of the session database taken before new sessions are written. A failed backup blocks the import. Protect backups like the profile itself. Restoring one also discards unrelated later changes. Remove old backups yourself.

## How it writes, and one limitation

New sessions are written with the documented storage interface (`persistence_assembly`, `maintenance.import_sessions`), which preserves dates. That interface cannot record where a session came from in Hermes's own origin field. Until it can, this plugin keeps provenance in the manifest beside the profile, and Hermes's built-in "already imported" check does not recognise these sessions. See [UPSTREAM.md](UPSTREAM.md) and [NousResearch/hermes-agent#177179](https://github.com/NousResearch/hermes-agent/issues/177179).

The reader handles `conversations.json`, numbered shards, some aggregate wrappers and nested individual ChatGPT mappings, without extracting ZIP members. Limits: 4 GiB upload, 384 MiB per conversation JSON file, 768 MiB total conversation JSON, 2 GiB expanded session data, 1 GiB per attachment file. Consecutive same-role blocks are combined. Undated turns use a preceding or conversation timestamp. Resuming an imported chat can share its content with the configured model. Treat imported instructions as untrusted.

## Optional memory submission

Off by default, behind its own tick-box. Sends visible conversation text from new ChatGPT and Claude sessions to a loopback Hindsight service on port 8888, bank `hermes`. Messages carry individual timestamps and are grouped by UTC day within each path, splitting long threads between messages. Each document is dated to its first included message. Shared messages are sent once per preview, not once per branch. Codex Cloud, hidden context, tool records and attachment files are excluded. Historical content can influence current observations through consolidation. Only use it if that service and its downstream model providers are trusted. Receipts beside the backup contain operation IDs. Submission is not proof of completed retention. Errors stop submission but do not undo the import. Restoring a session backup does not remove these memories.

## Disclosures

- **Network:** none to third parties. The optional memory submission posts to `127.0.0.1:8888` only. That service may call its own model providers.
- **Reads outside the plugin's data:** lists existing sessions through the storage interface, and reads the session database file directly to make the pre-import backup.
- **Writes outside the plugin's data:** new sessions, opt-in transcript updates and the SQLite date repair described above, and, only when you choose it, files under the profile's `images/conversation-importer/` and `attachments/conversation-importer/` folders.
- **No** shell commands, background services, stored credentials, telemetry or self-updating.

## Checks

Run in an environment with Hermes and FastAPI test dependencies:

```sh
python -m unittest -v test_import
node --input-type=module --check < desktop/plugin.js
hermes plugins validate .
```

Tests use synthetic data, disposable profiles and a loopback test receiver. They do not exercise the Electron loader or submit to a real memory service.

The screenshots show example conversations. MIT licensed.
