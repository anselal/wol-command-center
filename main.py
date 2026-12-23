import asyncio
from collections import deque
import json
import logging
from logging.handlers import RotatingFileHandler
import os

from getmac import get_mac_address
from icmplib import async_ping
from quart import Quart, jsonify, render_template, request
from quart_cors import cors
import schedule
from wakeonlan import send_magic_packet

app = Quart(__name__)
app = cors(app, allow_origin="*")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "machines.json")
LOG_FILE = os.path.join(BASE_DIR, "wol_errors.log")
SCHEDULE_TIMES = ["06:00", "19:00", "23:00"]

machines = []
last_ping_errors = {}

# --- Logging Setup ---
logger = logging.getLogger("wol_dashboard")
logger.setLevel(logging.INFO)
logger.propagate = False

log_formatter = logging.Formatter(
    "%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

file_handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=1_000_000,
    backupCount=3,
    encoding="utf-8",
)
file_handler.setLevel(logging.WARNING)
file_handler.setFormatter(log_formatter)

console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(log_formatter)

if not logger.handlers:
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)


# --- Helper Functions ---
def load_data():
    global machines
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                machines = json.load(f)
        except Exception as e:
            logger.error("Failed to load %s: %s", DATA_FILE, e)
            machines = []
    else:
        machines = []


def save_data():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            # ensure_ascii=False ensures Greek characters are saved correctly
            json.dump(machines, f, indent=4, ensure_ascii=False)
    except Exception as e:
        logger.error("Failed to save %s: %s", DATA_FILE, e)
        raise


def is_valid_mac(mac_addr):
    """
    Checks if a MAC address is valid and not the empty/default value.
    getmac sometimes returns '00:00:00:00:00:00' on failure or localhost loops.
    """
    if not mac_addr:
        return False
    if mac_addr == "00:00:00:00:00:00":
        return False
    if len(mac_addr) < 17:  # Basic length check for standard format
        return False
    return True


def wake_machines(only_offline=False, source="manual"):
    """Send WoL magic packets to targeted machines and log any issues."""
    woken = []
    skipped = []
    failed = []

    for machine in machines[:]:
        name = machine.get("name", "Unknown")
        mac = machine.get("mac", "")
        status = machine.get("status", "offline")

        if only_offline and status == "online":
            continue

        if not is_valid_mac(mac):
            skipped.append(name)
            logger.warning(
                "[%s wake] Skipped %s: missing or invalid MAC",
                source,
                name,
            )
            continue

        try:
            send_magic_packet(mac)
            woken.append(name)
        except Exception as e:
            failed.append({"name": name, "error": str(e)})
            logger.error(
                "[%s wake] Failed to wake %s (%s): %s",
                source,
                name,
                mac,
                e,
            )

    logger.info(
        "[%s wake] Sent: %d, Skipped: %d, Failed: %d",
        source,
        len(woken),
        len(skipped),
        len(failed),
    )
    return {"woken": woken, "skipped": skipped, "failed": failed}


def scheduled_wake_all():
    wake_machines(only_offline=False, source="schedule")


def get_schedule_info():
    jobs = schedule.get_jobs()
    next_run = None
    if jobs:
        upcoming = [j.next_run for j in jobs if j.next_run is not None]
        if upcoming:
            next_run = min(upcoming).strftime("%Y-%m-%d %H:%M:%S")
    return {"times": SCHEDULE_TIMES, "next_run": next_run}


def read_error_logs(limit=200, level_filter="ALL"):
    """Parse log file tail and return newest entries first."""
    counts = {"ERROR": 0, "WARNING": 0}
    if not os.path.exists(LOG_FILE):
        return {"logs": [], "counts": counts}

    entries = []
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            raw_lines = deque(f, maxlen=1500)
    except Exception as e:
        return {
            "logs": [
                {
                    "timestamp": "",
                    "level": "ERROR",
                    "message": f"Failed to read log file: {e}",
                }
            ],
            "counts": {"ERROR": 1, "WARNING": 0},
        }

    for line in raw_lines:
        clean_line = line.rstrip("\r\n")
        parts = clean_line.split(" | ", 2)
        if len(parts) == 3 and parts[1] in ("ERROR", "WARNING", "CRITICAL", "INFO"):
            timestamp, level, message = parts
            entries.append(
                {
                    "timestamp": timestamp,
                    "level": "ERROR" if level == "CRITICAL" else level,
                    "message": message,
                }
            )
        elif entries and clean_line:
            entries[-1]["message"] += f"\n{clean_line}"

    for entry in entries:
        if entry["level"] in counts:
            counts[entry["level"]] += 1

    if level_filter and level_filter != "ALL":
        filtered = [e for e in entries if e["level"] == level_filter]
    else:
        filtered = entries

    return {"logs": list(reversed(filtered))[:limit], "counts": counts}


