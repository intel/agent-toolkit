// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
import { test } from "node:test";
import assert from "node:assert/strict";
import { sanitizeWorkspace, normalizeWebFetchAllowlist } from "../lib/workspace.js";
import { validateAgentNaming, agentNamespace, validateRuntime, HARNESSES, harnessOf, validateUsername, validateConnectionName, validateConnectionValues, validateServer, connectionSecretName, ownToolName, agentUsesTool } from "../lib/k8s.js";
import { ownerNamespace } from "../lib/identity.js";
import { parseIfMatch } from "../lib/http.js";
import { crossSiteRefusal } from "../lib/security/context.js";

test("workspace keys follow the Agent CRD rule; others are dropped", () => {
  const out = sanitizeWorkspace({
    "AGENTS.md": "a", "/notes/a.md": "b", "../x": "c", "a/./b": "d", "a//b": "e", 'x"$(id)': "f",
    "my notes.md": "g", "ok.txt": 7,
  });
  assert.deepEqual(out, { "AGENTS.md": "a", "notes/a.md": "b" });
  assert.equal(sanitizeWorkspace(["x"]), undefined);
  assert.deepEqual(sanitizeWorkspace({ "../x": "c" }), {});
});

test("the allowlist is trimmed and lowercased; no array leaves it alone", () => {
  assert.deepEqual(normalizeWebFetchAllowlist([" GitHub.com ", ""]), ["github.com"]);
  assert.equal(normalizeWebFetchAllowlist("github.com"), undefined);
  assert.deepEqual(normalizeWebFetchAllowlist(["*.GitHub.com", "github.com.", "docs.python.org"]), ["github.com", "docs.python.org"]);
  for (const bad of ["*", "*.com", "com", "10.0.0.1", "https://x.org/a", "a..b.com"]) {
    assert.throws(() => normalizeWebFetchAllowlist(["github.com", bad]), (e: any) => e.status === 400 && e.message.includes(bad), bad);
  }
});

test("names: DNS-1035 agent names, hyphen-free usernames, derived names within 63", () => {
  assert.equal(validateAgentNaming("lab-1", "alice"), "alice");
  for (const [name, user] of [["1lab", "alice"], ["Lab", "alice"], ["lab", "al-ice"], ["lab", "al_ice"], ["lab", ""], ["a".repeat(60), "alice"]]) {
    assert.throws(() => validateAgentNaming(name, user), (e: any) => e.status === 400, `${name}/${user}`);
  }
  assert.equal(agentNamespace("alice", "lab"), "agent-alice-lab");
  assert.equal(ownerNamespace("alice"), "user-alice");
});

test("If-Match: one strong or weak version; * and absent are none unless required", () => {
  assert.equal(parseIfMatch('W/"42"', false), "42");
  assert.equal(parseIfMatch("*", false), undefined);
  assert.throws(() => parseIfMatch(undefined, true), (e: any) => e.status === 428);
  assert.throws(() => parseIfMatch('"1", "2"', false), (e: any) => e.status === 400);
});

test("state changes from another site are refused; scripts and same-site calls pass", () => {
  const host = "agents.example.com";
  // A form on another site: the browser sends the session cookie and its own Origin.
  assert.match(crossSiteRefusal("POST", { host, origin: "https://evil.example" }) ?? "", /cross-site/);
  assert.match(crossSiteRefusal("DELETE", { host, origin: "null" }) ?? "", /cross-site/);
  assert.match(crossSiteRefusal("PATCH", { host, "sec-fetch-site": "cross-site" }) ?? "", /cross-site/);
  assert.equal(crossSiteRefusal("POST", { host, origin: `https://${host}` }), null); // the console
  assert.equal(crossSiteRefusal("POST", { host }), null); // a script: no Origin
  assert.equal(crossSiteRefusal("GET", { host, origin: "https://evil.example" }), null); // reads change nothing
});

test("runtime: openclaw by default and the only harness; within 19 characters, on the cluster's model", () => {
  assert.deepEqual(HARNESSES, ["openclaw"]);
  assert.equal(validateRuntime(undefined, "oss", "vkumar4"), "openclaw");
  assert.equal(validateRuntime("openclaw", "oss", "vkumar4"), "openclaw");
  for (const gone of ["claw", "openshell", "hermes"]) {
    assert.throws(() => validateRuntime(gone, "oss", "vkumar4"), (e: any) => e.status === 400 && /not available/.test(e.message));
  }
  // agent-vkumar4-oss-solo is 22; agent-vkumar4- leaves 5.
  assert.throws(() => validateRuntime(undefined, "oss-solo", "vkumar4"),
    (e: any) => e.status === 400 && /is 22/.test(e.message) && /at most 5 characters/.test(e.message));
  assert.throws(() => validateRuntime(undefined, "a", "averyverylonguser"), (e: any) => /leaves no room/.test(e.message));
  assert.throws(() => validateRuntime(undefined, "oss", "vkumar4", { baseUrl: "http://x/v1" }), (e: any) => /not supported/.test(e.message));
  assert.throws(() => validateRuntime(undefined, "oss", "vkumar4", { apiKey: "k" }), (e: any) => /not supported/.test(e.message));
  // Another model the gateway serves is fine: same endpoint, same key.
  assert.equal(validateRuntime(undefined, "oss", "vkumar4", { id: "qwen3-4b" }), "openclaw");
  // Agents made before harnesses: "openshell" ran OpenClaw and shows as openclaw; "claw" as itself.
  assert.deepEqual([{}, { runtime: "openshell" }, { runtime: "claw" }].map(harnessOf), ["openclaw", "openclaw", "claw"]);
});

