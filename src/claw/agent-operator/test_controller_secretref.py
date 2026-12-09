# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""*SecretRef reads never fail silently and never log the credential."""
import base64
import types
import unittest

from testlib import Logger, load_controller

NS = "agent-devuser-oss"


class _Core:
    def __init__(self, data=None, boom=None):
        self.data, self.boom, self.reads = data, boom, []

    def read_namespaced_secret(self, name, namespace):
        self.reads.append((name, namespace))
        if self.boom:
            raise self.boom
        return types.SimpleNamespace(data=self.data)


def _b64(s):
    return base64.b64encode(s.encode()).decode()


class ReadSecretKeyTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_controller()
        self.log = Logger()

    def _read(self, core, secret_name="my-pat", key="token"):
        self.mod.kubernetes.client.CoreV1Api = lambda: core
        ctx = types.SimpleNamespace(namespace=NS, name="oss", logger=self.log)
        return self.mod.AgentContext._read_secret_key(ctx, secret_name, key)

    def test_a_present_value_is_decoded_quietly(self):
        core = _Core({"token": _b64("ghp_realtoken")})
        self.assertEqual(self._read(core), "ghp_realtoken")
        self.assertEqual(self.log.warnings, [])
        self.assertEqual(core.reads, [("my-pat", NS)])

    def test_an_unset_ref_reads_nothing_and_says_nothing(self):
        core = _Core({"token": _b64("x")})
        self.assertIsNone(self._read(core, secret_name=None))
        self.assertEqual((self.log.warnings, core.reads), ([], []))

    def test_an_empty_value_and_a_missing_key_are_told_apart(self):
        for data, word, other in (({"token": ""}, "empty", "absent"),
                                  ({"pat": _b64("x")}, "absent", "empty"),
                                  (None, "absent", "empty")):
            self.log.warnings.clear()
            self.assertIsNone(self._read(_Core(data)))
            self.assertEqual(len(self.log.warnings), 1)
            self.assertIn(word, self.log.warnings[0])
            self.assertNotIn(other, self.log.warnings[0])

    def test_an_unreadable_secret_warns_and_does_not_raise(self):
        self.assertIsNone(self._read(_Core(boom=RuntimeError("(404) not found"))))
        self.assertIn("unreadable", self.log.warnings[0])

    def test_no_warning_carries_the_secret(self):
        secret = "ghp_donotlogme"
        for core in (_Core({"token": ""}), _Core({"pat": _b64(secret)}), _Core(None),
                     _Core(boom=RuntimeError("(403) forbidden"))):
            self.log.warnings.clear()
            self._read(core)
            for w in self.log.warnings:
                self.assertNotIn(secret, w)
                self.assertNotIn(_b64(secret), w)

    def test_the_warning_says_where_to_look(self):
        self._read(_Core({"token": ""}), key="apiKey")
        for expected in ("my-pat", "'apiKey'", NS, "oss"):
            self.assertIn(expected, self.log.warnings[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)


class ConnectionSecretTest(unittest.TestCase):
    """A connection's values come only from that user's console-made Secret for that connection."""
    SPEC = {"owner": {"username": "alice", "principal": "alice@example.com"}}
    CREDS = {"keys": [{"key": "TOKEN", "header": "authorization", "style": "bearer"}], "secretRef": None}

    def setUp(self):
        self.mod = load_controller()
        self.log = Logger()

    def _secret(self, labels, value="tok", rv="7"):
        meta = types.SimpleNamespace(labels=labels, resource_version=rv)
        core = types.SimpleNamespace(reads=[])

        def read(name, namespace):
            core.reads.append((name, namespace))
            return types.SimpleNamespace(metadata=meta, data={"TOKEN": _b64(value)})
        core.read_namespaced_secret = read
        self.mod.kubernetes.client.CoreV1Api = lambda: core
        return core

    def _labels(self, **over):
        return {"app.kubernetes.io/managed-by": "agent-backend", "intel-stack.io/owner": "alice",
                "intel-stack.io/connection": "github_remote", **over}

    def test_the_user_s_connection_for_the_tool_is_used_with_its_version(self):
        core = self._secret(self._labels())
        self.assertEqual(self.mod._tool_secret(self.SPEC, "github_remote", self.CREDS, self.log), ({"TOKEN": "tok"}, "7"))
        self.assertEqual(core.reads, [("alice-github-remote", "user-alice")])

    def test_a_secret_that_only_has_the_right_name_is_refused(self):
        for labels in ({}, self._labels(**{"intel-stack.io/owner": "bob"}), self._labels(**{"intel-stack.io/connection": "github-remote"}),
                       self._labels(**{"app.kubernetes.io/managed-by": "someone"})):
            self._secret(labels)
            self.assertIsNone(self.mod._tool_secret(self.SPEC, "github_remote", self.CREDS, self.log), labels)

    def test_an_own_tool_reads_its_secretref_and_checks_it_is_the_owner_s(self):
        creds = {**self.CREDS, "secretRef": {"namespace": "user-alice", "name": "alice-jira"}}
        self._secret(self._labels(**{"intel-stack.io/connection": "jira"}))
        self.assertEqual(self.mod._tool_secret(self.SPEC, "u-alice-jira", creds, self.log, owner="alice")[0], {"TOKEN": "tok"})
        self._secret(self._labels(**{"intel-stack.io/connection": "other"}))
        self.assertIsNone(self.mod._tool_secret(self.SPEC, "u-alice-jira", creds, self.log, owner="alice"))

    def test_a_value_that_would_break_the_header_is_refused_and_never_logged(self):
        for bad in ("tok\r\nX-Evil: 1", "\x00"):
            self._secret(self._labels(), value=bad)
            self.assertIsNone(self.mod._tool_secret(self.SPEC, "github_remote", self.CREDS, self.log))
        self.assertFalse(any("X-Evil" in m for m in self.log.infos + self.log.warnings + self.log.errors))
