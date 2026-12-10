// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
// Is a connection's MCP server working with its keys? One MCP initialize (or, for SSE, the stream
// opening), sent from the backend. The URL is the user's, and this pod can reach in-cluster
// services, so: the host must resolve to public addresses only, the request is pinned to the
// address that was checked (a DNS answer that changes cannot redirect it), redirects are not
// followed, and time and size are capped. Key values go only into the request's headers; nothing
// here logs them, and no response body is returned beyond the server's name and version.
import https from "node:https";
import dns from "node:dns/promises";
import net from "node:net";

export type ProbeState = "ok" | "auth" | "unreachable" | "blocked" | "not-mcp" | "error";
export interface ProbeResult {
  state: ProbeState;
  detail: string;
  httpStatus?: number;
  server?: { name: string; version: string };
  latencyMs?: number;
  checkedAt: string;
}

const TIMEOUT_MS = 8000;
const MAX_BODY = 64 * 1024;

// Everything but public unicast: private, shared, loopback, link-local, benchmark (OpenShell's
// synthetic DNS answers), multicast, reserved; for IPv6 only 2000::/3, without 6to4 and Teredo.
const NOT_PUBLIC_V4 = new net.BlockList();
for (const [a, p] of [["0.0.0.0", 8], ["10.0.0.0", 8], ["100.64.0.0", 10], ["127.0.0.0", 8], ["169.254.0.0", 16],
  ["172.16.0.0", 12], ["192.0.0.0", 24], ["192.168.0.0", 16], ["198.18.0.0", 15], ["224.0.0.0", 4], ["240.0.0.0", 4]] as const) {
  NOT_PUBLIC_V4.addSubnet(a, p, "ipv4");
}
const GLOBAL_V6 = new net.BlockList();
GLOBAL_V6.addSubnet("2000::", 3, "ipv6");
const NOT_PUBLIC_V6 = new net.BlockList();
NOT_PUBLIC_V6.addSubnet("2001::", 32, "ipv6");
NOT_PUBLIC_V6.addSubnet("2002::", 16, "ipv6");

export function isPublicAddress(addr: string): boolean {
  const family = net.isIP(addr);
  if (family === 4) return !NOT_PUBLIC_V4.check(addr, "ipv4");
  if (family === 6) return GLOBAL_V6.check(addr, "ipv6") && !NOT_PUBLIC_V6.check(addr, "ipv6");
  return false;
}

/** {state, detail} from an HTTP answer; exported for tests. */
export function classify(status: number, contentType: string, body: string, transport: string): Omit<ProbeResult, "checkedAt"> {
  if (status === 401 || status === 403) {
    return { state: "auth", httpStatus: status, detail: "The server refused the key: it may be expired, revoked, wrong, or lack a permission." };
  }
  if (status >= 300 && status < 400) return { state: "error", httpStatus: status, detail: `The server redirects (HTTP ${status}); use the final URL.` };
  if (status === 404) return { state: "error", httpStatus: status, detail: "No MCP endpoint at this URL (HTTP 404): check the path." };
  if (status >= 400) return { state: "error", httpStatus: status, detail: `The server answered HTTP ${status}.` };
  if (transport === "sse") {
    return /text\/event-stream/i.test(contentType)
      ? { state: "ok", httpStatus: status, detail: "The event stream opened with the key." }
      : { state: "not-mcp", httpStatus: status, detail: "Reached, but it did not open an SSE event stream." };
  }
  // streamable-http: a JSON body, or SSE "data:" lines carrying the JSON-RPC reply.
  const candidates = /text\/event-stream/i.test(contentType)
    ? body.split(/\r?\n/).filter((l) => l.startsWith("data:")).map((l) => l.slice(5).trim())
    : [body];
  for (const c of candidates) {
    try {
      const msg = JSON.parse(c);
      if (msg?.jsonrpc === "2.0" && msg.result) {
        const info = msg.result.serverInfo ?? {};
        const clip = (v: unknown) => (typeof v === "string" ? v.replace(/[^\x20-\x7e]/g, "").slice(0, 60) : "");
        return { state: "ok", httpStatus: status, detail: "MCP initialize succeeded with the key.",
                 server: { name: clip(info.name), version: clip(info.version) } };
      }
      if (msg?.jsonrpc === "2.0" && msg.error) {
        return { state: "error", httpStatus: status, detail: `The MCP server returned an error (code ${Number(msg.error.code) || "?"}).` };
      }
    } catch { /* not JSON: try the next line */ }
  }
  return { state: "not-mcp", httpStatus: status, detail: "Reached, but the reply is not an MCP response." };
}

