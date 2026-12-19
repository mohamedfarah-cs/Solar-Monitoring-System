"""Solar Monitor web app.

Loads the configured drivers, polls them in background threads, records the
readings to CSV files and serves the dashboard and its JSON routes.

Author: Kornelis Poort
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from raspi.drivers.spn1_driver import SPN1Driver
from raspi.drivers.wifi_node_driver import WiFiNodeDriver
from raspi.backup import DataBackupManager, backup_config_from_app_config
from raspi.recording.csv_recorder import CsvAveragingRecorder, recorder_configs_from_app_config
from raspi.data_api import create_data_api_router


BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"
DEFAULT_CONFIG_PATH = BASE_DIR / "config" / "app_config.json"
DEFAULT_RECORDING_DATA_ROOT = PROJECT_ROOT / "data" / "sensor_data"
DEFAULT_BACKUP_SNAPSHOT_ROOT = PROJECT_ROOT / "data" / "backup_snapshots"
logger = logging.getLogger(__name__)

app = FastAPI(title="Solar Monitor")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

run_active = False
latest_readings_by_uid: Dict[str, Dict[str, Any]] = {}
last_recorded_signatures_by_uid: Dict[str, str] = {}
state_lock = threading.Lock()
sync_status_lock = threading.Lock()
shutdown_event = threading.Event()
spn1_sync_status: Dict[str, Any] = {
    "auto_sync_enabled": False,
    "sync_interval_hours": 24,
    "last_sync_attempt_utc": None,
    "last_sync_success_utc": None,
    "last_sync_error": None,
}


def utc_now() -> datetime:
    """Return the current UTC time."""
    return datetime.now(timezone.utc)


def local_now() -> datetime:
    """Return the current time in the computer's timezone."""
    return utc_now().astimezone()


def load_config() -> Dict[str, Any]:
    """Load the JSON app configuration.

    The ``BARDBOX_APP_CONFIG`` environment variable overrides the default path.

    Returns:
        The app configuration.

    Raises:
        OSError: If the file cannot be read.
        json.JSONDecodeError: If the file is not valid JSON.
    """
    config_path = Path(os.environ.get("BARDBOX_APP_CONFIG", DEFAULT_CONFIG_PATH))
    with config_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


APP_CONFIG = load_config()
app.include_router(create_data_api_router(DEFAULT_RECORDING_DATA_ROOT, APP_CONFIG))


def parse_spn1_sync_interval_hours(value: Any, uid: str) -> float:
    """Read the clock sync interval, using 24 hours if it is invalid.

    Args:
        value: Configured interval in hours.
        uid: Device ID used in warnings.

    Returns:
        A positive number of hours.
    """
    try:
        interval = float(value)
    except (TypeError, ValueError):
        logger.warning("Invalid SPN1 sync_interval_hours for %s; falling back to 24 hours", uid)
        return 24

    if interval <= 0:
        logger.warning("Invalid SPN1 sync_interval_hours for %s; falling back to 24 hours", uid)
        return 24

    return interval


def load_drivers(config: Dict[str, Any]) -> List[Any]:
    """Create a driver for each configured device.

    Args:
        config: Full app configuration.

    Returns:
        The drivers in configuration order.

    Raises:
        ValueError: If a driver is unknown or a Wi-Fi node has no host.
    """
    loaded = []
    for entry in config.get("drivers", []):
        driver_name = entry.get("driver")
        uid = entry.get("uid", "spn1-0001")
        driver_config = entry.get("config", {})

        if driver_name == "spn1":
            sync_interval_hours = parse_spn1_sync_interval_hours(
                driver_config.get("sync_interval_hours", 24),
                uid,
            )
            loaded.append(
                SPN1Driver(
                    uid=uid,
                    port=driver_config.get("port", "/dev/cu.PL2303G-USBtoUART130"),
                    baud=int(driver_config.get("baud", 9600)),
                    auto_sync_time=bool(driver_config.get("auto_sync_time", True)),
                    sync_interval_hours=sync_interval_hours,
                )
            )
        elif driver_name == "wifi_node":
            host = driver_config.get("host")
            if not host:
                raise ValueError(f"Wi-Fi node driver {uid} requires config.host")

            loaded.append(
                WiFiNodeDriver(
                    uid=uid,
                    host=host,
                    port=int(driver_config.get("port", 1234)),
                    timeout_s=float(driver_config.get("timeout_s", 3.0)),
                )
            )
        else:
            raise ValueError(f"Unsupported driver in solar monitor: {driver_name}")
    return loaded


