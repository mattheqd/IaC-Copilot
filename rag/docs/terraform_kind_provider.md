# Terraform `tehcyx/kind` provider

We provision the local cluster declaratively so the agent can re-run Terraform
idempotently (no "did I already create it?" branching).

## Minimal usage

```hcl
terraform {
  required_version = ">= 1.5.0"
  required_providers {
    kind = {
      source  = "tehcyx/kind"
      version = "~> 0.9"
    }
  }
}

provider "kind" {}

resource "kind_cluster" "this" {
  name           = var.cluster_name
  wait_for_ready = true
}
```

## Outputs that matter
- `kind_cluster.this.kubeconfig`  - inline kubeconfig (string).
- `kind_cluster.this.endpoint`    - API server URL.
- `kind_cluster.this.name`        - cluster name (for setting kubectl context).

## Notes
- The provider just shells out to the `kind` binary, so `kind` must still be on
  PATH on the host running Terraform.
- `terraform destroy` cleanly removes the cluster (calls `kind delete cluster`).
- Use `wait_for_ready = true` so subsequent steps (helm install etc.) don't
  race the API server.
