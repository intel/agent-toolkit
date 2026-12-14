// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
// Kubernetes access: create, patch, delete and read Agent, AgentGrant and Tool resources. The agent
// operator does all reconciliation; authorization is decided by the routes (authz.ts), not here.
import { probeMcp, type ProbeResult } from "./probe.js";
import * as k8s from "@kubernetes/client-node";
import { ownerNamespace } from "./identity.js";
import { expandCaps } from "./capabilities.js";
import { gatewayConfig, gatewayModelProblem, listGateways } from "./models.js";

const GROUP = "intel-stack.io";
const VERSION = "v1alpha1";
const PLURAL = "agents";
const GRANT_PLURAL = "agentgrants";
const MANAGED = { "app.kubernetes.io/managed-by": "agent-backend" };
const MERGE_PATCH = k8s.setHeaderOptions("Content-Type", k8s.PatchStrategy.MergePatch);

// In a pod, always the ServiceAccount: a stray KUBECONFIG must not swap the API identity.
export function config(): k8s.KubeConfig {
  const kc = new k8s.KubeConfig();
  if (process.env.KUBERNETES_SERVICE_HOST) kc.loadFromCluster();
  else kc.loadFromDefault();
  return kc;
}

let kc: k8s.KubeConfig | null = null;
const customObjects = () => (kc ??= config()).makeApiClient(k8s.CustomObjectsApi);
const coreApi = () => (kc ??= config()).makeApiClient(k8s.CoreV1Api);

// The API status of a failed call: HTTP code, Status reason and message.
export function apiError(e: any): { code: number; reason: string; message: string } {
  let body = e?.body;
  if (typeof body === "string") {
    try { body = JSON.parse(body); } catch { body = {}; }
  }
  return { code: Number(e?.code ?? body?.code ?? 0), reason: body?.reason ?? "", message: body?.message ?? e?.message ?? String(e) };
}

// ── Optimistic concurrency: metadata.resourceVersion in a merge patch makes a stale write a 409 ──
export class ConflictError extends Error {
  status = 409;
  constructor(kind: string, name: string) {
    super(`conflict: ${kind} '${name}' was modified by another writer since you read it; re-read it and re-apply your change`);
  }
}

export function resourceVersionOf(obj: any): string {
  return obj?.metadata?.resourceVersion ?? "";
}

async function patchAgent(namespace: string, name: string, spec: any, resourceVersion: string | undefined, what: string) {
  const body = { spec, ...(resourceVersion ? { metadata: { resourceVersion } } : {}) };
  try {
    return await customObjects().patchNamespacedCustomObject(
      { group: GROUP, version: VERSION, namespace, plural: PLURAL, name, body }, MERGE_PATCH);
  } catch (e: any) {
    const { code, reason, message } = apiError(e);
    if (code === 409 && (reason === "Conflict" || !reason)) throw new ConflictError("agent", name);
    throw Object.assign(new Error(`patch ${what} failed: ${message}`), { status: code >= 400 && code < 500 ? code : 500 });
  }
}

// ── Tools ────────────────────────────────────────────────────────────────────
export interface ToolEntry {
  skill: string;
  aliasSkills: string[];
  requiresIdentity: boolean;
  alwaysOn: boolean;
  allowedRoles: string[];
  description: string;
  // A remote MCP server's keys: each user's own connection, or one Secret shared by all.
  credentials?: { shared: boolean; help: string; keys: { key: string; description: string }[] };
  // The user whose own connection this Tool is; only they see it.
  owner?: string;
}

const strings = (v: unknown) => (Array.isArray(v) ? v.filter((x) => typeof x === "string" && x).map(String) : []);

// Registered Tools only (the operator rejects conflicting or off-cluster ones); no URLs.
export async function listRegisteredTools(): Promise<ToolEntry[]> {
  const res: any = await customObjects().listClusterCustomObject({ group: GROUP, version: VERSION, plural: "tools" });
  return (res?.items ?? [])
    .filter((t: any) => t?.spec?.skill && t?.status?.phase === "Registered")
    .map((t: any) => ({
      skill: String(t.spec.skill),
      aliasSkills: strings(t.spec.aliasSkills),
      requiresIdentity: !!t.spec.requiresIdentity,
      alwaysOn: !!t.spec.alwaysOn,
      allowedRoles: strings(t.spec.allowedRoles),
      description: typeof t.spec.description === "string" ? t.spec.description : "",
      ...(typeof t.spec.owner === "string" && t.spec.owner ? { owner: t.spec.owner } : {}),
      ...(t.spec.credentials ? { credentials: {
        shared: !!t.spec.credentials.secretRef,
        help: typeof t.spec.credentials.help === "string" ? t.spec.credentials.help : "",
        keys: (Array.isArray(t.spec.credentials.keys) ? t.spec.credentials.keys : [])
          .filter((k: any) => typeof k?.key === "string")
          .map((k: any) => ({ key: k.key, description: typeof k.description === "string" ? k.description : "" })),
      } } : {}),
    }));
}

const badRequest = (message: string): never => {
  throw Object.assign(new Error(message), { status: 400 });
};

// ── Agents ───────────────────────────────────────────────────────────────────
// agent-<username>-<name>: the agent's own namespace (its Agent lives in user-<username>).
export function agentNamespace(username: string, name: string): string {
  return `agent-${username}-${name}`;
}

export interface AgentRow {
  name: string;
  namespace: string;
  owner: string;
  ownerUsername: string;
  skills: string[];
  runtime: string;
  desiredState: string;
  phase: string;
  suspendReason: string;
  lastActivity: string;
  memoryRef: string;
  age: string;
  podReady: boolean | null; // null while suspended
  restarting: boolean; // a settings change restarts it (PodReady False, reason Restarting)
  deleting: boolean;   // deleted; its sandbox and data are still being removed
}

const condition = (obj: any, type: string) => (obj?.status?.conditions ?? []).find((c: any) => c?.type === type);

