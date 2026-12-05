"""Create the landing zone in the client's account.

The Lambda role assumes the role the client saved on the project. It never
creates the VPC in the tool account.
"""

from __future__ import annotations

import json
import os

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from app.planner import DEFAULT_LAUNCH
from app.progress import copy_percent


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


def live_status(project, hostnames: list[str]) -> dict:
    """Copy and lifecycle numbers per server, for the progress page. Read-only."""
    matched, missing = _find_sources(project, hostnames)
    status = {
        item["hostname"]: {
            "copy_pct": item["copy_pct"],
            "lifecycle_state": item["lifecycle_state"],
            "replication_state": item["replication_state"],
        }
        for item in matched
    }
    for host in missing:
        status[host] = {"copy_pct": 0.0, "lifecycle_state": "", "replication_state": ""}
    return status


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
                "copy_pct": copy_percent(source.get("dataReplicationInfo")),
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


def registered_sources(project, hostnames: list[str]) -> list[dict]:
    """Only the servers MGN already knows about. Used when settings change before replication starts."""
    matched, _missing = _find_sources(project, hostnames)
    return matched


def apply_launch_settings(project, plan: dict, matched: list[dict]) -> None:
    """Send each server's instance type and launch settings to MGN and to its EC2 launch template."""
    session = _session(project)
    mgn = session.client("mgn")
    ec2 = session.client("ec2")
    servers = {server["hostname"]: server for server in plan["servers"]}
    try:
        for source in matched:
            server = servers.get(source["hostname"])
            if not server:
                continue
            launch = {**DEFAULT_LAUNCH, **(server.get("launch") or {})}
            current = mgn.get_launch_configuration(sourceServerID=source["source_id"])
            template_id = current.get("ec2LaunchTemplateID")
            if template_id and server.get("instance_type"):
                ec2.create_launch_template_version(
                    LaunchTemplateId=template_id,
                    SourceVersion="$Latest",
                    LaunchTemplateData={"InstanceType": server["instance_type"]},
                )
            mgn.update_launch_configuration(
                sourceServerID=source["source_id"],
                launchDisposition=launch["disposition"],
                targetInstanceTypeRightSizingMethod=launch["rightsizing"],
                copyPrivateIp=bool(launch["copy_private_ip"]),
                copyTags=bool(launch["copy_tags"]),
                bootMode=launch["boot_mode"],
            )
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc


def _tags(project, wave_id: str) -> dict:
    return {"MigrateProjectId": project["pk"], "MigrateWave": wave_id}


def start_test(project, plan: dict, hostnames: list[str], wave_id: str) -> str:
    matched = _ready_sources(project, hostnames)
    apply_launch_settings(project, plan, matched)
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


def remove_migration(project, network: dict, servers: list) -> None:
    """Remove the AWS resources this migration created.

    A VPC the client already owned is left in place. The Application Migration
    Service roles for the whole account are left in place too.
    """
    session = _session(project)
    ec2 = session.client("ec2")
    mgn = session.client("mgn")
    sources = _sources_for_hosts(project, [server["hostname"] for server in servers])
    templates = _source_launch_templates(ec2, mgn, sources)
    instance_ids = _instance_ids(ec2, mgn, project, network, sources)
    volumes = _volume_ids(ec2, instance_ids)
    _terminate(ec2, instance_ids)
    _drop_sources(mgn, sources)
    _delete_jobs(mgn, _wave_job_ids(project))
    leftover = _instance_ids(ec2, mgn, project, network, [])
    volumes.update(_volume_ids(ec2, leftover))
    _terminate(ec2, leftover)
    _delete_snapshots(ec2, volumes, {source["sourceServerID"] for source in sources})
    _delete_volumes(ec2, volumes)
    _delete_launch_templates(ec2, templates)
    _delete_replication_template_if_ours(mgn, network)
    if network.get("mode") == "existing":
        _delete_app_group(ec2, network.get("security_group_id") or "")
        return
    vpc_id = network.get("vpc_id") or ""
    if vpc_id:
        _delete_created_vpc(ec2, project, vpc_id)


def _sources_for_hosts(project, hostnames: list[str]) -> list[dict]:
    wanted = {str(name).lower() for name in hostnames}
    if not wanted:
        return []
    matched = []
    for source in _sources_or_empty(project):
        hints = source.get("sourceProperties", {}).get("identificationHints", {})
        hostname = (hints.get("hostname") or hints.get("fqdn") or "").split(".")[0].lower()
        if hostname in wanted:
            matched.append(source)
    return matched


def _sources_or_empty(project) -> list[dict]:
    try:
        return _sources(project)
    except AwsOpError as exc:
        if "not initialized" in str(exc).lower():
            return []
        raise


