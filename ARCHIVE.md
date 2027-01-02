# Optional conversation archive

## The live relay's archive

The live relay serves an archive at `/archive` on its own origin, authenticated with the node tokens it issues. Every node token can read every capture, and each node can upload only captures whose origin matches its own node name.

- The Cloudflare Worker relay (`relay-worker/`, the default; see [relay-worker/README.md](relay-worker/README.md)) stores the archive index in a Durable Object and chunks in an R2 bucket.
- The self-hosted Python relay (`scripts/live-hub.py serve`) stores the archive in `archive.db` beside the relay database (`--archive-db` picks another path).

A machine running `one-conv live serve` needs no extra setup. Its bridge runs `scripts/archive-sync.py` in the background every minute for Claude Code, Codex, Oh My Pi, `agy`, and Cursor CLI, and every 15 minutes for Cursor IDE chats (`ONE_CONV_ARCHIVE_SYNC_MINUTES` sets the interval; `0` disables it). Output goes to `archive-sync.log` in the bridge's state directory. Readers on that machine use the same relay settings, so `local chats`, `search`, `find`, `read`, and `thread` include every node's sessions. Setting `ONE_CONV_ARCHIVE_URL` to another URL takes precedence, and setting it to an empty string turns the archive off.

A live address identifies a session on every machine so an agent anywhere can read it and continue the work:

```sh
one-conv local thread worker-1/codex:019a... --no-mark-read --json
one-conv local thread macbook/claude:2d69d3d1-... --around 2026-10-19T14:05:00Z --context 3
one-conv local thread macbook/claude:2d69d3d1-... --around MESSAGE_ID
```

When `NODE` is this machine's node name, `one-conv` reads native history and falls back to the archive if the native files are gone. Any other `NODE` is read from the archive. A bare `<tool>:id` refers to this machine. `search` and `find` JSON rows include each session's `address`. The MCP `read_conversation` tool accepts the address as `query`, along with `around` and `context`.

## Self-hosted alternative: a standalone archive

