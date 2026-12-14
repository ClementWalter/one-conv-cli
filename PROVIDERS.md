# Session-based cloud adapters

The experimental cloud path separates three responsibilities:

1. The authentication broker supplies an authorized HTTP session. Adapters never inspect browser stores or own user login.
2. `one_conv/providers/` contains private routes, response schemas, pagination, auth exchange, and normalization. `base.py` provides bounded GET transport and explicit authentication, rate-limit, unavailable, and schema-change errors.
3. `one_conv/cloud.py` consumes normalized records, preserves branches and source attribution, writes private atomic cache files, and records each sync outcome. Normal CLI search and reading consume these cached records without private API URLs.

## Coverage

| Product | Adapter | Current coverage | Live verification |
| --- | --- | --- | --- |
| ChatGPT | `chatgpt.py` | Paginated current conversation branch; separate legacy graph reader | Browser listing and two transcript responses verified; older-message pagination observed |
| Claude Chat | `anthropic.py` | Explicit organization, v2 conversation listing, and message tree | Four conversations listed; two real transcripts parsed |
| Codex cloud | `codex.py` | Current tasks and full returned turn graphs | Three tasks listed; two task graphs parsed |
| Cowork cloud | `cowork.py` | Remote sessions with paginated event snapshots | Zama task listed and its transcript pulled through the CLI on 2026-09-08 |
| Claude Code cloud | `cowork.py` (`ClaudeCodeProvider`) | `claude.ai/code` sessions (every code session not tagged `cowork-remote`) with paginated event snapshots | Verified 2026-12-11 on the Zama org: listing, session events, and `https://claude.ai/code/<id>` URL |

Codex reads the returned turn graph, including its active branch, for current tasks. Archived task discovery is not implemented because the browser's archived listing was empty. Claude Code cloud and Cowork access are not inferred from Claude Chat access. Provider capabilities remain distinct from account login, and `one-conv cloud providers` reports these limits. Cowork and Claude Code cloud use browser authentication; managed session-file authentication is not implemented for them.

Live evidence was collected on 2026-09-08 from authenticated Chrome requests through the supported browser connection. Response bodies were fed through the real adapters, and only synthetic regression fixtures enter Git. That pass verified network routes, actual response shapes, and normalization. It did not verify the separate Python cookie-to-bearer exchange, hosted login, session renewal, or operation with the browser closed. No credentials were copied.

The current ChatGPT UI uses `/backend-api/conversations/{id}` and earlier-page `/messages?before=...` requests. This exposes the selected branch rather than every regenerated alternative. `coverage` and `complete` are persisted explicitly. A seven-message conversation was complete, while three captured pages of a longer conversation totaled 115 messages and still indicated older history. Bounded reads report `partial` and never overwrite an existing complete cached snapshot. The legacy singular graph endpoint remains a separate compatibility path and was not live-verified in that browser pass.

The observed ChatGPT search UI uses a read-only POST to `/backend-api/global/search`. `global_search` matches that request and normalizes conversation hits while preserving source-status and partial-result metadata. The first captured page contained ten hits and a continuation cursor, and only that first-page contract is verified here. This POST is narrowly allowlisted in the transport. Legacy CLI search keeps its separate GET compatibility route, which was not live-verified in that pass.

Claude's observed listing is `chat_conversations_v2` returning `data` and `has_more`, rather than the earlier array response. The adapter normalizes its synthetic root UUID before the core traverses the active branch. Supported message content blocks are `text`, `thinking`, `tool_use`, `tool_result`, `image`, and `document`; any other block type fails the read and names the unknown type.

