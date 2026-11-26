"""Create the landing zone in the client's account.

The Lambda role assumes the role the client saved on the project. It never
creates the VPC in the tool account.
"""

from __future__ import annotations

import json
import os

import boto3
from botocore.exceptions import BotoCoreError, ClientError


class AwsOpError(Exception):
    pass


SIMULATOR_ACCOUNT = "123456789012"


def tool_account_id() -> str:
    chosen = os.environ.get("TOOL_ACCOUNT_ID", "").strip()
    if chosen.isdigit() and len(chosen) == 12 and chosen != SIMULATOR_ACCOUNT:
        return chosen
    try:
        account = boto3.client("sts").get_caller_identity()["Account"]
    except (ClientError, BotoCoreError) as exc:
        raise AwsOpError(str(exc)) from exc
    if account == SIMULATOR_ACCOUNT:
        raise AwsOpError(
            "This console is using the local simulator account 123456789012. "
            "Set TOOL_ACCOUNT_ID to the 12 digit account that will host the tool."
        )
    return account


def _session(project):
    role_arn = (project.get("role_arn") or "").strip()
    if not role_arn:
        raise AwsOpError("Save the client's role ARN first. Resources are created only in that account.")
    region = project["region"]
    try:
        assumed = boto3.client("sts").assume_role(
            RoleArn=role_arn,
            RoleSessionName=f"migrate-{project['pk']}"[:64],
            ExternalId=project["pk"],
        )
    except (ClientError, BotoCoreError) as exc:
        raise AwsOpError(str(exc)) from exc
    creds = assumed["Credentials"]
    return boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region,
    )


def _client_error(exc: Exception) -> AwsOpError:
    if isinstance(exc, ClientError):
        message = exc.response.get("Error", {}).get("Message") or str(exc)
        return AwsOpError(message)
    return AwsOpError(str(exc))


def ensure_network(project, plan: dict, setup: dict | None = None) -> dict:
    setup = setup or {}
    if setup.get("network_mode") == "existing":
        return _existing_network(project, plan, setup)
    session = _session(project)
    ec2 = session.client("ec2")
    tag = project["pk"]
    try:
        found = ec2.describe_vpcs(Filters=[{"Name": "tag:MigrateProjectId", "Values": [tag]}])
        if found["Vpcs"]:
            vpc_id = found["Vpcs"][0]["VpcId"]
            subnets = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])
            groups = ec2.describe_security_groups(
                Filters=[
                    {"Name": "vpc-id", "Values": [vpc_id]},
                    {"Name": "group-name", "Values": ["migrate-app"]},
                ]
            )
            return {
                "mode": "new",
                "vpc_id": vpc_id,
                "subnet_id": subnets["Subnets"][0]["SubnetId"],
                "security_group_id": groups["SecurityGroups"][0]["GroupId"],
            }

        vpc_id = ec2.create_vpc(CidrBlock=plan["network"]["cidr"])["Vpc"]["VpcId"]
        ec2.create_tags(
            Resources=[vpc_id],
            Tags=[
                {"Key": "Name", "Value": f"migrate-{project['name']}"},
                {"Key": "MigrateProjectId", "Value": tag},
            ],
        )
        ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsSupport={"Value": True})
        ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsHostnames={"Value": True})
        gateway_id = ec2.create_internet_gateway()["InternetGateway"]["InternetGatewayId"]
        ec2.attach_internet_gateway(InternetGatewayId=gateway_id, VpcId=vpc_id)
        subnet_id = ec2.create_subnet(VpcId=vpc_id, CidrBlock=plan["network"]["subnet"])["Subnet"]["SubnetId"]
        ec2.modify_subnet_attribute(SubnetId=subnet_id, MapPublicIpOnLaunch={"Value": True})
        route_table_id = ec2.create_route_table(VpcId=vpc_id)["RouteTable"]["RouteTableId"]
        ec2.create_route(RouteTableId=route_table_id, DestinationCidrBlock="0.0.0.0/0", GatewayId=gateway_id)
        ec2.associate_route_table(RouteTableId=route_table_id, SubnetId=subnet_id)
        group_id = ec2.create_security_group(
            GroupName="migrate-app",
            Description="Ports discovered on the source servers",
            VpcId=vpc_id,
        )["GroupId"]
        for port in plan["app_ports"]:
            ec2.authorize_security_group_ingress(
                GroupId=group_id,
                IpProtocol="tcp",
                FromPort=int(port),
                ToPort=int(port),
                CidrIp="0.0.0.0/0",
            )
        return {"mode": "new", "vpc_id": vpc_id, "subnet_id": subnet_id, "security_group_id": group_id}
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc


