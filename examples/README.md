# Examples: dummy stack

A minimal Node (Express) backend and a Vite/React frontend wired up so the
agent's stack mode can build and deploy them on the local kind cluster.

```
examples/
  backend/         Express API on port 3000 (GET /api/hello, /api/items, /health)
  frontend/        React UI in nginx; proxies /api -> backend Service in cluster
  deploy.yaml      Stack manifest the agent reads with --manifest
```

## Quick run

```powershell
python main.py --manifest examples/deploy.yaml --yes
```

The agent will:

1. Discover both apps (from `deploy.yaml`).
2. `docker build` each image and `kind load docker-image` them into the cluster.
3. `helm upgrade --install` each as its own release in the `iac-copilot-apps` namespace.
4. Run health checks (`rollout status`, `endpoints`) per app.
5. Save the structured run to `runs/<id>.json`.

## Try the deployed stack in your browser

After a successful run:

```powershell
kubectl -n iac-copilot-apps port-forward svc/frontend 8080:80
# open http://localhost:8080
```

The browser hits the frontend Service. nginx inside that pod proxies `/api/*`
to the backend Service over in-cluster DNS — **no Ingress required**.

## Local dev outside the cluster

```powershell
cd examples/backend && npm install && npm start            # http://localhost:3000
cd examples/frontend && npm install && npm run dev         # http://localhost:5173
```

Vite's dev server proxies `/api` to `http://localhost:3000`, so the UI behaves
the same way as it does in the cluster.
