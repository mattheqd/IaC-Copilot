# kind (Kubernetes IN Docker)

`kind` runs Kubernetes clusters as Docker containers. It's the simplest way to
get a real Kubernetes API server on your laptop for testing IaC pipelines.

## Prerequisites
- Docker Desktop (or any Docker daemon) running and reachable.
- `kind` binary on PATH (`kind version` should work).
- `kubectl` binary on PATH.

## Common commands
```bash
kind create cluster --name iac-copilot
kind get clusters
kubectl cluster-info --context kind-iac-copilot
kind delete cluster --name iac-copilot
```

Once a cluster is created `kind` automatically writes a kubeconfig context
named `kind-<cluster-name>` into `~/.kube/config`.

## Things that go wrong
- Docker daemon not running -> `failed to list nodes`.
- Existing cluster with the same name -> `kind create` errors out. Use
  `kind get clusters` first or call `kind delete cluster --name ...` to reset.
- Slow nodes on Windows/macOS: bump Docker's CPU / memory allocation.
