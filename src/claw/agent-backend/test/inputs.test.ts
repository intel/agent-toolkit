// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
import { test } from "node:test";
import assert from "node:assert/strict";
import { sanitizeWorkspace, normalizeWebFetchAllowlist } from "../lib/workspace.js";
import { validateAgentNaming, agentNamespace, validateRuntime, HARNESSES, harnessOf, validateConnectionToken, validateUsername } from "../lib/k8s.js";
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

test("a connection token is one header value; the platform adds 'Bearer '", () => {
  assert.equal(validateConnectionToken("  ghp_abc123  "), "ghp_abc123");
  assert.equal(validateConnectionToken("Bearer github_pat_X"), "github_pat_X");
  assert.equal(validateConnectionToken("tok\n"), "tok"); // a pasted line break at the end
  for (const bad of ["", "   ", "a b", "abc\r\nX-Evil: 1", "a\tb", "x".repeat(4097), "é", 42, undefined]) {
    assert.throws(() => validateConnectionToken(bad), (e: any) => e.status === 400, String(bad));
  }
});

test("connections need the caller's username, which keys their namespace", () => {
  assert.equal(validateUsername("vkumar4"), "vkumar4");
  for (const bad of [undefined, "", "Vkumar", "a-b", "x".repeat(40)]) {
    assert.throws(() => validateUsername(bad), (e: any) => e.status === 400, String(bad));
  }
});
