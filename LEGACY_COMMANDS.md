# Legacy command reference

These compatibility commands remain callable but are hidden from root help. Use [SKILL.md](SKILL.md) for the current `cloud`, `local`, `live`, and `board` interface.

Experimental cloud adapters are available through `one-conv cloud providers` and `one-conv cloud sync --help`. Read [PROVIDERS.md](PROVIDERS.md) before using them. Sign in with `one-conv cloud PRODUCT connect` (or `--login` for an account outside your everyday browser), and never present manual token copying as onboarding.

## Supported local sources

These commands read your own conversation history directly from each coding tool's local storage, read-only:

- **Claude Code.** `~/.claude/projects/<cwd-encoded>/<uuid>.jsonl`, one JSON-lines file per session in the Anthropic Messages API shape.
- **Codex CLI.** `~/.codex/sessions/<Y>/<m>/<d>/rollout-*.jsonl` and `~/.codex/archived_sessions/*.jsonl` in the OpenAI Responses API shape. Because Codex does not bucket files by project, `one-conv` groups sessions by their recorded `cwd`.
- **Cursor IDE.** One SQLite database at `~/Library/Application Support/Cursor/User/globalStorage/state.vscdb`. It uses a `composerHeaders` table (one row per chat, with a stored title and native unread flag) and a `cursorDiskKV` blob table keyed by `composerData:<id>` (bubble order) and `bubbleId:<composerId>:<bubbleId>` (each bubble's text). It is opened read-only (`mode=ro`) with no snapshot copy needed because SQLite WAL readers get a consistent view even on 1 GB+ databases.
- **Cursor CLI.** One directory per chat under `~/.cursor/chats/<workspace-hash>/<chat-id>/` (override with `CURSOR_CLI_HOME`). `meta.json` holds the working directory, stored title, and last-activity time, while `store.db` holds the transcript as one JSON message per `blobs` row. Subagent runs have no `meta.json` and are skipped. Unread state uses local bookkeeping.
- **Oh My Pi.** `~/.omp/agent/sessions/<cwd-encoded>/<timestamp>_<uuid>.jsonl` (override with `OMP_HOME`). Working directory, ID, and title live on the `session` event, and `one-conv` groups sessions by that recorded working directory. Unread state uses local bookkeeping.

Every backend normalizes into the same `Turn(ts, role, blocks)` shape so rendering, cleaning, and search work identically across sources.

## How to invoke

Invoke the CLI as `one-conv`, symlinked from `<repo>/bin/one-conv` into `~/.local/bin/one-conv` so `git pull` and local edits take effect immediately without reinstalling:

```bash
one-conv chats
```

If `one-conv` is not on `PATH`, run `<skill-dir>/bin/one-conv` directly (a PEP 723 script whose dependencies `uv` resolves on first run), or link it once:

```bash
ln -sfn <skill-dir>/bin/one-conv ~/.local/bin/one-conv
```

## Mental model

The legacy commands follow the same structure as Slack, one level up. A project (the directory an agent ran in) maps to a channel, and a session maps to a thread (an anchor message plus every turn in that session):

| Slack | Legacy `one-conv` |
| --- | --- |
| `channels` | `chats` |
| `read <channel>` (flat) | `read <query>` (every thread's anchor) |
| `read <channel> --expand-thread` | `read <query> --expand` |
| `thread <channel> <ts>` | `thread <query>` (uses `--session` or `--nth` instead of `ts`) |
| `search <query>` | `search <text>` |
| None | `find <text>` locates a thread by title across every project |
| None | `fork` and `send` continue a Claude Code thread, interactive or headless |
| None | `unread` tracks unread state natively for Cursor and locally for other tools |
| None | `--source claude\|codex\|cursor\|cursor-cli\|omp\|chatgpt` narrows any command to one backend |
| None | `chatgpt sync` pulls `chatgpt.com` web chats into the local cache |

Unlike Slack, every turn belongs to a session, so a project has no loose messages outside threads.

Because the same directory is often used with multiple tools, `chats` lists each `(source, project)` pair as its own tagged row, while `read`, `thread`, `search`, `find`, and `unread` merge all sources for a directory when your query exactly matches that directory's name. Pass `--source` to restrict any command back to one backend.

## When to use

Use these commands to recall, search, or review past coding-agent conversations across tools. Every command except `fork`, `send`, and `port` is read-only. Those three launch a real agent process and default to a dry run until `--yes` is passed.

## Commands

### `one-conv chats [--source S] [--limit N] [--json]`

Lists projects across every source, most recently active first, showing the real working directory, source, thread count, last-active timestamp, and nonzero unread count. The same directory can appear on multiple rows, once per source with history there.

### `one-conv read <query> [--source S] [--expand] [--limit N] [--match N] [--raw] [--include-subagents] [--no-mark-read] [--json]`

Shows a project's top-level thread list rather than a single thread (use `thread` for one session). Searches all sources unless `--source` narrows it, and merges every source when `<query>` matches a directory name exactly:

```bash
one-conv read myproject                     # every thread's anchor across all sources for that project
one-conv read myproject --source cursor     # only Cursor's threads
one-conv read myproject --expand            # full content of every thread
one-conv read myproject --expand --limit 5  # full content of the 5 most recent threads
one-conv read myproject --raw               # with --expand, include thinking and tool blocks
```

Without `--expand`, `--limit` caps listed threads and nothing is marked read. With `--expand`, `--limit` caps how many threads are printed in full (turns per thread are not capped; use `thread --limit` for that) and marks every rendered thread read unless `--no-mark-read` is passed.

### `one-conv thread <query> [--source S] [--session UUID | --nth N] [--limit N] [--match N] [--raw] [--include-subagents] [--no-mark-read] [--json]`

Reads one thread in full, using a session UUID or recency position (`--nth`). When a query merges multiple sources, `--nth` ranks across all of them by recency:

```bash
one-conv thread myproject                    # most recently active thread, any source
one-conv thread myproject --source codex     # most recent Codex thread
one-conv thread myproject --nth 2            # second most recent thread
one-conv thread myproject --session a1b2c3d4 # exact thread by UUID or composerId prefix
one-conv thread myproject --limit 20         # last 20 turns only
one-conv thread myproject --raw              # include thinking and tool_use/tool_result blocks
```

Compact mode (default) prints only genuine user text and assistant prose. Each backend strips its own noise:

- Claude Code strips `<system-reminder>` and `<task-notification>` blocks, collapses slash-command wrappers to `/name`, drops pure tool-calling turns, and drops injected follow-up `user` turns that occur without an intervening assistant turn (such as expanded `SKILL.md` bodies or slash-command prompts). Subagent and sidechain forks are excluded unless `--include-subagents` is passed.
- Codex hides its `developer`-role permissions and sandbox preamble and drops the `AGENTS.md` dump prepended as a synthetic `user` turn by content prefix.
- Cursor bubbles are already clean user and assistant pairs.

`--raw` disables all cleaning and shows thinking and full `tool_use` and `tool_result` blocks. Reading marks the thread read unless `--no-mark-read` is passed.

### `one-conv search <text> [--source S] [--project QUERY] [--limit N] [--offline] [--json]`

Searches local transcripts and connected ChatGPT accounts together without a preceding sync. Pass `--offline` to skip network requests. Online failures print to stderr while local results are still returned, and Keychain access never opens a password prompt. Narrow results with `--project` or `--source`.

A fast pre-filter runs before full parsing, using raw-bytes substring checks on JSONL files for Claude Code and Codex and one batched SQL `LIKE` query for Cursor's SQLite store. `search` returns one row per matching turn; use `find` for title-only, one-row-per-thread matching.

### `one-conv find <text> [--source S] [--limit N] [--json]`

Finds threads by title across all projects and sources, returning one row per thread, most recently active first. Cursor stores real thread titles, while Claude Code and Codex derive titles from the first substantive user message.

### `one-conv unread [--source S] [--project QUERY] [--limit N] [--mark-all-read] [--json]`

Lists threads with unseen activity, most recently active first. Claude Code, Codex, Cursor CLI, and Oh My Pi track unread state locally in `~/.config/one-conv-cli/read-state.json` (override with `ONE_CONV_STATE_DIR`). A thread stays unread until opened with `thread` or `read --expand` (or cleared with `--mark-all-read`), and new activity marks it unread again. Cursor IDE tracks its own unread flag natively; `one-conv` reads it without writing to it, and `--mark-all-read` skips Cursor IDE threads.

```bash
one-conv unread                        # all unread threads across projects and sources
one-conv unread --project myproject    # scoped to one project
one-conv unread --source claude        # scoped to one backend
one-conv unread --mark-all-read        # mark all local-bookkeeping threads read
```

On first run, existing local history appears unread until you run `unread --mark-all-read`. `chats` shows per-project unread counts, and `read` prefixes unread rows with `●`.

### `one-conv chatgpt sync [IDS...] [--search TEXT] [--limit N] [--refresh] [--assets] [--until-complete] [--wait SECS] [--max-rounds N] [--account ID|EMAIL] [--json]`

Pulls `chatgpt.com` web chats into `~/.cache/one-conv-cli/chatgpt/<account>/` (override with `ONE_CONV_CHATGPT_CACHE`) so every other command can read them offline.

Sign in to `chatgpt.com` in Chrome, Arc, Brave, or Edge first. `one-conv` reads the browser cookie store (decrypted with the macOS Keychain key) and sweeps every signed-in profile into separate account caches. Already-synced accounts remain readable after you sign out.

```bash
one-conv chatgpt accounts                         # cached and signed-in accounts
one-conv chatgpt sync                             # sync every signed-in account
one-conv chatgpt sync --account me@gmail.com      # sync one account
one-conv chatgpt sync --refresh                   # refetch bodies even when unchanged
one-conv read "chatgpt:me@gmail.com"              # read the synced cache
```

- **Attachments.** Uploads and inline images appear in transcripts with their original filenames (`[image_asset_pointer: pfp.jpeg]`). Pass `--assets` to download the files into `<account>/assets/<file_id><ext>`. Downloads are off by default because each file uses two extra requests against the rate quota, and are deduplicated by file ID. Permanent 404s for older deleted attachments are counted separately from rate-limited deferrals.
- **Scoped versus full sync.** Scope `chatgpt sync` by `--search` or explicit IDs to fetch specific conversations in seconds rather than hours:

```bash
one-conv chatgpt sync --search "assurance habitation"  # matching conversations only
one-conv chatgpt sync 690326c8-...                     # specific conversation IDs
one-conv chatgpt sync                                  # entire account (can take hours)
```

Scoped syncs skip the account listing and report each conversation as `synced`, `gone from chatgpt.com`, or `rate-limited, retry later`. Avoid running a scoped sync alongside a full sync because they share the same rate quota.

An unscoped full sync is optional; `chatgpt search` followed by a scoped `chatgpt sync` already reaches your entire history on demand.

`chatgpt.com` enforces a strict quota and returns HTTP 429 after a few back-to-back conversation reads. Sync backs off, retries, and reports remaining conversations rather than dropping them. Re-running skips unchanged cached conversations (checked via server `update_time`). Pass `--until-complete` to repeat passes every `--wait` seconds (default 900) up to `--max-rounds`, re-authenticating each round and treating permanent 404s as settled. Interrupting is safe because progress lives in the cache:

```bash
one-conv chatgpt sync --assets --until-complete
```

### `one-conv chatgpt search <text> [--limit N] [--account ID|EMAIL] [--json]`

Queries `chatgpt.com`'s own search index across your entire account history, including unsynced conversations (marked `(not synced)`). Each hit includes a matching snippet, and a scoped `chatgpt sync` downloads the full conversation when needed.

| Command | Reads | Covers |
| --- | --- | --- |
| `one-conv search <text>` | Local cache, offline | Every source, synced items only |
| `one-conv chatgpt search <text>` | `chatgpt.com`, live | Entire ChatGPT history |

```bash
one-conv chatgpt search "assurance habitation"
one-conv chatgpt search "recette" --limit 50 --json
```

### `one-conv skill-usage [--since-days N] [--recent N] [--json]`

Claude Code only. Counts `Skill` tool invocations (`{"name": "Skill", "input": {"skill": "<name>"}}`) across main project transcripts without scanning subagent turns, printing one row per skill with count and last-used timestamp, most recently used first:

```bash
one-conv skill-usage                     # all invoked skills with count and last-used time
one-conv skill-usage --since-days 30     # sessions touched in the last 30 days
one-conv skill-usage --json              # structured output with drill-down pointers
one-conv skill-usage --json --recent 10  # keep last 10 invocation pointers per skill (default 5)
```

With `--json`, each row includes `recent` entries (`session`, `cwd`, `ts`) so you can open the transcript with `one-conv thread <cwd> --source claude --session <uuid>` (adding `--match N` if needed) to inspect how the skill performed.

`--since-days 0` (default) scans full history using a raw-bytes pre-filter before JSON parsing. This command reports only invoked skills; compare against your skills directory to find unused ones.

### `one-conv fork <query> [--nth N] [--session UUID] [--match N] [--yes]`

Claude Code only. Branches a past thread into a new interactive Claude Code session via `claude --resume <uuid> --fork-session`, leaving the original thread untouched. Defaults to a dry run showing the resolved thread and command. Pass `--yes` from an interactive terminal to replace the current process with `claude`:

```bash
one-conv fork myproject                            # dry run
one-conv fork myproject --session a1b2c3d4 --yes   # fork that thread
```

### `one-conv send <query> <message> [--nth N] [--session UUID] [--match N] [--fork] [--permission-mode MODE] [--timeout SECS] [--yes] [--json]`

Claude Code only. Sends `<message>` non-interactively via `claude --print --resume <uuid> <message>` in that thread's working directory and prints the reply. Without `--fork`, this appends to the existing thread; pass `--fork` to branch into a new thread instead.

```bash
one-conv send myproject "what's the status of #123?"                     # dry run
one-conv send myproject "what's the status of #123?" --yes               # append to that thread
one-conv send myproject "try a different approach" --fork --yes          # send into a new branch
```

Because the resumed session can edit files or run tools, `send` defaults to a dry run. `--permission-mode` passes through to `claude` (`plan`, `acceptEdits`, `bypassPermissions`, `dontAsk`); without it, the thread's default mode applies and may block if a tool needs interactive approval.

### `one-conv port <query> --into claude|codex [--source S] [--session UUID | --nth N] [--match N] [--limit N] [--budget CHARS] [--raw] [--include-subagents] [--print] [--permission-mode MODE] [--timeout SECS] [--no-mark-read] [--yes]`

Starts a fresh Claude Code or Codex session in the same working directory, seeded with the rendered transcript from any source. Because each coding tool uses its own session format, this is a context handoff rather than a native state resume.

The seed fits within `--budget` characters (default 64000, about 16k tokens; `0` disables the cap). Threads that fit transfer whole. Longer threads keep the first user request and the most recent turns in chronological order, and open with a note naming omitted turns and the command to read them:

```text
Turns 2-73 of 113 are omitted. Read them with `one-conv local thread NODE/claude:ID --no-mark-read --around TS --context 36` or the one-conv MCP read_conversation tool (...).
```

`--limit N` narrows the recent turns to the last `N`, while always keeping the first request. `QUERY` also accepts a live address (`NODE/<tool>:id`).

Cursor can only be a source, never a `--into` target, because the `cursor` CLI launches the editor and has no flag to start or seed a chat.

```bash
one-conv port myproject --source cursor --into claude          # interactive new Claude session from Cursor thread
one-conv port myproject --source codex --into claude --print   # headless reply from Codex thread
one-conv port myproject --source claude --into codex           # interactive new Codex session from Claude thread
one-conv port myproject --into codex --session a1b2c3d4 --yes  # launch (dry run without --yes)
```

Without `--print`, `port` launches an interactive session (`claude "<seed>"` or `codex "<seed>"`). With `--print`, it runs headlessly (`claude --print "<seed>"` or `codex exec "<seed>"`) and prints the reply. Reading the source thread marks it read unless `--no-mark-read` is passed.

## Notes

- **Project path resolution.** Claude Code encodes directory paths by turning `/` and `.` into `-`, which is lossy for folder names containing dashes. `one-conv` reconciles the `cwd` values recorded inside session files against the directory name so colliding projects (such as git worktrees) resolve accurately. Cursor resolves workspace IDs via `workspace.json`, and Codex records real `cwd` values directly in each session file.
- **Working directory drift.** A thread's `cwd` can change mid-conversation if the agent runs `cd`. Recorded `cwd` values reflect shell state at each event.
- **Derived titles.** Only Cursor stores thread titles. `find`, `read`, and `thread` derive titles for Claude Code and Codex from the first substantive user message.
- **Exact project-name merging.** If a query matches multiple candidates by substring (such as nested worktrees across sources) and exactly one real directory name equals the query, all sources for that directory merge automatically without needing `--match`. Genuinely ambiguous queries print a numbered `[source] cwd (N threads)` list.
- **Structured output.** Every command supports `--json`.
- **Token counts.** `chats`, `read`, and `thread` count input plus output tokens only, excluding prompt-cache reads and writes. Including cache reads inflates long sessions proportionally to turns times context size. For Codex, `one-conv` sums per-call new tokens (`last_token_usage.input_tokens - cached_input_tokens + output_tokens`) instead of trusting the cumulative field. No pricing is computed.
