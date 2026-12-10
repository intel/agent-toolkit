# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""The runtime and the OpenClaw harness: wiring, policy, config, workspace and sandbox lifecycle,
against fakes."""
import base64
import json
import types
import unittest
from unittest import mock
import urllib.parse

from google.protobuf import json_format

import openshell_adapter as oa
from harness import OpenClawHarness as OC

TOOLS = {
    "memory": {"url": "http://mcp-memory-server.agent-operator-system.svc.cluster.local:8000/sse",
               "requiresIdentity": True, "alwaysOn": True, "aliases": []},
    "github": {"url": "http://mcp-github-server.agent-operator-system.svc.cluster.local:8000/sse",
               "requiresIdentity": True, "alwaysOn": False, "aliases": []},
}
KEY = "sk-cluster-key"
LITELLM = "http://litellm.litellm.svc.cluster.local:4000/v1"


class _Logger:
    def __init__(self):
        self.infos, self.warnings, self.errors = [], [], []

    def info(self, m):
        self.infos.append(m)

    def warning(self, m):
        self.warnings.append(m)

    def error(self, m):
        self.errors.append(m)


class _Status(Exception):
    """A gateway error with a gRPC status, as the SDK raises them."""

    def __init__(self, name):
        super().__init__(name)
        self._name = name

    def code(self):
        return types.SimpleNamespace(name=self._name)


class _ApiException(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


class _K8s:
    """kubernetes.client stand-in: model classes return their kwargs, API calls are recorded."""

    def __init__(self):
        self.calls = []
        self.secrets = {}  # (namespace, name): data, for Secrets the adapter makes
        self.ApiException = _ApiException
        k8s = self

        class _Api:
            def __getattr__(self, name):
                def call(*args, **kwargs):
                    k8s.calls.append((name, args))
                    if name in ("create_namespaced_secret", "replace_namespaced_secret"):
                        body = args[-1]
                        key = (body["metadata"]["namespace"], body["metadata"]["name"])
                        if name == "create_namespaced_secret" and key in k8s.secrets:
                            raise _ApiException(409)
                        k8s.secrets[key] = {k: base64.b64encode(v.encode()).decode()
                                            for k, v in body["string_data"].items()}
                    if name == "read_namespaced_secret":
                        secret, ns = args
                        if secret == OC.password_secret:
                            if (ns, secret) not in k8s.secrets:
                                raise _ApiException(404)
                            return types.SimpleNamespace(data=k8s.secrets[(ns, secret)])
                        return types.SimpleNamespace(data={"api_key": base64.b64encode(KEY.encode()).decode()})
                return call

        for api in ("CoreV1Api", "RbacAuthorizationV1Api", "NetworkingV1Api"):
            setattr(self, api, _Api)

    def __getattr__(self, name):
        if name.startswith("V1") or name.startswith("RbacV1"):
            return lambda **kw: {"kind": name, **kw}
        raise AttributeError(name)


class _Stub:
    def __init__(self, provider_exists=False, sandbox_providers=("genai-gateway",),
                 image="registry/openclaw-sandbox:1", workspace_phase=1):
        self.calls, self.provider_exists, self.sandbox_providers = [], provider_exists, list(sandbox_providers)
        self.image, self.workspace_phase = image, workspace_phase  # 1: WORKSPACE_PHASE_ACTIVE
        self.tool_providers, self.profiles = {}, {}

    def __getattr__(self, method):
        def call(request, timeout=None):
            self.calls.append((method, request))
            if method == "GetProvider" and request.name.startswith(oa.TOOL_PROVIDER_PREFIX):
                if request.name not in self.tool_providers:
                    raise _Status("NOT_FOUND")
                return types.SimpleNamespace(provider=self.tool_providers[request.name])
            if method in ("CreateProvider", "UpdateProvider") and request.provider.metadata.name.startswith(
                    oa.TOOL_PROVIDER_PREFIX):
                self.tool_providers[request.provider.metadata.name] = request.provider
            if method == "GetProviderProfile":
                if request.id not in self.profiles:
                    raise _Status("NOT_FOUND")
                return types.SimpleNamespace(profile=self.profiles[request.id])
            if method == "ImportProviderProfiles":
                for item in request.profiles:
                    self.profiles[item.profile.id] = item.profile
            if method == "ListProviderProfiles":
                return types.SimpleNamespace(profiles=[types.SimpleNamespace(id=i) for i in self.profiles],
                                             next_page_token="")
            if method == "DeleteProviderProfile":
                self.profiles.pop(request.id, None)
            if method == "GetProvider" and not self.provider_exists:
                raise _Status("NOT_FOUND")
            if method == "GetWorkspace":
                return types.SimpleNamespace(workspace=types.SimpleNamespace(
                    status=types.SimpleNamespace(phase=self.workspace_phase)))
            if method == "GetSandbox":
                return types.SimpleNamespace(sandbox=types.SimpleNamespace(
                    spec=types.SimpleNamespace(providers=self.sandbox_providers,
                                               template=types.SimpleNamespace(image=self.image))))
            return types.SimpleNamespace()
        return call


class _Client:
    def __init__(self, exists=False, phase=2):
        self.exists, self.phase = exists, phase  # 2 Ready, 7 Stopped
        self.failing = ()  # methods that raise
        self._stub = _Stub()
        self.created, self.execs, self.calls = [], [], []

    def get(self, name, *, workspace):
        if not self.exists:
            raise _Status("NOT_FOUND")
        return types.SimpleNamespace(phase=self.phase, conditions=(types.SimpleNamespace(type="Ready", status="True"),))

    def create(self, **kw):
        self.created.append(kw)

    def exec(self, name, argv, *, workspace, stdin=None, timeout_seconds=None, no_login_shell=False):
        self.execs.append((argv, stdin))
        return types.SimpleNamespace(exit_code=0, stdout="", stderr="")

    def __getattr__(self, name):  # stop, start, wait_ready, wait_stopped, delete
        def call(*args, **kwargs):
            self.calls.append(name)
            if name in self.failing:
                raise _Status("UNAVAILABLE")
        return call


def oa_pb():
    return oa.OpenShellAdapter._pb()[1]


class _Workspaces:
    def __init__(self, exists=False):
        self.exists, self.created = exists, []

    def create(self, name):
        if self.exists:
            raise _Status("ALREADY_EXISTS")
        self.created.append(name)

    def delete(self, name, allow_missing=False):
        self.deleted = True


def _ctx(name="oss", username="vkumar4", skills=("shell", "github"), allowlist=(), files=None):
    return types.SimpleNamespace(
        name=name, namespace=f"agent-{username}-{name}", cr_namespace=f"user-{username}",
        owner=f"{username}@example.com", skills=list(skills), custom_tools=[], tools_deny=[],
        github_token="ghp-own", model={}, workspace_files=files or {}, runtime="openclaw",
        spec={"webFetchAllowlist": list(allowlist), "owner": {"username": username}}, logger=_Logger())


def _adapter(env=None, client=None, workspaces=None, mesh=False, litellm=None, tools=None, secrets=None):
    k8s = _K8s()
    routes_applied = []
    client = client or _Client()

    def apply_identity_proxy(name, ns, routes, logger, tool_credentials=None, running=True):
        routes_applied.append(routes)
        client.proxy_running = running

    core = types.SimpleNamespace(
        k8s=types.SimpleNamespace(client=k8s), tools=lambda: {**TOOLS, **(tools or {})}, mesh_ambient=mesh,
        # (values, version): the version follows the values, as a Secret's resourceVersion does.
        tool_secret=lambda spec, tool, creds, logger, owner=None: (
            ((secrets or {})[tool], json.dumps((secrets or {})[tool], sort_keys=True)) if tool in (secrets or {}) else None),
        identity_proxy_port_base=8901, identity_proxy_port_span=16,
        apply_identity_proxy=apply_identity_proxy,
        scale_identity_proxy=lambda ns, replicas, logger: client.calls.append(f"proxy={replicas}"))
    cfg = oa.config_from_env({"MODEL_ID": "qwen", "MODEL_PROVIDER": "genai-gateway",
                              "MODEL_BASE_URL": "http://ai-gateway.envoy-gateway-system.svc.cluster.local/v1",
                              "OPENSHELL_MODEL_BASE_URL": LITELLM,
                              "OPENSHELL_SANDBOX_IMAGE": "registry/openclaw-sandbox:1", **(env or {})})
    a = oa.OpenShellAdapter(core, cfg, client_factory=lambda: client, litellm=litellm)
    a._workspaces = lambda: workspaces or _Workspaces()
    return a, client, k8s, routes_applied


def _rules(a, ctx):
    _, routes = a._mcp_wiring(ctx)
    return json_format.MessageToDict(a._policy(ctx, routes), preserving_proto_field_name=True)


class PolicyTest(unittest.TestCase):
    def test_identity_proxy_ports_are_the_only_mcp_endpoints(self):
        a, *_ = _adapter()
        ctx = _ctx()
        servers, routes = a._mcp_wiring(ctx)
        self.assertEqual({r["scope"] for r in routes.values()}, {"mcp-github", "mcp-memory"})
        proxy = _rules(a, ctx)["network_policies"]["identity_proxy"]
        self.assertEqual([e["port"] for e in proxy["endpoints"]], sorted(routes))
        self.assertTrue(all(e["host"] == "identity-proxy.agent-vkumar4-oss.svc.cluster.local"
                            for e in proxy["endpoints"]))
        self.assertEqual(proxy["binaries"], [{"path": b} for b in OC.binaries])

    def test_web_allowlist_covers_subdomains_at_any_depth_and_skips_what_is_no_domain(self):
        a, *_ = _adapter()
        bad = ["*", "*.com", "com", "10.0.0.1", "https://x.org/a", "a..b.com"]
        ctx = _ctx(allowlist=[" Docs.Python.org. ", "*.github.com", "docs.python.org", *bad])
        web = _rules(a, ctx)["network_policies"]["web_fetch"]["endpoints"]
        self.assertEqual([e["host"] for e in web],
                         ["docs.python.org", "**.docs.python.org", "github.com", "**.github.com"])
        self.assertTrue(all(e["ports"] == [80, 443] for e in web))
        self.assertEqual(sum("is not a domain" in w for w in ctx.logger.warnings), len(bad))

    def test_no_allowlist_means_no_web_rule_and_pypi_can_be_turned_off(self):
        a, *_ = _adapter({"OPENSHELL_PYPI_ENABLED": "false"})
        rules = _rules(a, _ctx())["network_policies"]
        self.assertNotIn("web_fetch", rules)
        self.assertNotIn("pypi", rules)

    def test_pypi_is_for_python_only(self):
        a, *_ = _adapter()
        pypi = _rules(a, _ctx())["network_policies"]["pypi"]
        self.assertEqual([e["host"] for e in pypi["endpoints"]], oa.PYPI_HOSTS)
        self.assertEqual(pypi["binaries"], [{"path": oa.PYTHON}])
        self.assertNotIn("**", oa.PYTHON)  # OpenShell 0.1.x rejects ** in binary paths

    def test_filesystem_writes_only_to_sandbox_and_tmp(self):
        a, *_ = _adapter()
        fs = _rules(a, _ctx())["filesystem"]
        self.assertEqual(fs["read_write"], oa.READ_WRITE_PATHS)
        self.assertNotIn("/sandbox", fs["read_only"])


class ConfigTest(unittest.TestCase):
    def setUp(self):
        a, *_ = _adapter()
        self.cfg = json.loads(a._config_json(_ctx(skills=["github"])))

    def test_users_come_only_through_the_loopback_relay(self):
        gw = self.cfg["gateway"]
        self.assertEqual(gw["trustedProxies"], ["127.0.0.1/32"])
        self.assertEqual(gw["auth"]["mode"], "trusted-proxy")
        self.assertEqual(gw["auth"]["trustedProxy"]["userHeader"], "x-gw-user")
        self.assertEqual(gw["controlUi"]["basePath"], "/gw/user-vkumar4/oss")
        # OpenClaw will not start without a mode, and must serve on loopback only.
        self.assertEqual((gw["mode"], gw["bind"], gw["port"]), ("local", "loopback", OC.port))

    def test_only_the_owner_is_admin_of_the_dashboard(self):
        auth = self.cfg["gateway"]["auth"]
        self.assertEqual(auth["identityScopes"], {"vkumar4@example.com": ["operator.admin"]})
        # Everyone else signed in (grantees) gets OpenClaw's default scopes, which exclude admin.
        self.assertNotIn("scopes", auth["trustedProxy"]["deviceAutoApprove"])

    def test_an_owner_without_an_email_makes_nobody_admin(self):
        a, *_ = _adapter()
        ctx = _ctx()
        ctx.owner = "unknown"
        self.assertNotIn("identityScopes", json.loads(a._config_json(ctx))["gateway"]["auth"])

    def test_openclaw_s_own_loopback_clients_get_a_password_that_stays_the_same(self):
        a, _, k8s, _ = _adapter()
        ctx = _ctx()
        first = json.loads(a._config_json(ctx))["gateway"]["auth"]
        self.assertEqual(first["mode"], "trusted-proxy")  # users still come only through the relay
        self.assertGreaterEqual(len(first["password"]), 32)
        # The same file on every render, so a rewrite does not restart OpenClaw.
        self.assertEqual(a._config_json(ctx), a._config_json(ctx))
        self.assertEqual(json.loads(a._config_json(ctx))["gateway"]["auth"]["password"], first["password"])
        self.assertEqual([c for c, _ in k8s.calls].count("create_namespaced_secret"), 1)
        secret = next(args[-1] for c, args in k8s.calls if c == "create_namespaced_secret")
        self.assertEqual(secret["metadata"]["namespace"], "agent-vkumar4-oss")
        self.assertEqual(secret["metadata"]["labels"]["app.kubernetes.io/managed-by"], "agent-operator")

    def test_each_agent_has_its_own_gateway_password(self):
        a, *_ = _adapter()
        one = json.loads(a._config_json(_ctx(name="one")))["gateway"]["auth"]["password"]
        two = json.loads(a._config_json(_ctx(name="two")))["gateway"]["auth"]["password"]
        self.assertNotEqual(one, two)

    def test_a_password_secret_without_a_password_is_refilled(self):
        a, _, k8s, _ = _adapter()
        k8s.secrets[("agent-vkumar4-oss", OC.password_secret)] = {}
        password = json.loads(a._config_json(_ctx()))["gateway"]["auth"]["password"]
        self.assertTrue(password)
        self.assertIn("replace_namespaced_secret", [c for c, _ in k8s.calls])
        self.assertEqual(json.loads(a._config_json(_ctx()))["gateway"]["auth"]["password"], password)

    def test_model_goes_to_the_provider_endpoint_with_a_placeholder_key(self):
        provider = self.cfg["models"]["providers"]["genai-gateway"]
        self.assertEqual(provider["baseUrl"], LITELLM)
        self.assertEqual(provider["apiKey"], "${OPENAI_API_KEY}")

    def test_exec_is_on_even_without_the_shell_skill_and_no_fetch_proxy(self):
        self.assertEqual(self.cfg["tools"]["exec"], {"mode": "full"})
        self.assertNotIn("web", self.cfg["tools"])


AIGW = "http://ai-gateway.envoy-gateway-system.svc.cluster.local/v1"


class _LiteLLM:
    """LiteLLM's management API: records calls, answers like the real one."""

    def __init__(self, user_exists=False, generate_status=200, models=None, keys=None):
        self.calls, self.user_exists, self.generate_status = [], user_exists, generate_status
        self.models, self.keys = models or [], keys or []

    def __call__(self, path, body):
        self.calls.append((path, body))
        if path == "/model/info":
            return 200, {"data": self.models}
        if path.startswith("/key/list"):
            return 200, {"keys": self.keys}
        if path == "/user/new":
            return (409, "exists") if self.user_exists else (200, {"user_id": body["user_id"]})
        if path == "/key/generate":
            return (self.generate_status, {"key": "sk-agent-own"} if self.generate_status == 200 else "denied")
        return 200, {}


