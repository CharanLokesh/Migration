"""Run the console on this computer, with DynamoDB simulated in memory."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

env_file = ROOT / ".env"
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())

def _remember_tool_account() -> None:
    current = os.environ.get("TOOL_ACCOUNT_ID", "").strip()
    if len(current) == 12 and current.isdigit() and current != "123456789012":
        return
    try:
        import boto3
        from botocore.config import Config

        account = boto3.client(
            "sts",
            config=Config(connect_timeout=3, read_timeout=3, retries={"max_attempts": 1}),
        ).get_caller_identity()["Account"]
    except Exception:
        return
    if len(account) == 12 and account.isdigit() and account != "123456789012":
        os.environ["TOOL_ACCOUNT_ID"] = account


_remember_tool_account()

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-south-1")
os.environ.setdefault("TABLE_NAME", "migrate")
os.environ.setdefault("ADMIN_PASSWORD", "dev")

from moto import mock_aws  # noqa: E402

MOCK = mock_aws()
MOCK.start()

import boto3  # noqa: E402

boto3.client("dynamodb", region_name="ap-south-1").create_table(
    TableName="migrate",
    AttributeDefinitions=[
        {"AttributeName": "pk", "AttributeType": "S"},
        {"AttributeName": "sk", "AttributeType": "S"},
    ],
    KeySchema=[
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ],
    BillingMode="PAY_PER_REQUEST",
)

from wsgiref.simple_server import make_server  # noqa: E402

from app.handler import wsgi  # noqa: E402

if __name__ == "__main__":
    print("Migrate is at http://127.0.0.1:8765  password: dev", flush=True)
    make_server("127.0.0.1", 8765, wsgi).serve_forever()