test("a connection's values are header lines, exactly the keys its server takes", () => {
  const keys = ["JIRA_TOKEN", "JIRA_EMAIL"];
  assert.deepEqual(validateConnectionValues({ JIRA_TOKEN: "  abc  ", JIRA_EMAIL: "me@x.com" }, keys), { JIRA_TOKEN: "abc", JIRA_EMAIL: "me@x.com" });
  assert.equal(validateConnectionValues({ JIRA_TOKEN: "tok\n", JIRA_EMAIL: "e" }, keys).JIRA_TOKEN, "tok"); // a pasted line break
  assert.deepEqual(validateConnectionValues({ JIRA_TOKEN: "new" }, keys, true), { JIRA_TOKEN: "new" }); // replace one
  for (const bad of [{}, { JIRA_TOKEN: "a" }, { JIRA_TOKEN: "a", JIRA_EMAIL: "b", OTHER: "c" }, { JIRA_TOKEN: "", JIRA_EMAIL: "b" },
                     { JIRA_TOKEN: "a\r\nX-Evil: 1", JIRA_EMAIL: "b" }, { JIRA_TOKEN: "x".repeat(8193), JIRA_EMAIL: "b" },
                     { JIRA_TOKEN: "é", JIRA_EMAIL: "b" }, { JIRA_TOKEN: 42, JIRA_EMAIL: "b" }, [], "x", null]) {
    assert.throws(() => validateConnectionValues(bad, keys), (e: any) => e.status === 400, JSON.stringify(bad));
  }
});

test("an own server is https to a public host with 1 to 8 keys, each in its own header", () => {
  assert.deepEqual(validateServer({ url: "https://mcp.atlassian.com/v1/mcp", keys: [{ key: "JIRA_TOKEN" }, { key: "JIRA_SITE", header: "X-Site", style: "header" }] }), {
    url: "https://mcp.atlassian.com/v1/mcp", transport: "streamable-http",
    keys: [{ key: "JIRA_TOKEN", header: "authorization", style: "bearer" }, { key: "JIRA_SITE", header: "x-site", style: "header" }],
  });
  const k = [{ key: "T" }];
  for (const bad of [{ url: "http://mcp.example.com/mcp", keys: k }, { url: "https://10.0.0.1/mcp", keys: k },
                     { url: "https://mcp-x.default.svc/mcp", keys: k }, { url: "https://localhost/mcp", keys: k },
                     { url: "https://mcp.example.com", keys: [] }, { url: "https://mcp.example.com", keys: k, transport: "ws" },
                     { url: "https://mcp.example.com", keys: [{ key: "t" }] }, { url: "https://mcp.example.com", keys: [{ key: "A" }, { key: "B" }] },
                     { url: "https://mcp.example.com", keys: [{ key: "A", header: "a b" }] },
                     { url: "https://mcp.example.com/${OPENCLAW_GATEWAY_TOKEN}", keys: k }, { url: 'https://mcp.example.com/"x', keys: k },
                     { url: "https://mcp.example.com", keys: [{ key: "A", header: "Host" }] },
                     { url: "https://mcp.example.com", keys: [{ key: "A", header: "Proxy-Authorization" }] },
                     { url: "https://mcp.example.com", keys: [{ key: "A", header: "Content-Length" }] }, null]) {
    assert.throws(() => validateServer(bad), (e: any) => e.status === 400, JSON.stringify(bad));
  }
});

test("a connection's name: short for an own server, a skill for a registered tool; its Secret carries the username", () => {
  assert.equal(validateConnectionName("jira-prod", true), "jira-prod");
  assert.equal(validateConnectionName("github_remote", false), "github_remote");
  for (const bad of ["", "Jira", "-x", "x-", "a_b", "x".repeat(24), 7]) {
    assert.throws(() => validateConnectionName(bad, true), (e: any) => e.status === 400, String(bad));
  }
  assert.equal(connectionSecretName("vkumar4", "jira"), "vkumar4-jira");
  assert.equal(connectionSecretName("vkumar4", "github_remote"), "vkumar4-github-remote");
  assert.equal(ownToolName("vkumar4", "jira"), "vkumar4-jira"); // = its Secret's name (CRD)
});

test("connections need the caller's username, which keys their namespace", () => {
  assert.equal(validateUsername("vkumar4"), "vkumar4");
  for (const bad of [undefined, "", "Vkumar", "a-b", "x".repeat(40)]) {
    assert.throws(() => validateUsername(bad), (e: any) => e.status === 400, String(bad));
  }
});

test("a key change reaches every agent that gets the tool: by skill, by alias, or always-on", () => {
  const tool = { skill: "tickets", aliasSkills: ["jira"] };
  assert.equal(agentUsesTool(["tickets"], tool), true);
  assert.equal(agentUsesTool(["jira"], tool), true);
  assert.equal(agentUsesTool(["memory"], tool), false);
  assert.equal(agentUsesTool([], { skill: "tickets", alwaysOn: true }), true);
  assert.equal(agentUsesTool(["tickets"], { skill: "vkumar4-github-pat" }), false);
});
