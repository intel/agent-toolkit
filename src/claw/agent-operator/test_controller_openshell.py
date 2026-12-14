# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""The runtime in the controller: admission, removed and renamed runtimes, and the route to the sandbox."""
import datetime
import types
import unittest

from testlib import ApiException, Logger, Patch, load_controller, spec

C = load_controller()
C.GW_HOSTNAME, C.KEYCLOAK_ISSUER = "agents.example.com", "https://keycloak.example.com/realms/agent-toolkit"


class _Adapter:
    harnesses = {"openclaw": object()}

    def create(self, ctx):
        raise AssertionError("reconcile continued past a guard")


def use_adapter(case, adapter):
    saved = C.ADAPTER
    case.addCleanup(setattr, C, "ADAPTER", saved)
    C.ADAPTER = adapter


class _Grants:
    def list_namespaced_custom_object(self, group, version, ns, plural):
        return {"items": []}


class RuntimeAdmissionTest(unittest.TestCase):
    def setUp(self):
        use_adapter(self, _Adapter())
        saved_providers = C.OPENSHELL_MODEL_PROVIDERS
        self.addCleanup(lambda: setattr(C, "OPENSHELL_MODEL_PROVIDERS", saved_providers))
        C.OPENSHELL_MODEL_PROVIDERS = ["genai-gateway", "ai-gateway"]  # a cluster with LiteLLM

    def _reconcile(self, name, username, **extra):
        patch, logger = Patch(), Logger()
        C._reconcile(spec(username, **extra), patch, name, f"user-{username}", logger, resuming=False)
        return patch.status

    def test_a_harness_this_cluster_lacks_fails(self):
        status = self._reconcile("oss", "vkumar4", runtime="hermes")
        self.assertEqual(status["phase"], "Failed")
        self.assertIn("runtime 'hermes' is not available", status["suspendReason"])

    def test_a_claw_agent_is_refused_and_told_to_recreate(self):
        status = self._reconcile("oss", "vkumar4", runtime="claw")
        self.assertEqual(status["phase"], "Failed")
        self.assertIn("claw runtime was removed", status["suspendReason"])

    def test_openclaw_is_the_default_and_openshell_its_old_name(self):
        self.assertEqual([C._runtime(s) for s in ({}, {"runtime": "openshell"}, {"runtime": "openclaw"})],
                         ["openclaw"] * 3)
        self.assertIsNone(C._runtime_error("oss", spec("vkumar4"), "agent-vkumar4-oss"))

    def test_a_long_namespace_fails_and_says_how_long_the_name_may_be(self):
        status = self._reconcile("oss-solo", "vkumar4")
        self.assertEqual(status["phase"], "Failed")
        self.assertIn("'agent-vkumar4-oss-solo' is 22", status["suspendReason"])
        self.assertIn("at most 5 characters", status["suspendReason"])  # 19 - len("agent-vkumar4-")

    def test_a_username_with_no_room_says_so(self):
        status = self._reconcile("a", "averyverylonguser")
        self.assertIn("leaves no room", status["suspendReason"])

    def test_an_unknown_model_provider_fails_for_openshell(self):
        status = self._reconcile("oss", "vkumar4", model={"provider": "openai", "id": "gpt"})
        self.assertIn("model provider", status["suspendReason"])
        self.assertIsNone(C._runtime_error("oss", spec("vkumar4", model={"provider": "genai-gateway"}),
                                           "agent-vkumar4-oss"))

    def test_without_litellm_a_genai_gateway_agent_is_told_what_to_change(self):
        C.OPENSHELL_MODEL_PROVIDERS = ["ai-gateway"]
        status = self._reconcile("oss", "vkumar4", model={"provider": "genai-gateway", "id": "x"})
        self.assertEqual(status["phase"], "Failed")
        self.assertIn("needs LiteLLM", status["suspendReason"])
        self.assertIn("set the agent's model provider to ai-gateway", status["suspendReason"])

    def test_without_litellm_only_the_ai_gateway_is_offered(self):
        litellm = {"OPENSHELL_MODEL_BASE_URL": "http://litellm/v1", "OPENSHELL_AI_GATEWAY_URL": "http://aigw/v1"}
        self.assertEqual(C.openshell_model_providers(litellm), ["genai-gateway", "ai-gateway"])
        self.assertEqual(C.openshell_model_providers({"OPENSHELL_MODEL_BASE_URL": "http://litellm/v1"}), ["genai-gateway"])
        self.assertEqual(C.openshell_model_providers({}), ["ai-gateway"])
        self.assertEqual(C.openshell_model_providers({"OPENSHELL_AI_GATEWAY_URL": "http://aigw/v1"}), ["ai-gateway"])

    def test_a_custom_model_endpoint_fails_for_openshell(self):
        status = self._reconcile("oss", "vkumar4", model={"baseUrl": "http://x.example/v1"})
        self.assertIn("not supported", status["suspendReason"])


