resource "aws_athena_workgroup" "lake" {
  name          = "fin-recon"
  description   = "Queries on the fin-recon-ai lake"
  state         = "ENABLED"
  force_destroy = true # only query history and saved settings; results live in S3 and expire

  configuration {
    enforce_workgroup_configuration    = true # clients cannot override the results location, encryption or limit
    publish_cloudwatch_metrics_enabled = true
    bytes_scanned_cutoff_per_query     = var.athena_bytes_scanned_cutoff

    engine_version {
      selected_engine_version = "Athena engine version 3"
    }

    result_configuration {
      output_location = "s3://${aws_s3_bucket.lake.bucket}/${local.results_prefix}/"
      encryption_configuration {
        encryption_option = "SSE_S3"
      }
    }
  }
}
