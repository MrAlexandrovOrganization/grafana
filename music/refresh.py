"""One private WSL refresh. No credentials or listening data in arguments or logs."""

import http.client
import json
import os
import runpy
import socket
import stat
import sys
import tempfile
from pathlib import Path

from music.dashboard import dashboard

HOME = Path.home()
ROOT = HOME / ".monitoring/grafana-dashboards"
FOLDER = "Фонотека"
DEST = ROOT / FOLDER / "music-private-v1.json"
OWNER = HOME / ".local/share/music-library/owner.sock"
UID = "music-private-v1"
MARKER = "music-library-v1-managed"


class OwnerConnection(http.client.HTTPConnection):
    def connect(self):
        info = OWNER.lstat()
        if (
            not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(15)
        self.sock.connect(str(OWNER))


def get(path):
    conn = OwnerConnection("127.0.0.1", 8731)
    try:
        conn.request("GET", "/api/" + path)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError
        limit = 160 * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError
        return json.loads(raw)
    finally:
        conn.close()


def snapshot(read=get):
    catalog = read("catalog?archive")
    for _ in range(3):
        before = read("v1/stats")
        events = read("v1/listening")
        if before == read("v1/stats"):
            result = dashboard(catalog, events, before)
            result["tags"] = [MARKER]
            result["panels"][0]["options"]["content"] += (
                " Данные проверяются каждую минуту. Для новых данных откройте страницу заново."
            )
            result["panels"][0]["gridPos"]["h"] += 2
            for panel in result["panels"][1:]:
                panel["gridPos"]["y"] += 2
            return json.loads(json.dumps(result, allow_nan=False))
    raise RuntimeError


def private_org(api):
    settings = api("admin/settings")
    users = api("org/users")
    return (
        api("org")["id"] == 1
        and len(users) == 1
        and users[0]["userId"] == 1
        and users[0]["role"] == "Admin"
        and users[0]["login"] == "admin"
        and all(not u["isAdmin"] or u["id"] == 1 for u in api("users"))
        and all(
            settings[section][key] == "false"
            for section, key in (
                ("auth.anonymous", "enabled"),
                ("auth.proxy", "enabled"),
                ("users", "allow_sign_up"),
            )
        )
        and not api("org/invites")
        and not api("auth/keys")
        and api("serviceaccounts/search")["totalCount"] == 0
        and api("dashboards/public-dashboards")["totalCount"] == 0
    )


def publish(api, result, root=ROOT):
    folder = root / FOLDER
    dest = folder / DEST.name
    if (
        root.resolve() != root
        or root.parent.stat().st_mode & 0o077
        or folder.is_symlink()
        or dest.is_symlink()
    ):
        raise PermissionError
    existing = dest.exists()
    if existing:
        old = json.loads(dest.read_bytes())
        if old.get("uid") != UID or old.get("tags") != [MARKER]:
            raise FileExistsError
    if not private_org(api):
        if existing:
            dest.unlink()
        raise PermissionError
    if not existing:
        if folder.exists() and any(folder.iterdir()):
            raise FileExistsError
        if api("search?dashboardUIDs=" + UID):
            raise FileExistsError
        if any(f["title"] == FOLDER for f in api("search?type=dash-folder&limit=1000")):
            raise FileExistsError
    elif old == result:
        return False
    if not folder.exists():
        folder.mkdir(mode=0o755)
        folder.chmod(0o755)
    # The private parent (0700) is outside the Grafana bind mount.
    with tempfile.NamedTemporaryFile(dir=root.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(json.dumps(result, ensure_ascii=False, allow_nan=False).encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            os.fchmod(tmp.fileno(), 0o644)
            if existing:
                os.replace(name, dest)
            else:
                os.link(name, dest)
        finally:
            name.unlink(missing_ok=True)
    return True


def main():
    api = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/grafana-probes.py")
    )["api"]
    # Reuse the read-only, organization-pinned Grafana probe.
    data = snapshot()
    print("updated" if publish(api, data) else "unchanged")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - never log API payloads or track metadata
        print("Music refresh failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
