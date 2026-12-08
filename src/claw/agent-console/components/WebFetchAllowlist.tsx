// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

// The web_fetch allowlist editor for the create and detail pages; the caller saves it.
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";

// One copy of the explanation, so the create form and the detail page can't
// describe the same field differently.
export function WebFetchAllowlistHint() {
  return (
    <p className="text-xs text-muted-foreground">
      Sites this agent may reach on the internet (ports 80 and 443), for its web_fetch tool.{" "}
      <strong>Until you add one, it reaches nothing</strong>: OpenShell, which supervises the
      sandbox, refuses every connection its policy does not allow, and this list is that policy.
      Adding a domain (e.g.{" "}
      <code className="rounded bg-muted px-1 py-0.5">github.com</code>) also allows its subdomains
      (e.g. <code className="rounded bg-muted px-1 py-0.5">api.github.com</code>) — no separate entry
      needed, at any depth. Every site (<code className="rounded bg-muted px-1 py-0.5">*</code>) or a whole
      top-level domain (<code className="rounded bg-muted px-1 py-0.5">*.com</code>) cannot be allowed:
      OpenShell reaches only the sites its policy names. Changes apply at once, without a restart.
    </p>
  );
}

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
