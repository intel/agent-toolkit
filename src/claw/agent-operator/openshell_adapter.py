# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""The agent runtime: the agent's harness (spec.runtime; OpenClaw today) in an NVIDIA OpenShell
sandbox, in the agent's own namespace.

The agent namespace is also the agent's OpenShell workspace (operator workspace mode), so
the sandbox's workload and supervisor pods live beside its identity proxy. The agent process
runs in the workload pod, which reaches only its supervisor; every connection it opens is
checked against the policy rendered here, and the model key stays in the gateway (the pod
sees a placeholder). The harness serves on loopback; users reach it through the gateway's
service route, which only the platform gateway may call (openshell-gateway-ingress). What the
program is (command, config, port, binaries) comes from the harness, in harness.py.
"""
import base64
import hashlib
import ipaddress
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import harness as harnesses

IDENTITY_PROXY_SERVICE = "identity-proxy"
# The agent's own GitHub PAT: header the GitHub MCP server reads, file the identity proxy reads.
GITHUB_TOKEN_HEADER = "X-Agent-Github-Token"
GITHUB_TOKEN_CRED_FILE = "github_token"
# A remote MCP server's keys (a Tool's credentials) never enter the
# sandbox: an OpenShell provider holds them, the sandbox sees placeholders, and the supervisor
# puts each in its header of requests to that server's host only.
TOOL_PROVIDER_PREFIX = "mcp-"
TOOL_PROFILE_PREFIX = "eat-mcp-"
TOOL_LABEL = "intel-stack.io/tool"
TOOL_VALUES_SHA_LABEL = "intel-stack.io/values-revision"
_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,62}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
# A remote MCP server: HTTPS to a public host name, never an IP or an in-cluster name.
REMOTE_URL_RE = re.compile(
    r"^https://(?=[^/:]*[a-z])(?![^/:]*\.(svc|local|internal|localhost)(?=[:/]|$))"
    r"([a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(:[0-9]{1,5})?(/[^\s${}\\\"'<>^`|]*)?$")
# Headers a key may not set: they frame or route the request, or belong to a proxy.
RESERVED_HEADERS = frozenset({"host", "content-length", "content-type", "transfer-encoding", "connection",
                              "keep-alive", "upgrade", "te", "trailer", "expect", "cookie"})
# OpenShell's auth styles: "bearer" sends "Bearer <value>", "header" the value as it is.
CREDENTIAL_STYLES = ("bearer", "header")
OPERATOR_LABELS = {"app.kubernetes.io/managed-by": "agent-operator"}
NO_KEY = harnesses.NO_KEY
# OpenClaw's system prompt alone is about 19,500 tokens a turn, so a smaller context cannot hold
# a conversation. With no size known, assume this rather than OpenClaw's 200000, which outgrows
# most self-hosted models and fails once a conversation is longer than the model's limit.
MIN_CONTEXT_WINDOW = 32768
# How long a live edit waits for the restarted harness to answer before giving up on it.
HARNESS_WAIT_SECONDS = 120
FALLBACK_CONTEXT_WINDOW = 32768
# Workspace keys are relative paths of plain segments.
_WORKSPACE_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
# What a sandbox gets unless OPENSHELL_SANDBOX_RESOURCES says otherwise.
DEFAULT_RESOURCES = {"requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"cpu": "2", "memory": "4Gi"}}
# The exposed service, part of every agent's route hostname (service_host), whatever its harness.
SERVICE_NAME = "openclaw"
# Workspace names become part of service hostnames; OpenShell rejects longer ones.
MAX_WORKSPACE_NAME = 19
# The objects of the openshell-workspace chart, created per agent namespace.
SANDBOX_SA = "openshell-sandbox"
WORKSPACE_BINDING = "openshell-workspace-sandbox"
WORKSPACE_SSH_POLICY = "openshell-workspace-sandbox-ssh"
# Read-only system paths and the two writable ones; fixed when the sandbox is created.
READ_ONLY_PATHS = ["/usr", "/lib", "/proc", "/dev/urandom", "/app", "/etc", "/var/log"]
READ_WRITE_PATHS = ["/sandbox", "/tmp", "/dev/null"]  # nosec B108: sandbox-local tmp
PYPI_HOSTS = ["pypi.org", "files.pythonhosted.org"]
# The image's interpreter; `*` within a segment is the only glob OpenShell 0.1.x accepts.
PYTHON = "/usr/bin/python3*"
# In the ambient mesh: ztunnel's DNS proxy answers the sandbox runtime's DNS self-check in a way
# it rejects, so the workload pod opts out of DNS capture (the gateway allowlists this key), and
# the mesh carries workload <-> supervisor traffic on its tunnel port, which OpenShell's own
# NetworkPolicies (port 5500 only) do not allow.
DNS_CAPTURE_ANNOTATION = "ambient.istio.io/dns-capture"
MESH_TUNNEL_PORT = 15008
MESH_POLICY = "openshell-sandbox-mesh"
# The two model gateways an openshell agent may use. genai-gateway (LiteLLM) holds budgets and the
# content-safety guardrail; its key is injected by the workspace's provider. ai-gateway (Envoy AI
# Gateway) needs no key in-cluster and is reached directly, when the cluster enables it.
AI_GATEWAY_PROVIDER = "ai-gateway"
# A model name as it may go into a URL path: never "..", "/" or anything to escape.
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# What an agent's LiteLLM key may call. The supervisor adds the key to any request from the sandbox
# to LiteLLM, so with the default (every route) code in the sandbox could mint itself new keys
# (/key/generate) and read them in plain text.
AGENT_KEY_ROUTES = ["/v1/chat/completions", "/chat/completions", "/v1/completions", "/completions",
                    "/v1/responses", "/responses", "/v1/embeddings", "/embeddings", "/v1/models", "/models"]

def _bool(value, default):
    if value in (None, ""):
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def config_from_env(env=None):
    """Runtime configuration, from the operator container's environment."""
    env = os.environ if env is None else env
    cfg = {
        "agentTimeoutSeconds": _int(env.get("AGENT_TIMEOUT_SECONDS"), 900),
        "model": {
            "provider": env.get("MODEL_PROVIDER", "ai-gateway"),
            "id": env.get("MODEL_ID", ""),
            "name": env.get("MODEL_NAME", ""),
            "baseUrl": env.get("MODEL_BASE_URL", ""),
            "allowPrivateNetwork": _bool(env.get("MODEL_ALLOW_PRIVATE_NETWORK"), True),
            "contextWindow": _int(env.get("MODEL_CONTEXT_WINDOW"), 0),
        },
        # The harness's built-in memory search; empty leaves it off.
        "embeddingBaseUrl": env.get("EMBEDDING_BASE_URL", ""),
        "embeddingModel": env.get("EMBEDDING_MODEL", "BAAI/bge-base-en-v1.5"),
        "controlUiAllowedOrigins": [
            o.strip() for o in env.get("CONTROL_UI_ALLOWED_ORIGINS", "").split(",") if o.strip()],
    }
    cfg["openshell"] = {
        "endpoint": env.get("OPENSHELL_ENDPOINT", "openshell.openshell-system.svc.cluster.local:8080"),
        # ca.crt, tls.crt and tls.key of the gateway's client certificate (openshell-client-tls).
        "tlsDir": env.get("OPENSHELL_TLS_DIR", "/etc/openshell-tls"),
        "gatewayNamespace": env.get("OPENSHELL_NAMESPACE", "openshell-system"),
        "gatewayServiceAccount": env.get("OPENSHELL_SERVICE_ACCOUNT", "openshell"),
        # The chart's ClusterRole with the workspace chart's Role rules, bound per namespace.
        "workspaceClusterRole": env.get("OPENSHELL_WORKSPACE_CLUSTER_ROLE", "agent-operator-openshell-workspace"),
        "gatewayPodLabels": {"app.kubernetes.io/name": "openshell",
                             "app.kubernetes.io/instance": env.get("OPENSHELL_RELEASE_NAME", "openshell")},
        "workspaceLabel": env.get("OPENSHELL_WORKSPACE_LABEL", "openshell.ai/workspace=eat"),
        "image": env.get("OPENSHELL_SANDBOX_IMAGE", ""),
        "providerName": env.get("OPENSHELL_PROVIDER_NAME", "genai-gateway"),
        "providerType": env.get("OPENSHELL_PROVIDER_TYPE", "eat-genai-gateway"),
        # The cluster key, from Secret <namespace>/<name>, key <key>.
        "modelKeySecret": env.get("OPENSHELL_MODEL_KEY_SECRET", "openshell-system/openshell-genai-key/api_key"),
        # A LiteLLM key that may manage users and keys (not call models). Set, every openshell agent
        # gets its own key, owned by its user in LiteLLM, so usage is tracked per agent and per user;
        # empty keeps the shared cluster key above.
        "litellmAdminKey": env.get("LITELLM_ADMIN_KEY", ""),
        # Optional limits per agent key and per user (tokens and requests per minute; 0 = none).
        # LiteLLM counts tokens without model prices; its dollar budgets need prices set.
        "agentTpmLimit": _int(env.get("OPENSHELL_AGENT_TPM_LIMIT"), 0),
        "agentRpmLimit": _int(env.get("OPENSHELL_AGENT_RPM_LIMIT"), 0),
        "userTpmLimit": _int(env.get("OPENSHELL_USER_TPM_LIMIT"), 0),
        "userRpmLimit": _int(env.get("OPENSHELL_USER_RPM_LIMIT"), 0),
        # The GenAI Gateway (LiteLLM): the provider profile's endpoint, the only model host the
        # supervisor injects a key for. Empty: no LiteLLM, so agents use the AI Gateway only.
        "modelBaseUrl": env.get("OPENSHELL_MODEL_BASE_URL", ""),
        # The Envoy AI Gateway's URL; empty leaves openshell agents on genai-gateway only.
        "aiGatewayUrl": env.get("OPENSHELL_AI_GATEWAY_URL", ""),
        # Each model's own OpenAI-compatible URL with "{model}" for its name: KServe serves a model
        # at /<namespace>/<name>, also through the AI Gateway. Its /models gives the served size.
        "modelServerUrl": env.get("OPENSHELL_MODEL_SERVER_URL", ""),
        "serviceDomain": env.get("OPENSHELL_SERVICE_DOMAIN", "openshell.localhost"),
        "pypi": _bool(env.get("OPENSHELL_PYPI_ENABLED"), True),
        # The sandbox container's requests and limits. Unset, it gets the namespace default
        # (1Gi), which OpenClaw 2026.10 goes past right after it starts.
        "resources": _json(env.get("OPENSHELL_SANDBOX_RESOURCES"), DEFAULT_RESOURCES),
    }
    return cfg


