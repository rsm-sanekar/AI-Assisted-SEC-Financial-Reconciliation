output "lake_bucket" {
  description = "S3 bucket of the lake."
  value       = aws_s3_bucket.lake.bucket
}

output "logs_bucket" {
  description = "S3 bucket receiving the lake's server access logs."
  value       = aws_s3_bucket.logs.bucket
}

output "athena_workgroup" {
  description = "Athena workgroup for lake queries."
  value       = aws_athena_workgroup.lake.name
}

output "glue_databases" {
  description = "Glue databases by layer."
  value       = { for k, db in aws_glue_catalog_database.layer : k => db.name }
}

output "alerts_topic_arn" {
  description = "SNS topic for pipeline alerts; set ALERT_SNS_TOPIC_ARN to this in .env."
  value       = aws_sns_topic.alerts.arn
}

output "pipeline_role_arn" {
  description = "Role the pipeline assumes."
  value       = aws_iam_role.pipeline.arn
}

output "aws_cli_profile" {
  description = "Add to ~/.aws/config to act as the pipeline role (uses your default credentials to assume it)."
  value       = <<-EOT
    [profile fin-recon-pipeline]
    role_arn = ${aws_iam_role.pipeline.arn}
    source_profile = default
    region = ${var.region}
  EOT
}