class OpenShellRouteTest(unittest.TestCase):
    def setUp(self):
        C.kubernetes.client = types.SimpleNamespace(CustomObjectsApi=lambda: _Grants(), ApiException=ApiException)
        self.route, self.policy, _ = C._gw_objects("oss", spec("vkumar4"))

    def test_both_rules_go_to_the_openshell_gateway_with_the_sandbox_host(self):
        host = "agent-vkumar4-oss--oss--openclaw.openshell.localhost"
        for rule in self.route["spec"]["rules"]:
            # The chart's Backend: HTTP/1.1-only TLS to the gateway, which the WebSocket needs.
            self.assertEqual(rule["backendRefs"], [{"group": "gateway.envoyproxy.io", "kind": "Backend",
                                                    "name": "agent-operator-openshell", "namespace": "openshell-system",
                                                    "port": 8080}])
            hostnames = [f["urlRewrite"].get("hostname") for f in rule["filters"] if f["type"] == "URLRewrite"]
            self.assertEqual(hostnames, [host])

    def test_the_chat_rule_still_strips_the_prefix_and_the_credentials(self):
        chat = self.route["spec"]["rules"][0]
        rewrite = next(f for f in chat["filters"] if f["type"] == "URLRewrite")["urlRewrite"]
        self.assertEqual(rewrite["path"], {"type": "ReplacePrefixMatch", "replacePrefixMatch": "/v1/"})
        self.assertIn({"type": "RequestHeaderModifier", "requestHeaderModifier": {"remove": ["Authorization", "Cookie"]}},
                      chat["filters"])

    def test_the_owner_check_is_unchanged(self):
        self.assertEqual(self.policy["spec"]["authorization"]["defaultAction"], "Deny")


class ModelContextConditionTest(unittest.TestCase):
    def test_a_resolved_size_is_true_and_an_assumed_or_capped_one_is_a_false_warning(self):
        ok = C._model_context_condition(types.SimpleNamespace(context_window=40960, model_notes=[]))
        self.assertEqual((ok["type"], ok["status"], ok["reason"], ok["message"]),
                         ("ModelContext", "True", "Resolved", "40960 tokens"))
        warn = C._model_context_condition(types.SimpleNamespace(
            context_window=32768, model_notes=["the context size of 'x' is unknown; assumed 32768"]))
        self.assertEqual((warn["status"], warn["reason"]), ("False", "SizeAdjusted"))
        self.assertIn("assumed 32768", warn["message"])

    def test_no_condition_before_the_model_is_rendered(self):
        self.assertIsNone(C._model_context_condition(types.SimpleNamespace()))



class _Sandbox:
    def __init__(self, stopped=True, start_fails=False):
        self.is_stopped, self.start_fails, self.starts = stopped, start_fails, 0

    def stopped(self, ctx):
        return self.is_stopped

    def start(self, ctx):
        self.starts += 1
        if self.start_fails:
            raise RuntimeError("gateway unavailable")


T0 = datetime.datetime(2026, 10, 31, 10, 0, tzinfo=datetime.timezone.utc)


