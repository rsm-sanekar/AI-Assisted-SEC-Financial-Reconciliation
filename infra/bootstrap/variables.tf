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
