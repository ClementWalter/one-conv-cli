# one-conv relay on Cloudflare

This directory contains the default `one-conv` relay, a Cloudflare Worker that connects your machines' bridges (`one-conv live serve`), stores the conversation archive they sync, and serves the remote MCP server for the Claude app. It implements the same API as the self-hosted Python relay (`scripts/live-hub.py`).

| Component | Cloudflare resource |
| --- | --- |
| Live relay (node tokens, sessions, messages, invites, session shares) | Durable Object `Relay` (SQLite) |
| Guest chat page for a shared session (`/s/<id>`, `live share`) | `src/share-page.html`, bundled as text |
| Shared session transcript for `--transcript` shares (`/v1/shares/<id>/transcript`, `read_session`, `search_session`) | Archive copy (`ArchiveIndex` and R2) of that single session, rendered by `src/transcript.ts` and `src/share-transcript.ts` |
| Shared session MCP server for a guest's agent (`/s/<id>/mcp`, bearer secret, no OAuth) | Durable Object `Relay` (`src/share-mcp.ts`); `ask` waits on an in-memory promise and uses no CPU while waiting |
| Exposed local server (`/x/<id>/...`, `live expose`, `src/exposures.ts`) | Durable Object `Relay`; metadata in SQLite under a digest of the ID, with request and response bodies kept in memory only |
| Archive index | Durable Object `ArchiveIndex` (SQLite) |
| Shared board (`/v1/board`, `one-conv board`, `src/board.ts`) | Durable Object `Relay` (SQLite tables `board_topics`, `board_posts`, `board_files`) |
| Archive chunks, message images, and board files (`board/<topic>/<file id>`) | R2 bucket, binding `ARCHIVE` |
| OAuth grants for the remote MCP connector | KV namespace, binding `OAUTH_KV` |

## Deploy from scratch

