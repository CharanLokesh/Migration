"""DynamoDB records for projects, servers, and the current stage."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import boto3


def _table():
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "ap-south-1"
    return boto3.resource("dynamodb", region_name=region).Table(os.environ["TABLE_NAME"])


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_project(company: str, name: str, region: str, account_id: str) -> str:
    project_id = uuid4().hex[:12]
    token = uuid4().hex + uuid4().hex[:8]
    created = now()
    index_sk = f"{created}#{project_id}"
    table = _table()
    table.put_item(
        Item={
            "pk": project_id,
            "sk": "META",
            "company": company,
            "name": name,
            "region": region,
            "account_id": account_id,
            "role_arn": "",
            "token": token,
            "stage": "created",
            "plan_json": "",
            "network_json": "",
            "created_at": created,
            "discovery_started_at": "",
            "last_error": "",
            "index_sk": index_sk,
        }
    )
    table.put_item(Item={"pk": f"TOKEN#{token}", "sk": "META", "project_id": project_id})
    table.put_item(
        Item={
            "pk": "INDEX",
            "sk": index_sk,
            "project_id": project_id,
            "company": company,
            "name": name,
            "stage": "created",
            "region": region,
        }
    )
    add_event(project_id, "Migration opened. Waiting for the discovery agent.")
    return project_id


def list_projects() -> list[dict]:
    response = _table().query(
        KeyConditionExpression="pk = :pk",
        ExpressionAttributeValues={":pk": "INDEX"},
        ScanIndexForward=False,
    )
    return response.get("Items", [])


def delete_project(project: dict) -> None:
    """Remove the console record for one migration: servers, history, token, and list row."""
    table = _table()
    project_id = project["pk"]
    keys = []
    token = None
    while True:
        kwargs = {
            "KeyConditionExpression": "pk = :pk",
            "ExpressionAttributeValues": {":pk": project_id},
        }
        if token:
            kwargs["ExclusiveStartKey"] = token
        page = table.query(**kwargs)
        keys.extend({"pk": item["pk"], "sk": item["sk"]} for item in page.get("Items", []))
        token = page.get("LastEvaluatedKey")
        if not token:
            break
    with table.batch_writer() as batch:
        for key in keys:
            batch.delete_item(Key=key)
        agent = project.get("token") or ""
        if agent:
            batch.delete_item(Key={"pk": f"TOKEN#{agent}", "sk": "META"})
        index_sk = project.get("index_sk") or ""
        if index_sk:
            batch.delete_item(Key={"pk": "INDEX", "sk": index_sk})


def get_project(project_id: str) -> dict | None:
    item = _table().get_item(Key={"pk": project_id, "sk": "META"}).get("Item")
    return dict(item) if item else None


def get_by_token(token: str) -> dict | None:
    pointer = _table().get_item(Key={"pk": f"TOKEN#{token}", "sk": "META"}).get("Item")
    if not pointer:
        return None
    return get_project(pointer["project_id"])


def _update_meta(project_id: str, values: dict) -> None:
    names = {}
    assignments = []
    expression_values = {}
    for field, value in values.items():
        names[f"#{field}"] = field
        assignments.append(f"#{field} = :{field}")
        expression_values[f":{field}"] = value
    _table().update_item(
        Key={"pk": project_id, "sk": "META"},
        UpdateExpression="SET " + ", ".join(assignments),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=expression_values,
    )


def set_error(project_id: str, message: str, advice: str = "") -> None:
    _update_meta(project_id, {"last_error": message, "advice": advice})


def set_stage(project_id: str, stage: str) -> None:
    project = get_project(project_id)
    _update_meta(project_id, {"stage": stage, "last_error": "", "advice": ""})
    if project and project.get("index_sk"):
        _table().update_item(
            Key={"pk": "INDEX", "sk": project["index_sk"]},
            UpdateExpression="SET #stage = :stage",
            ExpressionAttributeNames={"#stage": "stage"},
            ExpressionAttributeValues={":stage": stage},
        )


def save_role(project_id: str, role_arn: str) -> None:
    _update_meta(project_id, {"role_arn": role_arn, "last_error": "", "advice": ""})
    add_event(project_id, "Client role ARN saved.")


def save_plan(project_id: str, plan_json: str) -> None:
    _update_meta(
        project_id,
        {
            "plan_json": plan_json,
            "stage": "plan_ready",
            "last_error": "",
            "advice": "",
            "infra_report_json": "",
        },
    )
    project = get_project(project_id)
    if project and project.get("index_sk"):
        _table().update_item(
            Key={"pk": "INDEX", "sk": project["index_sk"]},
            UpdateExpression="SET #stage = :stage",
            ExpressionAttributeNames={"#stage": "stage"},
            ExpressionAttributeValues={":stage": "plan_ready"},
        )


def save_plan_json(project_id: str, plan_json: str) -> None:
    _update_meta(project_id, {"plan_json": plan_json})


def save_setup(project_id: str, setup: dict) -> None:
    _update_meta(project_id, {"setup_json": json.dumps(setup)})


def save_infra_report(project_id: str, report_json: str) -> None:
    _update_meta(project_id, {"infra_report_json": report_json, "last_error": "", "advice": ""})


def save_chat(project_id: str, messages: list[dict], error: str = "") -> None:
    _update_meta(project_id, {"chat_json": json.dumps(messages[-24:]), "guide_error": error})


def save_waves(project_id: str, waves: list[dict]) -> None:
    _update_meta(project_id, {"waves_json": json.dumps(waves)})


def save_network(project_id: str, network_json: str) -> None:
    _update_meta(project_id, {"network_json": network_json})


def add_event(project_id: str, message: str) -> None:
    stamp = now()
    _table().put_item(
        Item={"pk": project_id, "sk": f"EVENT#{stamp}#{uuid4().hex[:6]}", "message": message, "at": stamp}
    )


def list_events(project_id: str) -> list[dict]:
    response = _table().query(
        KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
        ExpressionAttributeValues={":pk": project_id, ":prefix": "EVENT#"},
        ScanIndexForward=False,
        Limit=40,
    )
    return response.get("Items", [])


def _text(payload: dict, key: str, existing: dict | None) -> str:
    if key in payload and payload.get(key) is not None:
        return str(payload.get(key) or "")
    if existing:
        return str(existing.get(key) or "")
    return ""


def _whole(payload: dict, key: str, existing: dict | None) -> int:
    if key in payload and payload.get(key) not in (None, ""):
        return int(float(payload[key]))
    if existing and existing.get(key) not in (None, ""):
        return int(existing.get(key))
    return 0


def _decimal(payload: dict, key: str, existing: dict | None) -> Decimal:
    if key in payload and payload.get(key) not in (None, ""):
        return Decimal(str(round(float(payload[key]), 1)))
    if existing and existing.get(key) not in (None, ""):
        return Decimal(str(existing.get(key)))
    return Decimal("0")


def _strings(payload: dict, key: str, existing: dict | None, limit: int) -> list[str]:
    if key in payload and payload.get(key) is not None:
        values = payload.get(key) or []
    elif existing and existing.get(key):
        values = existing.get(key) or []
    else:
        values = []
    cleaned = []
    for value in values:
        text = str(value).strip()
        if text and text not in cleaned:
            cleaned.append(text)
        if len(cleaned) >= limit:
            break
    return cleaned


def _connections(payload: dict, existing: dict | None) -> list[dict]:
    if "connections" in payload and payload.get("connections") is not None:
        values = payload.get("connections") or []
    elif existing and existing.get("connections"):
        values = existing.get("connections") or []
    else:
        values = []
    cleaned = []
    seen = set()
    for item in values:
        if not isinstance(item, dict):
            continue
        remote_ip = str(item.get("remote_ip") or "").strip()
        try:
            remote_port = int(item.get("remote_port"))
            local_port = int(item.get("local_port") or 0)
        except (TypeError, ValueError):
            continue
        if not remote_ip or remote_ip in {"127.0.0.1", "::1"}:
            continue
        key = (remote_ip, remote_port, local_port)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append({"remote_ip": remote_ip, "remote_port": remote_port, "local_port": local_port})
        if len(cleaned) >= 100:
            break
    return cleaned


def _server_view(item: dict) -> dict:
    return {
        "hostname": item["hostname"],
        "os_name": item.get("os_name") or "",
        "os_version": item.get("os_version") or "",
        "kernel": item.get("kernel") or "",
        "arch": item.get("arch") or "",
        "boot_mode": item.get("boot_mode") or "",
        "local_ips": [str(ip) for ip in item.get("local_ips") or []],
        "cpu": int(item["cpu"]),
        "ram_mb": int(item["ram_mb"]),
        "disk_gb": int(item["disk_gb"]),
        "disk_used_gb": int(item.get("disk_used_gb") or 0),
        "root_free_gb": float(item.get("root_free_gb") or 0),
        "samples": int(item.get("samples") or 0),
        "cpu_peak": float(item.get("cpu_peak") or 0),
        "ports": [int(port) for port in item.get("ports") or []],
        "connections": [
            {
                "remote_ip": str(link.get("remote_ip") or ""),
                "remote_port": int(link.get("remote_port") or 0),
                "local_port": int(link.get("local_port") or 0),
            }
            for link in item.get("connections") or []
            if isinstance(link, dict)
        ],
        "services": [str(name) for name in item.get("services") or []],
        "readiness_warnings": [str(warning) for warning in item.get("readiness_warnings") or []],
        "mgn_source_id": item.get("mgn_source_id") or "",
        "replication_state": item.get("replication_state") or "",
        "lifecycle_state": item.get("lifecycle_state") or "",
        "last_seen": item.get("last_seen") or "",
    }


def list_servers(project_id: str) -> list[dict]:
    response = _table().query(
        KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
        ExpressionAttributeValues={":pk": project_id, ":prefix": "SERVER#"},
    )
    servers = [_server_view(item) for item in response.get("Items", [])]
    servers.sort(key=lambda server: server["hostname"])
    return servers


def upsert_server(project: dict, payload: dict) -> bool:
    hostname = str(payload["hostname"]).strip().lower()
    table = _table()
    existing = table.get_item(Key={"pk": project["pk"], "sk": f"SERVER#{hostname}"}).get("Item")
    cpu_peak = Decimal(str(round(float(payload.get("cpu_percent") or 0), 1)))
    ports = [int(port) for port in payload.get("ports") or []]
    timestamp = now()
    first = existing is None
    rich = {
        "os_version": _text(payload, "os_version", existing),
        "kernel": _text(payload, "kernel", existing),
        "arch": _text(payload, "arch", existing),
        "boot_mode": _text(payload, "boot_mode", existing),
        "local_ips": _strings(payload, "local_ips", existing, 32),
        "disk_used_gb": _whole(payload, "disk_used_gb", existing),
        "root_free_gb": _decimal(payload, "root_free_gb", existing),
        "connections": _connections(payload, existing),
        "services": _strings(payload, "services", existing, 20),
        "readiness_warnings": _strings(payload, "readiness_warnings", existing, 20),
    }
    if first:
        table.put_item(
            Item={
                "pk": project["pk"],
                "sk": f"SERVER#{hostname}",
                "hostname": hostname,
                "os_name": payload.get("os_name") or "",
                "cpu": int(payload["cpu"]),
                "ram_mb": int(payload["ram_mb"]),
                "disk_gb": int(payload["disk_gb"]),
                "samples": 1,
                "cpu_peak": cpu_peak,
                "ports": ports,
                "mgn_source_id": "",
                "replication_state": "",
                "lifecycle_state": "",
                "last_seen": timestamp,
                **rich,
            }
        )
        add_event(project["pk"], f"{hostname} checked in.")
    else:
        table.update_item(
            Key={"pk": project["pk"], "sk": f"SERVER#{hostname}"},
            UpdateExpression=(
                "SET os_name = :os, cpu = :cpu, ram_mb = :ram, disk_gb = :disk, "
                "samples = samples + :one, cpu_peak = :peak, ports = :ports, last_seen = :seen, "
                "os_version = :os_version, kernel = :kernel, arch = :arch, boot_mode = :boot_mode, "
                "local_ips = :local_ips, disk_used_gb = :disk_used_gb, root_free_gb = :root_free_gb, "
                "connections = :connections, services = :services, readiness_warnings = :readiness_warnings"
            ),
            ExpressionAttributeValues={
                ":os": payload.get("os_name") or existing.get("os_name") or "",
                ":cpu": int(payload["cpu"]),
                ":ram": int(payload["ram_mb"]),
                ":disk": int(payload["disk_gb"]),
                ":one": 1,
                ":peak": max(Decimal(str(existing.get("cpu_peak") or 0)), cpu_peak),
                ":ports": ports,
                ":seen": timestamp,
                ":os_version": rich["os_version"],
                ":kernel": rich["kernel"],
                ":arch": rich["arch"],
                ":boot_mode": rich["boot_mode"],
                ":local_ips": rich["local_ips"],
                ":disk_used_gb": rich["disk_used_gb"],
                ":root_free_gb": rich["root_free_gb"],
                ":connections": rich["connections"],
                ":services": rich["services"],
                ":readiness_warnings": rich["readiness_warnings"],
            },
        )
    if project.get("stage") == "created":
        _update_meta(
            project["pk"],
            {"stage": "discovering", "discovery_started_at": timestamp, "last_error": ""},
        )
        if project.get("index_sk"):
            table.update_item(
                Key={"pk": "INDEX", "sk": project["index_sk"]},
                UpdateExpression="SET #stage = :stage",
                ExpressionAttributeNames={"#stage": "stage"},
                ExpressionAttributeValues={":stage": "discovering"},
            )
    return first


def update_mgn(project_id: str, hostname: str, source_id: str, replication: str, lifecycle: str) -> None:
    _table().update_item(
        Key={"pk": project_id, "sk": f"SERVER#{hostname.strip().lower()}"},
        UpdateExpression="SET mgn_source_id = :id, replication_state = :rep, lifecycle_state = :life",
        ExpressionAttributeValues={":id": source_id, ":rep": replication, ":life": lifecycle},
    )
