import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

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

from botocore.exceptions import ClientError  # noqa: E402

from app import aws_ops, store  # noqa: E402
from app.aws_ops import AwsOpError  # noqa: E402
from app.pages import access_template, policies  # noqa: E402
from app.planner import build_plan, build_waves, cross_wave_links, move_server  # noqa: E402
from app.service import dispatch  # noqa: E402

PROJECT_ID = "abcdef012345"


def _statements(text):
    return json.loads(text)["Statement"]


class AccessTemplateTests(unittest.TestCase):
    def test_ec2_and_mgn_are_granted_without_a_region_condition(self):
        template = access_template("210987654321", PROJECT_ID, "ap-south-1")
        self.assertIn("ec2:*", template)
        self.assertIn("mgn:*", template)
        self.assertNotIn("aws:RequestedRegion", template)
        self.assertIn("iam:PassRole", template)
        with self.assertRaises(ValueError):
            access_template("210987654321", PROJECT_ID, "mars-1")

    def test_iam_is_limited_to_migration_roles_and_policies(self):
        _trust, permissions = policies("210987654321", PROJECT_ID, "ap-south-1")
        for statement in _statements(permissions):
            if statement["Action"][0].startswith("iam:"):
                self.assertNotEqual(statement["Resource"], "*", statement["Sid"])
        self.assertNotIn("iam:*", permissions)
        self.assertNotIn("AdministratorAccess", permissions)
        self.assertIn("iam:CreateInstanceProfile", permissions)
        self.assertIn("iam:GetInstanceProfile", permissions)
        self.assertIn("iam:AddRoleToInstanceProfile", permissions)

    def test_every_ec2_and_mgn_call_in_code_is_granted(self):
        """If aws_ops calls an API the template does not grant, this fails before a client sees it."""
        source = (ROOT / "src" / "app" / "aws_ops.py").read_text(encoding="utf-8")
        calls = set(re.findall(r"\b(ec2|mgn|client)\.([a-z_]+)\(", source))
        template = access_template("210987654321", PROJECT_ID, "ap-south-1")
        granted = set(re.findall(r'"((?:ec2|mgn|iam):[A-Za-z*]+)"', template))
        expected = set()
        for owner, method in calls:
            service = "mgn" if owner in {"mgn", "client"} else "ec2"
            expected.add(f"{service}:{''.join(part.capitalize() for part in method.split('_'))}")
        for action in sorted(expected):
            service = action.split(":", 1)[0]
            self.assertTrue(
                action in granted or f"{service}:*" in granted,
                f"{action} is called in aws_ops.py but not granted",
            )


class BuildWavesTests(unittest.TestCase):
    def test_smallest_group_first_and_macs_left_out(self):
        groups = [
            {"name": "Move Group 1", "servers": ["app-01", "db-01", "mac-01"]},
            {"name": "Move Group 2", "servers": ["web-01"]},
        ]
        waves = build_waves(groups, {"app-01", "db-01", "web-01"})
        self.assertEqual([wave["name"] for wave in waves], ["Wave 1", "Wave 2"])
        self.assertEqual(waves[0]["servers"], ["web-01"])
        self.assertEqual(waves[1]["servers"], ["app-01", "db-01"])
        self.assertTrue(all(wave["stage"] == "copying" for wave in waves))

    def test_group_with_only_macs_gets_no_wave(self):
        waves = build_waves([{"name": "Move Group 1", "servers": ["mac-01"]}], {"web-01"})
        self.assertEqual(waves, [])


class MoveAndLinkTests(unittest.TestCase):
    def _waves(self):
        return [
            {"id": "wave-1", "name": "Wave 1", "servers": ["db-01"]},
            {"id": "wave-2", "name": "Wave 2", "servers": ["app-01", "web-01"]},
        ]

    def test_move_keeps_every_wave_non_empty(self):
        waves = self._waves()
        with self.assertRaises(ValueError):
            move_server(waves, "db-01", "wave-2")
        move_server(waves, "web-01", "wave-1")
        self.assertEqual(waves[0]["servers"], ["db-01", "web-01"])
        self.assertEqual(waves[1]["servers"], ["app-01"])

    def test_move_rejects_unknown_server_or_wave(self):
        with self.assertRaises(ValueError):
            move_server(self._waves(), "nope-01", "wave-1")
        with self.assertRaises(ValueError):
            move_server(self._waves(), "web-01", "wave-9")

    def test_cross_wave_links_flag_only_connections_between_waves(self):
        dependencies = [
            {"source": "app-01", "target": "db-01", "port": 5432},
            {"source": "web-01", "target": "app-01", "port": 8080},
        ]
        links = cross_wave_links(self._waves(), dependencies)
        self.assertEqual(
            [(link["source"], link["target"]) for link in links],
            [("app-01", "db-01")],
        )
        self.assertEqual(links[0]["source_wave"], "Wave 2")
        self.assertEqual(links[0]["target_wave"], "Wave 1")


