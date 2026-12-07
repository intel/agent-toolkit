<!-- Copyright (C) 2026 Intel Corporation -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# Claw end-to-end walkthrough

For whoever installs claw and wants to confirm each part works: step-by-step checks, with
the output to expect. Run them from the root of your AI Solutions checkout. What claw is,
how to configure it, and its security model are in [claw.md](claw.md).

```bash
export KUBECONFIG=$PWD/env/<env>/kubeconfig.yaml
```

---

## Create an agent

**You need:** the Agent Toolkit installed with its default model, `claw_enabled: true` in
`env/<env>/config.agent-toolkit.yaml`, and the claw components installed:

```bash
./es_auto_installer.sh install mcp_servers --env <env>
./es_auto_installer.sh validate mcp_servers --only --env <env>
kubectl get tools        # memory   memory   true   true   Registered
```

### 1. Create the agent

```bash
kubectl apply -f ext/enterprise.agent-toolkit/docs/examples/agent.yaml
kubectl -n user-alice wait agent/demo --for=jsonpath='{.status.phase}'=Running --timeout=10m
kubectl -n user-alice get agent demo -o jsonpath='{range .status.conditions[*]}{.type}={.status}{"\n"}{end}'
```

```text
IdentityReady=True
MemoryReady=True
BackendReady=True
SeedingComplete=True
```

### 2. Look at what was provisioned

