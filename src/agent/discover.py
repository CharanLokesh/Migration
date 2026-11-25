"""Reports this machine to the migration tool.

Run it on each source server:

    python discover.py --url https://your-function-url --token TOKEN

The server stays in production. This reads size, ports, connections, and workloads.
It does not copy files.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

WORKLOADS = (
    ("nginx", ("nginx",)),
    ("apache", ("apache", "apache2", "httpd")),
    ("postgres", ("postgres", "postmaster")),
    ("mysql", ("mysql", "mysqld", "mariadbd")),
    ("redis", ("redis", "redis-server")),
    ("mongodb", ("mongo", "mongod")),
    ("java", ("java",)),
    ("node", ("node", "nodejs")),
    ("python", ("python", "python3")),
    ("docker", ("docker", "dockerd", "containerd")),
    ("iis", ("w3wp", "iisexpress")),
    ("mssql", ("sqlservr",)),
)

PORT_WORKLOADS = {
    5432: "postgres",
    3306: "mysql",
    6379: "redis",
    27017: "mongodb",
    1433: "mssql",
}

LOOPBACK = {"127.0.0.1", "::1", "0.0.0.0", "*"}
LOW_DISK = "Low root disk space (< 2 GB free) for AWS Replication Agent"
TMP_WARNING = "/tmp is not writable and executable"
PYTHON_WARNING = "Python 3 is not available"
MAC_WARNING = "macOS cannot be copied. The replication agent runs on Windows and Linux only."


def memory_mb() -> tuple[int, int]:
    if sys.platform == "darwin":
        try:
            output = subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"], text=True, stderr=subprocess.DEVNULL, timeout=5
            )
            return int(output.strip()) // (1024 * 1024), 0
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
            return 0, 0
    if os.name == "nt":
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        total = int(status.ullTotalPhys // (1024 * 1024))
        used = int((status.ullTotalPhys - status.ullAvailPhys) // (1024 * 1024))
        return total, used

    total = available = 0
    with open("/proc/meminfo", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("MemTotal"):
                total = int(line.split()[1]) // 1024
            elif line.startswith("MemAvailable"):
                available = int(line.split()[1]) // 1024
    return total, max(0, total - available)


def listening_ports() -> list[int]:
    command = ["netstat", "-an"] if os.name == "nt" else ["ss", "-lnt"]
    try:
        output = subprocess.check_output(command, text=True, stderr=subprocess.DEVNULL, timeout=8)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return []
    ports: set[int] = set()
    for line in output.splitlines():
        if "LISTEN" not in line.upper():
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        endpoint = parts[1] if os.name == "nt" else parts[3] if len(parts) > 3 else parts[-1]
        port_text = endpoint.rsplit(":", 1)[-1]
        if port_text.isdigit():
            port = int(port_text)
            if 0 < port < 65536:
                ports.add(port)
    return sorted(ports)


def cpu_percent() -> float:
    def snapshot() -> tuple[int, int]:
        if os.name == "nt":
            import ctypes

            class FileTime(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

            idle, kernel, user = FileTime(), FileTime(), FileTime()
            ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))

            def ticks(value: FileTime) -> int:
                return (value.dwHighDateTime << 32) | value.dwLowDateTime

            idle_ticks = ticks(idle)
            return idle_ticks, ticks(kernel) + ticks(user)
        try:
            with open("/proc/stat", encoding="utf-8") as handle:
                numbers = [int(part) for part in handle.readline().split()[1:]]
        except OSError:
            return 0, 0
        return numbers[3], sum(numbers)

    idle_a, total_a = snapshot()
    time.sleep(0.4)
    idle_b, total_b = snapshot()
    total = total_b - total_a
    if total <= 0:
        return 0
    return round(100 * (1 - ((idle_b - idle_a) / total)), 1)


def normalize_arch(machine: str) -> str:
    name = (machine or "").lower()
    if name in {"amd64", "x86_64"}:
        return "x86_64"
    if name in {"arm64", "aarch64"}:
        return "arm64"
    return name or "unknown"


def kernel_release() -> str:
    if os.name != "nt":
        try:
            output = subprocess.check_output(["uname", "-r"], text=True, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            output = ""
        if output.strip():
            return output.strip()
    return platform.release()


def boot_mode() -> str:
    if sys.platform == "darwin":
        return ""
    if os.name != "nt":
        return "UEFI" if os.path.isdir("/sys/firmware/efi") else "BIOS"
    for command in (
        ["bcdedit"],
        ["powershell", "-NoProfile", "-Command", "(Get-ComputerInfo).BiosFirmwareType"],
    ):
        try:
            output = subprocess.check_output(command, text=True, stderr=subprocess.DEVNULL, timeout=8)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        lowered = output.lower()
        if "uefi" in lowered or "\\efi\\" in lowered or "/efi/" in lowered:
            return "UEFI"
        if "bios" in lowered:
            return "BIOS"
    return ""


def _ipv4(text: str) -> bool:
    parts = text.split(".")
    if len(parts) != 4:
        return False
    try:
        return all(part.isdigit() and 0 <= int(part) <= 255 for part in parts)
    except ValueError:
        return False


def local_ips() -> list[str]:
    found: set[str] = set()
    commands = [["ipconfig"]] if os.name == "nt" else [["hostname", "-I"], ["ip", "-4", "addr"]]
    for command in commands:
        try:
            output = subprocess.check_output(command, text=True, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        for token in output.replace(":", " ").replace("/", " ").split():
            if _ipv4(token) and not token.startswith("127."):
                found.add(token)
    if not found:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
            probe.close()
        except OSError:
            address = ""
        if _ipv4(address) and not address.startswith("127."):
            found.add(address)
    return sorted(found)


def _split_endpoint(endpoint: str) -> tuple[str, int] | None:
    text = endpoint.strip().strip("[]")
    host, separator, port_text = text.rpartition(":")
    if not separator or not port_text.isdigit():
        return None
    host = host.strip("[]")
    return host, int(port_text)


def _remember(rows: list[dict], seen: set[tuple], remote_ip: str, remote_port: int, local_port: int) -> None:
    if remote_ip in LOOPBACK or remote_ip.startswith("127.") or remote_port <= 0:
        return
    key = (remote_ip, remote_port, local_port)
    if key in seen:
        return
    seen.add(key)
    rows.append({"remote_ip": remote_ip, "remote_port": remote_port, "local_port": local_port})


def dedupe_connections(rows: list[dict], limit: int = 100) -> list[dict]:
    cleaned: list[dict] = []
    seen: set[tuple] = set()
    ordered = sorted(
        rows,
        key=lambda item: (
            str(item.get("remote_ip") or ""),
            int(item.get("remote_port") or 0),
            int(item.get("local_port") or 0),
        ),
    )
    for item in ordered:
        try:
            remote_port = int(item.get("remote_port"))
            local_port = int(item.get("local_port") or 0)
        except (TypeError, ValueError):
            continue
        _remember(cleaned, seen, str(item.get("remote_ip") or ""), remote_port, local_port)
        if len(cleaned) >= limit:
            break
    return cleaned


def _hex_ipv4(value: str) -> str:
    raw = bytes.fromhex(value)
    return ".".join(str(part) for part in raw[::-1])


def parse_proc_net_tcp(text: str) -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple] = set()
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4 or parts[3] != "01":
            continue
        local = parts[1].split(":")
        remote = parts[2].split(":")
        if len(local) != 2 or len(remote) != 2 or len(remote[0]) != 8:
            continue
        _remember(rows, seen, _hex_ipv4(remote[0]), int(remote[1], 16), int(local[1], 16))
    return dedupe_connections(rows)


def parse_ss(text: str) -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple] = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[0].lower() != "tcp" or parts[1].upper() != "ESTAB":
            continue
        local = _split_endpoint(parts[4])
        remote = _split_endpoint(parts[5])
        if local is None or remote is None:
            continue
        _remember(rows, seen, remote[0], remote[1], local[1])
    return dedupe_connections(rows)


def parse_netstat(text: str) -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple] = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0].upper() != "TCP" or parts[3].upper() != "ESTABLISHED":
            continue
        local = _split_endpoint(parts[1])
        remote = _split_endpoint(parts[2])
        if local is None or remote is None:
            continue
        _remember(rows, seen, remote[0], remote[1], local[1])
    return dedupe_connections(rows)


def established_connections() -> list[dict]:
    if os.name == "nt":
        try:
            output = subprocess.check_output(
                ["netstat", "-ano", "-p", "TCP"], text=True, stderr=subprocess.DEVNULL, timeout=8
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return []
        return parse_netstat(output)
    proc_path = "/proc/net/tcp"
    if os.path.isfile(proc_path):
        try:
            text = open(proc_path, encoding="utf-8").read()
        except OSError:
            text = ""
        else:
            return parse_proc_net_tcp(text)
    try:
        output = subprocess.check_output(["ss", "-tun"], text=True, stderr=subprocess.DEVNULL, timeout=8)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return []
    return parse_ss(output)


def _process_token(name: str) -> str:
    base = name.strip().strip('"').replace("\\", "/").rsplit("/", 1)[-1]
    if base.lower().endswith(".exe"):
        base = base[:-4]
    return base.lower()


def detect_services(process_names: list[str], ports: list[int]) -> list[str]:
    found: list[str] = []
    tokens = [_process_token(name) for name in process_names if str(name).strip() and _process_token(name) != "command"]
    for tag, names in WORKLOADS:
        if any(token == name or token.startswith(name) for token in tokens for name in names):
            found.append(tag)
    listening = {int(port) for port in ports}
    for port, tag in PORT_WORKLOADS.items():
        if port in listening and tag not in found:
            found.append(tag)
    return found


def running_processes() -> list[str]:
    command = ["tasklist", "/FO", "CSV", "/NH"] if os.name == "nt" else ["ps", "-eo", "comm"]
    try:
        output = subprocess.check_output(command, text=True, stderr=subprocess.DEVNULL, timeout=8)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return []
    names = []
    for line in output.splitlines():
        if os.name == "nt":
            if line.startswith('"'):
                names.append(line.split('"', 2)[1])
            continue
        names.append(line.strip())
    return names


def readiness_warnings(
    root_free_gb: float, linux: bool, tmp_ready: bool, python3: bool, mac: bool = False
) -> list[str]:
    warnings = []
    if mac:
        warnings.append(MAC_WARNING)
    if float(root_free_gb) < 2.0:
        warnings.append(LOW_DISK)
    if linux and not mac and not tmp_ready:
        warnings.append(TMP_WARNING)
    if linux and not mac and not python3:
        warnings.append(PYTHON_WARNING)
    return warnings


def tmp_ready() -> bool:
    return os.path.isdir("/tmp") and os.access("/tmp", os.W_OK | os.X_OK)


def python3_ready() -> bool:
    return sys.version_info >= (3,) or shutil.which("python3") is not None


def sample() -> dict:
    ram_mb, ram_used_mb = memory_mb()
    disk_root = "C:\\" if os.name == "nt" else "/"
    disk = shutil.disk_usage(disk_root)
    gib = 1024**3
    root_free_gb = round(disk.free / gib, 1)
    ports = listening_ports()
    mac = sys.platform == "darwin"
    linux = os.name != "nt" and not mac
    return {
        "hostname": socket.gethostname(),
        "os_name": platform.platform(),
        "os_version": platform.release(),
        "kernel": kernel_release(),
        "arch": normalize_arch(platform.machine()),
        "boot_mode": boot_mode(),
        "local_ips": local_ips(),
        "cpu": os.cpu_count() or 1,
        "cpu_percent": cpu_percent(),
        "ram_mb": ram_mb,
        "ram_used_mb": ram_used_mb,
        "disk_gb": max(1, int(disk.total / gib)),
        "disk_used_gb": max(0, int(disk.used / gib)),
        "root_free_gb": root_free_gb,
        "ports": ports,
        "connections": established_connections(),
        "services": detect_services(running_processes(), ports),
        "readiness_warnings": readiness_warnings(root_free_gb, linux, tmp_ready(), python3_ready(), mac),
    }


def send(url: str, token: str, payload: dict) -> None:
    request = urllib.request.Request(
        url.rstrip("/") + "/api/agents/checkin",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Agent-Token": token},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()


def main() -> None:
    parser = argparse.ArgumentParser(description="Report this server to the migration tool")
    parser.add_argument("--url", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--interval", type=int, default=900)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    while True:
        payload = sample()
        send(args.url, args.token, payload)
        print(f"reported {payload['hostname']}")
        if args.once:
            return
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    main()
