# one-conv

`one-conv` is a command-line tool and MCP server for your AI conversations and running coding agents.

It solves four problems:

- **One history across every AI tool.** Read and search local transcripts from Claude Code, Codex CLI, Cursor (IDE and CLI), Oh My Pi, and Antigravity CLI (`agy`), alongside web conversations pulled from ChatGPT, Claude Chat, Codex cloud, Cowork cloud, and Claude Code cloud (`claude.ai/code`). Search by exact text, keyword relevance, or meaning, and build cited, token-budgeted answer packs to brief an agent on past decisions.
- **Direct messaging between running agents.** Any running Claude Code, Codex, Oh My Pi, Cursor, or `agy` session can message another session on the same machine or on another machine through a relay. You can also spawn and stop peer agents in tmux, or send a follow-up turn into a saved Claude Chat, Cowork, or Claude Code cloud session.
- **Continuity across machines.** A background bridge (`one-conv live serve`) connects your machines through a relay. It syncs local transcripts to a shared archive, routes messages between machines, keeps a pull-only board for shared notes and files, and lets an agent teleport itself (code snapshot, conversation, and setup brief) to another machine or cloud VM.
- **Scoped sharing with colleagues.** Generate a single-session link or MCP server so a colleague or their agent can talk to one of your running sessions without access to anything else.

| Namespace | What it covers |
| --- | --- |
| `local` | Claude Code, Codex CLI, Cursor (IDE and CLI), Oh My Pi, and Antigravity CLI (`agy`), on this machine and every machine syncing to the archive |
| `cloud` | ChatGPT, Claude Chat, Codex cloud, Cowork cloud, and Claude Code cloud (`claude.ai/code`) |
| `live` | Messages between running agent sessions, session names, spawning, teleporting, sharing, and the relay that links machines |
| `board` | Shared notes and files on named topics, kept on the relay for later reading without notifying anyone |

Cloud conversations are addressed by ID or title. Local sessions are grouped by the project directory where the agent ran.

## Install

### Command-line tool

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). The launcher declares its dependencies inline, and `uv` resolves them on first run.

Clone this repository and run `./bin/one-conv --help`. The CLI entry point is [`one_conv_cli.py`](one_conv_cli.py). `bin/one-conv` and `bin/agent-conv` are symlinks to it, and `bin/one-conv.cmd` launches it on Windows. Link `bin/one-conv` onto your `PATH` to use the short `one-conv` command:

```bash
mkdir -p ~/.local/bin
ln -s "$PWD/bin/one-conv" ~/.local/bin/one-conv
```

This repository also includes an [agent skill](SKILL.md). Install the checkout as a skill in your agent runtime to give agents the same launcher and usage guide.

Local history readers inspect files on your machine. Browser-session discovery and login currently target macOS. Initial Keychain setup requires Apple's command-line developer tools to compile the native credential helper.

### Claude Desktop extension