ADMIN = {"LITELLM_ADMIN_KEY": "sk-admin", "OPENSHELL_AGENT_TPM_LIMIT": "50000", "OPENSHELL_USER_RPM_LIMIT": "60"}


class AgentKeyTest(unittest.TestCase):
    def test_each_agent_gets_its_own_key_owned_by_its_user(self):
        ll = _LiteLLM()
        a, client, *_ = _adapter(ADMIN, litellm=ll)
        a.create(_ctx())
        paths = [p for p, _ in ll.calls if p != "/model/info"]
        self.assertEqual(paths, ["/user/new", "/key/delete", "/key/generate"])
        user, gen = ll.calls[0][1], ll.calls[2][1]
        self.assertEqual((user["user_id"], user.get("rpm_limit")), ("vkumar4@example.com", 60))
        self.assertIs(user["auto_create_key"], False)  # else LiteLLM mints the user a key nobody holds
        self.assertEqual((gen["key_alias"], gen["user_id"], gen.get("tpm_limit")),
                         ("agent-vkumar4-oss", "vkumar4@example.com", 50000))
        req = next(r for m, r in client._stub.calls if m == "CreateProvider")
        self.assertEqual(dict(req.provider.credentials), {"OPENAI_API_KEY": "sk-agent-own"})  # not the cluster key

    def test_an_existing_user_is_fine_and_an_existing_provider_mints_nothing(self):
        ll = _LiteLLM(user_exists=True)
        a, *_ = _adapter(ADMIN, litellm=ll)
        a.create(_ctx())
        self.assertIn("/key/generate", [p for p, _ in ll.calls])
        ll2 = _LiteLLM()
        client = _Client()
        client._stub = _Stub(provider_exists=True)
        a2, *_ = _adapter(ADMIN, client=client, litellm=ll2)
        a2.create(_ctx())
        # A key is minted once, with the provider; an existing one is only checked.
        self.assertFalse([p for p, _ in ll2.calls if p in ("/user/new", "/key/generate", "/key/delete")])

    def test_an_agent_key_may_call_models_only(self):
        ll = _LiteLLM()
        a, *_ = _adapter(ADMIN, litellm=ll)
        a.create(_ctx())
        routes = next(b for p, b in ll.calls if p == "/key/generate")["allowed_routes"]
        self.assertIn("/v1/chat/completions", routes)
        self.assertIn("/v1/embeddings", routes)
        for route in ("/key/generate", "/key/list", "/key/info", "/user/new", "/model/info"):
            self.assertNotIn(route, routes)  # the supervisor adds the key to anything the sandbox sends

    def _existing(self, keys):
        ll = _LiteLLM(keys=keys)
        client = _Client()
        client._stub = _Stub(provider_exists=True)
        a, *_ = _adapter(ADMIN, client=client, litellm=ll)
        ctx = _ctx()
        a.create(ctx)
        return ll, ctx

    def test_an_existing_key_with_every_route_is_limited(self):
        ll, ctx = self._existing([{"token": "hash-1", "key_alias": "agent-vkumar4-oss", "allowed_routes": []}])
        self.assertIn("/key/list?key_alias=agent-vkumar4-oss&return_full_object=true", [p for p, _ in ll.calls])
        self.assertIn(("/key/update", {"key": "hash-1", "allowed_routes": oa.AGENT_KEY_ROUTES}), ll.calls)
        ll, _ = self._existing([{"token": "hash-1", "key_alias": "agent-vkumar4-oss",
                                 "allowed_routes": list(reversed(oa.AGENT_KEY_ROUTES))}])
        self.assertNotIn("/key/update", [p for p, _ in ll.calls])  # already limited

    def test_a_failed_limit_is_a_warning_not_a_failed_agent(self):
        def refuses(path, body):
            if path.startswith("/key/list"):
                return 200, {"keys": [{"token": "hash-1", "allowed_routes": []}]}
            return (403, "denied") if path == "/key/update" else (200, {})
        client = _Client()
        client._stub = _Stub(provider_exists=True)
        a, *_ = _adapter(ADMIN, client=client, litellm=refuses)
        ctx = _ctx()
        a.create(ctx)
        self.assertTrue(any("Could not limit" in w for w in ctx.logger.warnings))

    def test_a_refused_key_stops_the_create(self):
        a, client, *_ = _adapter(ADMIN, litellm=_LiteLLM(generate_status=403))
        with self.assertRaises(RuntimeError):
            a.create(_ctx())
        self.assertFalse(any(m == "CreateProvider" for m, _ in client._stub.calls))

    def test_without_an_admin_key_the_cluster_key_is_used(self):
        ll = _LiteLLM()
        a, client, *_ = _adapter(litellm=ll)
        a.create(_ctx())
        self.assertEqual(ll.calls, [])
        req = next(r for m, r in client._stub.calls if m == "CreateProvider")
        self.assertEqual(dict(req.provider.credentials), {"OPENAI_API_KEY": KEY})

    def test_delete_removes_the_agent_s_key(self):
        ll = _LiteLLM()
        a, *_ = _adapter(ADMIN, litellm=ll)
        a.delete(_ctx())
        self.assertIn(("/key/delete", {"key_aliases": ["agent-vkumar4-oss"]}), ll.calls)


    def test_delete_waits_for_the_sandbox_before_its_provider_and_workspace(self):
        client = _Client()
        client.unavailable = ()
        client.delete = lambda name, workspace, allow_missing=False: (
            client.calls.append("delete"), types.SimpleNamespace(sandbox_id="sb-1"))[1]
        a, client, *_ = _adapter(client=client)
        a.delete(_ctx())
        self.assertEqual(client.calls, ["delete", "wait_deleted"])
        self.assertIn("DeleteProvider", [m for m, _ in client._stub.calls])  # after the wait

    def test_a_workspace_left_terminating_is_cleaned_up_and_create_retries(self):
        ws = _Workspaces(exists=True)  # registering a Terminating workspace says it exists
        client = _Client()
        client._stub = _Stub(workspace_phase=oa_pb().WORKSPACE_PHASE_TERMINATING)
        a, client, *_ = _adapter(client=client, workspaces=ws)
        with self.assertRaisesRegex(RuntimeError, "still being deleted"):
            a.create(_ctx())
        self.assertIn("DeleteProvider", [m for m, _ in client._stub.calls])
        self.assertTrue(getattr(ws, "deleted", False))
        self.assertEqual(client.created, [])

    def test_a_tool_s_provider_profile_left_in_the_workspace_is_deleted(self):
        # Left by an earlier agent of the same name, it held the workspace ("still contains
        # resources: provider profile") and the new agent never started.
        ws = _Workspaces(exists=True)
        client = _Client()
        client._stub = _Stub(workspace_phase=oa_pb().WORKSPACE_PHASE_TERMINATING)
        client._stub.profiles = {oa.TOOL_PROFILE_PREFIX + "vkumar4-github-pat": object(), "someone-else": object()}
        a, client, *_ = _adapter(client=client, workspaces=ws)
        with self.assertRaisesRegex(RuntimeError, "still being deleted"):
            a.create(_ctx())
        self.assertEqual(list(client._stub.profiles), ["someone-else"])

    def test_delete_removes_the_tools_provider_profiles(self):
        a, client, *_ = _adapter()
        client._stub.profiles = {oa.TOOL_PROFILE_PREFIX + "vkumar4-jira": object()}
        a.delete(_ctx())
        self.assertEqual(client._stub.profiles, {})