`cloud claude send` uses two of `one-conv`'s three provider writes, upload and completion. It POSTs to `/api/organizations/{org}/chat_conversations/{id}/completion` with `prompt`, `parent_message_uuid` (the chat's `current_leaf_message_uuid`, or the synthetic root for an empty chat), `timezone`, empty `attachments` and `files`, and `rendering_mode: messages`; no `Origin` header is required. The response uses server-sent events: `message_start` carries the reply `uuid` and its `parent_uuid` (the posted turn), `content_block_delta` carries `text_delta` pieces, followed by `message_delta`, `message_limit`, and `message_stop`. This was verified live on 2026-11-10 against a chat-capable organization; an organization whose capabilities lack `chat` (such as API-only individual orgs) returns 403. The transport allowlists only this route and never retries it because a retry could post twice.

`cloud cowork send` POSTs `{"events": [{"payload": {"type": "user", "uuid", "session_id", "parent_tool_use_id": null, "message": {"role": "user", "content"}}}]}` to `/v1/code/sessions/{id}/events` with the `ccr` headers, matching the web app's `sendUrl`. The response's `results[0].sequence_num` marks the posted event. The turn's reply consists of the `assistant` events after that sequence number up to the `result` event, whose `subtype` (for example `success`) is the stop reason. Because the events listing ignores `from_sequence_num`, polling pages the whole log and filters by sequence. Device attestation applies to tool-permission answers, not user messages. This was verified live on 2026-11-10 on a session created in a chat-capable organization via `POST /v1/code/sessions` with `environment_id`, `config`, a first user event, and the `cowork-remote` tag. This route is allowlisted and never retried.

For image attachments, a Claude chat turn uploads each image first as a multipart `file` field to `/api/{org}/upload`, which returns `file_uuid`, and passes those IDs in the completion's `files` list. A Cowork user event carries images inline in `content` as `[{"type": "image", "source": {"type": "base64", "media_type", "data"}}, ..., {"type": "text", "text"}]`, matching the web app's composer. Both paths were verified live on 2026-11-10 with a PNG that each receiver identified correctly. The upload route is allowlisted and never retried.

Codex's observed `/tasks/{id}/turns` endpoint returns `turn_mapping` and `current_turn_id`; task details alone omit historical turns.

## Session integration

`one-conv cloud sync PRODUCT` reads `ONE_CONV_SESSION_FILE` or `--session-file`. This is an internal broker integration seam, not the end-user onboarding flow. The private regular file must have mode 600 and contain `provider` (`openai` or `anthropic`), a `cookies` map, and an optional allowlisted `headers` map. Only `Authorization` and `ChatGPT-Account-ID` headers are accepted. Never commit these files, pass secrets in command arguments, or ask users to copy tokens. Claude requires an explicit `--organization`. OpenAI session validation exchanges the supplied sign-in cookie for an API bearer token before accessing Codex tasks.

Cloud login, a hosted session broker, hosted MCP, and tenant storage are separate work tracked in `CLOUD_PLAN.md`. The cache here belongs to one OS user and is not a multi-tenant database. No secrets are stored in the conversation cache, and no automatic local browser fallback is attempted.

For explicit development verification, `one-conv cloud PRODUCT pull --account SELECTOR` reuses browser authentication for ChatGPT, Claude Chat, and Codex cloud. It is mutually exclusive with `--session-file` and is not a hosted login implementation. The authenticated account identity is retained while checking history access, with no extra token exchange required. Live CLI pulls on 2026-09-08 retrieved two personal ChatGPT conversations and three personal Codex tasks, and a Claude personal browser login and conversation read succeeded. Claude CLI session acquisition uses the guarded browser cookie reader scoped to `claude.ai`, then validates organizations through `/api/organizations`. Selectors accept organization name, organization ID, or profile-qualified account ID. That live CLI attempt found no session accessible without Keychain interaction, so its HTTP ingestion was not yet live-verified in that pass. Missing access never becomes an empty successful sync. `cloud claude accounts --json` lists accessible selectors.

`cloud PRODUCT connect --browser chrome` explicitly authorizes a stable native helper for one browser. Normal discovery uses its noninteractive read mode. The helper is installed once, compiled with optimization, and ad hoc signed, so ordinary CLI source updates do not replace its binary or Keychain trust identity. Local installation requires developer tools for the first build, while distributed releases require a stable signing identity across updates. The helper never writes credentials into arguments, logs, or files.

