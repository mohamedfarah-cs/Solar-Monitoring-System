"""Tests for the Wi-Fi solar node driver.

Author: Kornelis Poort
"""

import csv
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from raspi.drivers.wifi_node_driver import WiFiNodeDriver, WiFiNodeDriverError
from raspi.recording.csv_recorder import CsvAveragingRecorder, RecorderConfig


INFO = (
    "OK INFO uid=bb-solar-pnl-001 node_type=solar_panel "
    "node_model=dummy_voltage_wifi fw=0.1.0 protocol=bardbox-node-v1 "
    "sensors=DUMMY_VOLTAGE ip=192.0.2.147 mac=02:00:00:00:00:01 rssi_dbm=-38\n"
)


class FakeConnection:
    """Stand-in network connection that returns a fixed reply."""

    def __init__(self, response: str):
        """Prepare the reply.

        Args:
            response: Text to return.
        """
        self._chunks = [response.encode("utf-8")]
        self.sent = b""
        self.timeout = None

    def __enter__(self):
        """Return the connection for use in a ``with`` block."""
        return self

    def __exit__(self, exc_type, exc, tb):
        """Leave the ``with`` block without hiding errors."""
        return False

    def settimeout(self, timeout):
        """Remember the timeout."""
        self.timeout = timeout

    def sendall(self, payload):
        """Remember the data that was sent."""
        self.sent += payload

    def recv(self, size):
        """Return the reply once, then empty data."""
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class WiFiNodeDriverTest(unittest.TestCase):
    """Tests parsing, panel names and connection errors."""

    def make_driver(self):
        """Create a driver with test settings."""
        return WiFiNodeDriver(
            uid="bb-solar-pnl-001",
            host="192.0.2.10",
            port=1234,
            timeout_s=3,
        )

    def test_valid_framed_protocol_parse(self):
        """A single-panel reply becomes a complete reading."""
        driver = self.make_driver()
        responses = [
            FakeConnection(INFO),
            FakeConnection("HDR,v1,panel_voltage_v,voltage_ok,rssi_dbm\n"),
            FakeConnection("DAT,9.497,1,-46\n"),
        ]

        with patch("raspi.drivers.wifi_node_driver.socket.create_connection", side_effect=responses):
            reading = driver.get_reading()

        self.assertEqual(reading["uid"], "bb-solar-pnl-001")
        self.assertEqual(reading["status"], "ok")
        self.assertEqual(reading["data"]["panel_voltage_v"], 9.497)
        self.assertEqual(reading["extended"]["voltage_ok"], 1)
        self.assertEqual(reading["extended"]["rssi_dbm"], -46)
        self.assertEqual(reading["extended"]["record_version"], "v1")
        self.assertEqual(reading["extended"]["node_uid"], "bb-solar-pnl-001")
        self.assertEqual(reading["extended"]["fw"], "0.1.0")
        self.assertEqual(reading["extended"]["protocol"], "bardbox-node-v1")
        self.assertEqual(reading["extended"]["ip"], "192.0.2.147")
        self.assertEqual(reading["extended"]["mac"], "02:00:00:00:00:01")
        self.assertEqual(reading["extended"]["sensors"], "DUMMY_VOLTAGE")

    def read_four_panels(self, data_line):
        """Read a sample in the four-panel firmware format.

        Args:
            data_line: Reply to the READ command.

        Returns:
            The reading.
        """
        header = (
            "HDR,v2,panel_voltage_v,panel_voltage_a0_v,panel_voltage_a1_v,panel_voltage_a2_v,"
            "panel_voltage_a3_v,voltage_ok_a0,voltage_ok_a1,voltage_ok_a2,voltage_ok_a3,rssi_dbm\n"
        )
        responses = [FakeConnection(INFO), FakeConnection(header), FakeConnection(data_line)]
        with patch("raspi.drivers.wifi_node_driver.socket.create_connection", side_effect=responses):
            return self.make_driver().get_reading()

    def test_four_panel_firmware_fields_use_dashboard_names(self):
        """Inputs A0-A3 become panels 1-4."""
        reading = self.read_four_panels("DAT,11.1,11.1,12.2,13.3,14.4,1,1,1,1,-50\n")

        self.assertEqual(
            reading["data"],
            {
                "panel_voltage_v": 11.1,
                "panel_voltage_1_v": 11.1,
                "panel_voltage_2_v": 12.2,
                "panel_voltage_3_v": 13.3,
                "panel_voltage_4_v": 14.4,
            },
        )
        self.assertEqual(reading["extended"]["voltage_ok"], 1)
        self.assertEqual(reading["extended"]["rssi_dbm"], -50)

    def test_invalid_panel_is_blank_and_clears_overall_voltage_ok(self):
        """An invalid panel has no voltage and clears the overall flag."""
        reading = self.read_four_panels("DAT,11.1,11.1,12.2,,14.4,1,1,0,1,-50\n")

        self.assertIsNone(reading["data"]["panel_voltage_3_v"])
        self.assertEqual(reading["data"]["panel_voltage_4_v"], 14.4)
        self.assertEqual(reading["extended"]["voltage_ok"], 0)
        self.assertEqual(reading["extended"]["voltage_ok_a2"], 0)

    def test_four_panel_reading_is_recorded_in_all_csv_columns(self):
        """All four voltages reach the CSV file."""
        reading = self.read_four_panels("DAT,11.1,11.1,12.2,13.3,14.4,1,1,1,1,-50\n")
        with tempfile.TemporaryDirectory() as folder:
            recorder = CsvAveragingRecorder(
                [RecorderConfig("bb-solar-pnl-001", "wifi_node", enabled=True)], data_root=folder
            )
            recorder.start()
            recorder.add_reading("bb-solar-pnl-001", reading)
            recorder.stop()
            csv_path = next(Path(folder).rglob("*.csv"))
            with csv_path.open(newline="", encoding="utf-8") as handle:
                row = next(csv.DictReader(handle))

        voltages = [row[f"panel_voltage_{panel}_v"] for panel in range(1, 5)]
        self.assertEqual(voltages, ["11.1000", "12.2000", "13.3000", "14.4000"])
        self.assertEqual(row["voltage_ok"], "1")

    def test_bad_header_prefix(self):
        """A wrong HEADER prefix is refused."""
        driver = self.make_driver()

        with self.assertRaisesRegex(WiFiNodeDriverError, "Unexpected HEADER prefix"):
            driver._parse_csv_reading(
                "HEAD,v1,panel_voltage_v,voltage_ok,rssi_dbm",
                "DAT,9.497,1,-46",
            )

    def test_bad_read_prefix(self):
        """A wrong READ prefix is refused."""
        driver = self.make_driver()

        with self.assertRaisesRegex(WiFiNodeDriverError, "Unexpected READ prefix"):
            driver._parse_csv_reading(
                "HDR,v1,panel_voltage_v,voltage_ok,rssi_dbm",
                "DATA,9.497,1,-46",
            )

    def test_missing_header_version(self):
        """A HEADER without a version is refused."""
        driver = self.make_driver()

        with self.assertRaisesRegex(WiFiNodeDriverError, "missing record-format version"):
            driver._parse_csv_reading(
                "HDR,,panel_voltage_v,voltage_ok,rssi_dbm",
                "DAT,9.497,1,-46",
            )

    def test_zero_measurement_columns(self):
        """A HEADER without columns is refused."""
        driver = self.make_driver()

        with self.assertRaisesRegex(WiFiNodeDriverError, "no measurement columns"):
            driver._parse_csv_reading("HDR,v1", "DAT,9.497")

    def test_mismatched_post_framing_field_counts(self):
        """Different numbers of columns and values are refused."""
        driver = self.make_driver()

        with self.assertRaisesRegex(WiFiNodeDriverError, "HEADER has 3 measurement fields, READ has 2 values"):
            driver._parse_csv_reading(
                "HDR,v1,panel_voltage_v,voltage_ok,rssi_dbm",
                "DAT,9.497,1",
            )

    def test_empty_response(self):
        """An empty reply is refused."""
        driver = self.make_driver()

        with self.assertRaisesRegex(WiFiNodeDriverError, "Empty HEADER response"):
            driver._parse_csv_reading("", "DAT,9.497,1,-46")

    def test_uid_mismatch_raises_clear_error(self):
        """A reply from another node is refused."""
        driver = self.make_driver()
        responses = [
            FakeConnection(INFO.replace("bb-solar-pnl-001", "other-node")),
        ]

        with patch("raspi.drivers.wifi_node_driver.socket.create_connection", side_effect=responses):
            with self.assertRaisesRegex(WiFiNodeDriverError, "UID mismatch"):
                driver.get_info()

    def test_valid_ok_info_key_value_parsing(self):
        """An INFO reply is split into fields."""
        driver = self.make_driver()
        parsed = driver._parse_info_response(INFO)

        self.assertEqual(parsed["uid"], "bb-solar-pnl-001")
        self.assertEqual(parsed["node_type"], "solar_panel")
        self.assertEqual(parsed["node_model"], "dummy_voltage_wifi")
        self.assertEqual(parsed["fw"], "0.1.0")
        self.assertEqual(parsed["protocol"], "bardbox-node-v1")
        self.assertEqual(parsed["sensors"], "DUMMY_VOLTAGE")
        self.assertEqual(parsed["ip"], "192.0.2.147")
        self.assertEqual(parsed["mac"], "02:00:00:00:00:01")
        self.assertEqual(parsed["rssi_dbm"], -38)

    def test_connection_timeout_raises_clear_error(self):
        """A timeout gives a clear error."""
        driver = self.make_driver()

        with patch(
            "raspi.drivers.wifi_node_driver.socket.create_connection",
            side_effect=socket.timeout("timed out"),
        ):
            with self.assertRaisesRegex(WiFiNodeDriverError, "Timed out"):
                driver._send_command("PING")

    def test_connection_refused_raises_clear_error(self):
        """A refused connection gives a clear error."""
        driver = self.make_driver()

        with patch(
            "raspi.drivers.wifi_node_driver.socket.create_connection",
            side_effect=ConnectionRefusedError("refused"),
        ):
            with self.assertRaisesRegex(WiFiNodeDriverError, "Connection refused"):
                driver._send_command("PING")


if __name__ == "__main__":
    unittest.main()
