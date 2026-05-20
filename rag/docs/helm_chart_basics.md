# Helm chart basics

A Helm chart is a directory with this shape:

```
mychart/
  Chart.yaml      # name, version, appVersion
  values.yaml     # default values, overridable on the CLI with --set / -f
  templates/      # Go-templated YAML that becomes Kubernetes manifests
    deployment.yaml
    service.yaml
```

## Useful commands
- `helm lint ./chart`            -- structural / template linter, fast.
- `helm template release ./chart`-- render to stdout, no cluster needed.
- `helm upgrade --install r ./c` -- idempotent deploy (creates or updates).
- `helm uninstall r`             -- remove a release.

## Conventions used by this PoC
- Release name == sanitized app name from the user intent.
- `image.repository` and `image.tag` are top-level values so the agent can
  override them with `--set image.repository=nginx --set image.tag=1.27`.
- Service is ClusterIP by default. For local kind clusters that's fine, you
  can `kubectl port-forward` to access the app.