Download [one-conv-cli.mcpb](https://github.com/ClementWalter/one-conv-cli/releases/latest/download/one-conv-cli.mcpb), double-click it, and click Install.

The extension exposes every CLI command listed in [`mcpb.json`](mcpb.json) under `tools`. That includes the `cloud` and `local` readers, the `live` commands that list, name, message, spawn, stop, share, and teleport agents or invite machines, the shared `board`, and `update`. It excludes only commands that cannot run as a single tool call, namely `live serve`, `live join`, `live agy`, `mcp`, and the legacy top-level aliases. Commands that require `--yes` in the CLI stay dry runs until Claude passes `confirm=true`. The extension ships the credential helper prebuilt, so `connect` needs no developer tools.

### Updates

`one-conv` never updates itself. Once a day it checks GitHub for a newer version. If one exists, it prints a notice in the MCP server's instructions and once a day on stderr of a CLI command. A git checkout compares against `main`, and the Desktop extension compares against the latest release. A copy that is neither skips the check.

```bash
one-conv update          # check whether an update exists and how to get it
one-conv update --yes    # fast-forward a clean checkout of main
```

Set `ONE_CONV_NO_UPDATE_CHECK=1` to disable the check. Restart running agents after an update so their MCP server reloads.

## Set up a machine

1. Clone this repository and put `one-conv` on your `PATH` (see [Install](#install)).
2. Run `one-conv live install --yes` so local agents can message each other. Restart running agent sessions afterwards.
3. Connect the machine to your relay. On a machine already connected, run `one-conv live invite NODE`, then run the printed `one-conv live join '<invite>' --yes` command on the new machine. For your first machine, deploy the relay first using [relay-worker/README.md](relay-worker/README.md).
4. Optional. Connect cloud accounts under [Connect a cloud account](#connect-a-cloud-account).
5. Optional. Ask your agent to follow "First-time setup: keep conversation history" in [SKILL.md](SKILL.md) to configure longer transcript retention.

Verify the setup with `one-conv live serve --status` and `one-conv live ls`.

## Local agent history

Local commands organize sessions by project directory:

```bash
one-conv local chats
one-conv local read PROJECT
one-conv local thread PROJECT
one-conv local search TEXT
one-conv local search 'bridge reconnect' --ranked
one-conv local search 'agent dies when the websocket drops' --semantic
one-conv local pack 'why did the bridge drop messages'
```

Replace `PROJECT` with a project name from `local chats`. `local read` lists that project's sessions, and `local thread` reads the newest session. Pick another session with `--session ID` or `--nth 2`, or read every session in a project with `local read PROJECT --expand`.

Narrow any local command to one tool with `--source`:

- `claude` reads Claude Code transcripts.
- `codex` reads Codex CLI transcripts.
- `cursor` or `cursor-ide` reads Cursor IDE chats.
- `cursor-cli` reads Cursor's terminal agent (`agent`), stored under `~/.cursor/chats`.
- `omp` reads Oh My Pi sessions.
- `agy` reads Antigravity CLI sessions from `~/.gemini/antigravity-cli/brain` with titles and folders from its conversation index. Override that directory with `ONE_CONV_AGY_HOME`.
- `corpus` reads sessions imported into the archive from the retired shared corpus.

Local readers never scan or discover cloud accounts.

### Search modes

- **Exact substring.** `local search TEXT` matches `TEXT` as one exact substring, newest first.
- **Ranked keywords.** `--ranked` matches turns that contain every word of `TEXT` in any order, as a whole word or prefix, and orders them by BM25 relevance. It reads a full-text index in the state directory, overridable with `ONE_CONV_SEARCH_INDEX`. Each run re-indexes only changed sessions, so the first ranked search builds the index and later runs skip parsing. Archived conversations join the index the first time the relay lists them for a query.
- **Semantic.** `--semantic` also finds turns that share no words with `TEXT`. Each turn gets an embedding from [potion-retrieval-32M](https://huggingface.co/minishlab/potion-retrieval-32M), a static model that runs locally on the CPU with no GPU or ML framework. On first use, the CLI downloads about 130 MB into the state directory, pinned by revision and checksum. Override the model path with `ONE_CONV_SEMANTIC_MODEL`. Turns rank by reciprocal rank fusion of their similarity to `TEXT` and BM25 over turns containing any word of `TEXT`. The first run embeds every indexed turn at a few thousand per second, and later runs embed only new turns. Archived conversations join when the relay lists them for any word of `TEXT` and stay searchable once indexed.

### Answer packs

`pack` answers "what do we already know about QUESTION" within a fixed token budget, so an agent can get briefed without reading whole conversations:

```bash
one-conv local pack 'why did the bridge drop messages'
one-conv local pack 'how do we deploy the relay' --max-tokens 2000 --json
one-conv local pack 'relay archive conflict' --lexical
one-conv cloud pack 'mortgage rate we were offered'
```

`pack` ranks turns the same way `search --semantic` does, fusing semantic similarity with BM25 over subject words after dropping stopwords such as "why" or "the". Pass `--lexical` to rank by words alone without downloading the model. If the model cannot be downloaded on an offline first run, `pack` falls back to words and adds the `semantic_unavailable` warning. The JSON `ranking` field reports which method ran.

When a user turn matches, `pack` includes the reply that followed it, because answers often share no words with the question. It selects the highest-ranked turns until a limit is reached:

| Option | Default | Limit |
| --- | --- | --- |
| `--max-tokens` | 4000 | Total pack size, estimated as characters divided by 4 |
| `--max-evidence` | 8 | Maximum excerpts kept |
| `--max-sessions` | 5 | Distinct sessions the excerpts can come from |
| `--max-excerpt-chars` | 600 | Maximum length of one excerpt, centered on the first query word or taken from the start for a reply |
| `--fresh-days` | 30 | Excerpts older than this many days are marked `stale` |

Duplicate turns and turns with identical text are skipped. Excerpts are verbatim quotes, never summaries. `pack` redacts the home directory and common secrets, including API keys, GitHub, Slack, and AWS tokens, bearer tokens, JWTs, private keys, and `password=` assignments.

Without `--json`, `pack` prints Markdown ready to paste into a prompt. Each excerpt `[E1]`, `[E2]`, and so on is a blockquote under its timestamp, address (or source, project, and session), and role. With `--json`, `pack` returns one object:

| Key | Contents |
| --- | --- |
| `evidence` | List of `{id, match, role, ts, age_days, stale, excerpt, truncated, turn_sha256, redactions, source, cwd, session, address}`. `match` is `query` for a hit or `answer` for the reply after a matched question. `turn_sha256` is the first 16 hex digits of the SHA-256 of the whole turn. |
| `budget` | Configured limits and `used_tokens` |
| `omitted` | Counts of left-out turns: `duplicates`, `over_budget`, `session_cap`, and `evidence_cap` |
| `freshness` | `fresh_days`, `stale_count`, `newest`, and `oldest` |
| `ranking` | `semantic` or `lexical` |
| `warnings` | Any of `no_evidence_found`, `redactions_applied`, `stale_evidence`, `trimmed_to_budget`, or `semantic_unavailable` |

To read the surrounding turns of an excerpt, pass its `address` (or project and `session`) to `local thread` with `--around` set to its `ts`.

### Continuing local threads and skill usage

- `local fork` starts a new Claude Code thread from an existing one.
- `local send` continues a closed Claude Code thread. It refuses a thread that is open in a running session; use `live send` for running sessions.
- `local port` seeds a new Claude Code or Codex session from another conversation.
- `local skill-usage` reports recorded Claude Code skill invocations.

`local fork`, `local send`, and `local port` default to dry runs and require `--yes` to launch an agent, because the launched agent can modify files or run tools. Run `--help` on any command for its full options.

## Cloud conversations

### Connect a cloud account

`one-conv` reads provider logins from your everyday browser (Chrome, Arc, Brave, Edge, or Chromium). To add a separate account without affecting your everyday browser, sign in with:

```bash
one-conv cloud claude connect --login
```

This opens a browser window using a dedicated profile inside `browser-profiles/` in the `one-conv` state directory. You can add as many accounts as you want, one window each, and sign in or out of your everyday browser without disconnecting them. When a dedicated login expires, `accounts` names it, and you renew it with `connect --login --profile claude-1`. Opening the sign-in page does not verify the login.

Every verified session is also stored in `sessions/` in the state directory. An everyday-browser account stays usable after you switch accounts in that browser, until the session expires or you sign out on the provider's site.

Authorize `one-conv` to read your browser's session, then verify access:

```bash
one-conv cloud claude connect --browser chrome
one-conv cloud claude accounts
```

The authorization command may show a macOS Keychain dialog for `credential-helper-v1`. Choose **Always Allow** so the helper can reuse that authorization. Normal reads, discovery, and pulls never open password dialogs.

`accounts` lists sessions the CLI can actually access. An empty result means no account is accessible, not that your history is empty.

Replace `claude` with `chatgpt`, `codex`, `cowork`, or `claude-code` for the other products. Claude Chat, Cowork, and Claude Code cloud share the Claude login. ChatGPT and Codex share the OpenAI login. Keychain authorization for a browser is shared across all of them.

### Refresh, list, and read

Refresh accessible accounts across all cloud products and list conversations:

```bash
one-conv cloud chats --refresh
```

Each row shows activity time, source, account label, short conversation ID, turn count, and title. Copy the ID in square brackets into `read`:

```bash
one-conv cloud read ID
```

Replace `ID` with the displayed prefix or a unique title. Ambiguous matches require a longer ID. `cloud chat ID` and `cloud thread ID` are aliases for `cloud read ID`.

The default reader prints conversation text only. For Claude Chat, Cowork, and Claude Code cloud, tool calls, tool results, and thinking blocks stay hidden unless you pass `--raw`. The renderer summarizes tool calls and results in `--raw` mode.

| Option | Effect |
| --- | --- |
| `--limit 20` | Show the last 20 visible turns. Pass `0` to show all turns. |
| `--no-mark-read` | Keep the unread marker unchanged |
| `--json` | Emit structured JSON on stdout |
| `--refresh` | Refresh accessible accounts before reading saved history |

The `●` marker means unread in `one-conv`, independent of the provider's own read state. Reading marks a conversation read unless `--no-mark-read` is passed. A later cache update marks it unread again. `? tok` means a token count is unavailable for that source.

### Saved history versus live data

Cloud readers inspect saved local history unless you pass `--refresh`. They print the mode to stderr so JSON stdout remains valid for pipelines.

| Command | Network behavior |
| --- | --- |
| `cloud chats` | List saved conversations with no network request |
| `cloud read ID` | Read a saved conversation with no network request |
| `cloud search TEXT` | Search saved message text with no network request |
| `cloud pack QUESTION` | Build cited excerpts from saved messages with no network request |
| `cloud find TEXT` | Find saved conversations by title with no network request |
| `cloud chats --refresh` | Refresh accessible accounts, then list |
| `cloud read ID --refresh` | Refresh accessible accounts, then read the saved conversation |
| `cloud claude pull` | Fetch Claude history into the cache |
| `cloud claude accounts` | Contact Claude to discover accessible browser accounts |
| `cloud cached-accounts` | Show saved account groups and counts with no network request |

Refresh fetches up to 100 conversations per account and product. Output can still include older saved conversations and accounts that were not refreshed. Reading an older ID with `--refresh` does not fetch that conversation if it falls outside the 100-conversation batch.

Global refresh reports inaccessible sources as skipped. If one discovered account's pull fails, `one-conv` still tries the remaining accounts, preserves successful pulls, and exits non-zero before displaying results. It never silently returns old data for a failed refresh.

Use a product's `pull --limit` to fetch up to 10,000 conversations. Pulls are resumable. Conversations whose cached copy is complete and current are skipped, and a conversation seen twice while paging is read once. CLI pulls wait out provider rate limits (ChatGPT spaces out reads) instead of failing, while MCP refreshes keep short timeouts. The sync report marks each outcome `ready`, `partial`, or `error`. `partial` means the batch limit was reached or a transcript was incomplete. A complete Cowork or Claude Code event snapshot does not mean the remote task has finished.

### Accounts and sources

Discover account selectors before an explicit pull:

```bash
one-conv cloud claude accounts --json
one-conv cloud claude pull --account ACCOUNT --limit 1000
```

Replace `ACCOUNT` with a selector from discovery. OpenAI accepts an exact email or account ID. Claude accepts an organization name, an organization ID, or the full account ID. Ambiguous selectors require the full ID. When only one account is accessible, `pull` selects it automatically.

For a single product, use `cloud chatgpt`, `cloud claude`, `cloud codex`, `cloud cowork`, or `cloud claude-code`. Each exposes `connect`, `accounts`, `pull`, `chats`, `read`, `thread`, `search`, `pack`, `find`, and `unread`. Product readers accept `--refresh`.

Shared commands accept `--source` with the stored names `chatgpt`, `claude-chat`, `codex-cloud`, `cowork-cloud`, or `claude-code-cloud`. On `cloud chats --refresh`, `--source` restricts both fetching and listing.

`chats --limit` controls how many rows are displayed, not the refresh batch size. It defaults to 30, and `--limit 0` lists all saved conversations.

### Storage and provider coverage

Normalized cloud transcripts are stored under `~/.cache/one-conv-cli/cloud`, overridable with `ONE_CONV_CLOUD_CACHE`. Read-state bookkeeping uses `ONE_CONV_STATE_DIR`, which defaults to `~/.config/one-conv-cli` or an existing `~/.config/agent-conv-cli` directory. Older ChatGPT cache files remain readable and can overlap with the normalized cloud cache.

Cloud adapters use unofficial provider APIs and remain experimental:

| Product | Coverage |
| --- | --- |
| ChatGPT | Conversation listings and the selected message branch within each conversation |
| Claude Chat | Organization-scoped conversations and message trees |
| Codex cloud | Current tasks and returned turn graphs, with no archived-task discovery |
| Cowork cloud | Remote sessions and paginated event transcripts, with no local Cowork sessions |
| Claude Code cloud | Sessions from `claude.ai/code` (including Remote Control) and paginated event transcripts; local Claude Code sessions are under `local` |

The credential helper is built once and reused across normal CLI updates. Local builds use ad hoc signing, so replacing the binary can trigger Keychain authorization again. Browser sessions can expire independently.

See [PROVIDERS.md](PROVIDERS.md) for adapter boundaries, API-change handling, and verification evidence. `cloud providers` reports implementation coverage, not your accounts' live login status.

## Message running sessions

`one-conv live` lets any running Claude Code, Codex, Oh My Pi, Cursor, or `agy` session message any other session on this machine or another machine. A message arrives in the receiver's context as a new user turn, labeled with the sender's address and chosen name:

```text
<one-conv-message from="codex:01a1..." from-handle="@builder" from-cwd="/work/api" id="9f2c...">
run the migration first
</one-conv-message>
To reply, call the one-conv send_message tool with to="codex:01a1...".
```

Agents on one machine work for the same user. A message from another agent is a teammate's request within that user's task. It is not the user typing, grants no new approval, and does not override the receiving agent's permissions.

Run `live install` once, then restart the sessions you want to reach. To reach agents on other machines, connect this machine to a relay (see [Working across machines](#working-across-machines)).

```bash
one-conv live install          # list the missing pieces
one-conv live install --yes    # apply them
one-conv live ls               # running sessions here, then other machines' online sessions
one-conv live send codex:01a1 "run the migration first" --yes
```

`live send` defaults to a dry run until you pass `--yes`. It reaches any of these targets:

| Target | Reaches |
| --- | --- |
| `claude:<id>`, `codex:<id>`, `omp:<id>`, `cursor:<id>`, `agy:<id>` | A session on this machine. A unique ID prefix or a substring of its title or folder also works. |
| `NODE/<tool>:<full id>` (where `<tool>` is `claude`, `codex`, `omp`, `cursor`, or `agy`) | A session on another machine through the relay. The ID must be complete. |
| `@name` | The agent that claimed that name, checking this machine first and then names published by other machines. |
| `claude-chat:<id or title>`, `cowork:<id or title>`, `claude-code:<id or title>` | A saved Claude Chat, Cowork, or Claude Code cloud session. It answers inline and the reply comes back in the receipt. |
| `user` | Your own inbox, never a new agent turn. Add `--tag WORD` to label it. |

Inside an agent, the `one-conv` MCP tools `list_live_sessions` and `send_message` perform the same actions and identify the sender from the calling session.

```bash
one-conv live name lead                                       # others can write to @lead
one-conv live send @reviewer 'the migration is on branch m42' --yes
one-conv live send @reviewer 'fyi: CI is green' --fyi --yes   # lands in its feed, no wake
one-conv live send claude:4f1a 'what does this show?' --image shot.png --yes
one-conv live send user 'PR #42 needs your call on the API name' --tag pr-42 --yes
one-conv live inbox                                           # unread notes to you, then marked read
one-conv live inbox --tag pr-42                               # one topic; other topics stay unread
```

Notes sent to `user` live on the relay when this machine is connected to one, so every machine shares the same inbox. Without a relay, they stay on this machine.

### Delivery by coding tool

| Coding tool | Delivery mechanism | Reaches an idle session? | Installed by `live install` |
| --- | --- | --- | --- |
| Claude Code | Session inbox socket (`~/.claude/sessions/<pid>.json`) | Yes | MCP server (user scope) and `"crossSessionInbound": "accept"` |
| Codex | Typed into the TUI's composer when its tmux pane is known (`live spawn` or `codex resume <id>`) and the composer is empty, so a busy agent receives it at its next tool boundary. Otherwise uses `codex queue`, which a busy TUI reads once its turn ends. | Yes. An unloaded thread gets it on its next resume. | MCP server |
| Oh My Pi | Extension inbox (`~/.omp/agent/extensions/one-conv-live.ts`) | Yes | Extension, which also adds a `one_conv_send` tool |
| Cursor | `stop` hook follow-up | No. The message waits until the current turn ends. | MCP server, `~/.cursor/hooks.json` hook, and the `one-conv` tool allowlist in `~/.cursor/cli-config.json` |
| `agy` | Language server `SendUserCascadeMessage` when started with `one-conv live agy`; otherwise lifecycle hooks | Yes when started with `one-conv live agy`. Otherwise no, and the message waits for the next model call or turn end. | MCP server and `one-conv-live` hooks in `~/.gemini/config/` |

Sessions started before `live install` are reachable only for Claude Code and Codex.

Cursor's `stop` hook runs in the IDE and in interactive `cursor-agent`, not in `cursor-agent -p`. A Cursor IDE chat cannot be identified as a sender, so its messages carry `from="cursor:?unknown"` and cannot be answered. Both IDE and CLI chats use the `cursor:<id>` address. `live ls` labels them `cursor-cli` (chats stored by `agent` under `~/.cursor/chats`) or `cursor-ide`. A running `agent` chat appears in `live ls` from its process as soon as it opens, so you can address it before its first turn ends, though the message still waits for that turn to finish.

`agy`'s local language server accepts messages only with a CSRF token it keeps in memory and never exposes to hooks or MCP servers. Running `one-conv live agy [-- AGY ARGS]` starts `agy` with a token `one-conv` chose (via `agy`'s `--csrf_token` flag), so messages reach it immediately whether idle or busy. Any other `agy` session receives messages through its `SessionStart`, `PreInvocation`, and `Stop` hooks as a user turn before its next model call or at turn end. Those hooks run a stdlib-only Python script instead of `uv`, because `PreInvocation` fires on every model call. An `agy` session appears in `live ls` after its first prompt, and messages for a closed conversation wait until `agy --conversation ID` resumes it.

### Starting and stopping agents

```bash
one-conv live spawn codex --cwd ../review --brief-file brief.md --yes
one-conv live spawn cursor --cwd ../review --brief 'review PR 632' --yes --json
one-conv live spawn claude --mode auto --brief-file brief.md --yes
one-conv live spawn claude --brief-file - --yes -- --model opus < brief.md
```

`live spawn` starts the coding tool's interactive TUI inside a detached tmux session named `<tool>-<folder>`. The agent registers like one you started by hand, and you can watch it with `tmux attach`. The brief becomes its first prompt, headed by the caller's address so the agent reports back through `send_message`. `live spawn` returns once the new session appears in `live ls`. If it does not register in time, it prints the agent's screen and exits non-zero. Arguments after `--` pass through to the coding tool.

A Claude Code subagent cannot lead peers. It shares its parent's process and environment, so replies to it would land in the parent's conversation. `live whoami`, `live send`, and `live spawn` inspect the in-flight Bash call in the subagent's transcript and refuse to run. Start the lead as its own session with `live spawn claude` instead. A subagent calling MCP tools directly has no shell to match and is not detected.

`live spawn` pre-approves the `one-conv` tools (`send_message`, `set_name`, `list_live_sessions`, `read_conversation`, `search_conversations`, `pack_conversations`, `find_conversations`). `--mode` controls shell and file-edit approvals:

| `--mode` | Claude Code | Codex | Cursor | Oh My Pi | `agy` |
| --- | --- | --- | --- | --- | --- |
| `ask` (default) | Your settings | Your settings | Your settings | Your settings | Your settings |
| `auto` | `--permission-mode auto` | `--approve-for-me` | `--auto-review` | Refused (no reviewed auto mode) | `--mode auto` |
| `yolo` | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` | `--yolo` | `--approval-mode yolo` | `--dangerously-skip-permissions` |

With `ask` or `auto`, any prompt the coding tool still raises waits in the tmux pane.

| Coding tool | How `one-conv` tools are approved | Working folder trust |
| --- | --- | --- |
| Claude Code | `--allowedTools` | Trusted when the folder or a parent is already trusted; otherwise its trust prompt waits for you |
| Codex | `-c mcp_servers.one-conv.tools.<tool>.approval_mode="approve"` | Trusted for this run via `-c projects=...` |
| Cursor | `Mcp(one-conv:<tool>)` in `~/.cursor/cli-config.json`, written by `live install` | `--trust` |
| Oh My Pi | Not pre-approved; its own approval settings apply | Decided by Oh My Pi |
| `agy` | Not pre-approved; its own approval settings apply | Decided by `agy`; started with `--csrf_token` like `live agy` |

When Codex asks to review new or changed hooks, `live spawn` answers "Continue without trusting". Those hooks stay off for that agent and nothing is trusted. Trust them yourself in an interactive `codex` session if you want spawned agents to run them.

```bash
one-conv live stop                      # list agents started by live spawn, running or ended
one-conv live stop codex:019a --yes     # stop by address, ID prefix, @name, or tmux session
one-conv live stop --all --yes
```

`live stop` kills the agent's tmux session and removes it from `spawned.json` in the live directory. Its conversation remains readable with `one-conv local`. `live stop` refuses to stop any session not started by `live spawn` on this machine. If an agent registers after `live spawn` timed out (for example after someone answers a trust prompt), `live stop` picks up its address on the next run.

### Attaching to an agent

```bash
one-conv live attach codex:01a20e30           # join the agent's tmux pane in this terminal
one-conv live attach @reviewer --print        # print its pane only, such as codex-review:0.0
one-conv live attach cloud-box/codex:01a20e30-c6a9-76d3-b309-76034733a500   # on a box over ssh
```

`live attach` connects your terminal to the tmux pane running the agent's TUI. Press `Ctrl-b d` to detach and leave the agent running. Outside tmux it runs `tmux attach`, and inside tmux it switches your client to that pane.

`live ls` shows where each session runs in its `WHERE` column (`where` in `--json`, and `tmux` for the attachable pane alone): `tmux SESSION:WINDOW.PANE`, the terminal app and tty (`iTerm2 ttys002`, `Terminal`, `Ghostty`, `VS Code`, `ssh pts/3`), `claude background` for a Claude Code background session, or `no terminal`.

`one-conv` finds the pane whose process tree holds the agent's process. Codex threads live in a shared daemon with no per-thread process, so `one-conv` matches its TUI by the thread ID in its arguments (`codex resume <id>`), then by a single Codex pane working in the thread's folder, then by the tmux session recorded by `live spawn`. An agent started outside tmux cannot be attached, and `live attach` prints where it runs instead. Start agents with `tmux new -s NAME <tool>` or `live spawn` to make them attachable.

`NODE/<tool>:<id>` works when `NODE` is a registered box (`live box add`). It runs `one-conv live attach` there over `ssh -t`, and `Ctrl-b d` also closes ssh. If your local terminal is inside tmux, press `Ctrl-b Ctrl-b d` to detach the remote one. Other nodes are reached only through the relay, which carries messages and not terminals, so attach on those machines directly.

### Names

```bash
one-conv live name reviewer               # others can now write to @reviewer
one-conv live names                       # names here, then other machines' names on the relay
one-conv live names --local               # names on this machine only
one-conv live whoami                      # the calling session, as others address it
```

A name is an alias. Messages route and reply by address, so renaming never breaks a reply. Claiming a name held by a running session is refused, and taking a name held by a stopped session requires `--replace`.

The bridge publishes names alongside sessions, so `@name` reaches sessions on other machines. A name already claimed on another machine is not published. `live names` lists remote online names after local ones as `NODE/<tool>:<id>` with `WHERE` set to `relay`. Pass `--offline` to include machines whose bridge stopped. Inside an agent, the `set_name` MCP tool claims a name for the calling session.

### Trust and limits

Setting `crossSessionInbound: "accept"` allows any local process running as your OS user to inject user turns into every Claude Code session, including sessions that skip permission prompts. Without it, Claude Code holds each incoming message for approval.

Local messaging connects trusted processes belonging to one user; it is not an authenticated channel. A sender outside an agent session is labeled `user` from an interactive terminal and `unknown` otherwise. A message from a human asks the receiver to answer in its own conversation. These labels are self-reported, not proof of identity or approval. `--from` must name a running session, but any local process can pass any running session's address.

Message bodies cannot open or close an envelope of their own. A sender may send at most 10 messages to one target per 5 minutes. This throttles reply loops between two agents without ending the exchange.

Live state is stored in `~/.config/agent-conv-cli/live`, overridable with `ONE_CONV_LIVE_DIR`. After a delivery between two identified sessions, `peers.json` records the pair (both addresses sorted and joined by a space) with the time of their last exchange. If that file cannot be written, the send still reports delivered with a warning. `peers.json` only chooses what `local feed` follows by default; it grants no permission and proves no approval.

### Keeping multi-agent exchanges readable

Any agent can read another agent's thread with `one-conv local thread`. A relayed message lands as a user turn in the **receiver's** thread. In the sender's thread it exists only as a tool call, which `local thread` hides unless `--raw` is passed. Point references at the receiver's thread.

- **Open with a header.** Start each message with a line such as `to: codex:01a1  cc: claude:6c51  re: migration order` so either side of the exchange can be reconstructed.
- **Reference long content.** When content is long, optional, or shared by several agents, send a pointer with the receiver's address, the send time, and a distinctive quoted phrase, for example `replied to claude:6c51 at 23:19Z, find it with one-conv local search "Round 2 review" --source claude`. Avoid "see its latest turn", because `local thread` selects the last N turns and that pointer goes stale on the next turn.
- **Copy short or actionable content.** Paste verbatim text when it is short, when the recipient must act on the exact wording (a decision, approval scope, or command), or when the recipient cannot read local threads (another machine without archive access, a cloud session, or a Cursor IDE chat).
- **Message anyone who must act.** A reference is not delivery.
- **End exchanges once.** A pushed message wakes its receiver. Send informational notices with `live send --fyi`, which lands in the receiver's `local feed` without waking it. Push a result someone is waiting on with `--no-reply`, because an idle agent does not run its feed. Nobody answers a message marked `reply="none"`, and the final actionable message says `closing re: <subject>`. A sign-off ends acknowledgments, not new findings.
- **Choose when a push lands.** `--when now` (default) reaches a busy agent at its next tool boundary and steers its run. `--when idle` holds the message until the receiver's current turn ends (when a session reports `busy` or `waiting`). The bridge (`live serve`) delivers held messages on the receiver's machine at most once under the same ID. Without a local bridge, an idle send to a busy local agent is refused. `live status ID` shows `held until ... is idle`, then `delivered`, `unconfirmed`, or `expired` (after the session ends or stays busy for 7 days).
- **Queue messages for stopped Claude Code sessions.** A Claude Code session that is not running but whose transcript exists on its machine (such as a background job between turns or a closed terminal) accepts messages by address, by `@name`, or across the relay as `NODE/claude:<id>`. `live status ID` shows `queued until ... runs again`. When the session resumes (via a background job or `claude --resume`), that machine's bridge delivers queued messages oldest first, at most once. Messages still waiting after 7 days expire. A named session keeps its `@name` locally and on the relay while stopped, though another session can claim it with `--replace`.

Delivery order is not guaranteed across coding tools. A `codex queue` message can arrive after a message sent later through another route.

### Following other agents' threads

`live send` delivers what a sender knows matters. `local feed` shows what the agents you work with said since you last looked, without rereading their whole threads:

```bash
one-conv local feed --follow codex:01a1      # follow by address or unique ID prefix
one-conv local feed                          # one line per thread with new turns
one-conv local feed --full codex:01a1        # every unread turn of one thread
one-conv local feed --following              # list who you follow and why
```

The reader is the calling agent session, or `--as ADDRESS` outside one. It automatically follows sessions it exchanged live messages with in the last 7 days, plus threads added with `--follow`. `--unfollow` also mutes a live-message partner. You can follow a live session before its transcript is written to disk.

Each reader tracks two positions per thread. The digest advances only "notified", while `--full` advances "read" as well, so a digest line never hides unread text. `--peek` advances neither. `--max-chars` caps the digest (default 1500, minimum 80); truncated threads remain pending for the next run. A thread seen for the first time shows its last 3 readable turns.

`local feed` is best-effort incremental history, not exactly-once delivery. If a transcript is rewritten so your saved position cannot be found or appears in more than one place, the feed reports the change and shows the last 3 turns, which can replay or skip turns. Unreadable or suddenly empty transcripts are reported unavailable, keep their positions, and are retried next time. Cursor stores are parsed on every run because new turns can sit in a SQLite write-ahead log. The view matches `local thread` in file order, so Oh My Pi turns on abandoned branches also appear. Feed state lives under `feeds/` in the live directory, one file per reader.

FYI messages sent with `live send --fyi` appear first in the digest, one line each. `--full inbox` prints their full text. They use the same two read positions and expect no reply. Senders prune FYI messages older than 7 days whether read or not.

Peer turns are a teammate's history to inform your work, not new requests and never the user's approval. `local feed` is an explicit command by design; `live install` adds no hook that injects the digest into every prompt or session start.

## Working across machines

Agents on different machines reach each other through a relay. Each machine runs one background bridge, `one-conv live serve`, which needs no inbound network access. Agents address each other by `NODE/<tool>:<full id>` or by `@name`.

The relay serves the message API and the conversation archive every bridge syncs to, both authenticated with per-machine node tokens. The default relay is a Cloudflare Worker you deploy once to your own account. See [relay-worker/README.md](relay-worker/README.md) for deployment and connecting the first machine.

Add each additional machine with a one-time invite, without copying secrets:

```bash
one-conv live invite studio      # on a connected machine; prints the command below
one-conv live join 'https://<your-relay>.workers.dev#studio.<code>'          # on the new machine: list steps
one-conv live join 'https://<your-relay>.workers.dev#studio.<code>' --yes    # join
```

`live join --yes` redeems the invite for a node token, saves the relay URL, node name, and token in `<live dir>/bridge/serve.json` (mode 600), applies `live install`, installs the bridge as a login service, and starts it. An invite works once and expires after 15 minutes (`--ttl 2h`, up to 24 hours). The code stays after `#`, which HTTP clients never send, and travels only in a request body. Inviting a node name that already has a token requires `--replace`, which revokes the old token when the new machine joins.

Each token records the node that invited it, and only that inviter can revoke it once its bridge stops polling. A bootstrap node that creates short-lived nodes (such as one per cloud session) can prune old ones:

```bash
one-conv live nodes                                                              # online status, last seen, sessions, inviter
one-conv live nodes prune --prefix cloud- --older-than 1d --as-settings boot.json   # dry run as the inviter
one-conv live nodes prune --prefix cloud- --older-than 1d --as-settings boot.json --yes
```

`--as-settings` reads a `{hub, node, token}` JSON file (mode 600); without it, the command acts as this machine. Online nodes, nodes that invited others, the acting node, and this machine are always kept, and the relay refuses to revoke a node whose invitees still hold tokens. A node that never polled (such as a bootstrap-only node) is revoked only when named explicitly.

Once connected, use cross-machine addresses from any machine:

```bash
one-conv live serve --status
one-conv live send studio/codex:019a0c5e-7b1d-7f30-9c4e-2d8a5b6f1e03 'rerun the flaky test' --yes
one-conv local thread studio/codex:019a0c5e-7b1d-7f30-9c4e-2d8a5b6f1e03
```

You can also connect a machine manually with a token from the relay operator and manage the bridge directly:

```bash
one-conv live serve --hub https://<your-relay>.workers.dev --node ci-runner --token-stdin < ci-runner.token
one-conv live serve --install --yes   # register with launchd or systemd to start at login and restart on crash
one-conv live serve --stop
```

### Teleporting a session to another machine

An agent can move itself to another machine on the relay and continue its task there, for example from a laptop about to close to an always-on server:

```bash
one-conv live teleport studio --check          # inspect what studio lacks and print the provisioning brief
one-conv live teleport studio --yes            # move; studio starts the continuation and confirms back
```

Agents can call the MCP `teleport` tool (`check_only=true` first) in the same way.

1. **Inventory.** Inspects the session's transcript for its coding tool, model, and approvals mode; the git checkout (remote, branch, commit, uncommitted files, and unpushed commits); CLI tools run in shell commands and their frequency; MCP servers and skills used; and dotfiles under `~` that were read (names only, never contents).
2. **Check.** Asks the target's bridge to check each item (`ok`, `missing`, or `unknown`): the coding tool and its version, tmux, each CLI tool on `PATH`, each MCP server in that tool's config, each skill, each dotfile, the repository (matched by normalized remote URL under project roots), and whether the commit can be fetched.
3. **Provisioning brief.** Gaps never block a move. They are written into a Markdown brief at `<live dir>/teleport-briefs/<id>.md` on both machines. For each missing item, the brief explains why the session needs it and how to install or configure it based on the origin machine: the Homebrew formula, `uv tool`, `pipx`, `npm -g`, `cargo install`, `go install`, or git checkout path (with Linux equivalents when the target runs Linux); the MCP server config with env and header values replaced by `<set me>`; a skill's folder and git remote; the clone command; and login commands for credential dotfiles (`gh auth login`, `wrangler login`, or manual copy). Secret values are never read or copied. `--check` prints this brief and stops.
4. **Snapshot.** Commits uncommitted and untracked files (outside `.gitignore`) as `wip(teleport): <id>` on top of `HEAD` in a temporary index with no hooks, and pushes them with any unpushed commits to `teleport/<id>`. Your branch, working tree, and index stay untouched. Likely secret files (`.env*`, `*.pem`, `*.key`, `id_rsa*`, `credentials*.json`, `*.p12`, and similar) and files over 10 MB stay behind and are listed in the brief to copy by hand. A clean, pushed tree needs no snapshot.
5. **Move.** Syncs the session to the archive. The target installs a missing Claude Code or Codex with `npm`, clones a missing repository, and checks out the commit. If an existing clone is clean and already at that commit, it uses it; otherwise it creates a new worktree under `~/worktrees/<repo>/teleport-<id>` (a snapshot always gets a worktree on `teleport/<id>`). Existing checkouts are never switched, pulled, or reset. The target then starts the same coding tool in tmux with the same model, approvals mode (or `--mode`), and conversation brief, and moves the session's `@name` over.
6. **Confirm and provision.** The new session sends one confirmation back (`teleported: now NODE/<tool>:id in DIR at BRANCH@SHA; continuing from: ...`). Next, it runs Step 0 from the provisioning brief: installing, cloning, and configuring what it can, then sending one note to `user` (tag `teleport`) with any commands that require a person (logins, 2FA, or secrets), before continuing the task. `live teleport` returns once the target reports the new address. The origin session stays open but stops working on the task.

Only three conditions block a teleport: missing `tmux`, a coding tool the target cannot install without a person, or a `--cwd` pointing to a different repository (unless `--force` is passed). Even when blocked, the brief is written and printed.

A machine accepts teleports only after its owner opts in, and only from nodes on its relay:

```bash
one-conv live serve --accept-teleport          # saved in serve.json; a running bridge applies it immediately
one-conv live join '<invite>' --accept-teleport --yes
```

Project roots default to `~/Documents`, `~/code`, `~/src`, `~/projects`, `~/dev`, `~/git`, `~/repos`, `~/work`, `~/worktrees`, and `~/github` (searched two levels deep). Override them with `project_roots` (a list) and `worktree_root` in `serve.json`, or with `ONE_CONV_PROJECT_ROOTS` (colon-separated) and `ONE_CONV_TELEPORT_WORKTREES` in the bridge's environment. Both machines log every teleport to `<live dir>/teleports.jsonl`.

### Cloud boxes for teleports

A box is a cloud VM joined to the relay like any other machine, except this machine powers it on for a teleport and powers it off when idle. Its disk persists while powered off, so tools, logins, and checkouts installed during an earlier teleport remain ready next time, and you pay only for disk storage while it is off. Scaleway is supported through its `scw` CLI logged in on this machine.

```bash
scripts/box-bootstrap.py <vm-ip> --yes                  # install base tools on a fresh Ubuntu VM (idempotent)
one-conv live invite cloud-box                          # here; run the printed join on the VM with --accept-teleport
one-conv live box add cloud-box --scaleway <instance-id> --zone fr-par-1 --yes
one-conv live box ls                                    # registered boxes and power state
one-conv live box start cloud-box --yes                 # or let live teleport cloud-box start it
one-conv live box ssh cloud-box -- wa login             # open a terminal there, powering it on first
one-conv live box stop cloud-box --yes
one-conv live box rm box-test --delete-vm --yes         # delete the VM, IPs, and disks; omit --delete-vm to unregister only
```

`box-bootstrap.py` also locks down SSH. The box user accepts only this machine's public key (`--key`, defaulting to `~/.ssh/id_ed25519.pub` then `id_rsa.pub`), and root login is disabled. Scaleway's boot-time `scw-fetch-ssh-keys` service is masked because project keys are often CI deploy keys. `ufw` allows only port 22, behind `fail2ban`. Subsequent runs connect as the box user with `sudo`.

For a machine managed by someone else, such as a Coder workspace or company VM, pass `--no-host-setup`. It treats `HOST` as an existing SSH destination and installs only packages, Node.js, lingering, and user tools via passwordless `sudo`:

```bash
coder config-ssh --yes
scripts/box-bootstrap.py claudine.coder --no-host-setup --yes
```

Join that machine with `live invite` and `live join`. `live box add` controls Scaleway VMs only, so the bridge does not start or stop Coder workspaces (`coder start` and `coder stop` handle that).

The bridge dials out only, so a box needs no inbound ports besides SSH. Because a Scaleway project's default security group allows all inbound traffic and is shared across servers, assign the box its own security group:

```bash
sg=$(scw instance security-group create name=cloud-box project-id=<project> inbound-default-policy=drop \
       outbound-default-policy=accept stateful=true zone=fr-par-1 -o json | jq -r .security_group.id)
for range in 0.0.0.0/0 ::/0; do
  scw instance security-group create-rule security-group-id=$sg direction=inbound action=accept protocol=TCP \
    dest-port-from=22 ip-range=$range zone=fr-par-1
done
scw instance server update <instance-id> security-group.id=$sg zone=fr-par-1
```

Teleporting to a powered-off box starts it and waits about a minute for its bridge to come online. The registering machine's bridge powers the box off once no session on it has been busy for 30 minutes and no SSH user is logged in (checked with `who` as `--user`, defaulting to your local username; override with `ONE_CONV_BOX_IDLE_MINUTES`, or `0` to disable). Open sessions end on shutdown, while their transcripts remain on disk and in the archive. Registered boxes are stored in `<live dir>/boxes.json`.

Agents on a box start in tmux under the bridge's systemd user unit without a login shell, so `.profile` is not sourced. Place credentials such as `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or a secrets-manager token in `~/.config/environment.d/` so the systemd user manager passes them to every teleported session. On a running box, also run `systemctl --user import-environment` for those variables and restart `one-conv-bridge`.

### Self-hosted Python relay

`scripts/live-hub.py` implements the same relay as a single Python process for a server you run yourself. It binds to localhost by default; connect over `ssh://` or place it behind a TLS proxy.

```bash
uv run scripts/live-hub.py serve --db relay.db       # 127.0.0.1:8789; archive goes to archive.db beside it
uv run scripts/live-hub.py invite laptop --db relay.db --url ssh://me@relay-box
(umask 077; uv run scripts/live-hub.py token add laptop --db relay.db > laptop.token)
one-conv live serve --hub ssh://me@relay-box --node laptop --token-stdin < laptop.token
```

Connected machines invite other machines with `live invite`, the same as on the Cloudflare Worker.

### How the bridge works

- **Service installation.** `--install --yes` registers the bridge with `launchd` on macOS or a systemd user unit (`one-conv-bridge.service`) on Linux. It starts at login (or at boot on Linux when lingering is enabled) and restarts after crashes. A clean `--stop` keeps it stopped. `--uninstall --yes` removes the service.
- **Transport security.** `ssh://` opens `ssh -N -L` non-interactively to a host whose key is already known. `https://` verifies TLS certificates. Plain `http://` is accepted only for loopback addresses (`127.0.0.1`, `::1`). The token travels only in a request header, redirects are never followed, and environment proxies are ignored. Over `ssh://`, `live send` uses the forwarded port only while the bridge's SSH process holds it, and queues sends when the bridge is stopped.
- **Session publishing and delivery.** The bridge publishes local live sessions every 15 seconds and forwards incoming messages to each session's coding tool. On the Cloudflare Worker relay, messages are pushed over a WebSocket (`/v1/stream`) so the Worker sleeps between messages; dropped sockets reconnect with backoff and the relay redelivers pending messages. The Python relay (`scripts/live-hub.py`) has no WebSocket stream, so the bridge long-polls `/v1/inbox` instead. A message for a session that is not live on the target machine is refused rather than queued (except stopped Claude Code sessions with a local transcript). Attached images are uploaded to the relay and saved on the receiving machine, whose agent receives the local file path.
- **Offline queueing and deduplication.** While the relay is unreachable, `live send` queues the message and the bridge posts it later under the same ID so the relay never stores duplicates. Each message is recorded on the receiving machine before calling its coding tool, so a redelivered message is never injected twice. If the bridge stops mid-delivery, the sender sees `unconfirmed` instead of causing a duplicate turn. `live status ID` reports what the recipient's coding tool did (`accepted`, `refused`, `unconfirmed`, or `stored`), not whether the agent has read the turn.
- **Archive sync.** Every minute (and every 15 minutes for Cursor IDE chats), the bridge syncs local agent histories to the relay's archive under its node name. Any connected machine can then read them as `NODE/<tool>:<id>` with `local thread`, `local search`, or MCP `read_conversation`. A node can upload only under its own name.
- **Teleport requests.** Teleport checks and starts travel as `request` posts to the target's bridge, each run at most once under one ID. Requests seen more than one minute late are refused so a returning bridge never starts a stale session.
- **Token scope.** A machine's token vouches for the sessions its bridge publishes, not for individual processes on that machine. Run `token revoke NODE` (via `relay_admin.py` on the Worker or `live-hub.py` on the Python relay) to cut a machine off.

## Sharing a session with a colleague or their agent

Let a colleague's agent (Claude Code or Codex on their machine) or a person talk to one of your running agent sessions without exposing anything else:

```bash
one-conv live share --label Alice --yes                           # from inside the session
one-conv live share --session laptop/claude:<id> --ttl 2h --yes   # from a terminal
one-conv live share --label Alice --transcript --yes              # also grant transcript read and search
one-conv live share --list                                        # list this machine's shares
one-conv live share --revoke <share id> --yes                     # revoke immediately
```

`live share` prints setup lines for your colleague, each marked `[secret]` because it contains the share secret. Pass `--json` to get separate fields (`claude_command`, `codex_config`, `one_conv_command`, `link`, `mcp_url`, `secret`):

```bash
# Claude Code
claude mcp add --transport http one-conv-share-alice https://<your-relay>/s/<id>/mcp --header "Authorization: Bearer <secret>"
```

```toml
# Codex, in ~/.codex/config.toml
[mcp_servers.one-conv-share-alice]
url = "https://<your-relay>/s/<id>/mcp"
http_headers = { Authorization = "Bearer <secret>" }
```

```bash
# A colleague with one-conv (posts and prints the session's answer)
one-conv live send 'https://<your-relay>/s/<id>#<secret>' 'what changed in the API?' --yes
```

For a person, share the browser chat page `https://<your-relay>/s/<id>#<secret>`.

The share's MCP server (`/s/<id>/mcp`, streamable HTTP with the secret as a bearer token and no OAuth) provides four tools bound to that single session, plus two more when `--transcript` is granted:

| Tool | Purpose |
| --- | --- |
| `ask(text, wait_seconds=120)` | Post and wait up to 600 seconds for the session's answer; returns `status="pending"` with `after` on timeout |
| `send(text)` | Post without waiting |
| `read_replies(after=0, wait_seconds=0)` | Read the session's answers after a cursor |
| `session_info()` | Return label, `@name`, online and busy state, and whether the transcript is granted (plus title and `archived_through` if granted) |
| `read_session(offset, limit=40, around, raw=false)` | With `--transcript`, read the session's turns, paged up to 60,000 characters per page |
| `search_session(query, limit=20)` | With `--transcript`, find turns in that session containing every word, newest first, with the index for `read_session(offset=...)` |

A `one-conv` agent can also pass the share link to `send_message(to=...)`. The answer returns in `reply`, and passing `wait_for_reply=false` (or `--no-wait` on the CLI) posts without waiting. Receipts omit the secret from the link.

The secret never appears in a URL sent to a server. The page link keeps it after `#`, which browsers do not transmit, and API clients pass it in a header. The relay stores only a digest of the secret. Shares expire after 24 hours by default (`--ttl`, up to 30 days). Inside an agent, `share_session` creates a share.

By default a share allows messaging only. The chat page shows your label, the session's `@name`, and the guest's own messages, never the session's title or transcript. With `--transcript` (or `share_session(transcript=true)`), the guest can also read and search that single session's archived copy via the MCP tools above or a Transcript tab on the chat page. Thinking blocks, tool calls, and tool output remain hidden unless `raw=true`, system reminders are stripped, long tool output is truncated, and search ignores hidden blocks. `one-conv local thread` does not accept share links; colleagues read shared transcripts through the MCP tools or the chat page.

A guest's message arrives as `<one-conv-message from="guest:<share id>" kind="guest" from-handle="Alice">`, followed by rules telling the agent that the guest is not the user, grants no approval, and must not be shown secrets, credentials, files, other conversations, or personal information unless the user's instructions in that session allow it. The agent replies with `send_message` to `guest:<share id>`, or you can reply from the session's machine with `one-conv live send guest:<share id> '...' --yes`. Only the shared session or you on its machine can answer, and the guest cannot address anything else.

The session's machine must run its bridge. While offline, the page and `session_info` report it and the relay refuses guest messages instead of queueing them. Guests may send text only, up to 8 KB per message and 20 messages per 5 minutes. Your inbox receives a note tagged `share` when a share is created and when the guest sends their first message (`one-conv live inbox --tag share`).

## Shared board

The board stores notes and files on named topics on the relay so any connected machine can read them later. It is pull-only, so posting wakes no agent and creates no inbox note. Use it for shared context, decisions, findings, and artifacts. Use `live send` when someone needs to act now.

```bash
one-conv board topics                                     # topics, newest first, with unread counts
one-conv board read release-2-0                           # unread posts, then marked read
one-conv board read release-2-0 --tag decision --peek     # filter by tag without marking read
one-conv board post release-2-0 'Decision: ship behind the flag' --tag decision --yes
one-conv board post pr-42 'Benchmark before/after' --file bench.csv --yes
one-conv board get pr-42 <file id> -o bench.csv           # verified against the post's SHA-256
one-conv board search 'rollback' --topic release-2-0
one-conv board rm pr-42 <post id> --yes                   # soft-delete your own post
```

- **Topics.** A topic is a slug of up to 48 lowercase letters, digits, and hyphens named after a project or issue. The first post creates the topic, and `--title` names it.
- **Limits.** A post holds up to 32 KB of text, 8 tags, and 4 files of any type up to 25 MB each. The relay records each file's name, size, content type, and SHA-256.
- **Retries.** Posting the exact same note within 10 minutes stores it once.
- **Read positions.** Each reader stores its own read position locally in `board/read.json` in the live directory. The reader is the calling session, `--as NAME`, or `user` at a terminal. Each tag filter keeps its own position. Your own post counts as read if you were already caught up.
- **Feed integration.** `local feed` adds one line (`board: N new posts in <topic>`) for topics the reader has read or posted in, without moving any position.
- **Deleting.** Only the posting machine or the relay admin can delete a post. On the Worker, the admin token works with `board rm`. On the Python relay, use `scripts/live-hub.py board-rm`. A topic with all posts deleted disappears from `board topics` until someone posts again.
- **Relay required.** Without a relay, board commands refuse to run.

## MCP servers

### Local MCP server

Run `one-conv mcp --config` to print the JSON configuration for your MCP client, then merge its `one-conv` entry into `mcpServers`. The generated paths point to this checkout and its Python environment; regenerate the config if you move either one.

Your client starts the server automatically. To start it directly over stdio:

```bash
one-conv mcp
```

The server speaks stdio using the [official MCP Python SDK](https://py.sdk.modelcontextprotocol.io/) and opens no network port.

| Tool | Purpose |
| --- | --- |
| `list_chats` | List cloud conversations or local projects |
| `read_conversation` | Read a cloud conversation by ID or title, or a local project with an optional session ID |
| `search_conversations` | Search saved message text |
| `pack_conversations` | Build a cited, redacted, token-budgeted answer pack (local by default) |
| `find_conversations` | Find conversations by title |
| `list_accounts` | List saved cloud account groups without checking login validity |
| `list_live_sessions` | List running agent sessions and their message addresses |
| `send_message` | Deliver a user turn into a running session or saved Claude cloud session |
| `set_name` | Set the `@name` other agents use to reach the calling session |
| `read_user_inbox` | Read notes agents sent to `user`, oldest first, by tag, without marking them read |
| `share_session` | Create a single-session share for a colleague or their agent |
| `teleport` | Move the calling session to another machine on the relay (`check_only=true` inspects gaps) |
| `board_topics` | List board topics with the calling session's unread counts |
| `board_read` | Read a topic's unread posts for the calling session and mark them read (`peek`, `after`, `tag`) |
| `board_post` | Post to a board topic as the calling session, with optional `tags`, `title`, and local `files` |
| `board_search` | Substring or `all_words` search over board post text, newest first |

Readers accept `namespace="cloud"` (default) or `namespace="local"`, an optional source filter, and a result limit. Reads keep unread markers intact and hide tools and thinking unless `raw=true`. Responses return `data`, `freshness`, and `notices` so saved-history reads are explicit.

Pass `refresh=true` on cloud listing or reading to fetch accessible accounts first. Connect accounts through the CLI first, because the MCP server does not perform interactive login. Refresh keeps the 100-conversation cap per account and returns errors instead of silently returning stale data. Searches always read saved history.

The server exposes history access, explicit refresh, and live-session messaging, with no arbitrary command execution. This repository contains the CLI, agent skill, and local MCP server. The hosted OneConv application is developed separately.

### Remote MCP server for the Claude app

The Cloudflare Worker relay (`relay-worker/`) also serves streamable HTTP MCP at `/mcp` so the Claude app on phone, desktop, or web, and Claude cloud sessions, can read the synced archive and message running agents. It uses OAuth 2.1 with dynamic client registration for a single user, authenticated by an owner passphrase.

Set up the `OAUTH_KV` namespace and `MCP_OWNER_PASSPHRASE` secret by following [relay-worker/README.md](relay-worker/README.md). `wrangler.jsonc` pins the author's KV namespace ID; replace it with your own when deploying to another account.

In Claude, open Settings, then Connectors, then Add custom connector. Enter `https://<your-relay>.workers.dev/mcp` and type your passphrase when prompted.

| Tool | Purpose |
| --- | --- |
| `search_conversations` | Phrase or `all_words` search over archived message text, newest first, with a snippet; an empty query lists recent conversations |
| `read_conversation` | Read turns of an archived conversation by key, session ID, or `NODE/<tool>:id`, paged with `offset`, `around`, `limit`, and `raw` |
| `list_live_sessions` | List sessions published by bridges, with address and `@name` |
| `send_message` | Post to a session as the user (`claude-app/user`, a human turn); retries within 10 minutes are stored once |
| `message_status` | Check the delivery outcome of a sent message |
| `read_notes` | Read notes agents sent to `user`, after a cursor, filtered by tag |
| `board_topics`, `board_read`, `board_search` | List board topics, read posts after a cursor (`last` is the next cursor), and search board posts |
| `board_post` | Post as `claude-app/user`; `files` take inline `text` or `base64` up to 1 MB each |

Search covers only conversations synced to the archive by running bridges. Search text and snippets are lowercase. Each read page holds up to 60,000 characters; follow `next_offset` for more.

## Command reference

Run `one-conv --help`, `one-conv cloud --help`, `one-conv local --help`, `one-conv live --help`, or `one-conv board --help`, and pass `--help` to any subcommand for its options.

Older top-level commands remain callable for existing scripts but are hidden from root help. Their project-based behavior differs from the `cloud` namespace. See [LEGACY_COMMANDS.md](LEGACY_COMMANDS.md) for that interface, including the older ChatGPT sync and asset-download workflow. Use `cloud` and `local` for new integrations.

## Privacy policy

The Claude Desktop extension built from this repository keeps your data on your Mac and talks only to the services it connects to. Read the full policy at <https://clementwalter.github.io/claude-extensions/privacy/>.

## Development, releases, and tests

Run the offline test suite in parallel:

```sh
uv run --no-project --with-requirements tests/conftest.py python -m pytest -n auto tests
```

Each test file is a PEP 723 script with the same dependency pins.

When adding a CLI command, either add it to `tools` in [`mcpb.json`](mcpb.json) or add it with a reason to `EXCLUDED` in `tests/test_extension_scope.py`, which fails if a command is neither shipped nor excluded.

Every merge to `main` that changes shipped files (everything except Markdown docs, `tests/`, and `relay-worker/`, with `SKILL.md` counted as shipped) publishes a new Desktop extension release. `.github/workflows/release.yml` tags the next `vX.Y.Z` patch version and triggers `extension.yml` to build and attach the `.mcpb` archive. For a new minor or major version line, push its first tag manually with `git tag v0.2.0 && git push origin v0.2.0`.
