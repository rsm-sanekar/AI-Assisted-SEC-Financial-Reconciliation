terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  # Local state on purpose: this stack creates the bucket that holds every other stack's state.
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "fin-recon-ai"
      Stack     = "bootstrap"
      ManagedBy = "terraform"
    }
  }
}