def _existing_network(project, plan: dict, setup: dict) -> dict:
    """Use the client's own VPC and subnet. Nothing new is routed to the internet; the app ports open only to the on-premises network."""
    vpc_id = setup.get("vpc_id") or ""
    subnet_id = setup.get("subnet_id") or ""
    onprem = setup.get("onprem_cidr") or ""
    if not (vpc_id and subnet_id and onprem):
        raise AwsOpError("Enter the VPC, the subnet, and the on-premises network before creating the network.")
    ec2 = _session(project).client("ec2")
    try:
        subnet = ec2.describe_subnets(SubnetIds=[subnet_id])["Subnets"][0]
        if subnet["VpcId"] != vpc_id:
            raise AwsOpError(f"Subnet {subnet_id} is in {subnet['VpcId']}, not in {vpc_id}.")
        groups = ec2.describe_security_groups(
            Filters=[
                {"Name": "vpc-id", "Values": [vpc_id]},
                {"Name": "group-name", "Values": ["migrate-app"]},
            ]
        )["SecurityGroups"]
        if groups:
            group_id = groups[0]["GroupId"]
        else:
            group_id = ec2.create_security_group(
                GroupName="migrate-app",
                Description="Application ports for migrated servers, open to the on-premises network only",
                VpcId=vpc_id,
            )["GroupId"]
        for port in plan["app_ports"]:
            try:
                ec2.authorize_security_group_ingress(
                    GroupId=group_id,
                    IpProtocol="tcp",
                    FromPort=int(port),
                    ToPort=int(port),
                    CidrIp=onprem,
                )
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "InvalidPermission.Duplicate":
                    raise
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc
    return {
        "mode": "existing",
        "vpc_id": vpc_id,
        "subnet_id": subnet_id,
        "security_group_id": group_id,
    }


def _trust(principal: str, actions: list[str] | str, condition: dict | None = None) -> str:
    statement = {"Effect": "Allow", "Principal": {"Service": principal}, "Action": actions}
    if condition:
        statement["Condition"] = condition
    return json.dumps({"Version": "2012-10-17", "Statement": [statement]})


# These roles must exist before MGN can create its instance profiles.
MGN_ROLES = (
    ("AWSApplicationMigrationReplicationServerRole", "ec2.amazonaws.com", "sts:AssumeRole", None, ("service-role/AWSApplicationMigrationReplicationServerPolicy",)),
    ("AWSApplicationMigrationConversionServerRole", "ec2.amazonaws.com", "sts:AssumeRole", None, ("service-role/AWSApplicationMigrationConversionServerPolicy",)),
    ("AWSApplicationMigrationMGHRole", "mgn.amazonaws.com", "sts:AssumeRole", None, ("service-role/AWSApplicationMigrationMGHAccess",)),
    (
        "AWSApplicationMigrationLaunchInstanceWithDrsRole",
        "ec2.amazonaws.com",
        "sts:AssumeRole",
        None,
        ("AmazonSSMManagedInstanceCore", "service-role/AWSElasticDisasterRecoveryEc2InstancePolicy"),
    ),
    ("AWSApplicationMigrationLaunchInstanceWithSsmRole", "ec2.amazonaws.com", "sts:AssumeRole", None, ("AmazonSSMManagedInstanceCore",)),
    ("AWSApplicationMigrationFsxProxyRole", "mgn.amazonaws.com", "sts:AssumeRole", None, ("service-role/AWSApplicationMigrationFSxProxyPolicy",)),
    ("AWSApplicationMigrationFsxProxyLinkRole", "mgn.amazonaws.com", "sts:AssumeRole", None, ("service-role/AWSApplicationMigrationFSxProxyVPCPolicy",)),
    (
        "AWSApplicationMigrationAgentRole",
        "mgn.amazonaws.com",
        ["sts:AssumeRole", "sts:SetSourceIdentity"],
        {"StringLike": {"sts:SourceIdentity": "s-*"}},
        ("service-role/AWSApplicationMigrationAgentPolicy_v2",),
    ),
)