def _json(value, default):
    try:
        return json.loads(value or "null") or default
    except ValueError:
        return default


def service_host(workspace, sandbox, domain="openshell.localhost"):
    """Host the gateway routes to the sandbox's OpenClaw service."""
    return f"{workspace}--{sandbox}--{SERVICE_NAME}.{domain}"


# A resume is done once the sandbox stays Ready this long: OpenShell 0.1.10 replaces the pods of a
# quick resume a few times, about 24s apart, each briefly Ready.
RESUME_HOLD_SECONDS, RESUME_HOLD_TRIES = 15, 8


def _running(ctx):
    """False while the agent is meant to be suspended: its identity proxy then has no pod."""
    return (ctx.spec or {}).get("desiredState", "Running") != "Suspended"


def _status(error):
    """The gRPC status name of a gateway error (the SDK raises grpc.RpcError subclasses)."""
    code = getattr(error, "code", None)
    try:
        return code().name if callable(code) else ""
    except Exception:
        return ""


def _public_ranges():
    """Every address range except private, shared, loopback, link-local, benchmark (OpenShell's
    synthetic DNS answers), multicast and reserved ones, and the IPv6 ranges that embed an IPv4."""
    def without(universe, excluded):
        nets = [ipaddress.ip_network(universe)]
        for e in map(ipaddress.ip_network, excluded):
            nets = [x for n in nets for x in (n.address_exclude(e) if e.subnet_of(n) else
                                              () if n.subnet_of(e) else (n,))]
        return sorted(nets)
    v4 = without("0.0.0.0/0", ["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
                               "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15",
                               "224.0.0.0/4", "240.0.0.0/4"])
    v6 = without("2000::/3", ["2001::/32", "2002::/16"])
    return [str(n) for n in v4 + v6]


# Pinned on every endpoint a user names (web allowlist, remote MCP servers): OpenShell checks each
# connection's resolved addresses against it, so a public name for a private address (10.0.0.5.nip.io,
# or a DNS answer that changes later) never reaches in-cluster IPs.
PUBLIC_IP_RANGES = _public_ranges()


def _endpoint(host, port, protocol=""):
    ep = {"host": host, "port": int(port)}
    if protocol:
        ep.update(protocol=protocol, access="NETWORK_ACCESS_PRESET_READ_WRITE",
                  enforcement="NETWORK_ENFORCEMENT_MODE_ENFORCE")
    return ep


# A domain of two or more labels, the last not a number: OpenShell resolves only hosts a policy
# names and refuses "*", "**" and wildcard top-level domains, so neither every site nor "*.com".
_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")


def _web_domain(entry):
    """An allowlist entry as a domain, or None; "*.x.com" is x.com, whose subdomains come with it."""
    domain = str(entry).strip().lower().rstrip(".").removeprefix("**.").removeprefix("*.")
    return domain if _DOMAIN_RE.match(domain) else None


def _web_hosts(allowlist, logger):
    """spec.webFetchAllowlist as policy hosts: each domain and its subdomains at any depth. An
    entry that is no domain is skipped: one would make OpenShell refuse the whole policy."""
    hosts = []
    for entry in allowlist or []:
        domain = _web_domain(entry)
        if domain is None:
            logger.warning(f"webFetchAllowlist entry {str(entry)!r} is not a domain such as github.com; skipped")
        elif domain not in hosts:
            hosts += [domain, f"**.{domain}"]
    return hosts


def _url_endpoint(url):
    u = urllib.parse.urlsplit(url)
    if not u.hostname:
        return None
    return _endpoint(u.hostname, u.port or (443 if u.scheme == "https" else 80))


def _key_env(tool, key):
    """The variable that holds a key's placeholder, e.g. MCP_JIRA_JIRA_TOKEN."""
    return f"MCP_{re.sub(r'[^A-Z0-9]', '_', tool.upper())}_{key}"


