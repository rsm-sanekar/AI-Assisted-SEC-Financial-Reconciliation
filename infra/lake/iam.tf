# The role the pipeline runs as (locally and from Airflow). People assume it with their own credentials, so
# there are no long-lived keys for it: an AWS CLI profile with role_arn + source_profile is enough.

data "aws_iam_policy_document" "pipeline_trust" {
  statement {
    sid     = "AssumeFromAllowedPrincipals"
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "AWS"
      identifiers = local.pipeline_principals
    }
  }
}

resource "aws_iam_role" "pipeline" {
  name                 = "fin-recon-pipeline"
  description          = "fin-recon-ai pipeline: read and write the lake, register tables, run Athena queries"
  assume_role_policy   = data.aws_iam_policy_document.pipeline_trust.json
  max_session_duration = 3600
}

locals {
  bucket_arn     = aws_s3_bucket.lake.arn
  writable       = ["silver", "gold", local.results_prefix] # read, write and delete
  catalog_arn    = "arn:${data.aws_partition.current.partition}:glue:${var.region}:${local.account_id}:catalog"
  database_arns  = [for db in values(local.glue_databases) : "arn:${data.aws_partition.current.partition}:glue:${var.region}:${local.account_id}:database/${db}"]
  table_arns     = [for db in values(local.glue_databases) : "arn:${data.aws_partition.current.partition}:glue:${var.region}:${local.account_id}:table/${db}/*"]
  default_db_arn = "arn:${data.aws_partition.current.partition}:glue:${var.region}:${local.account_id}:database/default"
}

data "aws_iam_policy_document" "pipeline" {
  statement {
    sid       = "LocateBucket"
    actions   = ["s3:GetBucketLocation", "s3:ListBucketMultipartUploads"]
    resources = [local.bucket_arn]
  }

  statement {
    sid       = "ListLakePrefixesOnly"
    actions   = ["s3:ListBucket"]
    resources = [local.bucket_arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = flatten([for p in concat(local.layers, [local.results_prefix]) : [p, "${p}/*"]])
    }
  }

  statement {
    sid       = "ReadWriteDeleteSilverGoldAndResults"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
    resources = [for p in local.writable : "${local.bucket_arn}/${p}/*"]
  }

  statement {
    # Raw filings are the source of truth: the pipeline adds them but never deletes them
    # (versioning keeps the earlier copy if one is ever written again).
    sid       = "ReadAndAddBronze"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
    resources = ["${local.bucket_arn}/bronze/*"]
  }

  statement {
    sid = "CatalogTablesInLakeDatabases"
    actions = [
      "glue:GetDatabase", "glue:GetDatabases",
      "glue:GetTable", "glue:GetTables", "glue:CreateTable", "glue:UpdateTable", "glue:DeleteTable",
      "glue:GetPartition", "glue:GetPartitions", "glue:BatchGetPartition",
      "glue:CreatePartition", "glue:BatchCreatePartition", "glue:UpdatePartition",
      "glue:DeletePartition", "glue:BatchDeletePartition",
    ]
    resources = concat([local.catalog_arn], local.database_arns, local.table_arns)
  }

  statement {
    # Athena looks up the default database when a query names none; read-only.
    sid       = "ReadDefaultDatabase"
    actions   = ["glue:GetDatabase"]
    resources = [local.catalog_arn, local.default_db_arn]
  }

  statement {
    sid = "QueryInThisWorkgroupOnly"
    actions = [
      "athena:StartQueryExecution", "athena:StopQueryExecution", "athena:GetQueryExecution",
      "athena:GetQueryResults", "athena:GetQueryRuntimeStatistics", "athena:BatchGetQueryExecution",
      "athena:ListQueryExecutions", "athena:GetWorkGroup",
    ]
    resources = [aws_athena_workgroup.lake.arn]
  }

  statement {
    sid       = "PublishAlerts"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
  }
}

resource "aws_iam_role_policy" "pipeline" {
  name   = "fin-recon-pipeline-lake-access"
  role   = aws_iam_role.pipeline.id
  policy = data.aws_iam_policy_document.pipeline.json
}
