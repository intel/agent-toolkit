// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
// Is a connection's MCP server working with its keys? One MCP initialize (or, for SSE, the stream
// opening), sent from the backend. The URL is the user's, and this pod can reach in-cluster
// services, so: the host must resolve to public addresses only, the request is pinned to the
// address that was checked (a DNS answer that changes cannot redirect it, nor can a proxy),
// redirects are not followed, and time and size are capped. Key values go only into the request's headers; nothing
// here logs them, and no response body is returned beyond the server's name and version.
import http from "node:http";
import tls from "node:tls";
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
  if (status === 400) return { state: "error", httpStatus: status, detail: "The server rejected the request (HTTP 400): often a key in the wrong format, or the wrong transport." };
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

// Behind a corporate proxy the check goes out as OpenShell's agents do. The tunnel is opened to
// the checked address, not the name, so the proxy cannot resolve it somewhere else.
export interface CheckProxy { url?: URL; noProxy: string[] }
export function proxyFromEnv(env: NodeJS.ProcessEnv = process.env): CheckProxy {
  const noProxy = String(env.MCP_CHECK_NO_PROXY ?? "").split(",").map((h) => h.trim().toLowerCase()).filter(Boolean);
  try {
    const url = env.MCP_CHECK_HTTPS_PROXY ? new URL(env.MCP_CHECK_HTTPS_PROXY) : undefined;
    return { url: url?.protocol === "http:" ? url : undefined, noProxy };
  } catch { return { noProxy }; }
}
/** Does `host` skip the proxy? Names and their subdomains (`.example.com`, `example.com`), or `*`. */
export function bypassesProxy(host: string, noProxy: string[]): boolean {
  const h = host.toLowerCase();
  return noProxy.some((e) => e === "*" || h === e.replace(/^\./, "") || h.endsWith(e.startsWith(".") ? e : `.${e}`));
}

/** A socket to `address:port`, straight or through the proxy's CONNECT. */
function open(address: string, port: number, proxy: URL | undefined, timeoutMs: number): Promise<net.Socket> {
  if (!proxy) {
    return new Promise((resolve, reject) => {
      const s = net.connect({ host: address, port, timeout: timeoutMs });
      s.once("connect", () => { s.setTimeout(0); resolve(s); });
      s.once("timeout", () => { s.destroy(); reject(Object.assign(new Error("timeout"), { code: "ETIMEDOUT" })); });
      s.once("error", reject);
    });
  }
  const target = net.isIPv6(address) ? `[${address}]:${port}` : `${address}:${port}`;
  const auth = proxy.username
    ? { "proxy-authorization": `Basic ${Buffer.from(`${decodeURIComponent(proxy.username)}:${decodeURIComponent(proxy.password)}`).toString("base64")}` }
    : {};
  return new Promise((resolve, reject) => {
    const req = http.request({ host: proxy.hostname, port: proxy.port || 80, method: "CONNECT", path: target,
      headers: { host: target, ...auth }, timeout: timeoutMs, agent: false });
    req.once("connect", (res, socket) => {
      if (res.statusCode === 200) return resolve(socket);
      socket.destroy();
      reject(Object.assign(new Error("proxy"), { code: `PROXY_${res.statusCode}` }));
    });
    req.once("timeout", () => { req.destroy(); reject(Object.assign(new Error("timeout"), { code: "ETIMEDOUT" })); });
    req.once("error", (e: any) => reject(Object.assign(e, { code: `PROXY_${e?.code ?? "ERROR"}` })));
    req.end();
  });
}

/** `p`, or a rejection with code ETIMEDOUT after `ms`. */
export function withTimeout<T>(p: Promise<T>, ms: number): Promise<T> {
  let timer: NodeJS.Timeout | undefined;
  const late = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(Object.assign(new Error("timeout"), { code: "ETIMEDOUT" })), ms);
  });
  return Promise.race([p, late]).finally(() => clearTimeout(timer));
}

