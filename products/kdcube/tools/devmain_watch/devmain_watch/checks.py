"""Read-only checks for the dev-main watch: each command has a timeout, each parser is pure and tested.

Nothing here changes the host. Every collector returns plain values; ``gather`` turns one pass into ``Checks``.
Parsers never keep or return log text: they reduce output to booleans, counts and dates.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from .decide import Checks

APP_CONTAINERS = ("chat-proc", "chat-ingress", "metrics", "web-proxy")
VM_HUNG_PATTERNS = (re.compile(r"virtio_net .*TX timeout"), re.compile(r"no route to host"))
DEFAULT_PROBE_URL = Path(__file__).with_name("board-url.txt")


def _bundled_probe_url() -> str:
    try:
        return DEFAULT_PROBE_URL.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


@dataclass(frozen=True)
class Config:
    compose_project: str = "custom-ui-managed-infra"
    workdir: Path = Path.home() / ".kdcube/kdcube-runtime/demo-tenant__demo-project"
    board_url: str = field(default_factory=_bundled_probe_url)
    vault_server_cert: Path = Path.home() / ".kdcube/host-vault/demo-functional/tls/server.crt"
    vault_client_cert: Path = Path.home() / ".kdcube/host-vault-identities/demo-tenant__demo-project/host-vault-client.crt"
    docker_backend_log: Path = Path.home() / "Library/Containers/com.docker.docker/Data/log/host/com.docker.backend.log"
    # The public tunnel: Caddy on this port, and ngrok, which carries it. Checked only where this Caddyfile exists.
    tunnel_config: Path = Path.home() / ".kdcube/ngrok/site-app.Caddyfile"
    tunnel_port: int = 18080
    ngrok_api: str = "http://127.0.0.1:4040/api/tunnels"
    data_volume: Path = Path("/System/Volumes/Data")
    temp_root: Path = Path("/private/tmp")   # where agents' scratch folders grow (W335)
    workspace_roots: tuple = (Path.home() / ".kdcube/pb/workspaces", Path.home() / ".pb/workspaces")  # W471


TIMED_OUT = 124       # the command did not finish in time; it and every process it started were killed
NOT_RUN = 127         # no such binary, or the OS refused to start it
# After a kill, how long to wait for the process to be reaped. A process stuck in the kernel (an I/O wait on a full
# disk) can outlive SIGKILL; the watch leaves it behind rather than wait for it (14 Dec 2026: Docker hung on a full disk).
REAP_SECONDS = 2.0


def bounded_run(argv: Sequence[str], timeout: float) -> tuple[int, str]:
    """Run a command with a hard bound: ``(rc, stdout)``, ``TIMED_OUT`` or ``NOT_RUN``. It never hangs and never raises.

    ``subprocess.run(timeout=...)`` is not enough for the Docker CLI: after the timeout it kills only the direct child
    and then waits for it without a limit, and a child stuck in the kernel never comes back. Here the command runs in
    its own process group, the whole group is killed at the deadline, and the reap is bounded too. Output comes
    through a pipe, never a file: on a full disk a file could not be created or written, and the check would fail for
    the disk's sake, not the command's. A grandchild in another session that keeps the pipe open (a CLI plugin) makes
    the read run out of time, which counts as a timeout."""
    try:
        proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except OSError:
        return NOT_RUN, ""
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out.decode(errors="replace")
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=REAP_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.stdout.close()
        except OSError:
            pass
        return TIMED_OUT, ""


def _run(argv: Sequence[str], timeout: float) -> tuple[int, str]:
    """Run a read-only command; a timeout or a missing binary is a failed check, never an exception or a hang."""
    return bounded_run(argv, timeout)


# ── parsers (pure) ───────────────────────────────────────────────────────────

def parse_container_states(ps_lines: str, project: str) -> dict[str, str]:
    """``docker ps -a --format '{{.Names}}\\t{{.Status}}'`` lines -> {service: status} for one compose project."""
    states = {}
    prefix = f"{project}-"
    for line in ps_lines.splitlines():
        name, _, status = line.partition("\t")
        if name.startswith(prefix):
            service = name[len(prefix):].rsplit("-", 1)[0]
            states[service] = status.strip()
    return states


def parse_df_free_gb(df_text: str) -> Optional[float]:
    """``df -kP /`` output -> free GB of that filesystem, or None when it cannot be read."""
    lines = [line for line in df_text.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    fields = lines[-1].split()
    if len(fields) < 4 or not fields[3].isdigit():
        return None
    return int(fields[3]) * 1024 / 1e9


def is_up(status: Optional[str]) -> bool:
    """Running, whatever its health: health is judged separately (service_unhealthy goes to a person)."""
    return bool(status) and status.startswith("Up")


def is_healthy(status: Optional[str]) -> bool:
    return bool(status) and status.startswith("Up") and "(healthy)" in status


def vm_network_hung(backend_log_tail: str) -> bool:
    return any(p.search(line) for line in backend_log_tail.splitlines()[-200:] for p in VM_HUNG_PATTERNS)


def count_pool_exhaustion(ingress_log: str) -> int:
    return sum(1 for line in ingress_log.splitlines() if "Too many connections" in line)


def parse_not_after(openssl_output: str) -> Optional[dt.datetime]:
    """``openssl x509 -noout -enddate`` -> aware datetime (``notAfter=Mar  4 11:10:17 2027 GMT``)."""
    m = re.search(r"notAfter=(\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+GMT", openssl_output)
    if not m:
        return None
    return dt.datetime.strptime(" ".join(m.group(1).split()), "%b %d %H:%M:%S %Y").replace(tzinfo=dt.timezone.utc)


BOARD_UP_CODES = {200, 401, 405}   # 401 "Bearer access token is required" comes from the board app itself
WINDOW_PROCESS = re.compile(r"kdcube (refresh|start|stop|reload|bundle)\b|docker[- ]compose|docker build|buildx")


def board_answer_from_status(code: Optional[int]) -> Optional[bool]:
    """HTTP status of the board's public endpoint, asked without credentials -> answers / down / unknown."""
    if code is None:
        return None
    return code in BOARD_UP_CODES


