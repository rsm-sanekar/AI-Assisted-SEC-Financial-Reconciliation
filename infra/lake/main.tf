data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  # Bucket names are global: account id and region keep this one unique and recognisable.
  lake_bucket = "fin-recon-lake-${local.account_id}-${var.region}"

  # Layers of the lake. The pipeline may write only under these prefixes.
  layers         = ["bronze", "silver", "gold"]
  results_prefix = "athena-results"

  glue_databases = {
    silver = "fin_recon_silver" # cleaned, typed tables: filings, xbrl facts, history, extracted facts
    gold   = "fin_recon_gold"   # results: reconciliation, identity checks, investigations, run log
  }

  pipeline_principals = length(var.pipeline_principal_arns) > 0 ? var.pipeline_principal_arns : [data.aws_caller_identity.current.arn]
}
