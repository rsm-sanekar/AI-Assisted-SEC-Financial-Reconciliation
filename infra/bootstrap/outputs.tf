output "state_bucket" {
  description = "State bucket for the lake stack (backend.hcl: bucket)."
  value       = aws_s3_bucket.state.bucket
}

output "region" {
  description = "Region of the state bucket (backend.hcl: region)."
  value       = var.region
}

output "backend_hcl" {
  description = "Contents for infra/lake/backend.hcl."
  value       = <<-EOT
    bucket = "${aws_s3_bucket.state.bucket}"
    region = "${var.region}"
  EOT
}
