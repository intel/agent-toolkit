# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""An owner namespace is reaped with its last agent, but never while it holds connections."""
import types
import unittest

from testlib import Logger, load_controller

NS = "user-alice"


class _Core:
    def __init__(self, labels, connections=(), boom=None):
        self.labels, self.connections, self.boom = labels, list(connections), boom
        self.deleted, self.selectors = [], []

    def read_namespace(self, ns):
        return types.SimpleNamespace(metadata=types.SimpleNamespace(labels=self.labels, deletion_timestamp=None))

    def list_namespaced_secret(self, ns, label_selector=None):
        self.selectors.append(label_selector)
        if self.boom:
            raise self.boom
        return types.SimpleNamespace(items=self.connections)

    def delete_namespace(self, ns):
        self.deleted.append(ns)


class _Custom:
    def __init__(self, names):
        self.names = names

    def list_namespaced_custom_object(self, **kw):
        return {"items": [{"metadata": {"name": n}} for n in self.names]}


class ReapOwnerNamespaceTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_controller()
        self.log = Logger()

    def _reap(self, core, agents=("last",)):
        self.mod.kubernetes.client.CoreV1Api = lambda: core
        self.mod.kubernetes.client.CustomObjectsApi = lambda: _Custom(list(agents))
        self.mod._reap_owner_namespace(NS, exclude="last", logger=self.log)

    def _owner(self, **kw):
        return _Core({self.mod.OWNER_NAMESPACE_LABEL: "true"}, **kw)

    def test_the_last_agent_gone_and_no_connections_reaps(self):
        core = self._owner()
        self._reap(core)
        self.assertEqual(core.deleted, [NS])
        self.assertIn("intel-stack.io/connection", core.selectors[0])

    def test_connections_keep_the_namespace(self):
        core = self._owner(connections=[object()])
        self._reap(core)
        self.assertEqual(core.deleted, [])

    def test_unlistable_connections_keep_the_namespace(self):
        core = self._owner(boom=RuntimeError("(403) forbidden"))
        self._reap(core)
        self.assertEqual(core.deleted, [])
        self.assertEqual(len(self.log.warnings), 1)

    def test_another_agent_keeps_the_namespace(self):
        core = self._owner()
        self._reap(core, agents=("last", "other"))
        self.assertEqual(core.deleted, [])

    def test_a_namespace_not_marked_owner_is_never_reaped(self):
        core = _Core({})
        self._reap(core)
        self.assertEqual(core.deleted, [])


if __name__ == "__main__":
    unittest.main()
