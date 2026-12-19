"""Tests for running several devices at once.

Author: Kornelis Poort
"""

import json
import os
import threading
import time
import unittest

os.environ.setdefault("BARDBOX_APP_CONFIG", "raspi/config/app_config.example.json")

import raspi.main as main
from raspi.drivers.spn1_driver import SPN1Driver
from raspi.drivers.wifi_node_driver import WiFiNodeDriver


class FakeRecorder:
    """Stand-in recorder that remembers its calls."""

    def __init__(self):
        """Set up the counters."""
        self.started = 0
        self.stopped = 0
        self.samples = []
        self.flush_due_calls = 0

    def start(self):
        """Count a start."""
        self.started += 1

    def stop(self):
        """Count a stop."""
        self.stopped += 1

    def add_reading(self, uid, reading):
        """Remember a sample."""
        self.samples.append((uid, reading))

    def flush_due(self):
        """Count a flush of due windows."""
        self.flush_due_calls += 1

    def flush_all(self):
        """Stand in for flushing all windows."""
        pass

    def status(self):
        """Return a sample status."""
        return {"recording_enabled": False, "data_root": "/tmp/test", "drivers": {}}


class FakeBackupManager:
    """Stand-in backup manager."""

    def status(self):
        """Return a sample status."""
        return {"enabled": False, "status": "ok"}


