import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("probes", ROOT / "scripts/grafana-probes.py")
probes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probes)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"GRAFANA_REQUIRED_POSTGRES_UIDS": "primary"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.sources = [
            {"orgId": 1, "type": "postgres", "uid": "primary"},
            {"orgId": 1, "type": "grafana-postgresql-datasource", "uid": "auto"},
            {"type": "prometheus", "uid": "unrelated"},
        ]
        self.frames = [{"data": {"values": [[1]]}}]
        self.error = False
        self.timeout = False

    def fake(self, container, *args):
        if args[:2] == ("tailscale", "ping"):
            if args[-1] == probes.PEERS["finland"]:
                return "pong from peer (hidden) via DERP(hostkey-finland) in 4ms"
            return "pong from host (hidden) via 192.0.2.1:234 in 4ms"
        if args[:3] == ("tailscale", "debug", "derp-map"):
            return json.dumps({"Regions": {"900": {"Nodes": [{"HostName": "example.org"}]}}})
        if args[0] == "curl":
            return "200\n"
        if args[-1].endswith("/api/datasources"):
            return json.dumps(self.sources)
        self.assertIn("http://127.0.0.1:3000/api/ds/query", args)
        query = json.loads(args[-1])["queries"][0]
        self.assertEqual(query["rawSql"], "SELECT 1 AS probe")
        if query["datasource"]["uid"] == "primary":
            if self.timeout:
                raise subprocess.TimeoutExpired(["private data"], 1)
            if self.error:
                return json.dumps({"results": {"A": {"error": "secret", "frames": self.frames}}})
        return json.dumps({"results": {"A": {"status": 200, "frames": self.frames}}})

    def test_failure_does_not_hide_other_sources_and_recovers(self):
        with patch.object(probes, "execute", self.fake):
            for self.error, self.timeout in [(False, False), (True, False), (False, True), (False, False)]:
                result = probes.collect()
                up = int(not self.error and not self.timeout)
                self.assertIn(f'grafana_probe_sql_up{{datasource="primary",org_id="1"}} {up}', result)
                self.assertIn('grafana_probe_sql_up{datasource="auto",org_id="1"} 1', result)
                self.assertIn('grafana_probe_sql_duration_seconds{datasource="primary",org_id="1"} ', result)
                self.assertIn('grafana_probe_vpn_path{peer="finland",path="derp"} 1', result)
                self.assertIn('grafana_probe_vpn_path{peer="russia",path="direct"} 1', result)
                self.assertIn('grafana_probe_derp_up{region="900"} 1', result)
                self.assertIn('grafana_probe_derp_up{region="901"} 0', result)
                self.assertIn("grafana_probe_last_run_timestamp_seconds ", result)
                for forbidden in ("unrelated", "192.0.2.1", "secret", "private data", "example.org"):
                    self.assertNotIn(forbidden, result)

    def test_admin_selected_another_organization(self):
        def scoped_api(container, *args):
            if ("-H", "X-Grafana-Org-Id: 1") not in zip(args, args[1:]):
                return '[]' if args[-1].endswith("/datasources") else '{"results": {}}'
            return self.fake(container, *args)

        with patch.object(probes, "execute", scoped_api):
            self.assertEqual(probes.inventory()["primary"], "postgres")
            self.assertTrue(probes.sql("primary", "postgres"))
            self.sources[0]["orgId"] = 2
            with self.assertRaises(ValueError):
                probes.inventory()

    def test_relay_after_initial_derp(self):
        replies = (
            "pong from peer (hidden) via DERP(region) in 90ms\n"
            "pong from peer (hidden) via peer-relay(192.0.2.1:41642:vni:1) in 47ms\n"
        )
        with patch.object(probes, "execute", return_value=replies):
            self.assertEqual(probes.vpn_path("192.0.2.2"), "peer_relay")

    def test_wrong_result_and_deleted_source(self):
        with patch.object(probes, "execute", self.fake):
            self.frames[0]["data"]["values"] = [[0]]
            self.assertFalse(probes.sql("primary", "postgres"))
            self.sources.pop(0)
            result = probes.collect()
            self.assertIn('grafana_probe_sql_up{datasource="primary",org_id="1"} 0', result)
            self.assertNotIn('duration_seconds{datasource="primary",org_id="1"}', result)
            self.assertIn("grafana_probe_discovery_up 1", result)
            self.sources.clear()
            self.assertIn("grafana_probe_discovery_up 0", probes.collect())

    def test_inventory_and_docker_failures(self):
        self.sources[0]["uid"] = 'injected"\nlabel'
        with patch.object(probes, "execute", self.fake):
            metrics = probes.collect()
            self.assertNotIn("injected", metrics)
            self.assertIn("grafana_probe_discovery_up 0", metrics)
        with patch.object(probes, "execute", side_effect=FileNotFoundError):
            metrics = probes.collect()
            self.assertIn("grafana_probe_discovery_up 0", metrics)
            self.assertIn('grafana_probe_vpn_up{peer="finland"} 0', metrics)
            self.assertIn('grafana_probe_derp_up{region="900"} 0', metrics)

    def test_route_and_certificate(self):
        with patch.object(probes, "execute", return_value="pong from peer (ip) via peer-relay(remote) in 9ms"):
            self.assertEqual(probes.vpn_path("peer"), "peer_relay")
        node = {"HostName": "192.0.2.1", "IPv4": "192.0.2.1",
                "CertName": "sha256-raw:" + hashlib.sha256(b"abc").hexdigest()}
        cert = "200\nCert:-----BEGIN CERTIFICATE-----\nYWJj\n-----END CERTIFICATE-----\n"
        with patch.object(probes, "execute", return_value=cert):
            self.assertTrue(probes.derp_node(node))
            node["CertName"] = "sha256-raw:" + "0" * 64
            self.assertFalse(probes.derp_node(node))
        with patch.object(probes, "execute", return_value="302\n"):
            self.assertFalse(probes.derp_node({"HostName": "example.org"}))

    def test_publish_replaces_complete_file(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "collector" / "grafana.prom"
            probes.publish(target, "up 1\n")
            with target.open() as old:
                probes.publish(target, "up 0\n")
                self.assertEqual(old.read(), "up 1\n")
            self.assertEqual(target.read_text(), "up 0\n")
            self.assertEqual(target.stat().st_mode & 0o777, 0o644)
            self.assertEqual(list(target.parent.iterdir()), [target])
