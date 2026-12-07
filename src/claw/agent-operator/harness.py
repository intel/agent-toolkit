# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Harnesses: the agent program the openshell runtime runs in a sandbox.

The runtime owns everything around the program: the workspace, the model provider and its
key, the identity proxy, the network policy and the sandbox's lifecycle. A harness says what
the program is: its start command, environment, config file, port and the binaries that make
its network calls. Each harness serves an OpenAI-style API on loopback at `port` and trusts
the x-gw-user header the platform gateway sets.
"""
import base64
import json
import secrets

import claw_adapter


class OpenClawHarness:
    """OpenClaw's gateway, configured like the claw runtime's OpenClawInstance."""

    name = "openclaw"
    workspace = "/sandbox/.openclaw/workspace"
    config_path = "/sandbox/.openclaw/openclaw.json"
    log_path = "/sandbox/.openclaw/logs/openclaw.log"
    port = 18789
    # The binaries the policy lets reach the network.
    binaries = ["/usr/local/bin/node"]
    # OpenClaw's own loopback clients (a subagent handing its result back, for one) carry no
    # x-gw-user, so trusted-proxy auth refuses them; a password admits loopback callers that send
    # it. Kept in a Secret so every config rewrite renders the same file and does not restart it.
    password_secret = "openclaw-gateway-password"
    # The config is written once from the environment; later edits arrive as a file and a restart.
    command = ["sh", "-c",
               'mkdir -p "$(dirname "$OC_CONFIG")" '
               '&& { [ -s "$OC_CONFIG" ] || printf %s "$OC_CONFIG_B64" | base64 -d > "$OC_CONFIG"; } '
               '&& cd /app && exec node openclaw.mjs gateway --port ' + str(port)]
    # The supervisor restarts the main process (restart policy always) with the new file. The
    # bracket keeps pkill -f from matching this shell's own command line, which would kill it.
    restart = ["sh", "-c", "pkill -f '[o]penclaw-gateway' || true"]

    def environment(self, config):
        """The environment the start command needs, given the rendered config."""
        # SQLite (OpenClaw's memory index) puts temp files in /var/tmp before /tmp. /var/tmp
        # looks writable but the policy denies it, so the index could never be built.
        # OpenClaw's exec wrapper writes /proc/self/oom_score_adj, which the sandbox refuses;
        # the shell's error starts every exec result, and the model takes it for a failure.
        return {"OC_CONFIG": self.config_path, "SQLITE_TMPDIR": "/tmp",  # nosec B108: sandbox-local tmp
                "OPENCLAW_CHILD_OOM_SCORE_ADJ": "0",
                "OC_CONFIG_B64": base64.b64encode(config.encode()).decode()}

    def config(self, runtime, ctx):
        """openclaw.json: the claw runtime's config, served on loopback behind the gateway relay."""
        tools, plugins = {}, []
        for skill in ctx.skills or []:
            tools.update(claw_adapter.SKILL_MAP.get(skill, {}).get("tools", {}))
            plugins.extend(claw_adapter.SKILL_MAP.get(skill, {}).get("plugins", []))
        # Code execution is this runtime's purpose: exec is always on, in the sandboxed pod.
        tools.update(claw_adapter.SKILL_MAP["shell"]["tools"])
        mcp_servers, _ = runtime._mcp_wiring(ctx)
        # The relay delivers every request from loopback, after the platform gateway signed the
        # user in and named them in x-gw-user; nothing else can reach the relay.
        cfg = {**runtime.cfg, "trustedProxies": ["127.0.0.1/32"]}
        model = runtime._model_vars(ctx)
        cr = claw_adapter._render_cr(
            "openclaw-instance.yaml.j2", cfg=cfg, name=ctx.name, namespace=ctx.namespace,
            cr_namespace=ctx.cr_namespace, owner_label=ctx.owner.replace("@", "_at_"),
            model_key_secret="unused", tools=tools, plugins=plugins, tools_deny=ctx.tools_deny,
            mcp_servers=mcp_servers, web_fetch_proxy="", **model)
        config = cr["spec"]["config"]["raw"]
        provider, _, key = runtime.model_gateway(ctx)
        config["models"]["providers"][provider]["apiKey"] = key
        # What the OpenClaw operator adds on the claw runtime: without gateway.mode OpenClaw
        # refuses to start. Loopback only: the supervisor's relay is the way in.
        config["gateway"].update(mode="local", bind="loopback", port=self.port)
        config["gateway"]["auth"]["password"] = self._password(runtime, ctx)
        # /tmp, OpenClaw's default log dir, is wiped on every restart, so the log of a failure was
        # gone after the next update. A fixed name is not pruned daily: cap it (5 archives kept).
        config["logging"] = {"file": self.log_path, "maxFileBytes": 10 * 1024 * 1024}
        # Memory embeddings go through LiteLLM with the agent's own key, like its chats, so no
        # rule needs the AI Gateway, where any model answers with no key and no accounting.
        # Without LiteLLM they go to the embedding URL (the embedding model's own), which the
        # policy then allows.
        search = config.get("memory", {}).get("search")
        if search and runtime.genai:
            search["remote"] = {"baseUrl": runtime.os_cfg["modelBaseUrl"] or runtime.model_base_url,
                                "apiKey": "${OPENAI_API_KEY}"}
        return json.dumps(config, indent=2)

    def _password(self, runtime, ctx):
        """The agent's loopback gateway password, from its Secret; made once, on first use.

        It opens only this agent's own gateway, and only from loopback inside its sandbox: the
        platform's route still needs x-gw-user. The namespace, and so the Secret, go with the agent."""
        c = runtime.k8s.client
        api = c.CoreV1Api()
        try:
            data = api.read_namespaced_secret(self.password_secret, ctx.namespace).data or {}
            if data.get("password"):
                return base64.b64decode(data["password"]).decode()
            exists = True
        except c.ApiException as e:
            if e.status != 404:
                raise
            exists = False
        password = secrets.token_urlsafe(32)
        body = c.V1Secret(
            metadata=c.V1ObjectMeta(name=self.password_secret, namespace=ctx.namespace,
                                    labels={"app.kubernetes.io/managed-by": "agent-operator",
                                            "intel-stack.io/agent": ctx.name}),
            string_data={"password": password})
        if exists:
            api.replace_namespaced_secret(self.password_secret, ctx.namespace, body)
            return password
        try:
            api.create_namespaced_secret(ctx.namespace, body)
        except c.ApiException as e:
            if e.status != 409:
                raise
            return self._password(runtime, ctx)  # made by a concurrent reconcile: use that one
        return password


HARNESSES = {OpenClawHarness.name: OpenClawHarness}