/** One check of `url` with `headers` (the keys, already formatted). Never throws. */
export async function probeMcp(url: string, transport: string, headers: Record<string, string>): Promise<ProbeResult> {
  const checkedAt = new Date().toISOString();
  let u: URL;
  try { u = new URL(url); } catch { return { state: "error", detail: "The URL is not valid.", checkedAt }; }
  if (u.protocol !== "https:") return { state: "blocked", detail: "Only https:// servers are checked.", checkedAt };
  let addrs: { address: string; family: number }[];
  try {
    addrs = await dns.lookup(u.hostname, { all: true, verbatim: true });
  } catch (e: any) {
    return { state: "unreachable", detail: `The host name does not resolve (${e?.code ?? "DNS error"}).`, checkedAt };
  }
  if (!addrs.length || !addrs.every((a) => isPublicAddress(a.address))) {
    return { state: "blocked", detail: "The host resolves to a private or reserved address; agents cannot reach it either.", checkedAt };
  }
  const pinned = addrs[0];
  const started = Date.now();
  const body = transport === "sse" ? undefined : JSON.stringify({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "agent-console-check", version: "1" } },
  });
  return new Promise<ProbeResult>((resolve) => {
    let settled = false;
    const done = (r: Omit<ProbeResult, "checkedAt">) => {
      if (settled) return;
      settled = true;
      resolve({ ...r, latencyMs: Date.now() - started, checkedAt });
    };
    const req = https.request({
      method: transport === "sse" ? "GET" : "POST",
      hostname: u.hostname, servername: u.hostname, port: u.port || 443, path: `${u.pathname}${u.search}`,
      // The connection goes to the address checked above, whatever DNS says now.
      lookup: (_h: string, opts: any, cb: any) => (opts?.all ? cb(null, [pinned]) : cb(null, pinned.address, pinned.family)),
      headers: {
        ...headers,
        accept: transport === "sse" ? "text/event-stream" : "application/json, text/event-stream",
        ...(body ? { "content-type": "application/json", "content-length": Buffer.byteLength(body) } : {}),
      },
      timeout: TIMEOUT_MS,
    }, (res) => {
      const status = res.statusCode ?? 0;
      const type = String(res.headers["content-type"] ?? "");
      // SSE never ends: its status and type are the answer.
      if (transport === "sse" || status >= 300) {
        res.destroy();
        return done(classify(status, type, "", transport));
      }
      let buf = "";
      res.setEncoding("utf8");
      res.on("data", (chunk: string) => {
        buf += chunk;
        // A streamed reply may never end: stop once a whole JSON-RPC message is there, or at the cap.
        const r = classify(status, type, buf.slice(0, MAX_BODY), transport);
        if (r.state !== "not-mcp" || buf.length > MAX_BODY) {
          res.destroy();
          done(r);
        }
      });
      res.on("end", () => done(classify(status, type, buf, transport)));
      res.on("error", () => done(classify(status, type, buf, transport)));
    });
    req.on("timeout", () => { req.destroy(); done({ state: "unreachable", detail: `No answer within ${TIMEOUT_MS / 1000}s.` }); });
    req.on("error", (e: any) => {
      const code = String(e?.code ?? "");
      const tls = /CERT|SSL|TLS|SELF_SIGNED/i.test(code);
      done({ state: "unreachable", detail: tls ? `TLS failed (${code}).` : `Cannot connect (${code || "network error"}).` });
    });
    if (body) req.write(body);
    req.end();
  });
}