DRIVERS = load_drivers(APP_CONFIG)
PRIMARY_DRIVER = DRIVERS[0] if DRIVERS else None
RECORDER = CsvAveragingRecorder(
    recorder_configs_from_app_config(APP_CONFIG),
    data_root=DEFAULT_RECORDING_DATA_ROOT,
)
BACKUP_MANAGER = DataBackupManager(
    backup_config_from_app_config(APP_CONFIG),
    data_root=DEFAULT_RECORDING_DATA_ROOT,
    snapshot_root=DEFAULT_BACKUP_SNAPSHOT_ROOT,
    recorder=RECORDER,
)


def get_configured_spn1_driver() -> Optional[SPN1Driver]:
    """Return the first SPN1 driver, or None if there is none."""
    for driver in DRIVERS:
        if isinstance(driver, SPN1Driver):
            return driver
    return None


def non_spn1_drivers() -> List[Any]:
    """Return every driver that is not an SPN1."""
    return [driver for driver in DRIVERS if not isinstance(driver, SPN1Driver)]


def time_status() -> Dict[str, Any]:
    """Return the status of the app's time source."""
    return {
        "valid": True,
        "source": "system",
        "sane": True,
        "ntp_synced": False,
    }


def iso_utc(value: datetime) -> str:
    """Format a time as ISO 8601 UTC text.

    Args:
        value: Time to format.

    Returns:
        Text such as ``2026-07-16T12:00:00Z``.
    """
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def configure_initial_spn1_sync_status() -> None:
    """Reset the clock sync status from the configuration."""
    driver = get_configured_spn1_driver()
    with sync_status_lock:
        if driver is None:
            spn1_sync_status.update(
                {
                    "auto_sync_enabled": False,
                    "sync_interval_hours": 24,
                    "last_sync_attempt_utc": None,
                    "last_sync_success_utc": None,
                    "last_sync_error": "SPN1 driver not configured",
                }
            )
            return

        spn1_sync_status.update(
            {
                "auto_sync_enabled": bool(driver.auto_sync_time),
                "sync_interval_hours": driver.sync_interval_hours,
                "last_sync_attempt_utc": None,
                "last_sync_success_utc": None,
                "last_sync_error": None,
            }
        )


def get_spn1_sync_status() -> Dict[str, Any]:
    """Return a copy of the clock sync status."""
    with sync_status_lock:
        return dict(spn1_sync_status)


def update_spn1_sync_status(**updates: Any) -> None:
    """Change fields of the clock sync status.

    Args:
        **updates: Fields to change and their new values.
    """
    with sync_status_lock:
        spn1_sync_status.update(updates)