class StoppedSandboxTest(unittest.TestCase):
    """OpenShell stops a sandbox whose pods died (an OOM kill) and never starts it again."""

    def _run(self, sandbox, status=None, spec_extra=None, ready=False, at=T0):
        patch, logger = Patch(), Logger()
        status = {"phase": "Running", **(status or {})}
        C._restart_stopped(sandbox, ready, spec("vkumar4", **(spec_extra or {})),
                           status, "oss", patch, logger, now=at)
        return patch.status, logger

    def test_a_stopped_sandbox_of_a_running_agent_is_started_and_counted(self):
        sb = _Sandbox()
        status, logger = self._run(sb)
        self.assertEqual(sb.starts, 1)
        self.assertEqual(status["sandboxRestarts"], {"count": 1, "lastStartAt": "2026-10-31T10:00:00Z"})
        self.assertTrue(any("started it again (restart 1)" in w for w in logger.warnings))

    def test_restarts_back_off_and_are_capped(self):
        sb = _Sandbox()
        last = {"sandboxRestarts": {"count": 3, "lastStartAt": "2026-10-31T10:00:00Z"}}
        self._run(sb, last, at=T0 + datetime.timedelta(seconds=239))   # 30 * 2**3 = 240s
        self.assertEqual(sb.starts, 0)
        self._run(sb, last, at=T0 + datetime.timedelta(seconds=240))
        self.assertEqual(sb.starts, 1)
        many = {"sandboxRestarts": {"count": 20, "lastStartAt": "2026-10-31T10:00:00Z"}}
        self._run(sb, many, at=T0 + datetime.timedelta(seconds=C.SANDBOX_RESTART_MAX_SECONDS))
        self.assertEqual(sb.starts, 2)  # never more than 15 minutes apart

    def test_a_suspended_agent_is_left_stopped(self):
        for spec_extra, status in (({"desiredState": "Suspended"}, {}), ({}, {"phase": "IdleSuspended"}),
                                   ({}, {"phase": "Failed"})):
            sb = _Sandbox()
            result, _ = self._run(sb, status, spec_extra)
            self.assertEqual((sb.starts, result), (0, {}))

    def test_a_sandbox_that_is_not_stopped_is_left_alone(self):
        sb = _Sandbox(stopped=False)
        self.assertEqual(self._run(sb)[0], {})
        self.assertEqual(sb.starts, 0)

    def test_a_failed_start_is_logged_and_counted_for_the_back_off(self):
        sb = _Sandbox(start_fails=True)
        status, logger = self._run(sb)
        self.assertEqual(status["sandboxRestarts"]["count"], 1)
        self.assertTrue(any("could not be started" in w for w in logger.warnings))

    def test_the_count_resets_once_the_agent_has_stayed_up(self):
        sb = _Sandbox()
        last = {"sandboxRestarts": {"count": 4, "lastStartAt": "2026-10-31T10:00:00Z"}}
        status, _ = self._run(sb, last, ready=True, at=T0 + datetime.timedelta(seconds=599))
        self.assertEqual(status, {})
        status, _ = self._run(sb, last, ready=True, at=T0 + datetime.timedelta(seconds=600))
        self.assertEqual(status["sandboxRestarts"]["count"], 0)
        self.assertEqual(sb.starts, 0)


class _Suspender:
    harnesses = {"openclaw": object()}

    def __init__(self, fails=False):
        self.fails, self.suspends = fails, 0

    def suspend(self, ctx):
        self.suspends += 1
        if self.fails:
            raise RuntimeError("gateway unavailable")


class AutoSuspendTest(unittest.TestCase):
    """The idle timer suspends a running agent, and tries again if the suspend failed."""

    def _tick(self, adapter):
        use_adapter(self, adapter)
        patch, logger = Patch(), Logger()
        idle = (datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(minutes=C.AUTO_SUSPEND_IDLE_MINUTES + 1)).isoformat()
        C.auto_idle_suspend(spec("vkumar4"), {"phase": "Running", "lastActivity": idle},
                            "oss", "user-vkumar4", patch, logger)
        return patch, logger

    def test_an_idle_agent_is_suspended_and_marked(self):
        adapter = _Suspender()
        patch, _ = self._tick(adapter)
        self.assertEqual(adapter.suspends, 1)
        self.assertEqual(patch.spec, {"desiredState": "Suspended"})
        self.assertEqual(patch.status["phase"], "IdleSuspended")

    def test_a_failed_suspend_is_not_marked_so_the_next_tick_tries_again(self):
        patch, logger = self._tick(_Suspender(fails=True))
        self.assertEqual((patch.spec, patch.status), ({}, {}))
        self.assertTrue(any("trying again later" in w for w in logger.warnings))


class _Agents:
    """CustomObjectsApi stand-in holding one Agent."""

    def __init__(self, agent=None, patch_error=None):
        self.agent, self.patch_error, self.gets, self.patches = agent, patch_error, [], []

    def get_namespaced_custom_object(self, group, version, ns, plural, name):
        self.gets.append((ns, name))
        if self.agent is None:
            raise ApiException(404)
        return self.agent

    def patch_namespaced_custom_object_status(self, group, version, ns, plural, name, body):
        if self.patch_error:
            raise ApiException(self.patch_error)
        self.patches.append((ns, name, body))


def _ready(value):
    return {"conditions": [{"type": "Ready", "status": value}]}


