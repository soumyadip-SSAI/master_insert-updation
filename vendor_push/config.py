"""DB settings from environment variables or a .env file.

Keys: DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD, DB_SCHEMA (default public).
If DB_SECRET_NAME is set, the password comes from AWS Secrets Manager instead
(AWS_REGION, default ap-south-1). Variables already set in the environment win
over the .env file.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    db_schema: str


def _secret_password(secret_name: str, region: str) -> str:
    import boto3  # only needed with Secrets Manager

    value = boto3.client("secretsmanager", region_name=region).get_secret_value(
        SecretId=secret_name)["SecretString"]
    try:
        return json.loads(value)["password"]     # RDS-managed secret: JSON
    except (json.JSONDecodeError, KeyError, TypeError):
        return value                             # plain-text secret


def load_config(env_file: Path) -> Config:
    if env_file.is_file():
        load_dotenv(env_file, override=False)

    missing = [k for k in ("DB_HOST", "DB_NAME", "DB_USER") if not os.getenv(k, "").strip()]
    if missing:
        raise SystemExit(f"Missing DB settings {missing}: fill them in {env_file} "
                         "(see .env.example) or pass --env-file.")

    secret = os.getenv("DB_SECRET_NAME", "").strip()
    password = (_secret_password(secret, os.getenv("AWS_REGION", "ap-south-1"))
                if secret else os.getenv("DB_PASSWORD", ""))

    return Config(
        db_host=os.environ["DB_HOST"].strip(),
        db_port=int(os.getenv("DB_PORT", "5432") or 5432),
        db_name=os.environ["DB_NAME"].strip(),
        db_user=os.environ["DB_USER"].strip(),
        db_password=password,
        db_schema=os.getenv("DB_SCHEMA", "public").strip() or "public",
    )
