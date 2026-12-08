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
      needed. Changes apply at once, without a restart.
    </p>
  );
}

export default function WebFetchAllowlist({
  domains, onChange,
}: { domains: string[]; onChange: (next: string[]) => void }) {
  const [d, setD] = useState("");
  const openInternet = domains.includes("*");

  function add(raw: string) {
    // Lowercased and trimmed, as the proxy compares lowercase hosts.
    const v = raw.trim().toLowerCase();
    if (!v || domains.includes(v)) return;
    onChange([...domains, v]);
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
                <TableCell>{v === "*" ? "* (any public site)" : v}</TableCell>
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
          onChange={(e) => setD(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); add(d); } }}
          className="flex-1"
        />
        <Button type="button" variant="outline" onClick={() => add(d)}>+ Add domain</Button>
        {/* "*" is reachable in one click but never preselected: it is a
            deliberate widening to the whole internet, not a starting point. */}
        {!openInternet && (
          <Button type="button" variant="outline" onClick={() => add("*")}>Allow all (*)</Button>
        )}
      </div>
      {openInternet && (
        <p className="mt-2 text-xs text-destructive">
          <strong>*</strong> lets this agent fetch any public site on the internet. OpenShell still
          blocks private, loopback and link-local addresses, so the cluster&apos;s own services stay
          out of reach. Prefer listing the domains the agent actually needs.
        </p>
      )}
    </>
  );
}