def _wave_job_ids(project) -> list[str]:
    found = []
    for wave in json.loads(project.get("waves_json") or "[]"):
        for job_id in wave.get("job_ids") or []:
            if job_id and job_id not in found:
                found.append(job_id)
    return found


def _instance_ids(ec2, mgn, project, network: dict, sources: list[dict]) -> list[str]:
    found = set()
    for source in sources:
        launched = (source.get("lifeCycle") or {}).get("launchedInstance") or {}
        if launched.get("ec2InstanceID"):
            found.add(launched["ec2InstanceID"])
    found.update(_instances_from_jobs(mgn, _wave_job_ids(project)))
    found.update(
        _described_instances(ec2, [{"Name": "tag:MigrateProjectId", "Values": [project["pk"]]}])
    )
    vpc_id = network.get("vpc_id") or ""
    if network.get("mode") != "existing" and vpc_id:
        found.update(_described_instances(ec2, [{"Name": "vpc-id", "Values": [vpc_id]}]))
    return sorted(found)


def _instances_from_jobs(mgn, job_ids: list[str]) -> set[str]:
    found = set()
    for job_id in job_ids:
        try:
            items = mgn.describe_jobs(filters={"jobIDs": [job_id]}).get("items", [])
        except ClientError:
            continue
        for job in items:
            for server in job.get("participatingServers") or []:
                instance_id = server.get("launchedEc2InstanceID") or ""
                if instance_id:
                    found.add(instance_id)
    return found


def _described_instances(ec2, filters: list[dict]) -> set[str]:
    found = set()
    token = None
    while True:
        kwargs = {"Filters": filters}
        if token:
            kwargs["NextToken"] = token
        page = ec2.describe_instances(**kwargs)
        for reservation in page.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                if instance["State"]["Name"] not in {"terminated", "shutting-down"}:
                    found.add(instance["InstanceId"])
        token = page.get("NextToken")
        if not token:
            return found


def _terminate(ec2, instance_ids: list[str]) -> None:
    if not instance_ids:
        return
    try:
        ec2.terminate_instances(InstanceIds=instance_ids)
        ec2.get_waiter("instance_terminated").wait(
            InstanceIds=instance_ids, WaiterConfig={"Delay": 1, "MaxAttempts": 40}
        )
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc


def _drop_sources(mgn, sources: list[dict]) -> None:
    for source in sources:
        source_id = source["sourceServerID"]
        for call in (
            lambda source_id=source_id: mgn.finalize_cutover(sourceServerID=source_id),
            lambda source_id=source_id: mgn.disconnect_from_service(sourceServerID=source_id),
            lambda source_id=source_id: mgn.mark_as_archived(sourceServerID=source_id),
        ):
            _ignore(call, {"ConflictException", "UninitializedAccountException", "ResourceNotFoundException", "ValidationException"})
        try:
            mgn.delete_source_server(sourceServerID=source_id)
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in {"ResourceNotFoundException", "UninitializedAccountException"}:
                raise _client_error(exc) from exc


def _delete_jobs(mgn, job_ids: list[str]) -> None:
    for job_id in job_ids:
        _ignore(
            lambda job_id=job_id: mgn.delete_job(jobID=job_id),
            {"ResourceNotFoundException", "UninitializedAccountException", "ValidationException"},
        )


def _volume_ids(ec2, instance_ids: list[str]) -> set[str]:
    found = set()
    for instance_id in instance_ids:
        try:
            described = ec2.describe_instances(InstanceIds=[instance_id])
        except ClientError:
            continue
        for reservation in described.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                for mapping in instance.get("BlockDeviceMappings") or []:
                    volume_id = (mapping.get("Ebs") or {}).get("VolumeId") or ""
                    if isinstance(volume_id, str) and volume_id:
                        found.add(volume_id)
    return found


def _source_launch_templates(ec2, mgn, sources: list[dict]) -> list[str]:
    """Per-server launch templates. The account-wide MGN template is shared, so it stays."""
    found = []
    for source in sources:
        try:
            launch = mgn.get_launch_configuration(sourceServerID=source["sourceServerID"])
        except ClientError:
            continue
        if not isinstance(launch, dict):
            continue
        template_id = launch.get("ec2LaunchTemplateID") or ""
        if not isinstance(template_id, str) or not template_id or template_id in found:
            continue
        try:
            described = ec2.describe_launch_templates(LaunchTemplateIds=[template_id])
            name = described["LaunchTemplates"][0].get("LaunchTemplateName") or ""
        except ClientError:
            continue
        if "account_level" in name:
            continue
        found.append(template_id)
    return found