def normalize_credentials(credentials):
    """A Tool's `credentials` as {"keys": [{key, header, style}], "secretRef"},
    or None when absent or malformed (a malformed one must not half-wire a server)."""
    if not isinstance(credentials, dict):
        return None
    keys, seen = [], set()
    for k in credentials.get("keys") or []:
        key, header = (k or {}).get("key", ""), ((k or {}).get("header") or "authorization").lower()
        style = (k or {}).get("style") or "bearer"
        if not _KEY_RE.match(key) or not _HEADER_RE.match(header) or style not in CREDENTIAL_STYLES \
                or header in RESERVED_HEADERS or header.startswith("proxy-") \
                or key in seen or header in {h["header"] for h in keys}:
            return None
        seen.add(key)
        keys.append({"key": key, "header": header, "style": style})
    if not keys:
        return None
    ref = credentials.get("secretRef")
    return {"keys": keys, "secretRef": ref if isinstance(ref, dict) and ref.get("name") else None}


def requested_tools(skills, username, registry):
    """The Registered Tools an agent has: its skills, their aliases, and the always-on ones.
    Each entry's aliases are already conflict-free. A user's own Tool (a console connection,
    `owner`) is only ever their agents'."""
    registry = {s: e for s, e in registry.items() if not e.get("owner") or e["owner"] == username}
    requested = set(skills or [])
    requested |= {s for s, e in registry.items()
                  if e.get("alwaysOn") or requested & set(e.get("aliases") or [])}
    return sorted(requested & set(registry))


def _covers(domain, host):
    return host == domain or host.endswith("." + domain)


