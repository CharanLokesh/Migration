import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent.discover import (  # noqa: E402
    LOW_DISK,
    MAC_WARNING,
    PYTHON_WARNING,
    TMP_WARNING,
    detect_services,
    parse_netstat,
    parse_proc_net_tcp,
    parse_ss,
    readiness_warnings,
)
from app.gemini import guide, recommend_infrastructure, troubleshoot  # noqa: E402
from app.aws_ops import replication_commands, servers_for_replication  # noqa: E402
from app.pages import access_template, project_page  # noqa: E402
from app.planner import build_plan, monthly_compute_usd  # noqa: E402


SERVERS = [
    {
        "hostname": "app-1",
        "os_name": "Linux",
        "cpu": 2,
        "ram_mb": 4096,
        "disk_gb": 40,
        "cpu_peak": 12,
        "samples": 2,
        "ports": [22, 443],
    }
]


def _copy_view(commands: list[dict], servers: list[dict] | None = None) -> dict:
    return {
        "project": {
            "pk": "e840f8e5f34a",
            "company": "Lokesh",
            "name": "Wave1",
            "account_id": "263953132122",
            "region": "us-east-1",
            "stage": "replicating",
        },
        "servers": servers
        or [
            {
                "hostname": "josh",
                "cpu": 8,
                "ram_mb": 16194,
                "disk_gb": 475,
                "os_name": "Windows-11-10.0.26200-SP0",
            }
        ],
        "events": [],
        "plan": None,
        "network": {"vpc_id": "vpc-049382661e831b5dd", "subnet_id": "subnet-00376bb163b65e95c"},
        "replication_commands": commands,
    }