class ReplicationGateTests(unittest.TestCase):
    def setUp(self):
        self.project = {"pk": PROJECT_ID, "role_arn": "arn:aws:iam::210987654321:role/x", "region": "ap-south-1"}
        self.session = MagicMock()
        self.mgn = self.session.client.return_value
        self.mgn.start_test.return_value = {"job": {"jobID": "job-1"}}
        self.mgn.start_cutover.return_value = {"job": {"jobID": "job-2"}}
        self.sources = []

    def _source(self, host, state):
        return {
            "sourceServerID": f"s-{host}",
            "sourceProperties": {"identificationHints": {"hostname": host}},
            "dataReplicationInfo": {"dataReplicationState": state},
            "lifeCycle": {"state": "READY_FOR_TEST"},
        }

    def _run(self, fn, *args):
        with patch("app.aws_ops._sources", side_effect=lambda project: self.sources), patch(
            "app.aws_ops._session", return_value=self.session
        ), patch("app.aws_ops.apply_launch_settings"):
            return fn(self.project, *args)

    def test_test_is_blocked_until_every_server_is_continuous(self):
        self.sources = [self._source("db-01", "INITIAL_SYNC"), self._source("app-01", "CONTINUOUS")]
        plan = {"servers": []}
        with self.assertRaises(AwsOpError) as caught:
            self._run(lambda project: aws_ops.start_test(project, plan, ["db-01", "app-01"], "wave-1"))
        self.assertIn("db-01 (INITIAL_SYNC)", str(caught.exception))
        self.mgn.start_test.assert_not_called()

    def test_test_starts_when_wave_is_continuous_and_tagged(self):
        self.sources = [self._source("db-01", "CONTINUOUS"), self._source("app-01", "CONTINUOUS")]
        job = self._run(lambda project: aws_ops.start_test(project, {"servers": []}, ["db-01", "app-01"], "wave-1"))
        self.assertEqual(job, "job-1")
        _args, kwargs = self.mgn.start_test.call_args
        self.assertEqual(sorted(kwargs["sourceServerIDs"]), ["s-app-01", "s-db-01"])
        self.assertEqual(kwargs["tags"]["MigrateWave"], "wave-1")

    def test_only_the_wave_servers_are_checked(self):
        self.sources = [self._source("db-01", "CONTINUOUS")]
        job = self._run(lambda project: aws_ops.start_test(project, {"servers": []}, ["db-01"], "wave-1"))
        self.assertEqual(job, "job-1")

    def test_cutover_has_the_same_gate(self):
        self.sources = [self._source("web-01", "STALLED")]
        with self.assertRaises(AwsOpError):
            self._run(lambda project: aws_ops.start_cutover(project, ["web-01"], "wave-2"))
        self.mgn.start_cutover.assert_not_called()

    def test_finish_reports_partial_progress(self):
        self.sources = [self._source("db-01", "CONTINUOUS"), self._source("app-01", "CONTINUOUS")]
        error = ClientError({"Error": {"Code": "X", "Message": "not switched"}}, "FinalizeCutover")
        self.mgn.finalize_cutover.side_effect = [None, error]
        with self.assertRaises(AwsOpError) as caught:
            self._run(lambda project: aws_ops.finish_wave(project, ["app-01", "db-01"]))
        self.assertIn("Finished 1 of 2", str(caught.exception))


class NetworkTests(unittest.TestCase):
    def test_landing_zone_is_created_once_and_reused(self):
        with mock_aws():
            boto3.client("iam", region_name="ap-south-1").create_role(
                RoleName="Migrate-test", AssumeRolePolicyDocument="{}"
            )
            role_arn = boto3.client("iam", region_name="ap-south-1").get_role(RoleName="Migrate-test")["Role"]["Arn"]
            project = {"pk": PROJECT_ID, "name": "Shop", "region": "ap-south-1", "role_arn": role_arn}
            plan = {"network": {"cidr": "10.40.0.0/16", "subnet": "10.40.1.0/24"}, "app_ports": [443]}
            first = aws_ops.ensure_network(project, plan)
            second = aws_ops.ensure_network(project, plan)
            self.assertEqual(first, second)
            ec2 = boto3.client("ec2", region_name="ap-south-1")
            rules = ec2.describe_security_groups(GroupIds=[first["security_group_id"]])["SecurityGroups"][0]
            ports = [rule["FromPort"] for rule in rules["IpPermissions"]]
            self.assertEqual(ports, [443])