function toRow(obj: any): AgentRow {
  const spec = obj.spec || {};
  const status = obj.status || {};
  const desiredState = spec.desiredState ?? "Running";
  return {
    name: obj.metadata?.name ?? "",
    namespace: obj.metadata?.namespace ?? "",
    owner: spec.owner?.principal ?? "",
    ownerUsername: spec.owner?.username ?? "",
    skills: spec.skills ?? [],
    runtime: harnessOf(spec),
    desiredState,
    phase: status.phase ?? "Unknown",
    suspendReason: status.suspendReason ?? "",
    lastActivity: status.lastActivity ?? "",
    memoryRef: status.memoryRef ?? "",
    age: obj.metadata?.creationTimestamp ?? "",
    podReady: desiredState === "Running" ? condition(obj, "PodReady")?.status === "True" : null,
    restarting: desiredState === "Running" && condition(obj, "PodReady")?.reason === "Restarting",
    deleting: !!obj.metadata?.deletionTimestamp,
  };
}

// Cluster-wide and unfiltered: only for the scoped views below.
async function listAgents(): Promise<AgentRow[]> {
  const res: any = await customObjects().listClusterCustomObject({ group: GROUP, version: VERSION, plural: PLURAL });
  return (res?.items ?? []).map(toRow);
}

export async function getAgent(namespace: string, name: string): Promise<any> {
  return customObjects().getNamespacedCustomObject({ group: GROUP, version: VERSION, namespace, plural: PLURAL, name });
}

async function backendNamespaceOf(namespace: string, name: string): Promise<string> {
  const username = (await getAgent(namespace, name))?.spec?.owner?.username;
  if (!username) throw new Error(`agent '${name}' has no spec.owner.username`);
  return agentNamespace(username, name);
}

export async function setDesiredState(namespace: string, name: string, desired: "Running" | "Suspended", rv?: string) {
  return patchAgent(namespace, name, { desiredState: desired }, rv, "desiredState");
}

export async function deleteAgent(namespace: string, name: string): Promise<void> {
  await customObjects().deleteNamespacedCustomObject({ group: GROUP, version: VERSION, namespace, plural: PLURAL, name });
}

export interface CapabilitiesPatch {
  skills?: string[];
  tools?: { name: string; url: string }[];
  toolsDeny?: string[];
  workspace?: Record<string, string>; // replaces the whole map
  webFetchAllowlist?: string[];
}

export async function patchAgentCapabilities(namespace: string, name: string, patch: CapabilitiesPatch, rv?: string) {
  const spec = Object.fromEntries(Object.entries(patch).filter(([, v]) => v !== undefined));
  return patchAgent(namespace, name, spec, rv, "capabilities");
}

// Credentials live in per-agent Secrets the Agent only references. Each new value gets a new
// name, so the reference changes and the operator re-renders; the older Secrets are pruned.
async function writeAgentSecret(ns: string, agent: string, prefix: string, data: Record<string, string>): Promise<string> {
  const name = `${prefix}-${Date.now().toString(36)}`;
  await coreApi().createNamespacedSecret({
    namespace: ns,
    body: { metadata: { name, namespace: ns, labels: { "intel-stack.io/agent": agent, ...MANAGED } }, type: "Opaque", stringData: data },
  });
  return name;
}

// Only Secrets this backend wrote: the operator's own carry no managed-by=agent-backend label.
async function pruneAgentSecrets(ns: string, agent: string, prefix: string, keep: string): Promise<void> {
  let items: k8s.V1Secret[] = [];
  try {
    items = (await coreApi().listNamespacedSecret({
      namespace: ns, labelSelector: `intel-stack.io/agent=${agent},app.kubernetes.io/managed-by=agent-backend`,
    })).items;
  } catch (e) {
    console.warn(JSON.stringify({ level: "warn", msg: "secret prune: list failed", ns, err: apiError(e).message }));
    return;
  }
  for (const name of items.map((s) => s.metadata?.name ?? "")) {
    if (!name || name === keep || !name.startsWith(prefix)) continue;
    await coreApi().deleteNamespacedSecret({ name, namespace: ns }).catch((e) =>
      console.warn(JSON.stringify({ level: "warn", msg: "secret prune: delete failed", ns, name, err: apiError(e).message })));
  }
}

export interface ModelFields { provider?: string; id?: string; name?: string; baseUrl?: string; contextWindow?: number }

const modelSpecOf = (m: ModelFields) =>
  Object.fromEntries(Object.entries({
    provider: m.provider, id: m.id, name: m.name, baseUrl: m.baseUrl,
    contextWindow: Number.isInteger(m.contextWindow) && m.contextWindow! > 0 ? m.contextWindow : undefined,
  }).filter(([, v]) => v));

/** An agent's model: one of the cluster's gateways, no base URL or key. The sandbox reaches models
 *  only through the cluster's gateways, which hold any key. */
export function validateGatewayModel(model: ModelFields, apiKey?: string): void {
  if (model.baseUrl || apiKey) {
    badRequest("agents use the cluster's model gateway: a model base URL or API key is not supported");
  }
  const gateways = gatewayConfig().map((g) => g.name);
  if (model.provider && gateways.length && !gateways.includes(model.provider)) {
    badRequest(`agents use model provider ${gateways.join(" or ")}, not '${model.provider}'`);
  }
}

/** The merge patch for a model edit, and the model the agent then runs. A merge patch keeps fields
 *  it does not name: a new model without a size must not keep the old one's, which may be more
 *  than the new model serves. */
export function modelChange(current: ModelFields | undefined, model: ModelFields): { patch: any; effective: ModelFields } {
  const patch: any = modelSpecOf(model);
  const { contextWindow, ...rest }: ModelFields = { ...(current ?? {}), ...patch };
  if ((patch.id || patch.provider) && !patch.contextWindow && current?.contextWindow) {
    return { patch: { ...patch, contextWindow: null }, effective: rest };
  }
  return { patch, effective: contextWindow ? { ...rest, contextWindow } : rest };
}

