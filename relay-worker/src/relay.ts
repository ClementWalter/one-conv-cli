/**
 * The live relay as one SQLite-backed Durable Object: node tokens, published sessions, posts,
 * deliveries and attachment metadata, with the HTTP API of `one_conv/live/hub.py`.
 *
 * A message is a post kept once under (sending node, client-generated id) with a hash of its
 * payload, so a retry returns the first receipt and a different payload under the same id is a
 * conflict. A post becomes one delivery, which the receiving bridge acknowledges with an outcome
 * the sender reads back. Only token hashes are stored.
 *
 * One instance serializes every request, so a long-poll inbox waits on an in-memory promise
 * that a send to its node resolves, instead of polling storage. Attachment bodies live in R2:
 * an image may reach 10 MB and a Durable Object SQLite value is capped at 2 MB.
 *
 * A bridge can instead hold GET /v1/stream, a hibernatable WebSocket: each pending delivery is
 * pushed as a frame `{"messages": [delivery]}` (the /v1/inbox body with one delivery) when the
 * socket opens and when a send creates it, and acks still go through POST /v1/acks. The object
 * sleeps between frames: a socket is found again by its node tag, never through instance memory,
 * and the runtime answers the bridge's "ping" with "pong" without waking it.
 *
 * A message to `user` is for the person, not an agent: it is filed as a note with optional tags
 * that any of the person's nodes reads back in order through GET /v1/user, and no bridge is woken.
 *
 * A connected node (or the admin API) can invite a new machine: POST /v1/invites returns a
 * one-time code bound to a node name, kept only as a digest, that expires within a day.
 * POST /v1/join, unauthenticated, trades the code for that node's token exactly once, and the
 * token remembers the node that invited it. GET /v1/nodes lists every node with its last poll;
 * DELETE /v1/nodes/{node} revokes an offline node the caller invited, so a bootstrap node can
 * prune the machines it let in without the admin secret.
 *
 * A node can share one of its sessions with a guest through a link: see shares.ts.
 *
 * A node can expose a local HTTP server at /x/<id>/..., carried over its own long-poll, bodies
 * held in memory only: see exposures.ts.
 *
 * The board keeps notes on shared topics under /v1/board, posted once and read by whoever pulls
 * them, never delivered to anyone: see board.ts.
 *
 * A post with mode `request` is for a node's bridge rather than a session: `to` is a node name,
 * the delivery reaches that node as `to: "bridge"`, and `text` is the request (`live teleport`
 * asks another machine what it lacks for a session, then to start it there). The bridge answers
 * with its final ack, which may carry a JSON `result` the sender reads back with `status`.
 */

import { DurableObject } from "cloudflare:workers";
import type { Env } from "./env";
import { HttpError, type Route, bearer, boundedBody, decodedPath, dispatch, errorResponse, json, path, pyFloat, query, randomHex, sha256, tokenUrlsafe, utf8 } from "./http";
import { pyLen, pyRepr, pyStr, truthy } from "./pyrepr";
import { BOARD_PREFIX, BOARD_SCHEMA, BOARD_TABLES, Board, type BoardFile, parseReads } from "./board";
import { GUEST, SHARE_SCHEMA, SHARE_TABLES, Shares } from "./shares";
import { EXPOSE_PREFIX, EXPOSE_SCHEMA, EXPOSE_TABLES, Exposures } from "./exposures";

export const NODE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const MESSAGE_ID = /^[0-9a-f]{32}$/;
const ATTACHMENT_ID = /^[0-9a-f]{32}$/;
// `held` and `queued` are provisional: the bridge keeps a when=idle message for a busy session
// (held), or a message for a session that is not running (queued), and reports a final outcome
// once it leaves; a held or queued delivery is not handed out again.
const OUTCOMES = ["accepted", "refused", "unconfirmed", "held", "queued"];
// request: for the receiving node's bridge itself, answered with a result on the ack.
const MODES = ["push", "fyi", "request"];
// The address a request delivery carries: the receiving node's bridge.
const BRIDGE = "bridge";
// A request's answer is small: a list of checks, or the address of a started session.
const RESULT_LIMIT = 65_536;
// now: delivered at once; idle: the receiving bridge holds it while the session is busy.
const WHEN = ["now", "idle"];
const REPLIES = ["expected", "none", "inline"];
export const ATTACHMENT_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
export const ATTACHMENT_LIMIT = 10_000_000;
const ATTACHMENTS_PER_MESSAGE = 4;
export const MAX_TEXT = 200_000;
// A JSON-escaped text can take up to six bytes per character, plus the envelope fields.
export const MAX_BODY = MAX_TEXT * 6 + 4096;
export const MAX_WAIT = 30;
// A node that has not published or polled for this long is listed as offline.
export const LEASE_SECONDS = 60;
const PRODUCTS = ["cursor-cli", "cursor-ide"];
const INBOX_LIMIT = 50;
// The address of the person every node works for; no session can publish it.
export const USER = "user";
export const TAG = /^[a-z0-9][a-z0-9-]{0,31}$/;
const TAGS_PER_NOTE = 8;
const NAME_LIMIT = 200;
export const NOTES_LIMIT = 200;
// Keepalive text frames the runtime answers itself, so a ping never wakes a hibernated object.
export const PING = "ping";
export const PONG = "pong";
// Close code for a socket whose token was revoked or replaced: the bridge reads it as a 401.
export const REVOKED = 4401;
// An invite is short-lived: long enough to walk to the other machine, never a standing credential.
export const INVITE_TTL = 15 * 60;
const INVITE_TTL_MIN = 60;
const INVITE_TTL_MAX = 24 * 3600;
// Used and expired invites are kept this long for the operator to see, then pruned.
const INVITE_KEEP = 7 * 24 * 3600;
const MAX_CODE = 256;
const JOIN_BODY = 4096;

