/** Exposures: /x/<id>/... carries a browser request to the exposing node's long-poll and its answer back, bodies in memory only. */

import { runInDurableObject } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, test } from "vitest";
import type { Env } from "../src/env";
import { EXPOSE_BODY, EXPOSE_TTL_MAX, scopedCookie, scopedLocation } from "../src/exposures";
import { ADMIN, b64, body, call, mint } from "./helpers";

beforeEach(async () => {
  await (await call("/admin/reset", { method: "POST", token: ADMIN })).text();
});

const bindings = env as unknown as Env;
const relay = () => bindings.RELAY.get(bindings.RELAY.idFromName("relay"));

interface Exposure {
  id: string;
  path: string;
  expires: number;
}
interface Held {
  rid: string;
  method: string;
  path: string;
  headers: [string, string][];
  body: string;
}

async function expose(token: string, ttl?: number): Promise<Exposure> {
  return body<Exposure>(call("/v1/exposures", { method: "POST", token, body: ttl === undefined ? {} : { ttl } }));
}

/** The browser requests waiting for `token`'s node on exposure `id`. */
async function poll(token: string, id: string): Promise<Held[]> {
  return (await body<{ requests: Held[] }>(call(`/v1/exposures/${id}/requests?wait=5`, { token }))).requests;
}

function answer(token: string, id: string, rid: string, reply: Record<string, unknown>): Promise<Response> {
  return call(`/v1/exposures/${id}/responses/${rid}`, { method: "POST", token, body: reply });
}

const text = (value: string) => b64(new TextEncoder().encode(value));

/** A browser GET of `path` under `id`, answered by the node with `reply`; the browser's response. */
async function roundTrip(token: string, id: string, path: string, reply: Record<string, unknown>, init = {}): Promise<Response> {
  const browser = call(`/x/${id}${path}`, init);
  const [held] = await poll(token, id);
  await (await answer(token, id, held.rid, reply)).text();
  return browser;
}

describe("creating an exposure", () => {
  test("its path is /x/ and a 256-bit id", async () => {
    const mac = await mint("mac");
    expect((await expose(mac)).path).toMatch(/^\/x\/[A-Za-z0-9_-]{43}\/$/);
  });

  test("its lifetime is capped at 15 minutes", async () => {
    const mac = await mint("mac");
    const made = await expose(mac, 86_400);
    expect(Math.round(made.expires - Date.now() / 1000)).toBeLessThanOrEqual(EXPOSE_TTL_MAX);
  });

  test("it needs a node token", async () => {
    expect((await call("/v1/exposures", { method: "POST", body: {} })).status).toBe(401);
  });
});

describe("a browser request", () => {
  test("an unknown id is a 404", async () => {
    expect((await call(`/x/${"a".repeat(43)}/page`)).status).toBe(404);
  });

  test("reaches the node with its path and query", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const browser = call(`/x/${id}/tok/state?step=2`);
    const [held] = await poll(mac, id);
    await (await answer(mac, id, held.rid, { status: 200, headers: [], body: "" })).text();
    await (await browser).text();
    expect(held.path).toBe("/tok/state?step=2");
  });

  test("reaches the node with its method", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const browser = call(`/x/${id}/tok/credentials`, { method: "POST", raw: "{}" });
    const [held] = await poll(mac, id);
    await (await answer(mac, id, held.rid, { status: 200, headers: [], body: "" })).text();
    await (await browser).text();
    expect(held.method).toBe("POST");
  });

  test("reaches the node with its body", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const browser = call(`/x/${id}/tok/credentials`, { method: "POST", raw: '{"password":"x"}' });
    const [held] = await poll(mac, id);
    await (await answer(mac, id, held.rid, { status: 200, headers: [], body: "" })).text();
    await (await browser).text();
    expect(atob(held.body)).toBe('{"password":"x"}');
  });

  test("reaches the node with its content type", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const browser = call(`/x/${id}/tok/answer`, { method: "POST", raw: "a=1", headers: { "content-type": "application/x-www-form-urlencoded" } });
    const [held] = await poll(mac, id);
    await (await answer(mac, id, held.rid, { status: 200, headers: [], body: "" })).text();
    await (await browser).text();
    expect(held.headers).toContainEqual(["content-type", "application/x-www-form-urlencoded"]);
  });

  test("over 1 MiB is refused with 413", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    expect((await call(`/x/${id}/tok/upload`, { method: "POST", raw: new Uint8Array(EXPOSE_BODY + 1) })).status).toBe(413);
  });

  test("to the exposure root without a slash is redirected to it", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    expect((await call(`/x/${id}`, { redirect: "manual" })).headers.get("location")).toBe(`/x/${id}/`);
  });
});

