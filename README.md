# IaC Copilot (PoC)

A minimal **agentic IaC copilot** built with **LangGraph**. Given a one-line
intent like `deploy nginx app`, it:

1. Parses the intent (LLM with rule-based fallback).
2. Retrieves relevant snippets from a local markdown knowledge base (FAISS,
   keyword fallback).
3. Provisions a local **kind** Kubernetes cluster with **Terraform**.
4. Validates a generic Helm chart (`helm lint`, `helm template`,
   `kubectl apply --dry-run=client`).
5. Deploys with `helm upgrade --install`.
6. Runs health checks (`kubectl get pods`, `rollout status`, `get service`,
   `get endpoints`).
7. Produces a pass/fail eval report and saves a structured JSON run log to
   `runs/`.

The graph is intentionally **linear and conservative**: failures get recorded
in state and the run continues to the eval/summary stage so you always get a
report. No silent failures, no fancy autonomy.

---

## Project layout

```
iac-agent-copilot/
  main.py                  # CLI entrypoint
  agent/                   # LangGraph orchestration
    graph.py               #   wires nodes into a StateGraph
    state.py               #   TypedDict for the shared state
    nodes.py               #   one function per pipeline stage
    prompts.py             #   intent-parser + summarizer prompts
  tools/                   # subprocess wrappers (all return CommandResult)
    shell.py               #   captures stdout/stderr/return-code/duration
    terraform.py           #   fmt / init / validate / plan / apply / destroy
    helm.py                #   lint / template / upgrade --install / uninstall
    kubectl.py             #   apply --dry-run / get pods / rollout status / ...
  rag/                     # tiny local RAG
    ingest.py              #   loads rag/docs, optionally builds FAISS index
    retriever.py           #   FAISS if available, else keyword search
    docs/                  #   markdown knowledge base (6 files)
  infra/kind/              # Terraform for a local kind cluster
    main.tf
    outputs.tf
  charts/sample-app/       # Generic Helm chart (works for nginx + others)
    Chart.yaml
    values.yaml
    templates/{deployment,service,_helpers}.{yaml,tpl}
  evals/                   # Pass/fail eval over the final state
    schemas.py
    checks.py
  runs/                    # JSON run artifacts (one per invocation)
```

---

## Required system dependencies

These must be installed and on `PATH`:

| Tool       | Why                                                 | Quick install                                                                                  |
|------------|-----------------------------------------------------|------------------------------------------------------------------------------------------------|
| Python 3.10+ | Runs the agent                                   | https://www.python.org/downloads/                                                              |
| Docker     | kind clusters run as Docker containers              | https://www.docker.com/products/docker-desktop                                                 |
| `kind`     | Local Kubernetes-in-Docker                          | https://kind.sigs.k8s.io/docs/user/quick-start/#installation                                  |
| `kubectl`  | Cluster client                                      | https://kubernetes.io/docs/tasks/tools/                                                        |
| `helm`     | Chart deploys                                       | https://helm.sh/docs/intro/install/                                                            |
| `terraform`| Provisions the kind cluster declaratively           | https://developer.hashicorp.com/terraform/install                                              |

Sanity check:

```bash
docker info
kind version
kubectl version --client
helm version
terraform version
```

> **Windows**: PowerShell works fine. Use forward slashes in paths inside
> `.env` to avoid escaping headaches.

---

## Setup

```bash
# 1. clone, then:
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

# 2. install dependencies
pip install -r requirements.txt

# 3. configure environment (optional — agent works without an LLM)
cp .env.example .env
# edit .env to add OPENAI_API_KEY if you want LLM intent parsing + semantic RAG

# 4. (optional) build the FAISS index from rag/docs
python main.py --ingest
```

---

## Running the CLI

The happy path:

```bash
python main.py "deploy nginx app"
```

What you'll see, in order:

1. A dependency check (lists any missing binaries and exits if so).
2. A live LangGraph run through 8 nodes.
3. A `Stages` table (terraform / helm / dry-run / deploy / health).
4. An `Eval` table (per-check pass/fail).
5. A `Summary` panel with the next step.
6. A path to `runs/<timestamp>-<hash>.json` containing the full state.

