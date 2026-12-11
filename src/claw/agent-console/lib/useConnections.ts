// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

import { useCallback, useEffect, useState } from "react";

export interface ConnectionKey { key: string; header: string; style: "bearer" | "header" }

// A user's connection, as GET /api/connections returns it: key names only, never values.
export interface Connection {
  name: string;
  tool: string;   // the skill agents select
  server?: { url: string; transport: string; keys: ConnectionKey[] };  // own server; else a registered tool's keys
  keys: string[];
  updatedAt: string;
  usedBy: string[];
}

export function useConnections() {
  const [connections, setConnections] = useState<Connection[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const reload = useCallback(async () => {
    try {
      const res = await fetch("/api/connections", { cache: "no-store" });
      const data = await res.json();
      if (!res.ok) throw new Error(data?.error || `HTTP ${res.status}`);
      setConnections(data.connections ?? []);
      setError("");
    } catch (e: any) {
      setError(String(e?.message ?? e));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { reload(); }, [reload]);
  return { connections, loading, error, reload };
}
