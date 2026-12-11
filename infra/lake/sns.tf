# Pipeline alerts by email: `python -m src.cli monitor` publishes new alerts to this topic, and SNS emails
# alert_email. The subscription stays "pending confirmation" until the link in AWS's first email is clicked.
# Encrypted with the AWS-managed SNS key; only this account can publish (default topic policy), and the
# pipeline role may publish to this topic and nothing else.
resource "aws_sns_topic" "alerts" {
  name              = "fin-recon-alerts"
  display_name      = "fin-recon-ai"
  kms_master_key_id = "alias/aws/sns"
}

resource "aws_sns_topic_subscription" "alerts_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}
