// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, KeyRound, Plug, RefreshCw, XCircle } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import InfoTip from "@/components/InfoTip";
import SecretInput from "@/components/SecretInput";
import { useConnections, type Connection } from "@/lib/useConnections";
import { useRegisteredTools, type RegisteredTool } from "@/lib/useRegisteredTools";

const NAME_RE = /^[a-z0-9]([-a-z0-9]{0,21}[a-z0-9])?$/;
const KEY_RE = /^[A-Z][A-Z0-9_]{0,62}$/;
const HEADER_RE = /^[A-Za-z0-9-]{1,64}$/;
const RESERVED_HEADERS = ["host", "content-length", "content-type", "transfer-encoding", "connection",
  "keep-alive", "upgrade", "te", "trailer", "expect", "cookie"];

async function call(method: string, path: string, body?: unknown) {
  const res = await fetch(path, {
    method, cache: "no-store",
    ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data?.error || `HTTP ${res.status}`);
  return data;
}

const restartNote = (n: number) => (n ? `; ${n} agent(s) restart to use it` : "");

/** One value box per key; only filled ones are sent. */
function ValueInputs({ keys, values, setValues, replacing }: {
  keys: { key: string; description?: string }[]; values: Record<string, string>;
  setValues: (v: Record<string, string>) => void; replacing: boolean;
}) {
  return (
    <div className="space-y-2">
      {keys.map((k) => (
        <div key={k.key} className="flex flex-wrap items-center gap-2">
          <span className="flex w-48 shrink-0 items-center font-mono text-xs">
            {k.key}{k.description && <InfoTip>{k.description}</InfoTip>}
          </span>
          <div className="min-w-[260px] max-w-md flex-1">
            <SecretInput value={values[k.key] ?? ""} onChange={(v) => setValues({ ...values, [k.key]: v })}
              placeholder={replacing ? "new value (blank keeps the saved one)" : "value"} />
          </div>
        </div>
      ))}
    </div>
  );
}

function filled(values: Record<string, string>) {
  return Object.fromEntries(Object.entries(values).filter(([, v]) => v.trim()));
}

// POST /api/connections/:name/check: is the server working with the saved keys?
interface Check {
  state: "ok" | "auth" | "unreachable" | "blocked" | "not-mcp" | "error";
  detail: string;
  httpStatus?: number;
  server?: { name: string; version: string };
  latencyMs?: number;
  checkedAt: string;
}
const CHECK_LABEL: Record<Check["state"], string> = {
  ok: "Working", auth: "Key rejected", unreachable: "Can't reach", blocked: "Blocked",
  "not-mcp": "Not an MCP server", error: "Not working",
};

/** A status badge and a re-check button. Checks once when shown (the API keeps a result a
 *  minute), and again on click. `version` changes after a save, so new keys are re-checked. */
function ConnectionStatus({ name, version }: { name: string; version: string }) {
  const [check, setCheck] = useState<Check | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const run = useCallback(async (force: boolean) => {
    setBusy(true); setErr("");
    try { setCheck(await call("POST", `/api/connections/${encodeURIComponent(name)}/check`, { force })); }
    catch (e: any) { setErr(String(e?.message ?? e)); }
    finally { setBusy(false); }
  }, [name]);
  // First show: a recent result will do. After a save (`version` changes): check the new keys now.
  const shown = useRef("");
  useEffect(() => {
    run(shown.current !== "" && shown.current !== version);
    shown.current = version || "-";
  }, [run, version]);

  const ok = check?.state === "ok";
  const tone = !check ? "text-muted-foreground" : ok ? "text-success" : check.state === "not-mcp" ? "text-warning" : "text-destructive";
  const when = check ? new Date(check.checkedAt).toLocaleTimeString() : "";
  const tip = check
    ? `${check.detail}${check.httpStatus ? ` (HTTP ${check.httpStatus})` : ""}${check.latencyMs != null ? ` · ${check.latencyMs} ms` : ""} · checked ${when}`
    : err || "Checking…";
  return (
    <span className={`inline-flex items-center gap-1 text-xs ${tone}`} title={tip}>
      {busy && !check ? null : ok ? <CheckCircle2 size={13} /> : check ? <XCircle size={13} /> : <AlertTriangle size={13} />}
      <span>{busy && !check ? "Checking…" : check ? CHECK_LABEL[check.state] : err ? "Check failed" : ""}</span>
      {ok && check?.server?.name && <span className="text-muted-foreground">· {check.server.name}{check.server.version ? ` ${check.server.version}` : ""}</span>}
      {check && !ok && <span className="text-muted-foreground">· {check.detail}</span>}
      {!check && err && <span className="text-muted-foreground">· {err}</span>}
      <button type="button" onClick={() => run(true)} disabled={busy} aria-label={`Check ${name} again`}
        title="Check again" className="ml-0.5 rounded p-0.5 text-muted-foreground hover:text-foreground disabled:opacity-40">
        <RefreshCw size={12} className={busy ? "animate-spin" : ""} />
      </button>
    </span>
  );
}

function UsedBy({ c }: { c?: Connection }) {
  if (!c) return null;
  return (
    <p className="text-xs text-muted-foreground">
      {c.updatedAt && <>Saved {new Date(c.updatedAt).toLocaleString()}. </>}
      {c.usedBy.length ? <>Used by {c.usedBy.join(", ")}.</> : "No agent uses it yet."}
    </p>
  );
}

/** A registered tool that needs each user's keys: save, replace or remove them. */
function ToolKeys({ t, c, onChanged }: { t: RegisteredTool; c?: Connection; onChanged: (m: string) => void }) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const keys = t.credentials?.keys ?? [];

  async function run(fn: () => Promise<any>, what: string) {
    setBusy(true); setErr("");
    try { const d = await fn(); setValues({}); onChanged(`${t.skill}: ${what}${restartNote(d?.agentsUpdated ?? 0)}`); }
    catch (e: any) { setErr(String(e?.message ?? e)); }
    finally { setBusy(false); }
  }
  const save = () => run(() => c
    ? call("PATCH", `/api/connections/${encodeURIComponent(t.skill)}`, { values: filled(values) })
    : call("POST", "/api/connections", { name: t.skill, values: filled(values) }), c ? "replaced" : "saved");
  const remove = () => {
    if (confirm(`Remove your keys for ${t.skill}? Agents with it lose the tool until you add them again.`)) {
      run(() => call("DELETE", `/api/connections/${encodeURIComponent(t.skill)}`), "removed");
    }
  };
  const ready = c ? Object.keys(filled(values)).length > 0 : keys.every((k) => values[k.key]?.trim());

  return (
    <div className="space-y-2 border-b border-border py-4 last:border-b-0">
      <div className="flex items-center gap-2">
        <KeyRound size={14} className="text-muted-foreground" />
        <span className="text-sm font-medium">{t.skill}</span>
        {t.description && <InfoTip>{t.description}</InfoTip>}
        {c ? <Badge variant="success">connected</Badge> : <Badge variant="warning">not connected</Badge>}
        {c && <ConnectionStatus name={c.name} version={c.updatedAt} />}
      </div>
      {t.credentials?.help && <p className="text-xs text-muted-foreground">{t.credentials.help}</p>}
      <ValueInputs keys={keys} values={values} setValues={setValues} replacing={!!c} />
      <div className="flex gap-2">
        <Button size="sm" disabled={busy || !ready} onClick={save}>{c ? "Replace" : "Save"}</Button>
        {c && <Button size="sm" variant="destructive" disabled={busy} onClick={remove}>Remove</Button>}
      </div>
      <UsedBy c={c} />
      {err && <p className="text-xs text-destructive">{err}</p>}
    </div>
  );
}

