# AgentSysPerf (Agent Benchmarking)

[AgentSysPerf](https://github.com/intel/agentsysperf) benchmarks agents on this cluster. It records
scored Terminal-Bench runs and concurrency ladders together with their system cost, and shows them
on its own dashboard, in Grafana and in Langfuse.

The toolkit installs and wires it; AgentSysPerf itself is used unmodified. Toolkit Manager's
`init agent-toolkit` clones it into `ext/agentsysperf` at the release pinned in
`configs/repos/repos.agent-toolkit.yaml`, and three components of this layer (`asp_platform`,
`asp_images`, `asp_dashboard`) set it up from that checkout.

## Turn it on

1. In `env/<env>/config.agent-toolkit.yaml`, set `agentsysperf_enabled: true`. An env created before
   this release has no AgentSysPerf section: add the line.
2. Install as usual: `./toolkit_manager.sh install agent-toolkit --env <env>`. An env inited before
   this release must run `init agent-toolkit` once more, so that `ext/agentsysperf` is cloned.

It needs `pgvector_enabled` and `agent_sandbox_enabled` (both on by default). LiteLLM
(`auth_type: litellm_vkey`), Langfuse and observability are used when present. The install stops
on OpenShift, and on `routing_mode: path` while the dashboard is on.

## Settings

All in the AgentSysPerf section of `env/<env>/config.agent-toolkit.yaml`:

| Key | Default | Purpose |
|---|---|---|
| `agentsysperf_enabled` | `false` | The switch |
| `agentsysperf_image_source` | `build` | `build`: on the nodes from `ext/agentsysperf`; `registry`: published images |
| `agentsysperf_dashboard_enabled` | `true` | Dashboard at `https://agent-sysperf.<base_domain_name>/`, Keycloak sign-in |
| `agentsysperf_dashboard_allowed_groups` | `[]` | Keycloak groups that may open it; empty: the platform admin group |
| `agentsysperf_llm_model` | first of `llm_services_autodeploy_models` | Model the driver calls through LiteLLM |
| `agentsysperf_driver_node` | `""` | Pin the driver to this node; empty: any node with the images |
| `agentsysperf_sandbox_nodes` | `[]` | Task-pod nodes for run-streams ladders; empty: the driver's node |
| `agentsysperf_teardown_delete_results` | `false` | `true`: teardown also drops the results database |

While it is on, pgvector gets 600 connections and 8 GiB (run-streams ladders hold one connection
per slot).

## What the install adds

- a results database `aspdb` on the toolkit's pgvector
- a non-admin LiteLLM key (alias `agent-sysperf-driver`)
- the driver's ServiceAccount, RBAC and router token in `agent-sandbox-system`
- the cluster contract, ConfigMap `asp-cluster-env` (in `agent-sysperf` and `agent-sandbox-system`), which every run reads
- a Pushgateway and Grafana dashboards
- the images, built once and loaded on every node (`agentsysperf.intel.com/images` node label)
- the dashboard behind the gateway's Keycloak sign-in

## Run a benchmark

From the AgentSysPerf checkout:

```bash
cd ext/agentsysperf
helm install smoke deploy/chart -n agent-sandbox-system -f deploy/chart/presets/smoke.yaml
helm install tb1 deploy/chart -n agent-sandbox-system -f deploy/chart/presets/tb2-gateway.yaml
```

The presets are described in `ext/agentsysperf/docs/TOOLKIT_ONBOARDING.md`. Runs started with
`helm install` are yours: teardown leaves their releases and Job pods.

## Teardown

`teardown agent-toolkit` (or `teardown asp_platform`) removes everything the install added and
revokes the LiteLLM key. It keeps the results database unless `agentsysperf_teardown_delete_results: true`.