class WaveFlowTests(unittest.TestCase):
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
        _status, headers, _body = dispatch("POST", "/login", {}, b"password=dev", "http")
        self.cookie = headers["set-cookie"].split(";", 1)[0]
        self.session = MagicMock()
        self.mgn = self.session.client.return_value
        self.mgn.start_test.return_value = {"job": {"jobID": "t-1"}}
        self.mgn.start_cutover.return_value = {"job": {"jobID": "c-1"}}
        self.sources = {}
        self.tested = set()
        self.mgn.describe_jobs.return_value = {"items": [{"status": "COMPLETED"}]}
        self.mgn.mark_as_archived.return_value = {}
        self.patches = [
            patch("app.aws_ops.ensure_network", return_value={"vpc_id": "vpc-1", "subnet_id": "subnet-1", "security_group_id": "sg-1"}),
            patch("app.aws_ops.prepare_replication"),
            patch("app.aws_ops._sources", side_effect=lambda project: self._fake_sources()),
            patch("app.aws_ops._session", return_value=self.session),
            patch("app.aws_ops.apply_launch_settings"),
            patch("app.service.gemini.troubleshoot", return_value=""),
        ]
        for item in self.patches:
            item.start()
        self.project_id = self._build_project()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.mock.stop()

    def _auth(self):
        return {"cookie": self.cookie, "host": "127.0.0.1:8000"}

    def _fake_sources(self):
        return [
            {
                "sourceServerID": f"s-{host}",
                "sourceProperties": {"identificationHints": {"hostname": host}},
                "dataReplicationInfo": {"dataReplicationState": state},
                "lifeCycle": {
                    "state": "TESTING" if host in self.tested else "READY_FOR_TEST",
                    "lastTest": {"initiated": {"apiCallDateTime": "2026-11-25T10:00:00Z"}} if host in self.tested else {},
                },
            }
            for host, state in self.sources.items()
        ]

    def _post(self, path, body=b""):
        status, headers, _body = dispatch("POST", path, self._auth(), body, "http")
        self.assertEqual(status, 303)
        return headers

    def _page(self):
        return dispatch("GET", f"/projects/{self.project_id}", self._auth(), b"", "http")[2]

    def _wave(self, host):
        project = store.get_project(self.project_id)
        return next(item for item in json.loads(project["waves_json"]) if item["servers"] == [host])

    def _build_project(self):
        headers = self._post(
            "/projects", b"company=Northwind&name=Shop&region=ap-south-1&account_id=123456789012"
        )
        project_id = headers["location"].rsplit("/", 1)[-1]
        self.project_id = project_id
        token = self._page().split("--token ", 1)[1].split("<", 1)[0].strip()
        for host in ("db-01", "web-01"):
            payload = {"hostname": host, "cpu": 2, "ram_mb": 4096, "disk_gb": 40, "cpu_percent": 5, "ports": [443], "os_name": "Linux"}
            status, _h, body = dispatch("POST", "/api/agents/checkin", {"x-agent-token": token}, json.dumps(payload).encode(), "http")
            self.assertEqual(status, 200, body)
        self._post(f"/projects/{project_id}/plan")
        self._post(f"/projects/{project_id}/role", b"role_arn=arn%3Aaws%3Aiam%3A%3A210987654321%3Arole%2FMigrate-x")
        self._post(f"/projects/{project_id}/approve")
        return project_id

    def test_waves_are_gated_step_by_step(self):
        self.assertEqual(store.get_project(self.project_id)["stage"], "replicating")
        self.assertEqual(self._wave("db-01")["stage"], "copying")

        self.sources = {"db-01": "INITIAL_SYNC", "web-01": "CONTINUOUS"}
        self._post(f"/projects/{self.project_id}/waves/wave-1/test")
        self.assertEqual(self._wave("db-01")["stage"], "copying")
        self.assertIn("Not ready", self._page())

        self.sources["db-01"] = "CONTINUOUS"
        self._post(f"/projects/{self.project_id}/waves/wave-1/test")
        self.assertEqual(self._wave("db-01")["stage"], "testing")
        self.assertIn("Test copies running", self._page())

        self._post(f"/projects/{self.project_id}/waves/wave-1/switch")
        self.assertEqual(self._wave("db-01")["stage"], "testing")

        self._post(f"/projects/{self.project_id}/waves/wave-1/accept")
        self._post(f"/projects/{self.project_id}/waves/wave-1/switch")
        self.assertEqual(self._wave("db-01")["stage"], "ready")
        self.assertIn("Tick the confirmation box first.", self._page())
        self.mgn.start_cutover.assert_not_called()

        self._post(f"/projects/{self.project_id}/waves/wave-1/switch", b"confirm=yes")
        self.assertEqual(self._wave("db-01")["stage"], "switched")
        self.mgn.start_cutover.assert_called_once()

        self.mgn.finalize_cutover.assert_not_called()
        self._post(f"/projects/{self.project_id}/waves/wave-1/finish")
        self.assertEqual(self._wave("db-01")["stage"], "switched")
        self.mgn.finalize_cutover.assert_not_called()

    def test_finishing_every_wave_finishes_the_project(self):
        self.sources = {"db-01": "CONTINUOUS", "web-01": "CONTINUOUS"}
        for wave_id in ("wave-1", "wave-2"):
            for step, body in (("test", b""), ("accept", b""), ("switch", b"confirm=yes"), ("finish", b"confirm=yes")):
                self._post(f"/projects/{self.project_id}/waves/{wave_id}/{step}", body)
        self.assertEqual(store.get_project(self.project_id)["stage"], "finished")
        self.assertEqual(self.mgn.finalize_cutover.call_count, 2)

    def test_rollback_keeps_the_project_open_and_skips_mgn(self):
        self.sources = {"db-01": "CONTINUOUS", "web-01": "CONTINUOUS"}
        for step, body in (("test", b""), ("accept", b""), ("switch", b"confirm=yes"), ("rollback", b"")):
            self._post(f"/projects/{self.project_id}/waves/wave-1/{step}", body)
        self.assertEqual(self._wave("db-01")["stage"], "rolled_back")
        self.mgn.finalize_cutover.assert_not_called()
        self.assertEqual(store.get_project(self.project_id)["stage"], "replicating")
        self.assertIn("Recorded as rolled back", self._page())

    def test_waves_cannot_be_moved_once_a_test_has_started(self):
        self.sources = {"db-01": "CONTINUOUS", "web-01": "CONTINUOUS"}
        self._post(f"/projects/{self.project_id}/waves/wave-1/test")
        self._post(f"/projects/{self.project_id}/waves/move", b"server=web-01&to=wave-1")
        self.assertIn("Waves cannot change once a test or switch has started.", self._page())
        self.assertEqual(self._wave("db-01")["servers"], ["db-01"])

    def test_a_wave_keeps_its_last_server(self):
        self._post(f"/projects/{self.project_id}/waves/move", b"server=db-01&to=wave-2")
        self.assertIn("needs at least one server", self._page())
        self.assertEqual(self._wave("db-01")["servers"], ["db-01"])

    def test_test_check_reports_mgn_state_and_job(self):
        self.sources = {"db-01": "CONTINUOUS", "web-01": "CONTINUOUS"}
        self.tested = {"db-01"}
        self._post(f"/projects/{self.project_id}/waves/wave-1/test")
        self._post(f"/projects/{self.project_id}/waves/wave-1/check")
        check = self._wave("db-01")["test_check"]
        self.assertEqual(check["jobs"], [{"job_id": "t-1", "status": "COMPLETED"}])
        self.assertEqual(check["servers"][0]["state"], "TESTING")
        self.assertTrue(check["servers"][0]["tested"])
        page = self._page()
        self.assertIn("MGN state TESTING, test started", page)
        self.assertIn("This is what MGN reports, not whether the application works.", page)
        self.assertEqual(self._wave("db-01")["stage"], "testing")

    def test_check_needs_a_running_test(self):
        self._post(f"/projects/{self.project_id}/waves/wave-1/check")
        self.assertIn("has no test running to check.", self._page())
        self.assertNotIn("test_check", self._wave("db-01"))

    def test_archive_only_after_finish_and_with_confirmation(self):
        self.sources = {"db-01": "CONTINUOUS", "web-01": "CONTINUOUS"}
        self._post(f"/projects/{self.project_id}/waves/wave-1/archive", b"confirm=yes")
        self.mgn.mark_as_archived.assert_not_called()
        self.assertIn("can be archived only after it is finished", self._page())

        for step, body in (("test", b""), ("accept", b""), ("switch", b"confirm=yes"), ("finish", b"confirm=yes")):
            self._post(f"/projects/{self.project_id}/waves/wave-1/{step}", body)
        self._post(f"/projects/{self.project_id}/waves/wave-1/archive")
        self.mgn.mark_as_archived.assert_not_called()
        self.assertIn("Tick the confirmation box first.", self._page())

        self._post(f"/projects/{self.project_id}/waves/wave-1/archive", b"confirm=yes")
        self.mgn.mark_as_archived.assert_called_once_with(sourceServerID="s-db-01")
        self.assertTrue(self._wave("db-01")["archived"])
        self.assertIn("archived", self._page())

    def test_unknown_wave_or_step_is_not_found(self):
        status, _h, _b = dispatch("POST", f"/projects/{self.project_id}/waves/wave-9/test", self._auth(), b"", "http")
        self.assertEqual(status, 404)
        status, _h, _b = dispatch("POST", f"/projects/{self.project_id}/waves/wave-1/delete", self._auth(), b"", "http")
        self.assertEqual(status, 404)