/** An agent's model must be one its gateway serves now, with room for an agent. */
export async function checkServedModel(model: ModelFields): Promise<void> {
  const problem = gatewayModelProblem(model, await listGateways(), process.env.DEFAULT_MODEL || "");
  if (problem) badRequest(problem);
}

export async function updateAgentModel(namespace: string, name: string, model: ModelFields, apiKey?: string, rv?: string) {
  const current = await getAgent(namespace, name);
  const { patch, effective } = modelChange(current?.spec?.model, model);
  validateGatewayModel(model, apiKey);
  await checkServedModel(effective);
  const spec: any = {};
  if (Object.keys(patch).length) spec.model = patch;
  const backendNs = apiKey ? await backendNamespaceOf(namespace, name) : "";
  if (apiKey) spec.modelSecretRef = await writeAgentSecret(backendNs, name, `${name}-model-credentials`, { apiKey });
  if (!Object.keys(spec).length) throw Object.assign(new Error("no model fields to update"), { status: 400 });
  const updated = await patchAgent(namespace, name, spec, rv, "model");
  if (apiKey) await pruneAgentSecrets(backendNs, name, `${name}-model-credentials`, spec.modelSecretRef);
  return updated;
}

// ── Create ─────────────────────────────────────────────────────────────────
export interface CreateAgentInput {
  name: string;
  owner: string;          // the caller's email, set by the route
  ownerUsername?: string; // the caller's username, set by the route
  skills?: string[];
  tools?: { name: string; url: string }[];
  toolsDeny?: string[];
  workspace?: Record<string, string>;
  webFetchAllowlist?: string[];
  model?: ModelFields & { apiKey?: string };
  runtime?: string;       // the harness, one of HARNESSES; DEFAULT_HARNESS when unset
  requestId?: string;     // joins operator logs to this request and its audit row
}

// DNS-1035: the name becomes a Service name, which may not start with a digit.
const NAME_RE = /^[a-z]([-a-z0-9]*[a-z0-9])?$/;
// No '-' or '_', so agent-<username>-<name> names exactly one owner and agent.
const USERNAME_RE = /^[a-z0-9]{1,39}$/;
const MAX_DERIVED_NAME = 63;


// OpenShell workspace names (the agent namespace) are at most 19 characters.
export const OPENSHELL_MAX_NAMESPACE = 19;

// The harnesses (spec.runtime) the operator runs in an OpenShell sandbox; a new one is one entry here.
export const HARNESSES = ["openclaw"];
export const DEFAULT_HARNESS = HARNESSES[0];
/** The harness an Agent runs: "openshell", from before harnesses, ran OpenClaw as "openclaw" does. */
export const harnessOf = (spec: any): string =>
  spec?.runtime === "openshell" ? "openclaw" : spec?.runtime || DEFAULT_HARNESS;

/** The Agent's harness, refused here with the operator's reasons so the caller sees them at once. */
export function validateRuntime(runtime: string | undefined, name: string, ownerUsername: string,
                                model?: ModelFields & { apiKey?: string }): string {
  const rt = (runtime || DEFAULT_HARNESS).trim();
  if (!HARNESSES.includes(rt)) badRequest(`runtime '${rt}' is not available on this cluster`);
  const ns = agentNamespace(ownerUsername, name);
  if (ns.length > OPENSHELL_MAX_NAMESPACE) {
    const room = OPENSHELL_MAX_NAMESPACE - agentNamespace(ownerUsername, "").length;
    badRequest(`agents need a namespace of at most ${OPENSHELL_MAX_NAMESPACE} characters: '${ns}' is ` +
      `${ns.length}; ${room > 0 ? `use an agent name of at most ${room} characters` : "this username leaves no room for an agent name"}`);
  }
  validateGatewayModel(model ?? {}, model?.apiKey);
  return rt;
}

export function validateUsername(username?: string): string {
  if (!username || !USERNAME_RE.test(username)) badRequest(`a username matching ${USERNAME_RE.source} is required`);
  return username!;
}

export function validateAgentNaming(name: string, ownerUsername?: string): string {
  if (!NAME_RE.test(name)) {
    badRequest("invalid agent name: start with a lowercase letter, then lowercase letters, digits or '-', ending alphanumeric");
  }
  if (!ownerUsername) badRequest("ownerUsername is required (agent naming is keyed by it)");
  if (!USERNAME_RE.test(ownerUsername!)) {
    badRequest(`invalid ownerUsername '${ownerUsername}': must match ${USERNAME_RE.source}`);
  }
  const derived = agentNamespace(ownerUsername!, name);
  if (derived.length > MAX_DERIVED_NAME) {
    badRequest(`agent name too long: '${derived}' is ${derived.length} characters, limit ${MAX_DERIVED_NAME}`);
  }
  return ownerUsername!;
}

async function ensureNamespace(name: string, labels: Record<string, string>): Promise<void> {
  try {
    await coreApi().readNamespace({ name });
    return;
  } catch (e) {
    if (apiError(e).code !== 404) throw e;
  }
  await coreApi().createNamespace({ body: { metadata: { name, labels } } }).catch((e) => {
    if (apiError(e).code !== 409) throw e; // created concurrently
  });
}

export async function ensureOwnerNamespace(username: string): Promise<string> {
  const ns = ownerNamespace(username);
  await ensureNamespace(ns, { ...MANAGED, "intel-stack.io/owner-namespace": "true" });
  return ns;
}

