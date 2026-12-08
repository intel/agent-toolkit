// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, KeyRound } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import InfoTip from "@/components/InfoTip";
import SecretInput from "@/components/SecretInput";

// GET /api/connections: one row per remote tool; a token is never returned.
interface Connection {
  skill: string;
  description: string;
  help: string;
  shared: boolean;
  connected: boolean;
  updatedAt: string;
}

async function call(path: string, init?: RequestInit) {
  const res = await fetch(path, { cache: "no-store", ...init });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data?.error || `HTTP ${res.status}`);
  return data;
}

function Row({ c, onChanged }: { c: Connection; onChanged: (msg: string) => void }) {
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const run = async (method: "POST" | "DELETE") => {
    setBusy(true);
    setErr("");
    try {
      const data = await call(`/api/connections/${encodeURIComponent(c.skill)}`, {
        method,
        headers: { "Content-Type": "application/json" },
        ...(method === "POST" ? { body: JSON.stringify({ token }) } : {}),
      });
      setToken("");
      const n = data?.agentsUpdated ?? 0;
      onChanged(`${c.skill}: ${method === "POST" ? "saved" : "removed"}${n ? `; ${n} agent(s) restart to use it` : ""}`);
    } catch (e: any) {
      setErr(String(e?.message ?? e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-2 border-b border-border py-4 last:border-b-0">
      <div className="flex items-center gap-2">
        <KeyRound size={14} className="text-muted-foreground" />
        <span className="text-sm font-medium">{c.skill}</span>
        {c.description && <InfoTip>{c.description}</InfoTip>}
        {c.shared ? (
          <Badge variant="muted">provided by the platform</Badge>
        ) : c.connected ? (
          <Badge variant="success">connected</Badge>
        ) : (
          <Badge variant="warning">not connected</Badge>
        )}
        {c.connected && !c.shared && c.updatedAt && (
          <span className="text-xs text-muted-foreground">saved {new Date(c.updatedAt).toLocaleString()}</span>
        )}
      </div>
      {!c.shared && (
        <div className="flex flex-wrap items-center gap-2">
          <div className="w-full max-w-md">
            <SecretInput value={token} onChange={setToken}
              placeholder={c.connected ? "New token to replace the saved one" : "Token"} />
          </div>
          <Button size="sm" disabled={busy || !token.trim()} onClick={() => run("POST")}>
            {c.connected ? "Replace" : "Save"}
          </Button>
          {c.connected && (
            <Button size="sm" variant="destructive" disabled={busy} onClick={() => run("DELETE")}>
              Remove
            </Button>
          )}
        </div>
      )}
      {c.help && !c.shared && <p className="text-xs text-muted-foreground">{c.help}</p>}
      {err && <p className="text-xs text-destructive">{err}</p>}
    </div>
  );
}

export default function ConnectionsPage() {
  const [rows, setRows] = useState<Connection[] | null>(null);
  const [err, setErr] = useState("");
  const [note, setNote] = useState("");

  const load = useCallback(async () => {
    try {
      setRows((await call("/api/connections")).connections ?? []);
      setErr("");
    } catch (e: any) {
      setErr(String(e?.message ?? e));
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  return (
    <div className="space-y-4">
      <h1 className="flex items-center text-lg font-semibold">
        Connections
        <InfoTip>
          Your tokens for remote tools, e.g. GitHub. Saved once, used by every agent of yours with that
          tool. Agents never see a token: OpenShell adds it to their requests to that server only.
          It cannot be shown again, only replaced or removed.
        </InfoTip>
      </h1>
      {err && (
        <div className="flex items-center gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
          <AlertTriangle size={14} /> {err}
        </div>
      )}
      {note && (
        <div className="flex items-center gap-2 rounded-md border border-success/30 bg-success/10 px-3 py-2 text-sm text-success">
          <CheckCircle2 size={14} /> {note}
        </div>
      )}
      <Card>
        <CardContent className="pt-2">
          {rows === null ? (
            <p className="py-4 text-sm text-muted-foreground">Loading…</p>
          ) : rows.length === 0 ? (
            <p className="py-4 text-sm text-muted-foreground">No remote tools are set up on this platform.</p>
          ) : (
            rows.map((c) => <Row key={c.skill} c={c} onChanged={(m) => { setNote(m); load(); }} />)
          )}
        </CardContent>
      </Card>
    </div>
  );
}