class ModelGatewayTest(unittest.TestCase):
    def _config(self, model, env=None):
        a, *_ = _adapter(env)
        ctx = _ctx(skills=["github"])
        ctx.model = model
        return a, ctx, json.loads(a._config_json(ctx))

    def test_genai_gateway_is_the_default_and_its_key_is_a_placeholder(self):
        _, _, cfg = self._config({})
        provider = cfg["models"]["providers"]["genai-gateway"]
        self.assertEqual((provider["baseUrl"], provider["apiKey"]), (LITELLM, "${OPENAI_API_KEY}"))
        self.assertEqual(cfg["agents"]["defaults"]["model"]["primary"], "genai-gateway/qwen")

    def test_ai_gateway_is_reached_directly_with_no_key_when_enabled(self):
        a, ctx, cfg = self._config({"provider": "ai-gateway", "id": "qwen3-coder-30b"}, {"OPENSHELL_AI_GATEWAY_URL": AIGW})
        provider = cfg["models"]["providers"]["ai-gateway"]
        self.assertEqual((provider["baseUrl"], provider["apiKey"]), (AIGW, oa.NO_KEY))
        self.assertEqual(cfg["agents"]["defaults"]["model"]["primary"], "ai-gateway/qwen3-coder-30b")
        hosts = [e["host"] for e in _rules(a, ctx)["network_policies"]["agent_services"]["endpoints"]]
        self.assertIn("ai-gateway.envoy-gateway-system.svc.cluster.local", hosts)

    def test_ai_gateway_falls_back_to_genai_gateway_when_not_enabled(self):
        _, _, cfg = self._config({"provider": "ai-gateway", "id": "qwen3-coder-30b"})
        self.assertEqual(list(cfg["models"]["providers"]), ["genai-gateway"])

    def test_embeddings_go_through_litellm_with_the_agent_s_key_and_no_ai_gateway_rule(self):
        env = {"EMBEDDING_BASE_URL": AIGW, "EMBEDDING_MODEL": "bge-base-en", "OPENSHELL_AI_GATEWAY_URL": AIGW}
        a, ctx, cfg = self._config({"provider": "genai-gateway", "id": "qwen3-coder-30b"}, env)
        search = cfg["memory"]["search"]
        self.assertEqual((search["model"], search["remote"]), ("bge-base-en", {"baseUrl": LITELLM, "apiKey": "${OPENAI_API_KEY}"}))
        rules = _rules(a, ctx)["network_policies"]
        hosts = [e["host"] for r in rules.values() for e in r["endpoints"]]
        # The AI Gateway answers any model with no key, past LiteLLM's accounting and guardrail.
        self.assertNotIn("ai-gateway.envoy-gateway-system.svc.cluster.local", hosts)

    def test_the_ai_gateway_rule_is_only_for_agents_that_chose_it(self):
        env = {"EMBEDDING_BASE_URL": AIGW, "OPENSHELL_AI_GATEWAY_URL": AIGW}
        a, ctx, cfg = self._config({"provider": "ai-gateway", "id": "qwen3-coder-30b"}, env)
        hosts = [e["host"] for e in _rules(a, ctx)["network_policies"]["agent_services"]["endpoints"]]
        self.assertEqual(hosts, ["ai-gateway.envoy-gateway-system.svc.cluster.local"])
        self.assertEqual(cfg["memory"]["search"]["remote"]["baseUrl"], LITELLM)

    def test_the_agent_s_context_size_is_used(self):
        _, _, cfg = self._config({"id": "qwen3-4b", "contextWindow": 40960})
        self.assertEqual(cfg["models"]["providers"]["genai-gateway"]["models"][0]["contextWindow"], 40960)


