# Agent Sandbox and Kata from agent code

The toolkit installs upstream `kubernetes-sigs/agent-sandbox` (version in `agent_sandbox_version`, default `v1.0.10`). Agents run model-generated code in short-lived pods from a warm pool. The Python SDK is `k8s-agent-sandbox`. Pin it to the same version as the controller: `pip install k8s-agent-sandbox==1.0.10`. The router image follows the same version: `registry.k8s.io/agent-sandbox/sandbox-router-go:<agent_sandbox_version>`.

## What is in the cluster

| Object | Name | Namespace |
|---|---|---|
| Controller | Deployment `agent-sandbox-controller` | `agent-sandbox-system` |
| Router (proxy to sandbox pods) | Deployment `sandbox-router`, Service `sandbox-router-svc:8080` | `agent-sandbox-system` |
| Router authentication | No Secret. The router checks the caller's ServiceAccount token with the Kubernetes TokenReview API (`--authz-mode=tokenreview`). | |
| Python template and pool | SandboxTemplate `python-sandbox-template`, SandboxWarmPool `python-pool` (5 warm pods) | `agent-sandbox-system` |
| Kata template and pool (only when `kata_containers_enabled: true`) | SandboxTemplate `kata-sandbox-template`, SandboxWarmPool `kata-pool` (1 warm pod) | `agent-sandbox-system` |

The namespace is fixed. Upstream manifests and both templates hard-code `agent-sandbox-system`.

## Three things the SDK needs

1. **`namespace="agent-sandbox-system"` on every call that takes it**, for example `create_sandbox()`, `get_sandbox()`, `list_all_sandboxes()`, `delete_sandbox()`. Not on `SandboxClient()`, which has no such argument. The SDK defaults to `"default"`. With the default you get one of:
   - `SandboxWarmPoolNotFoundError("SandboxWarmPool requested does not exist: ...")`
   - from a pod whose Role is only in `agent-sandbox-system`, an immediate 403 `cannot create resource "sandboxclaims" ... in the namespace "default"`. That is a namespace mistake, not missing RBAC.
2. **A ServiceAccount token for the router.** The router rejects a call without `Authorization: Bearer <token>` with HTTP 401. It only authenticates: any valid ServiceAccount token of this cluster is accepted. In a pod, use the pod's own token (`/var/run/secrets/kubernetes.io/serviceaccount/token`). From a laptop, `kubectl create token <sa> -n <ns>` gives a one-hour token; do not add `--audience`, because the router checks the token against the API server's own audience.
3. **Kubernetes RBAC for the caller.** The SDK creates `SandboxClaim`s itself through the Kubernetes API, and the router does not do it for you. A laptop with an admin kubeconfig already has the access. An agent **pod** needs a Role and RoleBinding (below), otherwise it gets `403 ... cannot create resource "sandboxclaims"`.

## RBAC for an in-cluster agent **(changes the cluster)**

The agent's namespace must also be labelled `istio.io/dataplane-mode=ambient` (`namespace-onboarding.md`), otherwise calls to the router get a connection reset.

Replace `<agent-ns>` and `<agent-sa>`. This covers the Kubernetes API calls the 1.0.10 SDK makes. It does not read pods.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: sandbox-client
  namespace: agent-sandbox-system
rules:
  - apiGroups: ["extensions.agents.x-k8s.io"]
    resources: ["sandboxclaims"]
    verbs: ["create", "get", "list", "watch", "patch", "delete"]
  - apiGroups: ["agents.x-k8s.io"]
    resources: ["sandboxes"]
    verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: sandbox-client-<agent-ns>
  namespace: agent-sandbox-system
subjects:
  - kind: ServiceAccount
    name: <agent-sa>
    namespace: <agent-ns>
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: sandbox-client
```

Check it: `kubectl auth can-i create sandboxclaims.extensions.agents.x-k8s.io -n agent-sandbox-system --as=system:serviceaccount:<agent-ns>:<agent-sa>`

## Code

In a pod, connect to the router Service directly and pass the pod's token with `extra_headers`. Running this creates a SandboxClaim and deletes it again in `terminate()` **(changes the cluster)**:

```python
from pathlib import Path
from k8s_agent_sandbox import SandboxClient
from k8s_agent_sandbox.models import SandboxDirectConnectionConfig

