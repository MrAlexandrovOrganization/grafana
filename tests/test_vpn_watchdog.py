import importlib.util
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "vpn_watchdog", Path(__file__).resolve().parents[1] / "scripts/vpn-watchdog.py"
)
watchdog = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watchdog)

LOGIN = b"<title>Grafana</title><script src='public/build/app.example.js'></script></html>"


class ProbeTests(unittest.TestCase):
    def test_response_classification(self):
        cases = (
            (0, LOGIN, "200 0.1", watchdog.Probe.READY),
            (18, LOGIN, "200 0.1", watchdog.Probe.ROUTE_FAILURE),
            (0, LOGIN[:-7], "200 0.1", watchdog.Probe.ROUTE_FAILURE),
            (0, b"", "502 0.1", watchdog.Probe.ROUTE_FAILURE),
            (28, b"", "000 0.1", watchdog.Probe.ROUTE_FAILURE),
            (28, b"", "000 0", watchdog.Probe.UNKNOWN),
            (60, b"", "000 0", watchdog.Probe.UNKNOWN),
            (0, b"", "403 0.1", watchdog.Probe.UNKNOWN),
        )
        for code, body, metadata, expected in cases:
            with self.subTest(code=code, metadata=metadata), patch.object(
                watchdog.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], code, body + b"\n" + metadata.encode()
                ),
            ):
                self.assertIs(watchdog.probe(watchdog.PUBLIC_LOGIN), expected)


class DockerNetworkRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch.object(watchdog.subprocess, "run"))
        self.enterContext(patch.dict(watchdog.os.environ, {}, clear=True))
        self.grafana = {
            "Status": "exited",
            "Error": "cannot join network of a non running container: tailnet-id",
            "StartedAt": "app-start",
        }
        self.tailnet = {
            "Status": "running", "Health": {"Status": "healthy"}, "StartedAt": "sidecar-start",
        }

    def inspection(self, network="container:tailnet-id", policy="unless-stopped"):
        containers = [
            ["grafana-id", self.grafana, network, policy],
            ["tailnet-id", self.tailnet, "bridge", "unless-stopped"],
        ]
        self.run.return_value = subprocess.CompletedProcess(
            [], 0, "\n".join(map(json.dumps, containers)).encode()
        )
        return self.run.return_value

    def test_starts_only_grafana_after_tailnet_is_ready(self):
        self.inspection()
        with patch.dict(watchdog.os.environ, {"CONTAINER_NAME_PREFIX": "dev-"}):
            self.assertTrue(watchdog.recover_docker_network())
        inspect, recheck, start = self.run.call_args_list
        self.assertEqual(inspect.args[0][-2:], ["dev-grafana", "dev-grafana-tailnet"])
        self.assertEqual(recheck, inspect)
        self.assertEqual(start.args[0], ["docker", "container", "start", "grafana-id"])

    def test_waits_for_tailnet_health_and_matching_namespace(self):
        self.grafana.update(Status="running", Error="")
        self.tailnet["Health"]["Status"] = "starting"
        self.inspection()
        self.assertFalse(watchdog.recover_docker_network())
        self.tailnet["Health"]["Status"] = "healthy"
        self.inspection(network="container:old-tailnet-id")
        self.assertFalse(watchdog.recover_docker_network())
        self.assertEqual(self.run.call_count, 2)

    def test_leaves_manual_stops_alone(self):
        self.grafana["Error"] = ""
        self.inspection()
        self.assertFalse(watchdog.recover_docker_network())
        self.grafana.update(Status="running")
        self.inspection(policy="no")
        self.assertFalse(watchdog.recover_docker_network())
        self.assertEqual(self.run.call_count, 2)

    def test_missing_container_does_not_trigger_start(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, b"")
        self.assertFalse(watchdog.recover_docker_network())
        self.run.assert_called_once()

    def test_restarts_only_grafana_when_running_in_a_different_namespace(self):
        self.grafana.update(Status="running", Error="")
        inspection = self.inspection()
        self.tailnet["Health"]["Log"] = [{"ExitCode": 0}]
        self.run.side_effect = [
            inspection,
            subprocess.CompletedProcess([], 0, b"net:[101]\n"),
            subprocess.CompletedProcess([], 0, b"net:[102]\n"),
            self.inspection(),
            subprocess.CompletedProcess([], 0),
        ]
        self.assertTrue(watchdog.recover_docker_network())
        inspect, app_namespace, sidecar_namespace, recheck, restart = self.run.call_args_list
        self.assertEqual(
            app_namespace.args[0],
            ["docker", "exec", "grafana-id", "readlink", watchdog.NETWORK_NAMESPACE],
        )
        self.assertEqual(
            sidecar_namespace.args[0],
            ["docker", "exec", "tailnet-id", "readlink", watchdog.NETWORK_NAMESPACE],
        )
        self.assertEqual(recheck, inspect)
        self.assertEqual(restart.args[0], ["docker", "container", "restart", "--time", "10", "grafana-id"])

    def test_skips_running_grafana_when_namespace_is_shared_or_a_probe_fails(self):
        self.grafana.update(Status="running", Error="")
        shared = subprocess.CompletedProcess([], 0, b"net:[101]\n")
        unavailable = subprocess.CompletedProcess([], 1, b"")
        for sidecar_namespace in (shared, unavailable):
            with self.subTest(returncode=sidecar_namespace.returncode):
                self.run.reset_mock()
                self.run.side_effect = [self.inspection(), shared, sidecar_namespace]
                self.assertFalse(watchdog.recover_docker_network())
                self.assertEqual(self.run.call_count, 3)

    def test_skips_restart_when_sidecar_changes_after_the_probe(self):
        self.grafana.update(Status="running", Error="")
        inspection = self.inspection()
        self.tailnet["StartedAt"] = "new-sidecar-start"
        self.run.side_effect = [
            inspection,
            subprocess.CompletedProcess([], 0, b"net:[101]\n"),
            subprocess.CompletedProcess([], 0, b"net:[102]\n"),
            self.inspection(),
        ]
        self.assertFalse(watchdog.recover_docker_network())
        self.assertEqual(self.run.call_count, 4)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.state = Path(directory)
        self.docker_network = self.enterContext(
            patch.object(watchdog, "recover_docker_network", return_value=False)
        )
        self.probe = self.enterContext(patch.object(watchdog, "probe"))
        self.recover = self.enterContext(patch.object(watchdog.subprocess, "run"))
        self.enterContext(patch.object(watchdog.time, "sleep"))

    def test_recovers_sustained_path_failure_once_and_confirms_public_login(self):
        self.probe.side_effect = [
            watchdog.Probe.ROUTE_FAILURE, watchdog.Probe.READY,
        ] * 3 + [watchdog.Probe.READY]
        watchdog.check(self.state)
        self.recover.assert_called_once_with(["make", "recover-vpn"], check=True, timeout=150)
        self.assertEqual(self.probe.call_count, 7)

        watchdog.check(self.state)
        self.assertEqual(self.recover.call_count, 1)
        self.assertEqual(self.probe.call_count, 7)

    def test_docker_network_recovery_runs_even_during_vpn_cooldown(self):
        (self.state / "last-recovery").touch()
        self.docker_network.return_value = True
        watchdog.check(self.state)
        self.docker_network.assert_called_once()
        self.probe.assert_not_called()
        self.recover.assert_not_called()

    def test_does_not_recover_transient_failure(self):
        self.probe.side_effect = [watchdog.Probe.ROUTE_FAILURE, watchdog.Probe.READY, watchdog.Probe.READY]
        watchdog.check(self.state)
        self.recover.assert_not_called()

    def test_does_not_recover_unhealthy_local_grafana(self):
        self.probe.return_value = watchdog.Probe.ROUTE_FAILURE
        watchdog.check(self.state)
        self.recover.assert_not_called()
