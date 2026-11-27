"""One function handles every stage. The stage itself lives on the project row."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from app import aws_ops, gemini, store
from app.aws_ops import AwsOpError
from app.pages import access_template, delete_page, home_page, login_page, policies, project_page, stylesheet
from app.planner import CHECKLIST, MGN_REGIONS, MIN_DISCOVERY_DAYS, build_plan, build_waves, cross_wave_links, move_server

AGENT_PATH = Path(__file__).resolve().parents[1] / "agent" / "discover.py"


def dispatch(method: str, path: str, headers: dict, body: bytes, scheme: str) -> tuple[int, dict, str]:
    path = path.rstrip("/") or "/"
    if path == "/static/app.css" and method == "GET":
        return 200, {"content-type": "text/css; charset=utf-8"}, stylesheet()
    if path == "/api/agents/checkin" and method == "POST":
        return _checkin(headers, body)
    if not os.environ.get("ADMIN_PASSWORD"):
        return 500, {"content-type": "text/html; charset=utf-8"}, login_page("Set ADMIN_PASSWORD on the function.")
    if path == "/login" and method == "POST":
        return _login(body)
    if path == "/logout" and method == "POST":
        return _redirect("/", _cookie("cleared", clear=True))
    if not _authed(headers.get("cookie", "")):
        if method == "GET" and path in {"/", "/login"}:
            return 200, {"content-type": "text/html; charset=utf-8"}, login_page()
        return _redirect("/")
    if path == "/" and method == "GET":
        return 200, {"content-type": "text/html; charset=utf-8"}, home_page(store.list_projects())
    if path == "/projects" and method == "POST":
        return _create(body)
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 2 and parts[0] == "projects":
        project_id = parts[1]
        action = parts[2] if len(parts) > 2 else ""
        if action == "agent" and method == "GET":
            return _download_agent()
        if action == "access" and method == "GET":
            return _download_access(project_id)
        if action == "delete" and method == "GET":
            return _confirm_delete(project_id)
        if method == "GET" and not action:
            return _show(project_id, headers, scheme)
        if method == "POST" and action == "waves" and len(parts) == 4 and parts[3] == "move":
            return _move(project_id, body)
        if method == "POST" and action == "waves" and len(parts) == 5:
            return _wave(project_id, parts[3], parts[4], body)
        if method == "POST" and action == "delete":
            return _delete(project_id, body)
        if method == "POST" and action:
            return _act(project_id, action, body)
    return 404, {"content-type": "text/plain; charset=utf-8"}, "Not found"


def _checkin(headers: dict, body: bytes) -> tuple[int, dict, str]:
    project = store.get_by_token(headers.get("x-agent-token", ""))
    if project is None:
        return 401, {"content-type": "application/json"}, '{"ok": false}'
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return 400, {"content-type": "application/json"}, '{"ok": false}'
    for field in ("hostname", "cpu", "ram_mb", "disk_gb"):
        if field not in payload:
            return 400, {"content-type": "application/json"}, '{"ok": false}'
    store.upsert_server(project, payload)
    return 200, {"content-type": "application/json"}, '{"ok": true}'


def _login(body: bytes) -> tuple[int, dict, str]:
    given = _form(body).get("password", "")
    expected = os.environ.get("ADMIN_PASSWORD", "")
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return 401, {"content-type": "text/html; charset=utf-8"}, login_page("That password does not match.")
    return _redirect("/", _cookie(_seal()))


def _create(body: bytes) -> tuple[int, dict, str]:
    fields = _form(body)
    company = fields.get("company", "").strip()
    name = fields.get("name", "").strip()
    region = fields.get("region", "").strip()
    account_id = fields.get("account_id", "").strip()
    if not company or not name or not account_id.isdigit() or len(account_id) != 12:
        return 200, {"content-type": "text/html; charset=utf-8"}, home_page(
            store.list_projects(), "Enter a client, a name, and a 12 digit AWS account ID."
        )
    if region not in MGN_REGIONS:
        return 400, {"content-type": "text/plain; charset=utf-8"}, "Unsupported region"
    project_id = store.create_project(company, name, region, account_id)
    return _redirect(f"/projects/{project_id}")


def _show(project_id: str, headers: dict, scheme: str) -> tuple[int, dict, str]:
    project = store.get_project(project_id)
    if project is None:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Migration not found"
    host = headers.get("host", "")
    base = f"{scheme}://{host}".rstrip("/")
    plan = json.loads(project["plan_json"]) if project.get("plan_json") else None
    network = json.loads(project["network_json"]) if project.get("network_json") else None
    try:
        account = aws_ops.tool_account_id()
    except AwsOpError:
        account = "your-tool-account"
    trust, permissions = policies(account, project_id, project["region"])
    days = _discovery_days(project)
    if not project.get("discovery_started_at"):
        day_note = "The 14 day window starts when the first server checks in."
    elif days < 1:
        day_note = "Discovery started today. A full peak sample takes 14 days."
    else:
        day_note = f"Discovery has been running {round(days, 1)} days."
    servers = store.list_servers(project_id)
    view = {
        "project": project,
        "servers": servers,
        "events": store.list_events(project_id),
        "plan": plan,
        "network": network,
        "waves": json.loads(project.get("waves_json") or "[]"),
        "setup": _setup(project),
        "cross_links": cross_wave_links(
            json.loads(project.get("waves_json") or "[]"), plan["dependencies"] if plan else []
        ),
        "account": account,
        "trust": trust,
        "permissions": permissions,
        "agent_command": f"python discover.py --url {base} --token {project['token']}",
        "replication_commands": aws_ops.replication_commands(project["region"], servers),
        "localhost": host.startswith("127.") or host.startswith("localhost"),
        "day_note": day_note,
        "sizing_hint": (
            "Peaks are in the sample."
            if days >= MIN_DISCOVERY_DAYS
            else "A plan built before 14 days uses the installed size."
        ),
    }
    return 200, {"content-type": "text/html; charset=utf-8"}, project_page(view)


def _act(project_id: str, action: str, body: bytes) -> tuple[int, dict, str]:
    project = store.get_project(project_id)
    if project is None:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Migration not found"
    handlers = {
        "role": _save_role,
        "plan": _build_plan,
        "setup": _save_setup,
        "checklist": _save_checklist,
        "approve": _approve,
        "refresh": _refresh,
    }
    if action not in handlers:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Not found"
    handlers[action](project, body)
    return _redirect(f"/projects/{project_id}")


def _breakage(project, message: str) -> None:
    advice = gemini.troubleshoot(
        stage=project.get("stage") or "",
        error=message,
        company=project.get("company") or "",
        region=project.get("region") or "",
    )
    store.set_error(project["pk"], message, advice)
    store.add_event(project["pk"], message)


def _save_role(project, body: bytes) -> None:
    role_arn = _form(body).get("role_arn", "").strip()
    if not role_arn.startswith("arn:aws:iam::") or ":role/" not in role_arn:
        store.set_error(project["pk"], "Paste a role ARN from the client account.")
        return
    store.save_role(project["pk"], role_arn)


def _build_plan(project, _body: bytes) -> None:
    if project["stage"] not in {"discovering", "plan_ready"}:
        store.set_error(project["pk"], "Wait until a server has checked in.")
        return
    servers = store.list_servers(project["pk"])
    try:
        plan = build_plan(project["company"], project["region"], servers, _discovery_days(project))
    except ValueError as exc:
        store.set_error(project["pk"], str(exc))
        store.add_event(project["pk"], f"Plan was not saved. {exc}")
        return
    store.save_plan(project["pk"], json.dumps(plan))
    copyable = {server["hostname"].lower() for server in aws_ops.servers_for_replication(servers)}
    store.save_waves(project["pk"], build_waves(plan["move_groups"], copyable))
    store.add_event(project["pk"], f"Plan saved for {plan['application']}. {len(plan['move_groups'])} waves ready.")


def _setup(project) -> dict:
    stored = json.loads(project.get("setup_json") or "{}")
    return {
        "network_mode": stored.get("network_mode", "new"),
        "vpc_id": stored.get("vpc_id", ""),
        "subnet_id": stored.get("subnet_id", ""),
        "onprem_cidr": stored.get("onprem_cidr", ""),
        "checklist": stored.get("checklist", {}),
    }


def _save_setup(project, body: bytes) -> None:
    fields = _form(body)
    setup = _setup(project)
    mode = fields.get("network_mode", "new")
    if mode not in {"new", "existing"}:
        store.set_error(project["pk"], "Choose a network option.")
        return
    setup["network_mode"] = mode
    if mode == "existing":
        vpc_id = fields.get("vpc_id", "").strip()
        subnet_id = fields.get("subnet_id", "").strip()
        onprem = fields.get("onprem_cidr", "").strip()
        if not re.fullmatch(r"vpc-[0-9a-f]{8,17}", vpc_id):
            store.set_error(project["pk"], "The VPC ID looks wrong. It starts with vpc- and is in the client account.")
            return
        if not re.fullmatch(r"subnet-[0-9a-f]{8,17}", subnet_id):
            store.set_error(project["pk"], "The subnet ID looks wrong. It starts with subnet-.")
            return
        try:
            ipaddress.ip_network(onprem, strict=False)
        except ValueError:
            store.set_error(project["pk"], "The on-premises network must be a CIDR such as 10.20.0.0/16.")
            return
        setup.update(vpc_id=vpc_id, subnet_id=subnet_id, onprem_cidr=onprem)
    store.save_setup(project["pk"], setup)
    store.add_event(project["pk"], f"Network option saved: {'existing VPC' if mode == 'existing' else 'new VPC'}.")
    store.set_error(project["pk"], "")


def _save_checklist(project, body: bytes) -> None:
    fields = _form(body)
    setup = _setup(project)
    setup["checklist"] = {key: fields.get(key) == "yes" for key, _text in CHECKLIST}
    store.save_setup(project["pk"], setup)
    done = sum(1 for value in setup["checklist"].values() if value)
    store.add_event(project["pk"], f"Checklist saved, {done} of {len(CHECKLIST)} items confirmed.")
    store.set_error(project["pk"], "")


def _approve(project, _body: bytes) -> None:
    if project["stage"] != "plan_ready" or not project.get("plan_json"):
        store.set_error(project["pk"], "Build a plan before creating the network.")
        return
    setup = _setup(project)
    if setup["network_mode"] == "existing" and not (setup["vpc_id"] and setup["subnet_id"] and setup["onprem_cidr"]):
        store.set_error(project["pk"], "Enter the VPC, subnet, and on-premises network before creating the network.")
        return
    missing = [text for key, text in CHECKLIST if not setup["checklist"].get(key)]
    if missing:
        store.set_error(project["pk"], f"Confirm every checklist item first. {len(missing)} still open.")
        return
    plan = json.loads(project["plan_json"])
    try:
        network = aws_ops.ensure_network(project, plan, setup)
        store.save_network(project["pk"], json.dumps(network))
        aws_ops.prepare_replication(project, network)
    except AwsOpError as exc:
        _breakage(project, f"The network step did not finish. {exc}")
        return
    store.set_stage(project["pk"], "replicating")
    store.add_event(project["pk"], f"Network {network['vpc_id']} is in the client account. Install the replication agent.")


def _refresh(project, _body: bytes) -> None:
    try:
        matched = aws_ops.match_sources(project, store.list_servers(project["pk"]))
    except AwsOpError as exc:
        _breakage(project, str(exc))
        return
    for source in matched:
        store.update_mgn(
            project["pk"],
            source["hostname"],
            source["source_id"],
            source["replication_state"],
            source["lifecycle_state"],
        )
    store.set_error(project["pk"], "")
    store.add_event(project["pk"], f"Replication status refreshed for {len(matched)} servers.")


def _move(project_id: str, body: bytes) -> tuple[int, dict, str]:
    project = store.get_project(project_id)
    if project is None:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Migration not found"
    where = f"/projects/{project_id}"
    waves = json.loads(project.get("waves_json") or "[]")
    if any(item["stage"] != "copying" for item in waves):
        store.set_error(project_id, "Waves cannot change once a test or switch has started.")
        return _redirect(where)
    fields = _form(body)
    try:
        move_server(waves, fields.get("server", ""), fields.get("to", ""))
    except ValueError as exc:
        store.set_error(project_id, str(exc))
        return _redirect(where)
    store.save_waves(project_id, waves)
    store.add_event(project_id, f"{fields.get('server')} moved to {fields.get('to')}.")
    store.set_error(project_id, "")
    return _redirect(where)


def _check_wave(project: dict, waves: list[dict], wave: dict) -> tuple[int, dict, str]:
    where = f"/projects/{project['pk']}"
    if wave["stage"] != "testing":
        store.set_error(project["pk"], f"{wave['name']} has no test running to check.")
        return _redirect(where)
    try:
        result = aws_ops.test_status(project, wave["servers"], wave["job_ids"])
    except AwsOpError as exc:
        _breakage(project, f"{wave['name']} test check did not run. {exc}")
        return _redirect(where)
    wave["test_check"] = {"at": store.now(), **result}
    store.save_waves(project["pk"], waves)
    store.set_error(project["pk"], "")
    return _redirect(where)


def _archive_wave(project: dict, waves: list[dict], wave: dict, body: bytes) -> tuple[int, dict, str]:
    where = f"/projects/{project['pk']}"
    name = wave["name"]
    if wave["stage"] != "verified" or wave.get("archived"):
        store.set_error(project["pk"], f"{name} can be archived only after it is finished.")
        return _redirect(where)
    if _form(body).get("confirm") != "yes":
        store.set_error(project["pk"], "Tick the confirmation box first.")
        return _redirect(where)
    try:
        count = aws_ops.archive_wave(project, wave["servers"])
    except AwsOpError as exc:
        _breakage(project, f"{name} was not archived. {exc}")
        return _redirect(where)
    wave["archived"] = True
    store.save_waves(project["pk"], waves)
    store.add_event(project["pk"], f"{name} archived in MGN for {count} servers.")
    store.set_error(project["pk"], "")
    return _redirect(where)


WAVE_STEPS = {
    "test": ("copying", "testing"),
    "accept": ("testing", "ready"),
    "switch": ("ready", "switched"),
    "finish": ("switched", "verified"),
    "rollback": ("switched", "rolled_back"),
}


def _wave(project_id: str, wave_id: str, step: str, body: bytes) -> tuple[int, dict, str]:
    project = store.get_project(project_id)
    if project is None:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Migration not found"
    waves = json.loads(project.get("waves_json") or "[]")
    wave = next((item for item in waves if item.get("id") == wave_id), None)
    if wave is None or step not in set(WAVE_STEPS) | {"check", "archive"}:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Not found"
    where = f"/projects/{project_id}"
    name = wave["name"]
    if step == "check":
        return _check_wave(project, waves, wave)
    if step == "archive":
        return _archive_wave(project, waves, wave, body)
    before, after = WAVE_STEPS[step]
    if wave["stage"] != before:
        store.set_error(project_id, f"{name} is not ready for this step.")
        return _redirect(where)
    if step in {"switch", "finish"} and _form(body).get("confirm") != "yes":
        store.set_error(project_id, "Tick the confirmation box first.")
        return _redirect(where)
    try:
        if step == "test":
            job_id = aws_ops.start_test(project, json.loads(project["plan_json"]), wave["servers"], wave_id)
            wave["job_ids"].append(job_id)
            store.add_event(project_id, f"{name} test copies launched. Job {job_id}.")
        elif step == "switch":
            job_id = aws_ops.start_cutover(project, wave["servers"], wave_id)
            wave["job_ids"].append(job_id)
            store.add_event(
                project_id,
                f"{name} switched to AWS. Job {job_id}. Move DNS, check the application, then finish the wave. "
                "Replication continues until you finish.",
            )
        elif step == "finish":
            count = aws_ops.finish_wave(project, wave["servers"])
            store.add_event(project_id, f"{name} finished. Replication ended for {count} servers.")
        else:
            store.add_event(
                project_id,
                f"{name} rolled back. Point DNS at the source servers and start them. Terminate the new copies "
                "in the console if you do not need them. The tool does not revert MGN.",
            )
    except AwsOpError as exc:
        verb = {"test": "test did not start", "switch": "switch did not start"}.get(step, "did not finish")
        _breakage(project, f"{name} {verb}. {exc}")
        return _redirect(where)
    wave["stage"] = after
    store.save_waves(project_id, waves)
    store.set_error(project_id, "")
    if all(item["stage"] == "verified" for item in waves) and project.get("stage") != "finished":
        store.set_stage(project_id, "finished")
    return _redirect(where)


def _migration_is_live(project: dict) -> bool:
    if project.get("stage") in {"cutover_launched", "finished"}:
        return True
    waves = json.loads(project.get("waves_json") or "[]")
    return any(wave.get("stage") in {"switched", "verified"} for wave in waves)


def _removal_copy(project: dict, network: dict | None) -> tuple[list[str], list[str]]:
    lines = ["The migration record, the servers it listed, and its history in this console."]
    notes = [
        "The on-premises servers stay as they are. The replication agent on those machines is not removed.",
        "DNS is not changed.",
        "The Application Migration Service roles for the whole account stay, so another migration in this region still works.",
    ]
    if (project.get("role_arn") or "").strip():
        notes.append(
            f"The access role the client deployed stays. Delete the Migrate-{project['pk']} stack in their account when you no longer need it."
        )
    if not network:
        return lines, notes
    if network.get("mode") == "existing":
        lines.append("The migrate-app security group in the client's existing VPC.")
        lines.append("Test and production copies, their disks and launch templates, and their MGN source servers.")
        notes.insert(0, "The client's existing VPC and subnet stay.")
        return lines, notes
    vpc = network.get("vpc_id") or "created for this migration"
    lines.append(f"VPC {vpc}, with its subnet, routes, internet gateway, security group, and disks.")
    lines.append("Test and production copies, their launch templates, the MGN source servers, and the snapshots MGN made for those servers.")
    return lines, notes


def _confirm_delete(project_id: str) -> tuple[int, dict, str]:
    project = store.get_project(project_id)
    if project is None:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Migration not found"
    network = json.loads(project["network_json"]) if project.get("network_json") else None
    lines, notes = _removal_copy(project, network)
    page = delete_page(project, _migration_is_live(project), lines, notes, ask_name=bool(network))
    return 200, {"content-type": "text/html; charset=utf-8"}, page


def _delete(project_id: str, body: bytes) -> tuple[int, dict, str]:
    project = store.get_project(project_id)
    if project is None:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Migration not found"
    network = json.loads(project["network_json"]) if project.get("network_json") else None
    lines, notes = _removal_copy(project, network)
    blocked = _migration_is_live(project)

    def again(error: str) -> tuple[int, dict, str]:
        page = delete_page(project, blocked, lines, notes, ask_name=bool(network), error=error)
        return 200, {"content-type": "text/html; charset=utf-8"}, page

    if blocked:
        return again("This migration has been switched. The new servers were left in place.")
    fields = _form(body)
    if fields.get("confirm") != "yes":
        return again("Tick the confirmation box first.")
    if network and fields.get("name", "").strip() != project.get("name", ""):
        return again("Type the migration name exactly.")
    if network:
        try:
            aws_ops.remove_migration(project, network, store.list_servers(project_id))
        except AwsOpError as exc:
            return again(str(exc))
    store.delete_project(project)
    return _redirect("/")


def _download_access(project_id: str) -> tuple[int, dict, str]:
    project = store.get_project(project_id)
    if project is None:
        return 404, {"content-type": "text/plain; charset=utf-8"}, "Migration not found"
    try:
        account = aws_ops.tool_account_id()
        text = access_template(account, project_id, project["region"])
    except (AwsOpError, ValueError) as exc:
        return 400, {"content-type": "text/plain; charset=utf-8"}, str(exc)
    headers = {
        "content-type": "application/yaml; charset=utf-8",
        "content-disposition": f"attachment; filename=migrate-access-{project_id}.yaml",
    }
    return 200, headers, text


def _download_agent() -> tuple[int, dict, str]:
    text = AGENT_PATH.read_text(encoding="utf-8")
    return 200, {"content-type": "text/x-python; charset=utf-8", "content-disposition": "attachment; filename=discover.py"}, text


def _discovery_days(project) -> float:
    started = project.get("discovery_started_at") or ""
    if not started:
        return 0
    opened = datetime.fromisoformat(started)
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - opened).total_seconds() / 86400


def _form(body: bytes) -> dict:
    parsed = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


def _authed(cookie_header: str) -> bool:
    token = ""
    for part in cookie_header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "session":
            token = value
    if not token or token == "cleared":
        return False
    return hmac.compare_digest(token, _seal())


def _seal() -> str:
    return hmac.new(os.environ.get("ADMIN_PASSWORD", "").encode(), b"migrate-admin-v1", hashlib.sha256).hexdigest()


def _cookie(value: str, clear: bool = False) -> str:
    secure = "; Secure" if os.environ.get("AWS_LAMBDA_FUNCTION_NAME") else ""
    max_age = "; Max-Age=0" if clear else ""
    return f"session={value}; HttpOnly; Path=/; SameSite=Lax{secure}{max_age}"


def _redirect(location: str, cookie: str | None = None) -> tuple[int, dict, str]:
    headers = {"location": location}
    if cookie:
        headers["set-cookie"] = cookie
    return 303, headers, ""
