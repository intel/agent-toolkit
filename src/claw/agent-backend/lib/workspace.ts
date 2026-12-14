// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
// Client-supplied Agent spec fields, filtered the same way on create and patch.

// The Agent CRD's rule: relative paths of plain segments, no "." or "..".
const SAFE_KEY = /^[A-Za-z0-9._-]+(\/[A-Za-z0-9._-]+)*$/;
const MAX_KEY_LEN = 255;

// undefined when no map was sent; `{}` (replace with nothing) when every key was dropped.
export function sanitizeWorkspace(input: unknown): Record<string, string> | undefined {
  if (!input || typeof input !== "object" || Array.isArray(input)) return undefined;
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(input as Record<string, unknown>)) {
    const rel = String(k).replace(/^\/+/, "");
    if (typeof v !== "string" || rel.length > MAX_KEY_LEN || !SAFE_KEY.test(rel)) continue;
    if (rel.split("/").some((s) => s === "." || s === "..")) continue;
    out[rel] = v;
  }
  return out;
}

// A domain of two or more labels, the last not a number: OpenShell resolves only hosts a policy
// names and refuses "*", "**" and wildcard top-level domains, so neither every site nor "*.com".
const DOMAIN_RE = /^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$/;

/** An allowlist entry as a domain, or undefined; "*.x.com" is x.com, whose subdomains come with it. */
export function webDomain(entry: unknown): string | undefined {
  const d = String(entry).trim().toLowerCase().replace(/\.$/, "").replace(/^\*\*?\./, "");
  return DOMAIN_RE.test(d) ? d : undefined;
}

// Domains, deduplicated; undefined (leave alone) unless an array was sent. An entry that is no
// domain is refused, as OpenShell would refuse the agent's whole policy over it.
export function normalizeWebFetchAllowlist(input: unknown): string[] | undefined {
  if (!Array.isArray(input)) return undefined;
  const entries = input.map((d) => String(d).trim()).filter(Boolean);
  const bad = entries.filter((d) => !webDomain(d));
  if (bad.length) {
    throw Object.assign(new Error(`webFetchAllowlist: ${bad.map((d) => `'${d}'`).join(", ")} is not a domain such as `
      + "github.com. Each domain includes its subdomains; every site ('*') or a whole top-level domain ('*.com') "
      + "cannot be allowed"), { status: 400 });
  }
  return [...new Set(entries.map((d) => webDomain(d)!))];
}
