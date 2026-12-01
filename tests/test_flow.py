import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

os.environ["AWS_ACCESS_KEY_ID"] = "testing"
os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
os.environ["AWS_DEFAULT_REGION"] = "ap-south-1"
os.environ["TABLE_NAME"] = "migrate"
os.environ["ADMIN_PASSWORD"] = "dev"
os.environ["TOOL_ACCOUNT_ID"] = "210987654321"

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

from app.service import dispatch  # noqa: E402


CHECK_ALL = (
    b"static_ip=yes&domain=yes&licences=yes&certificates=yes"
    b"&connections=yes&network=yes&backups=yes&window=yes"
)


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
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
        status, headers, _body = dispatch(
            "POST",
            "/login",
            {},
            b"password=dev",
            "http",
        )
        self.cookie = headers["set-cookie"].split(";", 1)[0]
        self.assertEqual(status, 303)

    def tearDown(self):
        self.mock.stop()

    def _auth(self):
        return {"cookie": self.cookie, "host": "127.0.0.1:8000"}

    def test_discover_plan_and_blocked_approve(self):
        status, headers, _body = dispatch(
            "POST",
            "/projects",
            self._auth(),
            b"company=Northwind&name=Shop&region=ap-south-1&account_id=123456789012",
            "http",
        )
        self.assertEqual(status, 303)
        project_id = headers["location"].rsplit("/", 1)[-1]
        page_status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertEqual(page_status, 200)
        self.assertIn("Waiting for a server", page)
        self.assertIn("Download the access template", page)
        access_status, access_headers, template = dispatch(
            "GET", f"/projects/{project_id}/access", self._auth(), b"", "http"
        )
        self.assertEqual(access_status, 200)
        self.assertIn(f"migrate-access-{project_id}.yaml", access_headers["content-disposition"])
        self.assertIn(f'Default: "{project_id}"', template)
        self.assertIn('Default: "210987654321"', template)
        self.assertNotIn("123456789012", template)
        self.assertIn("ec2:*", template)
        self.assertIn("mgn:*", template)
        self.assertIn("iam:PassRole", template)
        self.assertNotIn("aws:RequestedRegion", template)
        self.assertIn("ap-south-1", template)
        self.assertIn("sts:ExternalId", template)
        self.assertIn("RoleArn", template)
        token = page.split("--token ", 1)[1].split("<", 1)[0].strip()
        check = {
            "hostname": "app-1",
            "cpu": 2,
            "ram_mb": 4096,
            "disk_gb": 40,
            "cpu_percent": 10,
            "ports": [443],
            "os_name": "Linux",
        }
        status, _headers, body = dispatch(
            "POST",
            "/api/agents/checkin",
            {"x-agent-token": token},
            json.dumps(check).encode(),
            "http",
        )
        self.assertEqual(status, 200, body)
        status, _headers, _body = dispatch("POST", f"/projects/{project_id}/plan", self._auth(), b"", "http")
        self.assertEqual(status, 303)
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("The plan", page)
        self.assertIn("t3.medium", page)
        self.assertIn("Save the role above", page)
        self.assertNotIn("I have agreed to switch", page)
        self.assertIn("Discovery started today", page)
        self.assertIn("Write the infrastructure report", page)
        with patch("app.service.gemini.troubleshoot", return_value="Check that the role trusts this tool."):
            dispatch("POST", f"/projects/{project_id}/checklist", self._auth(), CHECK_ALL, "http")
            dispatch("POST", f"/projects/{project_id}/approve", self._auth(), b"", "http")
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("Save the client", page)
        self.assertIn("Check that the role trusts this tool.", page)

    def test_rich_checkin_maps_dependencies_and_keeps_them(self):
        _status, headers, _body = dispatch(
            "POST",
            "/projects",
            self._auth(),
            b"company=Northwind&name=Shop&region=ap-south-1&account_id=123456789012",
            "http",
        )
        project_id = headers["location"].rsplit("/", 1)[-1]
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        token = page.split("--token ", 1)[1].split("<", 1)[0].strip()
        app = {
            "hostname": "app-01",
            "cpu": 2,
            "ram_mb": 4096,
            "disk_gb": 40,
            "cpu_percent": 11,
            "ports": [443],
            "os_name": "Linux",
            "kernel": "6.8.0-1007",
            "arch": "x86_64",
            "boot_mode": "UEFI",
            "local_ips": ["10.0.0.5"],
            "disk_used_gb": 20,
            "root_free_gb": 1.4,
            "connections": [{"remote_ip": "10.0.0.8", "remote_port": 5432, "local_port": 40000}],
            "services": ["nginx"],
            "readiness_warnings": ["Low root disk space (< 2 GB free) for AWS Replication Agent"],
        }
        database = {
            "hostname": "db-01",
            "cpu": 2,
            "ram_mb": 2048,
            "disk_gb": 20,
            "cpu_percent": 4,
            "ports": [5432],
            "os_name": "Linux",
            "kernel": "6.8.0-1007",
            "boot_mode": "BIOS",
            "local_ips": ["10.0.0.8"],
            "disk_used_gb": 8,
            "root_free_gb": 30,
            "services": ["postgres"],
            "connections": [],
            "readiness_warnings": [],
        }
        for payload in (app, database):
            status, _headers, body = dispatch(
                "POST",
                "/api/agents/checkin",
                {"x-agent-token": token},
                json.dumps(payload).encode(),
                "http",
            )
            self.assertEqual(status, 200, body)
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("nginx", page)
        self.assertIn("postgres", page)
        self.assertIn("UEFI", page)
        self.assertIn("Low root disk space", page)
        self.assertIn("Ready", page)
        slim = {"hostname": "app-01", "cpu": 2, "ram_mb": 4096, "disk_gb": 40, "cpu_percent": 3, "ports": [443]}
        status, _headers, body = dispatch(
            "POST", "/api/agents/checkin", {"x-agent-token": token}, json.dumps(slim).encode(), "http"
        )
        self.assertEqual(status, 200, body)
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("nginx", page)
        self.assertIn("UEFI", page)
        dispatch("POST", f"/projects/{project_id}/plan", self._auth(), b"", "http")
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("Move Group 1", page)
        self.assertIn("app-01 → db-01 :5432", page)
        self.assertIn("Estimated monthly AWS spend", page)
        self.assertIn("Low root disk space", page)
        self.assertIn("$33.40", page)

    def test_infrastructure_report_is_shown_and_cleared_when_the_plan_is_rebuilt(self):
        _status, headers, _body = dispatch(
            "POST",
            "/projects",
            self._auth(),
            b"company=Northwind&name=Shop&region=us-east-1&account_id=123456789012",
            "http",
        )
        project_id = headers["location"].rsplit("/", 1)[-1]
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        token = page.split("--token ", 1)[1].split("<", 1)[0].strip()
        check = {
            "hostname": "ubuntu",
            "cpu": 2,
            "ram_mb": 2048,
            "disk_gb": 24,
            "cpu_percent": 5,
            "ports": [22, 53, 6010, 8080],
            "os_name": "Linux",
            "connections": [{"remote_ip": "10.0.2.2", "remote_port": 65441}],
        }
        dispatch("POST", "/api/agents/checkin", {"x-agent-token": token}, json.dumps(check).encode(), "http")
        dispatch("POST", f"/projects/{project_id}/plan", self._auth(), b"", "http")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROQ_API_KEY", None)
            status, _headers, _page = dispatch("POST", f"/projects/{project_id}/report", self._auth(), b"", "http")
        self.assertEqual(status, 303)
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("The infrastructure report needs the AI key on this server.", page)
        written = {
            "placement": "existing",
            "headline": "Use the network the client already has.",
            "network": "Place ubuntu in the existing private subnet.",
            "addressing": "Leave 10.40.0.0/16 unused until someone confirms it is free.",
            "firewall": "Open 53, 6010, and 8080 only to the office.",
            "connections": [{"from": "ubuntu", "to": "10.0.2.2:65441", "decision": "Keep it reachable from AWS."}],
            "before_create": ["Confirm the office range does not overlap the VPC."],
        }
        with patch("app.service.gemini.recommend_infrastructure", return_value=written):
            dispatch("POST", f"/projects/{project_id}/report", self._auth(), b"", "http")
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("existing VPC.", page)
        self.assertIn("Use the network the client already has.", page)
        self.assertIn("10.0.2.2:65441", page)
        self.assertIn("Keep it reachable from AWS.", page)
        self.assertIn("Write it again", page)
        dispatch("POST", f"/projects/{project_id}/plan", self._auth(), b"", "http")
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertNotIn("Use the network the client already has.", page)
        self.assertIn("Write the infrastructure report", page)

    def test_guide_answers_beside_the_migration(self):
        _status, headers, _body = dispatch(
            "POST",
            "/projects",
            self._auth(),
            b"company=Northwind&name=Shop&region=us-east-1&account_id=123456789012",
            "http",
        )
        project_id = headers["location"].rsplit("/", 1)[-1]
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("This migration only. Nothing here changes AWS.", page)
        self.assertIn("Resize the guide", page)
        self.assertIn("Show guide", page)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROQ_API_KEY", None)
            status, headers, _body = dispatch(
                "POST",
                f"/projects/{project_id}/chat",
                self._auth(),
                b"message=What+should+I+do+next%3F",
                "http",
            )
        self.assertEqual(status, 303)
        self.assertTrue(headers["location"].endswith("#guide"))
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("The guide is not available on this server.", page)
        self.assertNotIn("What should I do next?", page)
        with patch("app.service.gemini.guide", return_value={"text": "Run the reporter on each server, then build the plan."}):
            dispatch(
                "POST",
                f"/projects/{project_id}/chat",
                self._auth(),
                b"message=What+should+I+do+next%3F",
                "http",
            )
        _status, _headers, page = dispatch("GET", f"/projects/{project_id}", self._auth(), b"", "http")
        self.assertIn("What should I do next?", page)
        self.assertIn("Run the reporter on each server, then build the plan.", page)
        self.assertNotIn("The guide is not available on this server.", page)


if __name__ == "__main__":
    unittest.main()