def _delete_snapshots(ec2, volume_ids: set[str], source_ids: set[str]) -> None:
    if not volume_ids and not source_ids:
        return
    try:
        snapshots = ec2.describe_snapshots(OwnerIds=["self"]).get("Snapshots", [])
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc
    for snapshot in snapshots:
        blob = " ".join(
            [snapshot.get("Description") or ""]
            + [tag.get("Value") or "" for tag in snapshot.get("Tags") or []]
        )
        if snapshot.get("VolumeId") not in volume_ids and not any(source_id in blob for source_id in source_ids):
            continue
        _ignore(
            lambda snapshot=snapshot: ec2.delete_snapshot(SnapshotId=snapshot["SnapshotId"]),
            {"InvalidSnapshot.NotFound", "InvalidSnapshot.InUse"},
        )


def _delete_volumes(ec2, volume_ids: set[str]) -> None:
    for volume_id in volume_ids:
        _ignore(
            lambda volume_id=volume_id: ec2.delete_volume(VolumeId=volume_id),
            {"InvalidVolume.NotFound", "VolumeInUse"},
        )


def _delete_launch_templates(ec2, template_ids: list[str]) -> None:
    for template_id in template_ids:
        _ignore(
            lambda template_id=template_id: ec2.delete_launch_template(LaunchTemplateId=template_id),
            {"InvalidLaunchTemplateId.NotFound", "InvalidLaunchTemplateId.NotFoundException"},
        )


def _delete_replication_template_if_ours(mgn, network: dict) -> None:
    """Drop the replication template only when it points at this migration and no sources remain."""
    subnet_id = network.get("subnet_id") or ""
    if not subnet_id:
        return
    try:
        described = mgn.describe_replication_configuration_templates()
        remaining = mgn.describe_source_servers()
    except ClientError:
        return
    if not isinstance(described, dict) or not isinstance(remaining, dict):
        return
    if remaining.get("items"):
        return
    for item in described.get("items") or []:
        if item.get("stagingAreaSubnetId") != subnet_id:
            continue
        template_id = item.get("replicationConfigurationTemplateID") or ""
        if not template_id:
            continue
        _ignore(
            lambda template_id=template_id: mgn.delete_replication_configuration_template(
                replicationConfigurationTemplateID=template_id
            ),
            {"ResourceNotFoundException", "UninitializedAccountException", "ConflictException"},
        )


def _delete_app_group(ec2, group_id: str) -> None:
    if not group_id:
        return
    try:
        group = ec2.describe_security_groups(GroupIds=[group_id])["SecurityGroups"][0]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "InvalidGroup.NotFound":
            return
        raise _client_error(exc) from exc
    if group["GroupName"] != "migrate-app":
        return
    try:
        ec2.delete_security_group(GroupId=group_id)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "DependencyViolation":
            raise AwsOpError(
                "The migrate-app security group is still in use, so nothing further was removed."
            ) from exc
        raise _client_error(exc) from exc


def _delete_created_vpc(ec2, project, vpc_id: str) -> None:
    try:
        found = ec2.describe_vpcs(VpcIds=[vpc_id])["Vpcs"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "InvalidVpcID.NotFound":
            return
        raise _client_error(exc) from exc
    if not found:
        return
    vpc = found[0]
    tags = {tag["Key"]: tag["Value"] for tag in vpc.get("Tags") or []}
    if vpc.get("IsDefault") or tags.get("MigrateProjectId") != project["pk"]:
        raise AwsOpError("The network was not created for this migration, so it was left in place.")
    try:
        for interface in ec2.describe_network_interfaces(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["NetworkInterfaces"]:
            if interface.get("Status") != "available":
                continue
            interface_id = interface["NetworkInterfaceId"]
            _ignore(
                lambda interface_id=interface_id: ec2.delete_network_interface(NetworkInterfaceId=interface_id),
                {"InvalidNetworkInterfaceID.NotFound", "InvalidParameterValue"},
            )
        for group in ec2.describe_security_groups(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["SecurityGroups"]:
            if group["GroupName"] == "default":
                continue
            ec2.delete_security_group(GroupId=group["GroupId"])
        for subnet in ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["Subnets"]:
            ec2.delete_subnet(SubnetId=subnet["SubnetId"])
        for gateway in ec2.describe_internet_gateways(
            Filters=[{"Name": "attachment.vpc-id", "Values": [vpc_id]}]
        )["InternetGateways"]:
            ec2.detach_internet_gateway(InternetGatewayId=gateway["InternetGatewayId"], VpcId=vpc_id)
            ec2.delete_internet_gateway(InternetGatewayId=gateway["InternetGatewayId"])
        for table in ec2.describe_route_tables(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["RouteTables"]:
            if any(association.get("Main") for association in table.get("Associations", [])):
                continue
            ec2.delete_route_table(RouteTableId=table["RouteTableId"])
        ec2.delete_vpc(VpcId=vpc_id)
    except (ClientError, BotoCoreError) as exc:
        raise _client_error(exc) from exc


def _ignore(call, codes: set[str]) -> None:
    try:
        call()
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in codes:
            raise _client_error(exc) from exc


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
