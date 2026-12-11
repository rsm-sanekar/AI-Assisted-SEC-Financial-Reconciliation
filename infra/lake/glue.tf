# Glue Data Catalog databases. Tables are registered by the publish step (phase 6) from the schema of the
# Parquet files it writes, so the catalog always matches the data instead of a second, hand-kept schema here.

resource "aws_glue_catalog_database" "layer" {
  for_each = local.glue_databases

  name         = each.value
  description  = "fin-recon-ai ${each.key} layer"
  location_uri = "s3://${aws_s3_bucket.lake.bucket}/${each.key}/"
}