class PlanRegionCostTests(unittest.TestCase):
    def test_plan_compares_every_supported_region(self):
        from app.planner import build_plan

        servers = [{"hostname": "app-01", "cpu": 2, "ram_mb": 4096, "disk_gb": 40, "ports": [443], "cpu_peak": 3}]
        plan = build_plan("Northwind", "ap-south-1", servers, 0)
        regions = {item["region"]: item["total_monthly_usd"] for item in plan["region_costs"]}
        self.assertEqual(
            sorted(regions),
            ["ap-south-1", "ap-southeast-1", "eu-west-1", "us-east-1", "us-west-2"],
        )
        self.assertGreater(regions["ap-southeast-1"], regions["us-east-1"])


if __name__ == "__main__":
    unittest.main()


class RegionTests(unittest.TestCase):
    def test_picker_offers_every_mgn_region(self):
        from app.pages import REGIONS
        from app.planner import MGN_REGIONS

        self.assertEqual(len(MGN_REGIONS), 34)
        self.assertEqual([code for code, _name in REGIONS], list(MGN_REGIONS))

    def test_unpriced_region_has_no_estimate_and_priced_region_does(self):
        from app.pages import project_page
        from app.planner import build_plan, is_priced

        self.assertTrue(is_priced("ap-south-1"))
        self.assertFalse(is_priced("af-south-1"))
        servers = [{"hostname": "app-01", "cpu": 2, "ram_mb": 4096, "disk_gb": 40, "ports": [443], "cpu_peak": 3}]
        plan = build_plan("Northwind", "af-south-1", servers, 0)
        self.assertIsNone(plan["cost_estimate"]["total_monthly_usd"])
        view = {
            "project": {"pk": "abcdef012345", "company": "N", "name": "S", "account_id": "210987654321", "region": "af-south-1", "stage": "plan_ready"},
            "servers": servers, "events": [], "plan": plan, "network": None, "account": "210987654321",
            "trust": "{}", "permissions": "{}", "agent_command": "", "replication_commands": [],
            "localhost": False, "day_note": "", "sizing_hint": "", "waves": [], "cross_links": [],
        }
        page = project_page(view)
        self.assertIn("Not available for this region", page)
        self.assertNotIn("a month</p>", page)

    def test_create_accepts_a_listed_region_and_refuses_others(self):
        with mock_aws():
            boto3.client("dynamodb", region_name="ap-south-1").create_table(
                TableName="migrate",
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                BillingMode="PAY_PER_REQUEST",
            )
            _s, headers, _b = dispatch("POST", "/login", {}, b"password=dev", "http")
            cookie = headers["set-cookie"].split(";", 1)[0]
            auth = {"cookie": cookie, "host": "127.0.0.1:8000"}
            status, _h, _b = dispatch("POST", "/projects", auth,
                b"company=A&name=B&region=af-south-1&account_id=123456789012", "http")
            self.assertEqual(status, 303)
            status, _h, body = dispatch("POST", "/projects", auth,
                b"company=A&name=B&region=mars-1&account_id=123456789012", "http")
            self.assertEqual(status, 400)


