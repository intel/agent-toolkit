// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

// The web_fetch allowlist editor for the create and detail pages; the caller saves it.
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";

// One copy of each explanation, so the create form and the detail page can't describe the
// same field differently: what may be entered, and what may not.
export const WEB_FETCH_HINT =
  "Websites the agent may open, e.g. github.com (its subdomains are included). Empty: no internet. " +
  "Not allowed: * , *.com, IP addresses or URLs. Changes apply at once.";
export const MODEL_HINT =
  "A gateway and one of the models it serves now. GenAI Gateway (LiteLLM) adds budgets and the " +
  "safety filter; AI Gateway goes to the model directly.";
export const GITHUB_TOKEN_HINT =
  "Optional: a GitHub token for this agent only. Blank uses the shared token. It is stored as a " +
  "secret and never shown again.";
export const TOOLS_DENY_HINT = "Tool names or patterns the agent may not call, e.g. github__list_issues or github__*.";
export const WORKSPACE_HINT = "A folder of files the agent starts with, e.g. AGENTS.md, SOUL.md, skills/<name>/SKILL.md.";

// As the API checks: a domain of two or more labels, the last not a number. OpenShell refuses
// "*", "**" and wildcard top-level domains; "*.x.com" is x.com, whose subdomains come with it.
const DOMAIN_RE = /^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$/;
const asDomain = (raw: string) => {
  const d = raw.trim().toLowerCase().replace(/\.$/, "").replace(/^\*\*?\./, "");
  return DOMAIN_RE.test(d) ? d : undefined;
};

export default function WebFetchAllowlist({
  domains, onChange,
}: { domains: string[]; onChange: (next: string[]) => void }) {
  const [d, setD] = useState("");
  const [problem, setProblem] = useState("");

  function add(raw: string) {
    if (!raw.trim()) return;
    const v = asDomain(raw);
    if (!v) {
      setProblem(`'${raw.trim()}' is not a domain such as github.com. Every site (*) or a whole top-level `
        + "domain (*.com) cannot be allowed: list each site.");
      return;
    }
    setProblem("");
    if (!domains.includes(v)) onChange([...domains, v]);
    setD("");
  }
  function remove(v: string) {
    onChange(domains.filter((x) => x !== v));
  }

  return (
    <>
      {domains.length > 0 && (
        <Table>
          <TableHeader><TableRow><TableHead>Domain</TableHead><TableHead /></TableRow></TableHeader>
          <TableBody>
            {domains.map((v) => (
              <TableRow key={v}>
                <TableCell>{asDomain(v) ? v : `${v} (not a domain: remove it)`}</TableCell>
                <TableCell>
                  <Button type="button" size="sm" variant="destructive" onClick={() => remove(v)}>Remove</Button>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      <div className="mt-2 flex gap-2">
        <Input
          type="text" placeholder="github.com" value={d}
          onChange={(e) => { setD(e.target.value); setProblem(""); }}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); add(d); } }}
          className="flex-1"
        />
        <Button type="button" variant="outline" onClick={() => add(d)}>+ Add domain</Button>
      </div>
      {problem && <p className="mt-2 text-xs text-destructive">{problem}</p>}
    </>
  );
}
