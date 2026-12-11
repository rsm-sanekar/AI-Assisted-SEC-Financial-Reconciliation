variable "region" {
  description = <<-EOT
    AWS region for this stack. No default on purpose: accounts made with AWS's new sign-up experience
    (projects) can only create regional resources such as S3 buckets, Glue and Athena in the project's
    own region, which is often not us-east-1.
  EOT
  type        = string

  validation {
    condition     = can(regex("^[a-z]{2}(-gov)?-[a-z]+-[0-9]$", var.region))
    error_message = "region must be an AWS region code such as us-east-2."
  }
}

variable "alert_email" {
  description = "Email address for budget and pipeline alerts. Set it in terraform.tfvars (not committed)."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be an email address."
  }
}

variable "monthly_budget_usd" {
  description = "Monthly cost budget; alerts at 80% of actual spend and 100% of forecast spend."
  type        = number
  default     = 5
}

variable "athena_bytes_scanned_cutoff" {
  description = "Per-query scan limit for the Athena workgroup, in bytes. A query that would scan more is cancelled."
  type        = number
  default     = 1073741824 # 1 GiB; this project's data is a few MB

  validation {
    condition     = var.athena_bytes_scanned_cutoff >= 10485760
    error_message = "Athena's minimum per-query cutoff is 10 MB (10485760 bytes)."
  }
}

variable "athena_results_retention_days" {
  description = "Days to keep Athena query results before they are deleted."
  type        = number
  default     = 7
}

variable "pipeline_principal_arns" {
  description = <<-EOT
    IAM users or roles allowed to assume the pipeline role. Empty means the identity running Terraform
    (an IAM user ARN). If you run Terraform through an SSO or assumed-role session, list the role ARN here.
  EOT
  type        = list(string)
  default     = []
}

variable "allow_destroy" {
  description = "Allow terraform destroy to delete a non-empty lake bucket. Keep false except when tearing everything down."
  type        = bool
  default     = false
}
