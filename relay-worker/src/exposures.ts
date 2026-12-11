/**
 * Exposures: a node publishes a local HTTP server at `/x/<id>/...` on the relay
 * (`one-conv live expose PORT`), carried as HTTP over long-poll, so a machine whose only way out
 * is outbound HTTPS (a cloud VM behind a proxy) can still serve a page to a phone.
 *
 * A browser request to `/x/<id>/<path>` is held in memory; the node that created the exposure
 * fetches it with GET /v1/exposures/<id>/requests (a long-poll on its own token), forwards it to
 * its localhost server and posts the answer to POST /v1/exposures/<id>/responses/<rid>, which
 * releases the held browser request.
 *
 * Request and response bodies only ever live in instance memory for that round trip: they are
 * never written to SQLite, R2, KV or a log, since an exposed page may carry a password. Storage
 * keeps only the exposure's metadata, under a digest of its id, so stored rows never reveal a
 * live URL. An exposure answers 404 once its owner deletes it, once it expires (at most
 * EXPOSE_TTL_MAX seconds after creation) and while its node has not polled for LEASE seconds, so
 * a dead node takes its page down within a minute.
 */

import { HttpError, boundedBody, json, pyFloat, query, randomHex, sha256, tokenUrlsafe, utf8 } from "./http";

export const EXPOSE_PREFIX = "/x/";
// 32 random bytes as unpadded base64url: 256 bits, whatever else the path holds.
export const EXPOSURE_ID = /^[A-Za-z0-9_-]{43}$/;
const PUBLIC_PATH = /^\/x\/(?<id>[^/]+)(?<rest>\/.*)?$/;
const REQUEST_ID = /^[0-9a-f]{32}$/;
export const EXPOSE_TTL_MAX = 15 * 60;
const EXPOSE_TTL_MIN = 30;
// One request or response body, before base64.
export const EXPOSE_BODY = 1024 * 1024;
// A response travels as JSON with its body in base64 (4/3 larger) next to its headers.
const ANSWER_BODY = Math.ceil(EXPOSE_BODY / 3) * 4 + 64 * 1024;
// How long a browser request waits for the node's answer, and a node's poll for a request.
export const EXPOSE_ANSWER_WAIT = 25;
const POLL_WAIT_MAX = 25;
// An exposure whose node has not polled for this long is down: its page answers 404.
export const EXPOSE_LEASE = 60;
const EXPOSURES_PER_NODE = 8;
// Browser requests held at once for one exposure; more are refused rather than queued.
const PENDING_PER_EXPOSURE = 32;
const HEADER_VALUE = 8192;
// What a browser request carries to the local server, and what its answer carries back.
const REQUEST_HEADERS = ["accept", "accept-language", "content-type", "cookie", "if-modified-since", "if-none-match", "user-agent"];
const RESPONSE_HEADERS = ["cache-control", "content-disposition", "content-language", "content-type", "etag", "last-modified", "location", "set-cookie"];
const SAFE_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"];

export const EXPOSE_SCHEMA = `
CREATE TABLE IF NOT EXISTS exposures (hash TEXT PRIMARY KEY, node TEXT NOT NULL, created REAL NOT NULL,
    expires REAL NOT NULL, seen REAL NOT NULL);
`;
export const EXPOSE_TABLES = ["exposures"];

type Body = Record<string, unknown>;

/** A browser request on its way to the node, and the answer it waits for. */
interface Held {
  rid: string;
  hash: string;
  request: Body;
  answer: (response: Response) => void;
}

const now = () => Date.now() / 1000;