class LiftAndShiftTests(unittest.TestCase):
    def test_external_connections_exclude_migrated_servers(self):
        from app.planner import external_connections

        servers = [
            {"hostname": "app-01", "local_ips": ["10.0.0.5"], "connections": [
                {"remote_ip": "10.0.0.8", "remote_port": 5432},
                {"remote_ip": "10.20.1.10", "remote_port": 389},
                {"remote_ip": "127.0.0.1", "remote_port": 80},
            ]},
            {"hostname": "db-01", "local_ips": ["10.0.0.8"], "connections": []},
        ]
        found = external_connections(servers)
        self.assertEqual(found, [{"source": "app-01", "remote_ip": "10.20.1.10", "port": 389}])

    def test_existing_vpc_setup_is_validated(self):
        with mock_aws():
            boto3.client("dynamodb", region_name="ap-south-1").create_table(
                TableName="migrate",
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                BillingMode="PAY_PER_REQUEST",
            )
            cookie = dispatch("POST", "/login", {}, b"password=dev", "http")[1]["set-cookie"].split(";")[0]
            auth = {"cookie": cookie, "host": "127.0.0.1:8000"}
            _s, headers, _b = dispatch("POST", "/projects", auth, b"company=A&name=B&region=ap-south-1&account_id=123456789012", "http")
            pid = headers["location"].rsplit("/", 1)[-1]
            dispatch("POST", f"/projects/{pid}/setup", auth, b"network_mode=existing&vpc_id=nope&subnet_id=subnet-0123abcd&onprem_cidr=10.20.0.0%2F16", "http")
            self.assertIn("VPC ID looks wrong", store.get_project(pid)["last_error"])
            dispatch("POST", f"/projects/{pid}/setup", auth, b"network_mode=existing&vpc_id=vpc-0123abcd&subnet_id=subnet-0123abcd&onprem_cidr=not-a-cidr", "http")
            self.assertIn("CIDR", store.get_project(pid)["last_error"])
            dispatch("POST", f"/projects/{pid}/setup", auth, b"network_mode=existing&vpc_id=vpc-0123abcd&subnet_id=subnet-0123abcd&onprem_cidr=10.20.0.0%2F16", "http")
            setup = json.loads(store.get_project(pid)["setup_json"])
            self.assertEqual((setup["network_mode"], setup["vpc_id"], setup["onprem_cidr"]), ("existing", "vpc-0123abcd", "10.20.0.0/16"))

    def test_existing_vpc_network_uses_only_the_client_subnet(self):
        with mock_aws():
            ec2 = boto3.client("ec2", region_name="ap-south-1")
            vpc = ec2.create_vpc(CidrBlock="10.50.0.0/16")["Vpc"]["VpcId"]
            subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.50.1.0/24")["Subnet"]["SubnetId"]
            boto3.client("iam", region_name="ap-south-1").create_role(RoleName="Migrate-x", AssumeRolePolicyDocument="{}")
            arn = boto3.client("iam", region_name="ap-south-1").get_role(RoleName="Migrate-x")["Role"]["Arn"]
            project = {"pk": PROJECT_ID, "name": "Shop", "region": "ap-south-1", "role_arn": arn}
            plan = {"app_ports": [443]}
            setup = {"network_mode": "existing", "vpc_id": vpc, "subnet_id": subnet, "onprem_cidr": "10.20.0.0/16"}
            network = aws_ops.ensure_network(project, plan, setup)
            self.assertEqual(network["mode"], "existing")
            self.assertEqual(network["vpc_id"], vpc)
            self.assertEqual(len(ec2.describe_internet_gateways(Filters=[{"Name": "attachment.vpc-id", "Values": [vpc]}])["InternetGateways"]), 0)
            sg = ec2.describe_security_groups(GroupIds=[network["security_group_id"]])["SecurityGroups"][0]
            self.assertEqual(sg["IpPermissions"][0]["IpRanges"][0]["CidrIp"], "10.20.0.0/16")
            again = aws_ops.ensure_network(project, plan, setup)
            self.assertEqual(again["security_group_id"], network["security_group_id"])

    def test_private_replication_uses_private_routing(self):
        from unittest.mock import MagicMock, patch

        session = MagicMock()
        mgn = session.client.return_value
        mgn.describe_replication_configuration_templates.return_value = {"items": []}
        with patch("app.aws_ops._session", return_value=session), patch("app.aws_ops._ensure_mgn_roles"), patch("app.aws_ops._ensure_launch_template"):
            aws_ops.prepare_replication({"pk": PROJECT_ID, "account_id": "210987654321"},
                                        {"mode": "existing", "subnet_id": "subnet-1", "security_group_id": "sg-1"})
        kwargs = mgn.create_replication_configuration_template.call_args.kwargs
        self.assertEqual(kwargs["dataPlaneRouting"], "PRIVATE_IP")
        self.assertFalse(kwargs["createPublicIP"])