def clear_error_log():
    file_handler.acquire()
    try:
        file_handler.close()
        with open(LOG_FILE, "w", encoding="utf-8"):
            pass
        file_handler.stream = file_handler._open()
    finally:
        file_handler.release()


# Load data on startup
load_data()


# --- Background Tasks ---
async def check_machine_status():
    while True:
        # Create a copy to iterate safely
        current_machines = machines[:]
        for machine in current_machines:
            ip = machine.get("ip", "")
            machine_id = machine.get("id")
            try:
                # Privileged=False needs the sysctl tweak mentioned in README
                host = await async_ping(ip, count=1, timeout=0.5, privileged=False)
                machine["status"] = "online" if host.is_alive else "offline"
                last_ping_errors.pop(machine_id, None)
            except Exception as e:
                err_msg = str(e)
                machine["status"] = "error"
                # Deduplicate repeated identical errors every 3 seconds
                if last_ping_errors.get(machine_id) != err_msg:
                    last_ping_errors[machine_id] = err_msg
                    logger.error(
                        "Ping error for %s (%s): %s",
                        machine.get("name", "Unknown"),
                        ip,
                        err_msg,
                    )

        await asyncio.sleep(3)


async def run_scheduler():
    schedule.clear()
    for run_time in SCHEDULE_TIMES:
        schedule.every().day.at(run_time).do(scheduled_wake_all)
        logger.info("Scheduled daily Wake All at %s", run_time)

    while True:
        try:
            schedule.run_pending()
        except Exception as e:
            logger.error("Scheduler error: %s", e)
        await asyncio.sleep(10)


@app.before_serving
async def start_background_tasks():
    app.add_background_task(check_machine_status)
    app.add_background_task(run_scheduler)


@app.errorhandler(500)
async def handle_server_error(error):
    logger.error("Unhandled server error: %s", error)
    return jsonify({"error": "Internal server error"}), 500


# --- Routes ---
@app.route("/")
async def index():
    return await render_template("dashboard.html")


@app.route("/api/machines", methods=["GET"])
async def get_machines():
    return jsonify(machines)


@app.route("/api/wake", methods=["POST"])
async def wake_machine():
    data = await request.get_json()
    mac = (data.get("mac") or "").strip()
    if mac:
        if not is_valid_mac(mac):
            logger.warning("Single wake rejected invalid MAC: %s", mac)
            return jsonify({"error": "Invalid MAC address"}), 400
        try:
            send_magic_packet(mac)
            return jsonify({"message": f"Packet sent to {mac}"})
        except Exception as e:
            logger.error("Failed to wake %s: %s", mac, e)
            return jsonify({"error": str(e)}), 500
    logger.warning("Single wake requested without MAC")
    return jsonify({"error": "No MAC"}), 400


@app.route("/api/wake-all", methods=["POST"])
async def wake_all_machines():
    result = wake_machines(only_offline=True, source="wake-all")
    woken_count = len(result["woken"])
    skipped_count = len(result["skipped"])
    failed_count = len(result["failed"])

    parts = [f"Sent wake signal to {woken_count} machine(s)."]
    if skipped_count:
        parts.append(f"Skipped {skipped_count} (missing/invalid MAC).")
    if failed_count:
        parts.append(f"Failed: {failed_count} (check Logs).")

    result["message"] = " ".join(parts)
    status_code = 500 if woken_count == 0 and failed_count > 0 else 200
    return jsonify(result), status_code