The agent runs in an OpenShell sandbox named after it, in its agent namespace (its OpenShell
workspace). Connect the `openshell` CLI first ([openshell.md](openshell.md#connect-the-cli-admin-control-plane)), then:

```bash
kubectl get namespace agent-alice-demo --show-labels
kubectl -n agent-alice-demo get sandboxes.agents.x-k8s.io,pod,networkpolicy,resourcequota,limitrange
sx() { openshell sandbox exec --workspace agent-alice-demo -n demo --no-tty -- "$@"; }
sx cat /sandbox/.openclaw/workspace/AGENTS.md
```

### 3. Chat with the agent

In the console (see [Use the console](#use-the-console)): **Chat** on `demo`. Asked "What is
the capital of France?", it answers `Paris`; how long it takes depends on the model and the
hardware. Scripts use the agent's route instead, as in [Use the REST API](#use-the-rest-api).

### 4. Use memory

Ask in the chat: "Use your memory_write tool to store this fact in your long-term memory: the
release codename is BLUEFIN. Then confirm." Then:

```bash
kubectl -n agent-operator-system logs deploy/mcp-memory-server | grep AUDIT
```

```text
AUDIT memory_write azp=agent-alice-demo schema=agent_alice_demo tier=auto
```

In a new chat, "Use your memory_read tool to look up the release codename." answers from
memory, not from the conversation. Small models do not always call the tool; if the answer
does not mention `BLUEFIN`, ask again.

### 5. Run code and reach a site

Ask in the chat: "Run print(2**100) in Python and tell me the output." The agent runs it with
its own `exec`, inside its sandbox, and answers `1267650600228229401496703205376`. Then allow
one domain and try two:

```bash
kubectl -n user-alice patch agent demo --type merge -p '{"spec":{"webFetchAllowlist":["example.com"]}}'
web() { sx node -e "fetch('$1').then(r => console.log(r.status), e => console.log('refused', e.cause?.code ?? e))"; }
web https://example.com/          # 200
web https://www.wikipedia.org/    # refused: no policy allows it
```

The policy applies to the running sandbox, without a restart.

### 6. Suspend and resume

```bash
sx sh -c 'echo kept > /sandbox/.openclaw/workspace/marker.txt'
kubectl -n user-alice patch agent demo --type merge -p '{"spec":{"desiredState":"Suspended"}}'
kubectl -n agent-alice-demo get pods                    # no sandbox pods
kubectl -n user-alice patch agent demo --type merge -p '{"spec":{"desiredState":"Running"}}'
kubectl -n user-alice wait agent/demo --for=jsonpath='{.status.phase}'=Running --timeout=5m
sx cat /sandbox/.openclaw/workspace/marker.txt
```

The file written before the suspend is still there (`kept`).

### 7. Delete the agent

```bash
kubectl -n user-alice delete agent demo
kubectl get namespace agent-alice-demo user-alice    # both are removed
```

The agent's Keycloak client, memory schema and sandbox are deleted with it, and `user-alice` is removed
once its last agent is gone.

---

## Use the REST API

**You need:** the claw components above and `agent_backend`
(`./es_auto_installer.sh install agent_backend --only --env <env>`), and `agents.<domain>` and
`keycloak.<domain>` resolving to the platform gateway.

```bash
DOMAIN=<base_domain_name>
SECRET=$(kubectl -n agent-operator-system get secret agent-api-client -o jsonpath='{.data.client-secret}' | base64 -d)
TOKEN=$(curl -s https://keycloak.$DOMAIN/realms/agent-toolkit/protocol/openid-connect/token \
  -d grant_type=client_credentials -d client_id=agent-api --data-urlencode "client_secret=$SECRET" \
  --data-urlencode 'scope=agent:read agent:write agent:converse' | jq -r .access_token)
api() { curl -s "https://agents.$DOMAIN$2" -X "$1" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' ${3:+-d "$3"}; }

api GET /api/authz-config | jq '{roles: .roles.enforcement, scopes: .scopes.enforcement}'
# agent-automation-a1: an agent namespace is at most 19 characters
api POST /api/agents '{"name":"a1"}' | jq -r .href               # /api/agents/user-automation/a1
kubectl -n user-automation wait agent/a1 --for=jsonpath='{.status.phase}'=Running --timeout=10m
api GET /api/agents/user-automation/a1/provisioning | jq -c '[.steps[] | {(.key): .state}]'
curl -s https://agents.$DOMAIN/gw/user-automation/a1/v1/chat/completions -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"model":"openclaw","messages":[{"role":"user","content":"What is the capital of France?"}]}'
```

Enforcement reports `true` for both, provisioning shows every step `ok`, and the chat answers
through the agent's own route. Without a token every call is `401`; a token requested with only `agent:read`
gets `403 insufficient_scope` on `POST /api/agents`.

To share the agent, `POST /api/agents/user-automation/a1/grants` with
`{"grantee":"<email>","capabilities":["converse"]}` (the token needs `agent:grant`). Before the
grant, that user gets `404` for the agent and `403` on its route; with it, they can chat; after
`DELETE …/grants/<name>`, both again. Each step is a row in `audit_events`.

---

## Use the console

**You need:** `agent_console` installed
(`./es_auto_installer.sh install agent_console --env <env>`), a user in the `agent-toolkit`
realm with an email address, and `agents.<domain>` and `keycloak.<domain>` resolving to the
platform gateway in your browser.

1. Open `https://agents.<domain>/` and sign in. **Agents** lists yours.
2. **Create**, name the agent, and select tools; it reaches `Running` in about a minute.
3. **Open dashboard** shows the agent's OpenClaw Control UI; **Chat** talks to it. Both go to
   `https://agents.<domain>/gw/user-<you>/<name>/`.
4. Under **Share access**, grant another user `converse` for an hour. They can now open the
   dashboard; anyone else gets `403 RBAC: access denied`. **Revoke** refuses their next request
   within seconds; a dashboard they already have open is closed within `claw_dashboard_session`
   (5 minutes by default).

---

## If it does not work

| Symptom | Cause | Fix |
|---|---|---|
| The chat answer is `Context overflow: prompt too large for the model`, and the OpenClaw log (`/sandbox/.openclaw/logs/openclaw.log` in the sandbox) shows `rawError=413 Payload Too Large` | The inference gateway's request buffer is Envoy's 32 KiB default. An agent request is larger than that | `install agent_operator` adds a `ClientTrafficPolicy` with `bufferLimit: 50Mi` (`claw_ai_gateway_buffer_limit`), but only when no other policy targets the gateway. If one does, raise its `bufferLimit` |
| The chat answer is `Context overflow` and the log shows a token-length error | The agent's context size does not match the model's served length | Check the agent's `ModelContext` condition; set `claw_model_context_window` or `spec.model.contextWindow` ([Context size](claw.md#context-size)) |
| `curl` to `ai-gateway` gets `Connection reset by peer` | The calling namespace is not in the ambient mesh, and the platform enforces STRICT mTLS | Label the namespace `istio.io/dataplane-mode=ambient` |
| The sandbox starts but model calls are refused | The agent's model gateway is not in its policy | Check `spec.model.provider` names a gateway the cluster offers ([How an agent runs](claw.md#how-an-agent-runs)) |
