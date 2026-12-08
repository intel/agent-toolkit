// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

import type { RegisteredTool } from "@/lib/useRegisteredTools";

/** Under a tool picker: the chosen remote tools that use the user's own token. */
export default function ConnectionNote({ tools, selected }: { tools: RegisteredTool[]; selected: string[] }) {
  const personal = tools.filter((t) => t.credential && !t.credential.shared && selected.includes(t.skill)).map((t) => t.skill);
  if (!personal.length) return null;
  return (
    <p className="mt-1.5 text-xs text-muted-foreground">
      {personal.join(", ")} {personal.length > 1 ? "use" : "uses"} your own token: save it once on{" "}
      <a href="/connections" className="text-primary underline-offset-4 hover:underline">Connections</a>.
    </p>
  );
}
