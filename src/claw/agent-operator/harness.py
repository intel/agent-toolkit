# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Harnesses: the agent program the runtime runs in an agent's OpenShell sandbox.

spec.runtime names the harness. The runtime (openshell_adapter) owns everything around the
program: the workspace, the model provider and its key, the identity proxy, the network policy
and the sandbox's lifecycle. A harness says what the program is: its image, start command,
environment, config file, port and the binaries that make its network calls.

Every harness must:
- serve an OpenAI-style chat API (and any dashboard) on loopback at `port`, trusting the
  x-gw-user header: the sandbox's relay is the only way in, after the platform gateway;
- send model calls to the base URL and key it is given (the key may be a placeholder the
  supervisor resolves) and reach MCP servers at the URLs it is given, over SSE;
- read its config from `config_path`, which a restart (the `restart` command) re-reads;
- keep its state under /sandbox, which survives restarts; the workspace files go to `workspace`.

A new harness is a class with the attributes and methods of OpenClawHarness, and an entry in
from_config.
"""
import base64
import json
import os
import secrets

TEMPLATE_DIR = os.path.dirname(os.path.abspath(__file__))
# Sent when no key is needed: the in-cluster AI Gateway takes none.
NO_KEY = "sk-no-key-needed"
# A secret reference the supervisor resolves to the model provider's key.
PROVIDER_KEY = "${OPENAI_API_KEY}"


def from_config(os_cfg):
    """The harnesses this cluster runs, by spec.runtime name."""
    return {OpenClawHarness.name: OpenClawHarness(image=os_cfg["image"])}


def _render(template_name, **values):
    """Render a YAML template with [[ ]] / [% %] / [# #] delimiters (no clash with Helm or YAML)."""
    import yaml  # noqa: PLC0415
    from jinja2 import Environment, FileSystemLoader, StrictUndefined  # noqa: PLC0415
    env = Environment(
        loader=FileSystemLoader(TEMPLATE_DIR), undefined=StrictUndefined,
        variable_start_string="[[", variable_end_string="]]",
        block_start_string="[%", block_end_string="%]",
        comment_start_string="[#", comment_end_string="#]",
        # YAML output, not HTML: values are JSON-encoded in the template instead.
        trim_blocks=True, lstrip_blocks=True, autoescape=False)  # nosec B701
    return yaml.safe_load(env.get_template(template_name).render(**values))


class OpenClawHarness:
    """OpenClaw's gateway."""

    name = "openclaw"
    workspace = "/sandbox/.openclaw/workspace"
    config_path = "/sandbox/.openclaw/openclaw.json"
    log_path = "/sandbox/.openclaw/logs/openclaw.log"
    port = 18789
    # The binaries the policy lets reach the network.
    binaries = ["/usr/local/bin/node"]
    # spec.skills OpenClaw implements itself: config tools and bundled plugins.
    skills = {
        "shell": {"tools": {"exec": {"mode": "full"}}},
        "browser-automation": {"plugins": ["browser-automation"]},
        "diagram-maker": {"plugins": ["diagram-maker"]},
        "canvas": {"plugins": ["canvas"]},
    }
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

    def __init__(self, image):
        self.image = image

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
        """openclaw.json for this agent."""
        tools, plugins = {}, []
        for skill in ctx.skills or []:
            tools.update(self.skills.get(skill, {}).get("tools", {}))
            plugins.extend(self.skills.get(skill, {}).get("plugins", []))
        # Code execution is the sandbox's purpose: exec is always on.
        tools.update(self.skills["shell"]["tools"])
        mcp_servers, _ = runtime._mcp_wiring(ctx)
        _, _, key = runtime.model_gateway(ctx)
        # Memory embeddings go through LiteLLM with the agent's own key, like its chats, so no
        # rule needs the AI Gateway, where any model answers with no key and no accounting.
        # Without LiteLLM they go to the embedding URL (the embedding model's own), which the
        # policy then allows.
        embedding = ((runtime.os_cfg["modelBaseUrl"] or runtime.model_base_url, PROVIDER_KEY) if runtime.genai
                     else (runtime.cfg["embeddingBaseUrl"], NO_KEY))
        config = _render(
            "openclaw.json.j2", cfg=runtime.cfg, name=ctx.name, cr_namespace=ctx.cr_namespace,
            tools=tools, plugins=plugins, tools_deny=ctx.tools_deny, mcp_servers=mcp_servers,
            model_key=key, embedding_base_url=embedding[0], embedding_key=embedding[1],
            password=self._password(runtime, ctx), port=self.port,
            owner=ctx.owner if "@" in str(getattr(ctx, "owner", "")) else "", log_path=self.log_path,
            **runtime._model_vars(ctx))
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