Other modes:

```bash
python main.py --ingest        # rebuild FAISS index from rag/docs
python main.py --destroy       # terraform destroy (tear the cluster down)
python main.py --no-cluster "deploy nginx app"  # skip the terraform binary check
```

After a successful run, reach the deployed app with:

```bash
kubectl -n default port-forward svc/nginx 8080:80
# open http://localhost:8080
```

---

## How each folder contributes

| Folder       | Role                                                                                  |
|--------------|---------------------------------------------------------------------------------------|
| `agent/`     | The LangGraph wiring. `nodes.py` is the file you'll edit most.                       |
| `tools/`     | The only places that `subprocess.run`. Every command produces a `CommandResult`.      |
| `rag/`       | Loads markdown into memory; serves it via keyword or FAISS retrieval.                |
| `infra/`     | Terraform that owns the cluster lifecycle. Re-runnable.                              |
| `charts/`    | A small, generic Helm chart. The agent overrides `image.repository` / `image.tag`.   |
| `evals/`     | Reads the final state and produces a structured pass/fail report.                    |
| `runs/`      | One JSON file per CLI invocation. The source of truth when debugging.                |

---

## Design constraints (recap)

- **Real tools through subprocess.** No mocks. `shell.run_command` captures
  `stdout`, `stderr`, `return_code`, and `duration_seconds` for every call.
- **No hidden failures.** If a node fails, the state is updated with the
  failure and downstream nodes mark themselves `skipped`. The eval/summary
  stage always runs.
- **Deterministic IaC.** Terraform + kind + a pinned, hand-written Helm chart.
  The LLM only parses intent and writes the summary in v1.
- **Strict state contract.** See `agent/state.py` for the full `AgentState`
  TypedDict.
- **Observability built-in.** `runs/<id>.json` contains the parsed intent,
  retrieved docs, all stages, every command log (with stdout/stderr tails),
  the eval report, and the final summary.

---

## Next steps: adding LLM-based generation later

The PoC deliberately uses a hand-written chart and a hand-written Terraform
module. To add LLM generation later, replace these stages while keeping the
rest of the pipeline intact:

1. **LLM-generated Helm values** (easiest first step).
   Add a node `generate_values` between `retrieve_docs` and `validate_helm`
   that asks the LLM for a `values.yaml` override based on the parsed intent
   + retrieved docs. Write it to a temp file and pass `-f` to `helm lint` /
   `helm template` / `helm upgrade`.
2. **LLM-generated Helm chart templates.**
   Add a node `generate_chart` that writes a chart into `charts/<app>/`.
   Reuse `validate_helm` as-is — if the LLM produces invalid YAML, the
   existing gates (`helm lint`, `helm template`, `kubectl apply --dry-run`)
   will catch it before anything hits the cluster.
3. **LLM-generated Terraform.**
   Riskier. Constrain the LLM to write into a separate `infra/<app>/` dir
   and gate it on `terraform fmt` + `terraform validate` + `terraform plan`
   (refuse `apply` if `plan` shows destructive changes you didn't ask for).
4. **Self-healing retry loops.**
   Promote the linear graph to a conditional one: on `validate_helm`
   failure, route back to `generate_values` with the failing stderr in
   context. Cap the retries (e.g. 2) so you never loop forever.
5. **Better eval.**
   Add functional checks: `curl` the port-forwarded service, assert the
   right status code, check resource limits in the live deployment.

The skeleton already supports all of this — the graph builder, state shape,
tool wrappers, and run logging don't need to change.

---

## Troubleshooting

- `docker daemon not running` -> start Docker Desktop.
- `cluster already exists` -> `python main.py --destroy` then re-run, or
  `kind delete cluster --name iac-copilot`.
- `<none>` in `kubectl get endpoints` output -> service selector doesn't match
  any Ready pods. Check `kubectl get pods -A` and `kubectl describe pod ...`.
- The agent always saves the failing command's stderr to
  `runs/<id>.json`. Start there.
