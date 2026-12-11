"""AWS session for the lake. Credentials and region come from the standard AWS settings: AWS_PROFILE (for example
fin-recon-pipeline, which assumes the pipeline role) and that profile's region, or AWS_REGION. No keys in code."""
from __future__ import annotations

from src.config import AWS_REGION


def session():
    try:
        import boto3
    except ImportError as e:  # pragma: no cover
        raise RuntimeError("publishing to S3 needs boto3: pip install -r requirements.txt") from e
    s = boto3.Session(region_name=AWS_REGION) if AWS_REGION else boto3.Session()
    if not s.region_name:
        raise RuntimeError("No AWS region. Set AWS_REGION, or use a profile with a region (AWS_PROFILE=fin-recon-pipeline).")
    return s
