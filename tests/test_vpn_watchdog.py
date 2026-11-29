import importlib.util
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


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.state = Path(directory)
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

    def test_does_not_recover_transient_failure(self):
        self.probe.side_effect = [watchdog.Probe.ROUTE_FAILURE, watchdog.Probe.READY, watchdog.Probe.READY]
        watchdog.check(self.state)
        self.recover.assert_not_called()

    def test_does_not_recover_unhealthy_local_grafana(self):
        self.probe.return_value = watchdog.Probe.ROUTE_FAILURE
        watchdog.check(self.state)
        self.recover.assert_not_called()
