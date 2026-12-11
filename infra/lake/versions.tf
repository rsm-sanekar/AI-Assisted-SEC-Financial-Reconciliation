terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # Remote state in the bucket the bootstrap stack creates. Bucket and region are account-specific, so
  # they come from backend.hcl at init (see backend.hcl.example):  terraform init -backend-config=backend.hcl
  backend "s3" {
    key          = "fin-recon/lake.tfstate"
    encrypt      = true
    use_lockfile = true # S3-native state locking (Terraform 1.10+): no DynamoDB table
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "fin-recon-ai"
      Stack     = "lake"
      ManagedBy = "terraform"
    }
  }
}