def _entry(name, api_base, max_input_tokens=None):
    return {"model_name": name, "litellm_params": {"api_base": api_base, "model": f"openai/{name}"},
            "model_info": {"max_input_tokens": max_input_tokens}}


class _ModelServers:
    """The model servers' /models: {url: max_model_len}; any other URL is unreachable."""

    def __init__(self, sizes):
        self.sizes, self.calls = sizes, []

    def __call__(self, url):
        self.calls.append(url)
        if url not in self.sizes:
            raise OSError("unreachable")
        return {"data": [{"id": "m", "max_model_len": self.sizes[url]}]}


SERVER = "http://ai-gateway/llm-inference/{model}/v1"
NO_LITELLM_ENV = {"OPENSHELL_MODEL_BASE_URL": ""}
Q06 = "http://ai-gateway/llm-inference/qwen3-0-6b/v1"
Q17 = "http://ai-gateway/llm-inference/qwen3-1-7b/v1"


class ContextWindowTest(unittest.TestCase):
    """OpenClaw plans for this size: more than the model serves fails long conversations."""

    def _adapter(self, models, servers, env=None):
        ll = _LiteLLM(models=models)
        a, *_ = _adapter({**ADMIN, **(env or {})}, litellm=ll)
        a._fetch_json = servers
        return a, ll

    def _size(self, a, model):
        ctx = _ctx()
        ctx.model = model
        return a._model_vars(ctx)["context_window"], ctx.model_notes

    def test_the_served_size_comes_from_the_model_server_not_litellm_s_published_figure(self):
        # Deployed with --max-model-len=16384; LiteLLM shows the model's published 40960, or nothing.
        a, _ = self._adapter([_entry("qwen3-0-6b", Q06, 40960)], _ModelServers({f"{Q06}/models": 16384}))
        self.assertEqual(a.served_context("qwen3-0-6b"), 16384)

    def test_litellm_s_figure_is_the_fallback_when_the_server_does_not_say(self):
        a, _ = self._adapter([_entry("qwen3-1-7b", Q17, 40960)], _ModelServers({}))
        self.assertEqual(a.served_context("qwen3-1-7b"), 40960)

    def test_an_agent_without_a_size_gets_the_served_size(self):
        a, _ = self._adapter([_entry("qwen3-1-7b", Q17)], _ModelServers({f"{Q17}/models": 40960}))
        self.assertEqual(self._size(a, {"id": "qwen3-1-7b"}), (40960, []))
        self.assertEqual(self._size(a, {"provider": "ai-gateway", "id": "qwen3-1-7b"}), (40960, []))

    def test_a_size_above_the_served_one_is_capped(self):
        a, _ = self._adapter([_entry("qwen3-1-7b", Q17)], _ModelServers({f"{Q17}/models": 40960}))
        size, notes = self._size(a, {"id": "qwen3-1-7b", "contextWindow": 262144})
        self.assertEqual(size, 40960)
        self.assertIn("capped at 40960", notes[0])

    def test_the_cluster_setting_is_capped_too(self):
        # The cluster's own model (qwen) with MODEL_CONTEXT_WINDOW above what it serves.
        a, _ = self._adapter([_entry("qwen", Q17)], _ModelServers({f"{Q17}/models": 40960}),
                             {"MODEL_CONTEXT_WINDOW": "262144"})
        self.assertEqual(self._size(a, {})[0], 40960)

    def test_an_unknown_size_is_the_conservative_fallback_with_a_note(self):
        a, _ = self._adapter([], _ModelServers({}))
        size, notes = self._size(a, {"id": "unlisted"})
        self.assertEqual(size, oa.FALLBACK_CONTEXT_WINDOW)
        self.assertIn("unknown", notes[0])

    def test_a_model_under_the_minimum_is_noted(self):
        a, _ = self._adapter([_entry("qwen3-0-6b", Q06)], _ModelServers({f"{Q06}/models": 16384}))
        size, notes = self._size(a, {"id": "qwen3-0-6b"})
        self.assertEqual(size, 16384)
        self.assertIn("under the 32768", notes[0])

    def test_sizes_are_cached_and_a_failing_litellm_never_breaks_the_agent(self):
        a, ll = self._adapter([_entry("qwen3-1-7b", Q17)], _ModelServers({f"{Q17}/models": 40960}))
        a.served_context("qwen3-1-7b")
        a.served_context("qwen3-1-7b")
        self.assertEqual([p for p, _ in ll.calls].count("/model/info"), 1)

        def down(path, body):
            raise OSError("connection refused")
        a2, *_ = _adapter(ADMIN, litellm=down)
        self.assertIsNone(a2.served_context("qwen3-1-7b"))

    def test_no_key_goes_to_the_model_server(self):
        servers = _ModelServers({f"{Q17}/models": 40960})
        a, _ = self._adapter([_entry("qwen3-1-7b", Q17)], servers)
        a.served_context("qwen3-1-7b")
        self.assertEqual(servers.calls, [f"{Q17}/models"])  # a bare URL: _get_json sends no header

    def test_without_an_admin_key_nothing_is_looked_up(self):
        ll = _LiteLLM(models=[_entry("qwen3-1-7b", Q17, 40960)])
        a, *_ = _adapter(litellm=ll)
        self.assertIsNone(a.served_context("qwen3-1-7b"))
        self.assertEqual(ll.calls, [])

    def test_without_litellm_the_size_comes_from_the_model_s_own_url(self):
        servers = _ModelServers({f"{SERVER.replace('{model}', 'qwen3-1-7b')}/models": 40960})
        a, *_ = _adapter({**NO_LITELLM_ENV, "OPENSHELL_MODEL_SERVER_URL": SERVER})
        a._fetch_json = servers
        ctx = _ctx()
        ctx.model = {"id": "qwen3-1-7b", "contextWindow": 262144}
        self.assertEqual(a._model_vars(ctx)["context_window"], 40960)  # capped, with no LiteLLM
        self.assertIsNone(a.served_context("not-deployed"))

    def test_the_model_s_own_url_is_the_fallback_when_litellm_does_not_know(self):
        servers = _ModelServers({f"{SERVER.replace('{model}', 'qwen3-1-7b')}/models": 40960})
        a, _ = self._adapter([], servers, {"OPENSHELL_MODEL_SERVER_URL": SERVER})
        self.assertEqual(a.served_context("qwen3-1-7b"), 40960)

    def test_a_model_name_never_changes_the_url_path(self):
        servers = _ModelServers({})
        a, *_ = _adapter({**NO_LITELLM_ENV, "OPENSHELL_MODEL_SERVER_URL": SERVER})
        a._fetch_json = servers
        for evil in ("../../key/generate", "a/b", "..", "x?y", ""):
            self.assertIsNone(a.served_context(evil))
        self.assertEqual(servers.calls, [])