def _policy_arn(name: str) -> str:
    return f"arn:aws:iam::aws:policy/{name}"


def _attach_managed_policy(iam, role_name: str, policy_name: str) -> None:
    candidates = [_policy_arn(policy_name)]
    if policy_name.startswith("service-role/"):
        candidates.append(_policy_arn(policy_name.split("/", 1)[1]))
    else:
        candidates.append(_policy_arn(f"service-role/{policy_name}"))
    last = None
    for arn in candidates:
        try:
            iam.attach_role_policy(RoleName=role_name, PolicyArn=arn)
            return
        except ClientError as exc:
            last = exc
            if exc.response["Error"]["Code"] not in {"NoSuchEntity", "NoSuchEntityException"}:
                raise
    raise _client_error(last)


def _ensure_mgn_roles(session, account_id: str) -> None:
    iam = session.client("iam")
    for name, principal, action, condition, policies in MGN_ROLES:
        trust_condition = dict(condition) if condition else None
        if name == "AWSApplicationMigrationAgentRole":
            trust_condition = {
                "StringLike": {"sts:SourceIdentity": "s-*", "aws:SourceAccount": account_id},
            }
        document = _trust(principal, action, trust_condition)
        try:
            iam.get_role(RoleName=name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
            iam.create_role(
                RoleName=name,
                Path="/service-role/",
                AssumeRolePolicyDocument=document,
                Description="Required by Application Migration Service",
            )
        for policy in policies:
            _attach_managed_policy(iam, name, policy)


def _replication_templates(mgn) -> list:
    try:
        return mgn.describe_replication_configuration_templates().get("items", [])
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UninitializedAccountException":
            raise
        return []


def _ensure_launch_template(mgn) -> None:
    try:
        existing = mgn.describe_launch_configuration_templates().get("items", [])
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UninitializedAccountException":
            raise
        existing = []
    if not existing:
        mgn.create_launch_configuration_template()


def prepare_replication(project, network: dict) -> None:
    session = _session(project)
    mgn = session.client("mgn")
    private = network.get("mode") == "existing"
    routing = "PRIVATE_IP" if private else "PUBLIC_IP"
    public_ip = not private
    try:
        _ensure_mgn_roles(session, project["account_id"])
        try:
            mgn.initialize_service()
        except ClientError as exc:
            message = str(exc).lower()
            if "already" not in message:
                raise
        templates = _replication_templates(mgn)
        if not templates:
            mgn.create_replication_configuration_template(
                associateDefaultSecurityGroup=True,
                bandwidthThrottling=0,
                createPublicIP=public_ip,
                dataPlaneRouting=routing,
                defaultLargeStagingDiskType="GP3",
                ebsEncryption="DEFAULT",
                replicationServerInstanceType="t3.small",
                replicationServersSecurityGroupsIDs=[network["security_group_id"]],
                stagingAreaSubnetId=network["subnet_id"],
                stagingAreaTags={"MigrateProjectId": project["pk"]},
                useDedicatedReplicationServer=False,
            )
        else:
            current = templates[0]
            mgn.update_replication_configuration_template(
                replicationConfigurationTemplateID=current["replicationConfigurationTemplateID"],
                associateDefaultSecurityGroup=current.get("associateDefaultSecurityGroup", True),
                bandwidthThrottling=current.get("bandwidthThrottling", 0),
                createPublicIP=public_ip,
                dataPlaneRouting=routing,
                defaultLargeStagingDiskType=current.get("defaultLargeStagingDiskType", "GP3"),
                ebsEncryption=current.get("ebsEncryption", "DEFAULT"),
                replicationServerInstanceType=current.get("replicationServerInstanceType", "t3.small"),
                replicationServersSecurityGroupsIDs=current.get("replicationServersSecurityGroupsIDs")
                or [network["security_group_id"]],
                stagingAreaSubnetId=network["subnet_id"],
                useDedicatedReplicationServer=current.get("useDedicatedReplicationServer", False),
            )
        _ensure_launch_template(mgn)
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc


def _installer_url(region: str, system: str) -> str:
    folder = "windows" if system == "windows" else "linux"
    name = (
        "AwsReplicationWindowsInstaller.exe"
        if system == "windows"
        else "aws-replication-installer-init"
    )
    return (
        f"https://aws-application-migration-service-{region}.s3.{region}.amazonaws.com"
        f"/latest/{folder}/{name}"
    )


def linux_replication_command(region: str) -> str:
    url = _installer_url(region, "linux")
    return (
        f"wget -O ./aws-replication-installer-init {url}\n"
        "chmod +x ./aws-replication-installer-init\n"
        f"sudo ./aws-replication-installer-init --region {region} --no-prompt"
    )


def windows_replication_command(region: str) -> str:
    url = _installer_url(region, "windows")
    return (
        "Set-Location $env:TEMP\n"
        f'Invoke-WebRequest -Uri "{url}" -OutFile AwsReplicationWindowsInstaller.exe\n'
        f".\\AwsReplicationWindowsInstaller.exe --region {region} --no-prompt"
    )


def replication_command(region: str) -> str:
    return linux_replication_command(region)


def classify_os(os_name: str) -> str:
    """windows, linux, mac, or unknown. Ubuntu reports a Linux platform name."""
    lowered = (os_name or "").strip().lower()
    if not lowered:
        return "unknown"
    if "windows" in lowered:
        return "windows"
    if "darwin" in lowered or "macos" in lowered:
        return "mac"
    return "linux"


def replication_commands(region: str, servers: list[dict]) -> list[dict]:
    """One installer per operating system that Amazon can copy."""
    windows: list[str] = []
    linux: list[str] = []
    mac: list[str] = []
    unknown: list[str] = []
    for server in servers:
        name = server.get("hostname") or "this server"
        kind = classify_os(server.get("os_name") or "")
        if kind == "windows":
            windows.append(name)
        elif kind == "mac":
            mac.append(name)
        elif kind == "linux":
            linux.append(name)
        else:
            unknown.append(name)
    note = ""
    if unknown:
        note = " Operating system was not reported for " + ", ".join(unknown) + "."
    commands: list[dict] = []
    if windows or unknown or not servers:
        who = _host_phrase(windows, "each Windows server")
        verb = "runs" if len(windows) == 1 else "run"
        if windows:
            label = f"{who} {verb} Windows. Open PowerShell as Administrator.{note}"
        else:
            label = f"If the server is Windows, open PowerShell as Administrator.{note}"
        commands.append({"label": label, "command": windows_replication_command(region)})
    if linux or unknown or not servers:
        who = _host_phrase(linux, "each Linux server")
        verb = "runs" if len(linux) == 1 else "run"
        if linux:
            label = f"{who} {verb} Linux. Run this in a terminal.{note}"
        else:
            label = f"If the server is Linux, run this in a terminal.{note}"
        commands.append({"label": label, "command": linux_replication_command(region)})
    if mac:
        who = _host_phrase(mac, "This server")
        commands.append(
            {
                "label": f"{who} cannot be copied. Amazon's replication agent runs on Windows and Linux only.",
                "command": "",
            }
        )
    return commands


def _host_phrase(names: list[str], fallback: str) -> str:
    if not names:
        return fallback
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return ", ".join(names[:-1]) + f", and {names[-1]}"


def _sources(project) -> list[dict]:
    try:
        items = []
        token = None
        client = _session(project).client("mgn")
        while True:
            kwargs = {"maxResults": 50}
            if token:
                kwargs["nextToken"] = token
            page = client.describe_source_servers(**kwargs)
            items.extend(page.get("items", []))
            token = page.get("nextToken")
            if not token:
                return items
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc


def servers_for_replication(servers: list) -> list:
    """Macs have no replication agent, so they must not block the other servers."""
    return [server for server in servers if classify_os(server.get("os_name") or "") != "mac"]


def _find_sources(project, hostnames) -> tuple[list[dict], list[str]]:
    """Source servers in MGN for these hostnames, and the hostnames MGN has not seen yet."""
    wanted = {str(name).lower() for name in hostnames}
    matched = []
    found = set()
    for source in _sources(project):
        if source.get("isArchived"):
            continue
        hints = source.get("sourceProperties", {}).get("identificationHints", {})
        hostname = (hints.get("hostname") or hints.get("fqdn") or "").split(".")[0].lower()
        if hostname not in wanted:
            continue
        found.add(hostname)
        matched.append(
            {
                "hostname": hostname,
                "source_id": source["sourceServerID"],
                "replication_state": source.get("dataReplicationInfo", {}).get("dataReplicationState", ""),
                "lifecycle_state": source.get("lifeCycle", {}).get("state", ""),
                "tested": bool(source.get("lifeCycle", {}).get("lastTest", {}).get("initiated")),
                "test_finalized": bool(source.get("lifeCycle", {}).get("lastTest", {}).get("finalized")),
            }
        )
    return matched, sorted(wanted - found)


def _not_registered(names: list[str]) -> AwsOpError:
    return AwsOpError(
        "The replication agent has not registered these servers yet: "
        f"{', '.join(names)}. Run the replication command on each of them, then refresh."
    )


def match_sources(project, servers: list) -> list[dict]:
    eligible = servers_for_replication(servers)
    if servers and not eligible:
        raise AwsOpError(
            "None of these servers can be copied. Amazon's replication agent runs on Windows and Linux only."
        )
    matched, missing = _find_sources(project, [server["hostname"] for server in eligible])
    if missing:
        raise _not_registered(missing)
    return matched


def _ready_sources(project, hostnames) -> list[dict]:
    """Servers in one wave, only if every one of them is replicating continuously."""
    if not hostnames:
        raise AwsOpError("This wave has no servers that can be copied.")
    matched, missing = _find_sources(project, hostnames)
    if missing:
        raise _not_registered(missing)
    stalled = [item for item in matched if item["replication_state"] != "CONTINUOUS"]
    if stalled:
        names = ", ".join(f"{item['hostname']} ({item['replication_state'] or 'no state yet'})" for item in stalled)
        raise AwsOpError(f"Not ready. Wait until every server in this wave shows Continuous replication: {names}.")
    return matched


def require_ready_for_cutover(project, hostnames: list[str]) -> None:
    """MGN only starts a cutover when the test is finished (lifecycle READY_FOR_CUTOVER).

    The test is finished in the MGN console. This tool cannot do it through the API, so it says so.
    """
    matched, missing = _find_sources(project, hostnames)
    if missing:
        raise _not_registered(missing)
    waiting = [item for item in matched if item["lifecycle_state"] != "READY_FOR_CUTOVER"]
    if waiting:
        names = ", ".join(f"{item['hostname']} ({item['lifecycle_state'] or 'no state'})" for item in waiting)
        raise AwsOpError(
            f"MGN has not finished the test yet: {names}. In the MGN console, open each server and finish its "
            "test so it shows Ready for cutover. Then come back here and continue."
        )


def _apply_instance_types(project, plan: dict, matched: list[dict]) -> None:
    session = _session(project)
    mgn = session.client("mgn")
    ec2 = session.client("ec2")
    sizes = {server["hostname"]: server["instance_type"] for server in plan["servers"]}
    try:
        for source in matched:
            instance_type = sizes.get(source["hostname"])
            if not instance_type:
                continue
            launch = mgn.get_launch_configuration(sourceServerID=source["source_id"])
            template_id = launch.get("ec2LaunchTemplateID")
            if template_id:
                ec2.create_launch_template_version(
                    LaunchTemplateId=template_id,
                    SourceVersion="$Latest",
                    LaunchTemplateData={"InstanceType": instance_type},
                )
            mgn.update_launch_configuration(
                sourceServerID=source["source_id"],
                targetInstanceTypeRightSizingMethod="NONE",
            )
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc


def _tags(project, wave_id: str) -> dict:
    return {"MigrateProjectId": project["pk"], "MigrateWave": wave_id}


def start_test(project, plan: dict, hostnames: list[str], wave_id: str) -> str:
    matched = _ready_sources(project, hostnames)
    _apply_instance_types(project, plan, matched)
    try:
        job = _session(project).client("mgn").start_test(
            sourceServerIDs=[item["source_id"] for item in matched],
            tags=_tags(project, wave_id),
        )
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc
    return job.get("job", {}).get("jobID", "")


def start_cutover(project, hostnames: list[str], wave_id: str) -> str:
    matched = _ready_sources(project, hostnames)
    require_ready_for_cutover(project, hostnames)
    try:
        job = _session(project).client("mgn").start_cutover(
            sourceServerIDs=[item["source_id"] for item in matched],
            tags=_tags(project, wave_id),
        )
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc
    return job.get("job", {}).get("jobID", "")


def _each_source(project, hostnames: list[str], call, verb: str) -> int:
    """Run one MGN call per server in the wave. Stops at the first failure and says how far it got."""
    matched, missing = _find_sources(project, hostnames)
    if missing:
        raise _not_registered(missing)
    mgn = _session(project).client("mgn")
    done = 0
    for item in matched:
        try:
            call(mgn, item["source_id"])
        except (ClientError, BotoCoreError) as exc:
            message = _client_error(exc)
            raise AwsOpError(
                f"{verb.capitalize()} {done} of {len(matched)} servers, then stopped at {item['hostname']}. {message} "
                f"Fix the cause and try again. Servers already done stay done."
            ) from exc
        done += 1
    return done


def finish_wave(project, hostnames: list[str]) -> int:
    """End replication for these servers. After this, MGN cannot roll them back."""
    return _each_source(
        project,
        hostnames,
        lambda mgn, source_id: mgn.finalize_cutover(sourceServerID=source_id),
        "finished",
    )


def archive_wave(project, hostnames: list[str]) -> int:
    """Mark the source servers archived in MGN. Only after the wave is finished."""
    return _each_source(
        project,
        hostnames,
        lambda mgn, source_id: mgn.mark_as_archived(sourceServerID=source_id),
        "archived",
    )


def test_status(project, hostnames: list[str], job_ids: list[str]) -> dict:
    """What MGN reports about this wave's test. It does not judge the application; that is the sign-off."""
    matched, missing = _find_sources(project, hostnames)
    try:
        mgn = _session(project).client("mgn")
        jobs = []
        for job_id in job_ids:
            items = mgn.describe_jobs(filters={"jobIDs": [job_id]}).get("items", [])
            jobs.append({"job_id": job_id, "status": items[0].get("status", "UNKNOWN") if items else "NOT_FOUND"})
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc
    servers = [
        {
            "hostname": item["hostname"],
            "state": item["lifecycle_state"],
            "tested": item["tested"],
            "test_finalized": item["test_finalized"],
        }
        for item in matched
    ]
    return {"servers": servers, "missing": missing, "jobs": jobs}
