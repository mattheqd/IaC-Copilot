# Common failures and how to read them

A cheat sheet for the eval and summarize nodes.

## Terraform
- `Error: provider not found` -> run `terraform init`. The agent always does
  this, but if you nuked `.terraform/` between runs, the lock file may also be
  out of date.
- `Error: cluster already exists` -> the previous run's state file is missing
  but the kind cluster is still there. Either `kind delete cluster --name X`
  or `terraform import kind_cluster.this X`.
- `Error: Docker daemon` -> start Docker Desktop.

## Helm
- `error: INSTALLATION FAILED: cannot re-use a name that is still in use`
  - means a release already exists. `helm upgrade --install` is supposed to
    handle this; double-check the release name matches.
- `Error: template: ... executing` -> a Go-template variable is missing or
  misspelled. `helm template` (which the agent runs in the validate step)
  catches these before hitting the cluster.

## Kubernetes
- `ImagePullBackOff`: agent reports rollout failure. Inspect with
  `kubectl describe pod <pod>` -> Events section.
- `<none>` endpoints: Service selector doesn't match any Ready pods.
- `connection refused` from `kubectl`: kubeconfig context is wrong; run
  `kubectl config use-context kind-<cluster-name>`.

## Agent-specific
- All commands log stdout/stderr/return-code/duration to `runs/<id>.json`.
  Start there before re-running anything.
- The eval report at the end of every run is the authoritative pass/fail
  list. A green report with a real deployment is the definition of success.