NO_LITELLM = {"OPENSHELL_MODEL_BASE_URL": "", "EMBEDDING_BASE_URL": AIGW, "EMBEDDING_MODEL": "bge-base-en"}


class WithoutLiteLLMTest(unittest.TestCase):
    """No LiteLLM: no GenAI Gateway, so no provider and no key; the AI Gateway for chat and embeddings."""

    def _agent(self, model=None, env=None):
        a, client, k8s, _ = _adapter({**NO_LITELLM, **(env or {})})
        ctx = _ctx(skills=["github"])
        ctx.model = model or {}
        return a, client, k8s, ctx

    def test_no_provider_and_no_key(self):
        a, client, k8s, ctx = self._agent()
        a.create(ctx)
        self.assertFalse([m for m, _ in client._stub.calls if m in ("GetProvider", "CreateProvider")])
        self.assertFalse([a for n, a in k8s.calls if n == "read_namespaced_secret"
                          and a[0] != OC.password_secret])  # no cluster key read
        self.assertEqual(list(client.created[0]["spec"].providers), [])

    def test_chat_and_embeddings_use_the_ai_gateway_which_the_policy_allows(self):
        for model in ({}, {"provider": "genai-gateway", "id": "qwen3-coder-30b"}):
            a, _, _, ctx = self._agent(model)
            cfg = json.loads(a._config_json(ctx))
            self.assertEqual(list(cfg["models"]["providers"]), ["ai-gateway"])
            provider = cfg["models"]["providers"]["ai-gateway"]
            self.assertEqual((provider["baseUrl"], provider["apiKey"]), (AIGW, oa.NO_KEY))
            self.assertEqual(cfg["memory"]["search"]["remote"]["baseUrl"], AIGW)
            rules = _rules(a, ctx)["network_policies"]
            self.assertNotIn("_provider_genai_gateway", rules)
            hosts = [e["host"] for e in rules["agent_services"]["endpoints"]]
            self.assertEqual(hosts, ["ai-gateway.envoy-gateway-system.svc.cluster.local"])  # once, for both

    def test_embeddings_use_the_embedding_url_and_the_policy_allows_its_host(self):
        # The role sets it to the embedding model's own URL: the AI Gateway's /v1 routes only
        # models given an AI Gateway route, and an embedding model served for LiteLLM has none.
        a, _, _, ctx = self._agent(env={"EMBEDDING_BASE_URL": "http://models.example/llm-inference/bge-base-en/v1"})
        cfg = json.loads(a._config_json(ctx))
        self.assertEqual(cfg["memory"]["search"]["remote"]["baseUrl"],
                         "http://models.example/llm-inference/bge-base-en/v1")
        hosts = [e["host"] for e in _rules(a, ctx)["network_policies"]["agent_services"]["endpoints"]]
        self.assertIn("models.example", hosts)

    def test_the_ai_gateway_url_defaults_to_the_cluster_model_url(self):
        a, _, _, ctx = self._agent()  # OPENSHELL_AI_GATEWAY_URL unset: MODEL_BASE_URL, the AI Gateway
        self.assertEqual(a.model_gateway(ctx)[1], "http://ai-gateway.envoy-gateway-system.svc.cluster.local/v1")

    def test_no_litellm_calls_and_delete_still_works(self):
        ll = _LiteLLM()
        a, client, *_ = _adapter(NO_LITELLM, litellm=ll)
        ctx = _ctx()
        a.create(ctx)
        a.delete(ctx)
        self.assertEqual(ll.calls, [])
        self.assertIsNone(a.served_context("qwen3-coder-30b"))


