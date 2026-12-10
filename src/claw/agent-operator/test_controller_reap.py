# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""An owner namespace is reaped with its last agent, but never while it holds connections."""
import types
import unittest

from testlib import ApiException, Logger, load_controller

NS = "user-alice"


class _Core:
    def __init__(self, mod, labels, secrets=(), boom=None):
        self.mod, self.labels, self.secrets, self.boom = mod, labels, set(secrets), boom
        self.deleted, self.reads = [], []

    def read_namespace(self, ns):
        return types.SimpleNamespace(metadata=types.SimpleNamespace(labels=self.labels, deletion_timestamp=None))

    def read_namespaced_secret(self, name, ns):
        self.reads.append((name, ns))
        if self.boom:
            raise self.boom
        if name not in self.secrets:
            raise ApiException(status=404)
        return object()

    def list_namespaced_secret(self, *a, **kw):
        raise AssertionError("the operator lists no Secrets")

    def delete_namespace(self, ns):
        self.deleted.append(ns)


class _Custom:
    def __init__(self, agents, tools):
        self.agents, self.tools = agents, tools

    def list_namespaced_custom_object(self, **kw):
        return {"items": [{"metadata": {"name": n}} for n in self.agents]}

    def list_cluster_custom_object(self, *a, **kw):
        return {"items": self.tools}


OWN = {"spec": {"skill": "u-alice-gh", "owner": "alice",
                "credentials": {"keys": [{"key": "token"}], "secretRef": {"namespace": NS, "name": "alice-gh"}}}}
REGISTERED = {"spec": {"skill": "jira", "credentials": {"keys": [{"key": "token"}]}}}
SHARED = {"spec": {"skill": "org", "credentials": {"keys": [{"key": "t"}], "secretRef": {"namespace": "x", "name": "org"}}}}
BOBS = {"spec": {"skill": "u-bob-gh", "owner": "bob",
                 "credentials": {"keys": [{"key": "token"}], "secretRef": {"namespace": "user-bob", "name": "bob-gh"}}}}


class ReapOwnerNamespaceTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_controller()
        self.mod.kubernetes.client.ApiException = ApiException
        self.log = Logger()

    def _reap(self, secrets=(), tools=(OWN, REGISTERED, SHARED, BOBS), agents=("last",), boom=None, labels=None):
        core = _Core(self.mod, {self.mod.OWNER_NAMESPACE_LABEL: "true"} if labels is None else labels, secrets, boom)
        self.mod.kubernetes.client.CoreV1Api = lambda: core
        self.mod.kubernetes.client.CustomObjectsApi = lambda: _Custom(list(agents), list(tools))
        self.mod._reap_owner_namespace(NS, exclude="last", logger=self.log)
        return core

    def test_the_last_agent_gone_and_no_connections_reaps(self):
        core = self._reap()
        self.assertEqual(core.deleted, [NS])
        # Only the user's possible connections are read, each by name.
        self.assertEqual(sorted(core.reads), [("alice-gh", NS), ("alice-jira", NS)])

    def test_an_own_server_connection_keeps_the_namespace(self):
        self.assertEqual(self._reap(secrets={"alice-gh"}).deleted, [])

    def test_a_registered_tool_connection_keeps_the_namespace(self):
        self.assertEqual(self._reap(secrets={"alice-jira"}).deleted, [])

    def test_an_unreadable_connection_keeps_the_namespace(self):
        core = self._reap(boom=ApiException(status=403))
        self.assertEqual(core.deleted, [])
        self.assertEqual(len(self.log.warnings), 1)

    def test_another_agent_keeps_the_namespace(self):
        self.assertEqual(self._reap(agents=("last", "other")).deleted, [])

    def test_a_namespace_not_marked_owner_is_never_reaped(self):
        self.assertEqual(self._reap(labels={}).deleted, [])


if __name__ == "__main__":
    unittest.main()