def should_sync_spn1_time(now_utc: datetime, driver: SPN1Driver) -> bool:
    """Check whether the next clock sync is due.

    Args:
        now_utc: Current UTC time.
        driver: SPN1 driver that holds the interval.

    Returns:
        True if a sync is due.
    """
    status = get_spn1_sync_status()
    last_attempt = status.get("last_sync_attempt_utc")
    if not last_attempt:
        return True

    try:
        last_attempt_dt = datetime.strptime(last_attempt, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True

    return now_utc - last_attempt_dt >= timedelta(hours=driver.sync_interval_hours)


def sync_spn1_time_once(reason: str = "manual") -> Dict[str, Any]:
    """Sync the SPN1 clock once and store the result.

    Args:
        reason: Why it runs. Only ``manual`` works when automatic sync is off.

    Returns:
        The sync result. Errors are returned, not raised.
    """
    driver = get_configured_spn1_driver()
    if driver is None:
        error = "SPN1 driver not configured"
        update_spn1_sync_status(last_sync_error=error)
        return {"status": "skipped", "error": error}

    update_spn1_sync_status(
        auto_sync_enabled=bool(driver.auto_sync_time),
        sync_interval_hours=driver.sync_interval_hours,
    )

    if not driver.auto_sync_time and reason != "manual":
        logger.info("SPN1 automatic UTC time sync is disabled")
        return {"status": "skipped", "error": None}

    now_utc = utc_now()
    update_spn1_sync_status(last_sync_attempt_utc=iso_utc(now_utc))
    logger.info("Attempting SPN1 UTC time sync (%s)", reason)

    try:
        result = driver.sync_device_time(now_utc)
    except Exception as exc:
        error = str(exc)
        logger.warning("SPN1 UTC time sync failed (%s): %s", reason, error)
        update_spn1_sync_status(last_sync_error=error)
        return {"status": "error", "error": error}

    if result.get("status") == "ok":
        update_spn1_sync_status(
            last_sync_success_utc=iso_utc(utc_now()),
            last_sync_error=None,
        )
        logger.info("SPN1 UTC time sync succeeded (%s)", reason)
    else:
        error = result.get("error") or "SPN1 time sync failed"
        update_spn1_sync_status(last_sync_error=error)
        logger.warning("SPN1 UTC time sync failed (%s): %s", reason, error)

    return result


def spn1_time_sync_loop(stop_event: threading.Event = shutdown_event) -> None:
    """Sync the SPN1 clock at startup and then at each interval.

    Args:
        stop_event: Event that ends the loop.
    """
    driver = get_configured_spn1_driver()
    if driver is None:
        configure_initial_spn1_sync_status()
        return

    configure_initial_spn1_sync_status()

    if driver.auto_sync_time:
        sync_spn1_time_once(reason="startup")

    while not stop_event.wait(60):
        driver = get_configured_spn1_driver()
        if driver is None:
            configure_initial_spn1_sync_status()
            continue
        if not driver.auto_sync_time:
            update_spn1_sync_status(auto_sync_enabled=False)
            continue

        now_utc = utc_now()
        if should_sync_spn1_time(now_utc, driver):
            logger.info("Periodic SPN1 UTC time sync due")
            sync_spn1_time_once(reason="periodic")


configure_initial_spn1_sync_status()


def set_latest_reading(uid: str, reading: Dict[str, Any]) -> None:
    """Store a device's newest reading.

    Args:
        uid: Device ID.
        reading: Reading to store.
    """
    with state_lock:
        latest_readings_by_uid[uid] = reading


def reading_signature(reading: Dict[str, Any]) -> str:
    """Build text that identifies a reading, used to find repeats.

    Args:
        reading: Reading to identify.

    Returns:
        The timestamp and raw data as JSON text.
    """
    return json.dumps(
        {
            "timestamp": reading.get("timestamp"),
            "raw": reading.get("raw"),
        },
        sort_keys=True,
        default=str,
    )


def is_fresh_for_recording(uid: str, reading: Dict[str, Any]) -> bool:
    """Check that a reading was not already recorded, and remember it.

    Args:
        uid: Device ID.
        reading: Reading to check.

    Returns:
        True if the reading is new.
    """
    signature = reading_signature(reading)
    with state_lock:
        if last_recorded_signatures_by_uid.get(uid) == signature:
            return False
        last_recorded_signatures_by_uid[uid] = signature
    return True


def is_run_active() -> bool:
    """Return whether a run is in progress."""
    with state_lock:
        return run_active


def poll_all_drivers_once() -> None:
    """Read every device once and write any finished recordings."""
    for driver in DRIVERS:
        poll_driver_once(driver)
    try:
        RECORDER.flush_due()
    except Exception as exc:
        logger.warning("CSV recording due-flush failed: %s", exc)


def poll_driver_once(driver: Any) -> None:
    """Read one device, then store and record the result.

    A failed read is stored as an error reading.

    Args:
        driver: Driver to read.
    """
    driver_uid = getattr(driver, "uid", "unknown")
    try:
        reading = driver.get_reading()
        set_latest_reading(driver_uid, reading)
        try:
            if is_fresh_for_recording(driver_uid, reading):
                RECORDER.add_reading(driver_uid, reading)
        except Exception as exc:
            logger.warning("CSV recording failed to accept sample for %s: %s", driver_uid, exc)
    except Exception as exc:
        logger.warning("Driver polling failed for %s: %s", driver_uid, exc)
        set_latest_reading(
            driver_uid,
            {
                "uid": driver_uid,
                "timestamp": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "error",
                "data": {},
                "extended": {"error": str(exc)},
                "raw": None,
            },
        )


def spn1_acquisition_loop(stop_event: threading.Event = shutdown_event) -> None:
    """Read the SPN1 continuously while a run is active.

    Args:
        stop_event: Event that ends the loop.
    """
    driver = get_configured_spn1_driver()
    if driver is None:
        return

    while not stop_event.is_set():
        if is_run_active():
            poll_driver_once(driver)
        else:
            stop_event.wait(0.2)


def wifi_polling_loop(stop_event: threading.Event = shutdown_event, poll_interval_s: float = 1.0) -> None:
    """Read the non-SPN1 devices repeatedly while a run is active.

    Args:
        stop_event: Event that ends the loop.
        poll_interval_s: Pause between rounds, in seconds.
    """
    drivers = non_spn1_drivers()
    while not stop_event.is_set():
        if is_run_active() and drivers:
            for driver in drivers:
                if stop_event.is_set():
                    break
                poll_driver_once(driver)
            stop_event.wait(poll_interval_s)
        else:
            stop_event.wait(0.2)


def recorder_flush_loop(stop_event: threading.Event = shutdown_event, flush_interval_s: float = 0.25) -> None:
    """Write finished recordings regularly while a run is active.

    Args:
        stop_event: Event that ends the loop.
        flush_interval_s: Time between checks, in seconds.
    """
    while not stop_event.wait(flush_interval_s):
        if not is_run_active():
            continue
        try:
            RECORDER.flush_due()
        except Exception as exc:
            logger.warning("CSV recording scheduled flush failed: %s", exc)


def driver_payload(driver: Any) -> Dict[str, Any]:
    """Combine a driver's information and capabilities.

    Args:
        driver: Driver to describe.

    Returns:
        The combined description.
    """
    return {
        "info": driver.get_info(),
        "capabilities": driver.get_capabilities(),
    }


def latest_reading_for_driver(driver: Any) -> Optional[Dict[str, Any]]:
    """Find a driver's newest reading.

    Args:
        driver: Driver to look up.

    Returns:
        The reading, or None if there is none.
    """
    driver_uid = getattr(driver, "uid", None)
    if driver_uid is None:
        return None

    with state_lock:
        return latest_readings_by_uid.get(driver_uid)


def latest_primary_reading() -> Optional[Dict[str, Any]]:
    """Return the newest reading of the first configured device."""
    if PRIMARY_DRIVER is not None:
        return latest_reading_for_driver(PRIMARY_DRIVER)

    with state_lock:
        return next(iter(latest_readings_by_uid.values()), None)


def latest_spn1_reading() -> Optional[Dict[str, Any]]:
    """Return the newest SPN1 reading, or None if there is none."""
    with state_lock:
        for driver in DRIVERS:
            if isinstance(driver, SPN1Driver):
                return latest_readings_by_uid.get(driver.uid)
    return None


def latest_readings() -> List[Dict[str, Any]]:
    """Return the newest reading of each device, in configuration order."""
    with state_lock:
        return [
            latest_readings_by_uid[driver.uid]
            for driver in DRIVERS
            if getattr(driver, "uid", None) in latest_readings_by_uid
        ]


def configured_wifi_nodes(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """List the configured Wi-Fi nodes for the dashboard.

    Args:
        config: Full app configuration.

    Returns:
        The ID, driver, host and port of each node.
    """
    nodes = []
    for entry in config.get("drivers", []):
        if entry.get("driver") != "wifi_node":
            continue

        driver_config = entry.get("config", {})
        nodes.append(
            {
                "uid": entry.get("uid"),
                "driver": entry.get("driver"),
                "host": driver_config.get("host"),
                "port": driver_config.get("port", 1234),
            }
        )
    return nodes


def get_spn1_driver() -> SPN1Driver:
    """Return the SPN1 driver for a web request.

    Returns:
        The first SPN1 driver.

    Raises:
        HTTPException: 404 if no SPN1 is configured.
    """
    for driver in DRIVERS:
        if isinstance(driver, SPN1Driver):
            return driver
    raise HTTPException(status_code=404, detail="SPN1 driver not configured")


@app.on_event("startup")
def start_background_reader() -> None:
    """Start the background threads when the app starts."""
    shutdown_event.clear()

    spn1_thread = threading.Thread(target=spn1_acquisition_loop, daemon=True)
    spn1_thread.start()

    wifi_thread = threading.Thread(target=wifi_polling_loop, daemon=True)
    wifi_thread.start()

    recorder_thread = threading.Thread(target=recorder_flush_loop, daemon=True)
    recorder_thread.start()

    sync_thread = threading.Thread(target=spn1_time_sync_loop, daemon=True)
    sync_thread.start()


@app.on_event("shutdown")
def flush_recorders_on_shutdown() -> None:
    """Stop the threads, save unfinished data and close the SPN1 port."""
    shutdown_event.set()
    try:
        RECORDER.flush_all()
    except Exception as exc:
        logger.warning("CSV recording shutdown flush failed: %s", exc)
    spn1_driver = get_configured_spn1_driver()
    if spn1_driver is not None:
        spn1_driver.close()


@app.get("/")
def dashboard(request: Request):
    """Show the dashboard page."""
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "title": APP_CONFIG.get("title", "Solar Monitor"),
            "app_id": APP_CONFIG.get("app_id", "solar-monitor"),
            "poll_interval_ms": APP_CONFIG.get("poll_interval_ms", 1500),
            "configured_wifi_nodes": configured_wifi_nodes(APP_CONFIG),
        },
    )