describe("the node's answer", () => {
  test("gives the browser its status", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    expect((await roundTrip(mac, id, "/tok/", { status: 201, headers: [], body: "" })).status).toBe(201);
  });

  test("gives the browser its body", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const response = await roundTrip(mac, id, "/tok/", { status: 200, headers: [], body: text("<h1>Connect</h1>") });
    expect(await response.text()).toBe("<h1>Connect</h1>");
  });

  test("gives the browser its content type", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const response = await roundTrip(mac, id, "/tok/", { status: 200, headers: [["Content-Type", "text/html; charset=utf-8"]], body: "" });
    expect(response.headers.get("content-type")).toBe("text/html; charset=utf-8");
  });

  test("keeps a path-absolute redirect inside the exposure", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const response = await roundTrip(mac, id, "/tok/", { status: 303, headers: [["Location", "/tok/done"]], body: "" }, { redirect: "manual" });
    expect(response.headers.get("location")).toBe(`/x/${id}/tok/done`);
  });

  test("scopes a cookie to the exposure", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const response = await roundTrip(mac, id, "/tok/", { status: 200, headers: [["Set-Cookie", "s=1; Path=/; HttpOnly"]], body: "" });
    expect(response.headers.get("set-cookie")).toBe(`s=1; HttpOnly; Path=/x/${id}/`);
  });

  test("drops a header outside the allowed set", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const response = await roundTrip(mac, id, "/tok/", { status: 200, headers: [["Access-Control-Allow-Origin", "*"]], body: "" });
    expect(response.headers.get("access-control-allow-origin")).toBeNull();
  });

  test("is never cached", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    expect((await roundTrip(mac, id, "/tok/", { status: 200, headers: [], body: "" })).headers.get("cache-control")).toBe("no-store");
  });
});

describe("only the exposing node", () => {
  test("polls the exposure; another node gets a 404", async () => {
    const mac = await mint("mac");
    const box = await mint("box");
    const { id } = await expose(mac);
    expect((await call(`/v1/exposures/${id}/requests`, { token: box })).status).toBe(404);
  });

  test("answers a request; another node gets a 404", async () => {
    const mac = await mint("mac");
    const box = await mint("box");
    const { id } = await expose(mac);
    const browser = call(`/x/${id}/tok/`);
    const [held] = await poll(mac, id);
    const refused = await answer(box, id, held.rid, { status: 200, headers: [], body: "" });
    await (await answer(mac, id, held.rid, { status: 200, headers: [], body: "" })).text();
    await (await browser).text();
    expect(refused.status).toBe(404);
  });

  test("deletes the exposure; another node gets a 404", async () => {
    const mac = await mint("mac");
    const box = await mint("box");
    const { id } = await expose(mac);
    expect((await call(`/v1/exposures/${id}`, { method: "DELETE", token: box })).status).toBe(404);
  });
});

describe("an exposure goes down", () => {
  test("once its node deletes it", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    await (await call(`/v1/exposures/${id}`, { method: "DELETE", token: mac })).text();
    expect((await call(`/x/${id}/tok/`)).status).toBe(404);
  });

  test("with a 404 for a request still waiting when its node deletes it", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const browser = call(`/x/${id}/tok/`);
    await poll(mac, id);
    await (await call(`/v1/exposures/${id}`, { method: "DELETE", token: mac })).text();
    expect((await browser).status).toBe(404);
  });

  test("once it expires", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    await runInDurableObject(relay(), (_, state) => state.storage.sql.exec("UPDATE exposures SET expires = 0"));
    expect((await call(`/x/${id}/tok/`)).status).toBe(404);
  });

  test("once its node stops polling", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    await runInDurableObject(relay(), (_, state) => state.storage.sql.exec("UPDATE exposures SET seen = 0"));
    expect((await call(`/x/${id}/tok/`)).status).toBe(404);
  });

  test("and its node's poll then gets a 404", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    await runInDurableObject(relay(), (_, state) => state.storage.sql.exec("UPDATE exposures SET expires = 0"));
    expect((await call(`/v1/exposures/${id}/requests`, { token: mac })).status).toBe(404);
  });
});

describe("storage", () => {
  test("never holds a request or response body", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const browser = call(`/x/${id}/tok/credentials`, { method: "POST", raw: "request-marker-7f3a" });
    const [held] = await poll(mac, id);
    await (await answer(mac, id, held.rid, { status: 200, headers: [], body: text("response-marker-9c1d") })).text();
    await (await browser).text();
    const dump = await runInDurableObject(relay(), (_, state) => {
      const tables = state.storage.sql.exec("SELECT name FROM sqlite_master WHERE type = 'table'").toArray();
      return JSON.stringify(tables.map((table) => state.storage.sql.exec(`SELECT * FROM "${table.name as string}"`).toArray()));
    });
    expect(/request-marker|response-marker|cmVxdWVzdC1tYXJrZXI|cmVzcG9uc2UtbWFya2Vy/.test(dump)).toBe(false);
  });

  test("keeps the exposure under a digest of its id, never the id", async () => {
    const mac = await mint("mac");
    const { id } = await expose(mac);
    const dump = await runInDurableObject(relay(), (_, state) => JSON.stringify(state.storage.sql.exec("SELECT * FROM exposures").toArray()));
    expect(dump.includes(id)).toBe(false);
  });
});

describe("rewriting", () => {
  test("a cookie without a path gets the exposure root", () => {
    expect(scopedCookie("s=1", "/x/abc")).toBe("s=1; Path=/x/abc/");
  });

  test("a cookie loses its domain", () => {
    expect(scopedCookie("s=1; Domain=evil.test; Path=/a", "/x/abc")).toBe("s=1; Path=/x/abc/a");
  });

  test("an absolute redirect elsewhere is left as it is", () => {
    expect(scopedLocation("https://example.com/", "/x/abc")).toBe("https://example.com/");
  });

  test("a protocol-relative redirect is left as it is", () => {
    expect(scopedLocation("//example.com/", "/x/abc")).toBe("//example.com/");
  });
});