This section, [Run a standalone archive locally](#run-a-standalone-archive-locally), and [Deploy the standalone archive on Railway or another host](#deploy-the-standalone-archive-on-railway-or-another-host) are optional. They describe running an archive without a relay, using a standalone server with its own shared token. Machines connected to a relay do not need this setup. The sync, freeing, and storage rules apply to both kinds of archive.

You can copy captured history to your own service and keep using `chats`, `find`, `search`, `read`, and `thread`. Provider filters and JSON shapes stay unchanged, and archived conversations render identically to native ones, including `--raw`. Archiving never deletes or modifies native history. Run Python scripts with `uv`.

## Run a standalone archive locally

Generate a private token and keep it out of shell history, source control, and logs. Set it as `ONE_CONV_ARCHIVE_TOKEN` for both the server and client.

```sh
export ONE_CONV_ARCHIVE_DATABASE_URL=sqlite:////absolute/path/archive.db
uv run scripts/archive-server.py
```

The database's parent directory must already exist. The server listens on `127.0.0.1:8000` by default; `HOST` and `PORT` override it. In another terminal:

```sh
export ONE_CONV_ARCHIVE_URL=http://127.0.0.1:8000
uv run scripts/archive-sync.py --source claude --source codex --limit 10
one-conv local search "your query" --json
one-conv local thread PROJECT --source claude --no-mark-read --json
```

`--source` is required and repeatable. `--project` filters by project path, and `--limit 0` (default) copies all discovered conversations in scope. Start with a small `--limit`. Cloud sources copy already-pulled provider caches and never log in or pull. Set the URL and token in the environment running `one-conv`, including its MCP server, and unset the URL for native-only reads. Archived conversations stay in their provider's `local` or `cloud` namespace. If the archive is unreachable or rejects the token, commands warn on stderr and return native history only.

## Sync behavior

- `archive-sync.py` keeps an installation ID in the `one-conv` state directory. When several installations upload the same conversation (from another machine or after a state reset), readers show the newest copy.
- A conversation is re-read when its main file's modification time, the `one-conv` version that captured it, or its source stamp changes, or when the archive's current revision differs from the one this machine last uploaded or confirmed. The source stamp covers every file a conversation reads, including files in a Claude session folder, a Cursor CLI store's write-ahead log, and a Cursor IDE conversation's database rows. Stamps are stored in `archive-stamps.json` in the state directory.
- Inside a Claude session folder, any file or subfolder that is already a symlink is skipped, and one replaced by a symlink during capture causes the read to fail. This applies to the session folder only.
- A conversation's own files outside that folder (its transcript, a Cursor CLI store, and its `meta.json`) must be regular files. If one is a symlink before or during capture, that conversation fails instead of archiving another file.
- For Claude Code, Codex, Oh My Pi, and Cursor CLI, each file is opened once without following symlinks, and turns, title, and token count are parsed from a private copy of those bytes so everything archived comes from the same read. Systems without no-follow file opens cannot archive these sources.
- The session ID, working directory, and title shown in listings are re-read from that private copy. If the session ID or working directory no longer matches the listing, or the copy lacks a working directory, that conversation fails and is retried on the next sync. A Claude Code project directory is accepted when it matches the project folder's name or appears in the captured transcript.
- A transcript Codex compressed to `.jsonl.zst` is archived under its `.jsonl` name with its uncompressed content, so compressing one uploads nothing and creates no second record. `--restore` writes the `.jsonl` file, which Codex reads too.
- Each native record is archived separately, even when records share a session ID (for example Codex subagent rollouts that share their parent's ID).
- Each upload names the revision it replaces so concurrent captures are rejected. An installation's current native record always becomes current, including rewrites of earlier turns or files restored from older backups, while earlier revisions stay readable by revision.
- Failed conversations are reported on stderr. Sync continues through remaining items and exits non-zero with uploaded, unchanged, and failed counts. Retry a changing source once it is idle.

## Automatic sync

When an archive is configured, `one-conv` commands launch a background sync if the last sync started more than 15 minutes ago, then return without waiting. Nothing is installed on the machine because sync runs only while `one-conv` is invoked. Set `ONE_CONV_ARCHIVE_SYNC_MINUTES` to change the interval, or `0` to disable automatic sync. Automatic sync covers every native source; `corpus` rows are imported copies with no native files.

Each sync writes its status to the state directory and appends to `archive-sync.log` there, readable only by the owner. While the last sync has failures, or automatic sync is enabled and none has completed for a day, every command prints a warning on stderr. Only one sync runs at a time, and a crashed sync blocks others for at most one hour.

## Freeing local space

Run:

```sh
uv run scripts/archive-sync.py --source claude --source codex --source omp --free-older-than 90
```

This syncs first, then deletes local Claude Code, Codex, and Oh My Pi conversations unchanged for 90 days whose every file exists byte for byte in the archive. Conversations are kept, with the reason printed, if the archive lacks any file, if a file changes during the check, if the session is running (`one-conv live` or held open by a process), or if its folders cannot be opened without following symlinks. Deletion traverses folders opened once at the start so a swapped folder cannot redirect it. Cursor conversations live in shared databases and are never deleted. Freed conversations still appear in every `one-conv` command, served from the archive.

Before deleting, freeing marks the archived capture as freed on this machine. `uv run scripts/archive-sync.py --restore SESSION` writes back each freed or missing record for that conversation (including Codex subagent records) from the newest copy available, then clears the mark. It writes only inside this machine's Claude Code, Codex, and Oh My Pi history folders and never overwrites a different file.

If a tool writes to a conversation after it was freed locally, the new file holds only the new turns. Sync refuses to upload it over the archived conversation, even after a state directory reset, and prints the recovery steps: move the new file aside, restore the conversation, and merge back what the moved file holds.

If the archive is unreachable, commands list archived conversations from the last cached listing and print a warning; opening a conversation that exists only in the archive fails until the archive is reachable again. Deletions never propagate between machines.

## What is stored

Each capture stores normalized turns used by renderers, search text, and original records (captured files for file-based sources, a consistent SQLite backup for Cursor CLI, and the conversation's database rows for Cursor IDE). External attachments and records missing from provider caches are excluded. The archive is not a full account backfill or a replacement for native backups.

Original records keep everything agents printed, including secrets. Anyone holding the archive token can read and upload every capture; the service provides no end-to-end encryption or multi-tenant isolation.

Captures transfer and store as zlib-compressed, content-addressed 1 MiB chunks, separately per field and original record. Requests stay under 16 MiB so captures of any size upload in batches, and appends transfer only the changed tail chunks. Reads fetch normalized turns and never original records.

## Deploy the standalone archive on Railway or another host

Build `archive/Dockerfile` from the repository root. Mount persistent storage, set `ONE_CONV_ARCHIVE_DATABASE_URL` to a SQLite file on that volume, and set a private `ONE_CONV_ARCHIVE_TOKEN`. Expose HTTPS because unencrypted remote HTTP is rejected. The container listens on `HOST=0.0.0.0` and `PORT` (default 8000). Run one service instance per SQLite file.

On Railway, use the current CLI or the `use-railway` skill to create a service and volume, set those variables, and set `RAILWAY_DOCKERFILE_PATH=archive/Dockerfile`. No Railway SDK, project ID, or hostname belongs in the runtime. Verify the deployment, authenticated reads, and persistence across redeploys, and configure volume backups before relying on the service for durable storage.

## Incremental metadata listing

`GET /v1/conversations?since=0` lists all heads in change-sequence order. Each page returns `items` in the standard metadata shape, `next` (an integer cursor or `null`), `sequence` (the read snapshot's watermark), and `generation` (the database's persistent UUID). Request `since=next` until `next` is `null`, merge items by key, and save the final page's `sequence` for the next refresh. Repeated keys replace earlier ones because a conversation can change between pages.

Store `generation` alongside the cached rows. If `generation` changes on any page, discard the cache and restart from `since=0` because a replaced database starts a new sequence space. Publish the merged cache only after every page succeeds. A server without these fields requires the legacy full listing. `since` cannot be combined with `after` or `query`; requests without `since` keep key-based pagination and substring search.

Successful head changes advance the sequence atomically, while identical revisions and failed commits do not. Archived heads have no deletion API. Any future deletion API must expose tombstones or invalidate the database generation. Existing SQLite databases receive baseline sequences automatically on startup.

## Add a backend

Implement `ConversationStore` in `archive/store.py` with paginated metadata listing (including an optional literal substring filter over search text), sequence-based delta listing with a persistent generation, manifest reads, chunk inventory, storage and reads, and an atomic commit that advances a conversation only from its expected revision. The server validates captures and derives keys, revisions, and search text. Set `ONE_CONV_ARCHIVE_STORE_FACTORY=your_package.module:factory`, which receives `ONE_CONV_ARCHIVE_DATABASE_URL`. The `/v1` HTTP contract and client stay unchanged. Only SQLite is verified; any other backend must pass the same test suite first.

## Verify

```sh
uv run --with-requirements scripts/archive-server.py --with-requirements scripts/archive-sync.py \
  --with pytest python -m pytest tests/test_archive.py -q
```

`tests/benchmark_archive.py` (run with `-s` instead of `tests/test_archive.py`) measures search speed over synthetic captures. Set `ONE_CONV_BENCHMARK_GIB` to control the volume of searchable text (default `0.25`).