@app.get("/time")
def get_time():
    """Return the server's UTC and local time."""
    now_utc = utc_now()
    now_local = local_now()
    status = time_status()
    return JSONResponse(
        {
            "utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "local": now_local.strftime("%a %b %d, %H:%M:%S"),
            "local_tz": now_local.tzname(),
            "time_status": status,
        }
    )


@app.get("/app/info")
def get_app_info():
    """Return the app's name, mode and number of drivers."""
    return JSONResponse(
        {
            "app_id": APP_CONFIG.get("app_id", "solar-monitor"),
            "title": APP_CONFIG.get("title", "Solar Monitor"),
            "mode": APP_CONFIG.get("mode", "sensor_monitor"),
            "driver_count": len(DRIVERS),
        }
    )


@app.get("/app/health")
def get_app_health():
    """Return the app's health, including recording and backup status."""
    return JSONResponse(
        {
            "ok": bool(DRIVERS),
            "status": "ok" if DRIVERS else "degraded",
            "time_status": time_status(),
            "driver_count": len(DRIVERS),
            "run_active": is_run_active(),
            "spn1_time_sync": get_spn1_sync_status(),
            "recording": RECORDER.status(),
            "backup": BACKUP_MANAGER.status(),
        }
    )


@app.get("/drivers")
def get_drivers():
    """Return the information and capabilities of every driver."""
    payload = []
    for driver in DRIVERS:
        payload.append(driver_payload(driver))
    return JSONResponse({"drivers": payload})


