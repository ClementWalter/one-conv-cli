# one-conv setup and technical reference for agents

This document holds the full installation, machine setup, command reference, configuration, and internals for `one-conv`. For a high-level overview, see [README.md](README.md). For the compact runtime skill shipped with the extension, see [SKILL.md](SKILL.md).

## Install

### Command-line tool

Requirements are Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). The launcher declares its dependencies inline, and `uv` resolves them on first run.

Clone the repository and run `./bin/one-conv --help`. The CLI entry point is [`one_conv_cli.py`](one_conv_cli.py). `bin/one-conv` and `bin/agent-conv` are symlinks to it, and `bin/one-conv.cmd` launches it on Windows. Symlink `bin/one-conv` onto `PATH`:

```bash
mkdir -p ~/.local/bin
ln -s "$PWD/bin/one-conv" ~/.local/bin/one-conv
```

Install the repository as a skill in your agent runtime to expose [SKILL.md](SKILL.md).

Local history readers inspect files on disk. Browser-session discovery and login currently target macOS. Initial Keychain setup requires Apple's command-line developer tools to compile the native credential helper.

### Claude Desktop extension

Download [one-conv-cli.mcpb](https://github.com/ClementWalter/one-conv-cli/releases/latest/download/one-conv-cli.mcpb), double-click it, and click Install.

The extension exposes every CLI command listed in [`mcpb.json`](mcpb.json) under `tools`: the `cloud` and `local` readers, the `live` commands that list, name, message, spawn, stop, share, and teleport agents or invite machines, the shared `board`, and `update`. It excludes only commands that cannot run as a single tool call (`live serve`, `live join`, `live agy`, `mcp`, and legacy top-level aliases). Commands that take `--yes` in the CLI stay dry runs until Claude passes `confirm=true`. The extension ships the credential helper prebuilt, so `connect` needs no developer tools.

### Updates

`one-conv` never updates itself. Once a day it checks GitHub for a newer version. If one exists, it prints a notice in the MCP server's instructions and once a day on stderr of a CLI command. A git checkout compares against `main`, and the Desktop extension compares against the latest release. A copy that is neither skips the check.

```bash
one-conv update          # check whether an update exists and how to get it
one-conv update --yes    # fast-forward a clean checkout of main
```

Set `ONE_CONV_NO_UPDATE_CHECK=1` to turn the check off. Restart running agents after an update so their MCP server reloads.

## Set up a machine

1. Clone this repository and symlink `<checkout>/bin/one-conv` into `~/.local/bin` (or add `<checkout>/bin` to `PATH`).
2. Run `one-conv live install --yes` so local agents can message each other. Restart running agent sessions afterwards.
3. Connect the machine to a relay. On a connected machine, run `one-conv live invite NODE`, then run the printed `one-conv live join '<invite>' --yes` on the new machine. For the first machine, deploy the relay first using [relay-worker/README.md](relay-worker/README.md).
4. Optional. Connect cloud accounts (see [Connect a cloud account](#connect-a-cloud-account)).
5. Optional. Follow "First-time setup: keep conversation history" in [SKILL.md](SKILL.md) to configure longer transcript retention.

Verify with `one-conv live serve --status` and `one-conv live ls`.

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

Replace `PROJECT` with a project name from `local chats`. `local read` lists its sessions, and `local thread` reads the newest session. Choose another session with `--session ID` or `--nth 2`, or read all sessions in a project with `local read PROJECT --expand`.

Filter by coding tool with `--source`:

- `claude` reads Claude Code transcripts.
- `codex` reads Codex CLI transcripts, including those Codex compressed to `.jsonl.zst`.
- `cursor` or `cursor-ide` reads Cursor IDE chats.
- `cursor-cli` reads Cursor's terminal agent (`agent`), stored under `~/.cursor/chats`.
- `omp` reads Oh My Pi sessions.
- `agy` reads Antigravity CLI sessions from `~/.gemini/antigravity-cli/brain` with titles and folders from its conversation index. Override that home with `ONE_CONV_AGY_HOME`.
- `corpus` reads sessions imported into the archive from the retired shared corpus.

Local readers never discover cloud accounts.

### Search modes

- **Exact substring.** `local search TEXT` matches `TEXT` as one exact substring, newest first.
- **Ranked keywords.** `--ranked` matches turns holding every word of `TEXT` in any order, as a whole word or prefix, ordered by BM25 relevance. It reads a full-text index in the state directory, overridable with `ONE_CONV_SEARCH_INDEX`. Each run re-indexes only changed sessions, so the first ranked search builds the index and later runs skip parsing. Archived conversations join the index the first time the relay lists them for a query.
- **Semantic.** `--semantic` also finds turns sharing no words with `TEXT`. Each turn gets an embedding from [potion-retrieval-32M](https://huggingface.co/minishlab/potion-retrieval-32M), a static model run locally on CPU with no GPU or ML framework. On first use, the CLI downloads about 130 MB into the state directory, pinned by revision and checksum (`ONE_CONV_SEMANTIC_MODEL` overrides the path). Turns rank by reciprocal rank fusion of similarity to `TEXT` and BM25 over turns holding any word of `TEXT`. The first run embeds all indexed turns at a few thousand per second, and later runs embed only new turns. Archived conversations join when the relay lists them for any word of `TEXT` and stay searchable once indexed.

### Answer packs

`pack` answers "what do we already know about QUESTION" within a token budget so an agent can be briefed without reading whole conversations:

```bash
one-conv local pack 'why did the bridge drop messages'
one-conv local pack 'how do we deploy the relay' --max-tokens 2000 --json
one-conv local pack 'relay archive conflict' --lexical
one-conv cloud pack 'mortgage rate we were offered'
```

`pack` ranks turns as `search --semantic` does, fusing semantic similarity with BM25 over subject words after dropping stopwords such as "why" or "the". Pass `--lexical` to rank by words alone without the model. If the model cannot be downloaded on an offline first run, `pack` falls back to words and adds the `semantic_unavailable` warning. The JSON `ranking` field reports which ran.

A matched user turn brings the reply that followed it, because answers often share no words with the question. Turns are taken best-first until a limit is hit:

| Option | Default | Limit |
| --- | --- | --- |
| `--max-tokens` | 4000 | Total pack size, estimated as characters divided by 4 |
| `--max-evidence` | 8 | Maximum excerpts kept |
| `--max-sessions` | 5 | Distinct sessions the excerpts can come from |
| `--max-excerpt-chars` | 600 | Maximum length of one excerpt, cut around the first query word or from the start for a reply |
| `--fresh-days` | 30 | Older excerpts are marked `stale` |

Duplicate turns and turns with identical text are skipped. Excerpts are verbatim quotes, never summaries. Secrets (API keys, GitHub, Slack, and AWS tokens, bearer tokens, JWTs, private keys, and `password=` assignments) and the home directory are redacted.

Without `--json`, `pack` prints Markdown with `[E1]`, `[E2]`, and so on as blockquotes under timestamp, address (or source, project, and session), and role. With `--json`, it returns one object:

| Key | Contents |
| --- | --- |
| `evidence` | List of `{id, match, role, ts, age_days, stale, excerpt, truncated, turn_sha256, redactions, source, cwd, session, address}`. `match` is `query` for a hit or `answer` for the reply after a matched question. `turn_sha256` is the first 16 hex digits of the SHA-256 of the whole turn. |
| `budget` | Limits and `used_tokens` |
| `omitted` | Left-out turn counts: `duplicates`, `over_budget`, `session_cap`, `evidence_cap` |
| `freshness` | `fresh_days`, `stale_count`, `newest`, `oldest` |
| `ranking` | `semantic` or `lexical` |
| `warnings` | Any of `no_evidence_found`, `redactions_applied`, `stale_evidence`, `trimmed_to_budget`, `semantic_unavailable` |

To read surrounding turns of an excerpt, pass its `address` (or project and `session`) to `local thread` with `--around` set to its `ts`.

### Continuing local threads and skill usage

- `local fork` starts a new Claude Code thread from an existing one.
- `local send` continues a closed Claude Code thread. It refuses a thread open in a running session; use `live send` instead.
- `local port` seeds a new Claude Code or Codex session from another conversation.
- `local skill-usage` reports recorded Claude Code skill invocations.

`local fork`, `local send`, and `local port` default to dry runs and require `--yes` to launch an agent, because the agent can modify files or run tools. Run `--help` on any command for all options.

## Cloud conversations

### Connect a cloud account

`one-conv` reads provider logins from your everyday browser (Chrome, Arc, Brave, Edge, or Chromium). To add a separate account without touching your everyday browser, run:

```bash
one-conv cloud claude connect --login
```

This opens a browser window on a private profile under `browser-profiles/` in the `one-conv` state directory. Add as many accounts as needed, one window each; signing out of your everyday browser never disconnects them. When a dedicated login expires, `accounts` names it, and you renew it with `connect --login --profile claude-1`. Opening the login page does not verify the login.

Every verified session is also saved in `sessions/` in the state directory, so everyday-browser accounts stay usable after switching accounts in that browser until the session expires or you sign out on the provider's site.

Authorize browser session reads, then verify access:

```bash
one-conv cloud claude connect --browser chrome
one-conv cloud claude accounts
```

Authorization may show one macOS Keychain dialog for `credential-helper-v1`. Choose **Always Allow**. Normal reads, discovery, and pulls never open password dialogs.

`accounts` lists accessible sessions. An empty result means no account is accessible, not that history is empty.

Replace `claude` with `chatgpt`, `codex`, `cowork`, or `claude-code` for the other products. Claude Chat, Cowork, and Claude Code cloud share the Claude login. ChatGPT and Codex share the OpenAI login. Browser Keychain authorization is shared across all of them.

### Refresh, list, and read

```bash
one-conv cloud chats --refresh
one-conv cloud read ID
```

Each row shows activity time, source, account label, short conversation ID, turn count, and title. Pass the ID prefix or a unique title to `read` (aliases `cloud chat ID` and `cloud thread ID`). Ambiguous matches require a longer ID.

The default reader prints conversation text only. Claude Chat, Cowork, and Claude Code cloud hide tool calls, tool results, and thinking blocks unless `--raw` is passed.

| Option | Effect |
| --- | --- |
| `--limit 20` | Show the last 20 visible turns (`0` shows all) |
| `--no-mark-read` | Keep the unread marker unchanged |
| `--json` | Emit structured JSON on stdout |
| `--refresh` | Refresh accessible accounts before reading saved history |

The `●` marker means unread in `one-conv`, independent of the provider's read state. Reading marks a conversation read unless `--no-mark-read` is set. A later cache update marks it unread again. `? tok` means a token count is unavailable for that source.

### Saved history versus live data

Cloud readers inspect saved local history unless `--refresh` is passed, and announce the mode on stderr so JSON stdout stays valid for pipelines.

| Command | Network behavior |
| --- | --- |
| `cloud chats` | List saved conversations; no network request |
| `cloud read ID` | Read a saved conversation; no network request |
| `cloud search TEXT` | Search saved message text; no network request |
| `cloud pack QUESTION` | Cited excerpts of saved messages; no network request |
| `cloud find TEXT` | Find saved conversations by title; no network request |
| `cloud chats --refresh` | Refresh accessible accounts, then list |
| `cloud read ID --refresh` | Refresh accessible accounts, then read the saved conversation |
| `cloud claude pull` | Fetch Claude history into the cache |
| `cloud claude accounts` | Contact Claude to discover accessible browser accounts |
| `cloud cached-accounts` | Show saved account groups and counts; no network request |

Refresh fetches up to 100 conversations per account and product. Output can still include older saved conversations and unrefreshed accounts. Reading an older ID with `--refresh` does not fetch it if it falls outside the 100-conversation batch.

Global refresh reports inaccessible sources as skipped. If one discovered account's pull fails, `one-conv` tries the remaining accounts, preserves successful pulls, and exits non-zero before displaying results.

Use a product's `pull --limit` to fetch up to 10,000 conversations. Pulls are resumable: complete, current cached conversations are skipped, and duplicates while paging are read once. CLI pulls wait out provider throttling (ChatGPT spaces out reads), while MCP refreshes keep short timeouts. Sync reports mark each outcome `ready`, `partial`, or `error`. `partial` means the batch limit was reached or a transcript was incomplete. A complete Cowork or Claude Code event snapshot does not mean the remote task has finished.

### Accounts and sources

```bash
one-conv cloud claude accounts --json
one-conv cloud claude pull --account ACCOUNT --limit 1000
```

OpenAI accepts an exact email or account ID. Claude accepts an organization name, organization ID, or full account ID. Ambiguous selectors require the full ID. When only one account is accessible, `pull` selects it automatically.

Per-product namespaces are `cloud chatgpt`, `cloud claude`, `cloud codex`, `cloud cowork`, and `cloud claude-code`. Each exposes `connect`, `accounts`, `pull`, `chats`, `read`, `thread`, `search`, `pack`, `find`, and `unread`.

Shared commands accept `--source` with stored names `chatgpt`, `claude-chat`, `codex-cloud`, `cowork-cloud`, or `claude-code-cloud`. On `cloud chats --refresh`, `--source` restricts both fetching and listing. `chats --limit` controls displayed rows (default 30, `0` for all), not the refresh batch size.

### Storage and provider coverage

Normalized cloud transcripts live under `~/.cache/one-conv-cli/cloud` (override with `ONE_CONV_CLOUD_CACHE`). Read-state bookkeeping uses `ONE_CONV_STATE_DIR`, defaulting to `~/.config/one-conv-cli` or an existing `~/.config/agent-conv-cli`. Older ChatGPT cache files remain readable and can overlap with the normalized cache.

Cloud adapters use unofficial provider APIs and remain experimental:

| Product | Coverage |
| --- | --- |
| ChatGPT | Conversation listings and the selected message branch within each conversation |
| Claude Chat | Organization-scoped conversations and message trees |
| Codex cloud | Current tasks and returned turn graphs; no archived-task discovery |
| Cowork cloud | Remote sessions and paginated event transcripts; no local Cowork sessions |
| Claude Code cloud | `claude.ai/code` sessions (Remote Control included) and paginated event transcripts; local Claude Code is under `local` |

The credential helper is built once and reused across CLI updates. Local builds use ad hoc signing, so replacing the binary can require Keychain authorization again. Browser sessions can expire independently. See [PROVIDERS.md](PROVIDERS.md) for adapter boundaries and verification evidence. `cloud providers` reports implementation coverage, not live account status.

## Message running sessions

`one-conv live` lets any running Claude Code, Codex, Oh My Pi, Cursor, or `agy` session message any other session on this machine or another machine. Messages arrive as a new user turn:

```text
<one-conv-message from="codex:01a1..." from-handle="@builder" from-cwd="/work/api" id="9f2c...">
run the migration first
</one-conv-message>
To reply, call the one-conv send_message tool with to="codex:01a1...".
```

Agents on one machine work for the same user. A message is a teammate's request within that user's task, not the user typing; it grants no new approval and does not override permissions.

```bash
one-conv live install          # list missing pieces
one-conv live install --yes    # apply them
one-conv live ls               # running sessions here, then other machines' online sessions
one-conv live send codex:01a1 "run the migration first" --yes
```

`live send` defaults to a dry run until `--yes`:

| Target | Reaches |
| --- | --- |
| `claude:<id>`, `codex:<id>`, `omp:<id>`, `cursor:<id>`, `agy:<id>` | A local session (unique ID prefix or title/folder substring also works) |
| `NODE/<tool>:<full id>` (`claude`, `codex`, `omp`, `cursor`, `agy`) | A session on another machine through the relay; ID must be complete |
| `@name` | The agent that claimed that name, checking this machine first, then the relay |
| `claude-chat:<id or title>`, `cowork:<id or title>`, `claude-code:<id or title>` | A saved Claude Chat, Cowork, or Claude Code cloud session; answers inline in the receipt |
| `user` | Your inbox, never a new agent turn; `--tag WORD` labels it |

Inside an agent, MCP tools `list_live_sessions` and `send_message` perform the same actions and identify the calling session automatically.

```bash
one-conv live name lead
one-conv live send @reviewer 'the migration is on branch m42' --yes
one-conv live send @reviewer 'fyi: CI is green' --fyi --yes
one-conv live send claude:4f1a 'what does this show?' --image shot.png --yes
one-conv live send user 'PR #42 needs your call on the API name' --tag pr-42 --yes
one-conv live inbox
one-conv live inbox --tag pr-42
```

Notes to `user` live on the relay when connected so every machine shares one inbox; without a relay they stay local.

### Delivery by coding tool

| Coding tool | Delivery mechanism | Reaches an idle session? | Installed by `live install` |
| --- | --- | --- | --- |
| Claude Code | Session inbox socket (`~/.claude/sessions/<pid>.json`) | Yes | MCP server (user scope) and `"crossSessionInbound": "accept"` |
| Codex | Typed into the TUI composer when its tmux pane is known (`live spawn` or `codex resume <id>`) and the composer is empty, reaching a busy agent at its next tool boundary; otherwise `codex queue` (read after the current turn ends) | Yes; an unloaded thread gets it on next resume | MCP server |
| Oh My Pi | Extension inbox (`~/.omp/agent/extensions/one-conv-live.ts`) | Yes | Extension (also adds `one_conv_send`) |
| Cursor | `stop` hook follow-up | No; waits until current turn ends | MCP server, `~/.cursor/hooks.json` hook, and tool allowlist in `~/.cursor/cli-config.json` |
| `agy` | Language server `SendUserCascadeMessage` when started with `one-conv live agy`; otherwise lifecycle hooks | Yes with `one-conv live agy`; otherwise waits for next model call or turn end | MCP server and `one-conv-live` hooks in `~/.gemini/config/` |

Sessions started before `live install` are reachable only for Claude Code and Codex.

Cursor's `stop` hook runs in the IDE and interactive `cursor-agent`, not `cursor-agent -p`. Cursor IDE chats cannot be identified as senders, so their messages carry `from="cursor:?unknown"` and cannot be answered. Both share `cursor:<id>`; `live ls` labels them `cursor-cli` (`~/.cursor/chats`) or `cursor-ide`. Running `agent` chats appear in `live ls` as soon as they open, though messages still wait for the first turn to end.

`agy`'s language server accepts messages only with an in-memory CSRF token. `one-conv live agy [-- AGY ARGS]` starts `agy` with a chosen `--csrf_token` so messages reach it immediately, idle or busy. Any other `agy` receives messages via its `SessionStart`, `PreInvocation`, and `Stop` hooks (stdlib-only Python, not `uv`, because `PreInvocation` runs on every model call). An `agy` session appears in `live ls` after its first prompt; closed conversations wait until `agy --conversation ID` resumes them.

### Starting and stopping agents

```bash
one-conv live spawn codex --cwd ../review --brief-file brief.md --yes
one-conv live spawn cursor --cwd ../review --brief 'review PR 632' --yes --json
one-conv live spawn claude --mode auto --brief-file brief.md --yes
one-conv live spawn claude --on review-1 --create --brief-file brief.md --yes   # on another machine
one-conv live spawn claude --brief-file - --yes -- --model opus < brief.md
```

`live spawn` launches the coding tool's interactive TUI in a detached tmux session (`<tool>-<folder>`), headed by the caller's address so the agent reports back via `send_message`. With `--on NODE` it does so on another machine (see [Renting boxes for agents](#renting-boxes-for-agents)). It returns once the session appears in `live ls`; otherwise it prints the screen and exits non-zero. omp gets its brief through its live inbox once it registers, not on its command line, which it can leave unsent in its editor. Arguments after `--` go to the coding tool.

Claude Code subagents cannot lead peers because they share their parent's process and environment. `live whoami`, `live send`, and `live spawn` detect the in-flight Bash call in the subagent transcript and refuse; start a lead with `live spawn claude` instead. Subagents calling MCP tools directly have no shell to match and are not detected.

`live spawn` pre-approves `one-conv` tools (`send_message`, `set_name`, `list_live_sessions`, `read_conversation`, `search_conversations`, `pack_conversations`, `find_conversations`, and the `board_*` tools). `--mode` sets shell and edit approvals:

| `--mode` | Claude Code | Codex | Cursor | Oh My Pi | `agy` |
| --- | --- | --- | --- | --- | --- |
| `ask` (default) | Your settings | Your settings | Your settings | Your settings | Your settings |
| `auto` | `--permission-mode auto` | `--approve-for-me` | `--auto-review` | Refused (no reviewed auto mode) | `--mode auto` |
| `yolo` | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` | `--yolo` | `--approval-mode yolo` | `--dangerously-skip-permissions` |

With `ask` or `auto`, any prompt still raised waits in the tmux pane.

Claude Code in `yolo` mode needs your consent once per machine. Until you give it, `live spawn` and `live swarm` refuse before they start anything. Run `claude --dangerously-skip-permissions` in a terminal on that machine and accept the warning; on a box, use `one-conv live box ssh NODE -- claude --dangerously-skip-permissions`. Only you can accept it, not an agent. `--mode auto` needs no consent.

| Coding tool | `one-conv` tools approved by | Working folder trust |
| --- | --- | --- |
| Claude Code | `--allowedTools` | Trusted when folder or parent is already trusted; else trust prompt waits |
| Codex | `-c mcp_servers.one-conv.tools.<tool>.approval_mode="approve"` | Trusted for this run via `-c projects=...` |
| Cursor | `Mcp(one-conv:<tool>)` in `~/.cursor/cli-config.json` (written by `live install`) | `--trust` |
| Oh My Pi | Not pre-approved; own settings apply | Decided by Oh My Pi |
| `agy` | `--settings`, for this session only; your own rules still apply | Trusted for this session via `--settings`; started with `--csrf_token` like `live agy` |

An organization can restrict `agy`: `--mode yolo` then behaves like `auto`. `agy` runs commands in its sandbox without asking, reviews by itself those that need to leave it, and asks about the few it holds back. In a swarm such a question is refused within seconds, so it never waits for you. Each unwatched `agy` also gets a temporary folder of its own, where it writes scratch files without a question. Only the organization's admin can lift the limit, with the Turbo permission preset in the Gemini Admin Console.

Without its sandbox, `agy` asks before every command. Ubuntu 23.10 and later block it: `live install` then adds an AppArmor profile that lets `agy` alone start it (`/etc/apparmor.d/one-conv-agy`, needs `sudo` without a password).

When Codex asks to review new or changed hooks, `live spawn` answers "Continue without trusting" so hooks stay off. Trust them interactively in `codex` if spawned agents should run them.

```bash
one-conv live stop                      # list spawn-started agents
one-conv live stop codex:019a --yes     # stop by address, ID prefix, @name, or tmux session
one-conv live stop --swarm 3f9a1c --yes # every member of one swarm, for good (to set it aside: live pause)
one-conv live stop --all --yes
```

`live stop` kills the tmux session and removes it from `spawned.json` in the live directory while leaving its transcript readable with `one-conv local`. It refuses sessions not started by `live spawn` on this machine. Late registrations (after a user answers a trust prompt) are picked up on the next `live stop`. Agents started with `--on` are stopped by their own machine. If it does not answer, they stay in the list: run the command again later.

### Starting a swarm

```bash
one-conv live swarm 'ship the v2 export API' --cwd ../api                 # preview members and the lead's brief
one-conv live swarm 'ship the v2 export API' --agent claude:opus --agent claude:fable \
  --agent codex:gpt-6.3-astra --agent omp --yes
one-conv live swarm 'port the parser' --agent claude:opus --agent codex@build-1 --create --yes
one-conv live swarm --goal-file goal.md --prompt-file rules.md --yes
one-conv live swarm --show-prompt
```

`live swarm` starts a team of `live spawn` agents on one goal. By default it starts one member per installed tool (`claude`, `codex`, `agent` for Cursor, `omp`, `agy`). Each `--agent HARNESS[:MODEL][@NODE]` adds one member, so the same tool can join several times with different models (passed as `--model`, spelled as the tool's `/model` lists them; a member whose model is refused is stopped and reported as failed), and `@NODE` starts it on another relay machine (see [Agents on another machine](#agents-on-another-machine)). `--mode` (default `yolo`, since nobody watches the members' prompts), `--cwd`, and `--timeout` apply to every member.

Every member gets the swarm prompt (`--show-prompt` prints it; `--prompt-file` replaces it, with `{goal}` marking where the goal goes) headed by the swarm's facts: its id, the member list, the lead (`--lead N`, default 1), the board topic `swarm-<id>`, and where the lead reports. [Running a swarm like a company](#running-a-swarm-like-a-company) says what it asks for.

The lead reports to the session that ran `live swarm`, or to the `user` inbox when run from a terminal.

Members start one after another on each machine, several machines at the same time, in tmux sessions `swarm-<id>-<n>-<tool>[-<model>]`. Once every member has registered, each receives the roster of addresses as a message. A member that fails to register is reported and skipped (exit code 1); if it was the lead, the first registered member leads. `live stop --swarm <id> --yes` stops every member on every machine, hired ones included: an agent that a member starts with `live spawn` joins the member's swarm, and `live spawn --swarm ID` hires into a swarm from outside.

A swarm needs no supervision. `live swarm` starts a watcher in tmux session `watch-<id>`, which looks at every member's screen once a minute and ends with the swarm:

| It sees | It does |
| --- | --- |
| A question on a member's screen | Refuses it within about 10 seconds with Escape, or with the menu's own No where Escape does nothing. That approves nothing. It then tells the member to go on another way. While a terminal is attached, you get 15 minutes to answer |
| A member that ended, or that ignores Escape | Tells the lead to clear and replace it |
| A lead quiet for 15 minutes while others moved | Wakes it with the list of quiet members |
| A lead that ended or ignores the wake-up | Makes the first working member the lead and tells the team |
| A member whose machine has not answered for 5 minutes | Tells the lead to repair the box before replacing anyone |
| A member that cannot take a turn because its login or its model is refused | Tells the lead why and what cures it |
| A member whose subscription ran out of credit | Has an agent on another subscription [take over](#when-a-subscription-runs-out) |
| A subscription at 90% of a limit | Tells the lead once, with what the others have left |
| Voters who contradict each other, a subject discussed without an outcome, a settled claim still discussed, or a search that finds nothing new | Tells the lead once what to stop or to test (see [How sure a swarm is](#how-sure-a-swarm-is)) |
| Every member without credit | Tells you once, then wakes them when a limit starts over |
| A lead whose machine has not answered for 20 minutes | Makes a member whose machine answers the lead, and tells the old lead once it is back |
| No working member left | Tells the initiator, the only message it ever gets from the watcher |

With `--mode ask`, prompts are yours to answer, so the watcher leaves them open.

### Running a swarm like a company

The members a swarm starts with are its founders. The prompt asks them to hire as soon as the work splits, to fire freely, and past a handful of people to set up departments:

```bash
one-conv live swarm 'try to break the parser' --dept validation --yes      # run by a member of the swarm above
one-conv live spawn codex --role 'lexer author' --brief-file task.md --yes
one-conv live org                                 # who does what, and where each one stands
one-conv live org 3f9a1c --tokens                 # and what each one used, by model
one-conv board post swarm-3f9a1c 'Decision: ...' --tag decision --to lead --yes
```

- **Departments.** `--dept NAME` starts a swarm under the one you are a member of. It knows that swarm's goal and board topic, and its head reports to you. Four names come with a mission: `validation` only tries to break what the others made, `resources` weighs tokens, time and machines against results and picks the model for each kind of work, `science` owns hypotheses, protocols and conclusions, `build` ships. Under any other name, the goal is the mission.
- **Decisions.** Whoever owns a piece of work decides. The founders and heads only agree on what the goal means, on what cannot be undone, and on when the work is done.
- **Hires know the rules.** An agent hired with `live spawn`, on any machine, gets the swarm's goal, rules and mission in front of its own brief. They come from the swarm's charter, kept in `swarms/` in the live directory and posted on the board with the tag `charter`.
- **Limits on people are yours.** Agents tend to write "at most 6 members" into a goal that nobody limited. `live swarm` refuses such a goal from an agent, unless it adds `--user-limits` because you said so. At a terminal your words are taken as they are.
- **Board first.** `board post --to` wakes the people it names, with the post as a message: an address, an `@name`, and on a swarm's topic `lead` or `team`. Other posts wake nobody.
- **Work is claimed.** `board claim` before a long piece of work keeps two agents from doing it twice.
- **`live org`** asks every machine and draws the company, departments included. It shows tracked agents only; stopped ones stay in `live swarm-view`.

### How sure a swarm is

A swarm can read its own state as statistics, the way one reads a sampler: several independent chains, checked for agreement, and stopped once more samples change nothing.

```bash
one-conv board state swarm-3f9a1c                         # settled, split, open; who does what; what goes in circles
one-conv board vote swarm-3f9a1c cap-off-by-one 0.95 'Seed 7 breaks it: 11 pass a cap of 10' --how ran --found --yes
one-conv board vote swarm-3f9a1c --stdin --yes < votes.txt      # several, a line each: cap-off-by-one 0.95 ran found Seed 7 breaks it
one-conv board same swarm-3f9a1c cap-off-by-one cap-too-high --yes  # two names for one claim
one-conv board claim swarm-3f9a1c lean-build 'full build of both branches' --yes
one-conv board claim swarm-3f9a1c lean-build --release --yes
```

- **A vote** is the probability that a claim holds, with what it rests on: `ran` weighs 1, `read` 0.5, `guess` 0.15. The last vote of each agent counts. Agents do not see the other votes on an open claim until they voted; you see them all, and `--open` shows them to an agent. So a finding can be posted at once, as a vote on a new claim.
- **Pooling.** Votes add up as log-odds. Agents on one coding tool share blind spots, so ten of them never weigh more than two independent ones.
- **Settled** means at least two voters, nobody who contradicts, and a pooled probability above 0.95 or below 0.05. **Split** means that one voter who checked is at 0.65 or more and another at 0.35 or less: an experiment settles that, more votes do not.
- **What is still unfound.** `--found` says that you came upon it yourself. If most things were found by one agent only, many more are likely left (Chao's estimator). People who search alone name one thing differently, so join the names with `board same` first; under three things found twice, no estimate is given. A search is `dry` when nothing new came up for 90 minutes and 20 posts.
- **Claimed work** belongs to the first who claims it, for 3 hours or until `--release`. The command exits with code 1 when somebody else has it.
- **Reading less.** `board read --all` repeats only the first words of what the agent read before (`--full` repeats all, `--post N` one post). A post sent `--to` five people or more reaches them as its first 700 characters and the command that reads the rest.

The weights and limits are conventions, not measurements. They order the claims; an error that every voter shares stays invisible. Votes say what is true, and the owner of the work still decides what to do.

### When a subscription runs out

```bash
one-conv live subs                 # what each coding tool has left on this machine
one-conv live subs --all           # on every machine of the relay
one-conv live subs --on build-1 --json
one-conv live swarm 'port the parser' --agent claude:opus --backup agy --backup codex --yes
```

`live subs` costs no tokens. It asks each tool itself, at most every 10 minutes (`--refresh` asks now): Claude Code, Codex, `agy` and Oh My Pi report the share of each limit used and when it starts over. Cursor only says whether somebody is logged in. The 8 characters in front name the account: two tools with the same ones share one limit.

`live swarm` checks this before it starts. A default member that has no credit or no login is left out. One you named with `--agent` is replaced on the same machine, and the command says so.

When a member runs out in the middle of its work, the watcher starts another agent within a minute or two, without the lead:

- The successor runs on the first `--backup HARNESS[:MODEL]` that has credit. Without `--backup`, that is the swarm's own lineup, then any installed tool. `--backup none` turns takeovers off.
- It works in the same folder, uncommitted files included. It gets its predecessor's brief and is told to read its conversation first. Its tmux session is `<old name>-by-<tool>`.
- Messages to the predecessor reach the successor, from every machine whose `one-conv` is recent enough. A successor of the lead leads.
- If nobody on that machine can take over, the work moves to another relay machine, in a checkout with the uncommitted files. That only works for members on the watcher's machine.
- Nobody takes over when the credit is back within 10 minutes.
- Once its credit is back, the predecessor is woken, gets its own messages again, and is free for other work.

A takeover needs a second coding tool, installed and logged in, on the machine. To add one:

```bash
one-conv live install --harness agy --yes                  # here
one-conv live install --harness agy --on build-1 --yes     # on another relay machine
```

That runs the tool's official installer when it is missing, connects it to `one-conv`, and prints the login command if one is needed. Only you can log in. `agy` also asks you to accept Google's terms the first time it starts: until you did, `one-conv` treats it as not logged in and hands it no work. The other machine must run its bridge with `--accept-teleport`.

### Pausing or stopping a swarm

```bash
one-conv live pause 3f9a1c --yes          # set it aside
one-conv live resume 3f9a1c --yes         # take it up where it stopped
one-conv live stop --swarm 3f9a1c --yes   # end every session for good
```

Each command acts on the whole swarm, from any machine on the relay: members and hires wherever they run, and the sub-swarms they started. The page of `live swarm-view` has a button for each. A machine that does not answer is named, and the command exits with code 1: run it again later. A member cannot pause its own swarm.

| | While paused | After `live resume` |
| --- | --- | --- |
| Agents | Frozen where they are, in the middle of a turn: no tokens, no CPU, and their terminal does not react | Go on from there; those that were at work are told how long the pause was |
| Codex agents | Their turn is also interrupted with Escape, because it may run in a daemon that other sessions share | Told to carry on |
| Commands they run | Frozen: no CPU, but they keep their memory | Go on from where they were |
| Messages | Held; `live status ID` says `held until ... is resumed` | Delivered by the bridge |
| Shared queue | Frozen commands give up their turn | They wait for their turn again |
| Rented box | Stays on, so it is still billed | |

`--fyi` messages are not held, because they wake nobody. Nobody can be hired into a paused swarm. Held messages expire after 7 days. Every machine needs a version of `one-conv` that knows these commands, and its bridge restarted since.

Agents started before that version cannot be frozen themselves: tmux would wake them. Their turn is interrupted with Escape and only their commands are frozen. After the resume, a Claude Code agent among them waits for a word typed in its terminal (`live attach`), since it takes the interruption for yours.

### Building and testing side by side

Agents that each build in their own worktree fight for the same cores: every branch switch is a rebuild, every reviewer runs the author's tests again, and the machine crawls. Two commands replace that. Swarm briefs tell members to use them; any agent, and you, can too.

```bash
one-conv live run -- cargo clippy --release --all-targets      # run a heavy command when the machine has room
one-conv live run -- git commit -m 'fix(api): reject empty names'
one-conv live check -- cargo nextest run --release -p api      # test my diff, get an id to share
one-conv live check --with 3f9a1c2b4d5e --with 77ab01c2d3e4 --onto main -- make check
one-conv live check --on any -- cargo nextest run --release    # test it on whichever machine has room
one-conv live checks                                           # who runs, who waits, latest results
one-conv live checks --all                                     # the queues of every machine
```

**`live run`** hands a command to the machine's shared queue. Using it is a choice: agents run light or urgent commands directly and queue what is heavy or can wait. The number of commands that run at once is not fixed. The oldest waiting one starts, beside those already running, when all of this holds:

| Condition | Default | Override |
| --- | --- | --- |
| Time since the last start, while that command still runs, so its real load shows first | 10 s | `ONE_CONV_QUEUE_EVERY` |
| Idle CPU over the last 3 seconds, whoever uses the rest | 25% | `ONE_CONV_QUEUE_MIN_CPU` |
| Free memory, as the kernel counts it | 20% | `ONE_CONV_QUEUE_MIN_MEMORY` |

If no queued command runs, the next one starts at once, so a machine kept busy by other programs never stops the queue. Commands run at low priority, and the system shares the cores among them: `one-conv` sets no job counts. `--alone` waits until no queued command runs and holds the others back meanwhile; commands started directly still run. Output and exit code are the command's own. Killing the runner stops the command, even after `kill -9`. Waiting counts against a shell tool's timeout, so agents run it in the background. `live checks` shows the free CPU and memory, who runs and who waits.

**`live check`** shares a tested diff instead of a branch to check out:

1. It takes your working tree as it is, new and uncommitted files included, into a commit under `refs/one-conv/changes/`. Your files, index, branch and stash stay untouched, and no hook runs. Secret-like files and files over 10 MB stay out and are listed.
2. It runs the command through the queue, in a checkout no other check is using (`~/.cache/one-conv-cli/checkouts`, or `ONE_CONV_CHECKOUTS`). Tracked files are reset before each check. Ignored files stay, so build output is warm from one change to the next. Git-ignored dependencies are not part of a change: the command installs what it needs, as in `sh -c 'npm ci && npm test'`.
3. It prints the result, the log path and the change id. Every worktree of the clone can read the id: `git diff HEAD...ID`.

`--with ID` (repeatable) merges changes onto `--onto REF` (default `HEAD`) without a checkout, tests the result once, and names the files when they conflict. Custom merge drivers are not used, because they can resolve a real conflict in silence. A command that passed on the same files in the last 24 hours, with the same program and folder, is answered from that result; `--again` tests anew, which you want when the command depends on a network, such as a fork test. Failures always run again.

**`live check --on NODE|any`** makes one queue of all your relay machines. `any` tests here when there is room, else on the machine that can start first, one that already has the repository before the others. The change travels as Git objects, submodules included, so the other machine needs no git login. It waits in that machine's own queue and builds in a warm checkout there; the verdict, the end of the log and the change id come back here.

- The other machine must accept requests (`live serve --accept-teleport`) and have the command's program installed.
- The answer names the machine. A Mac and a Linux box can disagree about the same files, so a pass elsewhere never answers a check here.
- Interrupting the command stops the test there. If the connection is lost instead, the test goes on: run the same command again to read its verdict.
- A rented box stays on while its queue has commands.

Nothing lands by itself. Whoever integrates runs `git merge --squash ID` and commits, and the repository's hooks run there. Changes, results and logs are kept 14 days, unused checkouts 7 days. Changes are never pushed to a remote. macOS and Linux only.

### Watching a swarm

```bash
one-conv live swarm-view             # opens http://127.0.0.1:8791/
one-conv live swarm-view 3f9a1c      # opens on one swarm
one-conv live swarm-view --no-open --port 9000
one-conv live swarm-view --json      # list the swarms and exit
one-conv live swarm-view 3f9a1c --json
```

`live swarm-view` serves a web page until Ctrl-C and follows running swarms every few seconds. A swarm belongs to no machine: the page lists every swarm on the relay, whichever machines its members run on, stopped ones included, and is the same wherever you run the command. Its buttons [pause, resume or stop](#pausing-or-stopping-a-swarm) a swarm; nothing else can be changed from it. It shows five views of each:

- **Summary.** What the swarm reported to its initiator, the pull requests it mentions, the board posts tagged `milestone`, `decision`, `done`, `result` or `verdict`, and the tokens used in total, by model and by agent, sub-swarms included.
- **Org chart.** Initiator, lead, members and hires, each with its status, model, and post and message counts. Selecting someone shows their exchanges with everybody else, their brief, and the `live attach` command.
- **Board.** The swarm's topic, filtered by tag, author or text, with its files.
- **Direct messages.** One conversation per pair of agents, notes to `user` and `--fyi` messages included.
- **Timeline.** Every arrival, post and message in order, one line each.

A status of `waiting on a prompt` means the agent is stopped until somebody answers in its terminal.

Nothing records a swarm as such, so the page reads it back from the members' transcripts: their briefs say who started them, the roster and every address they mention lead to the rest of the team, and each received message sits in its receiver's transcript. This machine's transcripts are read from disk. Those of other machines come from the relay's archive, which each bridge updates every minute, so they lag by a minute or two and stay readable after a box is deleted. `--fyi` messages enter no transcript, so each bridge archives them beside their receiver's. A machine whose `one-conv` is too old to do so keeps them to itself.

The page fills in as transcripts arrive from other machines and says how many are still on their way. To analyze a swarm, use `--json` instead: it waits until everything has arrived, as long as transcripts keep coming (seconds for most swarms, minutes for one that left gigabytes of them), then prints the swarm as one object with `people`, `posts`, `messages` and `tokens`. If something could not be read, it prints the rest, names what is missing on stderr and exits with code 1. `loading`, `archive_error`, `board_error` and `notes_error` say the same in the object, and in the page's own API.

Token counts come from what each tool records. "New input" includes what is written to the cache; "read again from cache" is the context sent again with every call, by far the largest number and the cheapest per token. Claude Code subagents are included. Codex's automatic approval reviews are not, and Cursor and `agy` record no usable count.

The server binds to 127.0.0.1 and refuses any other `Host`, because the page shows private transcripts. It takes orders from its own page only, not from another website.

### Attaching to an agent

```bash
one-conv live attach codex:01a20e30
one-conv live attach @reviewer --print
one-conv live attach cloud-box/codex:01a20e30-c6a9-76d3-b309-76034733a500
```

`live attach` connects your terminal to the agent's tmux pane (`Ctrl-b d` detaches). `live ls` shows `WHERE` (`where` in `--json`, `tmux` for attachable pane): `tmux SESSION:WINDOW.PANE`, terminal app and tty, `claude background`, or `no terminal`.

Codex threads share a daemon without per-thread processes, so `one-conv` matches its tmux pane by `codex resume <id>`, then a single Codex pane in the thread's folder, then `spawned.json`. For registered boxes (`live box add`), `NODE/<tool>:<id>` attaches over `ssh -t` (`Ctrl-b Ctrl-b d` detaches the remote tmux if already inside local tmux).

### Names

```bash
one-conv live name reviewer
one-conv live names
one-conv live names --local
one-conv live whoami
```

Names are aliases; messages route and reply by address. Claiming a name held by a running session is refused, and taking one from a stopped session requires `--replace`. The bridge publishes names to the relay unless already claimed by another machine. `live names` lists local then remote online names (`--offline` includes stopped bridges). Inside an agent, use MCP `set_name`.

### Trust and limits

`crossSessionInbound: "accept"` allows any local process running as your OS user to inject user turns into any Claude Code session, including sessions skipping permission prompts. Without it, Claude Code holds incoming messages for approval.

Local messaging connects trusted processes of one user and is not authenticated. Senders outside an agent session are labeled `user` at an interactive terminal and `unknown` otherwise. `--from` must name a running session, but any local process can supply it. Message bodies cannot open or close an envelope. Senders are limited to 10 messages per target per 5 minutes.

Live state lives in `~/.config/agent-conv-cli/live` (override with `ONE_CONV_LIVE_DIR`). After delivery between two identified sessions, `peers.json` records the sorted pair and last exchange timestamp to drive `local feed` defaults; it grants no permission.

### Keeping multi-agent exchanges readable

Relayed messages land as user turns in the receiver's thread and only as tool calls in the sender's thread (hidden unless `--raw`), so point references at the receiver.

- Start each message with `to: <address>  cc: <addresses>  re: <subject>`.
- Reference long or optional content with receiver address, send time, and a distinctive quoted phrase for `one-conv local search` instead of "see its latest turn".
- Copy short or actionable wording (decisions, approval scope, commands) verbatim, or whenever the recipient cannot read local threads.
- End exchanges once. Use `--fyi` for non-waking notices into `local feed`, `--no-reply` for results someone is waiting on, and `closing re: <subject>` on the final actionable message. Never reply to `reply="none"`.
- Use `--when now` (default) to steer a busy agent at its next tool boundary, or `--when idle` to hold on the bridge until the current turn ends (`live status ID` reports `held until ... is idle`, then `delivered`, `unconfirmed`, or `expired` after 7 days or session exit).
- Stopped Claude Code sessions with a local transcript accept messages locally or across the relay (`queued until ... runs again`). That machine's bridge delivers queued messages oldest-first when the session resumes, expiring after 7 days. Stopped named sessions keep their `@name` until replaced with `--replace`.

Delivery order is not guaranteed across coding tools.

### Following other agents' threads

```bash
one-conv local feed --follow codex:01a1
one-conv local feed
one-conv local feed --full codex:01a1
one-conv local feed --following
```

The reader is the calling session (`--as ADDRESS` outside one). It follows live-message partners from the last 7 days plus `--follow` additions (`--unfollow` mutes partners). Each reader tracks two positions ("notified" for digest, "read" for `--full`; `--peek` advances neither). `--max-chars` caps the digest (default 1500, minimum 80). First-time threads show their last 3 readable turns.

`local feed` is best-effort incremental history stored under `feeds/` in the live directory. Transcript rewrites reset to the last 3 turns with a notice. Cursor stores are parsed on every run because of SQLite WAL updates. FYI messages appear first (`--full inbox` prints full text) and leave the feed after 7 days; the inbox file keeps them. `live install` intentionally adds no automatic feed hook.

## Working across machines

Each machine runs one background bridge (`one-conv live serve`) with no inbound network access. Deploy the default Cloudflare Worker relay once via [relay-worker/README.md](relay-worker/README.md), then add machines with single-use invites:

```bash
one-conv live invite studio                                                   # on a connected machine
one-conv live join 'https://<your-relay>.workers.dev#studio.<code>'           # preview steps
one-conv live join 'https://<your-relay>.workers.dev#studio.<code>' --yes     # join
```

`live join --yes` redeems the invite, saves relay settings and token in `<live dir>/bridge/serve.json` (mode 600), runs `live install`, and installs and starts the bridge. Invites work once and expire after 15 minutes (`--ttl 2h`, up to 24 hours). The code stays after `#` and travels only in a request body. Replacing an existing node requires `--replace`.

Manage nodes and prune short-lived invitees:

```bash
one-conv live nodes
one-conv live nodes prune --prefix cloud- --older-than 1d --as-settings boot.json
one-conv live nodes prune --prefix cloud- --older-than 1d --as-settings boot.json --yes
```

Only the inviter can revoke a node once it stops polling (`--as-settings` reads a mode-600 `{hub, node, token}` file). Online nodes, nodes with active invitees, the acting node, and this machine are always kept; nodes that never polled are revoked only when named explicitly.

Manual bridge control:

```bash
one-conv live serve --hub https://<your-relay>.workers.dev --node ci-runner --token-stdin < ci-runner.token
one-conv live serve --install --yes
one-conv live serve --status
one-conv live serve --stop
```

### Teleporting a session to another machine

```bash
one-conv live teleport studio --check
one-conv live teleport studio --yes
```

Agents call MCP `teleport` (`check_only=true` first).

1. **Inventory.** Extracts coding tool, model, approvals mode, git checkout state (remote, branch, commit, uncommitted files, unpushed commits), CLI tools and counts, MCP servers, skills, and dotfile names read under `~` (never contents).
2. **Check.** Target's bridge checks each item (`ok`, `missing`, `unknown`), including repository match by normalized remote URL under project roots and commit fetchability.
3. **Provisioning brief.** Gaps never block a move. Both machines save `<live dir>/teleport-briefs/<id>.md` explaining why each missing item is needed and how to install or configure it (Homebrew, `uv tool`, `pipx`, `npm -g`, `cargo install`, `go install`, git checkout, Linux equivalents, redacted MCP config with `<set me>`, skill remote, clone command, and login commands). Secrets are never read or copied.
4. **Snapshot.** Commits uncommitted and untracked files (outside `.gitignore`) as `wip(teleport): <id>` in a temporary index with no hooks and pushes with unpushed commits to `teleport/<id>`, leaving your working tree, index, and branch untouched. Secret-like files (`.env*`, `*.pem`, `*.key`, `id_rsa*`, `credentials*.json`, `*.p12`) and files over 10 MB stay behind and are listed in the brief.
5. **Move.** Syncs the session to the archive. Target installs a missing coding tool (Claude Code and Codex via `npm`, the others with their official installer), clones missing repos, and checks out the commit (reusing a clean clone already at that commit, otherwise creating a worktree under `~/worktrees/<repo>/teleport-<id>` without touching existing checkouts). Starts the same coding tool in tmux with the same model, approvals mode (or `--mode`), and conversation brief, moving `@name` over.
6. **Confirm and provision.** Continuation sends `teleported: now NODE/<tool>:id in DIR at BRANCH@SHA; continuing from: ...`, runs Step 0 from the brief, sends one `user` note (tag `teleport`) for human-only logins or secrets, and resumes the task. Origin stops working on the task.

Blockers are missing `tmux`, an un-auto-installable coding tool, or a `--cwd` in another repository (unless `--force`).

Targets opt in explicitly:

```bash
one-conv live serve --accept-teleport
one-conv live join '<invite>' --accept-teleport --yes
```

Default project roots are `~/Documents`, `~/code`, `~/src`, `~/projects`, `~/dev`, `~/git`, `~/repos`, `~/work`, `~/worktrees`, and `~/github` (two levels deep). Override with `project_roots` and `worktree_root` in `serve.json`, or `ONE_CONV_PROJECT_ROOTS` (colon-separated) and `ONE_CONV_TELEPORT_WORKTREES`. Both machines append to `<live dir>/teleports.jsonl`.

### Renting boxes for agents

`one-conv` can rent Coder VMs and start agents on them with one command:

```bash
one-conv live spawn claude --on review-1 --create --cwd ../api --brief-file brief.md --yes
```

That rents `review-1`, installs what agents need, joins it to the relay, sends it the commit checked out in `../api`, checks the box, and starts the agent there. Allow about 15 minutes for a new box: the check restarts the VM once and tries the coding tool you asked for, and the agent starts only if nothing failed. When no other box is online, `spawn` warns that messages between boxes are unproven and starts the agent. On a box that already runs, the agent starts in seconds.

The renting machine needs a logged-in `coder` CLI and a bridge, or another relay node that rents for it (see [Renting from a machine without a Coder login](#renting-from-a-machine-without-a-coder-login)). Set the [agent logins](#agent-logins-on-a-box) once before the first box.

```bash
one-conv live box create build-1 build-2 --yes     # rent several at the same time and check each
one-conv live box check build-1                    # use the box, and name what does not work
one-conv live box check build-1 --repair           # set it up again when a row fails
one-conv live box ls                               # registered boxes and whether they run
one-conv live box rm build-1 --delete-vm --yes     # delete the VM and stop its billing
```

- **`box create`** also finishes a box whose setup stopped halfway and updates an existing one to this machine's version. `--no-check` stops once the box is installed. `--template` names another Coder template.
- **`box check`** starts test sessions that exchange messages, board posts and a transcript, and asks one real agent per coding tool for an answer. It kills the bridge, and restarts the VM only while nothing else is on it. Exit code 0 means ready, 1 failed, and 3 that only the exchange with another box is missing, because no other box is online.
- **Idle boxes power off** after 30 minutes, as described below for teleports. A box that is off still bills its disk, so delete it when its work is done.

#### Agents on another machine

`live spawn --on NODE` works with any relay node whose bridge runs with `--accept-teleport`, rented or not. A registered box that is off is powered on first.

- The agent gets a checkout of the commit in `--cwd`, submodules included. Uncommitted changes stay behind: commit first.
- It answers at `NODE/<tool>:<id>`, and its brief carries your address, so messages work both ways.
- `one-conv live stop NODE/<tool>:<id> --yes` stops it from the machine that started it.
- It hands work back as commits. Get them with `one-conv live code fetch NODE REF`.
- A coding tool without a login on NODE is stopped, and the error names the command that logs it in.
- Right after a VM restart, wait until `one-conv live nodes` shows it online.

A swarm can span machines: add `@NODE` to a member, and `--create` to rent the nodes that do not exist.

```bash
one-conv live swarm 'port the parser' --agent claude:opus --agent codex@build-1 --agent claude@build-2 --create --yes
```

A swarm runs in `yolo` mode by default. A rented box takes over the answer you gave Claude Code about that mode on the machine that rents it; where you never accepted it, pass `--mode auto`.

#### Agent logins on a box

A new box gets Claude Code and Codex, and `agy` and Cursor as spare tools. It has no login for any of them. `box create` lists the missing ones with the command to run.

Claude Code and Codex can log in with a token. Give it tokens as `op://` references to 1Password: the machine that manages the box reads the values with `op` and sends them over ssh stdin into the box's tmux server, so no file holds them. They last until the VM or that tmux server restarts, and the next `box start` or `spawn --on` sends them again. Codex would save them in its shell snapshots, so `one-conv` lists their names under `shell_environment_policy.exclude` in the box's `~/.codex/config.toml`.

Create each token once, for all your boxes:

| Coding tool | Variable | Where the token comes from | Lifetime |
| --- | --- | --- | --- |
| Claude Code | `CLAUDE_CODE_OAUTH_TOKEN` | `claude setup-token` (Pro, Max, Ultra, Team or Enterprise plan) | One year |
| Codex | `CODEX_ACCESS_TOKEN` | [Access tokens](https://chatgpt.com/admin/access-tokens) in a ChatGPT Business or Enterprise workspace; an owner may have to allow them first | Chosen when you create it, within the workspace's limit |

Store the references once on the machine that manages the boxes. Each box created afterwards gets a copy:

```bash
one-conv live box defaults --env CLAUDE_CODE_OAUTH_TOKEN=op://VAULT/ITEM/claude \
  --env CODEX_ACCESS_TOKEN=op://VAULT/ITEM/codex --op-account ACCOUNT --yes
one-conv live box defaults                # print what is stored: references, never values
one-conv live box start NODE --yes        # send the values again after you replace a token
```

Agents already running keep the old token. `box create --env` and `--op-account` override the defaults for one box. `--env` refuses a plain value, and `--unset NAME` forgets a variable. A box that exists keeps its own references, and `box create` on it adds the ones it lacks. 1Password must be unlocked on the managing machine when it reads the values.

- Run `claude setup-token` in your own terminal, never through an agent: it prints the token, which would stay in the transcript.
- Paste the values in the 1Password app. `op item create field=value` leaves them in your shell history.
- `claude setup-token` cannot open Remote Control sessions or reach claude.ai connectors. MCP servers configured on the box work.
- `claude auth status` reports a login for any value of the variable, even a wrong one. Only an answered prompt proves the token works. `codex login status` does check its token online.
- `OPENAI_API_KEY` and `CODEX_API_KEY` do not log in interactive Codex. `CODEX_ACCESS_TOKEN` needs Codex 0.138.0 or newer.

Without a Codex access token, log in on each box with `one-conv live box ssh NODE -- codex login --device-auth`. That login stays on the box's disk. Never copy `~/.codex/auth.json` from another machine: Codex renews it in place, and OpenAI rules out sharing one file between machines.

#### Code between machines

```bash
one-conv live code send NODE              # give NODE the current commit
one-conv live code fetch NODE             # get the commit NODE's checkout is at
one-conv live code fetch NODE CHANGE_ID   # get a change tested there with `live check`
```

Run them in a checkout of the repository, or name it with `--cwd FOLDER`; the other machine finds its own by folder name. The commit arrives as a ref, `refs/remotes/<machine it came from>/<branch>` or `refs/one-conv/changes/<id>`, and no checkout, branch or index changes: review it with `git diff HEAD...REF`, then merge it. The output is `REF COMMIT`, or `{ref, commit}` with `--json`.

- Uncommitted changes do not travel. Commit first, or share a `live check` id.
- `REF` defaults to `HEAD`. Name one when the box has several worktrees of the repository, because `fetch` cannot choose between them.
- Commits go through the relay, so private repositories and unpushed branches need no git login on the box. The box must accept requests (`live serve --accept-teleport`); the machine that runs the command need not.
- This needs the Cloudflare Worker relay. The Python relay refuses it.

#### Renting from a machine without a Coder login

`one-conv live serve --accept-boxes` on a machine logged in to Coder lets your other relay nodes create, start, stop and delete boxes through it. It is off by default, `--no-accept-boxes` turns it off again, and `--accept-teleport` does not imply it. Guests of a share link are always refused.

### Cloud boxes for teleports

Scaleway VMs are supported through a logged-in `scw` CLI:

```bash
scripts/box-bootstrap.py <vm-ip> --yes
one-conv live invite cloud-box
one-conv live box add cloud-box --scaleway <instance-id> --zone fr-par-1 --yes
one-conv live box ls
one-conv live box start cloud-box --yes
one-conv live box ssh cloud-box -- wa login
one-conv live box stop cloud-box --yes
one-conv live box rm box-test --delete-vm --yes
```

`box-bootstrap.py` locks down SSH (accepts only `--key`, defaulting to `~/.ssh/id_ed25519.pub` then `id_rsa.pub`, disables root login, masks `scw-fetch-ssh-keys`, enables `ufw` port 22 only + `fail2ban`). For managed VMs (such as Coder workspaces), use `--no-host-setup`:

```bash
coder config-ssh --yes
scripts/box-bootstrap.py claudine.coder --no-host-setup --yes
```

Give Scaleway boxes a dedicated inbound-drop security group allowing only TCP 22:

```bash
sg=$(scw instance security-group create name=cloud-box project-id=<project> inbound-default-policy=drop \
       outbound-default-policy=accept stateful=true zone=fr-par-1 -o json | jq -r .security_group.id)
for range in 0.0.0.0/0 ::/0; do
  scw instance security-group create-rule security-group-id=$sg direction=inbound action=accept protocol=TCP \
    dest-port-from=22 ip-range=$range zone=fr-par-1
done
scw instance server update <instance-id> security-group.id=$sg zone=fr-par-1
```

Teleporting powers a stopped box on and waits about a minute for its bridge. The registering machine's bridge powers it off after 30 minutes with no busy session and no SSH login (`who` as `--user`; `ONE_CONV_BOX_IDLE_MINUTES`, `0` disables). Boxes live in `<live dir>/boxes.json`.

### Self-hosted Python relay

```bash
uv run scripts/live-hub.py serve --db relay.db
uv run scripts/live-hub.py invite laptop --db relay.db --url ssh://me@relay-box
(umask 077; uv run scripts/live-hub.py token add laptop --db relay.db > laptop.token)
one-conv live serve --hub ssh://me@relay-box --node laptop --token-stdin < laptop.token
```

Binds to `127.0.0.1:8789` by default (`archive.db` beside `relay.db`). Reach it over `ssh://` or behind a TLS proxy.

### How the bridge works

- **Service.** `--install --yes` installs a macOS `launchd` agent or Linux systemd user unit (`one-conv-bridge.service`). `--stop` keeps it stopped; `--uninstall --yes` removes it.
- **Transport.** `ssh://` runs `ssh -N -L` non-interactively to known hosts only; `https://` verifies TLS; plain `http://` allows loopback only (`127.0.0.1`, `::1`). Tokens travel only in headers, redirects are not followed, and environment proxies are ignored.
- **Shared connections.** Every `one-conv` command and MCP server of the machine sends its relay requests through the bridge, over a Unix socket only you can open (`bridge/relay.sock` in the live directory). The bridge passes them on over a few connections it keeps open (20 at most). Google Cloud lets a VM hold 64 connections to one address and counts closed ones for two minutes, so commands that each opened their own would soon hang. Without a bridge, a command connects by itself.
- **Publishing and delivery.** Publishes sessions every 15 seconds. Cloudflare Worker pushes over WebSocket (`/v1/stream`) with backoff reconnect; Python relay long-polls `/v1/inbox`. Images upload to the relay and save locally on the target.
- **Queueing and deduplication.** Offline sends queue locally and post later under the same ID. Receiving machines record each message before delivery so redeliveries never duplicate. Interrupted deliveries report `unconfirmed`. `live status ID` shows `accepted`, `refused`, `unconfirmed`, or `stored`.
- **Archive sync.** Syncs local agent histories every minute (Cursor IDE every 15 minutes) under the node's own name.
- **Teleport requests.** Travel as `request` posts executed at most once; requests seen over one minute late are refused.
- **Revocation.** `token revoke NODE` (via `relay_admin.py` or `live-hub.py`) cuts a machine off.

## Sharing a session with a colleague or their agent

```bash
one-conv live share --label Alice --yes
one-conv live share --session laptop/claude:<id> --ttl 2h --yes
one-conv live share --label Alice --transcript --yes
one-conv live share --list
one-conv live share --revoke <share id> --yes
```

Prints `[secret]` setup lines (`--json` returns `claude_command`, `codex_config`, `one_conv_command`, `link`, `mcp_url`, `secret`):

```bash
# Claude Code
claude mcp add --transport http one-conv-share-alice https://<your-relay>/s/<id>/mcp --header "Authorization: Bearer <secret>"
```

```toml
# Codex (~/.codex/config.toml)
[mcp_servers.one-conv-share-alice]
url = "https://<your-relay>/s/<id>/mcp"
http_headers = { Authorization = "Bearer <secret>" }
```

```bash
# one-conv CLI
one-conv live send 'https://<your-relay>/s/<id>#<secret>' 'what changed in the API?' --yes
```

Browser chat page is `https://<your-relay>/s/<id>#<secret>`.

Share MCP server tools (`/s/<id>/mcp`, streamable HTTP, bearer secret, no OAuth):

| Tool | Purpose |
| --- | --- |
| `ask(text, wait_seconds=120)` | Post and wait up to 600 seconds for answer (`status="pending"` with `after` on timeout) |
| `send(text)` | Post without waiting |
| `read_replies(after=0, wait_seconds=0)` | Read answers after a cursor |
| `session_info()` | Label, `@name`, online and busy state, transcript flag (plus title and `archived_through` if granted) |
| `read_session(offset, limit=40, around, raw=false)` | With `--transcript`, read turns paged up to 60,000 characters |
| `search_session(query, limit=20)` | With `--transcript`, search turns holding every word, newest first |

Secrets stay after `#` in page links and in headers for API clients; the relay stores only a digest. Default TTL is 24 hours (up to 30 days). Without `--transcript`, shares are messaging-only. Guest messages arrive as `<one-conv-message from="guest:<share id>" kind="guest" from-handle="Alice">` with explicit non-approval rules. Guests can send text only (8 KB max, 20 messages per 5 minutes), and messages are refused while the bridge is offline. Inbox notes tagged `share` fire on creation and first guest message.

## Shared board

```bash
one-conv board topics
one-conv board read release-2-0
one-conv board read release-2-0 --tag decision --peek
one-conv board state release-2-0
one-conv board read release-2-0 --post 412
one-conv board post release-2-0 'Decision: ship behind the flag' --tag decision --yes
one-conv board post pr-42 'Benchmark before/after' --file bench.csv --yes
one-conv board post pr-42 'Decision: ship it' --to @reviewer --yes
one-conv board get pr-42 <file id> -o bench.csv
one-conv board search 'rollback' --topic release-2-0
one-conv board rm pr-42 <post id> --yes
```

- **Topics.** Slugs up to 48 lowercase letters, digits, and hyphens; first post creates the topic (`--title` names it).
- **Limits.** Up to 32 KB text, 8 tags, and 4 files up to 25 MB each (with recorded name, size, content type, and SHA-256).
- **Who hears of it.** `--to` (repeatable) also sends the post to a session, as a message: an address, an `@name`, and on a swarm's topic `lead` or `team`. Every other post waits to be read.
- **Retries.** Identical posts within 10 minutes store once.
- **Read positions.** Stored locally per reader (`calling session`, `--as NAME`, or `user`) and per tag filter in `board/read.json` in the live directory. `local feed` prints `board: N new posts in <topic>` without moving positions.
- **Deletion.** Soft-delete allowed only for the posting node or relay admin (`board rm` with admin token on Worker; `scripts/live-hub.py board-rm` on Python relay). Requires a relay.

## MCP servers

### Local MCP server

Run `one-conv mcp --config` and merge the `one-conv` entry into your client's `mcpServers` config. Regenerate if you move the checkout or Python environment. Direct stdio launch is `one-conv mcp` (uses the [official MCP Python SDK](https://py.sdk.modelcontextprotocol.io/)).

| Tool | Purpose |
| --- | --- |
| `list_chats` | List cloud conversations or local projects |
| `read_conversation` | Read a cloud conversation or local project/session |
| `search_conversations` | Search saved message text |
| `pack_conversations` | Cited, redacted, token-budgeted answer pack (local by default) |
| `find_conversations` | Find conversations by title |
| `list_accounts` | Saved cloud account groups without checking login validity |
| `list_live_sessions` | Running agent sessions and addresses |
| `send_message` | Deliver a turn into a running session or saved Claude cloud session |
| `set_name` | Claim `@name` for the calling session |
| `read_user_inbox` | Read notes sent to `user` without marking them read |
| `share_session` | Create a single-session share for the calling session |
| `teleport` | Move the calling session to another relay node |
| `board_topics`, `board_state`, `board_read`, `board_post`, `board_vote`, `board_same`, `board_claim`, `board_search` | Shared board operations as the calling session |

Readers accept `namespace="cloud"` (default) or `namespace="local"`, optional source filter, and limit. Reads preserve unread markers and hide tools/thinking unless `raw=true`. Responses include `data`, `freshness`, and `notices`. `refresh=true` pulls up to 100 conversations per account and reports errors instead of returning stale data; searches always use saved history.

### Remote MCP server for the Claude app

The Cloudflare Worker relay serves streamable HTTP MCP at `/mcp` using OAuth 2.1 with dynamic client registration and a single owner passphrase (`OAUTH_KV` and `MCP_OWNER_PASSPHRASE` via [relay-worker/README.md](relay-worker/README.md)). In Claude, open Settings, then Connectors, then Add custom connector, and enter `https://<your-relay>.workers.dev/mcp`.

| Tool | Purpose |
| --- | --- |
| `search_conversations` | Lowercase phrase or `all_words` search over archived transcripts |
| `read_conversation` | Paged turns (up to 60,000 characters; follow `next_offset`) by key, session ID, or `NODE/<tool>:id` |
| `list_live_sessions` | Sessions published by bridges |
| `send_message` | Post as `claude-app/user` (10-minute idempotency window) |
| `message_status` | Delivery outcome of a sent message |
| `read_notes` | Notes sent to `user`, by tag after a cursor |
| `board_topics`, `board_read`, `board_search`, `board_post` | Shared board operations (`board_post` files inline `text` or `base64` up to 1 MB each) |

## Command reference

Run `one-conv --help`, `one-conv cloud --help`, `one-conv local --help`, `one-conv live --help`, or `one-conv board --help`, and `--help` on any subcommand. Hidden compatibility commands are documented in [LEGACY_COMMANDS.md](LEGACY_COMMANDS.md).

## Development, releases, and tests

Run the offline test suite in parallel:

```sh
uv run --no-project --with-requirements tests/conftest.py python -m pytest -n auto tests
```

Each test file is a PEP 723 script with the same pins.

When adding a CLI command, add it to `tools` in [`mcpb.json`](mcpb.json) or to `EXCLUDED` in `tests/test_extension_scope.py` with a reason, or that test fails.

Every merge to `main` changing shipped files (everything except Markdown docs, `tests/`, and `relay-worker/`, with `SKILL.md` counted as shipped) triggers `.github/workflows/release.yml`, which tags the next `vX.Y.Z` patch version and runs `extension.yml` to build and attach the `.mcpb` archive. For a new minor or major line, push its first tag manually (`git tag v0.2.0 && git push origin v0.2.0`).
