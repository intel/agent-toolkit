---
name: agent-toolkit-install
description: Install, check, update or remove Intel® Agent Toolkit with Toolkit Manager (intel/toolkit-manager, toolkit_manager.sh). Use when someone says "install the Agent Toolkit", "set up agent toolkit on my server", "is my machine big enough", "my install fails", "turn on verbose or debug output", "share the installer log", "is my install working", "add a node", "upgrade the toolkit" or "remove it / start over". Checks host prerequisites first (memory for the default models, AMX CPU, proxy, Docker, ports, Hugging Face token, Kata needs), then walks configure, init agent-toolkit, environment settings, install, validate and client access, explains what each teardown target deletes, and warns that a debug log holds secrets.
---

# Install Intel® Agent Toolkit

This file is a summary. The exact steps, commands and fixes are in the `references/` file that each table row points to: open that file before you answer.

Intel® Agent Toolkit is not installed from this repository. Toolkit Manager (`intel/toolkit-manager`) clones it into `ext/enterprise.agent-toolkit/` and installs it with the layers below it. All commands run from the Toolkit Manager root. See `AGENTS.md` to find the root, the environment and the track.

Ask before running anything that changes the host or cluster. Steps that need a terminal or a sudo password are the user's to run.

## 1. Check prerequisites

Go through `references/prerequisites.md` and report every row that fails before going on. The usual blockers:
- **Memory.** The default install requests about 139 GiB. On 128 GB, change the default model first (step 4).
- **Docker on the host.** Kubespray removes it and its images.
- **Proxy.** Without `http_proxy`, `https_proxy` and `no_proxy` in `global_config.yaml`, preflight stops with `No internet connectivity`.

## 2. Get Toolkit Manager

```bash
git clone https://github.com/intel/toolkit-manager.git && cd toolkit-manager
```

This is the main track; `release-2.0` behaves the same. For the 1.2 release track use `git clone -b release-1.2 ...`. The toolkit and inference revisions that `init` will clone are pinned in `configs/repos/repos.agent-toolkit.yaml`: `yq '.repos[] | [.layer,.rev]' configs/repos/repos.agent-toolkit.yaml`.

## 3. Prepare the host (user runs this)

```bash
./toolkit_manager.sh configure
```

It installs Python, yq, kubectl and helm and builds `.venv`. It asks for confirmation and needs a terminal; the user runs it. An existing kubectl or helm is kept whatever its version (warning only).

## 4. Create the environment and set it up

```bash
./toolkit_manager.sh init agent-toolkit            # add --env <name> for anything other than "local"
```

This clones the inference and toolkit repos into `ext/` and seeds `env/<env>/`. Then edit:
- `env/<env>/global_config.yaml`: `base_domain_name` (default `inteltoolkits.ai`), the proxy settings, `gateway_tls_mode`, `storage_backend`, and Kata (`kata_containers_enabled`, `kata_runtime`).
- `env/<env>/config.agent-toolkit.yaml`: components (`openshell_enabled`, `kuberay_enabled`, ...) and `llm_services_autodeploy_models`. For 128 GB set `["qwen2-5-coder-7b"]`.
- Multi-node or remote: list the nodes in `env/<env>/nodes.yaml` (`nodes_control_plane`, plus `nodes_workers` for dedicated workers, with the SSH user and key). `install` generates `inventory/hosts.yaml` from it, with `ansible_connection` set for each node. A main-track checkout older than commit `1cb0739` (10 Nov 2026) leaves `ansible_connection` out, so node tasks would run on the installer host: update it first (troubleshoot INS-21). To add or remove nodes after install, use `add-node` and `remove-node`.
- Export `HF_TOKEN` if any model is gated.

The agent-toolkit-configuration skill explains every key.

## 5. Install

```bash
./toolkit_manager.sh install agent-toolkit --env <env>
```

- It starts with the node readiness report on every node in `nodes.yaml` (report only, capped at 5 minutes; `node_preflight_enabled: false` turns it off). The report is in `env/<env>/logs/health-report-latest.{txt,html}`. A FAIL does not stop the install, but fix it with its hint and run the install again.
- It then installs infrastructure (Kubernetes, storage), platform, inference (LiteLLM, the guard model and the default model) and the toolkit. Validation runs on a fresh single node took 41-57 minutes.
- Progress and errors go to `env/<env>/logs/install-agent-toolkit-<timestamp>.log`.
- Debug logging (`TKM_LOG_LEVEL=debug` or `trace`) writes the LiteLLM master key and `HF_TOKEN` into that log in plain text. Before running it, tell the user so. Never paste or share the whole log: quote only the error lines, and delete the log when done. In a `debug` log, leave out the `EXEC` lines (`grep -v '> EXEC '`). A `trace` log has secrets on other lines too, so quote nothing from it beyond the `fatal:` line.
- If it fails, use the agent-toolkit-troubleshoot skill, fix the cause, and run the same command again. Re-running resumes.

## 6. Verify and connect

```bash
export KUBECONFIG=$PWD/env/<env>/kubeconfig.yaml
kubectl get llminferenceservices -n llm-inference          # every model Ready? (OVMS models: inferenceservices)
./toolkit_manager.sh validate agent-toolkit --env <env>
```

- Always check the models first. The install waits for the guard and default models (15 minutes each by default) and fails if one is not Ready by then. Validate once every model is Ready.
- `validate` sends one test request through LiteLLM and, on NFS, creates and deletes a probe volume. Tell the user before running it.
- For client access (hosts entries, the CA in `env/<env>/logs/toolkit-manager-ca.crt`, the LiteLLM UI), see `references/lifecycle.md` "After install".
- For agent code, use the agent-toolkit-components skill.

## Update, remove, start over

`references/lifecycle.md` has:
- every command
- the timings
- what each teardown target deletes and keeps
- how to move to new toolkit or inference revisions (`init --upgrade`), and the two upgrades that need manual steps

Warn the user before:
- `teardown agent-toolkit` or a toolkit component, which deletes that component's data and credentials
- `teardown inference`, which also removes the toolkit, LiteLLM and its master key
- `teardown platform`, which deletes every database, including LiteLLM keys and spend
- `teardown kubernetes` or `teardown infrastructure`, which delete the whole cluster
