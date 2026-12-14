// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
import { test } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import type { AddressInfo } from "node:net";
import { isPublicAddress, classify, probeMcp, bypassesProxy, proxyFromEnv, withTimeout } from "../lib/probe.js";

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
  assert.match(classify(400, "", "", "streamable-http").detail, /wrong format/);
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

test("no_proxy names and their subdomains go direct; only an http:// proxy is used", () => {
  const np = [".intel.com", "example.org", "10.0.0.0/8"];
  for (const h of ["intel.com", "api.intel.com", "example.org", "a.example.org"]) assert.equal(bypassesProxy(h, np), true, h);
  for (const h of ["api.githubcopilot.com", "notintel.com", "example.org.evil.io"]) assert.equal(bypassesProxy(h, np), false, h);
  assert.equal(bypassesProxy("anything", ["*"]), true);
  assert.equal(proxyFromEnv({ MCP_CHECK_HTTPS_PROXY: "http://proxy:912", MCP_CHECK_NO_PROXY: " .A.com ,b" }).url?.host, "proxy:912");
  assert.deepEqual(proxyFromEnv({ MCP_CHECK_NO_PROXY: " .A.com ,b" }).noProxy, [".a.com", "b"]);
  assert.equal(proxyFromEnv({ MCP_CHECK_HTTPS_PROXY: "socks5://p:1" }).url, undefined);
  assert.equal(proxyFromEnv({ MCP_CHECK_HTTPS_PROXY: "::bad" }).url, undefined);
});

test("the proxy is asked for the checked address, so it cannot resolve the name elsewhere", async () => {
  const asked: string[] = [];
  const proxy = http.createServer();
  proxy.on("connect", (req, socket) => { asked.push(String(req.url)); socket.end("HTTP/1.1 403 Forbidden\r\n\r\n"); });
  await new Promise<void>((r) => proxy.listen(0, "127.0.0.1", r));
  const port = (proxy.address() as AddressInfo).port;
  try {
    const via = { url: new URL(`http://127.0.0.1:${port}`), noProxy: [] };
    const r = await probeMcp("https://93.184.215.14/mcp", "streamable-http", { authorization: "Bearer x" }, via);
    assert.equal(r.state, "unreachable");
    assert.match(r.detail, /proxy refused.*403/);
    const v6 = await probeMcp("https://[2606:4700::1111]:8443/mcp", "sse", {}, via);
    assert.equal(v6.state, "unreachable");
    assert.deepEqual(asked, ["93.184.215.14:443", "[2606:4700::1111]:8443"]);
  } finally { proxy.close(); }
});

test("a name lookup that hangs counts against the check's deadline", async () => {
  const hang = new Promise<string>(() => undefined);
  await assert.rejects(withTimeout(hang, 20), (e: any) => e.code === "ETIMEDOUT");
  assert.equal(await withTimeout(Promise.resolve("ok"), 1000), "ok");
  await assert.rejects(withTimeout(Promise.reject(Object.assign(new Error("x"), { code: "ENOTFOUND" })), 1000),
                       (e: any) => e.code === "ENOTFOUND");
});