export async function createAgent(input: CreateAgentInput): Promise<any> {
  const username = validateAgentNaming(input.name, input.ownerUsername);
  const runtime = validateRuntime(input.runtime, input.name, username, input.model);
  await checkServedModel(input.model ?? {});
  const ns = await ensureOwnerNamespace(username);
  const spec: any = {
    runtime,
    owner: { principal: input.owner, username },
    desiredState: "Running",
    skills: input.skills?.length ? input.skills : ["shell", "read_file", "list_files"],
    ...(input.tools?.length ? { tools: input.tools } : {}),
    ...(input.toolsDeny?.length ? { toolsDeny: input.toolsDeny } : {}),
    ...(input.workspace && Object.keys(input.workspace).length ? { workspace: input.workspace } : {}),
    webFetchAllowlist: input.webFetchAllowlist ?? [],
  };
  if (input.model && Object.keys(modelSpecOf(input.model)).length) spec.model = modelSpecOf(input.model);
  // Secrets first, in the agent namespace, so the operator's first render already has them.
  if (input.model?.apiKey) {
    const backendNs = agentNamespace(username, input.name);
    await ensureNamespace(backendNs, { "intel-stack.io/agent": input.name, "app.kubernetes.io/managed-by": "agent-operator" });
    spec.modelSecretRef = await writeAgentSecret(backendNs, input.name, `${input.name}-model-credentials`, { apiKey: input.model.apiKey });
  }
  const body = {
    apiVersion: `${GROUP}/${VERSION}`,
    kind: "Agent",
    metadata: {
      name: input.name,
      namespace: ns,
      labels: { "app.kubernetes.io/name": "agent", "app.kubernetes.io/instance": input.name, ...MANAGED },
      annotations: {
        ...(input.requestId ? { "intel-stack.io/request-id": input.requestId } : {}),
        "intel-stack.io/created-by": input.owner,
      },
    },
    spec,
  };
  try {
    return await customObjects().createNamespacedCustomObject({ group: GROUP, version: VERSION, namespace: ns, plural: PLURAL, body });
  } catch (e) {
    const { code, message } = apiError(e);
    throw Object.assign(new Error(`create agent failed: ${message}`), { status: code === 409 || code === 422 ? code : 500 });
  }
}

// ── Grants ─────────────────────────────────────────────────────────────────
export interface AgentGrantRow {
  name: string;
  namespace: string;
  agentRef: string;
  grantor: string;
  grantee: string;
  capabilities: string[];
  expiresAt: string;
}

function toGrant(obj: any): AgentGrantRow {
  const spec = obj.spec || {};
  return {
    name: obj.metadata?.name ?? "",
    namespace: obj.metadata?.namespace ?? "",
    agentRef: spec.agentRef ?? "",
    grantor: (spec.grantor ?? "").toLowerCase(),
    grantee: (spec.grantee ?? "").toLowerCase(),
    capabilities: spec.capabilities ?? [],
    expiresAt: spec.expiresAt ?? "",
  };
}

// Expiry is checked at read time; a status is never trusted.
export function grantIsLive(g: AgentGrantRow): boolean {
  const exp = new Date(g.expiresAt).getTime();
  return Boolean(g.expiresAt) && Number.isFinite(exp) && exp > Date.now();
}

export async function listGrantsForAgent(agentNs: string, agentName: string): Promise<AgentGrantRow[]> {
  const res: any = await customObjects().listNamespacedCustomObject({ group: GROUP, version: VERSION, namespace: agentNs, plural: GRANT_PLURAL });
  return (res?.items ?? []).map(toGrant).filter((g: AgentGrantRow) => g.agentRef === agentName);
}

async function listGrantsForGrantee(grantee: string): Promise<AgentGrantRow[]> {
  const res: any = await customObjects().listClusterCustomObject({ group: GROUP, version: VERSION, plural: GRANT_PLURAL });
  return (res?.items ?? []).map(toGrant).filter((g: AgentGrantRow) => g.grantee === grantee.toLowerCase());
}

export interface CreateGrantInput {
  agentNs: string;
  agentName: string;
  grantor: string;
  grantee: string;
  capabilities: string[];
  expiresAt: string;
}

export async function createGrant(input: CreateGrantInput): Promise<any> {
  const slug = input.grantee.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  const name = `${input.agentName}-${slug}-${Math.floor(Date.now() / 1000).toString(36)}`.slice(0, 63).replace(/-+$/, "");
  const body = {
    apiVersion: `${GROUP}/${VERSION}`,
    kind: "AgentGrant",
    metadata: { name, namespace: input.agentNs, labels: { ...MANAGED, "intel-stack.io/agent": input.agentName } },
    spec: {
      agentRef: input.agentName,
      grantor: input.grantor,
      grantee: input.grantee.toLowerCase(),
      capabilities: input.capabilities,
      expiresAt: input.expiresAt,
    },
  };
  return customObjects().createNamespacedCustomObject({ group: GROUP, version: VERSION, namespace: input.agentNs, plural: GRANT_PLURAL, body });
}

export async function revokeGrant(namespace: string, name: string): Promise<void> {
  await customObjects().deleteNamespacedCustomObject({ group: GROUP, version: VERSION, namespace, plural: GRANT_PLURAL, name });
}

// ── Scoped listing ───────────────────────────────────────────────────────────
export interface ScopedAgents {
  owned: AgentRow[];
  shared: (AgentRow & { grantedCaps: string[]; grantExpiresAt: string })[];
}

// Owned agents plus those shared by a live grant from their current owner (as authz.ts requires).
export async function listAgentsForUser(caller: string): Promise<ScopedAgents> {
  const email = caller.toLowerCase();
  const all = await listAgents();
  const byAgent = new Map<string, AgentGrantRow>();
  for (const g of (await listGrantsForGrantee(email)).filter(grantIsLive)) {
    const key = `${g.namespace}/${g.agentRef}`;
    const prev = byAgent.get(key);
    if (prev) prev.capabilities = [...new Set([...prev.capabilities, ...g.capabilities])];
    else byAgent.set(key, { ...g });
  }
  const shared: ScopedAgents["shared"] = [];
  for (const g of byAgent.values()) {
    const row = all.find((a) => a.namespace === g.namespace && a.name === g.agentRef
      && a.owner.toLowerCase() !== email && a.owner.toLowerCase() === g.grantor);
    if (row) shared.push({ ...row, grantedCaps: [...expandCaps(g.capabilities)], grantExpiresAt: g.expiresAt });
  }
  return { owned: all.filter((a) => a.owner.toLowerCase() === email), shared };
}

// Every agent, for an admin's break-glass listing only.
export async function listAllAgents(): Promise<AgentRow[]> {
  return (await listAgents()).sort((a, b) => a.owner.localeCompare(b.owner) || a.name.localeCompare(b.name));
}

