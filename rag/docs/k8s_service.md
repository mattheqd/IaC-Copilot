# Kubernetes Service

A `Service` gives a stable virtual IP + DNS name for a set of Pods selected
by labels.

## Minimum manifest

```yaml
apiVersion: v1
kind: Service
metadata:
  name: nginx
spec:
  type: ClusterIP
  selector:
    app: nginx
  ports:
    - port: 80
      targetPort: 80
```

## Verifying with kubectl
- `kubectl get service nginx` -- check it exists and has a ClusterIP.
- `kubectl get endpoints nginx` -- the eval harness uses this. If the
  ADDRESSES column shows `<none>` the selector doesn't match any Ready pods.

## Service types
- `ClusterIP` (default): in-cluster only. Use `kubectl port-forward` locally.
- `NodePort`: exposes on every node's IP at a static port.
- `LoadBalancer`: cloud-provider only; on kind it stays `<pending>` unless you
  install MetalLB or `cloud-provider-kind`.
