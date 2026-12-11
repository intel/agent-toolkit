# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Tool resolution: which registration an agent's skill reaches, and which are refused."""
import unittest

import testlib

C = testlib.load_controller()
URL = "http://mcp-memory-server.agent-operator-system.svc.cluster.local:8000/sse"


def _tool(name, skill, url=URL, created="2026-01-01T00:00:00Z", **spec):
    return {"metadata": {"name": name, "creationTimestamp": created},
            "spec": {"skill": skill, "url": url, **spec}}


class ResolveTest(unittest.TestCase):
    def test_a_tool_is_registered_with_its_fields(self):
        table, phases = C._resolve_tools([_tool("memory", "memory", requiresIdentity=True, alwaysOn=True)])
        self.assertEqual(phases, {"memory": "Registered"})
        self.assertEqual(table["memory"], {"url": URL, "transport": "sse", "requiresIdentity": True,
                                           "alwaysOn": True, "aliases": []})

    def test_the_oldest_tool_wins_a_skill(self):
        newer = _tool("b-new", "memory", url="http://other.ns.svc:8000/sse", created="2026-02-01T00:00:00Z")
        table, phases = C._resolve_tools([newer, _tool("z-old", "memory")])
        self.assertEqual(table["memory"]["url"], URL)
        self.assertEqual(phases, {"z-old": "Registered", "b-new": "Conflicting"})

    def test_off_cluster_urls_are_rejected(self):
        for url in ("http://10.42.3.17:8000/sse", "http://evil.example.com/sse",
                    "http://mcp-memory-server.pgvector.svc.cluster.local.evil.com/sse", ""):
            table, phases = C._resolve_tools([_tool("memory", "memory", url=url)])
            self.assertEqual((table, phases), ({}, {"memory": "Rejected"}), url)

    def test_the_short_service_form_is_accepted(self):
        table, _ = C._resolve_tools([_tool("memory", "memory", url="http://mcp-memory-server.ns.svc:8000/sse")])
        self.assertIn("memory", table)

    def test_an_alias_never_shadows_a_skill_or_an_earlier_alias(self):
        table, _ = C._resolve_tools([
            _tool("memory", "memory"),
            _tool("sandbox", "sandbox", created="2026-01-02T00:00:00Z", aliasSkills=["shell", "memory"]),
            _tool("other", "other", created="2026-01-03T00:00:00Z", aliasSkills=["shell"])])
        self.assertEqual((table["sandbox"]["aliases"], table["other"]["aliases"]), (["shell"], []))

    def test_a_remote_server_needs_credentials_and_https_to_a_host_name(self):
        creds = {"keys": [{"key": "GITHUB_TOKEN", "header": "Authorization"}]}
        table, phases = C._resolve_tools([_tool("gh", "github-remote", url="https://api.githubcopilot.com/mcp/",
                                                transport="streamable-http", credentials=creds)])
        self.assertEqual(phases, {"gh": "Registered"})
        self.assertEqual(table["github-remote"]["credentials"], {
            "keys": [{"key": "GITHUB_TOKEN", "header": "authorization", "style": "bearer"}], "secretRef": None})
        bad_keys = {"keys": [{"key": "lower-case"}]}
        for url, extra in (("https://api.githubcopilot.com/mcp/", {}),                       # no credentials
                           ("http://api.githubcopilot.com/mcp/", {"credentials": creds}),     # not HTTPS
                           ("https://140.82.112.21/mcp/", {"credentials": creds}),            # an IP
                           ("https://api.githubcopilot.com/mcp/", {"credentials": bad_keys}),  # malformed
                           ("https://api.githubcopilot.com/mcp/", {"credentials": creds, "requiresIdentity": True})):
            table, phases = C._resolve_tools([_tool("gh", "github-remote", url=url, **extra)])
            self.assertEqual((table, phases), ({}, {"gh": "Rejected"}), (url, extra))

    def test_a_user_s_own_tool_is_theirs_only_and_has_no_privileges(self):
        own = {"keys": [{"key": "JIRA_TOKEN"}], "secretRef": {"namespace": "user-vkumar4", "name": "vkumar4-jira"}}
        url = "https://jira.example.com/mcp"
        table, phases = C._resolve_tools([_tool("t", "vkumar4-jira", url=url, owner="vkumar4", credentials=own)])
        self.assertEqual((phases, table["vkumar4-jira"]["owner"]), ({"t": "Registered"}, "vkumar4"))
        for skill, extra in (
                ("u-vkumar4-jira", {"credentials": own}),                                  # not its Secret's name (the old u- form)
                ("other-jira", {"credentials": own}),                                      # not named after its Secret
                ("vkumar4-jira", {"credentials": {**own, "secretRef": {"namespace": "user-other",
                                                                         "name": "vkumar4-jira"}}}),  # someone else's keys
                ("vkumar4-jira", {"credentials": {**own, "secretRef": {"namespace": "user-vkumar4",
                                                                         "name": "other-jira"}}}),    # another user's Secret name
                ("vkumar4-jira", {"credentials": {"keys": own["keys"]}}),                  # no secretRef
                ("vkumar4-jira", {"credentials": own, "alwaysOn": True}),
                ("vkumar4-jira", {"credentials": own, "url": "https://mcp.default.svc/mcp"}),  # in-cluster
                ("vkumar4-jira", {"credentials": own, "aliasSkills": ["tickets"]})):
            table, phases = C._resolve_tools([_tool("t", skill, owner="vkumar4", **{"url": url, **extra})])
            self.assertEqual(phases, {"t": "Rejected"}, (skill, extra))

    def test_an_administrator_s_tool_wins_a_name_it_shares_with_a_user_s(self):
        own = {"keys": [{"key": "T"}], "secretRef": {"namespace": "user-alice", "name": "alice-jira"}}
        user = {**_tool("mine", "alice-jira", url="https://jira.example.com/mcp", owner="alice", credentials=own),
                "metadata": {"name": "mine", "creationTimestamp": "2026-01-01T00:00:00Z"}}
        for admin in (_tool("theirs", "alice-jira"), _tool("theirs", "jira", aliasSkills=["alice-jira"])):
            admin = {**admin, "metadata": {"name": "theirs", "creationTimestamp": "2026-06-01T00:00:00Z"}}  # newer
            table, phases = C._resolve_tools([user, admin])
            self.assertEqual(phases, {"mine": "Conflicting", "theirs": "Registered"}, admin["spec"])
            self.assertNotIn("owner", table.get("alice-jira", {}))
        _, phases = C._resolve_tools([user])
        self.assertEqual(phases, {"mine": "Registered"})


class ToolEventTest(unittest.TestCase):
    """A Tool change re-wires only the agents whose tools it changes."""

    def test_only_agents_with_a_changed_tool_are_re_wired(self):
        alice = {"owner": {"username": "alice"}, "skills": ["alice-jira"]}
        bob = {"owner": {"username": "bob"}, "skills": ["shell"]}
        everyone = {"owner": {"username": "carol"}, "skills": ["memory"]}
        before = {"memory": {"url": URL, "alwaysOn": True, "aliases": []}}
        after = {**before, "alice-jira": {"url": "https://jira.example.com/mcp", "owner": "alice", "aliases": []}}
        self.assertNotEqual(C._agent_tools(alice, before), C._agent_tools(alice, after))
        self.assertEqual(C._agent_tools(bob, before), C._agent_tools(bob, after))
        self.assertEqual(C._agent_tools(everyone, before), C._agent_tools(everyone, after))
        # Another user listing alice's tool gets nothing from it.
        self.assertEqual(C._agent_tools({"owner": {"username": "bob"}, "skills": ["alice-jira"]}, after),
                         {"memory": before["memory"]})
