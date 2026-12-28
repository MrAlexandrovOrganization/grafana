#!/usr/bin/env python3
"""Read-only checks from Grafana's own network namespace, exported to Alloy."""

import concurrent.futures
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import tempfile
import time


# Match provisioning/dashboards and the alert group, independent of the admin UI session.
ORG_ID = 1
PEERS = {"russia": "100.64.0.5", "finland": "100.64.0.6"}
REGIONS = ("900", "901")
POSTGRES = {"postgres", "grafana-postgresql-datasource"}
UID = re.compile(r"[a-zA-Z0-9_-]{1,40}")
# The basic auth header never enters docker/curl argv, logs or the metrics file.
API = """
set -eu
auth=$(printf 'admin:%s' "${GF_SECURITY_ADMIN_PASSWORD:?}" | base64 | tr -d '\\n')
printf 'header = "Authorization: Basic %s"\\n' "$auth" |
    curl --disable -K - --noproxy '*' -fsS --connect-timeout 2 --max-time 8 \\
        --max-filesize 2097152 "$@"
"""


def execute(container, *args):
    name = os.environ.get("CONTAINER_NAME_PREFIX", "") + container
    result = subprocess.run(
        [os.environ.get("DOCKER", "docker"), "exec", name, *args],
        capture_output=True, timeout=11, check=True,
    )
    return result.stdout.decode()


def api(path, body=None):
    args = ["sh", "-c", API, "api", "-H", f"X-Grafana-Org-Id: {ORG_ID}",
            "http://127.0.0.1:3000/api/" + path]
    if body is not None:
        args += ["-H", "Content-Type: application/json", "--data-binary", json.dumps(body)]
    return json.loads(execute("grafana", *args))


def inventory():
    sources = {}
    for ds in api("datasources"):
        if ds["type"] not in POSTGRES:
            continue
        if ds["orgId"] != ORG_ID:
            raise ValueError("unexpected datasource organization")
        uid = ds["uid"]
        if not UID.fullmatch(uid) or uid in sources:
            raise ValueError("invalid datasource inventory")
        sources[uid] = ds["type"]
    return sources


def sql(uid, plugin):
    now = int(time.time() * 1000)
    response = api("ds/query", {
        "from": str(now - 60000), "to": str(now),
        "queries": [{
            "refId": "A", "datasource": {"type": plugin, "uid": uid},
            "format": "table", "rawSql": "SELECT 1 AS probe",
            "intervalMs": 60000, "maxDataPoints": 1,
        }],
    })
    result = response["results"]["A"]
    return (result.get("status", 200) == 200 and not result.get("error")
            and result["frames"][0]["data"]["values"] == [[1]])


def vpn_path(ip):
    # A DERP pong is a valid reply even if the second attempt is still relayed.
    output = execute("grafana-tailnet", "tailscale", "ping", "--c=2",
                     "--timeout=2s", "--until-direct=false", ip)
    replies = re.findall(r"^pong from .* via (\S+) in ", output, re.MULTILINE)
    if not replies:
        return None
    via = replies[-1]
    if via.startswith("DERP("):
        return "derp"
    if via.startswith("peer-relay("):
        return "peer_relay"
    ipaddress.ip_address(via.rsplit(":", 1)[0].strip("[]"))
    return "direct"


def derp_node(node):
    # Probe the HTTPS endpoint, not just UDP STUN. For IP-only DERP nodes
    # Tailscale pins the SHA-256 of the entire leaf certificate, not the SPKI.
    host = node["HostName"]
    port = int(node.get("DERPPort") or 443)
    pin = node.get("CertName", "")
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", host) or not 1 <= port <= 65535:
        return False
    args = ["curl", "--disable", "--noproxy", "*", "--connect-timeout", "3",
            "--max-time", "5", "--max-filesize", "4096", "-fsS", "-o", "/dev/null"]
    if node.get("IPv4"):
        address = ipaddress.IPv4Address(node["IPv4"])
        args += ["--resolve", f"{host}:{port}:{address}"]
    if pin:
        if not re.fullmatch(r"sha256-raw:[0-9a-f]{64}", pin):
            return False
        # Public, unauthenticated request. Verify the pinned leaf below.
        args += ["--insecure"]
    output = execute("grafana", *args, "-w", "%{response_code}\\n%{certs}",
                     f"https://{host}:{port}/derp/probe")
    status, _, certs = output.partition("\n")
    if status != "200":
        return False
    if pin:
        pem = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", certs, re.S)
        if not pem:
            return False
        der = ssl.PEM_cert_to_DER_cert(pem[0])
        return hashlib.sha256(der).hexdigest() == pin.split(":")[1]
    return True


def checked(fn, *args):
    # Do not let an exception include a command line, HTTP response or address
    # in the journal. Keep the remaining checks independent.
    try:
        return fn(*args)
    except (OSError, ValueError, TypeError, IndexError, KeyError, AttributeError,
            subprocess.SubprocessError):
        return None


def region_up(nodes):
    return any(checked(derp_node, node) for node in nodes if not node.get("STUNOnly"))


def probe_sql(uid, plugin):
    start = time.monotonic()
    ok = checked(sql, uid, plugin)
    return int(bool(ok)), time.monotonic() - start


def collect():
    lines = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        routes = {peer: pool.submit(checked, vpn_path, ip) for peer, ip in PEERS.items()}
        sources = pool.submit(checked, inventory)
        derp = checked(lambda: json.loads(execute(
            "grafana-tailnet", "tailscale", "debug", "derp-map"))["Regions"]) or {}
        relays = {region: pool.submit(checked, region_up, derp.get(region, {}).get("Nodes", []))
                  for region in REGIONS}
        sources = sources.result() or {}
        lines.append(f"grafana_probe_discovery_up {int(bool(sources))}")
        queries = {uid: pool.submit(probe_sql, uid, plugin) for uid, plugin in sources.items()}
        required = os.environ.get("GRAFANA_REQUIRED_POSTGRES_UIDS", "").split()
        for uid in sorted(set(required) | sources.keys()):
            if not UID.fullmatch(uid):
                raise ValueError("invalid required datasource UID")
            label = f'{{datasource="{uid}",org_id="{ORG_ID}"}}'
            if uid in queries:
                up, duration = queries[uid].result()
                lines.append(f"grafana_probe_sql_duration_seconds{label} {duration:.6f}")
            else:
                up = 0
            lines.append(f"grafana_probe_sql_up{label} {up}")
        for peer, future in routes.items():
            path = future.result()
            lines.append(f'grafana_probe_vpn_up{{peer="{peer}"}} {int(path is not None)}')
            for kind in ("direct", "derp", "peer_relay"):
                lines.append(f'grafana_probe_vpn_path{{peer="{peer}",path="{kind}"}} {int(path == kind)}')
        for region, future in relays.items():
            lines.append(f'grafana_probe_derp_up{{region="{region}"}} {int(bool(future.result()))}')
    lines.append(f"grafana_probe_last_run_timestamp_seconds {int(time.time())}")
    return "\n".join(lines) + "\n"


def publish(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            temp.chmod(0o644)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    publish(Path(os.environ["GRAFANA_PROBE_FILE"]), collect())