// ── Provisioning: the operator's conditions, as steps ─────────────────────────
export type StepState = "ok" | "pending" | "error" | "na";
export interface ProvisioningStep {
  key: string;
  label: string;
  state: StepState;
  detail: string;
}

const STEPS: [string, string, string][] = [
  ["identity", "Keycloak identity", "IdentityReady"],
  ["memory", "Memory (pgvector)", "MemoryReady"],
  ["backend", "Backend", "BackendReady"],
  ["seeding", "Workspace files", "SeedingComplete"],
  ["pod", "Pod running", "PodReady"],
];

export async function getAgentProvisioning(crNs: string, name: string) {
  return provisioningSteps(await getAgent(crNs, name));
}

export function provisioningSteps(agent: any): { phase: string; runtime: string; restarting: boolean; steps: ProvisioningStep[] } {
  const crNs = agent?.metadata?.namespace ?? "", name = agent?.metadata?.name ?? "";
  const phase = agent?.status?.phase ?? "Pending";
  const steps = STEPS.map(([key, label, type]) => {
    const c = condition(agent, type);
    const state: StepState = !c ? "pending" : c.status === "True" ? "ok"
      : ["Disabled", "Suspended"].includes(c.reason) ? "na" : phase === "Failed" ? "error" : "pending";
    return { key, label, state, detail: c?.message ?? "" };
  });
  const restarting = (agent?.spec?.desiredState ?? "Running") === "Running" && condition(agent, "PodReady")?.reason === "Restarting";
  return { phase, runtime: harnessOf(agent?.spec), restarting, steps: [{ key: "agent", label: "Agent", state: "ok", detail: `${crNs}/${name}` }, ...steps] };
}