class DeleteMigrationTests(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        boto3.client("dynamodb", region_name="ap-south-1").create_table(
            TableName="migrate",
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _status, headers, _body = dispatch("POST", "/login", {}, b"password=dev", "http")
        self.auth = {"cookie": headers["set-cookie"].split(";", 1)[0], "host": "127.0.0.1:8000"}

    def tearDown(self):
        self.mock.stop()

    def _open(self, name="Shop"):
        status, headers, _body = dispatch(
            "POST", "/projects", self.auth,
            f"company=Northwind&name={name}&region=ap-south-1&account_id=123456789012".encode(),
            "http",
        )
        self.assertEqual(status, 303)
        return headers["location"].rsplit("/", 1)[-1]

    def test_delete_removes_a_migration_that_has_not_created_aws_resources(self):
        project_id = self._open()
        page = dispatch("GET", f"/projects/{project_id}/delete", self.auth, b"", "http")[2]
        self.assertIn("Delete Shop", page)
        self.assertIn("migration record", page)
        self.assertIn("on-premises servers stay", page)
        self.assertNotIn('name="name"', page)

        refused = dispatch("POST", f"/projects/{project_id}/delete", self.auth, b"", "http")
        self.assertEqual(refused[0], 200)
        self.assertIn("Tick the confirmation", refused[2])
        self.assertIsNotNone(store.get_project(project_id))

        status, headers, _body = dispatch(
            "POST", f"/projects/{project_id}/delete", self.auth, b"confirm=yes", "http"
        )
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/")
        self.assertIsNone(store.get_project(project_id))
        self.assertEqual(store.list_projects(), [])

    def test_delete_of_a_created_network_requires_the_name_and_removes_aws_resources(self):
        project_id = self._open()
        store.save_network(project_id, json.dumps({"mode": "new", "vpc_id": "vpc-1", "subnet_id": "subnet-1", "security_group_id": "sg-1"}))
        page = dispatch("GET", f"/projects/{project_id}/delete", self.auth, b"", "http")[2]
        self.assertIn("Type Shop to confirm", page)
        self.assertIn("vpc-1", page)

        wrong = dispatch("POST", f"/projects/{project_id}/delete", self.auth, b"confirm=yes&name=Other", "http")
        self.assertIn("Type the migration name exactly.", wrong[2])
        self.assertIsNotNone(store.get_project(project_id))

        with patch("app.service.aws_ops.remove_migration") as remove:
            status, _headers, _body = dispatch(
                "POST", f"/projects/{project_id}/delete", self.auth, b"confirm=yes&name=Shop", "http"
            )
        self.assertEqual(status, 303)
        remove.assert_called_once()
        self.assertIsNone(store.get_project(project_id))

    def test_a_switched_migration_cannot_be_deleted(self):
        project_id = self._open()
        store.save_waves(project_id, [{"id": "wave-1", "name": "Wave 1", "servers": ["ubuntu"], "stage": "switched", "job_ids": []}])
        page = dispatch("GET", f"/projects/{project_id}/delete", self.auth, b"", "http")[2]
        self.assertIn("already been switched", page)
        self.assertNotIn("Delete migration</button>", page)
        status, _headers, body = dispatch(
            "POST", f"/projects/{project_id}/delete", self.auth, b"confirm=yes&name=Shop", "http"
        )
        self.assertEqual(status, 200)
        self.assertIn("left in place", body)
        self.assertIsNotNone(store.get_project(project_id))

    def test_remove_migration_deletes_only_the_vpc_it_created(self):
        ec2 = boto3.client("ec2", region_name="ap-south-1")
        vpc_id = ec2.create_vpc(CidrBlock="10.40.0.0/16")["Vpc"]["VpcId"]
        ec2.create_tags(Resources=[vpc_id], Tags=[{"Key": "MigrateProjectId", "Value": PROJECT_ID}])
        subnet_id = ec2.create_subnet(VpcId=vpc_id, CidrBlock="10.40.1.0/24")["Subnet"]["SubnetId"]
        gateway_id = ec2.create_internet_gateway()["InternetGateway"]["InternetGatewayId"]
        ec2.attach_internet_gateway(InternetGatewayId=gateway_id, VpcId=vpc_id)
        group_id = ec2.create_security_group(GroupName="migrate-app", Description="app", VpcId=vpc_id)["GroupId"]
        image_id = ec2.describe_images()["Images"][0]["ImageId"]
        instance_id = ec2.run_instances(ImageId=image_id, MinCount=1, MaxCount=1, InstanceType="t3.micro", SubnetId=subnet_id)["Instances"][0]["InstanceId"]
        kept = ec2.create_vpc(CidrBlock="10.80.0.0/16")["Vpc"]["VpcId"]
        mgn = MagicMock()
        mgn.describe_jobs.return_value = {"items": [{"participatingServers": [{"launchedEc2InstanceID": instance_id}]}]}
        source = {
            "sourceServerID": "s-ubuntu",
            "sourceProperties": {"identificationHints": {"hostname": "ubuntu"}},
            "lifeCycle": {"launchedInstance": {"ec2InstanceID": instance_id}},
        }
        project = {
            "pk": PROJECT_ID,
            "region": "ap-south-1",
            "role_arn": "arn:aws:iam::210987654321:role/Migrate-x",
            "waves_json": json.dumps([{"job_ids": ["job-1"]}]),
        }
        network = {"mode": "new", "vpc_id": vpc_id, "subnet_id": subnet_id, "security_group_id": group_id}

        class Clients:
            def client(self, name):
                if name == "ec2":
                    return ec2
                if name == "mgn":
                    return mgn
                raise AssertionError(name)

        with patch("app.aws_ops._session", return_value=Clients()), patch("app.aws_ops._sources", return_value=[source]):
            aws_ops.remove_migration(project, network, [{"hostname": "ubuntu"}])

        with self.assertRaises(ClientError):
            ec2.describe_vpcs(VpcIds=[vpc_id])
        self.assertEqual(ec2.describe_vpcs(VpcIds=[kept])["Vpcs"][0]["VpcId"], kept)
        mgn.delete_source_server.assert_called_once_with(sourceServerID="s-ubuntu")
        mgn.delete_job.assert_called_once_with(jobID="job-1")

    def test_remove_migration_leaves_an_existing_vpc(self):
        ec2 = boto3.client("ec2", region_name="ap-south-1")
        vpc_id = ec2.create_vpc(CidrBlock="10.20.0.0/16")["Vpc"]["VpcId"]
        subnet_id = ec2.create_subnet(VpcId=vpc_id, CidrBlock="10.20.1.0/24")["Subnet"]["SubnetId"]
        group_id = ec2.create_security_group(GroupName="migrate-app", Description="app", VpcId=vpc_id)["GroupId"]
        mgn = MagicMock()
        mgn.describe_jobs.return_value = {"items": []}
        project = {"pk": PROJECT_ID, "region": "ap-south-1", "role_arn": "arn:aws:iam::210987654321:role/Migrate-x", "waves_json": "[]"}
        network = {"mode": "existing", "vpc_id": vpc_id, "subnet_id": subnet_id, "security_group_id": group_id}

        class Clients:
            def client(self, name):
                if name == "ec2":
                    return ec2
                if name == "mgn":
                    return mgn
                raise AssertionError(name)

        with patch("app.aws_ops._session", return_value=Clients()), patch("app.aws_ops._sources", return_value=[]):
            aws_ops.remove_migration(project, network, [])

        self.assertEqual(ec2.describe_vpcs(VpcIds=[vpc_id])["Vpcs"][0]["VpcId"], vpc_id)
        self.assertEqual(ec2.describe_subnets(SubnetIds=[subnet_id])["Subnets"][0]["SubnetId"], subnet_id)
        with self.assertRaises(ClientError):
            ec2.describe_security_groups(GroupIds=[group_id])


class ProgressTests(unittest.TestCase):
    def test_copy_percent_adds_up_every_disk(self):
        from app.progress import copy_percent

        self.assertEqual(copy_percent({"replicatedDisks": [
            {"totalStorageBytes": 100, "replicatedStorageBytes": 50},
            {"totalStorageBytes": 300, "replicatedStorageBytes": 150},
        ]}), 50.0)
        self.assertEqual(copy_percent({}), 0.0)
        self.assertEqual(copy_percent({"replicatedDisks": [{"totalStorageBytes": 100, "replicatedStorageBytes": 99}]}), 99.0)
        self.assertEqual(copy_percent({"replicatedDisks": [{"totalStorageBytes": 10, "replicatedStorageBytes": 99}]}), 100.0)

    def test_wave_percent_follows_stage_and_mgn_state(self):
        from app.progress import compute_progress

        waves = [
            {"id": "wave-1", "name": "Wave 1", "stage": "copying", "servers": ["db-01"]},
            {"id": "wave-2", "name": "Wave 2", "stage": "testing", "servers": ["web-01"]},
            {"id": "wave-3", "name": "Wave 3", "stage": "verified", "servers": ["app-01"]},
        ]
        hosts = {
            "db-01": {"copy_pct": 50.0, "lifecycle_state": "CONTINUOUS"},
            "web-01": {"copy_pct": 100.0, "lifecycle_state": "TESTING"},
            "app-01": {"copy_pct": 100.0, "lifecycle_state": "CUTOVER"},
        }
        data = compute_progress(waves, hosts)
        percents = {row["id"]: row["percent"] for row in data["waves"]}
        self.assertEqual(percents["wave-1"], 20.0)
        self.assertEqual(percents["wave-2"], 55.0)
        self.assertEqual(percents["wave-3"], 100.0)
        self.assertEqual(data["overall"], round((20 + 55 + 100) / 3, 1))

        hosts["web-01"]["lifecycle_state"] = "READY_FOR_CUTOVER"
        self.assertEqual(compute_progress(waves, hosts)["waves"][1]["percent"], 70.0)

    def test_empty_plan_has_zero_progress(self):
        from app.progress import compute_progress

        self.assertEqual(compute_progress([], {})["overall"], 0.0)

    def test_progress_endpoint_and_section_render(self):
        from unittest.mock import patch

        with mock_aws():
            boto3.client("dynamodb", region_name="ap-south-1").create_table(
                TableName="migrate",
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                BillingMode="PAY_PER_REQUEST",
            )
            cookie = dispatch("POST", "/login", {}, b"password=dev", "http")[1]["set-cookie"].split(";")[0]
            auth = {"cookie": cookie, "host": "127.0.0.1:8000"}
            _s, headers, _b = dispatch("POST", "/projects", auth, b"company=A&name=B&region=ap-south-1&account_id=123456789012", "http")
            pid = headers["location"].rsplit("/", 1)[-1]
            store.save_waves(pid, [{"id": "wave-1", "name": "Wave 1", "groups": ["Move Group 1"], "servers": ["db-01"], "stage": "copying", "job_ids": []}])
            fake = {"db-01": {"copy_pct": 25.0, "lifecycle_state": "INITIAL_SYNC", "replication_state": "INITIAL_SYNC"}}
            with patch("app.aws_ops.live_status", return_value=fake):
                status, _h, body = dispatch("GET", f"/projects/{pid}/progress", auth, b"", "http")
                self.assertEqual(status, 200)
                data = json.loads(body)
                self.assertEqual(data["waves"][0]["percent"], 10.0)
                page = dispatch("GET", f"/projects/{pid}", auth, b"", "http")[2]
            self.assertIn('id="progress"', page)
            self.assertIn(f"/projects/{pid}/progress", page)
            self.assertIn("data-guide-grip", page)
            self.assertIn("data-nav-toggle", page)
            self.assertIn("Move guide up", page)

    def test_mgn_error_still_renders_the_page(self):
        from unittest.mock import patch
        from app.aws_ops import AwsOpError

        with mock_aws():
            boto3.client("dynamodb", region_name="ap-south-1").create_table(
                TableName="migrate",
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                BillingMode="PAY_PER_REQUEST",
            )
            cookie = dispatch("POST", "/login", {}, b"password=dev", "http")[1]["set-cookie"].split(";")[0]
            auth = {"cookie": cookie, "host": "127.0.0.1:8000"}
            _s, headers, _b = dispatch("POST", "/projects", auth, b"company=A&name=B&region=ap-south-1&account_id=123456789012", "http")
            pid = headers["location"].rsplit("/", 1)[-1]
            store.save_waves(pid, [{"id": "wave-1", "name": "Wave 1", "groups": ["Move Group 1"], "servers": ["db-01"], "stage": "copying", "job_ids": []}])
            with patch("app.aws_ops.live_status", side_effect=AwsOpError("no access")):
                status, _h, body = dispatch("GET", f"/projects/{pid}/progress", auth, b"", "http")
                page = dispatch("GET", f"/projects/{pid}", auth, b"", "http")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["error"], "no access")
            self.assertEqual(page[0], 200)
            self.assertIn("Live copy numbers are unavailable", page[2])


class LaunchSettingsTests(unittest.TestCase):
    def _project(self, stage="plan_ready"):
        cookie = dispatch("POST", "/login", {}, b"password=dev", "http")[1]["set-cookie"].split(";")[0]
        auth = {"cookie": cookie, "host": "127.0.0.1:8000"}
        _s, headers, _b = dispatch("POST", "/projects", auth, b"company=A&name=B&region=ap-south-1&account_id=123456789012", "http")
        pid = headers["location"].rsplit("/", 1)[-1]
        plan = build_plan("A", "ap-south-1", [{"hostname": "app-01", "cpu": 2, "ram_mb": 4096, "disk_gb": 40, "ports": [443]}], 0)
        store.save_plan(pid, json.dumps(plan))
        store.set_stage(pid, stage)
        return pid, auth

    def test_plan_gives_every_server_default_launch_settings(self):
        plan = build_plan("A", "ap-south-1", [{"hostname": "app-01", "cpu": 2, "ram_mb": 4096, "disk_gb": 40, "ports": [443]}], 0)
        self.assertEqual(plan["servers"][0]["launch"]["disposition"], "STARTED")
        self.assertEqual(plan["servers"][0]["launch"]["rightsizing"], "NONE")

    def test_saves_valid_settings_and_refuses_unknown_size(self):
        with mock_aws():
            boto3.client("dynamodb", region_name="ap-south-1").create_table(
                TableName="migrate",
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                BillingMode="PAY_PER_REQUEST",
            )
            pid, auth = self._project()
            dispatch("POST", f"/projects/{pid}/launch", auth, b"type__app-01=t9.huge&disposition__app-01=STOPPED", "http")
            self.assertIn("choose an instance type", store.get_project(pid)["last_error"])
            body = b"type__app-01=t3.large&disposition__app-01=STOPPED&boot_mode__app-01=UEFI&rightsizing__app-01=NONE&private__app-01=yes&tags__app-01=yes"
            dispatch("POST", f"/projects/{pid}/launch", auth, body, "http")
            saved = json.loads(store.get_project(pid)["plan_json"])["servers"][0]
            self.assertEqual(saved["instance_type"], "t3.large")
            self.assertEqual(saved["launch"], {"disposition": "STOPPED", "copy_private_ip": True, "copy_tags": True, "boot_mode": "UEFI", "rightsizing": "NONE"})
            self.assertEqual(store.get_project(pid)["stage"], "plan_ready")

    def test_locked_once_a_wave_is_testing(self):
        with mock_aws():
            boto3.client("dynamodb", region_name="ap-south-1").create_table(
                TableName="migrate",
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                BillingMode="PAY_PER_REQUEST",
            )
            pid, auth = self._project(stage="replicating")
            store.save_waves(pid, [{"id": "wave-1", "name": "Wave 1", "groups": [], "servers": ["app-01"], "stage": "testing", "job_ids": []}])
            dispatch("POST", f"/projects/{pid}/launch", auth, b"type__app-01=t3.large", "http")
            self.assertIn("locked once a test or switch has started", store.get_project(pid)["last_error"])

    def test_apply_sends_size_and_launch_settings_to_mgn_and_ec2(self):
        from unittest.mock import MagicMock

        session = MagicMock()
        mgn = session.client.return_value
        ec2 = session.client.return_value
        mgn.get_launch_configuration.return_value = {"ec2LaunchTemplateID": "lt-1"}
        plan = {"servers": [{"hostname": "app-01", "instance_type": "t3.large", "launch": {"disposition": "STOPPED", "copy_private_ip": True, "copy_tags": False, "boot_mode": "UEFI", "rightsizing": "NONE"}}]}
        matched = [{"hostname": "app-01", "source_id": "s-1"}]
        with patch("app.aws_ops._session", return_value=session):
            aws_ops.apply_launch_settings({"pk": PROJECT_ID, "region": "ap-south-1"}, plan, matched)
        ec2.create_launch_template_version.assert_called_once()
        self.assertEqual(ec2.create_launch_template_version.call_args.kwargs["LaunchTemplateData"], {"InstanceType": "t3.large"})
        mgn.update_launch_configuration.assert_called_once_with(
            sourceServerID="s-1", launchDisposition="STOPPED", targetInstanceTypeRightSizingMethod="NONE",
            copyPrivateIp=True, copyTags=False, bootMode="UEFI",
        )
