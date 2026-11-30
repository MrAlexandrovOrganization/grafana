#!/usr/bin/env python3
"""Recover Grafana after a Docker startup race or a public ingress failure."""

from enum import Enum, auto
import json
import os
from pathlib import Path
import subprocess
import time


LOCAL_LOGIN = "http://127.0.0.1:3000/login"
PUBLIC_LOGIN = "https://grafana.mralexandrov.duckdns.org/login"
COOLDOWN_SECONDS = 300


class Probe(Enum):
    READY = auto()
    ROUTE_FAILURE = auto()
    UNKNOWN = auto()


def probe(url):
    result = subprocess.run(
        [
            "curl", "--disable", "--silent", "--noproxy", "*",
            "--connect-timeout", "3", "--max-time", "8", "--max-filesize", "262144",
            "--write-out", "\n%{http_code} %{time_appconnect}", url,
        ],
        stdout=subprocess.PIPE,
        timeout=10,
        check=False,
    )
    body, _, metadata = result.stdout.rpartition(b"\n")
    fields = metadata.split()
    if len(fields) != 2:
        return Probe.UNKNOWN
    status, tls_time = fields
    if status == b"200":
        if (
            result.returncode == 0
            and b"</html>" in body
            and b"<title>Grafana</title>" in body
            and b"public/build/app." in body
        ):
            return Probe.READY
        return Probe.ROUTE_FAILURE
    if status in (b"502", b"503", b"504"):
        return Probe.ROUTE_FAILURE
    if float(tls_time) > 0 and result.returncode in (28, 52, 56):
        return Probe.ROUTE_FAILURE
    return Probe.UNKNOWN


def recover_startup():
    docker = os.environ.get("DOCKER", "docker")
    prefix = os.environ.get("CONTAINER_NAME_PREFIX", "")
    result = subprocess.run(
        [
            docker, "container", "inspect", "--format",
            '[{{json .Id}},{{json .State}},{{json .HostConfig.NetworkMode}},'
            '{{json .HostConfig.RestartPolicy.Name}}]',
            prefix + "grafana", prefix + "grafana-tailnet",
        ],
        capture_output=True,
        timeout=10,
        check=False,
    )
    if result.returncode:
        # The Docker daemon might still be starting, or the stack might be down for maintenance.
        return False

    (grafana_id, grafana, network, restart_policy), (tailnet_id, tailnet, _, _) = [
        json.loads(line) for line in result.stdout.splitlines()
    ]
    if (
        grafana["Status"] != "exited"
        or not grafana["Error"].startswith("cannot join network of a non running container:")
        or restart_policy != "unless-stopped"
        or network != f"container:{tailnet_id}"
        or tailnet["Status"] != "running"
        or tailnet.get("Health", {}).get("Status") != "healthy"
    ):
        return False

    subprocess.run(
        [docker, "container", "start", grafana_id],
        stdout=subprocess.DEVNULL,
        check=True,
        timeout=30,
    )
    print("Started Grafana after its Docker network namespace became ready.", flush=True)
    return True


def check(state_dir):
    if recover_startup():
        return

    last_recovery = state_dir / "last-recovery"
    if last_recovery.exists():
        elapsed = time.time() - last_recovery.stat().st_mtime
        if 0 <= elapsed < COOLDOWN_SECONDS:
            return

    for attempt in range(3):
        if probe(PUBLIC_LOGIN) is not Probe.ROUTE_FAILURE:
            return
        if probe(LOCAL_LOGIN) is not Probe.READY:
            return
        if attempt < 2:
            time.sleep(5)

    last_recovery.touch()
    print(
        "Public Grafana login failed three times while local login was healthy. Recovering.",
        flush=True,
    )
    subprocess.run(["make", "recover-vpn"], check=True, timeout=150)

    for attempt in range(3):
        if probe(PUBLIC_LOGIN) is Probe.READY:
            print("Public Grafana login recovered.", flush=True)
            return
        if attempt < 2:
            time.sleep(5)
    raise SystemExit("Public Grafana login is still unavailable after recovery.")


if __name__ == "__main__":
    check(Path(os.environ["STATE_DIRECTORY"]))