/** One check of `url` with `headers` (the keys, already formatted). Never throws. */
export async function probeMcp(url: string, transport: string, headers: Record<string, string>,
                               proxy: CheckProxy = proxyFromEnv()): Promise<ProbeResult> {
  const checkedAt = new Date().toISOString();
  let u: URL;
  try { u = new URL(url); } catch { return { state: "error", detail: "The URL is not valid.", checkedAt }; }
  if (u.protocol !== "https:") return { state: "blocked", detail: "Only https:// servers are checked.", checkedAt };
  const host = u.hostname.replace(/^\[|\]$/g, "");
  // One deadline for the whole check, the name lookup included.
  const deadline = Date.now() + TIMEOUT_MS;
  const noAnswer = { state: "unreachable" as const, detail: `No answer within ${TIMEOUT_MS / 1000}s.`, checkedAt };
  let addrs: { address: string; family: number }[];
  try {
    addrs = net.isIP(host) ? [{ address: host, family: net.isIP(host) }]
      : await withTimeout(dns.lookup(host, { all: true, verbatim: true }), TIMEOUT_MS);
  } catch (e: any) {
    if (e?.code === "ETIMEDOUT") return noAnswer;
    return { state: "unreachable", detail: `The host name does not resolve (${e?.code ?? "DNS error"}).`, checkedAt };
  }
  const left = deadline - Date.now();
  if (left <= 0) return noAnswer;
  if (!addrs.length || !addrs.every((a) => isPublicAddress(a.address))) {
    return { state: "blocked", detail: "The host resolves to a private or reserved address; agents cannot reach it either.", checkedAt };
  }
  const pinned = addrs[0].address;
  const port = Number(u.port || 443);
  const via = proxy.url && !bypassesProxy(host, proxy.noProxy) ? proxy.url : undefined;
  const started = Date.now();
  const body = transport === "sse" ? undefined : JSON.stringify({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "agent-console-check", version: "1" } },
  });
  return new Promise<ProbeResult>((resolve) => {
    let settled = false;
    const sockets: net.Socket[] = [];
    const done = (r: Omit<ProbeResult, "checkedAt">) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      for (const s of sockets) s.destroy();
      resolve({ ...r, latencyMs: Date.now() - started, checkedAt });
    };
    const timer = setTimeout(() => done({ state: noAnswer.state, detail: noAnswer.detail }), left);
    const failed = (e: any) => {
      const code = String(e?.code ?? "");
      if (code.startsWith("PROXY_")) return done({ state: "unreachable", detail: `The proxy refused the connection (${code.slice(6)}).` });
      const tls = /CERT|SSL|TLS|SELF_SIGNED|ERR_TLS/i.test(code);
      done({ state: "unreachable", detail: tls ? `TLS failed (${code}).` : `Cannot connect (${code || "network error"}).` });
    };
    open(pinned, port, via, left).then((raw) => {
      sockets.push(raw);
      if (settled) return;
      // TLS to the real name: the certificate must be the host's, whichever way the bytes went.
      const secure = tls.connect({ socket: raw, servername: net.isIP(host) ? undefined : host, ALPNProtocols: ["http/1.1"] });
      sockets.push(secure);
      secure.once("error", failed);
      const req = http.request({
        method: transport === "sse" ? "GET" : "POST",
        host, port, path: `${u.pathname}${u.search}`,
        createConnection: () => secure,
        headers: {
          ...headers,
          host: u.host,
          accept: transport === "sse" ? "text/event-stream" : "application/json, text/event-stream",
          ...(body ? { "content-type": "application/json", "content-length": Buffer.byteLength(body) } : {}),
        },
      }, (res) => {
        const status = res.statusCode ?? 0;
        const type = String(res.headers["content-type"] ?? "");
        // SSE never ends: its status and type are the answer.
        if (transport === "sse" || status >= 300) return done(classify(status, type, "", transport));
        let buf = "";
        res.setEncoding("utf8");
        res.on("data", (chunk: string) => {
          buf += chunk;
          // A streamed reply may never end: stop once a whole JSON-RPC message is there, or at the cap.
          const r = classify(status, type, buf.slice(0, MAX_BODY), transport);
          if (r.state !== "not-mcp" || buf.length > MAX_BODY) done(r);
        });
        res.on("end", () => done(classify(status, type, buf, transport)));
        res.on("error", () => done(classify(status, type, buf, transport)));
      });
      req.on("error", failed);
      if (body) req.write(body);
      req.end();
    }, failed);
  });
}
