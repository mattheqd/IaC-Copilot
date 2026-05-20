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

variable "cluster_name" {
  description = "Name of the local kind cluster."
  type        = string
  default     = "iac-copilot"
}

resource "kind_cluster" "this" {
  name           = var.cluster_name
  wait_for_ready = true
}