/** The user's own server: its address and keys, replace the values, or delete it. */
function OwnServer({ c, onChanged }: { c: Connection; onChanged: (m: string) => void }) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const s = c.server!;

  async function run(fn: () => Promise<any>, what: string) {
    setBusy(true); setErr("");
    try { const d = await fn(); setValues({}); setEditing(false); onChanged(`${c.name}: ${what}${restartNote(d?.agentsUpdated ?? 0)}`); }
    catch (e: any) { setErr(String(e?.message ?? e)); }
    finally { setBusy(false); }
  }
  const remove = () => {
    const users = c.usedBy.length ? ` It is taken off ${c.usedBy.join(", ")}.` : "";
    if (confirm(`Delete connection ${c.name}?${users}`)) {
      run(() => call("DELETE", `/api/connections/${encodeURIComponent(c.name)}`), "deleted");
    }
  };

  return (
    <div className="space-y-2 border-b border-border py-4 last:border-b-0">
      <div className="flex flex-wrap items-center gap-2">
        <Plug size={14} className="text-muted-foreground" />
        <span className="text-sm font-medium">{c.name}</span>
        <ConnectionStatus name={c.name} version={c.updatedAt} />
        <span className="text-xs text-muted-foreground">{s.url} · {s.transport}</span>
        <div className="ml-auto flex gap-2">
          <Button size="sm" variant="outline" disabled={busy} onClick={() => setEditing(!editing)}>
            {editing ? "Cancel" : "Replace values"}
          </Button>
          <Button size="sm" variant="destructive" disabled={busy} onClick={remove}>Delete</Button>
        </div>
      </div>
      <div className="flex flex-wrap gap-1.5">
        {s.keys.map((k) => (
          <span key={k.key} className="rounded-md border border-border bg-background px-2 py-0.5 font-mono text-[11px]">
            {k.key} → {k.header}{k.style === "bearer" ? " (Bearer)" : ""}
          </span>
        ))}
      </div>
      {editing && (
        <div className="space-y-2 rounded-md border border-dashed border-border p-3">
          <ValueInputs keys={s.keys} values={values} setValues={setValues} replacing />
          <Button size="sm" disabled={busy || !Object.keys(filled(values)).length}
            onClick={() => run(() => call("PATCH", `/api/connections/${encodeURIComponent(c.name)}`, { values: filled(values) }), "replaced")}>
            Save
          </Button>
        </div>
      )}
      <UsedBy c={c} />
      {err && <p className="text-xs text-destructive">{err}</p>}
    </div>
  );
}