class PlanTests(unittest.TestCase):
    def test_sizes_from_the_installed_machine(self):
        plan = build_plan("Northwind", "ap-south-1", SERVERS, 1.5)
        self.assertEqual(plan["servers"][0]["instance_type"], "t3.medium")
        self.assertEqual(plan["servers"][0]["disk_gb"], 40)
        self.assertEqual(plan["app_ports"], [443])
        self.assertEqual(plan["admin_ports"], [22])
        self.assertEqual(plan["network"]["cidr"], "10.40.0.0/16")
        self.assertIn("installed hardware", plan["sizing_note"])

    def test_picks_a_larger_type_for_more_memory(self):
        large = [{**SERVERS[0], "ram_mb": 16384, "cpu": 4}]
        plan = build_plan("Northwind", "ap-south-1", large, 20)
        self.assertEqual(plan["servers"][0]["instance_type"], "t3.xlarge")
        self.assertIn("busiest reading", plan["sizing_note"])

    def test_refuses_an_empty_list(self):
        with self.assertRaises(ValueError):
            build_plan("Northwind", "ap-south-1", [], 1)

    def test_peak_does_not_change_the_instance_type(self):
        hot = [{**SERVERS[0], "cpu_peak": 99}]
        plan = build_plan("Northwind", "ap-south-1", hot, 20)
        self.assertEqual(plan["servers"][0]["instance_type"], "t3.medium")

    def test_old_checkin_still_plans_a_single_group(self):
        plan = build_plan("Northwind", "ap-south-1", SERVERS, 1.5)
        self.assertEqual(plan["move_groups"][0]["servers"], ["app-1"])
        self.assertEqual(plan["move_groups"][0]["links"], [])
        self.assertEqual(plan["dependencies"], [])
        self.assertEqual(plan["blockers"], [])
        compute = monthly_compute_usd("t3.medium", "ap-south-1")
        self.assertEqual(plan["cost_estimate"]["servers"][0]["monthly_compute_usd"], compute)
        self.assertEqual(plan["cost_estimate"]["servers"][0]["monthly_storage_usd"], 3.2)
        self.assertEqual(plan["cost_estimate"]["servers"][0]["monthly_total_usd"], round(compute + 3.2, 2))
        self.assertEqual(plan["cost_estimate"]["total_monthly_usd"], round(compute + 3.2, 2))
        self.assertIn("2,160 hours", plan["cost_estimate"]["note"])
        self.assertEqual(compute, 33.4)

    def test_clusters_servers_that_talk_to_each_other(self):
        web = {
            "hostname": "app-01",
            "cpu": 2,
            "ram_mb": 4096,
            "disk_gb": 40,
            "ports": [443],
            "local_ips": ["10.0.0.5"],
            "connections": [{"remote_ip": "10.0.0.8", "remote_port": 5432, "local_port": 40000}],
            "readiness_warnings": [LOW_DISK],
        }
        database = {
            "hostname": "db-01",
            "cpu": 2,
            "ram_mb": 2048,
            "disk_gb": 20,
            "ports": [5432],
            "local_ips": ["10.0.0.8"],
            "connections": [],
        }
        alone = {
            "hostname": "batch-01",
            "cpu": 2,
            "ram_mb": 2048,
            "disk_gb": 20,
            "ports": [],
            "local_ips": ["10.0.0.9"],
            "connections": [{"remote_ip": "8.8.8.8", "remote_port": 443, "local_port": 40001}],
        }
        plan = build_plan("Northwind", "ap-south-1", [web, database, alone], 2)
        self.assertEqual(len(plan["move_groups"]), 2)
        self.assertEqual(plan["move_groups"][0]["servers"], ["app-01", "db-01"])
        self.assertEqual(plan["move_groups"][0]["links"], ["app-01 → db-01 :5432"])
        self.assertEqual(plan["move_groups"][1]["servers"], ["batch-01"])
        self.assertEqual(plan["move_groups"][1]["links"], [])
        self.assertEqual(plan["blockers"], [{"hostname": "app-01", "warnings": [LOW_DISK]}])
        self.assertEqual(plan["servers"][1]["instance_type"], "t3.small")

    def test_discovery_payload_parsers(self):
        proc = (
            "  sl local_address rem_address st\n"
            "   0: 0500000A:9C40 0800000A:1538 01\n"
            "   1: 0500000A:9C41 0100007F:1538 01\n"
            "   2: 0500000A:01BB 00000000:0000 0A\n"
        )
        self.assertEqual(
            parse_proc_net_tcp(proc),
            [{"remote_ip": "10.0.0.8", "remote_port": 5432, "local_port": 40000}],
        )
        ss = (
            "Netid State Recv-Q Send-Q Local Address:Port Peer Address:Port\n"
            "tcp ESTAB 0 0 10.0.0.5:40000 10.0.0.8:5432\n"
            "tcp ESTAB 0 0 10.0.0.5:40001 127.0.0.1:5432\n"
            "udp ESTAB 0 0 10.0.0.5:1 10.0.0.8:53\n"
        )
        self.assertEqual(parse_ss(ss)[0]["remote_port"], 5432)
        netstat = (
            "  TCP    10.0.0.5:40000    10.0.0.8:5432    ESTABLISHED     100\n"
            "  TCP    10.0.0.5:40001    127.0.0.1:80     ESTABLISHED     100\n"
            "  TCP    0.0.0.0:443       0.0.0.0:0        LISTENING       4\n"
        )
        parsed = parse_netstat(netstat)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["remote_ip"], "10.0.0.8")
        self.assertEqual(detect_services(["nginx", "postgres: checkpointer"], [443, 5432]), ["nginx", "postgres"])
        self.assertEqual(detect_services(["sqlservr.exe"], []), ["mssql"])
        self.assertEqual(detect_services([], [3306]), ["mysql"])
        self.assertEqual(
            readiness_warnings(1.5, linux=True, tmp_ready=False, python3=False),
            [LOW_DISK, TMP_WARNING, PYTHON_WARNING],
        )
        self.assertEqual(readiness_warnings(8, linux=False, tmp_ready=False, python3=False), [])
        self.assertEqual(
            readiness_warnings(8, linux=False, tmp_ready=True, python3=True, mac=True),
            [MAC_WARNING],
        )

    def test_windows_server_gets_the_windows_installer(self):
        commands = replication_commands(
            "us-east-1",
            [{"hostname": "josh", "os_name": "Windows-11-10.0.26200-SP0"}],
        )
        self.assertEqual(len(commands), 1)
        self.assertIn("josh runs Windows", commands[0]["label"])
        self.assertIn("AwsReplicationWindowsInstaller.exe", commands[0]["command"])
        self.assertNotIn("wget", commands[0]["command"])
        html = project_page(_copy_view(commands))
        self.assertIn("AwsReplicationWindowsInstaller.exe", html)
        self.assertNotIn("wget -O", html)

    def test_ubuntu_uses_the_linux_installer(self):
        commands = replication_commands(
            "us-east-1",
            [{"hostname": "migrate-test", "os_name": "Linux-6.8.0-41-generic-x86_64-with-glibc2.35"}],
        )
        self.assertEqual(len(commands), 1)
        self.assertIn("migrate-test runs Linux", commands[0]["label"])
        self.assertIn("/latest/linux/aws-replication-installer-init", commands[0]["command"])
        self.assertIn("--region us-east-1", commands[0]["command"])
        self.assertNotIn("AwsReplicationWindowsInstaller.exe", commands[0]["command"])

    def test_mixed_group_screen_shows_both_commands(self):
        servers = [
            {"hostname": "josh", "os_name": "Windows-11-10.0.26200-SP0", "cpu": 8, "ram_mb": 16194, "disk_gb": 475},
            {
                "hostname": "app-1",
                "os_name": "Linux-6.8.0-41-generic-x86_64-with-glibc2.35",
                "cpu": 2,
                "ram_mb": 4096,
                "disk_gb": 30,
            },
            {
                "hostname": "app-2",
                "os_name": "Linux-6.8.0-41-generic-x86_64-with-glibc2.35",
                "cpu": 2,
                "ram_mb": 4096,
                "disk_gb": 30,
            },
        ]
        commands = replication_commands("us-east-1", servers)
        self.assertEqual(len(commands), 2)
        self.assertIn("josh runs Windows", commands[0]["label"])
        self.assertIn("app-1 and app-2 run Linux", commands[1]["label"])
        html = project_page(_copy_view(commands, servers))
        self.assertIn("josh runs Windows. Open PowerShell as Administrator.", html)
        self.assertIn("app-1 and app-2 run Linux. Run this in a terminal.", html)
        self.assertIn("AwsReplicationWindowsInstaller.exe", html)
        self.assertIn("aws-replication-installer-init", html)
        self.assertEqual(html.count('data-copy="repl-cmd-'), 2)
        self.assertIn(">josh<", html)
        self.assertIn(">app-1<", html)
        self.assertIn(">app-2<", html)

    def test_unknown_os_shows_both_installers(self):
        commands = replication_commands("us-east-1", [{"hostname": "box", "os_name": ""}])
        self.assertEqual(len(commands), 2)
        self.assertIn("not reported for box", commands[0]["label"])
        self.assertIn("not reported for box", commands[1]["label"])
        self.assertTrue(commands[0]["command"])
        self.assertTrue(commands[1]["command"])

    def test_mac_shows_no_installer_and_does_not_block_the_others(self):
        servers = [
            {"hostname": "josh", "os_name": "Windows-11-10.0.26200-SP0", "cpu": 8, "ram_mb": 16194, "disk_gb": 475},
            {"hostname": "studio", "os_name": "macOS-14.6.1-arm64-arm-64bit", "cpu": 8, "ram_mb": 16384, "disk_gb": 500},
        ]
        commands = replication_commands("us-east-1", servers)
        self.assertEqual([item["command"] == "" for item in commands], [False, True])
        self.assertIn("studio cannot be copied", commands[1]["label"])
        html = project_page(_copy_view(commands, servers))
        self.assertIn("studio cannot be copied", html)
        self.assertNotIn("wget -O", html)
        self.assertEqual(html.count('data-copy="repl-cmd-'), 1)
        self.assertEqual([server["hostname"] for server in servers_for_replication(servers)], ["josh"])

    def test_only_macs_are_left_out_of_replication(self):
        servers = [{"hostname": "studio", "os_name": "Darwin-23.4.0-arm64"}]
        commands = replication_commands("us-east-1", servers)
        self.assertEqual(commands[0]["command"], "")
        self.assertEqual(servers_for_replication(servers), [])

    def test_template_refuses_the_simulator_account(self):
        with self.assertRaises(ValueError):
            access_template("123456789012", "237812ece87e", "ap-south-1")

    def test_missing_key_skips_troubleshooting(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROQ_API_KEY", None)
            self.assertEqual(troubleshoot("replicating", "Access denied", "Northwind", "ap-south-1"), "")

    def test_reads_a_troubleshooting_reply(self):
        payload = {"choices": [{"message": {"content": "The role trust policy is missing the external id."}}]}

        class Response:
            def read(self):
                return json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}):
            with patch("app.gemini.urllib.request.urlopen", return_value=Response()):
                text = troubleshoot("replicating", "Access denied", "Northwind", "ap-south-1")
        self.assertIn("external id", text)

    def test_missing_key_skips_the_infrastructure_report(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROQ_API_KEY", None)
            with patch("app.gemini.urllib.request.urlopen") as opened:
                report = recommend_infrastructure({"servers": []}, "Northwind", "us-east-1")
        self.assertEqual(report["error"], "missing_key")
        opened.assert_not_called()

    def test_reads_an_infrastructure_report_and_marks_a_private_destination(self):
        answer = {
            "placement": "existing",
            "headline": "Use the network the client already has.",
            "network": "Place the server in the existing private subnet.",
            "addressing": "Do not create 10.40.0.0/16 until overlap is checked.",
            "firewall": "Open the application ports only to the office range.",
            "connections": [
                {"from": "ubuntu", "to": "10.0.2.2:65441", "decision": "Keep it reachable from AWS."}
            ],
            "before_create": ["Confirm 10.40.0.0/16 is unused."],
        }
        payload = {"choices": [{"message": {"content": "```json\n" + json.dumps(answer) + "\n```"}}]}
        seen = {}

        class Response:
            def read(self):
                return json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def capture(request, timeout=30):
            seen["body"] = request.data.decode()
            return Response()

        plan = {
            "servers": [
                {"hostname": "ubuntu", "instance_type": "t3.small", "disk_gb": 24, "ports": [53, 6010, 8080]}
            ],
            "admin_ports": [22],
            "network": {"cidr": "10.40.0.0/16", "subnet": "10.40.1.0/24", "public": True},
            "external_dependencies": [{"source": "ubuntu", "remote_ip": "10.0.2.2", "port": 65441}],
            "cost_estimate": {"total_monthly_usd": 17.1},
        }
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}):
            with patch("app.gemini.urllib.request.urlopen", side_effect=capture):
                report = recommend_infrastructure(plan, "Test", "us-east-1")
        self.assertEqual(report["placement"], "existing")
        self.assertEqual(report["connections"][0]["decision"], "Keep it reachable from AWS.")
        content = json.loads(seen["body"])["messages"][0]["content"]
        self.assertIn('"private": true', content)
        self.assertNotIn("error", report)

    def test_guide_replies_from_the_migration_and_hides_how_the_console_works(self):
        payload = {"choices": [{"message": {"content": "Save the checklist, then create the network."}}]}
        seen = {}

        class Response:
            def read(self):
                return json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def capture(request, timeout=30):
            seen["body"] = request.data.decode()
            return Response()

        facts = {
            "client": "Northwind",
            "migration": "Shop",
            "servers_seen": [{"hostname": "josh", "ports": [445]}],
            "screen": ["Save checklist. All eight items are required before the network is created."],
        }
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}):
            with patch("app.gemini.urllib.request.urlopen", side_effect=capture):
                reply = guide(
                    "What should I do next?",
                    facts,
                    [{"role": "user", "text": "Earlier question"}, {"role": "guide", "text": "Earlier answer"}],
                )
        self.assertEqual(reply["text"], "Save the checklist, then create the network.")
        content = json.loads(seen["body"])["messages"]
        self.assertEqual(content[0]["role"], "system")
        self.assertIn("josh", content[0]["content"])
        self.assertIn("What should I do next?", content[-1]["content"])
        self.assertIn("Earlier answer", content[2]["content"])
        secret = content[0]["content"].lower()
        self.assertNotIn("groq", secret)
        self.assertNotIn("hardcoded", secret)
        self.assertNotIn("fixed template", secret)
        self.assertNotIn("source code", secret)

    def test_missing_key_skips_the_guide(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROQ_API_KEY", None)
            with patch("app.gemini.urllib.request.urlopen") as opened:
                reply = guide("What next?", {"client": "Northwind"}, [])
        self.assertEqual(reply["error"], "missing_key")
        opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
