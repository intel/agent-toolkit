// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
import { test } from "node:test";
import assert from "node:assert/strict";
import { isPublicAddress, classify, probeMcp } from "../lib/probe.js";

test("only public unicast addresses are checked; the backend can reach in-cluster ones", () => {
  for (const a of ["140.82.112.21", "8.8.8.8", "2606:50c0:8000::153"]) assert.equal(isPublicAddress(a), true, a);
  for (const a of ["10.233.0.1", "172.16.5.5", "192.168.1.1", "100.64.0.1", "127.0.0.1", "169.254.169.254",
                   "198.18.0.7", "0.0.0.0", "224.0.0.1", "::1", "fd00::1", "fe80::1", "::ffff:10.0.0.1",
                   "2002:a00::1", "2001::1", "not-an-ip"]) {
    assert.equal(isPublicAddress(a), false, a);
  }
});

test("an answer says whether the key works, without returning the body", () => {
  assert.equal(classify(401, "", "", "streamable-http").state, "auth");
  assert.equal(classify(403, "", "", "sse").state, "auth");
  assert.equal(classify(404, "", "", "streamable-http").state, "error");
  assert.equal(classify(302, "", "", "streamable-http").state, "error");
  const ok = classify(200, "text/event-stream", 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"github-mcp-server\\u0007","version":"1.2"}}}\n\n', "streamable-http");
  assert.deepEqual([ok.state, ok.server], ["ok", { name: "github-mcp-server", version: "1.2" }]);
  assert.equal(classify(200, "application/json", '{"jsonrpc":"2.0","id":1,"result":{}}', "streamable-http").state, "ok");
  assert.equal(classify(200, "application/json", '{"jsonrpc":"2.0","id":1,"error":{"code":-32600}}', "streamable-http").state, "error");
  assert.equal(classify(200, "text/html", "<html>secret page</html>", "streamable-http").state, "not-mcp");
  assert.ok(!JSON.stringify(classify(200, "text/html", "<html>secret page</html>", "streamable-http")).includes("secret page"));
  assert.equal(classify(200, "text/event-stream", "", "sse").state, "ok");
  assert.equal(classify(200, "text/html", "", "sse").state, "not-mcp");
});

test("a host that is an in-cluster or private address is never contacted", async () => {
  for (const url of ["https://127.0.0.1/mcp", "https://localhost/mcp", "http://example.com/mcp"]) {
    const r = await probeMcp(url, "streamable-http", { authorization: "Bearer x" });
    assert.ok(["blocked", "unreachable"].includes(r.state), `${url}: ${r.state}`);
  }
});
