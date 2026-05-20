output "cluster_name" {
  description = "Name of the provisioned kind cluster."
  value       = kind_cluster.this.name
}

output "kubeconfig_context" {
  description = "kubectl context written to ~/.kube/config by kind."
  value       = "kind-${kind_cluster.this.name}"
}

output "endpoint" {
  description = "Kubernetes API server endpoint."
  value       = kind_cluster.this.endpoint
}