class MainMultiDeviceTest(unittest.TestCase):
    """Tests polling, routes and readings with an SPN1 and a Wi-Fi node."""

    def setUp(self):
        """Replace the app's devices and state with test versions."""
        self.original_drivers = main.DRIVERS
        self.original_primary = main.PRIMARY_DRIVER
        self.original_run_active = main.run_active
        self.original_readings = dict(main.latest_readings_by_uid)
        self.original_signatures = dict(main.last_recorded_signatures_by_uid)
        self.original_recorder = main.RECORDER
        self.original_backup_manager = main.BACKUP_MANAGER

        self.spn1 = SPN1Driver(uid="spn1-0001", port="/dev/null", baud=9600)
        self.wifi = WiFiNodeDriver(uid="bb-solar-pnl-001", host="192.0.2.10")

        self.spn1_reading = {
            "uid": "spn1-0001",
            "timestamp": "2026-07-15T12:00:00Z",
            "status": "ok",
            "data": {"total_w_m2": 10.1, "diffuse_w_m2": 4.2, "sun": 1},
            "extended": {},
            "raw": "10.1,4.2,1",
        }
        self.wifi_reading = {
            "uid": "bb-solar-pnl-001",
            "timestamp": "2026-07-15T12:00:01Z",
            "status": "ok",
            "data": {"panel_voltage_v": 9.497},
            "extended": {"voltage_ok": 1, "rssi_dbm": -46, "fw": "0.1.0", "wifi": 1},
            "raw": {"header": "HDR,v1,panel_voltage_v,voltage_ok,rssi_dbm", "read": "DAT,9.497,1,-46"},
        }

        self.spn1.get_reading = lambda: self.spn1_reading
        self.wifi.get_reading = lambda: self.wifi_reading
        self.wifi.get_info = lambda: {
            "uid": "bb-solar-pnl-001",
            "driver": "wifi_node",
            "transport": "wifi_tcp",
            "connection_state": "ok",
            "fw": "0.1.0",
        }

        main.DRIVERS = [self.spn1, self.wifi]
        main.PRIMARY_DRIVER = self.spn1
        main.latest_readings_by_uid = {}
        main.last_recorded_signatures_by_uid = {}
        main.run_active = False
        main.RECORDER = FakeRecorder()
        main.BACKUP_MANAGER = FakeBackupManager()

    def tearDown(self):
        """Restore the app's original state."""
        main.DRIVERS = self.original_drivers
        main.PRIMARY_DRIVER = self.original_primary
        main.run_active = self.original_run_active
        main.latest_readings_by_uid = self.original_readings
        main.last_recorded_signatures_by_uid = self.original_signatures
        main.RECORDER = self.original_recorder
        main.BACKUP_MANAGER = self.original_backup_manager

    def test_spn1_remains_configured_with_wifi_enabled(self):
        """Adding a Wi-Fi node keeps the SPN1."""
        self.assertTrue(any(isinstance(driver, SPN1Driver) for driver in main.DRIVERS))
        self.assertTrue(any(isinstance(driver, WiFiNodeDriver) for driver in main.DRIVERS))

    def test_start_and_stop_toggle_global_polling_state(self):
        """Start and stop change the run state."""
        main.start_run()
        self.assertTrue(main.is_run_active())
        self.assertEqual(main.RECORDER.started, 1)

        main.stop_run()
        self.assertFalse(main.is_run_active())
        self.assertEqual(main.RECORDER.stopped, 1)

    def test_spn1_routes_still_exist(self):
        """The SPN1 routes are available."""
        paths = {route.path for route in main.app.routes}

        self.assertIn("/spn1/status", paths)
        self.assertIn("/spn1/time", paths)
        self.assertIn("/spn1/time/sync", paths)
        self.assertIn("/start", paths)
        self.assertIn("/stop", paths)

    def test_application_does_not_schedule_backup_loop(self):
        """The web app does not run backups itself."""
        self.assertFalse(hasattr(main, "backup_loop"))

    def test_configured_wifi_nodes_are_config_derived(self):
        """The node list comes from the configuration."""
        nodes = main.configured_wifi_nodes(
            {
                "drivers": [
                    {"driver": "wifi_node", "uid": "bb-solar-pnl-001", "config": {"host": "192.0.2.10", "port": 1234}},
                    {"driver": "spn1", "uid": "spn1-0001", "config": {"port": "/dev/null"}},
                ]
            }
        )

        self.assertEqual(
            nodes,
            [
                {
                    "uid": "bb-solar-pnl-001",
                    "driver": "wifi_node",
                    "host": "192.0.2.10",
                    "port": 1234,
                }
            ],
        )

    def test_wifi_parse_error_does_not_remove_or_overwrite_spn1_reading(self):
        """A Wi-Fi node error leaves the SPN1 reading alone."""
        self.wifi.get_reading = lambda: (_ for _ in ()).throw(ValueError("bad Wi-Fi frame"))

        main.poll_all_drivers_once()

        readings = {reading["uid"]: reading for reading in main.latest_readings()}
        self.assertEqual(readings["spn1-0001"]["status"], "ok")
        self.assertEqual(readings["spn1-0001"]["data"]["total_w_m2"], 10.1)
        self.assertEqual(readings["bb-solar-pnl-001"]["status"], "error")
        self.assertIn("bad Wi-Fi frame", readings["bb-solar-pnl-001"]["extended"]["error"])

    def test_both_spn1_and_wifi_readings_can_appear_in_latest_endpoint(self):
        """The latest readings include both devices."""
        main.poll_all_drivers_once()

        response = main.get_latest_readings()
        payload = json.loads(response.body)
        readings = {reading["uid"]: reading for reading in payload["readings"]}

        self.assertEqual(readings["spn1-0001"]["data"]["total_w_m2"], 10.1)
        self.assertEqual(readings["bb-solar-pnl-001"]["data"]["panel_voltage_v"], 9.497)
        self.assertEqual([uid for uid, _reading in main.RECORDER.samples], ["spn1-0001", "bb-solar-pnl-001"])
        self.assertEqual(main.RECORDER.flush_due_calls, 1)

    def test_repeated_cached_reading_is_not_recorded_twice(self):
        """A repeated reading is recorded once."""
        main.poll_driver_once(self.spn1)
        main.poll_driver_once(self.spn1)

        self.assertEqual(len(main.RECORDER.samples), 1)

    def test_spn1_blocking_does_not_prevent_wifi_polling_loop(self):
        """A slow SPN1 does not hold up the Wi-Fi nodes."""
        calls = []

        def slow_spn1():
            """Simulate a slow SPN1 read."""
            time.sleep(0.2)
            calls.append("spn1")
            return self.spn1_reading

        self.spn1.get_reading = slow_spn1
        main.run_active = True
        stop_event = threading.Event()
        thread = threading.Thread(target=main.spn1_acquisition_loop, args=(stop_event,))
        thread.start()

        main.poll_driver_once(self.wifi)
        stop_event.set()
        thread.join(timeout=1)

        self.assertIn(("bb-solar-pnl-001", self.wifi_reading), main.RECORDER.samples)


if __name__ == "__main__":
    unittest.main()
