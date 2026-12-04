"""Read-only checks for the dev-main watch: each command has a timeout, each parser is pure and tested.

Nothing here changes the host. Every collector returns plain values; ``gather`` turns one pass into ``Checks``.
Parsers never keep or return log text: they reduce output to booleans, counts and dates.
"""
from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from .decide import Checks

APP_CONTAINERS = ("chat-proc", "chat-ingress", "metrics", "web-proxy")
VM_HUNG_PATTERNS = (re.compile(r"virtio_net .*TX timeout"), re.compile(r"no route to host"))


@dataclass(frozen=True)
class Config:
    compose_project: str = "custom-ui-managed-infra"
    workdir: Path = Path.home() / ".kdcube/kdcube-runtime/demo-tenant__demo-project"
    board_url: str = ("http://localhost:5173/api/integrations/bundles/demo-tenant/demo-project/"
                      "problem-board@1-0/public/mcp/problem_board")
    vault_server_cert: Path = Path.home() / ".kdcube/host-vault/demo-functional/tls/server.crt"
    vault_client_cert: Path = Path.home() / ".kdcube/host-vault-identities/demo-tenant__demo-project/host-vault-client.crt"
    docker_backend_log: Path = Path.home() / "Library/Containers/com.docker.docker/Data/log/host/com.docker.backend.log"
    data_volume: Path = Path("/System/Volumes/Data")


def _run(argv: Sequence[str], timeout: float) -> tuple[int, str]:
    """Run a read-only command; a timeout or a missing binary is a failed check, never an exception."""
    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
        return done.returncode, done.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return 124, ""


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


def window_process_running(ps_lines: str) -> bool:
    return any(WINDOW_PROCESS.search(line) for line in ps_lines.splitlines() if "devmain_watch" not in line)


# ── collectors (read-only commands) ──────────────────────────────────────────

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
    if engine:
        _, ps = _run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"], timeout=15)
        states = parse_container_states(ps, cfg.compose_project)
        rc, logs = _run(["docker", "logs", "--since", "2m", f"{cfg.compose_project}-chat-ingress-1"], timeout=15)
        pool = count_pool_exhaustion(logs) > 0

    # The board, asked without any credential or worker session (works under launchd).
    rc, code = _run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "8", cfg.board_url], timeout=12)
    # curl prints 000 when the connection fails (refused, timeout): that is "down". No curl at all: "unknown".
    board_code = int(code.strip()) if code.strip().isdigit() else None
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

    return Checks(
        observed_at=now,
        engine_answers=engine,
        vm_network_hung=hung,
        app_containers_running=engine and all(is_up(states.get(s)) for s in APP_CONTAINERS),
        chat_proc_healthy=engine and is_healthy(states.get("chat-proc")),
        secrets_healthy=engine and is_healthy(states.get("kdcube-secrets")),
        board_answers=board_answer_from_status(board_code),
        window_process=window_process_running(procs),
        pool_exhaustion=pool,
        cert_days_left=min(days) if days else None,
        disk_free_gb=free_gb,
    )
