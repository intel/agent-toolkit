// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

import type { RegisteredTool } from "@/lib/useRegisteredTools";
import { useConnections } from "@/lib/useConnections";

/** Under a tool picker: the chosen tools that still need the user's keys, and where to add them. */
export default function ConnectionNote({ tools, selected }: { tools: RegisteredTool[]; selected: string[] }) {
  const { connections, loading } = useConnections();
  if (loading) return null;
  const have = new Set(connections.map((c) => c.tool));
  const missing = tools
    .filter((t) => t.credentials && !t.credentials.shared && selected.includes(t.skill) && !have.has(t.skill))
    .map((t) => t.skill);
  return (
    <p className="mt-1.5 text-xs text-muted-foreground">
      {missing.length > 0 && (
        <span className="text-destructive">
          {missing.join(", ")} {missing.length > 1 ? "need" : "needs"} your keys, and stays off until you add them.{" "}
        </span>
      )}
      Add your own MCP servers, or your keys for a tool, on{" "}
      <a href="/connections" className="text-primary underline-offset-4 hover:underline">Connections</a>.
    </p>
  );
}
