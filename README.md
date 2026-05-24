# IaC Copilot (PoC, v3)

An **agentic IaC copilot** built with **LangGraph**. Given a one-line intent
or a small `deploy.yaml`, it can:

- Stand up a local **kind** Kubernetes cluster with Terraform.
- **Build local app images** (Node.js backend, React frontend, or any
  Dockerfile-shaped project) and load them into kind.
- Deploy them as Helm releases, with frontend → backend wired via in-cluster
  Service DNS — **no Ingress required**.
- Validate every step (`terraform fmt/validate/init/plan/apply`, `helm
  lint/template`, `kubectl apply --dry-run=client`, `helm upgrade --install`,
  rollout/endpoints health checks).
- Save a structured JSON run log to `runs/`.

**v3 adds a `plan → validate → risk summary → approval → deploy → report`
workflow** so deployments can be reviewed and approved before anything touches
the cluster. See [Plan / Approval Workflow](#plan--approval-workflow) below.

Two modes share most of the pipeline:

| Mode    | Trigger                                                      | What it does                                                    |
|---------|--------------------------------------------------------------|------------------------------------------------------------------|
| `image` | `deploy nginx app`                                           | Deploy one public container image.                              |
| `stack` | `--manifest deploy.yaml`, or `deploy stack backend=./api frontend=./web` | Discover local apps, build images, load into kind, deploy each as its own release. |

```mermaid
flowchart LR
  P[parse_intent] -->|stack| D[discover_and_plan]
  P -->|image| R[retrieve_docs]
  D --> R
  R --> C[ensure_cluster]
  C -->|stack| B[build_images]
  C -->|image| V[validate_helm]
  B --> V
  V --> H[deploy_helm]
  H --> K[validate_k8s]
  K --> E[evaluate]
  E --> S[summarize]
```

Failures get recorded in state and downstream nodes mark themselves
`skipped`. The eval/summary stage always runs.

---

## Required system dependencies

Add `docker` to the existing list once you start using stack mode.

| Tool        | Why                                                    |
|-------------|--------------------------------------------------------|
| Python 3.10+| Runs the agent                                         |
| Docker      | kind cluster, image builds                             |
| `kind`      | Local Kubernetes-in-Docker                             |
| `kubectl`   | Cluster client                                         |
| `helm`      | Chart deploys                                          |
| `terraform` | Provisions the kind cluster                            |
| (optional) `OPENAI_API_KEY` | LLM intent parser, summary, semantic RAG    |

---

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env   # edit if you want LLM features
```

---

## Quickstart

### 1. Stack mode with the bundled dummy apps

A minimal Node (Express) backend and a Vite/React frontend live in
`examples/`. They're wired so the React UI hits the backend via an nginx
`/api` proxy inside the frontend pod.

```powershell
python main.py --manifest examples/deploy.yaml --yes
```

You will see, in order:

1. **Deploy plan** table (apps, ports, images, env, build).
2. LangGraph runs `parse_intent → discover_and_plan → retrieve_docs →
   ensure_cluster → build_images → validate_helm → deploy_helm →
   validate_k8s → evaluate → summarize`.
3. Stages + eval tables.
4. Run artifact at `runs/<id>.json`.

Once it's green:

```powershell
kubectl -n iac-copilot-apps port-forward svc/frontend 8080:80
# open http://localhost:8080  -> React UI calls /api/hello and /api/items
```

The browser only ever talks to the frontend Service. nginx inside that pod
proxies `/api/*` to `http://backend:3000` via in-cluster DNS.

### 2. Image mode (single public image)

```powershell
python main.py "deploy nginx app"
```

This still works exactly as before — single release, default namespace.

### 3. Stack mode from a single natural-language intent

```powershell
python main.py "deploy stack backend=./examples/backend frontend=./examples/frontend" --yes
```

The rule-based parser extracts `backend=path frontend=path` pairs and runs
discovery on each before deploying.

### 4. Local dev outside the cluster

```powershell
cd examples/backend && npm install && npm start            # http://localhost:3000
cd examples/frontend && npm install && npm run dev         # http://localhost:5173
```

Vite proxies `/api` to the local backend so the UI behaves identically.

### 5. Tear it all down

```powershell
python main.py --destroy
```

---

## How frontend ↔ backend talk in the cluster

For pod-to-pod calls (anything happening **inside** the cluster):
`http://backend:3000` — Kubernetes Service DNS.

For the browser (running on **your machine** via `kubectl port-forward`):
the React app calls **relative** URLs like `/api/hello`. nginx inside the
frontend image proxies those to the backend Service. The plan finalizer
sets:

- Build args:  `VITE_API_URL=/api`, `REACT_APP_API_URL=/api`
- Container env: `BACKEND_HOST=backend`, `BACKEND_PORT=3000`, `API_URL=http://backend:3000`

So you get **same-origin** API calls in the browser without Ingress.

---

## CLI

Direct deploy (v1/v2 style, still works exactly as before):

```
python main.py "<intent>"           # image or stack via NL
python main.py --manifest FILE      # stack via deploy.yaml
python main.py --yes                # auto-approve the deploy plan
python main.py --no-build           # skip docker build + kind load
python main.py --ingest             # rebuild FAISS RAG index
python main.py --destroy            # terraform destroy the kind cluster
python main.py --no-cluster ...     # skip terraform binary check
python main.py --env dev|staging|prod ...  # select policy environment
```

v3 plan / deploy subcommands:

```
python main.py plan --manifest examples/deploy.yaml --env dev
python main.py plan "deploy nginx app" --env dev
python main.py deploy --plan generated/<run_id>/deployment_plan.json --approve
python main.py deploy --manifest examples/deploy.yaml --env dev --approve
```

---

## Plan / Approval Workflow

v3 splits "review" from "apply". Two new subcommands sit on top of the same
LangGraph nodes used by direct deploy:

```mermaid
flowchart LR
  subgraph "plan (no cluster mutation)"
    P1[parse_intent] --> P2[discover_and_plan]
    P2 --> P3[retrieve_docs]
    P3 --> P4[generate_values_artifacts]
    P4 --> P5[policy_check]
    P5 --> P6[risk_summary]
    P6 --> P7[write_plan_artifacts]
  end
  subgraph "deploy --plan (cluster pipeline)"
    D1[load_plan_artifact] --> D2[enforce_approval]
    D2 -->|blocked| D9[write_deploy_report]
    D2 -->|ok| D3[ensure_cluster]
    D3 --> D4[build_images?]
    D4 --> D5[validate_helm]
    D5 --> D6[deploy_helm]
    D6 --> D7[validate_k8s]
    D7 --> D8[evaluate]
    D8 --> D9
  end
  P7 -.artifact bundle.-> D1
```

### 1. Generate a plan

```powershell
python main.py plan --manifest examples/deploy.yaml --env staging
```

This:

- Parses or discovers the deployment (same as direct deploy).
- Retrieves docs from RAG if available.
- Renders per-app Helm values into the bundle.
- Runs deterministic **policy checks** for the selected environment.
- Scores **risk** (`low` | `medium` | `high`).
- Writes everything to `generated/<run_id>/`. **Nothing on the cluster
  changes.**

Artifact bundle layout:

```
generated/<run_id>/
  deployment_plan.json     # reloadable source of truth
  risk_summary.md          # human-readable summary
  policy_report.json       # full per-check report
  commands_preview.md      # commands `deploy --plan` would run
  values/
    backend.values.yaml
    frontend.values.yaml   # or nginx.values.yaml in image mode
```

### 2. Review

`risk_summary.md` is designed to be the single thing a reviewer reads:

```markdown
# Deployment Risk Summary

**Environment:** `staging`
**Deploy mode:** `stack`
**Risk level:** **MEDIUM**

## Apps
- **backend** (api, build) — image `iac-copilot/backend:<tag>`, port 3000/3000
- **frontend** (web, build) — image `iac-copilot/frontend:<tag>`, port 80/80

## Notable changes
- Builds local image for `backend`
- Builds local image for `frontend`
- Deploys 2 Helm release(s) into namespace `iac-copilot-apps`
- Frontend depends on backend via in-cluster Service DNS

## Policy
- PASS `namespace_isolation`
- PASS `resource_limits::backend`
- FAIL `approval_required` — env=staging requires explicit approval

## Approval
Required before deployment (env=`staging`).

## Next
python main.py deploy --plan generated/<run_id>/deployment_plan.json --approve
```

If `OPENAI_API_KEY` is set, a one-paragraph TL;DR gets prepended via the LLM —
purely cosmetic, no fallback risk.

### 3. Deploy from the plan

```powershell
python main.py deploy --plan generated/<run_id>/deployment_plan.json --approve
```

This:

- Reloads `deployment_plan.json` exactly as it was written.
- Re-prints the saved policy report + risk summary.
- Re-runs the policy check with `approval_granted=true`.
- If any check status is `fail`, **the deploy is blocked** and the run exits
  non-zero. (No `--force` flag is provided in v3.)
- Otherwise runs the standard pipeline: `ensure_cluster → (build_images) →
  validate_helm → deploy_helm → validate_k8s → evaluate → summarize`.
- Writes `eval_report.json` into the same `generated/<run_id>/` folder so
  plan + deploy artifacts live side-by-side.
- Also keeps the existing `runs/<run_id>.json` artifact for parity.

### 4. Direct deploy with policy (no plan file)

```powershell
python main.py deploy --manifest examples/deploy.yaml --env dev --approve
```

This is the v3 equivalent of the legacy `--manifest --yes` flow:

- Skips writing an artifact bundle.
- Still enforces the env's approval requirement — staging/prod require
  `--approve` (or `--yes`).
- Still runs the full deploy pipeline.

### Policies

Policies live under `envs/<env>/policy.yaml`:

| Env       | latest tag | resource limits | readiness probe | require approval | forbid destroy |
|-----------|-----------:|----------------:|----------------:|-----------------:|---------------:|
| `dev`     | allowed    | optional        | optional        | no               | no             |
| `staging` | forbidden  | required        | required        | yes              | no             |
| `prod`    | forbidden  | required        | required        | yes              | yes            |

Implemented checks (all deterministic, no LLM):

- `namespace_isolation` — namespace not in policy `forbidden_namespaces`.
- `no_latest_tag::<app>` — image tag is not `latest`/`main`/`master`/`dev`/`edge`.
- `resource_limits::<app>` — generated values has `resources.limits`.
- `readiness_probe::<app>` — generated values has `probes.enabled` or
  `readinessProbe`.
- `service_port_declared::<app>` — app has a valid `service_port`.
- `build_or_image::<app>` — `build=true` or an explicit non-local image.
- `approval_required` — for envs that require approval, `--approve` was passed.

Status semantics:

- Any check with status `fail` blocks deploy.
- `warn` is reported but does not block.
- All `pass` → policy report status is `pass`.

### Risk scoring

Risk is scored deterministically before any LLM polish:

- `high` — any policy check failed.
- `medium` — multiple warnings, OR frontend depends on backend, OR mutable
  tag warning, OR multi-app deploy.
- `low` — single-app, all checks pass.

### Backwards compatibility

All v1/v2 commands continue to work unchanged:

- `python main.py "deploy nginx app"`
- `python main.py --manifest examples/deploy.yaml --yes`
- `python main.py --destroy`
- `python main.py --ingest`

`--yes` is still respected as approval for the legacy flow.

---

## deploy.yaml schema

```yaml
namespace: iac-copilot-apps    # optional (default "default" / K8S_NAMESPACE)

apps:
  - name: backend              # required: lowercase RFC-1123
    role: api                  # api | web | generic
    path: ./backend            # required: path to project, relative to this file
    container_port: 3000       # optional override of discovery
    service_port: 3000         # optional; defaults to container_port
    env:                       # optional; appended to discovered env
      - name: APP_NAME
        value: my-api
    build: true                # optional; default true. Set false for prebuilt images.
    dockerfile: Dockerfile     # optional explicit path inside the project

  - name: frontend
    role: web
    path: ./frontend
```

Discovery (per app, from highest to lowest priority):

1. Fields you set in `deploy.yaml`
2. `Dockerfile` `EXPOSE` directive
3. `.env.example` / `.env` (`PORT`, `SERVER_PORT`)
4. `package.json` dependencies (detects React vs Express/Fastify/Nest)
5. Defaults: 3000 (api), 80 (web)

If a project has no `Dockerfile`, the agent generates one from
`build/dockerfiles/<role>.Dockerfile` and writes it as
`.iac-copilot.Dockerfile` inside the project directory.

---

## Project layout

```
iac-agent-copilot/
  main.py                    # CLI entrypoint (legacy + `plan` / `deploy` subcommands)
  agent/                     # LangGraph orchestration
    graph.py                 #   build_graph + build_plan_graph + build_deploy_from_plan_graph
    state.py                 #   AgentState TypedDict (v3 fields included)
    nodes.py                 #   one function per pipeline stage
    discovery.py             #   detect role/port/env, finalize deploy_plan
    values_builder.py        #   env-aware Helm values rendering (v3)
    policy.py                #   deterministic policy checks (v3)
    risk.py                  #   risk scoring + risk_summary.md (v3)
    commands_preview.py      #   commands_preview.md generator (v3)
    artifacts.py             #   generated/<run_id>/ writer/loader (v3)
    prompts.py
  envs/                      # per-environment policy YAML (v3)
    dev/policy.yaml
    staging/policy.yaml
    prod/policy.yaml
  tools/                     # subprocess wrappers (CommandResult)
    shell.py
    terraform.py
    helm.py                  #   now supports values_files
    kubectl.py
    docker_tools.py          #   docker build + kind load + Dockerfile templates
  build/
    dockerfiles/             #   node-backend.Dockerfile, react-frontend.Dockerfile
  charts/sample-app/         # generic Helm chart (image, env, probes)
  infra/kind/                # Terraform for the local kind cluster
  evals/                     # multi-app eval report
  examples/                  # dummy Node + React stack + deploy.yaml
  rag/                       # local markdown RAG (FAISS or keyword)
  runs/                      # per-run JSON artifacts (+ .tmp/<run_id> values files)
  generated/                 # v3 plan artifact bundles (deployment_plan.json + values/)
```

---

## What's intentionally still simple

- Each app gets its own Helm release using the same generic chart — no
  umbrella chart. Two releases coexist on the same cluster.
- No Ingress yet. nginx `/api` proxy in the frontend image covers
  same-origin API calls without a controller.
- LLM is optional for intent parsing and summaries; the deterministic
  rule-based path is the default and always available.

---

## Troubleshooting

- `docker daemon not running` → start Docker Desktop.
- `cluster already exists` → `python main.py --destroy`.
- `<none>` endpoints → pods aren't Ready; check `kubectl describe pod ...`.
- ImagePullBackOff after build → image probably wasn't loaded into kind.
  Check `runs/<id>.json` for the `kind load` step. You can rerun with the
  cluster already provisioned to retry.
- Stack run prompts and you wanted unattended → pass `-y` / `--yes`.

---

## Next steps you can layer on

1. **HITL plan editor** — open `deployment_plan.json` in `$EDITOR` before
   confirm and re-validate.
2. **Ingress / ingress-nginx** — single `http://localhost` for the browser.
3. **Self-healing retry loops** — re-route on validate_helm failures with
   the stderr in context to an LLM-generated values fixer.
4. **Image cache by source hash** — skip docker build when nothing changed.
5. **`delete` action** → wire `helm uninstall` per app.
6. **Real OPA / Rego** — swap the deterministic policy checker in
   `agent/policy.py` for an external OPA bundle once the check set grows.
7. **GitHub / MCP integration** — sign off plans via PR comments or expose
   the plan/deploy graphs as MCP tools.