token = Path("/var/run/secrets/kubernetes.io/serviceaccount/token").read_text().strip()
client = SandboxClient(connection_config=SandboxDirectConnectionConfig(
    api_url="http://sandbox-router-svc.agent-sandbox-system.svc.cluster.local:8080",
    extra_headers={"Authorization": f"Bearer {token}"}))
sandbox = client.create_sandbox(warmpool="python-pool", namespace="agent-sandbox-system")
try:
    result = sandbox.commands.run("python3 -c 'print(6*7)'")
    print(result.stdout)
finally:
    sandbox.terminate()
```

- The kubelet rotates the token file. Read it again for each new client; a token read once at start-up expires.
- The pod's ServiceAccount token must be mounted (do not set `automountServiceAccountToken: false`). The same ServiceAccount needs the Role above.
- `warmpool="kata-pool"` runs the same code in a Kata microVM. A comment in `charts/agent-sandbox/kata-templates.yaml` shows `create_sandbox(template=...)`, which is wrong for SDK 1.0.10: the argument is `warmpool`.
- `SandboxClient()` with no config opens its own `kubectl port-forward` tunnel, but cannot send a token, so this router answers 401. From a laptop, run `kubectl port-forward -n agent-sandbox-system svc/sandbox-router-svc 8080:8080` and use `SandboxDirectConnectionConfig(api_url="http://127.0.0.1:8080", extra_headers={"Authorization": f"Bearer {token}"})` with a token from `kubectl create token default -n agent-sandbox-system`.
- `SandboxInClusterConnectionConfig` connects straight to the sandbox pod and times out: sandbox pods accept traffic only from the router.
- The Python runtime image serves `POST /execute {"command": "..."}` on port 8888 and returns `stdout`, `stderr` and `exit_code`.

## What code inside a sandbox can and cannot do

| | Sandbox pod |
|---|---|
| Ingress | Only from the router (`app=sandbox-router`) |
| Egress | Public IPs only. Private ranges (RFC 1918), link-local and the cluster are blocked. |
| DNS | Public resolvers `8.8.8.8` and `1.1.1.1`; no cluster DNS |
| Proxy | None. On a network where the internet is reachable only through a proxy, sandboxes have no egress. |
| Limits | 1 CPU, 1 GiB, non-root (uid 1000), all capabilities dropped |

So code in a sandbox **cannot** reach LiteLLM, Redis, pgvector, internal package mirrors or the Kubernetes API. This is intentional. Pass inputs in with the command or files and read outputs back through the SDK. For egress that a policy controls, use OpenShell (`openshell.md`).

A custom SandboxTemplate must keep the pod label `istio.io/dataplane-mode: none`. Without it the pod joins the mesh and the egress NetworkPolicy no longer applies.

## Kata microVMs

Kata is an infrastructure component. Its switches `kata_containers_enabled` and `kata_runtime` (`kata-fc`, `kata-qemu` or `both`) live in `env/<env>/global_config.yaml`, not in the toolkit config. The sandbox role uses `kata-fc` when that RuntimeClass exists, else `kata-qemu`.

- Kata pods run only on nodes labelled `ei-kata-eligible=true`: `kubectl get nodes -L ei-kata-eligible`.
- Runtime of the warm pod: `kubectl get pod -n agent-sandbox-system -l sandbox=kata -o jsonpath='{.items[0].spec.runtimeClassName}'`.

## Inspect

```bash
kubectl get deploy,pods,svc -n agent-sandbox-system
kubectl get sandboxtemplate,sandboxwarmpool,sandboxclaim,sandbox -n agent-sandbox-system
kubectl logs -n agent-sandbox-system deploy/agent-sandbox-controller
kubectl logs -n agent-sandbox-system -l app=sandbox-router
```

`kubectl get sandboxwarmpool` shows `NAME READY DESIRED AGE` (`-o wide` adds `TEMPLATE`); there is no SIZE column.