const SCHEMA = `
CREATE TABLE IF NOT EXISTS tokens (node TEXT PRIMARY KEY, hash TEXT NOT NULL UNIQUE, created REAL NOT NULL, inviter TEXT);
CREATE TABLE IF NOT EXISTS nodes (node TEXT PRIMARY KEY, seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (node TEXT NOT NULL, address TEXT NOT NULL, name TEXT, title TEXT, cwd TEXT,
    status TEXT, updated REAL NOT NULL, product TEXT NOT NULL DEFAULT '', PRIMARY KEY (node, address));
CREATE INDEX IF NOT EXISTS session_names ON sessions (name);
CREATE TABLE IF NOT EXISTS posts (seq INTEGER PRIMARY KEY AUTOINCREMENT, from_node TEXT NOT NULL, id TEXT NOT NULL,
    digest TEXT NOT NULL, target TEXT NOT NULL, sender TEXT NOT NULL, reply TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'push', text TEXT NOT NULL, created REAL NOT NULL, attachments TEXT,
    timing TEXT NOT NULL DEFAULT 'now', UNIQUE (from_node, id));
CREATE TABLE IF NOT EXISTS deliveries (delivery TEXT PRIMARY KEY, post INTEGER NOT NULL REFERENCES posts (seq),
    to_node TEXT NOT NULL, to_address TEXT NOT NULL, taken REAL, outcome TEXT, outcome_at REAL, result TEXT,
    UNIQUE (post, to_node, to_address));
CREATE INDEX IF NOT EXISTS pending ON deliveries (to_node, outcome, post);
CREATE TABLE IF NOT EXISTS attachments (id TEXT PRIMARY KEY, node TEXT NOT NULL, media_type TEXT NOT NULL,
    size INTEGER NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS notes (seq INTEGER PRIMARY KEY AUTOINCREMENT, from_node TEXT NOT NULL, id TEXT NOT NULL,
    digest TEXT NOT NULL, sender TEXT NOT NULL, name TEXT NOT NULL, text TEXT NOT NULL, tags TEXT NOT NULL,
    created REAL NOT NULL, UNIQUE (from_node, id));
CREATE TABLE IF NOT EXISTS invites (hash TEXT PRIMARY KEY, node TEXT NOT NULL, inviter TEXT NOT NULL,
    takes_over INTEGER NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, used REAL);
`;
// The inviter of the invite redeemed when each token was minted: join spends the invite and
// stores the token within the same second.
export const BACKFILL_INVITERS =
  "UPDATE tokens SET inviter = (SELECT i.inviter FROM invites i WHERE i.node = tokens.node AND i.used IS NOT NULL AND abs(i.used - tokens.created) < 5 ORDER BY i.used DESC LIMIT 1) WHERE inviter IS NULL";
// The columns a delivery is handed out with, by /v1/inbox and /v1/stream alike. A guest's post
// has no sending node; its sender is guest:<share id>, whose share gives the label.
const PENDING =
  "SELECT d.delivery, p.id, d.to_address, p.from_node, p.sender, p.reply, p.mode, p.text, p.created, p.attachments, p.timing, s.label FROM deliveries d JOIN posts p ON p.seq = d.post LEFT JOIN shares s ON p.from_node = '' AND p.sender = 'guest:' || s.id";
const TABLES = ["tokens", "nodes", "sessions", "deliveries", "posts", "attachments", "notes", "invites", ...SHARE_TABLES, ...BOARD_TABLES, ...EXPOSE_TABLES];

type Row = Record<string, SqlStorageValue>;
type Body = Record<string, unknown>;
type Work = (node: string, body: Body, request: Request, params: Record<string, string>) => Promise<unknown> | unknown;

const now = () => Date.now() / 1000;

/** Bridge and publication must both be recent: a polling bridge cannot keep an old publication alive. */
export function online(seen: number, published: number, at: number): boolean {
  return at - seen >= 0 && at - seen <= LEASE_SECONDS && at - published >= 0 && at - published <= LEASE_SECONDS;
}

/** Split a remote session address NODE/harness:id. */
export function splitAddress(address: string): [string, string] {
  const slash = address.indexOf("/");
  const node = slash < 0 ? address : address.slice(0, slash);
  const local = slash < 0 ? "" : address.slice(slash + 1);
  if (slash < 0 || !NODE.test(node) || !local.includes(":") || local.includes("/")) {
    throw new HttpError(400, `a remote address is NODE/harness:id or @name, not ${pyRepr(address)}`);
  }
  return [node, local];
}