def ngrok_carries(tunnels_json: str, port: int) -> bool:
    """ngrok's own local list of open tunnels names one that leads to ``port`` on this machine."""
    try:
        tunnels = json.loads(tunnels_json).get("tunnels") or []
        return any(str((t.get("config") or {}).get("addr", "")).rstrip("/").endswith(f":{port}") for t in tunnels)
    except (ValueError, AttributeError):
        return False


def tunnel_up(cfg: Config) -> Optional[bool]:
    """Caddy answers on its port and ngrok has its tunnel open, both asked on this machine, so the check costs the
    board nothing. None where no tunnel is set up, or without curl."""
    if not cfg.tunnel_config.exists():
        return None
    rc, code = _run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "5",
                     f"http://127.0.0.1:{cfg.tunnel_port}/"], timeout=8)
    if rc == NOT_RUN:
        return None
    if code.strip() in ("", "000"):
        return False
    _, tunnels = _run(["curl", "-s", "--max-time", "5", cfg.ngrok_api], timeout=8)
    return ngrok_carries(tunnels, cfg.tunnel_port)


def window_process_running(ps_lines: str) -> bool:
    return any(WINDOW_PROCESS.search(line) for line in ps_lines.splitlines() if "devmain_watch" not in line)


# Memory (Quickstart's "Docker hung under memory pressure"; on 2-3 Dec: about 50 MB free, swap 18 of 19.5 GB,
# fseventsd at 6.9 to 9.5 GB). Free pages alone are not a trigger: macOS keeps them low by design (dev-main showed
# 134 MB free at normal pressure on 4 Dec); they are read and recorded.
SWAP_USED_PRESSURE_PCT = 90.0
FSEVENTSD_PRESSURE_MB = 2048.0
KERNEL_PRESSURE_WARNING = 2         # kern.memorystatus_vm_pressure_level: 1 normal, 2 warning, 4 critical