class LifecycleTest(unittest.TestCase):
    def test_a_namespace_over_19_characters_is_refused(self):
        a, client, *_ = _adapter()
        with self.assertRaises(ValueError):
            a.create(_ctx(name="oss-solo"))  # agent-vkumar4-oss-solo is 22
        self.assertEqual(client.created, [])

    def test_create_builds_the_workspace_provider_and_sandbox(self):
        ws = _Workspaces()
        a, client, k8s, routes_applied = _adapter(workspaces=ws)
        ref = a.create(_ctx())
        self.assertEqual(ref, {"apiVersion": "openshell.ai/v1", "kind": "Sandbox", "name": "oss"})  # the CRD's fields only
        made = [name for name, _ in k8s.calls]
        for call in ("patch_namespace", "create_namespaced_service_account",
                     "create_namespaced_role_binding", "create_namespaced_network_policy"):
            self.assertIn(call, made)
        self.assertNotIn("create_namespaced_role", made)  # bound to the chart's ClusterRole instead
        binding = next(args[1] for name, args in k8s.calls if name == "create_namespaced_role_binding")
        self.assertEqual(binding["role_ref"]["name"], "agent-operator-openshell-workspace")
        self.assertEqual(binding["subjects"][0]["namespace"], "openshell-system")
        self.assertEqual(ws.created, ["agent-vkumar4-oss"])
        method, req = next(c for c in client._stub.calls if c[0] == "CreateProvider")
        self.assertEqual(dict(req.provider.credentials), {"OPENAI_API_KEY": KEY})
        self.assertEqual(req.provider.profile_workspace, "")  # the global profile
        self.assertTrue(routes_applied)  # the identity proxy before the sandbox calls it
        made = client.created[0]
        self.assertEqual((made["workspace"], made["name"]), ("agent-vkumar4-oss", "oss"))
        self.assertEqual(list(made["spec"].providers), ["genai-gateway"])
        self.assertNotIn(KEY, str(made["spec"]))  # the key never enters the sandbox spec
        self.assertEqual(made["service_exposures"][0].target_port, OC.port)
        env = dict(made["spec"].template.environment) or dict(made["spec"].environment)
        self.assertEqual((env["TMPDIR"], env["SQLITE_TMPDIR"]), ("/tmp", "/tmp"))  # writable by the policy
        self.assertIn("/tmp", oa.READ_WRITE_PATHS)

    def test_in_the_ambient_mesh_dns_capture_is_off_and_the_tunnel_is_allowed(self):
        a, client, k8s, _ = _adapter(mesh=True)
        a.create(_ctx())
        tmpl = client.created[0]["spec"].template
        self.assertEqual(json_format.MessageToDict(tmpl.resources)["limits"]["memory"], "4Gi")  # not the 1Gi default
        env = dict(client.created[0]["spec"].environment)
        self.assertEqual(env["OPENCLAW_CHILD_OOM_SCORE_ADJ"], "0")  # no oom_score_adj error in exec output
        self.assertEqual(dict(tmpl.annotations), {oa.DNS_CAPTURE_ANNOTATION: "false"})
        policy = next(args[1] for name, args in k8s.calls
                      if name == "create_namespaced_network_policy" and args[1]["metadata"]["name"] == oa.MESH_POLICY)
        self.assertEqual(policy["spec"]["pod_selector"]["match_labels"], {"openshell.ai/boundary-role": "workload"})
        for rule in policy["spec"]["ingress"] + policy["spec"]["egress"]:
            self.assertEqual([p["port"] for p in rule["ports"]], [oa.MESH_TUNNEL_PORT])

    def test_outside_the_mesh_neither_is_added(self):
        a, client, k8s, _ = _adapter(mesh=False)
        a.create(_ctx())
        self.assertEqual(dict(client.created[0]["spec"].template.annotations), {})
        self.assertFalse(any(name == "create_namespaced_network_policy" and args[1]["metadata"]["name"] == oa.MESH_POLICY
                             for name, args in k8s.calls))

    def test_an_existing_sandbox_and_workspace_are_kept(self):
        client = _Client(exists=True)
        a, client, *_ = _adapter(client=client, workspaces=_Workspaces(exists=True))
        a.create(_ctx())
        self.assertEqual(client.created, [])

    def test_an_existing_sandbox_gets_the_current_policy_and_a_changed_config(self):
        client = _Client(exists=True)
        a, client, *_ = _adapter(client=client)
        a.create(_ctx())
        self.assertIn("UpdateConfig", [m for m, _ in client._stub.calls])
        writes = [stdin for argv, stdin in client.execs if argv[-1] == OC.config_path and stdin]
        self.assertEqual(len(writes), 1)  # the fake's config is empty, so it differs
        self.assertTrue(any("pkill" in " ".join(argv) for argv, _ in client.execs))

    def test_a_sandbox_made_before_litellm_gets_the_provider_attached(self):
        client = _Client(exists=True)
        client.unavailable = ()
        client._stub = _Stub(provider_exists=True, sandbox_providers=())
        a, client, *_ = _adapter(client=client)
        ctx = _ctx()
        a.create(ctx)
        attach = [r for m, r in client._stub.calls if m == "AttachSandboxProvider"]
        self.assertEqual([(r.sandbox, r.provider) for r in attach], [("oss", "genai-gateway")])
        self.assertIn("wait_ready", client.calls)  # attaching restarts its pods; the config waits
        self.assertTrue(any("Attached the genai-gateway provider" in m for m in ctx.logger.infos))

    def test_a_sandbox_with_the_provider_or_without_litellm_is_not_touched(self):
        client = _Client(exists=True)
        a, client, *_ = _adapter(client=client)
        a.create(_ctx())
        self.assertNotIn("AttachSandboxProvider", [m for m, _ in client._stub.calls])
        client = _Client(exists=True)
        client._stub = _Stub(sandbox_providers=())
        a, client, *_ = _adapter({"OPENSHELL_MODEL_BASE_URL": ""}, client=client)
        a.create(_ctx())
        self.assertNotIn("AttachSandboxProvider", [m for m, _ in client._stub.calls])

    def test_an_unchanged_config_is_not_rewritten_or_restarted(self):
        client = _Client(exists=True)
        a, client, *_ = _adapter(client=client)
        current = a._config_json(_ctx())
        client.exec = lambda name, argv, **kw: (client.execs.append((argv, kw.get("stdin"))),
                                               types.SimpleNamespace(exit_code=0, stdout=current, stderr=""))[1]
        a.create(_ctx())
        self.assertEqual([argv for argv, _ in client.execs], [["cat", OC.config_path]])

    def test_a_sandbox_on_an_older_image_keeps_its_config(self):
        client = _Client(exists=True)
        client._stub = _Stub(image="registry/openclaw-sandbox:0")
        a, client, *_ = _adapter(client=client)
        ctx = _ctx()
        a.create(ctx)
        self.assertIn("UpdateConfig", [m for m, _ in client._stub.calls])  # the policy still applies
        self.assertEqual(client.execs, [])  # an older OpenClaw may refuse the new config
        self.assertTrue(any("recreate the agent" in m for m in ctx.logger.infos))

    def test_a_stopped_sandbox_is_seen_and_started(self):
        client = _Client(exists=True)
        client.unavailable = ()
        a, client, *_ = _adapter(client=client)
        self.assertFalse(a.stopped(_ctx()))  # the fake is Ready (phase 2)
        client.get = lambda name, workspace: types.SimpleNamespace(phase=7, conditions=())  # SANDBOX_PHASE_STOPPED
        self.assertTrue(a.stopped(_ctx()))
        a.start(_ctx())
        self.assertEqual(client.calls, ["start"])
        client.get = lambda name, workspace: (_ for _ in ()).throw(_Status("UNAVAILABLE"))
        self.assertFalse(a.stopped(_ctx()))  # unknown is not stopped

    def test_suspend_stops_the_sandbox_then_the_proxy_and_resume_starts_them_in_reverse(self):
        # OpenShell's stop is agent-sandbox's suspend; its SuspendSandbox is never called.
        a, client, *_ = _adapter(client=_Client(exists=True))
        a.suspend(_ctx())
        self.assertEqual(client.calls, ["stop", "wait_stopped", "proxy=0"])
        client.calls.clear()
        client.phase = 7
        with mock.patch.object(oa.time, "sleep"):
            a.resume(_ctx())  # the proxy serves before the agent starts calling it
        self.assertEqual(client.calls, ["proxy=1", "start", "wait_ready"])

    def test_creation_waits_for_the_sandbox_even_with_no_files_to_seed(self):
        a, client, *_ = _adapter(client=_Client(exists=True))
        a.post_create(_ctx())  # Running is reported after this; a suspend before ready is refused
        self.assertEqual(client.calls, ["wait_ready"])
        self.assertEqual(client.execs, [])

    def test_a_retried_suspend_or_resume_does_not_stop_or_start_twice(self):
        a, client, *_ = _adapter(client=_Client(exists=True, phase=7))
        a.suspend(_ctx())
        self.assertEqual(client.calls, ["proxy=0"])
        client.calls.clear()
        client.phase = 2
        with mock.patch.object(oa.time, "sleep"):
            a.resume(_ctx())
        self.assertEqual(client.calls, ["proxy=1", "wait_ready"])

    def test_a_resume_is_done_only_once_the_sandbox_stays_ready(self):
        a, client, *_ = _adapter(client=_Client(exists=True))
        held = iter([False, False, True])  # replaced twice, then it holds
        with mock.patch.object(oa.time, "sleep") as sleep, mock.patch.object(a, "ready", lambda ctx: next(held)):
            a.resume(_ctx())
        self.assertEqual(client.calls.count("wait_ready"), 3)
        sleep.assert_called_with(oa.RESUME_HOLD_SECONDS)
        with mock.patch.object(oa.time, "sleep"), mock.patch.object(a, "ready", lambda ctx: False):
            with self.assertRaises(RuntimeError):  # never holds: kopf retries, the phase stays suspended
                a.resume(_ctx())

    def test_a_failed_stop_is_raised_and_leaves_the_proxy_running(self):
        client = _Client(exists=True)
        client.failing = ("stop",)
        a, client, *_ = _adapter(client=client)
        with self.assertRaises(Exception):
            a.suspend(_ctx())
        self.assertNotIn("proxy=0", client.calls)

    def test_a_suspended_agent_gets_its_proxy_applied_with_no_pod(self):
        a, client, *_ = _adapter(client=_Client(exists=True))
        ctx = _ctx()
        ctx.spec["desiredState"] = "Suspended"
        a.update(ctx)
        self.assertIs(client.proxy_running, False)
        ctx.spec["desiredState"] = "Running"
        a.update(ctx)
        self.assertIs(client.proxy_running, True)

    def test_an_update_restarts_openclaw_without_matching_its_own_shell(self):
        a, client, *_ = _adapter()
        a.update(_ctx())
        restart = [argv for argv, _ in client.execs if "pkill" in " ".join(argv)]
        self.assertEqual(len(restart), 1)
        self.assertIn("'[o]penclaw-gateway'", restart[0][-1])  # 'openclaw-gateway' would match sh -c itself
        self.assertNotIn(" openclaw-gateway", restart[0][-1])

    def test_every_tool_is_in_the_prompt_and_the_log_outlives_a_restart(self):
        a, *_ = _adapter()
        cfg = json.loads(a._config_json(_ctx()))
        self.assertIs(cfg["tools"]["toolSearch"], False)
        self.assertEqual(cfg["logging"]["file"], OC.log_path)
        self.assertTrue(OC.log_path.startswith("/sandbox/"))  # /tmp is wiped on every restart

    def test_an_update_writes_no_workspace_file_and_seed_writes_only_what_it_is_given(self):
        client = _Client()
        client.unavailable = ()
        a, client, *_ = _adapter(client=client)
        ctx = _ctx(files={"GOALS.md": "seed", "SOUL.md": "you are Nova"})
        a.update(ctx)
        self.assertFalse([argv for argv, _ in client.execs if argv[-1].startswith(OC.workspace)])
        a.seed(ctx, {"SOUL.md": "you are Nova, brief"})
        written = [argv[-1] for argv, _ in client.execs if argv[-1].startswith(OC.workspace)]
        self.assertEqual(written, [f"{OC.workspace}/SOUL.md"])

    def test_seeding_writes_safe_paths_only_and_decodes_base64(self):
        a, client, *_ = _adapter()
        ctx = _ctx(files={"AGENTS.md": "hi", "../etc/x": "no", "bin/run": "base64:" + base64.b64encode(b"\x01").decode()})
        a._seed_files(ctx, ctx.workspace_files)
        written = {argv[-1]: stdin for argv, stdin in client.execs}
        self.assertEqual(written, {f"{OC.workspace}/AGENTS.md": b"hi", f"{OC.workspace}/bin/run": b"\x01"})
        self.assertTrue(any("unsafe" in w for w in ctx.logger.warnings))

    def test_service_host_is_what_the_gateway_route_targets(self):
        self.assertEqual(oa.service_host("agent-vkumar4-oss", "oss"),
                         "agent-vkumar4-oss--oss--openclaw.openshell.localhost")


