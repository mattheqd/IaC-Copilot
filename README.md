# IaC Copilot (PoC)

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

```
python main.py "<intent>"           # image or stack via NL
python main.py --manifest FILE      # stack via deploy.yaml
python main.py --yes                # auto-approve the deploy plan
python main.py --no-build           # skip docker build + kind load
python main.py --ingest             # rebuild FAISS RAG index
python main.py --destroy            # terraform destroy the kind cluster
python main.py --no-cluster ...     # skip terraform binary check
```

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
  main.py                    # CLI entrypoint
  agent/                     # LangGraph orchestration
    graph.py                 #   wires nodes (conditional on deploy_mode)
    state.py                 #   AgentState TypedDict
    nodes.py                 #   one function per pipeline stage
    discovery.py             #   detect role/port/env, finalize deploy_plan
    prompts.py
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

1. **HITL plan editor** — open the deploy plan in `$EDITOR` before confirm.
2. **Ingress / ingress-nginx** — single `http://localhost` for the browser.
3. **Self-healing retry loops** — re-route on validate_helm failures with
   the stderr in context to an LLM-generated values fixer.
4. **Image cache by source hash** — skip docker build when nothing changed.
5. **`delete` action** → wire `helm uninstall` per app.