You need a Cloudflare account on the Workers Paid plan (required by the raised CPU limit in `wrangler.jsonc`) with R2 enabled, Node.js 24, and [uv](https://docs.astral.sh/uv/). Run every command from this directory.

1. Install pinned dependencies and log in:

   ```sh
   npm ci
   npx wrangler login
   ```

2. Create the R2 bucket and KV namespace:

   ```sh
   npx wrangler r2 bucket create one-conv-archive
   npx wrangler kv namespace create OAUTH_KV
   ```

   `wrangler.jsonc` contains the author's deployment IDs. Replace the `OAUTH_KV` ID with the ID printed above. If you used a different bucket name, update `bucket_name` as well. Keep `name` or change it to set your Worker URL (`https://<name>.<your-subdomain>.workers.dev`).

3. Generate the admin secret in a private file and upload it to the Worker. This secret mints node tokens and invites; never paste it into a command line or chat.

   ```sh
   mkdir -p ~/.config/one-conv
   (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.config/one-conv/relay-admin.token)
   npx wrangler secret put RELAY_ADMIN_TOKEN < ~/.config/one-conv/relay-admin.token
   ```

4. Set the passphrase for the Claude app remote MCP connector (step 7) and deploy:

   ```sh
   npx wrangler secret put MCP_OWNER_PASSPHRASE   # prompts; use a long random passphrase
   npx wrangler deploy
   ```

   `wrangler deploy` prints your Worker URL, shown below as `https://<your-relay>.workers.dev`.

5. Connect your first machine. `relay_admin.py` reads the admin secret from the environment and prints a `one-conv live join` command:

   ```sh
   RELAY_ADMIN_TOKEN="$(cat ~/.config/one-conv/relay-admin.token)" \
     uv run scripts/relay_admin.py --url https://<your-relay>.workers.dev invite laptop
   ```

   Run the printed `one-conv live join '...' --yes` command on that machine. It saves the node token, runs `one-conv live install`, and installs and starts the bridge. Use `token add NODE` instead to print a raw token for `one-conv live serve --hub URL --node NODE --token-stdin`.

6. Connect each additional machine from one already connected, without the admin secret:

   ```sh
   one-conv live invite studio                  # on a connected machine
   one-conv live join '<printed invite>' --yes  # on the new machine
   ```

   An invite works once and expires after 15 minutes (`--ttl`, up to 24 hours). Inviting a node name that already has a token requires `--replace`, which revokes the old token when the new machine joins.

7. Connect the Claude app to the remote MCP server. Open Settings, then Connectors, then Add custom connector. Enter `https://<your-relay>.workers.dev/mcp` and enter the passphrase from step 4 when prompted.

Verify a connected machine with `one-conv live serve --status`. Its settings and token (mode 600) are saved in `<live dir>/bridge/serve.json`, which defaults to `~/.config/agent-conv-cli/live/bridge/serve.json`.

## Admin script

```sh
export RELAY_ADMIN_TOKEN="$(cat ~/.config/one-conv/relay-admin.token)"
uv run scripts/relay_admin.py --url https://<your-relay>.workers.dev token list
uv run scripts/relay_admin.py --url https://<your-relay>.workers.dev token revoke studio
uv run scripts/relay_admin.py --url https://<your-relay>.workers.dev invite studio --ttl 1h
```

`scripts/import_archive.py` copies a Python relay's `archive.db` into this Worker relay. It is idempotent and safe to rerun.

The admin token can also delete any board post, whereas a node token can delete only its own posts:

```sh
ONE_CONV_HUB_URL=https://<your-relay>.workers.dev ONE_CONV_HUB_TOKEN="$RELAY_ADMIN_TOKEN" \
  one-conv board rm TOPIC POST_ID --yes
```

## Board API

All board routes require a node token.

| Route | Behavior |
| --- | --- |
| `GET /v1/board?read=<topic>:<seq>...` | Lists topics newest activity first with post counts, `last` sequence number, and `unread` counts past each given position |
| `GET /v1/board/<topic>?after=&limit=&tag=` | Lists live posts after a sequence number, oldest first, plus the topic's `last` sequence number |
| `POST /v1/board/<topic>/files` | Uploads raw file bytes named by the percent-encoded `X-File-Name` header; returns file ID and SHA-256 |
| `POST /v1/board/<topic>` | Creates a post from `{id, from, name, text, tags, files, title}`; idempotent by `id` |
| `GET /v1/board/<topic>/files/<id>` | Serves a file attached to a live post as an attachment |
| `DELETE /v1/board/<topic>/posts/<id>` | Soft-deletes a post (allowed for the posting node or the admin token) |
| `GET /v1/board/search?q=&topic=&words=1` | Substring search (or all-words search with `words=1`) over post text, newest first |

Board tables are created when the `Relay` Durable Object starts, so no manual migration is required.

## Exposure API

`one-conv live expose PORT` publishes a local HTTP server at `/x/<id>/...`. The `/v1` routes require the exposing node's token and return 404 to any other node.

| Route | Behavior |
| --- | --- |
| `POST /v1/exposures` | Takes `{ttl}` (30 to 900 seconds) and returns `{id, path, expires}`; `id` has 256 random bits |
| `GET /v1/exposures/<id>/requests?wait=` | Long-polls up to 25 seconds for waiting browser requests `{rid, method, path, headers, body}` (body in base64) |
| `POST /v1/exposures/<id>/responses/<rid>` | Answers one request with `{status, headers: [[name, value]], body}` |
| `DELETE /v1/exposures/<id>` | Tears down the exposure; any waiting requests receive 404 |
| `ANY /x/<id>/<path>` | Public endpoint; holds the request up to 25 seconds for the node's answer (504 on timeout), or returns 404 once deleted, expired, or unpolled for 60 seconds |

Bodies are capped at 1 MiB each way and stay only in the `Relay` Durable Object's memory during the round trip. Only a small allowlist of request headers (`Content-Type`, `Cookie`, `Accept`) reaches the node, and only a small allowlist of response headers returns to the browser. Path-absolute `Location` headers and cookie `Path` attributes are rewritten under `/x/<id>`. Because the page is served from the relay's own origin, expose only servers you trust.

## Develop and test

```sh
npm ci
npx tsc --noEmit
npx vitest run                     # runs inside workerd; nothing reaches Cloudflare
npx wrangler dev --local --var RELAY_ADMIN_TOKEN:<secret>
```

From the repository root, setting `ONE_CONV_TEST_RELAY_WORKER=1` also runs the Python relay tests against `wrangler dev --local`.

## Production gotchas

- Cloudflare returns HTTP 403 (error 1010) to Python's default `Python-urllib` user agent. `one-conv` and these scripts set a custom user agent, and any new client must do the same.
- Durable Object SQLite binds at most 100 parameters per statement in production, even though local `workerd` allows more. Keep batch queries under 100 parameters.
- `limits.cpu_ms` in `wrangler.jsonc` is raised because chunk uploads decompress and hash up to 16 MB; without it, large uploads fail.
- After `npx wrangler deploy`, Durable Object code can take about 5 minutes to roll out to every instance. A 404 right after deploy usually clears once rollout finishes.