export class Relay extends DurableObject<Env> {
  private sql: SqlStorage;
  // Long-polling inboxes per node, woken when a delivery for that node is stored.
  private waiting = new Map<string, Set<() => void>>();
  private routes: Route<null>[];
  private shares: Shares;
  private board: Board;
  private exposures: Exposures;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.sql.exec(SCHEMA);
    this.sql.exec(SHARE_SCHEMA);
    this.shares = new Shares(ctx.storage, (node, delivery) => this.wake(node, delivery), env);
    this.sql.exec(BOARD_SCHEMA);
    this.board = new Board(ctx.storage, env, (node, sender) => this.published(node, sender));
    this.sql.exec(EXPOSE_SCHEMA);
    this.exposures = new Exposures(ctx.storage);
    // A relay stored before `when` existed gains the column, every old post being `now`.
    if (!this.sql.exec("PRAGMA table_info(posts)").toArray().some((column) => column.name === "timing")) {
      this.sql.exec("ALTER TABLE posts ADD COLUMN timing TEXT NOT NULL DEFAULT 'now'");
    }
    // A relay stored before requests existed gains the column for their answers.
    if (!this.sql.exec("PRAGMA table_info(deliveries)").toArray().some((column) => column.name === "result")) {
      this.sql.exec("ALTER TABLE deliveries ADD COLUMN result TEXT");
    }
    // A relay stored before inviters were kept learns them from the invites it still holds.
    if (!this.sql.exec("PRAGMA table_info(tokens)").toArray().some((column) => column.name === "inviter")) {
      this.sql.exec("ALTER TABLE tokens ADD COLUMN inviter TEXT");
      this.sql.exec(BACKFILL_INVITERS);
    }
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair(PING, PONG));
    const work = (handler: Work) => (request: Request, params: Record<string, string>) => this.handle(request, params, handler);
    this.routes = [
      { pattern: path("/v1/whoami"), methods: ["GET"], handle: work((node) => ({ node })) },
      { pattern: path("/v1/nodes"), methods: ["GET"], handle: work(() => ({ nodes: this.nodes() })) },
      { pattern: path("/v1/nodes/{node}"), methods: ["DELETE"], handle: work((node, _, __, params) => this.revokeInvited(node, params.node)) },
      {
        pattern: path("/v1/sessions"),
        methods: ["GET", "PUT"],
        handle: work((node, body, request) => (request.method === "PUT" ? { published: this.publish(node, body.sessions) } : { sessions: this.directory() })),
      },
      { pattern: path("/v1/messages"), methods: ["POST"], handle: work((node, body) => this.send(node, body)) },
      { pattern: path("/v1/messages/{msg_id}"), methods: ["GET"], handle: work((node, _, __, params) => this.status(node, params.msg_id)) },
      { pattern: path("/v1/inbox"), methods: ["GET"], handle: work(async (node, _, request) => ({ messages: await this.inbox(node, waitParam(request)) })) },
      { pattern: path("/v1/stream"), methods: ["GET"], handle: (request) => this.stream(request) },
      { pattern: path("/v1/acks"), methods: ["POST"], handle: work((node, body) => this.ack(node, pyStr(body.delivery ?? null), pyStr(body.outcome ?? null), body.result ?? null)) },
      { pattern: path("/v1/attachments"), methods: ["POST"], handle: (request) => this.upload(request) },
      { pattern: path("/v1/attachments/{ident}"), methods: ["GET"], handle: (request, params) => this.download(request, params.ident) },
      { pattern: path("/v1/user"), methods: ["GET"], handle: work((_, __, request) => this.notes(new URL(request.url))) },
      { pattern: path("/v1/board"), methods: ["GET"], handle: work((_, __, request) => this.board.topics(parseReads(new URL(request.url).searchParams.getAll("read")))) },
      { pattern: path("/v1/board/search"), methods: ["GET"], handle: work((_, __, request) => this.board.search(new URL(request.url))) },
      {
        pattern: path("/v1/board/{topic}"),
        methods: ["GET", "POST"],
        handle: work((node, body, request, params) => (request.method === "POST" ? this.board.post(node, params.topic, body) : this.board.read(params.topic, new URL(request.url)))),
      },
      { pattern: path("/v1/board/{topic}/files"), methods: ["POST"], handle: (request, params) => this.raw(request, async (node) => json(await this.board.uploadRequest(node, params.topic, request))) },
      { pattern: path("/v1/board/{topic}/files/{ident}"), methods: ["GET"], handle: (request, params) => this.raw(request, () => this.board.fileResponse(params.topic, params.ident)) },
      { pattern: path("/v1/board/{topic}/posts/{ident}"), methods: ["DELETE"], handle: work((node, _, __, params) => this.board.delete(node, params.topic, params.ident)) },
      { pattern: path("/v1/invites"), methods: ["POST"], handle: work((node, body) => this.invite(node, body)) },
      { pattern: path("/v1/join"), methods: ["POST"], handle: (request) => this.join(request) },
      {
        pattern: path("/v1/shares"),
        methods: ["GET", "POST"],
        handle: work((node, body, request) => (request.method === "POST" ? this.shares.create(node, body) : this.shares.list(node))),
      },
      { pattern: path("/v1/shares/{share}"), methods: ["DELETE"], handle: work((node, _, __, params) => this.shares.revoke(node, params.share)) },
      { pattern: path("/v1/shares/{share}/messages"), methods: ["GET", "POST"], handle: (request, params) => this.shares.guest(request, params.share) },
      { pattern: path("/v1/shares/{share}/transcript"), methods: ["GET"], handle: (request, params) => this.shares.transcriptRoute(request, params.share, false) },
      { pattern: path("/v1/shares/{share}/transcript/search"), methods: ["GET"], handle: (request, params) => this.shares.transcriptRoute(request, params.share, true) },
      { pattern: path("/s/{share}/mcp"), methods: ["POST"], handle: (request, params) => this.shares.mcp(request, params.share) },
      { pattern: path("/v1/exposures"), methods: ["POST"], handle: work((node, body) => this.exposures.create(node, body)) },
      { pattern: path("/v1/exposures/{id}"), methods: ["DELETE"], handle: work((node, _, __, params) => this.exposures.remove(node, params.id)) },
      { pattern: path("/v1/exposures/{id}/requests"), methods: ["GET"], handle: work((node, _, request, params) => this.exposures.poll(node, params.id, new URL(request.url))) },
      {
        pattern: path("/v1/exposures/{id}/responses/{rid}"),
        methods: ["POST"],
        handle: (request, params) => this.raw(request, (node) => this.exposures.respond(node, params.id, params.rid, request)),
      },
    ];
  }

  fetch(request: Request): Promise<Response> {
    // An exposed page takes any path and method under its prefix; see exposures.ts.
    if (new URL(request.url).pathname.startsWith(EXPOSE_PREFIX)) return this.exposures.serve(request);
    return dispatch(this.routes, request, decodedPath(new URL(request.url)), null);
  }

  // --- tokens: minted through the admin API, never by a node --------------------------------------

  async addToken(node: string): Promise<{ token?: string; error?: string }> {
    if (!NODE.test(node)) return { error: `node names are lowercase letters, digits and dashes: ${pyRepr(node)}` };
    const token = tokenUrlsafe();
    this.sql.exec("INSERT OR REPLACE INTO tokens (node, hash, created, inviter) VALUES (?, ?, ?, NULL)", node, await sha256(token), now());
    // A socket opened with the replaced token must not outlive it.
    this.closeStreams(node, "this node's token was replaced");
    return { token };
  }

  /**
   * A one-time code that POST /v1/join trades for NODE's token; `by` is the inviting node ("" for
   * the admin API). A node that already has a token is refused unless `replace`, so an invite
   * never silently takes over a running machine's identity.
   */
  async invite(by: string, body: Body): Promise<{ node: string; code: string; expires: number }> {
    const { node } = body;
    const ttl = "ttl" in body ? body.ttl : INVITE_TTL;
    const replace = "replace" in body ? body.replace : false;
    if (typeof node !== "string" || !NODE.test(node)) throw new HttpError(400, `node names are lowercase letters, digits and dashes: ${pyRepr(node ?? null)}`);
    if (typeof ttl !== "number" || !Number.isInteger(ttl) || ttl < INVITE_TTL_MIN || ttl > INVITE_TTL_MAX) {
      throw new HttpError(400, `ttl is a whole number of seconds from ${INVITE_TTL_MIN} to ${INVITE_TTL_MAX}`);
    }
    if (typeof replace !== "boolean") throw new HttpError(400, "replace is true or false");
    const code = tokenUrlsafe();
    const digest = await sha256(code);
    const at = now();
    this.ctx.storage.transactionSync(() => {
      if (!replace && this.sql.exec("SELECT 1 FROM tokens WHERE node = ?", node).toArray().length) {
        throw new HttpError(409, `node ${node} already has a token; invite with replace to take it over`);
      }
      this.sql.exec("DELETE FROM invites WHERE expires < ?", at - INVITE_KEEP);
      this.sql.exec("INSERT INTO invites VALUES (?, ?, ?, ?, ?, ?, NULL)", digest, node, by, replace ? 1 : 0, at, at + ttl);
    });
    return { node, code, expires: at + ttl };
  }

  /** `invite` for the admin API, whose errors cross the RPC boundary as values. */
  async adminInvite(body: Body): Promise<{ invite?: { node: string; code: string; expires: number }; status?: number; error?: string }> {
    try {
      return { invite: await this.invite("", body) };
    } catch (error) {
      if (error instanceof HttpError) return { status: error.status, error: error.message };
      throw error;
    }
  }

  /** NODE's new token for an unused, unexpired invite code; the code is spent in the same transaction. */
  private async join(request: Request): Promise<Response> {
    try {
      // No token: the invite code in the body is the credential.
      let parsed: unknown;
      try {
        parsed = JSON.parse(utf8(await boundedBody(request, JOIN_BODY, new HttpError(413, "request too large"))) || "{}");
      } catch (error) {
        if (error instanceof HttpError) throw error;
        throw new HttpError(400, "invalid JSON");
      }
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) throw new HttpError(400, "the request body must be a JSON object");
      const { code } = parsed as Body;
      if (typeof code !== "string" || !code || code.length > MAX_CODE) throw new HttpError(400, "code is the invite code `one-conv live invite` printed");
      const digest = await sha256(code);
      const token = tokenUrlsafe();
      const tokenHash = await sha256(token);
      const node = this.ctx.storage.transactionSync(() => {
        const row = this.sql.exec("SELECT node, inviter, takes_over, expires, used FROM invites WHERE hash = ?", digest).toArray()[0];
        if (!row) throw new HttpError(404, "unknown invite code");
        if (row.used !== null) throw new HttpError(410, "this invite was already used; ask for a new one with `one-conv live invite`");
        if ((row.expires as number) < now()) throw new HttpError(410, "this invite expired; ask for a new one with `one-conv live invite`");
        const invited = row.node as string;
        if (!row.takes_over && this.sql.exec("SELECT 1 FROM tokens WHERE node = ?", invited).toArray().length) {
          throw new HttpError(409, `node ${invited} got a token after this invite was made; ask for one with --replace`);
        }
        this.sql.exec("UPDATE invites SET used = ? WHERE hash = ?", now(), digest);
        this.sql.exec("INSERT OR REPLACE INTO tokens (node, hash, created, inviter) VALUES (?, ?, ?, ?)", invited, tokenHash, now(), row.inviter);
        return invited;
      });
      // A socket opened with a replaced token must not outlive it.
      this.closeStreams(node, "this node's token was replaced");
      return json({ node, token });
    } catch (error) {
      if (error instanceof HttpError) return errorResponse(error.status, error.message);
      throw error;
    }
  }

  revoke(node: string): boolean {
    const removed = this.ctx.storage.transactionSync(() => {
      const removed = this.sql.exec("DELETE FROM tokens WHERE node = ?", node).rowsWritten;
      this.sql.exec("DELETE FROM sessions WHERE node = ?", node);
      this.sql.exec("DELETE FROM nodes WHERE node = ?", node);
      this.sql.exec("DELETE FROM exposures WHERE node = ?", node);
      return removed > 0;
    });
    this.closeStreams(node, "unknown or revoked token");
    return removed;
  }

  /** Every node holding a token: who invited it ("" for the admin API), its last poll and its published sessions. */
  nodes(): Body[] {
    const at = now();
    return this.sql
      .exec(
        "SELECT t.node, t.created, t.inviter, n.seen, (SELECT count(*) FROM sessions s WHERE s.node = t.node) AS sessions FROM tokens t LEFT JOIN nodes n ON n.node = t.node ORDER BY t.node",
      )
      .toArray()
      .map((row) => ({
        node: row.node,
        created: row.created,
        inviter: row.inviter,
        seen: row.seen,
        sessions: row.sessions,
        online: row.seen !== null && at - (row.seen as number) >= 0 && at - (row.seen as number) <= LEASE_SECONDS,
      }));
  }

  /** Revoke NODE for the node that invited it, once NODE's bridge has stopped polling. */
  revokeInvited(by: string, node: string): { revoked: string } {
    this.ctx.storage.transactionSync(() => {
      const row = this.sql.exec("SELECT t.inviter, n.seen FROM tokens t LEFT JOIN nodes n ON n.node = t.node WHERE t.node = ?", node).toArray()[0];
      if (!row) throw new HttpError(404, `no token for node ${node}`);
      if (node === by || row.inviter !== by) throw new HttpError(403, `only the node that invited ${node} can revoke it`);
      // A bootstrap node never polls, so only its invitees show it is in use.
      if (this.sql.exec("SELECT 1 FROM tokens WHERE inviter = ?", node).toArray().length) {
        throw new HttpError(409, `node ${node} invited nodes that still hold tokens; prune those first`);
      }
      const seen = row.seen as number | null;
      // A bridge holding /v1/stream is connected even between polls.
      const polling = seen !== null && now() - seen >= 0 && now() - seen <= LEASE_SECONDS;
      if (polling || this.ctx.getWebSockets(node).length) throw new HttpError(409, `node ${node} is online; stop its bridge first`);
      this.sql.exec("DELETE FROM tokens WHERE node = ?", node);
      this.sql.exec("DELETE FROM sessions WHERE node = ?", node);
      this.sql.exec("DELETE FROM nodes WHERE node = ?", node);
      this.sql.exec("DELETE FROM exposures WHERE node = ?", node);
    });
    this.closeStreams(node, "unknown or revoked token");
    return { revoked: node };
  }

  private closeStreams(node: string, reason: string): void {
    for (const socket of this.ctx.getWebSockets(node)) {
      try {
        socket.close(REVOKED, reason);
      } catch {
        // Already closing: nothing more reaches it.
      }
    }
  }

  tokens(): { node: string; created: number }[] {
    return this.sql.exec("SELECT node, created FROM tokens ORDER BY node").toArray() as { node: string; created: number }[];
  }

  /** The node a bearer token belongs to; the request's identity comes only from here. */
  async nodeFor(token: string | null): Promise<string | null> {
    if (!token) return null;
    const row = this.sql.exec("SELECT node FROM tokens WHERE hash = ?", await sha256(token)).toArray()[0];
    return row ? (row.node as string) : null;
  }

  /** Empties every table and attachment; only reachable when the deployment enables resets (tests). */
  async reset(): Promise<void> {
    for (const table of TABLES) this.sql.exec(`DELETE FROM ${table}`);
    this.exposures.reset();
    this.sql.exec("DELETE FROM sqlite_sequence WHERE name IN ('posts', 'notes', 'share_messages', 'board_posts')");
    for (const prefix of ["attachments/", BOARD_PREFIX]) {
      for (;;) {
        const listed = await this.env.ARCHIVE.list({ prefix });
        if (!listed.objects.length) break;
        await this.env.ARCHIVE.delete(listed.objects.map((object) => object.key));
      }
    }
  }

  // --- board over RPC: the remote MCP posts as claude-app, the admin API deletes any post ----------

  boardTopics(reads: Record<string, number> = {}): Body {
    return this.board.topics(new Map(Object.entries(reads)));
  }

  /** A caller over RPC passes the URL as text, since a URL object does not cross that boundary. */
  boardRead(topic: string, url: string): Body {
    return this.board.read(topic, new URL(url));
  }

  boardSearch(url: string): Body {
    return this.board.search(new URL(url));
  }

  boardUpload(node: string, topic: string, name: string, mediaType: string, body: Uint8Array): Promise<BoardFile> {
    return this.board.upload(node, topic, name, mediaType, body);
  }

  boardPost(node: string, topic: string, body: Body): Promise<Body> {
    return this.board.post(node, topic, body);
  }

  /** An admin delete, whose errors cross the RPC boundary as values. */
  adminBoardDelete(topic: string, ident: string): { deleted?: { id: string; topic: string; deleted: boolean }; status?: number; error?: string } {
    try {
      return { deleted: this.board.delete("", topic, ident, true) };
    } catch (error) {
      if (error instanceof HttpError) return { status: error.status, error: error.message };
      throw error;
    }
  }

  // --- HTTP ---------------------------------------------------------------------------------------

  private async authenticated(request: Request): Promise<string> {
    const token = bearer(request);
    if (token === null) {
      throw new HttpError(401, request.headers.has("authorization") ? "a bearer authorization header is required" : "exactly one bearer authorization header is required");
    }
    const node = await this.nodeFor(token);
    if (node === null) throw new HttpError(401, "unknown or revoked token");
    return node;
  }

  private async handle(request: Request, params: Record<string, string>, work: Work): Promise<Response> {
    try {
      const node = await this.authenticated(request);
      let body: Body = {};
      if (request.method === "POST" || request.method === "PUT") {
        const raw = await boundedBody(request, MAX_BODY, new HttpError(413, "request too large"));
        let parsed: unknown;
        try {
          parsed = raw.length ? JSON.parse(utf8(raw)) : {};
        } catch {
          return errorResponse(400, "invalid JSON");
        }
        if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) throw new HttpError(400, "the request body must be a JSON object");
        body = parsed as Body;
      }
      return json(await work(node, body, request, params));
    } catch (error) {
      if (error instanceof HttpError) return errorResponse(error.status, error.message);
      throw error;
    }
  }

  /** A route whose body or answer is not JSON: authenticated like the rest, its errors still JSON. */
  private async raw(request: Request, work: (node: string) => Promise<Response>): Promise<Response> {
    try {
      return await work(await this.authenticated(request));
    } catch (error) {
      if (error instanceof HttpError) return errorResponse(error.status, error.message);
      throw error;
    }
  }

  private async upload(request: Request): Promise<Response> {
    try {
      const node = await this.authenticated(request);
      // An image is sent as itself, not inside JSON, so its limit is the image limit.
      const body = await boundedBody(request, ATTACHMENT_LIMIT, new HttpError(413, "request too large"));
      const mediaType = (request.headers.get("content-type") ?? "").split(";")[0].trim();
      return json(await this.storeAttachment(node, mediaType, body));
    } catch (error) {
      if (error instanceof HttpError) return errorResponse(error.status, error.message);
      throw error;
    }
  }

  private async download(request: Request, ident: string): Promise<Response> {
    try {
      await this.authenticated(request);
      if (!ATTACHMENT_ID.test(ident)) throw new HttpError(400, "an attachment id is 32 lowercase hex characters");
      const row = this.sql.exec("SELECT media_type FROM attachments WHERE id = ?", ident).toArray()[0];
      const object = row ? await this.env.ARCHIVE.get(`attachments/${ident}`) : null;
      if (!row || !object) throw new HttpError(404, "no such attachment");
      return new Response(object.body, { headers: { "content-type": row.media_type as string } });
    } catch (error) {
      if (error instanceof HttpError) return errorResponse(error.status, error.message);
      throw error;
    }
  }

  // --- stream: hibernatable WebSockets tagged with their node --------------------------------------

  private async stream(request: Request): Promise<Response> {
    try {
      const node = await this.authenticated(request);
      if ((request.headers.get("upgrade") ?? "").toLowerCase() !== "websocket") throw new HttpError(426, "GET /v1/stream is a WebSocket upgrade");
      const [client, server] = Object.values(new WebSocketPair());
      // The tag is how a send finds this socket again after the object hibernated.
      this.ctx.acceptWebSocket(server, [node]);
      server.serializeAttachment({ node });
      this.seen(node);
      // Every delivery still without an outcome, so nothing sent while the bridge was away is lost.
      const rows = this.sql
        .exec(`${PENDING} WHERE d.to_node = ? AND d.outcome IS NULL ORDER BY d.post, d.rowid`, node)
        .toArray();
      this.push([server], rows);
      return new Response(null, { status: 101, webSocket: client });
    } catch (error) {
      if (error instanceof HttpError) return errorResponse(error.status, error.message);
      throw error;
    }
  }

  /** Hand deliveries to open sockets, one frame each: a frame stays far below the message size limit. */
  private push(sockets: WebSocket[], rows: Row[]): void {
    if (!sockets.length || !rows.length) return;
    const taken = now();
    for (const row of rows) {
      this.sql.exec("UPDATE deliveries SET taken = ? WHERE delivery = ?", taken, row.delivery);
      const frame = JSON.stringify({ messages: [handed(row)] });
      for (const socket of sockets) {
        try {
          socket.send(frame);
        } catch {
          // A socket closing under us: its bridge gets the delivery again when it reconnects.
        }
      }
    }
  }

  webSocketMessage(socket: WebSocket, message: string | ArrayBuffer): void {
    // The runtime answers PING itself; this covers a ping that reaches the object anyway.
    if (message === PING) socket.send(PONG);
  }

  webSocketClose(socket: WebSocket, code: number, reason: string): void {
    try {
      socket.close(code === 1005 || code === 1006 ? 1000 : code, reason);
    } catch {
      // The runtime already completed the closing handshake.
    }
  }

  // --- relay operations ---------------------------------------------------------------------------

  private seen(node: string): void {
    this.sql.exec("INSERT OR REPLACE INTO nodes VALUES (?, ?)", node, now());
  }

  /** Replace this node's published sessions and renew its lease; a name already taken is refused. */
  publish(node: string, sessions: unknown): number {
    if (!Array.isArray(sessions)) throw new HttpError(400, "sessions must be a list");
    const rows: SqlStorageValue[][] = [];
    const names = new Set<string>();
    const addresses = new Set<string>();
    for (const item of sessions as unknown[]) {
      const entry = item as Body;
      if (typeof item !== "object" || item === null || Array.isArray(item) || typeof entry.address !== "string" || entry.address.includes("/")) {
        throw new HttpError(400, "each session needs a local address like claude:<id>");
      }
      if (addresses.has(entry.address)) throw new HttpError(400, `${entry.address} is listed twice`);
      addresses.add(entry.address);
      const name = entry.name ?? null;
      if (name !== null && (typeof name !== "string" || !NODE.test(name))) throw new HttpError(400, `a name is lowercase letters, digits and dashes: ${pyRepr(name)}`);
      if (name !== null) {
        if (names.has(name as string)) throw new HttpError(409, `@${name} is given to two sessions`);
        names.add(name as string);
      }
      const product = truthy(entry.product) ? entry.product : "";
      if (product && !PRODUCTS.includes(product as string)) throw new HttpError(400, `product is one of ${PRODUCTS.join(", ")}, or absent`);
      const text = (value: unknown) => (truthy(value) ? pyStr(value) : "");
      rows.push([node, entry.address, name as string | null, text(entry.title), text(entry.cwd), text(entry.status), now(), pyStr(product)]);
    }
    return this.ctx.storage.transactionSync(() => {
      for (const name of names) {
        if (this.sql.exec("SELECT 1 FROM sessions WHERE name = ? AND node != ?", name, node).toArray().length) {
          throw new HttpError(409, `@${name} is already used on another node`);
        }
      }
      this.sql.exec("DELETE FROM sessions WHERE node = ?", node);
      for (const row of rows) {
        this.sql.exec("INSERT INTO sessions (node, address, name, title, cwd, status, updated, product) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ...row);
      }
      this.seen(node);
      return rows.length;
    });
  }

  /** Every published session, with independent bridge and publication timestamps. */
  directory(): Body[] {
    const at = now();
    const seen = new Map(this.sql.exec("SELECT node, seen FROM nodes").toArray().map((row) => [row.node as string, row.seen as number]));
    return this.sql
      .exec("SELECT node, address, name, title, cwd, status, updated, product FROM sessions ORDER BY node, address")
      .toArray()
      .map((row) => ({
        address: `${row.node}/${row.address}`,
        node: row.node,
        local: row.address,
        name: row.name,
        title: row.title,
        cwd: row.cwd,
        status: row.status,
        product: row.product,
        seen: seen.get(row.node as string) ?? null,
        published_at: row.updated,
        online: online(seen.get(row.node as string) ?? 0, row.updated as number, at),
      }));
  }

  private published(node: string, address: string): boolean {
    return this.sql.exec("SELECT 1 FROM sessions WHERE node = ? AND address = ?", node, address).toArray().length > 0;
  }

  /**
   * Where a message goes: a published session by the @name it chose, or any session route on a
   * node that holds a token. An unpublished route (a session not running there) is left to that
   * node's bridge, which queues it for a session that can run again and refuses it otherwise.
   */
  private recipient(target: string): [string, string] {
    if (target.startsWith("@")) {
      const row = this.sql.exec("SELECT node, address FROM sessions WHERE name = ?", target.slice(1)).toArray()[0];
      if (!row) throw new HttpError(404, `no published session is named ${target}`);
      return [row.node as string, row.address as string];
    }
    const [node, address] = splitAddress(target);
    if (!this.published(node, address) && !this.sql.exec("SELECT 1 FROM tokens WHERE node = ?", node).toArray().length) {
      throw new HttpError(404, `${target} is not a published session and no node is called ${node}`);
    }
    return [node, address];
  }

  /** Where a request goes: the bridge of a node that holds a token on this relay. */
  private bridgeRecipient(target: string): [string, string] {
    if (!NODE.test(target)) throw new HttpError(400, `a request goes to a node name, not ${pyRepr(target)}`);
    if (!this.sql.exec("SELECT 1 FROM tokens WHERE node = ?", target).toArray().length) throw new HttpError(404, `no node is called ${target}`);
    return [target, BRIDGE];
  }

  private receipt(seq: number, id: string, duplicate: boolean): Body {
    const rows = this.sql.exec("SELECT delivery, to_node, to_address, outcome FROM deliveries WHERE post = ? ORDER BY rowid", seq).toArray();
    const timing = this.sql.exec("SELECT timing FROM posts WHERE seq = ?", seq).one().timing;
    // Echoing `when` tells the sender this relay carries it.
    return { id, duplicate, ...(timing === "idle" ? { when: timing } : {}), recipients: rows.map((row) => ({ to: `${row.to_node}/${row.to_address}`, delivery: row.delivery, status: row.outcome ?? "stored" })) };
  }

  /** Store a post and its delivery; a retry of the same post returns its first receipt. */
  async send(node: string, message: Body): Promise<Body> {
    const { id, from: sender, text } = message;
    if (typeof id !== "string" || !MESSAGE_ID.test(id)) throw new HttpError(400, "id must be 32 lowercase hex characters, chosen by the sender");
    const attached = truthy(message.attachments) ? message.attachments : [];
    if (!Array.isArray(attached) || attached.length > ATTACHMENTS_PER_MESSAGE || !attached.every((a) => typeof a === "string" && ATTACHMENT_ID.test(a))) {
      throw new HttpError(400, `attachments is a list of at most ${ATTACHMENTS_PER_MESSAGE} attachment ids`);
    }
    if (typeof text !== "string" || (!text && !attached.length) || (text.length > MAX_TEXT && pyLen(text) > MAX_TEXT)) {
      throw new HttpError(400, `text must be a string of at most ${MAX_TEXT} characters, non-empty unless an image is attached`);
    }
    const reply = "reply" in message ? message.reply : "expected";
    if (!REPLIES.includes(reply as string)) throw new HttpError(400, "reply must be expected, none or inline");
    // push wakes the receiver; fyi only files a notice for it to read when it chooses.
    const mode = "mode" in message ? message.mode : "push";
    if (!MODES.includes(mode as string)) throw new HttpError(400, `mode must be one of ${MODES.join(", ")}`);
    const timing = "when" in message ? message.when : "now";
    if (!WHEN.includes(timing as string)) throw new HttpError(400, `when must be one of ${WHEN.join(", ")}`);
    const target = message.to;
    if (typeof target !== "string" || !target) throw new HttpError(400, "to must be NODE/harness:id, @name or user");
    if (target === USER) return this.note(node, id, sender, text, message, attached.length > 0);
    if (target.startsWith(GUEST)) return this.shares.reply(node, id, sender, text, target, attached.length > 0);
    if (mode === "request" && attached.length) throw new HttpError(400, "a request carries text only");
    // `when` joins the digest only when idle, so a `now` post hashes as it always has.
    const digest = await sha256(JSON.stringify([target, sender ?? null, reply, mode, text, ...attached, ...(timing === "idle" ? ["when=idle"] : [])]));
    const result = this.ctx.storage.transactionSync(() => {
      const existing = this.sql.exec("SELECT seq, digest FROM posts WHERE from_node = ? AND id = ?", node, id).toArray()[0];
      if (existing) {
        if (existing.digest !== digest) throw new HttpError(409, "this id was already used for a different message; send it under a new id");
        return { receipt: this.receipt(existing.seq as number, id, true), wake: null };
      }
      const attachments = this.attachments(attached as string[]);
      // A sender is this node's own session or the person at its terminal, never another node's agent.
      if (typeof sender !== "string" || (!this.published(node, sender) && sender !== "user" && sender !== "unknown")) {
        throw new HttpError(403, "from must be a session this node published, or user/unknown");
      }
      const [toNode, toAddress] = mode === "request" ? this.bridgeRecipient(target) : this.recipient(target);
      const seq = this.sql
        .exec(
          "INSERT INTO posts (from_node, id, digest, target, sender, reply, mode, text, created, attachments, timing) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING seq",
          node,
          id,
          digest,
          target,
          sender,
          reply as string,
          mode as string,
          text,
          now(),
          attachments ? JSON.stringify(attachments) : null,
          timing as string,
        )
        .one().seq as number;
      const delivery = randomHex(16);
      this.sql.exec("INSERT INTO deliveries (delivery, post, to_node, to_address) VALUES (?, ?, ?, ?)", delivery, seq, toNode, toAddress);
      return { receipt: this.receipt(seq, id, false), wake: { node: toNode, delivery } };
    });
    if (result.wake) this.wake(result.wake.node, result.wake.delivery);
    return result.receipt;
  }

  /** File a message to the person; a retry of the same note returns its first receipt. */
  private async note(node: string, id: string, sender: unknown, text: string, message: Body, attached: boolean): Promise<Body> {
    if (attached) throw new HttpError(400, "a message to user carries text only");
    const tags = truthy(message.tags) ? message.tags : [];
    if (!Array.isArray(tags) || tags.length > TAGS_PER_NOTE || !tags.every((tag) => typeof tag === "string" && TAG.test(tag))) {
      throw new HttpError(400, `tags is a list of at most ${TAGS_PER_NOTE} lowercase words (letters, digits, dashes)`);
    }
    const name = truthy(message.name) ? message.name : "";
    if (typeof name !== "string" || name.length > NAME_LIMIT) throw new HttpError(400, `name is a string of at most ${NAME_LIMIT} characters`);
    const unique = [...new Set(tags as string[])];
    const digest = await sha256(JSON.stringify([USER, sender ?? null, name, text, ...unique]));
    return this.ctx.storage.transactionSync(() => {
      const existing = this.sql.exec("SELECT seq, digest FROM notes WHERE from_node = ? AND id = ?", node, id).toArray()[0];
      if (existing && existing.digest !== digest) throw new HttpError(409, "this id was already used for a different message; send it under a new id");
      if (!existing && (typeof sender !== "string" || (!this.published(node, sender) && sender !== "user" && sender !== "unknown"))) {
        throw new HttpError(403, "from must be a session this node published, or user/unknown");
      }
      if (!existing) {
        this.sql.exec(
          "INSERT INTO notes (from_node, id, digest, sender, name, text, tags, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
          node, id, digest, sender as string, name, text, JSON.stringify(unique), now(),
        );
      }
      return { id, duplicate: Boolean(existing), recipients: [{ to: USER, status: "stored" }] };
    });
  }

  /**
   * Notes after `after`, oldest first, at most `limit`; `tag` (repeatable) keeps notes carrying any of them.
   * `last` is the newest note's seq overall, so a reader's cursor can move past notes its filter skipped.
   * A caller over RPC passes the URL as text, since a URL object does not cross that boundary.
   */
  notes(target: URL | string): Body {
    const url = typeof target === "string" ? new URL(target) : target;
    const after = Math.max(0, Math.trunc(pyFloat(url.searchParams.get("after") ?? "0") ?? 0));
    const asked = Math.trunc(pyFloat(url.searchParams.get("limit") ?? String(NOTES_LIMIT)) ?? NOTES_LIMIT);
    const limit = Math.max(1, Math.min(asked, NOTES_LIMIT));
    const tags = url.searchParams.getAll("tag");
    if (!tags.every((tag) => TAG.test(tag))) throw new HttpError(400, "a tag is lowercase letters, digits and dashes");
    const filter = tags.length ? ` AND EXISTS (SELECT 1 FROM json_each(tags) WHERE value IN (${tags.map(() => "?").join(", ")}))` : "";
    const rows = this.sql
      .exec(`SELECT seq, id, from_node, sender, name, text, tags, created FROM notes WHERE seq > ?${filter} ORDER BY seq LIMIT ?`, after, ...tags, limit)
      .toArray();
    const last = (this.sql.exec("SELECT MAX(seq) AS last FROM notes").one().last as number | null) ?? 0;
    return {
      messages: rows.map((row) => ({
        seq: row.seq,
        id: row.id,
        from: `${row.from_node}/${row.sender}`,
        name: row.name,
        text: row.text,
        tags: parsedList(row.tags),
        created: row.created,
      })),
      last,
    };
  }

  /** The metadata of the attached images, in the order given; an unknown id refuses the message. */
  private attachments(ids: string[]): Body[] | null {
    if (!ids.length) return null;
    return ids.map((ident) => {
      const row = this.sql.exec("SELECT media_type, size FROM attachments WHERE id = ?", ident).toArray()[0];
      if (!row) throw new HttpError(400, `attachment ${ident} was not uploaded`);
      return { id: ident, media_type: row.media_type, size: row.size };
    });
  }

  /** Keep one uploaded image; its id goes into the message that carries it. */
  async storeAttachment(node: string, mediaType: string, body: Uint8Array): Promise<Body> {
    if (!ATTACHMENT_TYPES.includes(mediaType)) throw new HttpError(415, "attach a PNG, JPEG, GIF or WebP image");
    if (!body.length || body.length > ATTACHMENT_LIMIT) throw new HttpError(413, `an image is at most ${ATTACHMENT_LIMIT / 1_000_000} MB`);
    const ident = randomHex(16);
    // The body is durable before its id exists, so a listed attachment always has bytes.
    await this.env.ARCHIVE.put(`attachments/${ident}`, body, { httpMetadata: { contentType: mediaType } });
    this.sql.exec("INSERT INTO attachments VALUES (?, ?, ?, ?, ?)", ident, node, mediaType, body.length, now());
    return { id: ident, media_type: mediaType, size: body.length };
  }

  /** Wake the node's long-polls and push the new delivery to every stream it holds open, as /v1/inbox hands it to every poller. */
  private wake(node: string, delivery: string): void {
    for (const resolve of this.waiting.get(node) ?? []) resolve();
    this.push(this.ctx.getWebSockets(node), this.sql.exec(`${PENDING} WHERE d.delivery = ?`, delivery).toArray());
  }

  private pending(node: string): Row[] {
    this.seen(node);
    const rows = this.sql.exec(`${PENDING} WHERE d.to_node = ? AND d.outcome IS NULL ORDER BY d.post LIMIT ?`, node, INBOX_LIMIT).toArray();
    const taken = now();
    for (const row of rows) this.sql.exec("UPDATE deliveries SET taken = ? WHERE delivery = ?", taken, row.delivery);
    return rows;
  }

  /**
   * Deliveries for this node without an outcome yet, waiting up to `wait` seconds for one.
   *
   * A delivery stays here until acknowledged, so one handed out before a lost response is handed
   * out again; the bridge recognises it by its delivery id.
   */
  async inbox(node: string, wait: number): Promise<Body[]> {
    const deadline = Date.now() + Math.max(0, Math.min(Number.isNaN(wait) ? 0 : wait, MAX_WAIT)) * 1000;
    for (;;) {
      const rows = this.pending(node);
      const left = deadline - Date.now();
      if (rows.length || left <= 0) return rows.map(handed);
      await this.waitFor(node, left);
    }
  }

  private waitFor(node: string, ms: number): Promise<void> {
    return new Promise((resolve) => {
      const waiters = this.waiting.get(node) ?? new Set();
      this.waiting.set(node, waiters);
      const done = () => {
        clearTimeout(timer);
        waiters.delete(done);
        if (!waiters.size) this.waiting.delete(node);
        resolve();
      };
      const timer = setTimeout(done, ms);
      waiters.add(done);
    });
  }

  /**
   * Record the outcome of one of this node's deliveries; the first final outcome reported stands.
   * `held` or `queued` is recorded only on a delivery without an outcome, and a final outcome replaces it.
   * `result` is a JSON object answering a request, kept with the outcome it came with.
   */
  ack(node: string, delivery: string, outcome: string, result: unknown = null): Body {
    if (!OUTCOMES.includes(outcome)) throw new HttpError(400, `outcome must be one of ${OUTCOMES.join(", ")}`);
    let stored: string | null = null;
    if (result !== null) {
      if (typeof result !== "object" || Array.isArray(result)) throw new HttpError(400, "result is a JSON object");
      stored = JSON.stringify(result);
      if (pyLen(stored) > RESULT_LIMIT) throw new HttpError(413, `a result is at most ${RESULT_LIMIT} characters of JSON`);
    }
    const row = this.sql
      .exec("SELECT d.outcome, p.mode FROM deliveries d JOIN posts p ON p.seq = d.post WHERE d.delivery = ? AND d.to_node = ?", delivery, node)
      .toArray()[0];
    if (!row) throw new HttpError(404, "no such delivery for this node");
    if (stored !== null && row.mode !== "request") throw new HttpError(400, "only a request is answered with a result");
    this.sql.exec(
      "UPDATE deliveries SET outcome = ?, outcome_at = ?, result = COALESCE(?, result) WHERE delivery = ? AND (outcome IS NULL OR (outcome IN ('held', 'queued') AND ? NOT IN ('held', 'queued')))",
      outcome,
      now(),
      stored,
      delivery,
      outcome,
    );
    return { delivery, outcome: this.sql.exec("SELECT outcome FROM deliveries WHERE delivery = ?", delivery).one().outcome };
  }

  /** The outcome per recipient of a message this node sent; other nodes cannot read it. */
  status(node: string, id: string): Body {
    const post = this.sql.exec("SELECT seq FROM posts WHERE from_node = ? AND id = ?", node, id).toArray()[0];
    if (!post) throw new HttpError(404, "no such message from this node");
    const rows = this.sql.exec("SELECT delivery, to_node, to_address, outcome, outcome_at, result FROM deliveries WHERE post = ? ORDER BY rowid", post.seq).toArray();
    return {
      id,
      recipients: rows.map((row) => ({
        to: `${row.to_node}/${row.to_address}`,
        delivery: row.delivery,
        outcome: row.outcome ?? "stored",
        outcome_at: row.outcome_at,
        ...(row.result ? { result: JSON.parse(row.result as string) } : {}),
      })),
    };
  }
}

function waitParam(request: Request): number {
  return pyFloat(query(new URL(request.url), "wait") ?? "0") ?? 0;
}

function parsedList(text: SqlStorageValue): unknown[] {
  try {
    const rows = text ? JSON.parse(text as string) : [];
    return Array.isArray(rows) ? rows : [];
  } catch {
    return [];
  }
}

function handed(row: Row): Body {
  // A guest is named by its share alone: it has no node and no session of its own.
  const guest = row.from_node === "";
  return {
    delivery: row.delivery,
    id: row.id,
    to: row.to_address,
    from: guest ? row.sender : `${row.from_node}/${row.sender}`,
    reply: row.reply,
    mode: row.mode,
    text: row.text,
    created: row.created,
    ...(row.attachments ? { attachments: parsedList(row.attachments) } : {}),
    ...(row.timing === "idle" ? { when: row.timing } : {}),
    ...(guest ? { kind: "guest", label: row.label ?? "" } : {}),
  };
}
