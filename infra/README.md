# Infrastructure (Terraform)

The AWS side of the lake, all in code. Applied and verified: the smoke test below passes all 16 checks. AWS resources use the project's short name, `fin-recon` (bucket, role, Glue databases, Athena workgroup); renaming them would mean recreating the bucket and copying the lake, for no change in behavior. Two stacks:

| Stack | Creates | State |
|---|---|---|
| `bootstrap/` | S3 bucket for Terraform state (versioned, encrypted, private, HTTPS only) | local (it creates the remote state bucket) |
| `lake/` | data lake bucket, access-log bucket, Glue databases, Athena workgroup, pipeline IAM role, monthly budget alert | S3, with S3-native locking (`use_lockfile`, Terraform 1.10+, no DynamoDB) |

## What is in the lake stack

- **S3 lake bucket** `fin-recon-lake-<account>-<region>`: `bronze/` raw filings, `silver/` clean Parquet, `gold/` results, `athena-results/` query output. Versioned, SSE-S3 encrypted, all public access blocked, ACLs off, HTTPS-only bucket policy, server access logs to a separate log bucket (kept 90 days). Lifecycle: query results expire after 7 days, old object versions after 30, unfinished uploads after 7.
- **Glue databases** `fin_recon_silver` and `fin_recon_gold`. Tables are registered by the publish step (phase 6) from the schema of the Parquet it writes, so the catalog always matches the data rather than a second, hand-kept schema.
- **Athena workgroup** `fin-recon`: engine v3, results location, encryption and a per-query scan limit (1 GiB) enforced, so a client can't override them.
- **Pipeline role** `fin-recon-pipeline`, assumed from your own identity (no long-lived keys of its own). It can:
  - read, write and delete under `silver/`, `gold/` and `athena-results/`
  - read and add under `bronze/`, never delete raw filings
  - list only those prefixes, not the bucket root
  - create and update tables only in the two lake databases
  - run queries only in the `fin-recon` workgroup
- **Budget**: monthly cost budget ($5 by default), emails at 80% of actual and 100% of forecast spend.

Deliberate trade-offs, recorded as `checkov:skip` reasons next to each resource: SSE-S3 instead of a customer-managed KMS key (no cost, no key management), no cross-region replication (single-region project; the data can be rebuilt from SEC), no S3 event notifications (nothing consumes them yet).

## Prerequisites

- AWS CLI v2 signed in as an IAM user with admin rights (`aws sts get-caller-identity` works)
- Terraform 1.10 or later (`terraform -version`)
- Your account's region. Accounts made with AWS's new sign-up experience live in a *project* with one region, and AWS-managed service control policies refuse regional work (creating S3 buckets, Glue, Athena) anywhere else, including us-east-1; only global services such as IAM, STS and Budgets are reachable through us-east-1. To find the region, run a harmless read in each candidate and see which one is allowed:
  ```bash
  for r in us-east-2 us-west-1 us-west-2 ca-central-1 us-east-1; do
    aws glue get-databases --region "$r" --max-results 1 >/dev/null 2>&1 && echo "$r allowed" || echo "$r denied"
  done
  ```
  Set it as the CLI default too: `aws configure set region <region>`.

## Apply

```bash
# 1. State bucket (once)
cd infra/bootstrap
cp terraform.tfvars.example terraform.tfvars     # set region
terraform init
terraform apply

# 2. The lake
cd ../lake
terraform -chdir=../bootstrap output -raw backend_hcl > backend.hcl
terraform init -backend-config=backend.hcl
cp terraform.tfvars.example terraform.tfvars     # set region and alert_email
terraform plan -out=tfplan
terraform apply tfplan
```

Budget alerts go straight to that email address; there is no subscription to confirm. `terraform.tfvars` and `backend.hcl` hold account-specific values and are not committed; the `.example` files show their shape.

## Use the pipeline role

```bash
terraform -chdir=infra/lake output -raw aws_cli_profile >> ~/.aws/config
aws sts get-caller-identity --profile fin-recon-pipeline     # assumed-role/fin-recon-pipeline/...
./infra/smoke_test.sh
```

`smoke_test.sh` runs as the role and checks both sides of least privilege: what it must be able to do (write and read `silver/`, add to `bronze/`, read its Glue database, run `SELECT 1` in its workgroup with results under `athena-results/`) and what it must be refused (deleting raw filings, writing outside the layers, listing the bucket root, reading the bucket policy, creating a Glue database, querying in another workgroup). It exits non-zero if any check fails.

## Point the pipeline at the lake

Add to `.env` (it stays out of git):

```bash
LAKE_URI=s3://<terraform -chdir=infra/lake output -raw lake_bucket>
AWS_PROFILE=fin-recon-pipeline
```

For alert emails, also add `ALERT_SNS_TOPIC_ARN=<terraform -chdir=infra/lake output -raw alerts_topic_arn>`, and click the confirmation link in the email AWS sends to `alert_email` after the first apply (until then SNS holds the subscription as pending and delivers nothing). `python -m src.cli monitor --test-alert` sends a test email.

Then `python -m src.cli publish` and `python -m src.cli lake-quality` run as the pipeline role, with the permissions the smoke test checked. See "Publish to the lake" in the main README.

## CI

`.github/workflows/tests.yml` job `infra`: `terraform fmt -check`, `terraform validate` on both stacks (no backend, no credentials), checkov, and shellcheck on the smoke test. Nothing is planned or applied in CI.

## Tear down

```bash
cd infra/lake
terraform apply -var="allow_destroy=true"   # lets destroy empty the buckets
terraform destroy
```
The state bucket has `prevent_destroy`; remove that line in `bootstrap/main.tf` first if you really want it gone.