class PodReadyEventTest(unittest.TestCase):
    """PodReady follows the agent's Sandbox at once, not on the next 30s timer tick."""

    def _event(self, api, namespace="agent-vkumar4-oss", name="oss", status=_ready("True"), type="MODIFIED"):
        saved = C.kubernetes.client
        self.addCleanup(setattr, C.kubernetes, "client", saved)
        C.kubernetes.client = types.SimpleNamespace(CustomObjectsApi=lambda: api, ApiException=ApiException)
        C.on_sandbox_event(type=type, name=name, namespace=namespace, status=status, logger=Logger())

    def _agent(self, pod_ready=None, desired="Running"):
        conditions = [{"type": "IdentityReady", "status": "True"}]
        if pod_ready:
            conditions.append({"type": "PodReady", "status": pod_ready})
        return {"metadata": {"resourceVersion": "7"}, "spec": {"desiredState": desired},
                "status": {"conditions": conditions}}

    def test_a_ready_sandbox_marks_its_agent_ready_guarded_by_resource_version(self):
        api = _Agents(self._agent("False"))
        self._event(api, namespace="agent-a-b-c-oss")  # a username with dashes
        self.assertEqual(api.gets, [("user-a-b-c", "oss")])
        (ns, name, body), = api.patches
        self.assertEqual(body["metadata"], {"resourceVersion": "7"})
        self.assertEqual([(c["type"], c["status"]) for c in body["status"]["conditions"]],
                         [("IdentityReady", "True"), ("PodReady", "True")])  # other conditions kept

    def test_an_unchanged_state_writes_nothing(self):
        api = _Agents(self._agent("True"))
        self._event(api)
        self.assertEqual(api.patches, [])

    def test_a_suspended_agent_is_not_ready_for_that_reason(self):
        api = _Agents(self._agent("True", desired="Suspended"))
        self._event(api, status=_ready("False"))
        pod_ready = api.patches[0][2]["status"]["conditions"][-1]
        self.assertEqual((pod_ready["status"], pod_ready["reason"]), ("False", "Suspended"))

    def test_other_sandboxes_deletions_missing_agents_and_conflicts_are_left_alone(self):
        api = _Agents(self._agent("False"))
        self._event(api, namespace="openshell-sandboxes")  # the admin workspace
        self._event(api, namespace="agent-vkumar4-other")  # not this sandbox's agent namespace
        self._event(api, type="DELETED")
        self.assertEqual((api.gets, api.patches), ([], []))
        self._event(_Agents())  # 404: no Agent
        self._event(_Agents(self._agent("False"), patch_error=409))  # a concurrent write won

    def test_suspend_clears_pod_ready_with_the_phase(self):
        patch, logger = Patch(), Logger()
        use_adapter(self, types.SimpleNamespace(suspend=lambda ctx: None, harnesses={"openclaw": object()}))
        C.on_desired_state("Suspended", "Running", {"phase": "Running", "conditions": [{"type": "PodReady", "status": "True"}]},
                           spec("vkumar4", desiredState="Suspended"), "oss", "user-vkumar4", patch, logger)
        self.assertEqual(patch.status["phase"], "IdleSuspended")
        self.assertEqual(patch.status["conditions"][-1]["status"], "False")


if __name__ == "__main__":
    unittest.main()


class _Seeder:
    def __init__(self):
        self.seeded, self.updates = [], 0

    def seed(self, ctx, files):
        self.seeded.append(files)

    def update(self, ctx):
        self.updates += 1

    def ready(self, ctx):
        return True