@app.get("/readings/latest")
def get_latest_readings():
    """Return the newest reading of each device."""
    return JSONResponse({"readings": latest_readings()})


@app.get("/state")
def get_state():
    """Return everything the dashboard needs to refresh."""
    return JSONResponse(
        {
            "run_active": is_run_active(),
            "latest_reading": latest_primary_reading(),
            "latest_spn1_reading": latest_spn1_reading(),
            "latest_readings": latest_readings(),
            "spn1_time_sync": get_spn1_sync_status(),
            "recording": RECORDER.status(),
            "backup": BACKUP_MANAGER.status(),
        }
    )


@app.get("/spn1/status")
def get_spn1_status():
    """Return the SPN1's status text."""
    driver = get_spn1_driver()
    return JSONResponse(driver.get_device_status())


@app.get("/spn1/time")
def get_spn1_time():
    """Return the SPN1's clock time."""
    driver = get_spn1_driver()
    return JSONResponse(driver.get_device_time())


@app.post("/spn1/time/sync")
def sync_spn1_time():
    """Set the SPN1 clock now."""
    get_spn1_driver()
    return JSONResponse(sync_spn1_time_once(reason="manual"))


@app.post("/start")
def start_run():
    """Start polling and recording."""
    global run_active
    with state_lock:
        run_active = True
        last_recorded_signatures_by_uid.clear()
    RECORDER.start()
    return JSONResponse({"run_active": True})


@app.post("/stop")
def stop_run():
    """Stop polling and save unfinished recordings."""
    global run_active
    with state_lock:
        run_active = False
    RECORDER.stop()
    return JSONResponse({"run_active": False})