@app.route("/api/logs", methods=["GET"])
async def get_logs():
    level = request.args.get("level", "ALL").upper()
    try:
        limit = int(request.args.get("limit", 200))
    except ValueError:
        limit = 200
    limit = max(1, min(limit, 500))

    payload = read_error_logs(limit=limit, level_filter=level)
    payload["schedule"] = get_schedule_info()
    return jsonify(payload)


@app.route("/api/logs", methods=["DELETE"])
async def delete_logs():
    try:
        clear_error_log()
        return jsonify({"success": True, "message": "Logs cleared."})
    except Exception as e:
        logger.error("Failed to clear logs: %s", e)
        return jsonify({"error": str(e)}), 500


@app.route("/api/add", methods=["POST"])
async def add_machine():
    data = await request.get_json()

    # Generate new ID
    new_id = 1
    if machines:
        new_id = max(m["id"] for m in machines) + 1

    ip = data.get("ip", "").strip()
    mac = data.get("mac", "").strip()
    message = "Machine added successfully."

    # Ping first, then detect, then validate.
    if ip and not mac:
        try:
            # 1. Force a ping to populate the ARP table
            try:
                await async_ping(ip, count=1, timeout=0.2, privileged=False)
            except Exception as e:
                logger.warning("ARP warmup ping failed for %s: %s", ip, e)

            # 2. Attempt detection
            detected_mac = get_mac_address(ip=ip)

            # 3. Validate result (ignore 00:00:00:00:00:00)
            if is_valid_mac(detected_mac):
                mac = detected_mac
                message = f"Machine added. MAC address auto-detected: {mac}"
            else:
                logger.warning("Could not auto-detect valid MAC for %s", ip)
                message = (
                    "Machine added. Warning: Could not auto-detect valid MAC address."
                )
        except Exception as e:
            logger.error("MAC detection error for %s: %s", ip, e)
            message = "Machine added, but MAC detection failed."

    new_machine = {
        "id": new_id,
        "ip": ip,
        "mac": mac,
        "name": data.get("name") or "New Host",
        "user": data.get("user") or "Unknown",
        "status": "offline",
    }
    machines.append(new_machine)
    save_data()

    return jsonify({"machine": new_machine, "message": message})


@app.route("/api/delete/<int:machine_id>", methods=["DELETE"])
async def delete_machine(machine_id):
    global machines
    machines = [m for m in machines if m["id"] != machine_id]
    last_ping_errors.pop(machine_id, None)
    save_data()
    return jsonify({"success": True})


@app.route("/api/update/<int:machine_id>", methods=["PUT"])
async def update_machine(machine_id):
    data = await request.get_json()
    message = "Machine updated successfully."

    for m in machines:
        if m["id"] == machine_id:
            m["ip"] = data.get("ip", m["ip"])

            new_mac = data.get("mac")

            # If user explicitly clears MAC or it's missing, and we have an IP
            if new_mac is not None:
                clean_mac = new_mac.strip()
                if clean_mac == "" and m["ip"]:
                    try:
                        # 1. Force ping to populate ARP
                        try:
                            await async_ping(
                                m["ip"],
                                count=1,
                                timeout=0.2,
                                privileged=False,
                            )
                        except Exception as e:
                            logger.warning(
                                "ARP warmup ping failed for %s: %s",
                                m["ip"],
                                e,
                            )

                        # 2. Detect
                        detected_mac = get_mac_address(ip=m["ip"])

                        # 3. Validate
                        if is_valid_mac(detected_mac):
                            m["mac"] = detected_mac
                            message = (
                                f"Updated. MAC address auto-detected: {detected_mac}"
                            )
                        else:
                            m["mac"] = ""
                            logger.warning(
                                "Could not resolve valid MAC for %s",
                                m["ip"],
                            )
                            message = (
                                "Updated. Warning: Could not resolve valid MAC address."
                            )
                    except Exception as e:
                        m["mac"] = ""
                        logger.error("MAC detection error for %s: %s", m["ip"], e)
                        message = "Updated, but MAC detection failed."
                else:
                    m["mac"] = clean_mac

            m["user"] = data.get("user", m["user"])
            m["name"] = data.get("name", m["name"])

            save_data()
            return jsonify({"machine": m, "message": message})

    return jsonify({"error": "Not found"}), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