class OpenShellAdapter:
    """Every agent's runtime; what runs inside its sandbox is the harness spec.runtime names."""

    def __init__(self, core, config, client_factory=None, litellm=None, fetch_json=None):
        self.core = core
        self.k8s = core.k8s
        self.cfg = config
        model = config["model"]
        self.model_provider = model["provider"]
        self.model_id = model["id"]
        self.model_name = model["name"] or model["id"]
        self.model_base_url = model["baseUrl"]
        self.identity_proxy_port_base = int(core.identity_proxy_port_base)
        self.identity_proxy_port_span = int(core.identity_proxy_port_span)
        self.os_cfg = config["openshell"]
        self.harnesses = harnesses.from_config(self.os_cfg)
        self._litellm_call = litellm or self._litellm_http
        self._fetch_json = fetch_json or self._get_json
        self._sizes = {}  # model: (looked up at, served context size or None)
        # Without LiteLLM there is no GenAI Gateway: no provider, no key, the AI Gateway for all.
        self.genai = bool(self.os_cfg["modelBaseUrl"])
        self.mesh_ambient = bool(getattr(core, "mesh_ambient", False))
        self._client_factory = client_factory or self._connect
        self._client = None

    def harness(self, ctx):
        """The agent's harness; the controller refuses a spec.runtime this cluster lacks."""
        return self.harnesses[ctx.runtime]

    # ── Gateway connection ───────────────────────────────────────────────────
    def _connect(self):
        from openshell import SandboxClient, TlsConfig  # noqa: PLC0415
        tls_dir = pathlib.Path(self.os_cfg["tlsDir"])
        # Deleting a sandbox waits for its pods to stop, which can take longer than the 30 s default.
        return SandboxClient(self.os_cfg["endpoint"], timeout=120, tls=TlsConfig(
            ca_path=tls_dir / "ca.crt", cert_path=tls_dir / "tls.crt", key_path=tls_dir / "tls.key"))

    @property
    def client(self):
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def _rpc(self, method, request):
        """A gateway RPC the SDK does not wrap; AlreadyExists counts as done."""
        try:
            return getattr(self.client._stub, method)(request, timeout=30)
        except Exception as e:
            if _status(e) == "ALREADY_EXISTS":
                return None
            raise

    @staticmethod
    def _pb():
        from openshell._proto import datamodel_pb2, openshell_pb2  # noqa: PLC0415
        return openshell_pb2, datamodel_pb2

    # ── Adapter interface ────────────────────────────────────────────────────
    def create(self, ctx):
        if len(ctx.namespace) > MAX_WORKSPACE_NAME:
            raise ValueError(f"namespace '{ctx.namespace}' is longer than {MAX_WORKSPACE_NAME} characters")
        self._ensure_workspace(ctx)
        self._ensure_provider(ctx)
        _, routes = self._mcp_wiring(ctx)
        # The proxy must serve the ports before the agent is told to call them.
        self.core.apply_identity_proxy(ctx.name, ctx.namespace, routes, ctx.logger,
                                       tool_credentials=self._tool_credentials(ctx),
                                       running=_running(ctx))
        try:
            ref = self.client.get(ctx.name, workspace=ctx.namespace)
            ctx.logger.info(f"OpenShell sandbox '{ctx.name}' exists (phase {ref.phase})")
        except Exception as e:
            if _status(e) != "NOT_FOUND":
                raise
            self._create_sandbox(ctx)
        else:
            self._refresh(ctx)
        # Only the fields status.backendRef has; the workspace is the agent namespace.
        return {"apiVersion": "openshell.ai/v1", "kind": "Sandbox", "name": ctx.name}

    def update(self, ctx):
        """Network policy and config follow the spec; the filesystem policy is fixed at create."""
        # Providers first: attaching one restarts the pods, and the harness must start with its
        # placeholder in the environment.
        self._sync_tool_providers(ctx, self._sandbox(ctx))
        _, routes = self._mcp_wiring(ctx)
        self.core.apply_identity_proxy(ctx.name, ctx.namespace, routes, ctx.logger,
                                       tool_credentials=self._tool_credentials(ctx),
                                       running=_running(ctx))
        self.update_policy(ctx)
        self._write(ctx, self.harness(ctx).config_path, self._config_json(ctx))
        self._exec(ctx, self.harness(ctx).restart)
        if _running(ctx) and not self.wait_harness(ctx):
            ctx.logger.warning(f"'{ctx.name}': the harness did not answer within {HARNESS_WAIT_SECONDS}s of its restart")

    def wait_harness(self, ctx, timeout=None, interval=3):
        """True once the harness accepts connections on its port again (after a restart); the
        sandbox stays Ready meanwhile, so its condition cannot tell."""
        port = int(self.harness(ctx).port)
        probe = ["node", "-e", "require('net').connect(%d,'127.0.0.1')"
                 ".on('connect',()=>process.exit(0)).on('error',()=>process.exit(1))" % port]
        deadline = time.monotonic() + (HARNESS_WAIT_SECONDS if timeout is None else timeout)
        while True:
            try:
                self._exec(ctx, probe, timeout=15)
                return True
            except Exception:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(interval)

    def seed(self, ctx, files):
        """Write the spec.workspace files whose content changed; the workspace survives restarts."""
        self.client.wait_ready(ctx.name, workspace=ctx.namespace)
        self._seed_files(ctx, files)

    def _refresh(self, ctx):
        """An existing sandbox follows this operator's policy and config, as after an upgrade. The
        policy applies live; the config is rewritten, and the harness restarted, only if it changed.
        Never raises: the agent keeps running on what it has."""
        try:
            sandbox = self._sandbox(ctx)
            self._attach_provider(ctx, sandbox)
            self._sync_tool_providers(ctx, sandbox)
            self.update_policy(ctx)
            if not self.ready(ctx):
                return  # stopped or starting: an update or the next restart catches up
            image, want = sandbox.spec.template.image, self.harness(ctx).image
            if image and image != want:
                # A sandbox keeps the image it was made with, and an older harness may refuse
                # this operator's config, so it keeps its own. Recreating the agent upgrades it.
                ctx.logger.info(f"'{ctx.name}' runs {image}, not {want}: "
                                "its config is left as is; recreate the agent to upgrade it")
                return
            config = self._config_json(ctx)
            path = self.harness(ctx).config_path
            if self._exec(ctx, ["cat", path]).stdout.strip() == config.strip():
                return
            self._write(ctx, path, config)
            self._exec(ctx, self.harness(ctx).restart)
            ctx.logger.info(f"Rewrote the OpenClaw config of '{ctx.name}' and restarted it")
        except Exception as e:
            ctx.logger.warning(f"Could not bring '{ctx.name}' up to date (continuing): {e}")

    def _attach_provider(self, ctx, sandbox):
        """Attach the GenAI Gateway provider to a sandbox created before LiteLLM was there. The
        config this operator writes then embeds through LiteLLM, which the sandbox reaches only
        with the provider. Attaching restarts the sandbox's pods once; its workspace stays."""
        if not self.genai:
            return
        pb, _ = self._pb()
        if self.os_cfg["providerName"] in sandbox.spec.providers:
            return
        self._rpc("AttachSandboxProvider", pb.AttachSandboxProviderRequest(
            workspace_scope=self._scope(ctx), sandbox=ctx.name, provider=self.os_cfg["providerName"]))
        ctx.logger.info(f"Attached the {self.os_cfg['providerName']} provider to '{ctx.name}' (its pods restart)")
        self.client.wait_ready(ctx.name, workspace=ctx.namespace)

    # ── Remote tools' keys: one OpenShell provider each ──────────────────────
    def _tool_profile(self, ctx, tool):
        """The provider profile for a remote tool: each key in its header, for its host only and
        only from the harness's binaries."""
        from google.protobuf import json_format  # noqa: PLC0415
        pb, _ = self._pb()
        url = urllib.parse.urlsplit(tool["url"])
        return json_format.ParseDict({
            "id": TOOL_PROFILE_PREFIX + tool["name"],
            "display_name": f"{tool['name']} (remote MCP server)",
            "description": f"Keys for {url.hostname}, injected by the supervisor",
            "category": "PROVIDER_PROFILE_CATEGORY_OTHER",
            "credentials": [{"name": k["key"].lower(), "env_vars": [_key_env(tool["name"], k["key"])],
                             "required": True, "auth_style": k["style"], "header_name": k["header"]}
                            for k in tool["credentials"]["keys"]],
            "endpoints": [{**_endpoint(url.hostname, url.port or 443, "rest"), "allowed_ips": PUBLIC_IP_RANGES}],
            "binaries": [{"path": b} for b in self.harness(ctx).binaries],
        }, pb.ProviderProfile())

    def _ensure_tool_profile(self, ctx, tool):
        pb, _ = self._pb()
        want = self._tool_profile(ctx, tool)
        fields = ("credentials", "endpoints", "binaries")
        try:
            have = self.client._stub.GetProviderProfile(pb.GetProviderProfileRequest(
                workspace_scope=self._scope(ctx), id=want.id), timeout=30).profile
        except Exception as e:
            if _status(e) != "NOT_FOUND":
                raise
            self._rpc("ImportProviderProfiles", pb.ImportProviderProfilesRequest(
                workspace_scope=self._scope(ctx),
                profiles=[pb.ProviderProfileImportItem(profile=want, source="agent-operator")]))
            return
        if all(list(getattr(have, f)) == list(getattr(want, f)) for f in fields):
            return
        self._rpc("UpdateProviderProfiles", pb.UpdateProviderProfilesRequest(
            workspace_scope=self._scope(ctx), id=want.id,
            profile=pb.ProviderProfileImportItem(profile=want, source="agent-operator"),
            expected_resource_version=have.resource_version))
        ctx.logger.info(f"Updated the provider profile of tool '{tool['name']}' in '{ctx.namespace}'")

    def _sync_tool_providers(self, ctx, sandbox=None):
        """A provider per remote tool with its keys, made or given new values; attached to, and
        the ones no longer wanted detached from and deleted with, `sandbox` when it exists.

        Returns the wanted provider names. A label from the Secret's resourceVersion and the key
        names tells new values apart without reading the stored ones back, and holds nothing
        derived from a value (a hash of a short value could be guessed)."""
        pb, dm = self._pb()
        scope, wanted = self._scope(ctx), []
        for tool in self._remote_tools(ctx):
            name = TOOL_PROVIDER_PREFIX + tool["name"]
            self._ensure_tool_profile(ctx, tool)
            sha = hashlib.sha256(json.dumps({"version": tool["version"], "keys": sorted(tool["values"])},
                                            sort_keys=True).encode()).hexdigest()[:16]
            labels = {**OPERATOR_LABELS, TOOL_LABEL: tool["name"], TOOL_VALUES_SHA_LABEL: sha}
            provider = dm.Provider(metadata=dm.ObjectMeta(name=name, labels=labels),
                                   type=TOOL_PROFILE_PREFIX + tool["name"], profile_workspace=ctx.namespace,
                                   credentials={_key_env(tool["name"], k): v for k, v in tool["values"].items()})
            try:
                have = self.client._stub.GetProvider(pb.GetProviderRequest(
                    workspace_scope=scope, name=name), timeout=30).provider
            except Exception as e:
                if _status(e) != "NOT_FOUND":
                    raise
                self._rpc("CreateProvider", pb.CreateProviderRequest(workspace_scope=scope, provider=provider))
                ctx.logger.info(f"Created the provider of tool '{tool['name']}' in '{ctx.namespace}'")
            else:
                if dict(have.metadata.labels).get(TOOL_VALUES_SHA_LABEL) != sha:
                    provider.metadata.id = have.metadata.id
                    provider.metadata.resource_version = have.metadata.resource_version
                    self._rpc("UpdateProvider", pb.UpdateProviderRequest(workspace_scope=scope, provider=provider))
                    ctx.logger.info(f"Gave the provider of tool '{tool['name']}' in '{ctx.namespace}' its new values")
            wanted.append(name)
        if sandbox is None:
            return wanted
        attached = list(sandbox.spec.providers)
        for name in wanted:
            if name not in attached:
                self._rpc("AttachSandboxProvider", pb.AttachSandboxProviderRequest(
                    workspace_scope=scope, sandbox=ctx.name, provider=name))
                ctx.logger.info(f"Attached the provider '{name}' to '{ctx.name}' (its pods restart)")
        for name in attached:
            if name.startswith(TOOL_PROVIDER_PREFIX) and name not in wanted:
                self._rpc("DetachSandboxProvider", pb.DetachSandboxProviderRequest(
                    workspace_scope=scope, sandbox=ctx.name, provider=name))
                self._rpc("DeleteProvider", pb.DeleteProviderRequest(
                    workspace_scope=scope, name=name, allow_missing=True))
                ctx.logger.info(f"Detached and deleted the provider '{name}' of '{ctx.name}'")
        if set(wanted) != {n for n in attached if n.startswith(TOOL_PROVIDER_PREFIX)}:
            self.client.wait_ready(ctx.name, workspace=ctx.namespace)
        return wanted

    def _sandbox(self, ctx):
        pb, _ = self._pb()
        return self.client._stub.GetSandbox(pb.GetSandboxRequest(
            workspace_scope=self._scope(ctx), name=ctx.name), timeout=30).sandbox

    def update_policy(self, ctx):
        _, routes = self._mcp_wiring(ctx)
        pb, _ = self._pb()
        self._rpc("UpdateConfig", pb.UpdateConfigRequest(
            workspace_scope=self._scope(ctx), sandbox=ctx.name, policy=self._policy(ctx, routes)))
        ctx.logger.info(f"Updated OpenShell policy of '{ctx.name}'")

    def post_create(self, ctx):
        """Wait for the sandbox, so the agent is Running only once it can answer; then seed."""
        self.client.wait_ready(ctx.name, workspace=ctx.namespace)
        if ctx.workspace_files:
            self._seed_files(ctx, ctx.workspace_files)

    # OpenShell's stop is agent-sandbox's suspend (operatingMode: Suspended): the pods go, the
    # Sandbox and its workspace volume stay. OpenShell's SuspendSandbox is another thing, a
    # suspend that keeps memory, which its Kubernetes driver does not implement (0.1.10).
    def suspend(self, ctx):
        if not self.stopped(ctx):
            self.client.stop(ctx.name, workspace=ctx.namespace)
            self.client.wait_stopped(ctx.name, workspace=ctx.namespace)
        self.core.scale_identity_proxy(ctx.namespace, 0, ctx.logger)

    def resume(self, ctx):
        # The proxy must serve the ports before the agent calls them.
        self.core.scale_identity_proxy(ctx.namespace, 1, ctx.logger)
        if self.stopped(ctx):
            self.client.start(ctx.name, workspace=ctx.namespace)
        for _ in range(RESUME_HOLD_TRIES):
            self.client.wait_ready(ctx.name, workspace=ctx.namespace)
            time.sleep(RESUME_HOLD_SECONDS)
            if self.ready(ctx):
                # Connections saved or removed while it slept: providers and config catch up.
                self._refresh(ctx)
                return
        raise RuntimeError(f"the sandbox of '{ctx.name}' does not stay ready; kopf retries the resume")

    def delete(self, ctx):
        """Sandbox, provider and workspace record; the operator deletes the namespace."""
        steps = (
            ("sandbox", lambda: self._delete_sandbox(ctx)),
            *self._workspace_cleanup(ctx),
            # The agent's LiteLLM key; its user and their usage history stay.
            *((("LiteLLM key", lambda: self._litellm_call("/key/delete", {"key_aliases": [ctx.namespace]})),)
              if self.os_cfg["litellmAdminKey"] else ()),
        )
        for what, step in steps:
            try:
                step()
            except Exception as e:
                ctx.logger.warning(f"OpenShell {what} delete for '{ctx.name}' failed: {e}")

    def _delete_sandbox(self, ctx):
        # DeleteSandbox returns while the sandbox still exists, and its provider can't be deleted
        # while attached to it. The workspace then stayed Terminating, and an agent made again
        # under the same name waited on it for ever.
        result = self.client.delete(ctx.name, workspace=ctx.namespace, allow_missing=True)
        sandbox_id = getattr(result, "sandbox_id", None)
        if sandbox_id:
            self.client.wait_deleted(ctx.name, workspace=ctx.namespace, timeout_seconds=180,
                                     expected_sandbox_id=sandbox_id)

    def _delete_tool_providers(self, ctx):
        pb, _ = self._pb()
        res = self.client._stub.ListProviders(pb.ListProvidersRequest(
            workspace_scope=self._scope(ctx), label_selector="app.kubernetes.io/managed-by=agent-operator"),
            timeout=30)
        for p in getattr(res, "providers", []) or []:
            if TOOL_LABEL not in dict(p.metadata.labels):
                continue
            self._rpc("DeleteProvider", pb.DeleteProviderRequest(
                workspace_scope=self._scope(ctx), name=p.metadata.name, allow_missing=True))

    def _delete_tool_profiles(self, ctx):
        """The tools' provider profiles: a profile left in a workspace keeps it from being deleted
        ("still contains resources: provider profile"), so an agent made again under the same name
        never starts."""
        pb, _ = self._pb()
        token = ""
        while True:
            res = self.client._stub.ListProviderProfiles(pb.ListProviderProfilesRequest(
                workspace_scope=self._scope(ctx), page_size=100, page_token=token), timeout=30)
            for p in getattr(res, "profiles", []) or []:
                if p.id.startswith(TOOL_PROFILE_PREFIX):
                    self._rpc("DeleteProviderProfile", pb.DeleteProviderProfileRequest(
                        workspace_scope=self._scope(ctx), id=p.id, allow_missing=True))
            token = getattr(res, "next_page_token", "")
            if not token:
                return

    def _workspace_cleanup(self, ctx):
        pb, _ = self._pb()
        return (
            ("tool providers", lambda: self._delete_tool_providers(ctx)),
            ("tool provider profiles", lambda: self._delete_tool_profiles(ctx)),
            ("provider", lambda: self._rpc("DeleteProvider", pb.DeleteProviderRequest(
                workspace_scope=self._scope(ctx), name=self.os_cfg["providerName"], allow_missing=True))),
            ("workspace", lambda: self._workspaces().delete(ctx.namespace, allow_missing=True)),
        )

    def stopped(self, ctx):
        """True when OpenShell has the sandbox Stopped: it stops one whose pods died (an OOM kill,
        for one) and does not start it again, whatever its restart policy."""
        from openshell._proto import openshell_pb2  # noqa: PLC0415
        try:
            return self.client.get(ctx.name, workspace=ctx.namespace).phase == openshell_pb2.SANDBOX_PHASE_STOPPED
        except Exception:
            return False

    def start(self, ctx):
        self.client.start(ctx.name, workspace=ctx.namespace)

    def ready(self, ctx):
        try:
            ref = self.client.get(ctx.name, workspace=ctx.namespace)
        except Exception:
            return False
        return any(c.type == "Ready" and c.status == "True" for c in ref.conditions)

    # ── Workspace ────────────────────────────────────────────────────────────
    def _scope(self, ctx):
        _, dm = self._pb()
        return dm.WorkspaceSelector(workspace=ctx.namespace)

    def _workspaces(self):
        from openshell.sandbox import WorkspaceClient  # noqa: PLC0415
        return WorkspaceClient.from_sandbox_client(self.client)

    def _ensure_workspace(self, ctx):
        """Label the namespace and add what the openshell-workspace chart would, then register it."""
        # Sandbox ServiceAccount, the gateway's access (the chart's Role, as a ClusterRole
        # binding) and SSH from the gateway only.
        c = self.k8s.client
        key, _, value = self.os_cfg["workspaceLabel"].partition("=")
        c.CoreV1Api().patch_namespace(ctx.namespace, {"metadata": {"labels": {key: value}}})
        gw_sa, gw_ns = self.os_cfg["gatewayServiceAccount"], self.os_cfg["gatewayNamespace"]
        meta = lambda name: c.V1ObjectMeta(name=name, namespace=ctx.namespace,  # noqa: E731
                                           labels={"app.kubernetes.io/managed-by": "agent-operator"})
        core, rbac, net = c.CoreV1Api(), c.RbacAuthorizationV1Api(), c.NetworkingV1Api()
        objects = [
            (core.create_namespaced_service_account, core.replace_namespaced_service_account, SANDBOX_SA,
             c.V1ServiceAccount(metadata=meta(SANDBOX_SA), automount_service_account_token=False)),
            # A binding to the chart's ClusterRole: the operator needs only `bind` on it, not
            # the sandbox permissions it grants the gateway here.
            (rbac.create_namespaced_role_binding, rbac.replace_namespaced_role_binding, WORKSPACE_BINDING,
             c.V1RoleBinding(
                 metadata=meta(WORKSPACE_BINDING),
                 role_ref=c.V1RoleRef(api_group="rbac.authorization.k8s.io", kind="ClusterRole",
                                      name=self.os_cfg["workspaceClusterRole"]),
                 subjects=[c.RbacV1Subject(kind="ServiceAccount", name=gw_sa, namespace=gw_ns)])),
            (net.create_namespaced_network_policy, net.replace_namespaced_network_policy, WORKSPACE_SSH_POLICY,
             c.V1NetworkPolicy(metadata=meta(WORKSPACE_SSH_POLICY), spec=c.V1NetworkPolicySpec(
                 pod_selector=c.V1LabelSelector(match_labels={"openshell.ai/managed-by": "openshell"}),
                 policy_types=["Ingress"],
                 ingress=[c.V1NetworkPolicyIngressRule(
                     _from=[c.V1NetworkPolicyPeer(
                         namespace_selector=c.V1LabelSelector(match_labels={"kubernetes.io/metadata.name": gw_ns}),
                         pod_selector=c.V1LabelSelector(match_labels=self.os_cfg["gatewayPodLabels"]))],
                     ports=[c.V1NetworkPolicyPort(port=2222, protocol="TCP")])]))),
        ]
        if self.mesh_ambient:
            # Workload <-> its supervisor over the mesh tunnel; nothing else is opened.
            peer = [c.V1NetworkPolicyPeer(pod_selector=c.V1LabelSelector(
                match_labels={"openshell.ai/boundary-role": "supervisor"}))]
            tunnel = [c.V1NetworkPolicyPort(port=MESH_TUNNEL_PORT, protocol="TCP")]
            objects.append((net.create_namespaced_network_policy, net.replace_namespaced_network_policy, MESH_POLICY,
                            c.V1NetworkPolicy(metadata=meta(MESH_POLICY), spec=c.V1NetworkPolicySpec(
                                pod_selector=c.V1LabelSelector(match_labels={"openshell.ai/boundary-role": "workload"}),
                                policy_types=["Ingress", "Egress"],
                                ingress=[c.V1NetworkPolicyIngressRule(_from=peer, ports=tunnel)],
                                egress=[c.V1NetworkPolicyEgressRule(to=peer, ports=tunnel)]))))
        for create, replace, name, body in objects:
            try:
                create(ctx.namespace, body)
            except c.ApiException as e:
                if e.status != 409:
                    raise
                replace(name, ctx.namespace, body)
        try:
            self._workspaces().create(ctx.namespace)
            ctx.logger.info(f"Registered OpenShell workspace '{ctx.namespace}'")
        except Exception as e:
            if _status(e) != "ALREADY_EXISTS":
                raise
        pb, dm = self._pb()
        workspace = self.client._stub.GetWorkspace(pb.GetWorkspaceRequest(name=ctx.namespace), timeout=30).workspace
        if workspace.status.phase != dm.WORKSPACE_PHASE_TERMINATING:
            return
        # A deleted agent's workspace, held by what its delete left (the provider, before the
        # delete waited for the sandbox). Finish the delete; the retry registers it anew.
        for what, step in self._workspace_cleanup(ctx):
            try:
                step()
            except Exception as cleanup_error:
                ctx.logger.info(f"Leftover OpenShell {what} of '{ctx.namespace}': {cleanup_error}")
        raise RuntimeError(f"OpenShell workspace '{ctx.namespace}' is still being deleted; "
                           "removed what held it, retrying")

    def _cluster_key(self):
        ns, name, key = self.os_cfg["modelKeySecret"].split("/", 2)
        data = self.k8s.client.CoreV1Api().read_namespaced_secret(name, ns).data or {}
        if not data.get(key):
            raise ValueError(f"Secret {ns}/{name} has no '{key}'")
        return base64.b64decode(data[key]).decode()

    def _ensure_provider(self, ctx):
        """The workspace's model provider; it holds the key, the sandbox sees a placeholder."""
        if not self.genai:
            return  # the AI Gateway takes no key
        pb, dm = self._pb()
        try:
            self.client._stub.GetProvider(pb.GetProviderRequest(
                workspace_scope=self._scope(ctx), name=self.os_cfg["providerName"]), timeout=30)
            # A key is minted once, with the provider; the gateway keeps it. Keys minted before
            # their routes were limited are limited now.
            if self.os_cfg["litellmAdminKey"]:
                self._limit_key_routes(ctx)
            return
        except Exception as e:
            if _status(e) != "NOT_FOUND":
                raise
        key = self._agent_key(ctx) if self.os_cfg["litellmAdminKey"] else self._cluster_key()
        provider = dm.Provider(
            metadata=dm.ObjectMeta(name=self.os_cfg["providerName"]), type=self.os_cfg["providerType"],
            credentials={"OPENAI_API_KEY": key}, profile_workspace="")
        self._rpc("CreateProvider", pb.CreateProviderRequest(workspace_scope=self._scope(ctx), provider=provider))
        ctx.logger.info(f"Created OpenShell provider in '{ctx.namespace}'")

    # ── LiteLLM: a key per agent, owned by its user ──────────────────────────
    def _litellm_http(self, path, body=None):
        """POST (GET with no body) to LiteLLM's API with the admin key; (status, parsed body)."""
        base = (self.os_cfg["modelBaseUrl"] or self.model_base_url).rstrip("/")
        base = base[:-3] if base.endswith("/v1") else base
        req = urllib.request.Request(f"{base}{path}", json.dumps(body).encode() if body is not None else None, {
            "Authorization": f"Bearer {self.os_cfg['litellmAdminKey']}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310: in-cluster LiteLLM URL
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, e.read()[:300].decode(errors="replace")

    @staticmethod
    def _get_json(url):
        """GET a model server's JSON, with no key: only its public model list is read."""
        with urllib.request.urlopen(url, timeout=5) as resp:  # nosec B310: the upstream LiteLLM lists
            return json.loads(resp.read() or b"null")

    def served_context(self, model_id):
        """The model's served context size, cached a minute; None when unknown.

        The model server's own figure (vLLM's max_model_len, at the upstream LiteLLM lists for the
        model) is what it enforces. LiteLLM's max_input_tokens is only a fallback: it is empty for a
        newly registered model and can be the model's published size rather than the served one.
        The AI Gateway serves the same models under the same names."""
        import time  # noqa: PLC0415
        cached = self._sizes.get(model_id)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        size = None
        try:
            size = self._lookup_context(model_id)
        except Exception:  # an unreachable LiteLLM or model leaves the size unknown, never the agent broken
            pass
        self._sizes[model_id] = (time.time(), size)
        return size

    def _lookup_context(self, model_id):
        """The model server's max_model_len: at the upstream LiteLLM lists for the model, else at
        the model's own URL (modelServerUrl, which needs no LiteLLM); else LiteLLM's figure."""
        entry = self._litellm_entry(model_id) if self.os_cfg["litellmAdminKey"] else None
        bases = [(entry.get("litellm_params") or {}).get("api_base") or ""] if entry else []
        if self.os_cfg["modelServerUrl"] and _MODEL_ID_RE.match(model_id or ""):
            bases.append(self.os_cfg["modelServerUrl"].replace("{model}", model_id))
        for base in bases:
            size = self._served_max(base)
            if size:
                return size
        return int(((entry or {}).get("model_info") or {}).get("max_input_tokens") or 0) or None

    def _litellm_entry(self, model_id):
        status, body = self._litellm_call("/model/info", None)
        entries = (body.get("data") or []) if status == 200 and isinstance(body, dict) else []
        return next((e for e in entries if e.get("model_name") == model_id), None)

    def _served_max(self, base):
        """max_model_len from a vLLM server's /models; 0 when it is not one or does not answer."""
        if not base.startswith(("http://", "https://")):
            return 0
        try:
            served = self._fetch_json(f"{base.rstrip('/')}/models")
            return max([int(m.get("max_model_len") or 0) for m in (served or {}).get("data") or []] or [0])
        except Exception:
            return 0

    @staticmethod
    def _limits(tpm, rpm):
        return {**({"tpm_limit": tpm} if tpm else {}), **({"rpm_limit": rpm} if rpm else {})}

    def _agent_key(self, ctx):
        """A new key for this agent (alias: its namespace), owned by its user, whom it creates if new."""
        # auto_create_key: LiteLLM otherwise mints the new user a key that nobody would hold.
        status, body = self._litellm_call("/user/new", {
            "user_id": ctx.owner, "user_email": ctx.owner, "auto_create_key": False,
            **self._limits(self.os_cfg["userTpmLimit"], self.os_cfg["userRpmLimit"])})
        if status not in (200, 409):  # 409: the user exists
            raise RuntimeError(f"LiteLLM user {ctx.owner}: HTTP {status}: {body}")
        # An alias can outlive its provider (a failed create); aliases are unique.
        self._litellm_call("/key/delete", {"key_aliases": [ctx.namespace]})
        status, body = self._litellm_call("/key/generate", {
            "key_alias": ctx.namespace, "user_id": ctx.owner, "allowed_routes": AGENT_KEY_ROUTES,
            "metadata": {"agent": ctx.name, "agent_namespace": ctx.namespace, "runtime": "openshell"},
            **self._limits(self.os_cfg["agentTpmLimit"], self.os_cfg["agentRpmLimit"])})
        if status != 200 or not isinstance(body, dict) or not body.get("key"):
            raise RuntimeError(f"LiteLLM key for {ctx.namespace}: HTTP {status}: {body}")
        ctx.logger.info(f"Minted LiteLLM key '{ctx.namespace}' for user {ctx.owner}")
        return body["key"]

    def _limit_key_routes(self, ctx):
        """Limit the agent's key, found by its alias, to AGENT_KEY_ROUTES. Never raises: a key
        left unlimited is logged, and the agent still runs."""
        try:
            status, body = self._litellm_call(
                f"/key/list?key_alias={urllib.parse.quote(ctx.namespace)}&return_full_object=true", None)
            keys = (body.get("keys") or []) if status == 200 and isinstance(body, dict) else []
            for key in keys:
                if not isinstance(key, dict) or sorted(key.get("allowed_routes") or []) == sorted(AGENT_KEY_ROUTES):
                    continue
                status, body = self._litellm_call("/key/update", {"key": key["token"], "allowed_routes": AGENT_KEY_ROUTES})
                if status != 200:
                    raise RuntimeError(f"HTTP {status}: {body}")
                ctx.logger.info(f"Limited LiteLLM key '{ctx.namespace}' to model routes")
        except Exception as e:
            ctx.logger.warning(f"Could not limit LiteLLM key '{ctx.namespace}' to model routes: {e}")

    # ── Sandbox ──────────────────────────────────────────────────────────────
    @staticmethod
    def _tool_credentials(ctx):
        """{file: value} for the identity proxy's Secret; empty clears a revoked PAT."""
        return {GITHUB_TOKEN_CRED_FILE: ctx.github_token} if ctx.github_token else {}

    @staticmethod
    def _requested_tools(ctx, registry):
        return requested_tools(ctx.skills, ((ctx.spec or {}).get("owner") or {}).get("username"), registry)

    def _remote_tools(self, ctx):
        """[{name, url, transport, credentials, values}] of the agent's remote Tools whose keys
        are all there, read once per reconcile. One left out is said so (no connection yet)."""
        cached = getattr(ctx, "_remote_tools", None)
        if cached is not None:
            return cached
        registry, found, envs = self.core.tools(), [], set()
        for skill in self._requested_tools(ctx, registry):
            entry = registry[skill]
            if not entry.get("credentials"):
                continue
            names = {_key_env(skill, k["key"]) for k in entry["credentials"]["keys"]}
            if names & envs:  # e.g. tools a-b and a_b: one placeholder must never mean two values
                ctx.logger.warning(f"agent '{ctx.name}': tool '{skill}' has a key name another tool has; it is left out")
                continue
            got = self.core.tool_secret(ctx.spec, skill, entry["credentials"], ctx.logger, owner=entry.get("owner"))
            if got:
                values, version = got
                envs |= names
                found.append({**entry, "name": skill, "values": values, "version": version})
        ctx._remote_tools = found
        return found

    def _mcp_wiring(self, ctx):
        """(servers for the harness config, routes for the identity proxy), from one pass so they agree."""
        servers = {t["name"]: {"url": t["url"], "transport": "sse"}
                   for t in ctx.custom_tools if t.get("name") and t.get("url")}
        # A remote server without all its keys would only refuse the agent: it is left out.
        for tool in self._remote_tools(ctx):
            servers[tool["name"]] = {"url": tool["url"], "transport": tool["transport"], "headers": {
                k["header"]: ("Bearer " if k["style"] == "bearer" else "") + f"${{{_key_env(tool['name'], k['key'])}}}"
                for k in tool["credentials"]["keys"]}}
        registry = self.core.tools()
        identity_scopes = {}
        for skill in self._requested_tools(ctx, registry):
            entry = registry[skill]
            if entry.get("credentials"):
                continue
            if entry.get("requiresIdentity"):
                identity_scopes[skill] = f"mcp-{skill}"
            servers[skill] = {"url": entry["url"], "transport": entry.get("transport", "sse")}
        # Ports follow sorted skill names, so an unchanged skill set never rolls the proxy.
        routes = {}
        for i, skill in enumerate(sorted(identity_scopes)):
            if i >= self.identity_proxy_port_span:
                ctx.logger.warning(f"agent '{ctx.name}': {len(identity_scopes)} identity tools exceeds "
                                   f"the proxy port span {self.identity_proxy_port_span}; '{skill}' omitted")
                servers.pop(skill)
                continue
            port = self.identity_proxy_port_base + i
            upstream = urllib.parse.urlsplit(servers[skill]["url"])
            routes[port] = {"url": servers[skill]["url"], "scope": identity_scopes[skill]}
            if skill == "github" and ctx.github_token:
                routes[port]["credHeaders"] = {GITHUB_TOKEN_HEADER: GITHUB_TOKEN_CRED_FILE}
            servers[skill]["url"] = urllib.parse.urlunsplit((
                "http", f"{IDENTITY_PROXY_SERVICE}.{ctx.namespace}.svc.cluster.local:{port}",
                upstream.path, upstream.query, ""))
        return servers, routes

    def model_gateway(self, ctx):
        """(provider, base URL, key) for the agent's spec.model.provider; genai-gateway by default."""
        requested = (ctx.model or {}).get("provider")
        if not self.genai:
            return AI_GATEWAY_PROVIDER, self.os_cfg["aiGatewayUrl"] or self.model_base_url, NO_KEY
        if requested == AI_GATEWAY_PROVIDER and self.os_cfg["aiGatewayUrl"]:
            return AI_GATEWAY_PROVIDER, self.os_cfg["aiGatewayUrl"], NO_KEY
        # A secret reference the supervisor resolves to the provider's key, never the key itself.
        return self.os_cfg["providerName"], self.os_cfg["modelBaseUrl"] or self.model_base_url, "${OPENAI_API_KEY}"

    def _model_vars(self, ctx):
        """spec.model over the cluster default, field by field, with the provider named after the
        gateway it really uses."""
        m = ctx.model or {}
        model_id = m.get("id") or self.model_id
        provider, base_url, _ = self.model_gateway(ctx)
        return {
            "model_ref": f"{provider}/{model_id}",
            "model_provider": provider,
            "model_id": model_id,
            "model_name": m.get("name") or m.get("id") or self.model_name,
            "model_base_url": base_url,
            "context_window": self._context_window(ctx, model_id, m),
        }

    def _context_window(self, ctx, model_id, m):
        """The size the harness plans for: never more than the model serves, never left to a
        harness default that outgrows it.

        The agent's own size if given (the console sets it from the gateway's list), else the
        cluster setting for the cluster's own model, else what the model serves, else a
        conservative fallback. Notes go to ctx.model_notes for the agent's ModelContext condition."""
        notes = []
        served = self.served_context(model_id)
        default = self.cfg["model"]["contextWindow"] if model_id == self.model_id and not m.get("baseUrl") else 0
        size = int(m.get("contextWindow") or 0) or default or served or 0
        if not size:
            size = FALLBACK_CONTEXT_WINDOW
            notes.append(f"the context size of '{model_id}' is unknown; assumed {size}")
        elif served and size > served:
            notes.append(f"{size} is more than '{model_id}' serves; capped at {served}")
            size = served
        if size < MIN_CONTEXT_WINDOW:
            notes.append(f"{size} tokens is under the {MIN_CONTEXT_WINDOW} an agent needs; long conversations will fail")
        ctx.context_window, ctx.model_notes = size, notes
        return size

    def _config_json(self, ctx):
        return self.harness(ctx).config(self, ctx)

    def _policy(self, ctx, routes):
        """Default deny, plus exactly what this agent needs. The provider adds the model endpoint."""
        from google.protobuf import json_format  # noqa: PLC0415
        from openshell._proto import sandbox_pb2  # noqa: PLC0415
        node = [{"path": b} for b in self.harness(ctx).binaries]
        rules = {}
        if routes:
            proxy = f"{IDENTITY_PROXY_SERVICE}.{ctx.namespace}.svc.cluster.local"
            rules["identity_proxy"] = {"name": "agent-identity-proxy", "binaries": node, "endpoints": [
                _endpoint(proxy, port, "rest") for port in sorted(routes)]}
        direct = [_url_endpoint(t["url"]) for t in ctx.custom_tools or [] if t.get("url")]
        if not self.genai and self.cfg.get("embeddingBaseUrl"):
            direct.append(_url_endpoint(self.cfg["embeddingBaseUrl"]))  # with LiteLLM, embeddings go there
        provider, base_url, _ = self.model_gateway(ctx)
        if provider == AI_GATEWAY_PROVIDER:
            direct.append(_url_endpoint(base_url))  # genai-gateway's endpoint comes with the provider
        endpoints = []
        for ep in direct:
            if ep and ep not in endpoints:  # the AI Gateway can be both the chat and the embedding host
                endpoints.append(ep)
        if endpoints:
            rules["agent_services"] = {"name": "agent-services", "binaries": node, "endpoints": endpoints}
        # OpenShell refuses a provider whose host an uninspected rule also reaches: the token
        # could leave around the proxy. Such an allowlist entry gives way to the Tool.
        remote_hosts = [urllib.parse.urlsplit(t["url"]).hostname for t in self._remote_tools(ctx)]
        allowlist = []
        for entry in ctx.spec.get("webFetchAllowlist") or []:
            domain = _web_domain(entry)
            covered = [h for h in remote_hosts if domain and _covers(domain, h)]
            if covered:
                ctx.logger.warning(f"webFetchAllowlist entry {entry!r} is skipped: {covered[0]} is a "
                                   "remote tool's server, reached only with its keys")
            else:
                allowlist.append(entry)
        web = _web_hosts(allowlist, ctx.logger)
        if web:
            rules["web_fetch"] = {"name": "web-fetch-allowlist", "binaries": node,
                                  "endpoints": [{"host": h, "ports": [80, 443], "allowed_ips": PUBLIC_IP_RANGES}
                                                for h in web]}
        if self.os_cfg["pypi"]:
            rules["pypi"] = {"name": "pypi", "binaries": [{"path": PYTHON}],
                             "endpoints": [_endpoint(h, 443) for h in PYPI_HOSTS]}
        return json_format.ParseDict({
            "version": 1,
            "filesystem": {"include_workdir": True, "read_only": READ_ONLY_PATHS, "read_write": READ_WRITE_PATHS},
            "landlock": {"compatibility": "best_effort"},
            "network_policies": rules,
        }, sandbox_pb2.SandboxPolicy())

    def _create_sandbox(self, ctx):
        harness = self.harness(ctx)
        if not harness.image:
            raise ValueError(f"no sandbox image is set for the {harness.name} harness")
        from google.protobuf import struct_pb2  # noqa: PLC0415
        from openshell.sandbox import ServiceExposure  # noqa: PLC0415
        pb, _ = self._pb()
        _, routes = self._mcp_wiring(ctx)
        config = self._config_json(ctx)
        annotations = {DNS_CAPTURE_ANNOTATION: "false"} if self.mesh_ambient else {}
        resources = struct_pb2.Struct()
        resources.update(self.os_cfg["resources"])  # fixed at creation, like the image
        spec = pb.SandboxSpec(
            template=pb.SandboxTemplate(image=harness.image, annotations=annotations,
                                        resources=resources),
            policy=self._policy(ctx, routes),
            providers=([self.os_cfg["providerName"]] if self.genai else []) + self._sync_tool_providers(ctx),
            environment={"HOME": "/sandbox", "TMPDIR": "/tmp",  # nosec B108: sandbox-local tmp
                         **harness.environment(config)},
            command=harness.command,
            restart_policy=pb.SANDBOX_RESTART_POLICY_ALWAYS)
        self.client.create(
            workspace=ctx.namespace, name=ctx.name, spec=spec,
            labels={"intel-stack.io/agent": ctx.name, "intel-stack.io/owner": ctx.owner.replace("@", "_at_")},
            service_exposures=[ServiceExposure(service=SERVICE_NAME, target_port=harness.port)])
        ctx.logger.info(f"Created OpenShell sandbox '{ctx.name}' in workspace '{ctx.namespace}'")

    # ── Files ────────────────────────────────────────────────────────────────
    def _exec(self, ctx, argv, stdin=None, timeout=60):
        res = self.client.exec(ctx.name, argv, workspace=ctx.namespace, stdin=stdin,
                               timeout_seconds=timeout, no_login_shell=True)
        if res.exit_code != 0:
            raise RuntimeError(f"exit {res.exit_code}: {res.stderr[:200]!r}")
        return res

    def _write(self, ctx, path, content):
        # The path is an argument, never script text.
        self._exec(ctx, ["sh", "-c", 'mkdir -p "$(dirname "$1")" && cat > "$1"', "write", path],
                   stdin=content.encode() if isinstance(content, str) else content)

    def _seed_files(self, ctx, files):
        """Write spec.workspace files; content is plain text or "base64:<data>"."""
        seeded = []
        for rel, content in files.items():
            rel = str(rel).strip("/")
            if not _WORKSPACE_PATH_RE.match(rel) or ".." in rel.split("/"):
                ctx.logger.warning(f"Skipping unsafe workspace path '{rel}'")
                continue
            content = content or ""
            data = base64.b64decode(content[len("base64:"):]) if content.startswith("base64:") else content.encode()
            try:
                self._write(ctx, f"{self.harness(ctx).workspace}/{rel}", data)
                seeded.append(rel)
            except Exception as e:
                ctx.logger.warning(f"Could not seed '{rel}' for '{ctx.name}': {e}")
        if seeded:
            ctx.logger.info(f"Seeded {len(seeded)} workspace file(s) for '{ctx.name}'")
