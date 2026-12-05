"""Progress for one migration, from MGN's copy numbers and each wave's stage.

Weights say how much of the migration each stage represents. They are shown on
the page, so nobody reads the percentage as a precise measure.
"""

from __future__ import annotations

COPY_WEIGHT = 40
TEST_WEIGHT = 30
SWITCH_WEIGHT = 20
FINISH_WEIGHT = 10

STAGE_LABELS = {
    "copying": "Copying disks",
    "testing": "Test running",
    "ready": "Ready to switch",
    "switched": "Switched, verifying",
    "verified": "Finished",
    "rolled_back": "Rolled back",
}


STATE_LABELS = {
    "NOT_READY": "Not ready",
    "READY_FOR_TEST": "Ready for test",
    "TESTING": "Test running",
    "READY_FOR_CUTOVER": "Ready for cutover",
    "CUTTING_OVER": "Switching",
    "CUTOVER": "Switched",
    "STOPPED": "Stopped",
    "DISCONNECTED": "Disconnected",
    "DISCOVERED": "Discovered",
    "PENDING_INSTALLATION": "Install agent",
    "INITIAL_SYNC": "Initial copy",
    "CONTINUOUS": "Continuous",
    "STALLED": "Stalled",
}


def state_label(state: str) -> str:
    if not state:
        return "Waiting"
    return STATE_LABELS.get(state, state.replace("_", " ").capitalize())


def copy_percent(replication: dict | None) -> float:
    """Bytes copied out of bytes to copy, across every disk of one server."""
    disks = (replication or {}).get("replicatedDisks") or []
    total = sum(int(disk.get("totalStorageBytes") or 0) for disk in disks)
    copied = sum(int(disk.get("replicatedStorageBytes") or 0) for disk in disks)
    if total <= 0:
        return 0.0
    return round(min(100.0, 100.0 * copied / total), 1)


def wave_percent(wave: dict, hosts: dict[str, dict]) -> float:
    servers = wave.get("servers") or []
    states = [hosts.get(host, {}).get("lifecycle_state", "") for host in servers]
    copied = [hosts.get(host, {}).get("copy_pct", 0.0) for host in servers]
    copy_fraction = (sum(copied) / len(copied) / 100) if copied else 0.0
    stage = wave.get("stage") or ""
    if stage == "copying":
        return round(COPY_WEIGHT * copy_fraction, 1)
    if stage == "testing":
        test_ready = bool(servers) and all(state == "READY_FOR_CUTOVER" for state in states)
        return round(COPY_WEIGHT + TEST_WEIGHT * (1.0 if test_ready else 0.5), 1)
    if stage == "ready":
        return float(COPY_WEIGHT + TEST_WEIGHT)
    if stage == "switched":
        return float(COPY_WEIGHT + TEST_WEIGHT + SWITCH_WEIGHT)
    if stage == "verified":
        return 100.0
    return 0.0


def compute_progress(waves: list[dict], hosts: dict[str, dict]) -> dict:
    rows = []
    for wave in waves:
        percent = wave_percent(wave, hosts)
        rows.append(
            {
                "id": wave["id"],
                "name": wave["name"],
                "stage": wave.get("stage") or "",
                "label": STAGE_LABELS.get(wave.get("stage") or "", wave.get("stage") or ""),
                "percent": percent,
                "servers": [
                    {
                        "hostname": host,
                        "copy_pct": hosts.get(host, {}).get("copy_pct", 0.0),
                        "lifecycle_state": hosts.get(host, {}).get("lifecycle_state", ""),
                        "state_label": state_label(hosts.get(host, {}).get("lifecycle_state", "")),
                    }
                    for host in wave.get("servers") or []
                ],
            }
        )
    total = sum(len(row["servers"]) for row in rows)
    overall = sum(row["percent"] * len(row["servers"]) for row in rows) / total if total else 0.0
    return {"overall": round(overall, 1), "waves": rows}