class WorkspaceChangeTest(unittest.TestCase):
    """The agents keep editing the team files; a spec edit must not put the seed back."""

    def setUp(self):
        self.adapter = _Seeder()
        use_adapter(self, self.adapter)
        grant = C._grant_agent_ns_access
        self.addCleanup(setattr, C, "_grant_agent_ns_access", grant)
        C._grant_agent_ns_access = lambda ns, logger: None

    def _change(self, old, new, **extra):
        C.on_workspace_change(reason="update", old=old, new=new, spec=spec("vkumar4", workspace=new, **extra),
                              name="nova", namespace="user-vkumar4", patch=Patch(), logger=Logger())

    def test_only_the_files_whose_spec_content_changed_are_written(self):
        old = {"GOALS.md": "(none yet)", "SOUL.md": "You are Nova."}
        self._change(old, {**old, "SOUL.md": "You are Nova, brief.", "team/dev/SOUL.md": "You are Kai."})
        self.assertEqual(self.adapter.seeded, [{"SOUL.md": "You are Nova, brief.", "team/dev/SOUL.md": "You are Kai."}])
        self.assertEqual(self.adapter.updates, 0)  # no config rewrite, so no restart

    def test_a_removed_file_or_a_suspended_agent_writes_nothing(self):
        self._change({"GOALS.md": "x", "SOUL.md": "y"}, {"SOUL.md": "y"})
        self._change({"SOUL.md": "y"}, {"SOUL.md": "z"}, desiredState="Suspended")
        self.assertEqual(self.adapter.seeded, [])

    def test_other_spec_edits_do_not_touch_the_workspace(self):
        C.on_capabilities_change(reason="update", old=["exec"], new=[], spec=spec("vkumar4", workspace={"GOALS.md": "x"}),
                                 status={}, name="nova", namespace="user-vkumar4", patch=Patch(), logger=Logger())
        self.assertEqual((self.adapter.updates, self.adapter.seeded), (1, []))


class _Restarter:
    def __init__(self, ready=True, boom=None):
        self._ready, self.boom, self.updates = ready, boom, 0

    def update(self, ctx):
        self.updates += 1
        if self.boom:
            raise self.boom

    def ready(self, ctx):
        return self._ready


class _StatusWrites:
    def __init__(self):
        self.writes = []

    def patch_namespaced_custom_object_status(self, group, version, ns, plural, name, body):
        self.writes.append(body)


def _pod_ready(conditions):
    return next(c for c in conditions if c["type"] == "PodReady")


class LiveEditRestartTest(unittest.TestCase):
    """A live edit restarts the harness while the sandbox stays Ready: the agent says Restarting
    until the harness answers, and nothing marks it ready before that."""

    def setUp(self):
        self.api = _StatusWrites()
        saved = C.kubernetes.client.CustomObjectsApi
        self.addCleanup(setattr, C.kubernetes.client, "CustomObjectsApi", saved)
        C.kubernetes.client.CustomObjectsApi = lambda: self.api
        for fn in ("_grant_agent_ns_access", "_reconcile_kc_audiences", "_model_context_condition"):
            self.addCleanup(setattr, C, fn, getattr(C, fn))
        C._grant_agent_ns_access = lambda ns, logger: None
        C._reconcile_kc_audiences = lambda name, spec, logger: None
        C._model_context_condition = lambda ctx: None

    def _edit(self, adapter, **extra):
        use_adapter(self, adapter)
        patch = Patch()
        status = {"conditions": [{"type": "PodReady", "status": "True", "reason": "Ready"}]}
        C.on_capabilities_change(reason="update", old=["a"], new=["b"], spec=spec("vkumar4", **extra),
                                 status=status, name="nova", namespace="user-vkumar4", patch=patch, logger=Logger())
        return patch

    def test_restarting_is_written_first_then_ready(self):
        patch = self._edit(_Restarter())
        self.assertEqual(_pod_ready(self.api.writes[0]["status"]["conditions"])["reason"], "Restarting")
        self.assertEqual(_pod_ready(patch.status["conditions"])["status"], "True")

    def test_a_failed_update_leaves_it_not_ready(self):
        patch = self._edit(_Restarter(boom=RuntimeError("boom")))
        pr = _pod_ready(patch.status["conditions"])
        self.assertEqual((pr["status"], pr["reason"]), ("False", "NotReady"))

    def test_a_suspended_agent_is_not_marked_restarting(self):
        self._edit(_Restarter(), desiredState="Suspended")
        self.assertEqual(self.api.writes, [])

    def test_a_recent_restarting_mark_holds_and_a_stale_one_does_not(self):
        now = datetime.datetime(2026, 12, 10, 8, 0, tzinfo=datetime.timezone.utc)
        mark = lambda secs: {"conditions": [{"type": "PodReady", "status": "False", "reason": "Restarting",
                                             "lastTransitionTime": (now - datetime.timedelta(seconds=secs)).isoformat()}]}
        self.assertTrue(C._restarting(mark(10), now=now))
        self.assertFalse(C._restarting(mark(C.RESTARTING_STALE_SECONDS + 1), now=now))
        self.assertFalse(C._restarting({"conditions": [{"type": "PodReady", "status": "False", "reason": "NotReady"}]}, now=now))


