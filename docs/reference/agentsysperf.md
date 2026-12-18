# AgentSysPerf

[← Docs index](../README.md)

[AgentSysPerf](https://github.com/intel/agentsysperf) benchmarks agents on the Agent Toolkit. It records scored Terminal-Bench runs and concurrency ladders with their system cost, and shows them on its own dashboard, in Grafana and in Langfuse. It is off by default. Switched on, the agent-toolkit install also installs it; switched off, nothing of it is installed, fetched or torn down.

## Before the first install

In `env/<env>/config.agent-toolkit.yaml`:

```yaml
agentsysperf_enabled: true
# A concurrency ladder holds one connection per slot; the install stops below 600.
pgvector_parameters: {max_connections: "600", shared_buffers: "1GB"}
pgvector_resources: {requests: {cpu: "1", memory: 2Gi}, limits: {cpu: "8", memory: 8Gi}}
# How task pods reach the package indexes (they install their runtime with pip at start):
agentsysperf_task_egress: direct              # with agentsysperf_public_nameservers, or: proxy (the site proxy in global_config.yaml)
agentsysperf_public_nameservers: ["8.8.8.8"]  # up to three resolvers the site lets DNS out to
```

Set `pgvector_parameters` before pgvector is installed; on an existing install, re-install pgvector with it.

## Install

```bash
./toolkit_manager.sh install agent-toolkit
```

On a running toolkit, add AgentSysPerf without the full agent-toolkit install:

```bash
./toolkit_manager.sh install asp_dashboard
```

The install fetches the AgentSysPerf source at `agentsysperf_version` into `env/<env>/agentsysperf` (or uses your checkout in `agentsysperf_repo_dir`), builds the driver and dashboard images once and loads them on every node. The dashboard is at `https://agent-sysperf.<base_domain_name>/`, behind Keycloak sign-in for the platform admin group.

## Run a benchmark

From the fetched source:

```bash
export KUBECONFIG=$PWD/env/<env>/kubeconfig.yaml
cd env/<env>/agentsysperf
helm install smoke deploy/chart -n agent-sandbox-system -f deploy/chart/presets/smoke.yaml
helm install tb2 deploy/chart -n agent-sandbox-system -f deploy/chart/presets/tb2-gateway.yaml
# A concurrency ladder needs the model named; the contract holds the one the driver uses:
M=$(kubectl -n agent-sysperf get cm asp-cluster-env -o jsonpath='{.data.AGENTSYSPERF_LLM_MODEL}')
helm install ladder deploy/chart -n agent-sandbox-system -f deploy/chart/presets/streams-live.yaml --set streams.model=$M
```

The presets are described in AgentSysPerf's `docs/TOOLKIT_ONBOARDING.md`. Runs are yours: `helm uninstall <name>` when done; results stay in the store.

Or from the dashboard: **Run an experiment** starts a smoke test or a scored task (no agent, or a live agent on the model above) as a Job in `agent-sandbox-system`, one at a time. Anyone the dashboard's sign-in admits can start one. The Job is deleted a day after it finishes; the results stay in the store.

## Remove

```bash
./toolkit_manager.sh teardown asp_platform
```

This removes AgentSysPerf and leaves the rest of the toolkit running: the dashboard and its Keycloak client, the images on every node, the `agent-sysperf` namespace, the contract and Secrets, the driver RBAC, the Pushgateway and Grafana dashboards, the results database `aspdb` and the LiteLLM key alias `agent-sysperf-driver`. Export results you want to keep first. Then set `agentsysperf_enabled: false`. Switch it off only after removing it: switched off, a teardown leaves AgentSysPerf alone.

## What gets installed

| Component | What it does |
|---|---|
| `asp_platform` | Preflight; the results database `aspdb` on pgvector and Secret `asp-pg-dsn`; a non-admin LiteLLM key (`asp-litellm-key`); the driver's ServiceAccount and RBAC (`asp-runner`); the router token, for a ServiceAccount with no rights (`agentsysperf-router-client`); Langfuse keys, a Pushgateway and Grafana dashboards; the cluster contract (ConfigMap `asp-cluster-env`) every run reads |
| `asp_images` | Builds the driver and dashboard images once with a pinned BuildKit, loads them on every node, labels the nodes (`agentsysperf.intel.com/images`) |
| `asp_dashboard` | The dashboard, published on the gateway with Keycloak sign-in, and its "Run an experiment" page (Jobs in `agent-sandbox-system`) |

The `agent-sysperf` namespace is in the ambient mesh. Task pods are not: AgentSysPerf labels them `istio.io/dataplane-mode: none`.

## Settings

In `env/<env>/config.agent-toolkit.yaml`:

| Key | Default | Purpose |
|---|---|---|
| `agentsysperf_enabled` | `false` | Install AgentSysPerf with the toolkit |
| `agentsysperf_version` | `v2.0.0rc7` | AgentSysPerf release whose source is fetched; `v2.0.0rc7` or later (the "Run an experiment" page behind the gateway sign-in) |
| `agentsysperf_repo_url` | `https://github.com/intel/agentsysperf` | Where it is fetched from |
| `agentsysperf_repo_dir` | `""` | A checkout of your own instead of the fetch |
| `agentsysperf_task_egress` | `direct` | `direct` (with `agentsysperf_public_nameservers`) or `proxy` (the site proxy, by address) |
| `agentsysperf_image_source` | `build` | `build` on the nodes, or `registry` with `agentsysperf_registry` and `agentsysperf_image_tag` |
| `agentsysperf_dashboard_enabled` | `true` | The dashboard and its route |
| `agentsysperf_dashboard_allowed_groups` | `[]` | Keycloak groups that may sign in, and so start experiments; empty: the platform admin group |
| `agentsysperf_llm_model` | first of `llm_services_autodeploy_models` | Model the driver calls through LiteLLM |
| `agentsysperf_driver_node` | `""` | Pin the driver to a node |
| `agentsysperf_sandbox_nodes` | `[]` | Task-pod nodes for run-streams ladders; empty: the driver's node |

## Known limitations

- **The public AgentSysPerf repository has no 2.0 release yet.** Until it does, point `agentsysperf_repo_url` at a repository that has `agentsysperf_version`, or set `agentsysperf_repo_dir`.
- **The sandbox router ends a request after 30 s.** agent-sandbox v1.0.12's Go router answers HTTP 502 when a command's answer has not started by then. AgentSysPerf `v2.0.0rc5` and later wait for longer commands inside the task pod; `v2.0.0rc4` and earlier fail any command that runs longer than 30 s.
- **Images are built on the nodes** until AgentSysPerf publishes them; then set `agentsysperf_image_source: registry`. Building copies the images to the other nodes one at a time, through the installer host.
- **Measurement-grade CPU pinning:** runs use the toolkit's NRI policies. AgentSysPerf's `apply.sh` stays a manual step.
- **No internet and no proxy:** task pods cannot install their runtime. Use the site proxy until AgentSysPerf ships a prebuilt runtime or a local package index.
- **Failed run pods block toolkit re-installs:** the agent-toolkit install waits for every pod in `agent-sandbox-system`. `helm uninstall` failed runs, and delete failed experiments, before installing again: when none is running, `kubectl -n agent-sandbox-system delete job -l agentsysperf.intel.com/experiment`.
- **Not supported:** OpenShift, `routing_mode: path` while the dashboard is on, AgentSysPerf's hardware-counter layers (they need its role observers and node kernel settings).
