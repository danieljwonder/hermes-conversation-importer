# Changelog

## 0.5.0

- Recover missing Codex Cloud dates from matching task and turn IDs. Review and results distinguish supplied, inferred and missing dates.
- Update can correct previously undated imports in place after a backup and transcript comparison. Edited or continued copies are left alone.

## 0.4.3

- Adds a licence and documents the restart needed after an update. No code changes.

## 0.4.2

- An export that is older than the copy in Hermes no longer offers to update that conversation. It is counted as "Hermes has a newer version" and left alone.

## 0.4.1

- Codex Cloud tasks read like the rest: the reply text, each pull request with its summary and diff, and the branch and files read in the reasoning. Raw task records are left out.

## 0.4.0

- Notes which model answered, in the reasoning of the first reply and wherever it changes.
- Shows ChatGPT memory updates as a "Saved to memory" line.
- Keeps image generation prompts in the reasoning of the reply that carries the picture.

## 0.3.1

- Lists the web pages a search returned in the reply's reasoning.

## 0.3.0

- Transcripts hold what you saw in the chat: prose, links, code and its output. Raw export records are left out.
- Guided import flow with progress. The typed confirmation is gone.
- Conversations imported earlier can be updated in place.
- Recognises imported chats that Hermes has relabelled after they were opened.

## 0.2.0

- Writes through the documented storage interface, keeping original dates.
- Codex Cloud tasks, alternate branches, optional attachment files, provenance manifest.