/** Base64 of `bytes`, built in slices: spreading a megabyte into one call overflows the stack. */
export function toBase64(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

function fromBase64(text: string): Uint8Array {
  if (text.length % 4 || !/^[A-Za-z0-9+/]*={0,2}$/.test(text)) throw new HttpError(400, "body is base64");
  return Uint8Array.from(atob(text), (char) => char.charCodeAt(0));
}

/** A Set-Cookie value scoped to the exposure: its Path moves under `/x/<id>` and any Domain is dropped. */
export function scopedCookie(value: string, prefix: string): string {
  const parts = value.split(";").map((part) => part.trim());
  const kept = parts.filter((part, i) => i === 0 || !/^(path|domain)\s*=/i.test(part));
  const path = parts.slice(1).find((part) => /^path\s*=/i.test(part));
  const given = path ? path.slice(path.indexOf("=") + 1).trim() : "/";
  return [...kept, `Path=${prefix}${given.startsWith("/") ? given : `/${given}`}`].join("; ");
}

/** A Location the browser follows within the exposure: a path-absolute target moves under `/x/<id>`. */
export function scopedLocation(value: string, prefix: string): string {
  return value.startsWith("/") && !value.startsWith("//") ? prefix + value : value;
}

export class Exposures {
  // Browser requests not yet handed to their node, per exposure digest.
  private queued = new Map<string, Held[]>();
  // Requests handed out (or queued), by request id, until answered or timed out.
  private held = new Map<string, Held>();
  // Node polls waiting for a request, per exposure digest.
  private polls = new Map<string, Set<() => void>>();

  constructor(private readonly storage: DurableObjectStorage) {}

  private get sql(): SqlStorage {
    return this.storage.sql;
  }

  /** POST /v1/exposures: a new exposure for `node`, live for `ttl` seconds at most. */
  async create(node: string, body: Body): Promise<Body> {
    const at = now();
    this.sql.exec("DELETE FROM exposures WHERE expires <= ? OR seen <= ?", at, at - EXPOSE_LEASE);
    const raw = body.ttl ?? EXPOSE_TTL_MAX;
    if (typeof raw !== "number" || !Number.isFinite(raw)) throw new HttpError(400, "ttl is a number of seconds");
    const ttl = Math.min(EXPOSE_TTL_MAX, Math.max(EXPOSE_TTL_MIN, raw));
    const count = this.sql.exec("SELECT count(*) AS n FROM exposures WHERE node = ?", node).one().n as number;
    if (count >= EXPOSURES_PER_NODE) throw new HttpError(429, `a node holds at most ${EXPOSURES_PER_NODE} exposures; stop one first`);
    const id = tokenUrlsafe();
    // `seen` starts now: the node gets one lease to make its first poll.
    this.sql.exec("INSERT INTO exposures (hash, node, created, expires, seen) VALUES (?, ?, ?, ?, ?)", await sha256(id), node, at, at + ttl, at);
    return { id, path: `${EXPOSE_PREFIX}${id}/`, expires: at + ttl };
  }

  /** The digest of a live exposure `id`, or null; with `node`, only when that node made it. */
  private async live(id: string, node?: string): Promise<string | null> {
    if (!EXPOSURE_ID.test(id)) return null;
    const hash = await sha256(id);
    const row = this.sql.exec("SELECT node, expires, seen FROM exposures WHERE hash = ?", hash).toArray()[0];
    const at = now();
    if (!row || (row.expires as number) <= at || at - (row.seen as number) > EXPOSE_LEASE) return null;
    if (node !== undefined && row.node !== node) return null;
    return hash;
  }

  private async owned(node: string, id: string): Promise<string> {
    const hash = await this.live(id, node);
    // Another node's exposure looks exactly like a missing one.
    if (hash === null) throw new HttpError(404, "no such exposure for this node");
    return hash;
  }

  /** DELETE /v1/exposures/<id>: the page goes down at once and every held request gets a 404. */
  async remove(node: string, id: string): Promise<Body> {
    const hash = EXPOSURE_ID.test(id) ? await sha256(id) : "";
    const removed = this.sql.exec("DELETE FROM exposures WHERE hash = ? AND node = ?", hash, node).rowsWritten;
    if (!removed) throw new HttpError(404, "no such exposure for this node");
    for (const held of [...this.held.values()].filter((held) => held.hash === hash)) this.finish(held, notFound());
    this.queued.delete(hash);
    for (const wake of this.polls.get(hash) ?? []) wake();
    return { removed: true };
  }

  /** GET /v1/exposures/<id>/requests?wait=: the browser requests waiting for this node, after up to `wait` seconds. */
  async poll(node: string, id: string, url: URL): Promise<Body> {
    const wait = Math.max(0, Math.min(pyFloat(query(url, "wait") ?? "0") ?? 0, POLL_WAIT_MAX));
    const deadline = Date.now() + (Number.isNaN(wait) ? 0 : wait) * 1000;
    for (;;) {
      const hash = await this.owned(node, id);
      this.sql.exec("UPDATE exposures SET seen = ? WHERE hash = ?", now(), hash);
      const ready = this.queued.get(hash) ?? [];
      this.queued.delete(hash);
      const left = deadline - Date.now();
      if (ready.length || left <= 0) return { requests: ready.map((held) => held.request) };
      await this.waitPoll(hash, left);
    }
  }

  /** POST /v1/exposures/<id>/responses/<rid>: the local server's answer to one held request. */
  async respond(node: string, id: string, rid: string, request: Request): Promise<Response> {
    const hash = await this.owned(node, id);
    const raw = await boundedBody(request, ANSWER_BODY, new HttpError(413, `a response body is at most ${EXPOSE_BODY} bytes`));
    let parsed: unknown;
    try {
      parsed = JSON.parse(utf8(raw));
    } catch {
      throw new HttpError(400, "invalid JSON");
    }
    const held = REQUEST_ID.test(rid) ? this.held.get(rid) : undefined;
    if (!held || held.hash !== hash) throw new HttpError(404, "no such request waiting: it was answered or timed out");
    const answer = parsed as Body;
    const status = answer.status;
    if (typeof status !== "number" || !Number.isInteger(status) || status < 200 || status > 599) throw new HttpError(400, "status is an HTTP status from 200 to 599");
    const body = fromBase64(typeof answer.body === "string" ? answer.body : "");
    if (body.byteLength > EXPOSE_BODY) throw new HttpError(413, `a response body is at most ${EXPOSE_BODY} bytes`);
    const prefix = `${EXPOSE_PREFIX}${id}`;
    const headers = new Headers(SECURITY_HEADERS);
    for (const pair of Array.isArray(answer.headers) ? answer.headers : []) {
      if (!Array.isArray(pair) || typeof pair[0] !== "string" || typeof pair[1] !== "string") continue;
      const name = pair[0].toLowerCase();
      const value = pair[1];
      if (!RESPONSE_HEADERS.includes(name) || value.length > HEADER_VALUE || /[\r\n]/.test(value)) continue;
      if (name === "set-cookie") headers.append(name, scopedCookie(value, prefix));
      else headers.set(name, name === "location" ? scopedLocation(value, prefix) : value);
    }
    const bodyless = held.request.method === "HEAD" || [204, 304].includes(status);
    this.finish(held, new Response(bodyless ? null : body, { status, headers }));
    return json({ answered: rid });
  }

  /** /x/<id>/...: a browser request, held until the node answers it; 404 for an unknown or dead exposure. */
  async serve(request: Request): Promise<Response> {
    const url = new URL(request.url);
    const match = PUBLIC_PATH.exec(url.pathname);
    const hash = match ? await this.live(match.groups!.id) : null;
    if (!match || hash === null) return notFound();
    if (!match.groups!.rest) {
      // `/x/<id>` and `/x/<id>/` are the same root; relative links need the trailing slash.
      return new Response(null, { status: 308, headers: { location: `${url.pathname}/${url.search}`, ...SECURITY_HEADERS } });
    }
    if (!SAFE_METHODS.includes(request.method)) return text(405, "Method Not Allowed");
    let body: Uint8Array;
    try {
      body = await boundedBody(request, EXPOSE_BODY, new HttpError(413, "request too large"), true);
    } catch (error) {
      if (error instanceof HttpError) return text(error.status, error.message);
      throw error;
    }
    const queue = this.queued.get(hash) ?? [];
    const waiting = [...this.held.values()].filter((held) => held.hash === hash).length;
    if (waiting >= PENDING_PER_EXPOSURE) return text(503, "too many requests waiting; try again");
    const headers: [string, string][] = [];
    for (const name of REQUEST_HEADERS) {
      const value = request.headers.get(name);
      if (value !== null) headers.push([name, value]);
    }
    const rid = randomHex(16);
    const timeout = text(504, "the exposing machine did not answer in time");
    return new Promise<Response>((resolve) => {
      const held: Held = {
        rid,
        hash,
        request: { rid, method: request.method, path: match.groups!.rest + url.search, headers, body: toBase64(body) },
        answer: resolve,
      };
      const timer = setTimeout(() => this.finish(held, timeout), EXPOSE_ANSWER_WAIT * 1000);
      held.answer = (response) => {
        clearTimeout(timer);
        resolve(response);
      };
      this.held.set(rid, held);
      queue.push(held);
      this.queued.set(hash, queue);
      for (const wake of this.polls.get(hash) ?? []) wake();
    });
  }

  /** Release a held request with `response`, once: later answers find nothing to release. */
  private finish(held: Held, response: Response): void {
    if (this.held.get(held.rid) !== held) return;
    this.held.delete(held.rid);
    const queue = this.queued.get(held.hash);
    if (queue) {
      const rest = queue.filter((other) => other !== held);
      if (rest.length) this.queued.set(held.hash, rest);
      else this.queued.delete(held.hash);
    }
    held.answer(response);
  }

  private waitPoll(hash: string, ms: number): Promise<void> {
    return new Promise((resolve) => {
      const waiters = this.polls.get(hash) ?? new Set();
      this.polls.set(hash, waiters);
      const done = () => {
        clearTimeout(timer);
        waiters.delete(done);
        if (!waiters.size) this.polls.delete(hash);
        resolve();
      };
      const timer = setTimeout(done, ms);
      waiters.add(done);
    });
  }

  /** Forget every held request (tests reset the relay between cases). */
  reset(): void {
    for (const held of [...this.held.values()]) this.finish(held, notFound());
    this.queued.clear();
  }
}

// The page is the node's, served on the relay's origin: never framed, sniffed, cached or indexed.
const SECURITY_HEADERS: Record<string, string> = {
  "cache-control": "no-store",
  "referrer-policy": "no-referrer",
  "x-content-type-options": "nosniff",
  "x-frame-options": "DENY",
  "x-robots-tag": "noindex, nofollow",
};

function text(status: number, message: string): Response {
  return new Response(message, { status, headers: { "content-type": "text/plain; charset=utf-8", ...SECURITY_HEADERS } });
}

function notFound(): Response {
  return text(404, "Not Found");
}