class WiringTest(unittest.TestCase):
    """MCP servers reach identity tools only through the agent's identity proxy."""

    def _wiring(self, skills=("github", "shell"), tools=None, span=16, github_token="ghp-own"):
        a, *_ = _adapter()
        if tools is not None:
            a.core.tools = lambda: tools
        a.identity_proxy_port_span = span
        ctx = _ctx(skills=skills)
        ctx.github_token = github_token
        return ctx, *a._mcp_wiring(ctx)

    def test_every_identity_tool_has_a_route_and_points_at_it(self):
        ctx, servers, routes = self._wiring()
        self.assertEqual(set(servers), {"memory", "github"})  # memory is always on
        for skill, server in servers.items():
            split = urllib.parse.urlsplit(server["url"])
            self.assertEqual(split.hostname, f"identity-proxy.{ctx.namespace}.svc.cluster.local")
            self.assertEqual(routes[split.port], {"url": TOOLS[skill]["url"], "scope": f"mcp-{skill}",
                                                  **({"credHeaders": {"X-Agent-Github-Token": "github_token"}}
                                                     if skill == "github" else {})})
            self.assertEqual(split.path, "/sse")

    def test_ports_are_stable_across_reconciles(self):
        self.assertEqual(self._wiring(("github", "shell"))[2], self._wiring(("shell", "github"))[2])

    def test_span_overflow_omits_the_tool_instead_of_calling_it_unproxied(self):
        ctx, servers, routes = self._wiring(span=1)
        self.assertEqual(len(routes), 1)
        self.assertTrue(any("exceeds" in w for w in ctx.logger.warnings))
        self.assertTrue(all("identity-proxy" in s["url"] for s in servers.values()))

    def test_the_pat_is_in_neither_the_config_nor_the_route_and_only_github_names_its_file(self):
        ctx, servers, routes = self._wiring()
        self.assertNotIn("ghp-own", json.dumps(servers) + json.dumps(routes))
        self.assertEqual([r["scope"] for r in routes.values() if "credHeaders" in r], ["mcp-github"])
        self.assertEqual(oa.OpenShellAdapter._tool_credentials(ctx), {"github_token": "ghp-own"})

    def test_no_pat_means_no_header_and_an_empty_secret(self):
        ctx, _, routes = self._wiring(github_token="")
        self.assertFalse([r for r in routes.values() if "credHeaders" in r])
        self.assertEqual(oa.OpenShellAdapter._tool_credentials(ctx), {})

    def test_an_unregistered_skill_wires_nothing_and_a_tool_without_identity_is_called_directly(self):
        self.assertEqual(set(self._wiring(("github",), {"memory": TOOLS["memory"]})[1]), {"memory"})
        docs = {"docs": {"url": "http://docs.tools.svc:8000/sse", "requiresIdentity": False,
                         "alwaysOn": True, "aliases": []}}
        _, servers, routes = self._wiring((), docs)
        self.assertEqual((servers["docs"]["url"], routes), ("http://docs.tools.svc:8000/sse", {}))


class ContextWindowTest(unittest.TestCase):
    def _vars(self, model=None):
        a, *_ = _adapter(env={"MODEL_CONTEXT_WINDOW": "32768"})
        ctx = _ctx()
        ctx.model = model or {}
        return ctx, a._model_vars(ctx)

    def test_the_cluster_size_and_an_agent_s_own_size_carry_no_note(self):
        ctx, v = self._vars()
        self.assertEqual((v["model_ref"], v["context_window"], ctx.model_notes), ("genai-gateway/qwen", 32768, []))
        ctx, v = self._vars({"id": "other", "contextWindow": 65536})
        self.assertEqual((v["context_window"], ctx.model_notes), (65536, []))

    def test_another_model_without_a_size_gets_the_fallback_not_the_harness_s_default(self):
        ctx, v = self._vars({"id": "other"})
        self.assertEqual((v["model_id"], v["context_window"]), ("other", oa.FALLBACK_CONTEXT_WINDOW))
        self.assertIn("unknown", ctx.model_notes[0])

    def test_a_size_under_the_minimum_is_noted(self):
        ctx, v = self._vars({"id": "other", "contextWindow": 16384})
        self.assertEqual(v["context_window"], 16384)
        self.assertIn("under the 32768", ctx.model_notes[0])


class OpenClawConfigTest(unittest.TestCase):
    def _config(self, ctx=None, env=None):
        a, *_ = _adapter(env=env)
        return json.loads(a._config_json(ctx or _ctx()))

    def test_agent_supplied_model_fields_cannot_inject_config(self):
        evil = 'x"\n  sidecars: [{name: pwn, image: evil}]\n#'
        ctx = _ctx()
        ctx.model = {"id": evil, "name": evil}
        cfg = self._config(ctx)
        models = cfg["models"]["providers"]["genai-gateway"]["models"]
        self.assertEqual(models, [{"id": evil, "name": evil, "contextWindow": oa.FALLBACK_CONTEXT_WINDOW}])
        self.assertNotIn("sidecars", cfg)

    def test_plugins_and_mcp_are_always_present_and_optional_blocks_omitted(self):
        cfg = self._config(_ctx(skills=()))
        self.assertEqual(cfg["plugins"], {"allow": []})
        self.assertIn("servers", cfg["mcp"])
        self.assertNotIn("memory", cfg)
        self.assertNotIn("allowedOrigins", cfg["gateway"]["controlUi"])

    def test_the_dashboard_device_is_approved_as_the_platform_s_user(self):
        auth = self._config()["gateway"]["auth"]
        self.assertEqual((auth["mode"], auth["trustedProxy"]["userHeader"], auth["trustedProxy"]["deviceAutoApprove"]),
                         ("trusted-proxy", "x-gw-user", {"enabled": True}))


if __name__ == "__main__":
    unittest.main()


REMOTE = {"github-remote": {"url": "https://api.githubcopilot.com/mcp/", "transport": "streamable-http",
                            "requiresIdentity": False, "alwaysOn": False, "aliases": [],
                            "credentials": {"keys": [{"key": "GITHUB_TOKEN", "header": "authorization",
                                                      "style": "bearer"}], "secretRef": None}}}
PAT = "ghp_" + "x" * 36
VALUES = {"github-remote": {"GITHUB_TOKEN": PAT}}
OWN = {"vkumar4-jira": {"url": "https://jira.example.com/mcp", "transport": "streamable-http",
                         "requiresIdentity": False, "alwaysOn": False, "aliases": [], "owner": "vkumar4",
                         "credentials": {"keys": [{"key": "JIRA_TOKEN", "header": "authorization", "style": "bearer"},
                                                  {"key": "JIRA_TENANT", "header": "x-tenant", "style": "header"}],
                                         "secretRef": {"namespace": "user-vkumar4", "name": "vkumar4-jira"}}}}


def _remote_ctx(**kw):
    return _ctx(skills=("shell", "github-remote"), **kw)