def parse_vm_free_mb(vm_stat: str) -> Optional[float]:
    size = re.search(r"page size of (\d+) bytes", vm_stat)
    free = re.search(r"^Pages free:\s+(\d+)\.", vm_stat, re.M)
    if not size or not free:
        return None
    return int(free.group(1)) * int(size.group(1)) / 2**20


def parse_swapusage(text: str) -> Optional[tuple[float, float]]:
    """(used MB, total MB) from ``sysctl vm.swapusage``."""
    total = re.search(r"total = ([\d.]+)M", text)
    used = re.search(r"used = ([\d.]+)M", text)
    if not total or not used:
        return None
    return float(used.group(1)), float(total.group(1))


def parse_rss_mb(ps_rss_lines: str) -> Optional[float]:
    """The largest resident size, in MB, from ``ps -o rss=`` lines (KB)."""
    values = [int(v) for v in ps_rss_lines.split() if v.isdigit()]
    return max(values) / 1024 if values else None


FILE_TABLE_KEYS = ("kern.num_files", "kern.maxfiles", "kern.free_vnodes", "kern.maxvnodes")


def parse_sysctl_ints(text: str) -> dict[str, int]:
    """``sysctl name name ...`` lines (``name: 123``) -> {name: value}; a line that is not a number is left out."""
    found = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        if value.strip().isdigit():
            found[name.strip()] = int(value)
    return found


def memory_state(swap: Optional[tuple[float, float]], fseventsd_mb: Optional[float], level: Optional[int],
                 free_mb: Optional[float]) -> tuple[Optional[bool], tuple]:
    """(pressure: True, False, or None when nothing could be read; the readings, numbers only)."""
    readings, pressure, known = [], False, False
    if swap is not None and swap[1] > 0:
        known = True
        pct = 100 * swap[0] / swap[1]
        readings.append(f"swap_used_pct={pct:.0f}")
        pressure |= pct >= SWAP_USED_PRESSURE_PCT
    if fseventsd_mb is not None:
        known = True
        readings.append(f"fseventsd_mb={fseventsd_mb:.0f}")
        pressure |= fseventsd_mb >= FSEVENTSD_PRESSURE_MB
    if level is not None:
        known = True
        readings.append(f"pressure_level={level}")
        pressure |= level >= KERNEL_PRESSURE_WARNING
    if free_mb is not None:
        readings.append(f"free_mb={free_mb:.0f}")
    return (pressure if known else None), tuple(readings)


# ── collectors (read-only commands) ──────────────────────────────────────────

def go_cache_gb(timeout: float = 30) -> Optional[float]:
    """The shared Go build cache's size in decimal GB (``go env GOCACHE``, then ``du -sk``); None when unreadable.

    On 14 Dec 2026 dev-main's disk filled and cleaning this cache freed about 15 GiB: Go trims it only after five
    days unused and has no size cap. ``du`` over it takes about 15 s cold, so the runner reads it at most every
    ``GO_CACHE_EVERY_SECONDS``, and trims it over ``GO_CACHE_CAP_GB``."""
    rc, path = _run(["go", "env", "GOCACHE"], timeout=10)
    path = path.strip()
    if rc != 0 or not path or path == "off" or not Path(path).is_dir():
        return None
    rc, du = _run(["du", "-sk", path], timeout=timeout)
    size = du.split()[0] if du.split() else ""
    return int(size) * 1024 / 1e9 if rc == 0 and size.isdigit() else None