The public command hierarchy is `cloud chatgpt|claude|codex|cowork|claude-code pull`. Stored data keeps the internal source IDs `claude-chat`, `codex-cloud`, `cowork-cloud`, and `claude-code-cloud`. The old `cloud sync PRODUCT` and top-level commands remain compatibility aliases.

Bounded sync refetches up to `--limit` conversations per invocation and is not a background incremental scheduler. A capped scan is marked `partial`. Absence from a partial or failed scan never deletes cached conversations. Cached search works offline under the `claude-chat`, `codex-cloud`, and `chatgpt` sources. Full graphs and content blocks are retained, while default text search follows the active branch when supplied. Session and cache keys include product and account to prevent collisions.

## Handling upstream changes

- Each adapter declares an evidence and version fingerprint. Keep route and payload fixes inside that provider with a redacted or synthetic regression fixture.
- Missing required identity, list, or message fields raise `SchemaChanged`. A changed payload is never treated as an empty account.
- Unknown content stays available in source blocks where supported, and parsers reject unsupported shapes they cannot represent safely.
- HTTP 401 and 403 are authorization failures. HTTP 429 respects `Retry-After`, including HTTP dates, and returns long delays to the caller instead of blocking indefinitely. GET retries and pagination are bounded. Redirects in the new transport never forward account credentials to other origins.
- Cache files are replaced atomically after parsing succeeds. Schema and network failures keep older cache files intact and record an error outcome. Status files record observations from a specific sync, not a guarantee that the session is still live.
- Test route requests, parsing, and normalization separately from cache and search. Integration fixtures exercise the full path from provider to cache to public CLI. Run a read-only list and detail canary on a known account before calling a private endpoint live, and never treat fixture tests as live-access evidence.

Existing ChatGPT commands share retry, listing, search, and conversation schema validation with the provider layer. Legacy asset download and compact transcript rendering remain in the compatibility CLI and are not part of the hosted adapter contract; they can migrate independently without changing the normalized API.

## Evidence

- **Codex.** Private routes and fixture come from the official [backend client](https://github.com/openai/codex/blob/74d3a5bf1046f004ee33a200ee497dc7593a5687/codex-rs/backend-client/src/client.rs) and [task detail fixture](https://github.com/openai/codex/blob/74d3a5bf1046f004ee33a200ee497dc7593a5687/codex-rs/backend-client/tests/fixtures/task_details_with_diff.json).
- **Claude Chat.** Routes come from public reverse-engineering notes rather than an official contract: [exporter route notes](https://github.com/glebmish/claude-exporter/blob/main/docs/claude-ai-api.md) and [export implementation](https://gist.github.com/jas-ho/f95abd89d4e007eac9ee821d7c2a3d0b).
- **Cowork.** Routes were observed on a populated Zama task at `/v1/code/sessions` filtered by `tags=cowork-remote`, session detail, and `/events`. The web client uses `cursor` and `next_cursor` pagination, distinct from its streaming resume cursor. Snapshots keep message content blocks and drop operational control events. Local Cowork sessions and hosted login are outside this adapter.
- **Claude Code cloud.** Sessions from `claude.ai/code` use the same `/v1/code/sessions` API and `ccr` headers. Listing without a `tags` filter returns every code session. Claude Code rows carry tags such as `config:agent-config-recorded`, `config:auto-create-pr:ready`, or no tags at all, while Remote Control rows carry `remote-control-sdk`. Because no single tag covers all of them, `ClaudeCodeProvider` keeps every row not tagged `cowork-remote` and refuses to read a Cowork session. Events and user-event POSTs use the Cowork routes unchanged. Each session's web URL is `https://claude.ai/code/<id>`. Verified 2026-12-11 on the Zama org.
