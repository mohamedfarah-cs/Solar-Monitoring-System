"""Driver for BardBox Wi-Fi solar nodes.

Connects to an ESP32 node over TCP, sends BardBox text commands and converts
the replies into the app's common reading format.

Author: Kornelis Poort
"""

import csv
import json
import logging
import socket
from datetime import datetime, timezone
from io import StringIO
from typing import Any, Optional


logger = logging.getLogger(__name__)

# The firmware names panels after ADC inputs A0-A3; the dashboard and the CSV
# recorder number them 1-4.
PANEL_VOLTAGE_FIELDS = {
    f"panel_voltage_a{channel}_v": f"panel_voltage_{channel + 1}_v" for channel in range(4)
}
PANEL_OK_FIELDS = [f"voltage_ok_a{channel}" for channel in range(4)]


class WiFiNodeDriverError(RuntimeError):
    """Raised when a node cannot be reached or sends an invalid reply."""

    pass


class WiFiNodeDriver:
    """Reads panel voltages from one BardBox node over Wi-Fi."""

    def __init__(self, uid: str, host: str, port: int = 1234, timeout_s: float = 3.0):
        """Store the connection settings. No connection is opened yet.

        Args:
            uid: Expected unique ID of the node.
            host: IP address or host name of the node.
            port: TCP port of the node.
            timeout_s: Connection and read timeout in seconds.
        """
        self.uid = uid
        self.host = host
        self.port = int(port)
        self.timeout_s = float(timeout_s)
        self._last_connection_state = "unknown"

    def get_info(self) -> dict:
        """Describe the driver and the node it is configured for.

        Returns:
            Driver details plus the fields from the node's INFO reply. If the node cannot be
            reached, the dictionary has an ``error`` entry instead.

        Raises:
            WiFiNodeDriverError: If the node reports a different UID.
        """
        info = {
            "uid": self.uid,
            "source_type": "solar_panel_dummy_node",
            "driver": "wifi_node",
            "transport": "wifi_tcp",
            "protocol": "BardBox commands",
            "firmware": None,
            "host": self.host,
            "port": self.port,
            "connection_state": self._last_connection_state,
        }

        try:
            response = self._send_command("INFO")
        except WiFiNodeDriverError as exc:
            info["connection_state"] = "error"
            info["error"] = str(exc)
            return info

        info["connection_state"] = "ok"
        info["raw_info"] = response
        parsed_info = self._parse_info_response(response)
        returned_uid = self._extract_uid(parsed_info)
        if returned_uid:
            self._validate_uid(returned_uid)
            parsed_info["node_uid"] = returned_uid
        info.update(parsed_info)
        return info

    def get_capabilities(self) -> dict:
        """List the channels and features this driver supports.

        Returns:
            Channel labels and units, features and raw-data support.
        """
        return {
            "channels": {
                "panel_voltage_v": {"label": "Panel voltage", "unit": "V"},
            },
            "features": {
                "live_readings": True,
                "wifi_tcp_transport": True,
                "panel_voltage": True,
                "bardbox_commands": ["PING", "INFO", "STATUS", "HEADER", "READ", "START", "STOP"],
            },
            "raw_available": True,
        }

    def get_reading(self) -> dict:
        """Read all panel voltages once.

        Returns:
            A reading with ``data``, ``extended`` and ``raw`` sections.

        Raises:
            WiFiNodeDriverError: If the node fails to reply, sends malformed data or reports a
                different UID.
        """
        info = self.get_info()
        returned_uid = info.get("node_uid")
        if returned_uid:
            self._validate_uid(returned_uid)

        header_raw = self._send_command("HEADER")
        reading_raw = self._send_command("READ")
        parsed, record_version = self._parse_csv_reading(header_raw, reading_raw)

        panel_voltage_v = parsed.pop("panel_voltage_v", None)

        data = {
            "panel_voltage_v": panel_voltage_v,
        }
        for node_field, panel_field in PANEL_VOLTAGE_FIELDS.items():
            if node_field in parsed:
                data[panel_field] = parsed.pop(node_field)

        extended = {}
        if returned_uid:
            extended["node_uid"] = returned_uid

        if record_version:
            extended["record_version"] = record_version

        for key in ("voltage_ok", "wifi", "rssi_dbm"):
            if key in parsed:
                extended[key] = parsed.pop(key)

        # Overall flag is 1 only when every reported panel is valid.
        panel_flags = [parsed[key] for key in PANEL_OK_FIELDS if key in parsed]
        if panel_flags and "voltage_ok" not in extended:
            extended["voltage_ok"] = int(all(flag == 1 for flag in panel_flags))

        for key in ("node_type", "node_model", "fw", "protocol", "sensors", "ip", "mac"):
            if key in info:
                extended[key] = info[key]

        for key, value in parsed.items():
            if key not in ("uid",):
                extended[key] = value

        return {
            "uid": self.uid,
            "timestamp": self._utc_timestamp(),
            "status": "ok",
            "data": data,
            "extended": extended,
            "raw": {
                "header": header_raw,
                "read": reading_raw,
            },
        }

    def _send_command(self, command: str) -> str:
        """Send one command on a new connection and return the reply line.

        Args:
            command: BardBox command, such as ``READ``.

        Returns:
            The reply without surrounding whitespace.

        Raises:
            WiFiNodeDriverError: If the connection fails or the reply is empty.
        """
        payload = f"{command.strip()}\n".encode("ascii")

        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout_s) as conn:
                conn.settimeout(self.timeout_s)
                conn.sendall(payload)
                chunks = []

                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break

        except socket.timeout as exc:
            self._last_connection_state = "timeout"
            logger.warning("Wi-Fi node command timed out: %s %s:%s", command, self.host, self.port)
            raise WiFiNodeDriverError(
                f"Timed out sending {command} to Wi-Fi node {self.host}:{self.port}"
            ) from exc
        except ConnectionRefusedError as exc:
            self._last_connection_state = "refused"
            logger.warning("Wi-Fi node connection refused: %s:%s", self.host, self.port)
            raise WiFiNodeDriverError(
                f"Connection refused by Wi-Fi node {self.host}:{self.port}"
            ) from exc
        except OSError as exc:
            self._last_connection_state = "error"
            logger.warning("Wi-Fi node connection failed: %s:%s %s", self.host, self.port, exc)
            raise WiFiNodeDriverError(
                f"Could not reach Wi-Fi node {self.host}:{self.port}: {exc}"
            ) from exc

        response = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not response:
            self._last_connection_state = "empty_response"
            raise WiFiNodeDriverError(f"Empty response to {command} from Wi-Fi node {self.host}:{self.port}")

        self._last_connection_state = "ok"
        logger.info("Wi-Fi node command succeeded: %s %s:%s", command, self.host, self.port)
        return response

    def _parse_csv_reading(self, header_raw: str, reading_raw: str) -> tuple[dict, Optional[str]]:
        """Combine HEADER and READ replies into named values.

        Args:
            header_raw: Reply to the HEADER command.
            reading_raw: Reply to the READ command.

        Returns:
            The values by column name, and the record version (None if unframed).

        Raises:
            WiFiNodeDriverError: If either reply is malformed or their lengths differ.
        """
        header_tokens = self._parse_csv_line(header_raw, "HEADER")
        read_tokens = self._parse_csv_line(reading_raw, "READ")

        if header_tokens and header_tokens[0].strip() == "HDR":
            header, record_version = self._parse_framed_header(header_tokens)
            reading = self._parse_framed_read(read_tokens)
        elif read_tokens and read_tokens[0].strip() == "DAT":
            raise WiFiNodeDriverError("Unexpected HEADER prefix: expected HDR")
        else:
            header = [field.strip() for field in header_tokens]
            reading = [field.strip() for field in read_tokens]
            record_version = None

        if len(header) != len(reading):
            logger.warning(
                "Malformed Wi-Fi node CSV after framing: %s header fields, %s reading fields",
                len(header),
                len(reading),
            )
            raise WiFiNodeDriverError(
                "Malformed CSV from Wi-Fi node: "
                f"HEADER has {len(header)} measurement fields, READ has {len(reading)} values"
            )

        return (
            {
                key.strip(): self._convert_value(value.strip())
                for key, value in zip(header, reading)
                if key.strip()
            },
            record_version,
        )

    def _parse_framed_header(self, tokens: list[str]) -> tuple[list[str], str]:
        """Extract the column names and version from an ``HDR`` line.

        Args:
            tokens: Fields of the HEADER reply.

        Returns:
            The column names and the record-format version.

        Raises:
            WiFiNodeDriverError: If the prefix, version or columns are missing.
        """
        if not tokens or tokens[0].strip() != "HDR":
            logger.warning("Unexpected Wi-Fi node HEADER prefix: %r", tokens[0] if tokens else None)
            raise WiFiNodeDriverError("Unexpected HEADER prefix: expected HDR")

        if len(tokens) < 2 or not tokens[1].strip():
            logger.warning("Malformed Wi-Fi node HEADER missing version: %r", tokens)
            raise WiFiNodeDriverError("Malformed HEADER from Wi-Fi node: missing record-format version")

        columns = [field.strip() for field in tokens[2:]]
        if not columns:
            logger.warning("Malformed Wi-Fi node HEADER has no measurement columns: %r", tokens)
            raise WiFiNodeDriverError("Malformed HEADER from Wi-Fi node: no measurement columns")
        if any(not field for field in columns):
            logger.warning("Malformed Wi-Fi node HEADER has empty measurement column: %r", tokens)
            raise WiFiNodeDriverError("Malformed HEADER from Wi-Fi node: empty measurement column")

        return columns, tokens[1].strip()

    def _parse_framed_read(self, tokens: list[str]) -> list[str]:
        """Extract the values from a ``DAT`` line.

        Args:
            tokens: Fields of the READ reply.

        Returns:
            The measurement values as text.

        Raises:
            WiFiNodeDriverError: If the prefix or values are missing.
        """
        if not tokens or tokens[0].strip() != "DAT":
            logger.warning("Unexpected Wi-Fi node READ prefix: %r", tokens[0] if tokens else None)
            raise WiFiNodeDriverError("Unexpected READ prefix: expected DAT")

        values = [field.strip() for field in tokens[1:]]
        if not values:
            logger.warning("Malformed Wi-Fi node READ has no measurement values: %r", tokens)
            raise WiFiNodeDriverError("Malformed READ from Wi-Fi node: no measurement values")

        return values

    def _parse_csv_line(self, text: str, label: str) -> list[str]:
        """Split one CSV line into fields.

        Args:
            text: Line received from the node.
            label: Command name used in error messages.

        Returns:
            The fields of the line.

        Raises:
            WiFiNodeDriverError: If the text is empty or is not exactly one CSV row.
        """
        if not text or not text.strip():
            raise WiFiNodeDriverError(f"Empty {label} response from Wi-Fi node")

        try:
            rows = list(csv.reader(StringIO(text.strip())))
        except csv.Error as exc:
            logger.warning("Malformed Wi-Fi node %s CSV: %s", label, exc)
            raise WiFiNodeDriverError(f"Malformed {label} CSV from Wi-Fi node: {exc}") from exc

        if len(rows) != 1 or not rows[0]:
            logger.warning("Malformed Wi-Fi node %s CSV: %r", label, text)
            raise WiFiNodeDriverError(f"Malformed {label} CSV from Wi-Fi node")

        return rows[0]

    def _parse_info_response(self, response: str) -> dict:
        """Parse an INFO reply in JSON, ``OK INFO``, CSV or key-value form.

        Args:
            response: Reply to the INFO command.

        Returns:
            The fields found in the reply.

        Raises:
            WiFiNodeDriverError: If the reply is empty.
        """
        if not response or not response.strip():
            raise WiFiNodeDriverError("Empty INFO response from Wi-Fi node")

        response = response.strip()
        try:
            parsed = json.loads(response)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, dict):
            return {
                str(key): self._convert_value(value) if isinstance(value, str) else value
                for key, value in parsed.items()
            }

        if response.startswith("OK INFO"):
            response = response.removeprefix("OK INFO").strip()
            info = {}
            for token in response.split():
                if "=" not in token:
                    continue
                key, value = token.split("=", 1)
                info[key.strip()] = self._convert_value(value.strip())
            return info

        if "," in response and "=" not in response:
            try:
                values = self._parse_csv_line(response, "INFO")
            except WiFiNodeDriverError:
                return {}
            if values:
                return {"node_info": values}

        info = {}
        for token in response.replace(",", "\n").splitlines():
            separator = "=" if "=" in token else ":" if ":" in token else None
            if separator is None:
                continue
            key, value = token.split(separator, 1)
            info[key.strip()] = self._convert_value(value.strip())
        return info

    def _convert_value(self, value: str) -> Any:
        """Convert text to a number where possible.

        Args:
            value: Text received from the node.

        Returns:
            An int, a float, the original text, or None for empty text.
        """
        if value == "":
            return None

        normalized = value.strip()
        try:
            if normalized.lower().startswith(("0x", "-0x")):
                return int(normalized, 16)
            if any(char in normalized for char in (".", "e", "E")):
                return float(normalized)
            return int(normalized)
        except ValueError:
            return normalized

    def _extract_uid(self, values: dict) -> Optional[str]:
        """Find the node's UID under any of its accepted names.

        Args:
            values: Parsed fields from the node.

        Returns:
            The UID, or None if there is none.
        """
        for key in ("uid", "node_uid", "device_uid", "id"):
            value = values.get(key)
            if value:
                return str(value)
        return None

    def _validate_uid(self, returned_uid: str) -> None:
        """Check that the reply came from the configured node.

        Args:
            returned_uid: UID reported by the node.

        Raises:
            WiFiNodeDriverError: If it differs from the configured UID.
        """
        if returned_uid == self.uid:
            return

        logger.warning(
            "Wi-Fi node UID mismatch: configured %s, returned %s",
            self.uid,
            returned_uid,
        )
        raise WiFiNodeDriverError(
            f"Wi-Fi node UID mismatch: configured {self.uid}, node returned {returned_uid}"
        )

    def _utc_timestamp(self) -> str:
        """Return the current UTC time as ISO 8601 text."""
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
