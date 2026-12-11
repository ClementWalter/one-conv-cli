/** Nodes: GET /v1/nodes lists every token holder, DELETE /v1/nodes/{node} lets an inviter revoke an offline invitee. */

import { runInDurableObject } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, test } from "vitest";
import type { Env } from "../src/env";
import { BACKFILL_INVITERS } from "../src/relay";
import { ADMIN, body, call, mint, publish } from "./helpers";

beforeEach(async () => {
  await (await call("/admin/reset", { method: "POST", token: ADMIN })).text();
});

const bindings = env as unknown as Env;
const relay = () => bindings.RELAY.get(bindings.RELAY.idFromName("relay"));

interface Node {
  node: string;
  inviter: string | null;
  seen: number | null;
  online: boolean;
  sessions: number;
}

/** `studio`'s token, joined through an invite `inviter` made. */
async function invited(inviter: string, node = "studio"): Promise<string> {
  const { code } = await body<{ code: string }>(call("/v1/invites", { method: "POST", token: inviter, body: { node } }));
  return (await body<{ token: string }>(call("/v1/join", { method: "POST", body: { code } }))).token;
}

async function listed(token: string, node: string): Promise<Node | undefined> {
  return (await body<{ nodes: Node[] }>(call("/v1/nodes", { token }))).nodes.find((row) => row.node === node);
}

async function stale(node: string): Promise<void> {
  await runInDurableObject(relay(), (_, state) => state.storage.sql.exec("UPDATE nodes SET seen = 0 WHERE node = ?", node));
}

const revoke = (token: string, node: string) => call(`/v1/nodes/${node}`, { method: "DELETE", token });

describe("listing nodes", () => {
  test("a joined node names the node that invited it", async () => {
    const mac = await mint("mac");
    await invited(mac);
    expect((await listed(mac, "studio"))?.inviter).toBe("mac");
  });

  test("an admin-minted node has no inviter", async () => {
    const mac = await mint("mac");
    expect((await listed(mac, "mac"))?.inviter).toBeNull();
  });

  test("a node that never polled is offline", async () => {
    const mac = await mint("mac");
    await invited(mac);
    expect((await listed(mac, "studio"))?.online).toBe(false);
  });

  test("a node that just published is online", async () => {
    const mac = await mint("mac");
    await (await publish(await invited(mac), [{ address: "claude:aaa" }])).text();
    expect((await listed(mac, "studio"))?.online).toBe(true);
  });

  test("a node counts its published sessions", async () => {
    const mac = await mint("mac");
    await (await publish(await invited(mac), [{ address: "claude:aaa" }, { address: "codex:bbb" }])).text();
    expect((await listed(mac, "studio"))?.sessions).toBe(2);
  });
});

describe("revoking an invited node", () => {
  test("the inviter revokes an offline invitee", async () => {
    const mac = await mint("mac");
    await invited(mac);
    expect(await body(revoke(mac, "studio"))).toEqual({ revoked: "studio" });
  });

  test("a revoked invitee's token is refused", async () => {
    const mac = await mint("mac");
    const studio = await invited(mac);
    await (await revoke(mac, "studio")).text();
    expect((await call("/v1/whoami", { token: studio })).status).toBe(401);
  });

  test("a revoked invitee leaves the directory", async () => {
    const mac = await mint("mac");
    await (await publish(await invited(mac), [{ address: "claude:aaa" }])).text();
    await stale("studio");
    await (await revoke(mac, "studio")).text();
    expect((await body<{ sessions: unknown[] }>(call("/v1/sessions", { token: mac }))).sessions).toEqual([]);
  });

  test("another node cannot revoke it", async () => {
    const mac = await mint("mac");
    await invited(mac);
    expect((await revoke(await mint("box"), "studio")).status).toBe(403);
  });

  test("an admin-minted node cannot be revoked by a node", async () => {
    const mac = await mint("mac");
    await mint("box");
    expect((await revoke(mac, "box")).status).toBe(403);
  });

  test("an online invitee is refused", async () => {
    const mac = await mint("mac");
    await (await publish(await invited(mac), [{ address: "claude:aaa" }])).text();
    expect((await revoke(mac, "studio")).status).toBe(409);
  });

  test("an invitee whose bridge stopped is revoked", async () => {
    const mac = await mint("mac");
    await (await publish(await invited(mac), [{ address: "claude:aaa" }])).text();
    await stale("studio");
    expect((await revoke(mac, "studio")).status).toBe(200);
  });

  test("a node whose invitees hold tokens is refused", async () => {
    const mac = await mint("mac");
    await invited(await invited(mac), "leaf");
    expect((await revoke(mac, "studio")).status).toBe(409);
  });

  test("an unknown node is a 404", async () => {
    expect((await revoke(await mint("mac"), "ghost")).status).toBe(404);
  });

  test("a node cannot revoke itself", async () => {
    const mac = await mint("mac");
    expect((await revoke(mac, "mac")).status).toBe(403);
  });
});

describe("tokens stored before inviters were kept", () => {
  test("learn their inviter from the invite they redeemed", async () => {
    const mac = await mint("mac");
    await invited(mac);
    await runInDurableObject(relay(), (_, state) => {
      state.storage.sql.exec("UPDATE tokens SET inviter = NULL");
      state.storage.sql.exec(BACKFILL_INVITERS);
    });
    expect((await listed(mac, "studio"))?.inviter).toBe("mac");
  });
});
