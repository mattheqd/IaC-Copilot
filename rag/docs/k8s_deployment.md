# Kubernetes Deployment

A `Deployment` manages a ReplicaSet that manages Pods. Rolling updates and
rollbacks are handled for you.

## Minimum viable manifest

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: nginx
spec:
  replicas: 1
  selector:
    matchLabels:
      app: nginx
  template:
    metadata:
      labels:
        app: nginx
    spec:
      containers:
        - name: app
          image: nginx:1.27
          ports:
            - containerPort: 80
```

## Why our agent waits on rollout
Without `kubectl rollout status deployment/<name>` (or `helm --wait`) the
agent can't tell the difference between "deployment object exists" and
"pods are actually Ready". Always block on rollout before declaring success.

## Common failure modes
- `ImagePullBackOff`: tag does not exist, registry creds missing, or kind
  hasn't pre-loaded the image.
- `CrashLoopBackOff`: container exits immediately; check `kubectl logs`.
- `Pending` forever: insufficient CPU/memory, or a PVC that can't bind.
