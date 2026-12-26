# one-conv

`one-conv` is a CLI and MCP server that unifies your AI conversation history and connects running coding agents across machines.

Read and search transcripts from every local coding tool and cloud AI chat in one place, build cited answer packs to brief agents on past work, let running agents message and spawn each other, teleport live sessions between machines or cloud VMs, and share a single session with a colleague.

```mermaid
flowchart LR
    subgraph M1["Your machine"]
        T1["Local coding tools<br/>Claude Code, Codex, Cursor, omp, agy"]
        B1["Browser logins<br/>ChatGPT, Claude, Cowork, Codex cloud"]
        OC["one-conv<br/>CLI, local MCP, bridge"]
        T1 --> OC
        B1 --> OC
    end

    R["Relay<br/>Cloudflare Worker or Python<br/>messages, archive, board, /mcp"]
    OC <--> R

    subgraph M2["Other machines and cloud VMs"]
        OC2["one-conv bridge<br/>live sessions and teleports"]
    end
    R <--> OC2

    CA["Claude app<br/>phone, desktop, web"] <--> R
    G["Colleague or their agent<br/>single-session share link or MCP"] <--> R
```

## Features

### 1. One history across every AI tool

`one-conv` reads local transcripts directly from disk and pulls cloud conversations into a private local cache through your existing browser logins.

| Namespace | Sources |
| --- | --- |
| `local` | Claude Code, Codex CLI, Cursor (IDE and CLI), Oh My Pi, Antigravity CLI (`agy`), and synced sessions from your other machines |
| `cloud` | ChatGPT, Claude Chat, Codex cloud, Cowork cloud, and Claude Code cloud (`claude.ai/code`) |

Search by exact substring, BM25 keyword relevance (`--ranked`), or meaning (`--semantic`, using a local CPU embedding model with no GPU). When briefing another agent, `pack` builds a token-budgeted set of verbatim, cited, secret-redacted excerpts from past sessions:

```bash
one-conv local search 'bridge reconnect' --ranked
one-conv local search 'agent dies when the websocket drops' --semantic
one-conv local pack 'why did the bridge drop messages' --max-tokens 2000
one-conv cloud chats --refresh
```

### 2. Live messaging between running agents

Any running Claude Code, Codex, Oh My Pi, Cursor, or `agy` session can message another session on this machine or on another machine through the relay. Messages arrive as a new user turn labeled with the sender's address and `@name`.

```mermaid
sequenceDiagram
    participant Lead as Laptop (claude:4f1a @lead)
    participant Relay as Relay
    participant Worker as Studio (codex:01a1 @builder)

    Lead->>Relay: send_message(to="@builder", text="run the migration")
    Relay->>Worker: push user turn via bridge
    Worker->>Relay: send_message(to="laptop/claude:4f1a", text="migration passed")
    Relay->>Lead: push reply turn via bridge
```

You can also spawn interactive peer agents in tmux (`live spawn`), start a team of them that organises itself like a company around one goal, hires as it needs and survives a subscription running out (`live swarm`), attach your terminal to watch or approve prompts (`live attach`), follow teammates' new turns without waking them (`local feed`), or send a follow-up turn directly into a saved Claude Chat, Cowork, or Claude Code cloud session.

```bash
one-conv live ls
one-conv live send @reviewer 'the migration is on branch m42' --yes
one-conv live spawn codex --cwd ../review --mode auto --brief-file brief.md --yes
one-conv live spawn claude --on review-1 --create --brief-file brief.md --yes   # on a rented VM
one-conv live swarm 'ship the v2 export API' --agent claude:opus --agent codex --yes
one-conv live pause ID --yes   # set a swarm aside on every machine; `live resume` takes it up again
one-conv live swarm-view   # web page: each swarm's results, tokens, org chart, board and messages, on every machine
one-conv live attach @reviewer
```

### 3. Cross-machine continuity and teleport