// ── Connections: a user's remote MCP servers and their keys ──────────────────
// A connection is Secret <username>-<name> in the user's namespace, holding the keys a remote
// server expects (GITHUB_TOKEN, JIRA_TOKEN, ...). Either it gives a registered Tool that needs
// each user's keys (name = the Tool's skill) its values, or it is the user's own server: then
// a Tool <username>-<name> owned by them is made too, which only they see and their agents get.
// The operator gives the values to the agent's OpenShell provider; the agent sees placeholders.
// Write-only: key names are listed, values never returned.
export const CONNECTION_LABEL = "intel-stack.io/connection";
const CONNECTION_TOOL_ANNOTATION = "intel-stack.io/connection-tool";
export const CONNECTIONS_ANNOTATION = "intel-stack.io/connections-revision";
const SAVED_AT_ANNOTATION = "intel-stack.io/saved-at";
const TOOL_SKILL_RE = /^[a-z0-9]([-a-z0-9_]{0,61}[a-z0-9])?$/;
const OWN_NAME_RE = /^[a-z0-9]([-a-z0-9]{0,21}[a-z0-9])?$/;  // <username>-<name> stays a 63-char skill
const KEY_RE = /^[A-Z][A-Z0-9_]{0,62}$/;
const HEADER_RE = /^[A-Za-z0-9-]{1,64}$/;
const VALUE_RE = /^[\x20-\x7e]{1,8192}$/;  // one header value: no line breaks or controls
// HTTPS to a public host name: never an IP, never an in-cluster or local name.
// No ${...}, quotes or angle brackets in the path: OpenClaw expands ${ENV} in its config.
const REMOTE_URL_RE = /^https:\/\/(?=[^/:]*[a-z])(?![^/:]*\.(svc|local|internal|localhost|cluster\.local)(?=[:/]|$))([a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(:[0-9]{1,5})?(\/[^\s${}\\"'<>^`|]*)?$/;
// Headers a key may not set: they frame or route the request, or belong to a proxy.
const RESERVED_HEADERS = new Set(["host", "content-length", "content-type", "transfer-encoding", "connection",
  "keep-alive", "upgrade", "te", "trailer", "expect", "cookie"]);
const MAX_KEYS = 8;
// Each own server is a cluster-wide Tool: a bound per user.
export const MAX_CONNECTIONS = 20;

export interface ConnectionKey { key: string; header: string; style: "bearer" | "header" }
export interface ConnectionServer { url: string; transport: "sse" | "streamable-http"; keys: ConnectionKey[] }
export interface ConnectionRow {
  name: string;
  tool: string;                 // the skill agents select
  server?: ConnectionServer;    // the user's own server; absent for a registered Tool's keys
  keys: string[];
  updatedAt: string;
  usedBy: string[];             // the user's agents that have the tool
}

/** The Secret behind connection `name`; a skill's '_' is not allowed in a Secret name. */
export const connectionSecretName = (username: string, name: string) => `${username}-${name.replace(/_/g, "-")}`;
// <username>-<name>. A user's Tool can't take a name a Tool already has (createConnection), and
// if an administrator's Tool later gets the same skill or alias, the administrator's wins (operator).
export const ownToolName = (username: string, name: string) => `${username}-${name}`;

export function validateConnectionName(name: unknown, own: boolean): string {
  if (typeof name !== "string" || !(own ? OWN_NAME_RE : TOOL_SKILL_RE).test(name)) {
    badRequest(own ? "name: 1 to 23 lowercase letters, digits or '-', starting and ending with a letter or digit"
                   : "name: a registered tool's skill");
  }
  return name as string;
}

/** The user's own server: an https:// URL on a public host, its transport, and 1 to 8 keys,
 *  each in its own header. */
export function validateServer(server: unknown): ConnectionServer {
  const s = (server ?? {}) as any;
  if (typeof s.url !== "string" || !REMOTE_URL_RE.test(s.url.trim()) || s.url.length > 253) {
    badRequest("url: an https:// address on a public host name (no IP or in-cluster address)");
  }
  const transport = s.transport ?? "streamable-http";
  if (transport !== "sse" && transport !== "streamable-http") badRequest("transport: sse or streamable-http");
  if (!Array.isArray(s.keys) || !s.keys.length || s.keys.length > MAX_KEYS) badRequest(`keys: 1 to ${MAX_KEYS}`);
  const keys: ConnectionKey[] = [];
  for (const k of s.keys) {
    const key = String(k?.key ?? ""), header = String(k?.header || "authorization").toLowerCase();
    const style = k?.style ?? "bearer";
    if (!KEY_RE.test(key)) badRequest(`key '${key}': upper-case letters, digits and '_', starting with a letter`);
    if (!HEADER_RE.test(header)) badRequest(`key '${key}': header must be letters, digits and '-'`);
    if (RESERVED_HEADERS.has(header) || header.startsWith("proxy-")) badRequest(`key '${key}': header '${header}' cannot carry a key`);
    if (style !== "bearer" && style !== "header") badRequest(`key '${key}': style bearer or header`);
    if (keys.some((x) => x.key === key)) badRequest(`key '${key}' is listed twice`);
    if (keys.some((x) => x.header === header)) badRequest(`header '${header}' is used by two keys`);
    keys.push({ key, header, style });
  }
  return { url: s.url.trim(), transport, keys };
}

/** {KEY: value} for exactly `keys` (all of them, unless `partial`). Values are trimmed and must be
 *  one header line: printable ASCII, no line breaks (one would start another header). */
export function validateConnectionValues(values: unknown, keys: string[], partial = false): Record<string, string> {
  if (!values || typeof values !== "object" || Array.isArray(values)) badRequest("values: an object of KEY: value");
  const out: Record<string, string> = {};
  for (const [key, value] of Object.entries(values as Record<string, unknown>)) {
    if (!keys.includes(key)) badRequest(`key '${key}' is not one this server takes (${keys.join(", ")})`);
    const v = typeof value === "string" ? value.trim() : "";
    if (!VALUE_RE.test(v)) badRequest(`key '${key}': a value of 1 to 8192 printable characters, no line breaks`);
    out[key] = v;
  }
  const missing = keys.filter((k) => !(k in out));
  if (!Object.keys(out).length || (!partial && missing.length)) badRequest(`values: give ${missing.join(", ") || keys.join(", ")}`);
  return out;
}

async function rawTools(): Promise<any[]> {
  return ((await customObjects().listClusterCustomObject({ group: GROUP, version: VERSION, plural: "tools" })) as any)?.items ?? [];
}

/** The user's agents (in their namespace) that have `skill`. */
async function agentsWithSkill(ns: string, skill?: string): Promise<{ name: string; skills: string[] }[]> {
  const res: any = await customObjects().listNamespacedCustomObject({ group: GROUP, version: VERSION, namespace: ns, plural: PLURAL })
    .catch((e: any) => { if (apiError(e).code === 404) return { items: [] }; throw e; });
  return (res?.items ?? []).map((a: any) => ({ name: String(a.metadata.name), skills: strings(a.spec?.skills) }))
    .filter((a: { skills: string[] }) => !skill || a.skills.includes(skill));
}

/** Does an agent with `skills` get `tool`? The operator's rule: its skill, one of its aliases, or
 *  always-on. (A user's own Tool has neither aliases nor alwaysOn: the Tool CRD refuses them.) */
export function agentUsesTool(skills: string[], tool: { skill: string; aliasSkills?: string[]; alwaysOn?: boolean }): boolean {
  return !!tool.alwaysOn || skills.includes(tool.skill) || (tool.aliasSkills ?? []).some((a) => skills.includes(a));
}

/** Agents re-read their connections (the operator's on-annotation handler): every agent of the
 *  user that gets the tool `skill`, by any of the operator's rules. */
async function stampAgents(ns: string, skill: string, username: string): Promise<number> {
  const [tools, all] = await Promise.all([rawTools(), agentsWithSkill(ns)]);
  const t = tools.find((x) => x?.spec?.skill === skill && (!x?.spec?.owner || x.spec.owner === username));
  const tool = { skill, aliasSkills: strings(t?.spec?.aliasSkills), alwaysOn: !!t?.spec?.alwaysOn };
  const agents = all.filter((a) => agentUsesTool(a.skills, tool));
  for (const a of agents) {
    await customObjects().patchNamespacedCustomObject({
      group: GROUP, version: VERSION, namespace: ns, plural: PLURAL, name: a.name,
      body: { metadata: { annotations: { [CONNECTIONS_ANNOTATION]: new Date().toISOString() } } },
    }, MERGE_PATCH);
  }
  return agents.length;
}

const notFound = (name: string): never => { throw Object.assign(new Error(`no connection '${name}'`), { status: 404 }); };

// The first release kept a token per tool as Secret connection-<skill> (label credential-for); nothing
// reads those any more, so a real token must not linger in them.
const LEGACY_CONNECTION_LABEL = "intel-stack.io/credential-for";
async function pruneLegacyConnections(ns: string): Promise<void> {
  const old = (await coreApi().listNamespacedSecret({
    namespace: ns, labelSelector: `app.kubernetes.io/managed-by=agent-backend,${LEGACY_CONNECTION_LABEL}`,
  })).items;
  for (const sec of old) {
    await coreApi().deleteNamespacedSecret({ name: sec.metadata!.name!, namespace: ns }).catch(() => undefined);
  }
}

/** The Tools behind the user's connections that still exist: an own Tool whose Secret is gone is
 *  not offered (the namespace that held it may be gone). */
export async function connectionTools(username: string): Promise<Set<string>> {
  try {
    const items = (await coreApi().listNamespacedSecret({
      namespace: ownerNamespace(username), labelSelector: `app.kubernetes.io/managed-by=agent-backend,${CONNECTION_LABEL}`,
    })).items;
    return new Set(items.map((sec) => sec.metadata?.annotations?.[CONNECTION_TOOL_ANNOTATION] ?? sec.metadata?.labels?.[CONNECTION_LABEL] ?? ""));
  } catch (e) {
    if ([404, 403].includes(apiError(e).code)) return new Set();
    throw e;
  }
}

export async function listConnections(username: string): Promise<ConnectionRow[]> {
  const ns = ownerNamespace(username);
  let items: k8s.V1Secret[] = [];
  try {
    await pruneLegacyConnections(ns);
    items = (await coreApi().listNamespacedSecret({
      namespace: ns, labelSelector: `app.kubernetes.io/managed-by=agent-backend,${CONNECTION_LABEL}`,
    })).items;
  } catch (e) {
    const { code } = apiError(e);
    if (code !== 404 && code !== 403) throw e; // no namespace yet, or its access not bound yet
  }
  if (!items.length) return [];
  const [tools, agents] = await Promise.all([rawTools(), agentsWithSkill(ns)]);
  return items.map((sec) => {
    const name = sec.metadata?.labels?.[CONNECTION_LABEL] ?? "";
    const tool = sec.metadata?.annotations?.[CONNECTION_TOOL_ANNOTATION] ?? name;
    const own = tools.find((t) => t?.spec?.owner === username && t?.spec?.skill === tool)?.spec;
    return {
      name, tool,
      ...(own ? { server: { url: own.url, transport: own.transport ?? "sse",
        keys: (own.credentials?.keys ?? []).map((k: any) => ({ key: k.key, header: k.header ?? "authorization", style: k.style ?? "bearer" })) } } : {}),
      keys: Object.keys(sec.data ?? {}).sort(),
      updatedAt: sec.metadata?.annotations?.[SAVED_AT_ANNOTATION] ?? "",
      usedBy: agents.filter((a) => a.skills.includes(tool)).map((a) => a.name),
    };
  }).sort((a, b) => a.name.localeCompare(b.name));
}

/** The registered Tool that takes each user's keys, for a connection named after its skill. */
function toolTakingKeys(tools: any[], skill: string): any {
  const t = tools.find((x) => x?.spec?.skill === skill && !x?.spec?.owner);
  if (!t?.spec?.credentials || t.spec.credentials.secretRef) badRequest(`no registered tool '${skill}' takes your own keys`);
  return t;
}

/** The user's own Tool `skill` left behind when its Secret went (an older operator deleted the
 *  namespace with the last agent) blocks the same connection from being made again: delete it. */
async function dropOrphanedOwnTool(tools: any[], username: string, skill: string, ns: string, secret: string): Promise<any[]> {
  const t = tools.find((x) => x?.metadata?.name === skill && x?.spec?.owner === username);
  if (!t) return tools;
  const exists = await coreApi().readNamespacedSecret({ name: secret, namespace: ns }).then(() => true, (e) => {
    if (apiError(e).code === 404) return false;
    throw e;
  });
  if (exists) return tools;
  await customObjects().deleteClusterCustomObject({ group: GROUP, version: VERSION, plural: "tools", name: skill }).catch((e) => {
    if (apiError(e).code !== 404) throw e;
  });
  return tools.filter((x) => x !== t);
}

/** Make a connection: the values for a registered Tool (`server` absent) or the user's own
 *  server (a Tool <username>-<name> is made too). `allowed` says whether the caller may have
 *  that registered Tool. */
export async function createConnection(username: string, name: string, rawValues: unknown,
                                       server: ConnectionServer | undefined, allowed: (skill: string) => boolean) {
  const ns = await ensureOwnerNamespace(username);
  if ((await listConnections(username)).length >= MAX_CONNECTIONS) {
    throw Object.assign(new Error(`at most ${MAX_CONNECTIONS} connections; delete one first`), { status: 409 });
  }
  let tools = await rawTools();
  let skill = name, keys: string[];
  if (server) {
    skill = ownToolName(username, name);
    tools = await dropOrphanedOwnTool(tools, username, skill, ns, connectionSecretName(username, name));
    if (tools.some((t) => [t?.spec?.skill, t?.metadata?.name, ...strings(t?.spec?.aliasSkills)].some((n) => n === name || n === skill))) {
      throw Object.assign(new Error(`'${name}' is already a tool's name; pick another`), { status: 409 });
    }
    keys = server.keys.map((k) => k.key);
  } else {
    const t = toolTakingKeys(tools, name);
    if (!allowed(name)) throw Object.assign(new Error(`forbidden: you may not use tool '${name}'`), { status: 403 });
    keys = (t.spec.credentials.keys ?? []).map((k: any) => String(k.key));
  }
  const values = validateConnectionValues(rawValues, keys);
  const secret = connectionSecretName(username, name);
  try {
    await coreApi().createNamespacedSecret({
      namespace: ns,
      body: {
        metadata: { name: secret, namespace: ns,
                    labels: { [CONNECTION_LABEL]: name, "intel-stack.io/owner": username, ...MANAGED },
                    annotations: { [SAVED_AT_ANNOTATION]: new Date().toISOString(), [CONNECTION_TOOL_ANNOTATION]: skill } },
        type: "Opaque", stringData: values,
      },
    });
  } catch (e) {
    if (apiError(e).code === 409) throw Object.assign(new Error(`connection '${name}' already exists`), { status: 409 });
    throw e;
  }
  if (server) {
    try {
      await customObjects().createClusterCustomObject({ group: GROUP, version: VERSION, plural: "tools", body: {
        apiVersion: `${GROUP}/${VERSION}`, kind: "Tool",
        metadata: { name: skill, labels: { "intel-stack.io/owner": username, ...MANAGED } },
        spec: { skill, url: server.url, transport: server.transport, owner: username,
                description: `${username}'s connection ${name} (${new URL(server.url).hostname})`,
                credentials: { keys: server.keys, secretRef: { namespace: ns, name: secret } } },
      } });
    } catch (e) {
      // A create that timed out may still have made the Tool: never leave it without its Secret.
      if (apiError(e).code !== 409) {
        await customObjects().deleteClusterCustomObject({ group: GROUP, version: VERSION, plural: "tools", name: skill }).catch(() => undefined);
      }
      await coreApi().deleteNamespacedSecret({ name: secret, namespace: ns }).catch(() => undefined);
      throw e;
    }
  }
  return { tool: skill, agentsUpdated: await stampAgents(ns, skill, username) };
}

/** Replace some or all values; agents with the tool re-read them. */
export async function updateConnection(username: string, name: string, rawValues: unknown,
                                       allowed: (skill: string) => boolean) {
  const ns = ownerNamespace(username);
  const secret = connectionSecretName(username, name);
  const sec = await coreApi().readNamespacedSecret({ name: secret, namespace: ns }).catch((e) => {
    if (apiError(e).code === 404) notFound(name);
    throw e;
  });
  if (sec.metadata?.labels?.[CONNECTION_LABEL] !== name) notFound(name);
  const skill = sec.metadata?.annotations?.[CONNECTION_TOOL_ANNOTATION] ?? name;
  const tools = await rawTools();
  const t = tools.find((x) => x?.spec?.skill === skill && (!x?.spec?.owner || x.spec.owner === username));
  if (t && !t.spec?.owner && !allowed(skill)) throw Object.assign(new Error(`forbidden: you may not use tool '${skill}'`), { status: 403 });
  const keys: string[] = (t?.spec?.credentials?.keys ?? []).map((k: any) => String(k.key));
  const values = validateConnectionValues(rawValues, keys.length ? keys : Object.keys(sec.data ?? {}), true);
  await coreApi().patchNamespacedSecret({
    name: secret, namespace: ns,
    body: { metadata: { annotations: { [SAVED_AT_ANNOTATION]: new Date().toISOString() } }, stringData: values },
  }, MERGE_PATCH);
  return { tool: skill, agentsUpdated: await stampAgents(ns, skill, username) };
}

/** Remove a connection. An own server's Tool goes too, and its skill leaves the user's agents;
 *  a registered Tool stays selected on them but is left out until a new connection.
 *  A retry finishes a delete that failed half-way: the Secret may be gone, the agents not told. */
export async function deleteConnection(username: string, name: string) {
  const ns = ownerNamespace(username);
  const secret = connectionSecretName(username, name);
  const sec = await coreApi().readNamespacedSecret({ name: secret, namespace: ns }).catch(async (e) => {
    if (apiError(e).code !== 404) throw e;
    // A registered Tool's connection is named by its skill. Its Secret is gone, but its agents may
    // not have been told: tell them (idempotent), so their providers lose the key.
    const registered = (await rawTools()).some((x) => x?.spec?.skill === name && !x?.spec?.owner);
    if (!registered) notFound(name);
    return null;
  });
  if (sec === null) return { tool: name, agentsUpdated: await stampAgents(ns, name, username) };
  if (sec.metadata?.labels?.[CONNECTION_LABEL] !== name) notFound(name);
  const skill = sec.metadata?.annotations?.[CONNECTION_TOOL_ANNOTATION] ?? name;
  const own = skill !== name;
  let agentsUpdated = 0;
  if (own) {
    for (const a of await agentsWithSkill(ns, skill)) {
      await customObjects().patchNamespacedCustomObject({
        group: GROUP, version: VERSION, namespace: ns, plural: PLURAL, name: a.name,
        body: { spec: { skills: a.skills.filter((s) => s !== skill) } },
      }, MERGE_PATCH);
      agentsUpdated++;
    }
    // Only ever the caller's own Tool (the admission policy also allows only owned ones).
    const tool: any = await customObjects().getClusterCustomObject({ group: GROUP, version: VERSION, plural: "tools", name: skill })
      .catch((e: any) => { if (apiError(e).code === 404) return null; throw e; });
    if (tool && tool.spec?.owner !== username) throw Object.assign(new Error(`'${skill}' is not your connection`), { status: 403 });
    if (tool) {
      await customObjects().deleteClusterCustomObject({ group: GROUP, version: VERSION, plural: "tools", name: skill })
        .catch((e: any) => { if (apiError(e).code !== 404) throw e; });
    }
  }
  await coreApi().deleteNamespacedSecret({ name: secret, namespace: ns }).catch((e) => {
    if (apiError(e).code !== 404) throw e;
  });
  if (!own) agentsUpdated = await stampAgents(ns, skill, username);
  return { tool: skill, agentsUpdated };
}

/** Is the connection's server working with its keys right now? Reads the values only to send them
 *  to that server (see probe.ts); returns no value. */
export async function checkConnection(username: string, name: string,
                                      allowed: (skill: string) => boolean): Promise<ProbeResult & { tool: string }> {
  const ns = ownerNamespace(username);
  const sec = await coreApi().readNamespacedSecret({ name: connectionSecretName(username, name), namespace: ns }).catch((e) => {
    if (apiError(e).code === 404) notFound(name);
    throw e;
  });
  if (sec.metadata?.labels?.[CONNECTION_LABEL] !== name) notFound(name);
  const skill = sec.metadata?.annotations?.[CONNECTION_TOOL_ANNOTATION] ?? name;
  const now = new Date().toISOString();
  const t = (await rawTools()).find((x) => x?.spec?.skill === skill && (!x?.spec?.owner || x.spec.owner === username));
  if (!t) return { tool: skill, state: "error", detail: "Its tool is gone: delete this connection.", checkedAt: now };
  if (!t.spec.owner && !allowed(skill)) throw Object.assign(new Error(`forbidden: you may not use tool '${skill}'`), { status: 403 });
  if (t.status?.phase && t.status.phase !== "Registered") {
    return { tool: skill, state: "error", detail: `The platform refused this server's settings (${t.status.phase}).`, checkedAt: now };
  }
  const headers: Record<string, string> = {};
  for (const k of t.spec.credentials?.keys ?? []) {
    const raw = sec.data?.[k.key];
    const value = raw ? Buffer.from(raw, "base64").toString("utf8").trim() : "";
    if (!value) return { tool: skill, state: "error", detail: `The key ${k.key} has no value: add it.`, checkedAt: now };
    headers[String(k.header || "authorization").toLowerCase()] = (k.style ?? "bearer") === "bearer" ? `Bearer ${value}` : value;
  }
  return { tool: skill, ...(await probeMcp(String(t.spec.url), String(t.spec.transport ?? "sse"), headers)) };
}