type KeyRow = { key: string; header: string; style: "bearer" | "header"; value: string };
const firstKey = (): KeyRow => ({ key: "", header: "Authorization", style: "bearer", value: "" });

/** Add an own server: name, address, the keys it expects (each in its header) and their values. */
function NewServer({ taken, onChanged }: { taken: string[]; onChanged: (m: string) => void }) {
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [transport, setTransport] = useState("streamable-http");
  const [rows, setRows] = useState<KeyRow[]>([firstKey()]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const set = (i: number, patch: Partial<KeyRow>) => setRows(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));

  function problem(): string {
    if (!NAME_RE.test(name)) return "Name: lowercase letters, digits and '-', up to 23 (e.g. jira).";
    if (taken.includes(name)) return `'${name}' is already a tool's or connection's name.`;
    if (/[?&](api[_-]?key|key|token|secret|password|auth|access[_-]?token)=/i.test(url)) {
      return "The URL looks like it holds a key: the agent can read the URL. Put the key under Keys instead.";
    }
    if (!/^https:\/\/[^/\s]+\.[a-z]{2,63}(:\d+)?(\/\S*)?$/i.test(url.trim()) || /^https:\/\/[^/:]*\.(svc|local|internal|localhost)([:/]|$)/i.test(url.trim()) || /[${}"'<>`|^\\]/.test(url)) return "URL: an https:// address on a public host name.";
    for (const r of rows) {
      if (!KEY_RE.test(r.key)) return `Key '${r.key}': upper-case letters, digits and '_', e.g. JIRA_TOKEN.`;
      if (!HEADER_RE.test(r.header)) return `Key ${r.key}: the header is letters, digits and '-'.`;
      const h = r.header.toLowerCase();
      if (RESERVED_HEADERS.includes(h) || h.startsWith("proxy-")) return `Key ${r.key}: header ${r.header} cannot carry a key.`;
      if (!r.value.trim()) return `Key ${r.key} has no value.`;
    }
    return "";
  }

  async function add() {
    const p = problem();
    if (p) { setErr(p); return; }
    setBusy(true); setErr("");
    try {
      await call("POST", "/api/connections", {
        name, server: { url: url.trim(), transport, keys: rows.map(({ key, header, style }) => ({ key, header, style })) },
        values: Object.fromEntries(rows.map((r) => [r.key, r.value])),
      });
      setName(""); setUrl(""); setRows([firstKey()]);
      onChanged(`${name}: added; tick it under MCP server tools on an agent to use it`);
    } catch (e: any) {
      setErr(String(e?.message ?? e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3 rounded-md border border-dashed border-border p-3">
      <div className="flex flex-wrap gap-3">
        <div>
          <div className="mb-1.5 flex items-center"><Label className="mb-0">Name</Label>
            <InfoTip>Short, e.g. jira. Agents see it as u-&lt;you&gt;-&lt;name&gt;.</InfoTip></div>
          <Input value={name} onChange={(e) => setName(e.target.value.toLowerCase())} placeholder="jira" className="w-44" />
        </div>
        <div className="min-w-[280px] flex-1">
          <div className="mb-1.5 flex items-center"><Label className="mb-0">MCP server URL</Label>
            <InfoTip>
              The server&apos;s https:// address on the internet, e.g. https://mcp.example.com/mcp. The URL is
              not secret: the agent can read it. Put tokens under Keys, never in the URL.
            </InfoTip></div>
          <Input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://mcp.example.com/mcp" />
        </div>
        <div>
          <div className="mb-1.5 flex items-center"><Label className="mb-0">Transport</Label>
            <InfoTip>How the server streams: streamable HTTP (most new servers) or SSE.</InfoTip></div>
          <select value={transport} onChange={(e) => setTransport(e.target.value)} aria-label="Transport"
            className="h-9 rounded-md border border-border bg-background px-2 text-sm">
            <option value="streamable-http">streamable-http</option>
            <option value="sse">sse</option>
          </select>
        </div>
      </div>
      <div>
        <div className="mb-1.5 flex items-center"><Label className="mb-0">Keys</Label>
          <InfoTip>
            What the server expects, from its docs: a name for each key, the header it goes in, and
            whether it is sent as &quot;Bearer &lt;value&gt;&quot; or as it is. Values are never shown again.
          </InfoTip></div>
        <div className="space-y-2">
          {rows.map((r, i) => (
            <div key={i} className="flex flex-wrap items-center gap-2">
              <Input placeholder="KEY, e.g. JIRA_TOKEN" value={r.key} aria-label="Key"
                onChange={(e) => set(i, { key: e.target.value.toUpperCase() })} className="w-52 font-mono" />
              <span className="text-xs text-muted-foreground">in header</span>
              <Input placeholder="Authorization" value={r.header} aria-label="Header"
                onChange={(e) => set(i, { header: e.target.value })} className="w-40" />
              <select value={r.style} onChange={(e) => set(i, { style: e.target.value as KeyRow["style"] })}
                aria-label="Value format" className="h-9 rounded-md border border-border bg-background px-2 text-sm">
                <option value="bearer">Bearer &lt;value&gt;</option>
                <option value="header">&lt;value&gt; as is</option>
              </select>
              <div className="min-w-[220px] flex-1">
                <SecretInput value={r.value} onChange={(v) => set(i, { value: v })} placeholder="value" />
              </div>
              {rows.length > 1 && (
                <Button size="sm" variant="ghost" onClick={() => setRows(rows.filter((_, j) => j !== i))}>Remove</Button>
              )}
            </div>
          ))}
          {rows.length < 8 && (
            <Button size="sm" variant="outline" onClick={() => setRows([...rows, { key: "", header: "", style: "header", value: "" }])}>
              + Key
            </Button>
          )}
        </div>
      </div>
      {err && <p className="text-xs text-destructive">{err}</p>}
      <Button disabled={busy || !name || !url} onClick={add}>{busy ? "Adding…" : "Add server"}</Button>
    </div>
  );
}

export default function ConnectionsPage() {
  const { connections, loading, error, reload } = useConnections();
  const { tools, loading: toolsLoading, error: toolsError } = useRegisteredTools();
  const [note, setNote] = useState("");
  const changed = (m: string) => { setNote(m); reload(); };

  const needKeys = tools.filter((t) => t.credentials && !t.credentials.shared && !t.owner);
  const own = connections.filter((c) => c.server);
  const taken = [...tools.map((t) => t.skill), ...connections.map((c) => c.name)];

  return (
    <div className="space-y-4">
      <h1 className="flex items-center text-lg font-semibold">
        Connections
        <InfoTip>
          Remote MCP servers and the keys they need. Add your own server here and it shows up as a tool
          when you create or edit an agent; delete it and it is taken off your agents. Keys are kept as
          a Kubernetes Secret &lt;you&gt;-&lt;name&gt; in your namespace and never shown again. Agents never
          see them: OpenShell adds them only to requests to that server.
        </InfoTip>
      </h1>
      {(error || toolsError) && (
        <div className="flex items-center gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
          <AlertTriangle size={14} /> {error || toolsError}
        </div>
      )}
      {note && (
        <div className="flex items-center gap-2 rounded-md border border-success/30 bg-success/10 px-3 py-2 text-sm text-success">
          <CheckCircle2 size={14} /> {note}
        </div>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Your MCP servers<InfoTip>Servers you added. Each is a tool only you and your agents see.</InfoTip></CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {loading ? <p className="text-sm text-muted-foreground">Loading…</p>
            : own.length === 0 ? <p className="text-sm text-muted-foreground">None yet.</p>
            : <div>{own.map((c) => <OwnServer key={c.name} c={c} onChanged={changed} />)}</div>}
          <NewServer taken={taken} onChanged={changed} />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Your keys for platform tools<InfoTip>Tools the platform offers that each user signs in to with their own key.</InfoTip></CardTitle>
        </CardHeader>
        <CardContent className="pt-0">
          {toolsLoading ? <p className="py-4 text-sm text-muted-foreground">Loading…</p>
            : needKeys.length === 0 ? <p className="py-2 text-sm text-muted-foreground">None right now.</p>
            : needKeys.map((t) => (
              <ToolKeys key={t.skill} t={t} c={connections.find((c) => !c.server && c.tool === t.skill)} onChanged={changed} />
            ))}
        </CardContent>
      </Card>
    </div>
  );
}