Each connected machine runs a background bridge (`one-conv live serve`) with no inbound ports required. Adding a machine takes one single-use invite command (`live invite` and `live join`).

- **Shared archive.** Every bridge syncs local transcripts to the relay automatically, so `one-conv local thread studio/codex:<id>` reads a session from another machine right from your laptop.
- **Teleport.** Move a live session from a laptop to an always-on server or an on-demand cloud VM (`live teleport studio --yes`). `one-conv` snapshots uncommitted work to a `teleport/<id>` branch without touching your working tree, checks what tools and configs the target lacks, starts the same coding tool there with your conversation, and hands it a provisioning brief.
- **Agents on rented machines.** `live spawn claude --on review-1 --create` rents a Coder VM, sets it up, and starts the agent there with your commit. `live swarm --agent codex@review-1` spreads a team over several machines.
- **On-demand cloud boxes.** Register a Scaleway VM (`live box add`) so teleporting powers it on automatically and shuts it down after 30 minutes idle.
- **Temporary HTTPS previews.** Expose a local port through the relay (`live expose 3000`) with outbound HTTPS only.

### 4. Shared board and single-session guest sharing

- **Shared board (`board`).** Store pull-only notes, decisions, and files (up to 25 MB each) on named topics on the relay so any machine or agent can read them later without waking anyone.
- **Guest sharing (`live share`).** Generate a scoped link and MCP server for one running session so a colleague or their Claude Code or Codex agent can talk to that session without seeing anything else. Optionally grant read-only access to that session's archived transcript with `--transcript`.

### 5. MCP servers and Claude Desktop extension

- **Claude Desktop extension.** Download [one-conv-cli.mcpb](https://github.com/ClementWalter/one-conv-cli/releases/latest/download/one-conv-cli.mcpb), double-click it, and click Install. It ships the credential helper prebuilt and exposes the CLI commands as tools, requiring `confirm=true` for writes.
- **Local MCP server.** Run `one-conv mcp --config` to wire `one-conv` into Claude Code, Codex, Cursor, or another MCP client over stdio.
- **Remote MCP server.** The Cloudflare Worker relay serves OAuth-protected MCP at `/mcp` so the Claude app on phone, desktop, or web can search your synced archive, read the board, and message running agents.

## Quick start

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/ClementWalter/one-conv-cli.git
cd one-conv-cli
mkdir -p ~/.local/bin
ln -s "$PWD/bin/one-conv" ~/.local/bin/one-conv
one-conv live install --yes
```

Restart your running coding agents after `live install --yes`.

To connect a relay, configure cloud accounts, set up cloud boxes, or configure longer history retention, point your coding agent at [AGENTS.md](AGENTS.md) or install this repository as an agent skill ([SKILL.md](SKILL.md)) and ask it to run the setup for you.

## Documentation

| Document | Audience and contents |
| --- | --- |
| [AGENTS.md](AGENTS.md) | Full setup instructions, command options, JSON schemas, bridge internals, teleport and cloud box setup, MCP configuration, and developer/release rules |
| [SKILL.md](SKILL.md) | Compact agent skill loaded into coding agents and the Claude Desktop extension |
| [relay-worker/README.md](relay-worker/README.md) | Deploying the default Cloudflare Worker relay, admin commands, and HTTP APIs |
| [ARCHIVE.md](ARCHIVE.md) | Relay archive behavior, standalone self-hosted archive server, and freeing local disk space |
| [PROVIDERS.md](PROVIDERS.md) | Experimental cloud adapter boundaries, upstream change handling, and verification notes |
| [LEGACY_COMMANDS.md](LEGACY_COMMANDS.md) | Hidden compatibility top-level commands and legacy ChatGPT asset sync |

## Privacy policy

The Claude Desktop extension built from this repository keeps your data on your Mac and talks only to the services it connects to. Full policy: <https://clementwalter.github.io/claude-extensions/privacy/>.