class _ReadyAdapter:
    """An adapter whose sandbox is created, and whose readiness wait succeeds or times out."""
    harnesses = {"openclaw": object()}

    def __init__(self, post_create_error=None, update_error=None):
        self.post_create_error, self.update_error, self.updates = post_create_error, update_error, 0

    def create(self, ctx):
        return {"kind": "Sandbox", "name": ctx.name}

    def post_create(self, ctx):
        if self.post_create_error:
            raise self.post_create_error

    def update(self, ctx):
        self.updates += 1
        if self.update_error:
            raise self.update_error


class CreateReadinessTest(unittest.TestCase):
    """Running means the sandbox is ready: a readiness timeout keeps the agent Pending and retries."""

    def setUp(self):
        stubs = {name: (lambda *a, **k: None) for name in (
            "_ensure_namespace", "_apply_network_policy", "_apply_resource_quota",
            "_grant_agent_ns_access", "_apply_gateway_route", "_model_context_condition")}
        stubs.update(_provision_keycloak_client=lambda *a, **k: True,
                     _provision_agent_memory=lambda *a, **k: "agent_vkumar4_oss",
                     MAX_AGENTS_PER_OWNER=0)
        for attr, value in stubs.items():
            self.addCleanup(setattr, C, attr, getattr(C, attr))
            setattr(C, attr, value)

    def _create(self, adapter):
        use_adapter(self, adapter)
        patch = Patch()
        try:
            C._reconcile(spec("vkumar4"), patch, "oss", "user-vkumar4", Logger(), resuming=False)
            return patch.status, None
        except RuntimeError as e:
            return patch.status, e

    def test_a_ready_sandbox_is_running(self):
        status, raised = self._create(_ReadyAdapter())
        self.assertIsNone(raised)
        self.assertEqual(status["phase"], "Running")
        self.assertEqual(status["suspendReason"], "")

    def test_a_readiness_timeout_stays_pending_and_is_retried(self):
        status, raised = self._create(_ReadyAdapter(post_create_error=TimeoutError("sandbox not ready after 300s")))
        self.assertIsNotNone(raised)  # kopf retries the create
        self.assertEqual(status["phase"], "Pending")
        self.assertIn("sandbox not ready after 300s", status["suspendReason"])
        seeding = next(c for c in status["conditions"] if c["type"] == "SeedingComplete")
        self.assertEqual(seeding["status"], "False")


class RemovedRuntimeWhileSuspendedTest(unittest.TestCase):
    """A suspended agent of a removed runtime still shows why it cannot run."""

    def setUp(self):
        use_adapter(self, _Adapter())

    def test_operator_start_fails_a_suspended_claw_agent(self):
        patch = Patch()
        C.on_resume(spec=spec("vkumar4", runtime="claw", desiredState="Suspended"),
                    status={"phase": "IdleSuspended"}, patch=patch, name="oss",
                    namespace="user-vkumar4", logger=Logger())
        self.assertEqual(patch.status["phase"], "Failed")
        self.assertIn("claw runtime was removed", patch.status["suspendReason"])

    def test_resuming_a_claw_agent_fails_it_instead_of_doing_nothing(self):
        patch = Patch()
        C.on_desired_state(new="Running", old="Suspended", status={"phase": "IdleSuspended"},
                           spec=spec("vkumar4", runtime="claw", desiredState="Running"), name="oss",
                           namespace="user-vkumar4", patch=patch, logger=Logger())
        self.assertEqual(patch.status["phase"], "Failed")
        self.assertIn("claw runtime was removed", patch.status["suspendReason"])


class ConnectionsChangeRetryTest(unittest.TestCase):
    """A failed connections update is raised, so kopf retries it instead of dropping the revision."""

    def _change(self, adapter):
        use_adapter(self, adapter)
        C.on_connections_change(reason="update", old={C.CONNECTIONS_ANNOTATION: "1"},
                                new={C.CONNECTIONS_ANNOTATION: "2"}, spec=spec("vkumar4"), name="oss",
                                namespace="user-vkumar4", patch=Patch(), logger=Logger())

    def test_a_gateway_timeout_is_raised_for_a_retry(self):
        adapter = _ReadyAdapter(update_error=TimeoutError("gateway timeout"))
        with self.assertRaises(TimeoutError):
            self._change(adapter)
        self.assertEqual(adapter.updates, 1)

    def test_a_successful_update_returns(self):
        adapter = _ReadyAdapter()
        self._change(adapter)
        self.assertEqual(adapter.updates, 1)
