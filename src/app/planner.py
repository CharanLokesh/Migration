"""Build the launch plan from the servers that have checked in."""

from __future__ import annotations

INSTANCE_TYPES = (
    ("t3.small", 2, 2),
    ("t3.medium", 2, 4),
    ("t3.large", 2, 8),
    ("t3.xlarge", 4, 16),
    ("m6i.2xlarge", 8, 32),
    ("m6i.4xlarge", 16, 64),
    ("m6i.8xlarge", 32, 128),
    ("m6i.12xlarge", 48, 192),
    ("m6i.16xlarge", 64, 256),
)

ADMIN_PORTS = {22, 3389, 5985, 5986}
MIN_DISCOVERY_DAYS = 14
HOURS_PER_MONTH = 730
EBS_USD_PER_GB = 0.08
MGN_STAGING_FREE_DAYS = 90
MGN_STAGING_FREE_HOURS = 2160

# Approximate Linux on-demand hourly price in us-east-1. Other regions scale it.
_HOURLY_US_EAST = {
    "t3.small": 0.0208,
    "t3.medium": 0.0416,
    "t3.large": 0.0832,
    "t3.xlarge": 0.1664,
    "m6i.2xlarge": 0.384,
    "m6i.4xlarge": 0.768,
    "m6i.8xlarge": 1.536,
    "m6i.12xlarge": 2.304,
    "m6i.16xlarge": 3.072,
}
_REGION_FACTOR = {
    "us-east-1": 1.0,
    "us-west-2": 1.0,
    "ap-south-1": 1.10,
    "eu-west-1": 1.12,
    "ap-southeast-1": 1.20,
}