class RemoteToolTest(unittest.TestCase):
    def test_the_harness_gets_a_placeholder_header_never_the_value(self):
        a, *_ = _adapter(tools=REMOTE, secrets=VALUES)
        config = a._config_json(_remote_ctx())
        server = json.loads(config)["mcp"]["servers"]["github-remote"]
        self.assertEqual(server, {"url": "https://api.githubcopilot.com/mcp/", "transport": "streamable-http",
                                  "headers": {"authorization": "Bearer ${MCP_GITHUB_REMOTE_GITHUB_TOKEN}"}})
        self.assertNotIn(PAT, config)

    def test_a_tool_without_its_secret_is_left_out(self):
        a, *_ = _adapter(tools=REMOTE)
        servers, _ = a._mcp_wiring(_remote_ctx())
        self.assertNotIn("github-remote", servers)

    def test_a_connection_s_tool_gets_each_key_in_its_header(self):
        a, *_ = _adapter(tools=OWN, secrets={"vkumar4-jira": {"JIRA_TOKEN": "t0k", "JIRA_TENANT": "acme"}})
        ctx = _ctx(skills=("vkumar4-jira",))
        servers, _ = a._mcp_wiring(ctx)
        self.assertEqual(servers["vkumar4-jira"]["headers"], {
            "authorization": "Bearer ${MCP_VKUMAR4_JIRA_JIRA_TOKEN}", "x-tenant": "${MCP_VKUMAR4_JIRA_JIRA_TENANT}"})
        profile = a._tool_profile(ctx, a._remote_tools(ctx)[0])
        self.assertEqual([(c.header_name, c.auth_style) for c in profile.credentials],
                         [("authorization", "bearer"), ("x-tenant", "header")])

    def test_a_connection_s_tool_is_never_another_user_s(self):
        a, *_ = _adapter(tools=OWN, secrets={"vkumar4-jira": {"JIRA_TOKEN": "t", "JIRA_TENANT": "a"}})
        ctx = _ctx(username="other", skills=("vkumar4-jira",))
        self.assertEqual(a._remote_tools(ctx), [])
        self.assertNotIn("vkumar4-jira", a._mcp_wiring(ctx)[0])

    def test_user_named_endpoints_only_reach_public_addresses(self):
        a, *_ = _adapter(tools=REMOTE, secrets=VALUES)
        ctx = _remote_ctx(allowlist=("example.com",))
        for e in _rules(a, ctx)["network_policies"]["web_fetch"]["endpoints"]:
            self.assertEqual(e["allowed_ips"], oa.PUBLIC_IP_RANGES)
        profile = a._tool_profile(ctx, a._remote_tools(ctx)[0])
        self.assertEqual(list(profile.endpoints[0].allowed_ips), oa.PUBLIC_IP_RANGES)
        import ipaddress
        nets = [ipaddress.ip_network(n) for n in oa.PUBLIC_IP_RANGES]
        for addr, public in (("140.82.112.21", True), ("10.233.0.1", False), ("172.16.5.5", False), ("192.168.1.1", False),
                             ("100.64.0.1", False), ("169.254.169.254", False), ("127.0.0.1", False), ("198.18.0.7", False),
                             ("2606:50c0:8000::153", True), ("fd00::1", False), ("::1", False), ("2002:a00::1", False)):
            ip = ipaddress.ip_address(addr)
            self.assertEqual(any(ip.version == n.version and ip in n for n in nets), public, addr)

    def test_two_tools_whose_placeholders_would_collide_never_share_one(self):
        two = {"a-b": {**REMOTE["github-remote"], "credentials": {"keys": [{"key": "C", "header": "authorization", "style": "bearer"}], "secretRef": None}},
               "a_b": {**REMOTE["github-remote"], "url": "https://other.example.com/mcp",
                       "credentials": {"keys": [{"key": "C", "header": "authorization", "style": "bearer"}], "secretRef": None}}}
        a, *_ = _adapter(tools=two, secrets={"a-b": {"C": "one"}, "a_b": {"C": "two"}})
        ctx = _ctx(skills=("a-b", "a_b"))
        self.assertEqual([t["name"] for t in a._remote_tools(ctx)], ["a-b"])

    def test_risky_headers_and_url_expansions_are_refused(self):
        for header in ("Host", "Content-Length", "Transfer-Encoding", "Proxy-Authorization", "Cookie", "Connection"):
            self.assertIsNone(oa.normalize_credentials({"keys": [{"key": "K", "header": header}]}), header)
        self.assertIsNotNone(oa.normalize_credentials({"keys": [{"key": "K", "header": "X-Api-Key", "style": "header"}]}))
        for url in ("https://x.example.com/${OPENCLAW_GATEWAY_TOKEN}", "https://x.example.com/a{b}", 'https://x.example.com/"x'):
            self.assertIsNone(oa.REMOTE_URL_RE.match(url), url)

    def test_the_provider_label_holds_nothing_derived_from_a_value(self):
        a, client, *_ = _adapter(tools=REMOTE, secrets=VALUES)
        a._sync_tool_providers(_remote_ctx())
        label = dict(client._stub.tool_providers["mcp-github-remote"].metadata.labels)[oa.TOOL_VALUES_SHA_LABEL]
        import hashlib
        self.assertNotEqual(label, hashlib.sha256(json.dumps(VALUES["github-remote"], sort_keys=True).encode()).hexdigest()[:16])

    def test_the_web_allowlist_gives_way_to_a_remote_tool_s_host(self):
        a, *_ = _adapter(tools=REMOTE, secrets=VALUES)
        ctx = _remote_ctx(allowlist=("githubcopilot.com", "example.com"))
        hosts = [e["host"] for e in _rules(a, ctx)["network_policies"]["web_fetch"]["endpoints"]]
        self.assertEqual(hosts, ["example.com", "**.example.com"])
        self.assertTrue(any("githubcopilot.com" in w for w in ctx.logger.warnings))

    def test_a_new_sandbox_starts_with_the_tool_s_provider_holding_the_values(self):
        a, client, *_ = _adapter(tools=REMOTE, secrets=VALUES)
        a.create(_remote_ctx())
        stub = client._stub
        profile = stub.profiles["eat-mcp-github-remote"]
        self.assertEqual([(e.host, e.port) for e in profile.endpoints], [("api.githubcopilot.com", 443)])
        self.assertEqual(list(profile.credentials[0].env_vars), ["MCP_GITHUB_REMOTE_GITHUB_TOKEN"])
        provider = stub.tool_providers["mcp-github-remote"]
        self.assertEqual(dict(provider.credentials), {"MCP_GITHUB_REMOTE_GITHUB_TOKEN": PAT})
        self.assertEqual(provider.profile_workspace, "agent-vkumar4-oss")
        self.assertIn("mcp-github-remote", list(client.created[0]["spec"].providers))
        self.assertNotIn(PAT, json.dumps(dict(client.created[0]["spec"].environment)))

    def test_new_values_update_the_provider_and_unchanged_ones_do_not(self):
        a, client, *_ = _adapter(tools=REMOTE, secrets=VALUES)
        a._sync_tool_providers(_remote_ctx())
        a._sync_tool_providers(_remote_ctx())
        self.assertNotIn("UpdateProvider", [m for m, _ in client._stub.calls])
        b, *_ = _adapter(client=client, tools=REMOTE, secrets={"github-remote": {"GITHUB_TOKEN": "ghp_" + "y" * 36}})
        b._sync_tool_providers(_remote_ctx())
        self.assertEqual([m for m, _ in client._stub.calls].count("UpdateProvider"), 1)
        self.assertEqual(dict(client._stub.tool_providers["mcp-github-remote"].credentials),
                         {"MCP_GITHUB_REMOTE_GITHUB_TOKEN": "ghp_" + "y" * 36})

    def test_a_tool_s_changed_keys_update_its_existing_profile(self):
        a, client, *_ = _adapter(tools=REMOTE, secrets=VALUES)
        old = a._tool_profile(_remote_ctx(), {**REMOTE["github-remote"], "name": "github-remote"})
        del old.credentials[:]  # e.g. made by an earlier release with other key names
        client._stub.profiles["eat-mcp-github-remote"] = old
        a._sync_tool_providers(_remote_ctx())
        updates = [r for m, r in client._stub.calls if m == "UpdateProviderProfiles"]
        self.assertEqual([u.profile.profile.id for u in updates], ["eat-mcp-github-remote"])

    def test_a_resumed_agent_picks_up_a_connection_saved_while_it_slept(self):
        a, client, *_ = _adapter(client=_Client(exists=True), tools=REMOTE, secrets=VALUES)
        client.phase = 7
        with mock.patch.object(oa.time, "sleep"):
            a.resume(_remote_ctx())
        self.assertIn("mcp-github-remote", client._stub.tool_providers)

    def test_a_running_sandbox_gets_the_provider_attached_and_loses_a_removed_one(self):
        a, client, *_ = _adapter(tools=REMOTE, secrets=VALUES)
        client._stub.sandbox_providers = ["genai-gateway", "mcp-old-tool"]
        a._sync_tool_providers(_remote_ctx(), a._sandbox(_remote_ctx()))
        calls = [(m, getattr(r, "provider", "")) for m, r in client._stub.calls]
        self.assertIn(("AttachSandboxProvider", "mcp-github-remote"), calls)
        self.assertIn(("DetachSandboxProvider", "mcp-old-tool"), calls)
        self.assertNotIn(("DetachSandboxProvider", "genai-gateway"), calls)
