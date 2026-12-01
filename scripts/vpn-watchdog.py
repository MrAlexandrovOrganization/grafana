#!/usr/bin/env python3
"""Recover Grafana after Docker network namespace or public ingress failures."""

from enum import Enum, auto
import json
import os
from pathlib import Path
import subprocess
import time


LOCAL_LOGIN = "http://127.0.0.1:3000/login"
PUBLIC_LOGIN = "https://grafana.mralexandrov.duckdns.org/login"
COOLDOWN_SECONDS = 300
NETWORK_NAMESPACE = "/proc/self/ns/net"
CONTAINER_FORMAT = (
    '[{{json .Id}},{{json .State}},'
    '{{json .HostConfig.NetworkMode}},{{json .HostConfig.RestartPolicy.Name}}]'
)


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


def inspect_containers(docker, names):
    result = subprocess.run(
        [docker, "container", "inspect", "--format", CONTAINER_FORMAT, *names],
        capture_output=True,
        timeout=10,
        check=False,
    )
    if result.returncode:
        return []

    containers = []
    for line in result.stdout.splitlines():
        container_id, state, network, restart_policy = json.loads(line)
        # Healthcheck logs can change between inspections without a state change.
        recovery_state = {
            "Status": state["Status"],
            "Error": state.get("Error", ""),
            "StartedAt": state["StartedAt"],
            "Health": state.get("Health", {}).get("Status"),
        }
        containers.append((container_id, recovery_state, network, restart_policy))
    return containers


def network_namespace(docker, container_id):
    result = subprocess.run(
        [docker, "exec", container_id, "readlink", NETWORK_NAMESPACE],
        capture_output=True,
        timeout=5,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else b""


def recover_docker_network():
    docker = os.environ.get("DOCKER", "docker")
    prefix = os.environ.get("CONTAINER_NAME_PREFIX", "")
    names = (prefix + "grafana", prefix + "grafana-tailnet")
    containers = inspect_containers(docker, names)
    if len(containers) != 2:
        # Docker may be starting, or the stack may be down for maintenance.
        return False
    (grafana_id, grafana, network, restart_policy), (tailnet_id, tailnet, _, _) = containers
    if (
        restart_policy != "unless-stopped"
        or network != f"container:{tailnet_id}"
        or tailnet["Status"] != "running"
        or tailnet["Health"] != "healthy"
    ):
        return False

    if grafana["Status"] == "running":
        grafana_namespace = network_namespace(docker, grafana_id)
        tailnet_namespace = network_namespace(docker, tailnet_id)
        if not grafana_namespace or not tailnet_namespace or grafana_namespace == tailnet_namespace:
            return False
        command = ["restart", "--time", "10"]
        message = "Restarted Grafana after detecting a detached network namespace."
    elif (
        grafana["Status"] == "exited"
        and grafana["Error"].startswith("cannot join network of a non running container:")
    ):
        command = ["start"]
        message = "Started Grafana after its Docker network namespace became ready."
    else:
        return False

    # A manual stop or a new sidecar generation can invalidate the diagnosis.
    if inspect_containers(docker, names) != containers:
        return False
    subprocess.run(
        [docker, "container", *command, grafana_id],
        stdout=subprocess.DEVNULL,
        check=True,
        timeout=30,
    )
    print(message, flush=True)
    return True


def check(state_dir):
    if recover_docker_network():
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