def gather(cfg: Config, now: Optional[float] = None) -> Checks:
    now = time.time() if now is None else now
    rc, _ = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=8)
    engine = rc == 0
    try:
        tail = cfg.docker_backend_log.read_text(errors="replace")[-200_000:] if cfg.docker_backend_log.exists() else ""
    except OSError:
        tail = ""
    hung = (not engine) and vm_network_hung(tail)

    states: dict[str, str] = {}
    pool = False
    vm_free_gb = None
    if engine:
        ps_rc, ps = _run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"], timeout=15)
        states = parse_container_states(ps, cfg.compose_project)
        logs_rc, logs = _run(["docker", "logs", "--since", "2m", f"{cfg.compose_project}-chat-ingress-1"], timeout=15)
        pool = count_pool_exhaustion(logs) > 0
        # Docker's own disk, as the stack sees it: on Docker Desktop the VM's fixed-size disk, which a build fills
        # long before the host's disk does. Read-only; no container is created.
        df_rc, df_text = _run(["docker", "exec", f"{cfg.compose_project}-chat-proc-1", "df", "-kP", "/"], timeout=10)
        vm_free_gb = parse_df_free_gb(df_text) if df_rc == 0 else None
        # Any Docker call that runs out of time means the engine is not answering for this pass, even after a quick
        # `docker info`: an engine that answers `info` and then hangs on `ps` is hung, and an empty `ps` must not read
        # as the stack being down (that would start the stack on a hung engine).
        if TIMED_OUT in (ps_rc, logs_rc, df_rc):
            engine, states, pool, vm_free_gb = False, {}, False, None

    # The board, asked without any credential or worker session (works under launchd).
    # curl prints 000 when the connection fails (refused, timeout): that is "down". No curl at all: "unknown".
    board_code = None
    if board_url := cfg.board_url.strip():
        _, code = _run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "8", "--", board_url], timeout=12)
        if code.strip().isdigit():
            board_code = int(code.strip())
    _, procs = _run(["ps", "-axo", "command="], timeout=10)

    days = []
    for cert in (cfg.vault_server_cert, cfg.vault_client_cert):
        _, out = _run(["openssl", "x509", "-in", str(cert), "-noout", "-enddate"], timeout=5)
        when = parse_not_after(out)
        if when is not None:
            days.append((when.timestamp() - now) / 86400)

    try:
        free_gb = shutil.disk_usage(cfg.data_volume).free / 1e9
    except OSError:
        free_gb = None

    # Memory, read-only: vm_stat, sysctl, and fseventsd's resident size by its exact PIDs.
    _, vm = _run(["vm_stat"], timeout=5)
    _, swap_text = _run(["sysctl", "vm.swapusage"], timeout=5)
    rc, level_text = _run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], timeout=5)
    level = int(level_text.strip()) if rc == 0 and level_text.strip().isdigit() else None
    _, pids = _run(["pgrep", "-x", "fseventsd"], timeout=5)
    pid_list = [p for p in pids.split() if p.isdigit()]
    fsevents_mb = parse_rss_mb(_run(["ps", "-o", "rss=", "-p", ",".join(pid_list)], timeout=5)[1]) if pid_list else None
    pressure, readings = memory_state(parse_swapusage(swap_text), fsevents_mb, level, parse_vm_free_mb(vm))

    # The system's open files and free file entries. Read whatever the exit code: one unknown name must not hide the rest.
    table = parse_sysctl_ints(_run(["sysctl", *FILE_TABLE_KEYS], timeout=5)[1])

    return Checks(
        observed_at=now,
        engine_answers=engine,
        vm_network_hung=hung,
        app_containers_running=engine and all(is_up(states.get(s)) for s in APP_CONTAINERS),
        chat_proc_healthy=engine and is_healthy(states.get("chat-proc")),
        secrets_healthy=engine and is_healthy(states.get("kdcube-secrets")),
        board_answers=board_answer_from_status(board_code),
        tunnel_up=tunnel_up(cfg),
        window_process=window_process_running(procs),
        pool_exhaustion=pool,
        cert_days_left=min(days) if days else None,
        disk_free_gb=free_gb,
        vm_disk_free_gb=vm_free_gb,
        memory_pressure=pressure,
        memory_readings=readings,
        open_files=table.get("kern.num_files"),
        max_files=table.get("kern.maxfiles"),
        free_vnodes=table.get("kern.free_vnodes"),
        max_vnodes=table.get("kern.maxvnodes"),
    )