def recommend_instance(cpu: int, ram_mb: int) -> str:
    ram_gb = max(1, (int(ram_mb) + 1023) // 1024)
    cpu = max(1, int(cpu))
    for name, vcpu, memory in INSTANCE_TYPES:
        if vcpu >= cpu and memory >= ram_gb:
            return name
    return INSTANCE_TYPES[-1][0]


# Regions where AWS Application Migration Service is offered, from the AWS SDK endpoint data.
MGN_REGIONS = (
    "af-south-1", "ap-east-1", "ap-east-2", "ap-northeast-1", "ap-northeast-2", "ap-northeast-3",
    "ap-south-1", "ap-south-2", "ap-southeast-1", "ap-southeast-2", "ap-southeast-3", "ap-southeast-4",
    "ap-southeast-5", "ap-southeast-6", "ap-southeast-7", "ca-central-1", "ca-west-1", "eu-central-1",
    "eu-central-2", "eu-north-1", "eu-south-1", "eu-south-2", "eu-west-1", "eu-west-2", "eu-west-3",
    "il-central-1", "me-central-1", "me-south-1", "mx-central-1", "sa-east-1", "us-east-1", "us-east-2",
    "us-west-1", "us-west-2",
)


def is_priced(region: str) -> bool:
    """A region gets a cost estimate only when its price factor has been entered."""
    return region in _REGION_FACTOR


def monthly_compute_usd(instance_type: str, region: str) -> float:
    hourly = _HOURLY_US_EAST.get(instance_type, 0)
    return round(hourly * _REGION_FACTOR[region] * HOURS_PER_MONTH, 2)


def _find(parent: dict[str, str], name: str) -> str:
    while parent[name] != name:
        parent[name] = parent[parent[name]]
        name = parent[name]
    return name


def _union(parent: dict[str, str], left: str, right: str) -> None:
    root_left, root_right = _find(parent, left), _find(parent, right)
    if root_left == root_right:
        return
    if root_left < root_right:
        parent[root_right] = root_left
    else:
        parent[root_left] = root_right


def _dependencies(servers: list[dict]) -> tuple[list[dict], list[dict]]:
    owner = {}
    parent = {}
    for server in servers:
        host = server["hostname"].lower()
        parent[host] = host
        for address in server.get("local_ips") or []:
            owner.setdefault(str(address), host)
    edges = []
    seen = set()
    for server in servers:
        source = server["hostname"].lower()
        for link in server.get("connections") or []:
            target = owner.get(str(link.get("remote_ip") or ""))
            if not target or target == source:
                continue
            try:
                port = int(link.get("remote_port"))
            except (TypeError, ValueError):
                continue
            key = (source, target, port)
            if key in seen:
                continue
            seen.add(key)
            edges.append({"source": source, "target": target, "port": port})
            _union(parent, source, target)
    edges.sort(key=lambda edge: (edge["source"], edge["target"], edge["port"]))
    groups: dict[str, list[str]] = {}
    for server in servers:
        host = server["hostname"].lower()
        groups.setdefault(_find(parent, host), []).append(host)
    ordered = sorted((sorted(members) for members in groups.values()), key=lambda members: members[0])
    move_groups = []
    for index, members in enumerate(ordered, start=1):
        inside = set(members)
        links = [
            f"{edge['source']} → {edge['target']} :{edge['port']}"
            for edge in edges
            if edge["source"] in inside and edge["target"] in inside
        ]
        move_groups.append({"name": f"Move Group {index}", "servers": members, "links": links})
    return move_groups, edges


def _costs(region: str, planned: list[dict]) -> dict:
    if not is_priced(region):
        return {
            "currency": "USD",
            "region": region,
            "servers": [],
            "total_monthly_usd": None,
            "note": "No price data for this region yet, so no estimate is shown. Use a priced region to compare costs.",
        }
    rows = []
    for server in planned:
        compute = monthly_compute_usd(server["instance_type"], region)
        storage = round(server["disk_gb"] * EBS_USD_PER_GB, 2)
        rows.append(
            {
                "hostname": server["hostname"],
                "instance_type": server["instance_type"],
                "monthly_compute_usd": compute,
                "monthly_storage_usd": storage,
                "monthly_total_usd": round(compute + storage, 2),
            }
        )
    return {
        "currency": "USD",
        "region": region,
        "hours_per_month": HOURS_PER_MONTH,
        "ebs_usd_per_gb": EBS_USD_PER_GB,
        "mgn_staging_free_days": MGN_STAGING_FREE_DAYS,
        "mgn_staging_free_hours_per_server": MGN_STAGING_FREE_HOURS,
        "servers": rows,
        "total_monthly_usd": round(sum(row["monthly_total_usd"] for row in rows), 2),
        "note": (
            "Approximate on-demand EC2 plus GP3 storage at $0.08 per GB-month. "
            "MGN replication staging is free for 90 days, about 2,160 hours, per server."
        ),
    }


# Items the operator confirms before the network is created. Each one is a lift-and-shift risk the tool cannot check itself.
CHECKLIST = (
    ("static_ip", "Servers that use fixed IP addresses have their new AWS addresses planned."),
    ("domain", "Domain membership, Active Directory and service accounts used by these servers are reviewed."),
    ("licences", "Software and OS licences that depend on hardware or IP address are confirmed for AWS."),
    ("certificates", "TLS certificates and hostnames are ready for the new addresses."),
    ("connections", "Every external connection listed in the plan is reviewed: it stays reachable from AWS, or it moves too."),
    ("network", "The AWS network can reach AWS MGN and the on-premises network (VPN, Direct Connect, or VPC endpoints)."),
    ("backups", "Source servers are backed up and a restore has been tested."),
    ("window", "The client has agreed a change window and a named rollback owner."),
)


def external_connections(servers: list[dict]) -> list[dict]:
    """Connections to addresses that are not servers in this migration.

    This can include internet services as well as on-premises systems, so each one is for a person to judge.
    """
    owned = {str(ip) for server in servers for ip in server.get("local_ips") or []}
    seen = set()
    found = []
    for server in servers:
        source = server["hostname"].lower()
        for link in server.get("connections") or []:
            remote = str(link.get("remote_ip") or "")
            if not remote or remote in owned or remote in {"127.0.0.1", "::1"}:
                continue
            try:
                port = int(link.get("remote_port"))
            except (TypeError, ValueError):
                continue
            key = (source, remote, port)
            if key not in seen:
                seen.add(key)
                found.append({"source": source, "remote_ip": remote, "port": port})
    return sorted(found, key=lambda item: (item["source"], item["remote_ip"], item["port"]))


def build_plan(company: str, region: str, servers: list[dict], discovery_days: float) -> dict:
    if not servers:
        raise ValueError("At least one server has to check in before a plan can be built.")
    planned = []
    for server in servers:
        listen = {int(port) for port in server.get("ports") or []}
        open_ports = sorted(port for port in listen if port not in ADMIN_PORTS and port < 32768)
        if not open_ports:
            open_ports = [80, 443]
        planned.append(
            {
                "hostname": server["hostname"].lower(),
                "instance_type": recommend_instance(server["cpu"], server["ram_mb"]),
                "disk_gb": max(8, int(server["disk_gb"])),
                "ports": open_ports,
                "cpu_peak": round(float(server.get("cpu_peak") or 0), 1),
            }
        )
    all_ports = {port for server in planned for port in server["ports"]}
    admin_ports = sorted(
        port
        for server in servers
        for port in {int(item) for item in server.get("ports") or []}
        if port in ADMIN_PORTS
    )
    names = ", ".join(server["hostname"] for server in planned)
    move_groups, dependencies = _dependencies(servers)
    group_of = {host: group["name"] for group in move_groups for host in group["servers"]}
    for server in planned:
        server["move_group"] = group_of.get(server["hostname"], "")
    blockers = [
        {"hostname": server["hostname"].lower(), "warnings": [str(item) for item in server.get("readiness_warnings") or []]}
        for server in servers
        if server.get("readiness_warnings")
    ]
    return {
        "application": f"{company} application",
        "reasoning": (
            f"{company} moves as one application: {names}. "
            "Each machine is sized to the CPU and memory installed on it. "
            f"Servers that talk to each other share a move group ({len(move_groups)} groups). "
            f"The copy lands in a public subnet in {region} so the source servers can reach AWS over the internet."
        ),
        "servers": planned,
        "network": {"cidr": "10.40.0.0/16", "subnet": "10.40.1.0/24", "public": True},
        "app_ports": sorted(all_ports) or [80, 443],
        "admin_ports": admin_ports,
        "discovery_days": round(discovery_days, 2),
        "sizing_note": (
            "Sizes use the busiest reading collected so far."
            if discovery_days >= MIN_DISCOVERY_DAYS
            else "Discovery has run for less than 14 days, so this plan uses the installed hardware."
        ),
        "move_groups": move_groups,
        "dependencies": dependencies,
        "cost_estimate": _costs(region, planned),
        "region_costs": [
            {"region": name, "total_monthly_usd": _costs(name, planned)["total_monthly_usd"]}
            for name in sorted(_REGION_FACTOR)
        ],
        "blockers": blockers,
        "external_dependencies": external_connections(servers),
    }


def build_waves(move_groups: list[dict], replicable: set[str]) -> list[dict]:
    """One wave per move group, smallest first, so the first move has the least at stake.

    Macs are left out because they cannot be copied. A group with no copyable servers gets no wave.
    """
    groups = []
    for group in move_groups:
        members = [host for host in group["servers"] if host in replicable]
        if members:
            groups.append({"name": group["name"], "servers": members})
    groups.sort(key=lambda group: (len(group["servers"]), group["name"]))
    return [
        {
            "id": f"wave-{index}",
            "name": f"Wave {index}",
            "groups": [group["name"]],
            "servers": group["servers"],
            "stage": "copying",
            "job_ids": [],
        }
        for index, group in enumerate(groups, start=1)
    ]


def cross_wave_links(waves: list[dict], dependencies: list[dict]) -> list[dict]:
    """Connections whose two servers sit in different waves. Those need a check after each move."""
    where = {host: wave for wave in waves for host in wave["servers"]}
    links = []
    for edge in dependencies:
        source = where.get(edge["source"])
        target = where.get(edge["target"])
        if source and target and source["id"] != target["id"]:
            links.append(
                {
                    "source": edge["source"],
                    "target": edge["target"],
                    "port": edge["port"],
                    "source_wave": source["name"],
                    "target_wave": target["name"],
                }
            )
    return links


def move_server(waves: list[dict], host: str, to_wave_id: str) -> None:
    """Move one server to another wave. Each wave keeps at least one server."""
    source = next((wave for wave in waves if host in wave["servers"]), None)
    target = next((wave for wave in waves if wave["id"] == to_wave_id), None)
    if source is None or target is None:
        raise ValueError("That server or wave is not in this plan.")
    if source is target:
        return
    if len(source["servers"]) == 1:
        raise ValueError(f"{source['name']} needs at least one server. Move another server into it instead.")
    source["servers"].remove(host)
    target["servers"] = sorted(target["servers"] + [host])
