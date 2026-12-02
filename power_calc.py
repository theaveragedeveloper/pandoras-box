"""Power management calculator — can the load run on the generator
or the battery backup, and for how long?

the owner enters the things he wants to run (name, running watts, surge /
starting watts, quantity, hours per day), his generator (running
watts, surge watts, fuel type, fuel on hand, full-load consumption)
and his battery backup (capacity in Wh or Ah + volts, inverter
watts, efficiency, usable depth of discharge). The module works out
the peak load, the surge load, the daily energy, whether the load
fits each source, and the runtime on each — and names the limiting
factor for each source (running watts, surge watts, fuel, inverter
watts, battery capacity).

The tool starts EMPTY: no generator, battery, or device list is
invented for the owner. The built-in DEVICE_LIBRARY is a set of typical
household / prepper devices with typical watts (labelled as
estimates in the UI) that he can add with one click and edit to
match his own unit.

Math assumptions (shown in the UI, not hidden):
- Peak load is every device on at once; surge load is everything
  starting at once (the conservative worst case).
- Daily energy = sum(running watts x quantity x hours per day).
  "Always on" is 24 hours.
- Generator fuel use at the entered load is estimated linearly
  from full-load consumption x load fraction (running load /
  rated running watts). Real consumption is not perfectly linear,
  so the fuel numbers are estimates.
- Generator "days" assumes the generator runs at peak load for
  the hours needed to deliver the day's energy (daily energy /
  peak load), burning fuel at the estimated rate while it runs.
- Battery usable energy = capacity x depth of discharge x
  inverter efficiency. Runtime hours = usable / peak load;
  days = usable / daily energy.

Storage: one SQLite file (power.db next to the hub code, or the
"power_db" config override), mirroring drawings.py — one row,
key 'setup', holding the whole setup as JSON. Localhost-only,
like inventory / pins / drawings: the household's power setup is
private, never shared to hotspot clients.

Storage: one SQLite file, stdlib only. No new dependencies.
"""

import copy
import json
import math
import sqlite3
import threading

FUEL_TYPES = ("gasoline", "diesel", "propane", "natural_gas")

# Typical household / prepper devices. Running and surge watts are
# typical published figures for a common size of each device — the
# UI labels them as estimates and every value is editable. Surge
# equals running for resistive loads (heaters, lights, chargers),
# which have no starting surge. Hours are a typical daily pattern;
# "always on" is 24.
DEVICE_LIBRARY = [
    {"name": "Refrigerator", "running_w": 150, "surge_w": 600,
     "hours_per_day": 8, "qty": 1,
     "note": "Compressor cycles on and off — about 8 h of run time a day."},
    {"name": "Chest freezer", "running_w": 100, "surge_w": 400,
     "hours_per_day": 8, "qty": 1,
     "note": "Compressor cycles on and off — about 8 h of run time a day."},
    {"name": "Well pump (1/2 HP)", "running_w": 1000, "surge_w": 2000,
     "hours_per_day": 1, "qty": 1,
     "note": "Runs in short bursts when water is used."},
    {"name": "Sump pump (1/3 HP)", "running_w": 800, "surge_w": 1500,
     "hours_per_day": 1, "qty": 1,
     "note": "Runs in short bursts when the pit fills."},
    {"name": "Furnace blower (gas heat)", "running_w": 800, "surge_w": 1200,
     "hours_per_day": 6, "qty": 1,
     "note": "Fan only — the heat itself comes from gas."},
    {"name": "Space heater", "running_w": 1500, "surge_w": 1500,
     "hours_per_day": 4, "qty": 1,
     "note": "Resistive heat — no starting surge, but a heavy load."},
    {"name": "Window AC (8,000 BTU)", "running_w": 1000, "surge_w": 2000,
     "hours_per_day": 6, "qty": 1,
     "note": "Compressor start is the surge; check the nameplate."},
    {"name": "Microwave", "running_w": 1200, "surge_w": 1200,
     "hours_per_day": 0.5, "qty": 1,
     "note": "Short bursts — 30 minutes a day is plenty for most homes."},
    {"name": "Coffee maker", "running_w": 1000, "surge_w": 1000,
     "hours_per_day": 0.5, "qty": 1,
     "note": "Brewing only; a warming plate draws far less."},
    {"name": "Electric water heater", "running_w": 4500, "surge_w": 4500,
     "hours_per_day": 2, "qty": 1,
     "note": "Usually too big for a portable generator — check before adding."},
    {"name": "LED lights (room)", "running_w": 20, "surge_w": 20,
     "hours_per_day": 5, "qty": 1,
     "note": "A few LED bulbs in one room."},
    {"name": "Laptop", "running_w": 65, "surge_w": 65,
     "hours_per_day": 4, "qty": 1,
     "note": "Typical 65 W charger; check the brick for the exact rating."},
    {"name": "Phone charger", "running_w": 10, "surge_w": 10,
     "hours_per_day": 2, "qty": 1,
     "note": "A phone draws 5-15 W while charging."},
    {"name": "Internet router", "running_w": 15, "surge_w": 15,
     "hours_per_day": 24, "qty": 1,
     "note": "Always on — router plus modem."},
    {"name": "CPAP", "running_w": 40, "surge_w": 40,
     "hours_per_day": 8, "qty": 1,
     "note": "Overnight use; more with a heated humidifier."},
    {"name": "Portable fan", "running_w": 50, "surge_w": 75,
     "hours_per_day": 8, "qty": 1,
     "note": "Small motor — a modest starting surge."},
    {"name": "TV", "running_w": 100, "surge_w": 100,
     "hours_per_day": 3, "qty": 1,
     "note": "A modern flat panel; older sets draw more."},
    {"name": "Radio (base / charger)", "running_w": 25, "surge_w": 25,
     "hours_per_day": 4, "qty": 1,
     "note": "Base station or handheld charger."},
]

MAX_DEVICES = 100
MAX_NAME_LEN = 100
MAX_WATTS = 100000
MAX_QTY = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS power_setup (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

SETUP_KEY = "setup"


def default_setup():
    """An empty setup — no generator, battery, or devices invented."""
    return {"devices": [], "generator": {}, "battery": {}}


def _is_number(value):
    """A real finite number (bools are ints in Python — rejected)."""
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _num(value, field, minimum=None, maximum=None):
    """Coerce and range-check one numeric field (ValueError if bad)."""
    if not _is_number(value):
        raise ValueError(f"{field} must be a number.")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be at least {minimum}.")
    if maximum is not None and value > maximum:
        raise ValueError(f"{field} must be at most {maximum}.")
    return value


def _check_name(name, label):
    """An optional name: a string within the length limit."""
    if name is not None:
        if not isinstance(name, str) or len(name) > MAX_NAME_LEN:
            raise ValueError(f"{label} name is too long (max 100 characters).")


def _check_surge(running, surge, message):
    """Surge must not be below running, when both are given."""
    if running is not None and surge is not None and surge < running:
        raise ValueError(message)


def validate_device(device):
    """One device dict in shape. Raises ValueError; returns None."""
    if not isinstance(device, dict):
        raise ValueError("Each device must be an object.")
    name = device.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Each device needs a name.")
    if len(name.strip()) > MAX_NAME_LEN:
        raise ValueError("Device name is too long (max 100 characters).")
    running = _num(device.get("running_w"), "running watts",
                   minimum=0, maximum=MAX_WATTS)
    surge = _num(device.get("surge_w"), "surge watts",
                 minimum=0, maximum=MAX_WATTS)
    _check_surge(running, surge,
                 f"Surge watts for {name.strip()} cannot be below running watts.")
    qty = device.get("qty")
    if isinstance(qty, bool) or not isinstance(qty, int):
        raise ValueError(f"Quantity for {name.strip()} must be a whole number.")
    if not 1 <= qty <= MAX_QTY:
        raise ValueError(f"Quantity for {name.strip()} must be 1-100.")
    _num(device.get("hours_per_day"), "hours per day",
         minimum=0, maximum=24)
    return None


def _validate_generator(generator):
    """Generator dict in shape (empty dict = no generator)."""
    if not isinstance(generator, dict):
        raise ValueError("The generator must be an object.")
    if not generator:
        return
    _check_name(generator.get("name"), "Generator")
    running = generator.get("running_w")
    if running is not None:
        _num(running, "generator running watts", minimum=1, maximum=MAX_WATTS)
    surge = generator.get("surge_w")
    if surge is not None:
        _num(surge, "generator surge watts", minimum=1, maximum=MAX_WATTS)
    _check_surge(running, surge,
                 "Generator surge watts cannot be below running watts.")
    fuel_type = generator.get("fuel_type")
    if fuel_type is not None and fuel_type not in FUEL_TYPES:
        raise ValueError(
            "Fuel type must be one of: " + ", ".join(FUEL_TYPES) + ".")
    for field in ("fuel_capacity_gal", "fuel_on_hand_gal"):
        if generator.get(field) is not None:
            _num(generator[field], field.replace("_", " "), minimum=0)
    if generator.get("full_load_gph") is not None:
        _num(generator["full_load_gph"], "full-load fuel use",
             minimum=0.01)


def _validate_battery(battery):
    """Battery dict in shape (empty dict = no battery backup)."""
    if not isinstance(battery, dict):
        raise ValueError("The battery must be an object.")
    if not battery:
        return
    _check_name(battery.get("name"), "Battery")
    capacity_wh = battery.get("capacity_wh")
    if capacity_wh is not None:
        _num(capacity_wh, "battery capacity", minimum=1)
    capacity_ah = battery.get("capacity_ah")
    capacity_v = battery.get("capacity_v")
    if capacity_ah is not None:
        _num(capacity_ah, "battery amp-hours", minimum=0.1)
    if capacity_v is not None:
        _num(capacity_v, "battery volts", minimum=1)
    if capacity_wh is None and (capacity_ah is None or capacity_v is None):
        raise ValueError(
            "Battery capacity needs watt-hours, or amp-hours plus volts.")
    inverter_w = battery.get("inverter_w")
    if inverter_w is not None:
        _num(inverter_w, "inverter watts", minimum=1, maximum=MAX_WATTS)
    inverter_surge_w = battery.get("inverter_surge_w")
    if inverter_surge_w is not None:
        _num(inverter_surge_w, "inverter surge watts",
             minimum=1, maximum=MAX_WATTS)
    _check_surge(inverter_w, inverter_surge_w,
                 "Inverter surge watts cannot be below inverter watts.")
    if battery.get("efficiency_pct") is not None:
        _num(battery["efficiency_pct"], "inverter efficiency",
             minimum=1, maximum=100)
    if battery.get("dod_pct") is not None:
        _num(battery["dod_pct"], "depth of discharge",
             minimum=1, maximum=100)


def validate_setup(setup):
    """A whole setup in shape. Raises ValueError; returns None."""
    if not isinstance(setup, dict):
        raise ValueError("The power setup must be an object.")
    devices = setup.get("devices")
    if not isinstance(devices, list):
        raise ValueError("Devices must be a list.")
    if len(devices) > MAX_DEVICES:
        raise ValueError(f"At most {MAX_DEVICES} devices.")
    for device in devices:
        validate_device(device)
    _validate_generator(setup.get("generator", {}))
    _validate_battery(setup.get("battery", {}))
    return None


def _clean_device(device):
    """Normalise one device for storage and calculation."""
    return {
        "name": str(device["name"]).strip(),
        "running_w": float(device["running_w"]),
        "surge_w": float(device["surge_w"]),
        "qty": int(device["qty"]),
        "hours_per_day": float(device["hours_per_day"]),
    }


def clean_setup(setup):
    """Normalise a setup (numbers as floats, names trimmed, defaults
    filled) after validation. The UI always receives this shape."""
    validate_setup(setup)
    generator = dict(setup.get("generator") or {})
    battery = dict(setup.get("battery") or {})
    if generator.get("name") is not None:
        generator["name"] = str(generator["name"]).strip()
    if battery.get("name") is not None:
        battery["name"] = str(battery["name"]).strip()
    # Defaults only for a real battery (one with a capacity) — an
    # empty battery dict must stay empty, or validation would
    # demand a capacity for a battery that was never entered.
    if _battery_capacity_wh(battery) is not None:
        battery.setdefault("efficiency_pct", 90)
        battery.setdefault("dod_pct", 80)
    return {
        "devices": [_clean_device(d) for d in setup.get("devices", [])],
        "generator": generator,
        "battery": battery,
    }


def _round(value, places=1):
    """Round a number for display (None stays None)."""
    if value is None:
        return None
    return round(float(value), places)


def device_totals(devices):
    """Peak load, surge load, and daily energy for a device list.

    Peak = every device on at once. Surge = everything starting at
    once (the conservative worst case). Daily energy = running
    watts x quantity x hours per day, summed.
    """
    cleaned = [_clean_device(d) for d in devices]
    per_device = []
    for device in cleaned:
        daily = device["running_w"] * device["qty"] * device["hours_per_day"]
        per_device.append({
            "name": device["name"],
            "qty": device["qty"],
            "running_w": _round(device["running_w"], 0),
            "surge_w": _round(device["surge_w"], 0),
            "hours_per_day": device["hours_per_day"],
            "daily_wh": _round(daily, 0),
        })
    return {
        "peak_w": _round(sum(d["running_w"] * d["qty"] for d in cleaned), 0),
        "surge_w": _round(sum(d["surge_w"] * d["qty"] for d in cleaned), 0),
        "daily_wh": _round(sum(d["daily_wh"] for d in per_device), 0),
        "per_device": per_device,
    }


def _battery_capacity_wh(battery):
    """Capacity in Wh — direct Wh wins, else Ah x volts."""
    if battery.get("capacity_wh") is not None:
        return float(battery["capacity_wh"])
    if battery.get("capacity_ah") is not None and battery.get("capacity_v") is not None:
        return float(battery["capacity_ah"]) * float(battery["capacity_v"])
    return None


def _fit(peak, surge, running_cap, surge_cap,
         running_label, surge_label, other_label):
    """Fit verdict shared by the generator and battery results.

    A cap of None means "no rating given" — the load fits that
    check by default. Returns the fits flags, the limiting factor,
    and the over-by amounts.
    """
    fits_running = running_cap is None or peak <= running_cap
    fits_surge = surge_cap is None or surge <= surge_cap
    if not fits_running:
        limiting = running_label
    elif not fits_surge:
        limiting = surge_label
    else:
        limiting = other_label
    return {
        "fits_running": fits_running,
        "fits_surge": fits_surge,
        "fits": fits_running and fits_surge,
        "limiting_factor": limiting,
        "over_by_w": (_round(peak - running_cap, 0)
                      if (running_cap is not None and not fits_running) else 0),
        "surge_over_by_w": (_round(surge - surge_cap, 0)
                            if (surge_cap is not None and not fits_surge) else 0),
    }


def generator_results(setup, totals):
    """Fit + runtime for the generator, or None if none entered.

    Returns None when the generator has no running watts (nothing
    to size against). A generator that cannot carry the load reports
    fits False with a named limiting factor and no runtime — an
    overloaded generator does not run the load at all.
    """
    generator = setup.get("generator") or {}
    running_w = generator.get("running_w")
    if running_w is None:
        return None
    running_w = float(running_w)
    surge_w = generator.get("surge_w")
    surge_w = float(surge_w) if surge_w is not None else None
    peak = float(totals["peak_w"])
    surge = float(totals["surge_w"])
    daily_wh = float(totals["daily_wh"])
    fit = _fit(peak, surge, running_w, surge_w,
               "running watts", "surge watts", "fuel")
    fits_running = fit["fits_running"]
    fits_surge = fit["fits_surge"]
    fits = fit["fits"]
    load_fraction = (peak / running_w) if running_w > 0 else None
    full_load_gph = generator.get("full_load_gph")
    full_load_gph = float(full_load_gph) if full_load_gph is not None else None
    fuel_on_hand = generator.get("fuel_on_hand_gal")
    fuel_on_hand = float(fuel_on_hand) if fuel_on_hand is not None else None
    # Fuel use at this load, estimated linearly from full-load use.
    fuel_use_gph = None
    if full_load_gph is not None and load_fraction is not None:
        fuel_use_gph = full_load_gph * load_fraction
    runtime_hours = None
    runtime_full_load_hours = None
    days = None
    if fits and fuel_use_gph and fuel_use_gph > 0 and fuel_on_hand is not None:
        runtime_hours = fuel_on_hand / fuel_use_gph
    if full_load_gph and full_load_gph > 0 and fuel_on_hand is not None:
        runtime_full_load_hours = fuel_on_hand / full_load_gph
    if (fits and fuel_use_gph and fuel_use_gph > 0 and fuel_on_hand is not None
            and peak > 0 and daily_wh > 0):
        # Hours the generator must run per day to deliver the day's
        # energy at peak load, times fuel use, is the daily fuel.
        hours_per_day = daily_wh / peak
        days = fuel_on_hand / (fuel_use_gph * hours_per_day)
    return {
        "name": (generator.get("name") or "").strip(),
        "running_w": _round(running_w, 0),
        "surge_w": _round(surge_w, 0) if surge_w is not None else None,
        "fuel_type": generator.get("fuel_type"),
        "fuel_capacity_gal": generator.get("fuel_capacity_gal"),
        "fuel_on_hand_gal": fuel_on_hand,
        "full_load_gph": full_load_gph,
        **fit,
        "load_fraction": _round(load_fraction, 2) if load_fraction is not None else None,
        "load_pct": _round(load_fraction * 100, 0) if load_fraction is not None else None,
        "fuel_use_gph": _round(fuel_use_gph, 2) if fuel_use_gph is not None else None,
        "runtime_hours": _round(runtime_hours, 1),
        "runtime_full_load_hours": _round(runtime_full_load_hours, 1),
        "days": _round(days, 1),
    }


def battery_results(setup, totals):
    """Fit + runtime for the battery backup, or None if none entered.

    Returns None when the battery has no capacity (nothing to size
    against). A load over the inverter rating reports fits False
    with a named limiting factor and no runtime.
    """
    battery = setup.get("battery") or {}
    capacity_wh = _battery_capacity_wh(battery)
    if capacity_wh is None:
        return None
    peak = float(totals["peak_w"])
    surge = float(totals["surge_w"])
    daily_wh = float(totals["daily_wh"])
    efficiency = float(battery.get("efficiency_pct", 90)) / 100.0
    dod = float(battery.get("dod_pct", 80)) / 100.0
    usable_wh = capacity_wh * dod * efficiency
    inverter_w = battery.get("inverter_w")
    inverter_w = float(inverter_w) if inverter_w is not None else None
    inverter_surge_w = battery.get("inverter_surge_w")
    inverter_surge_w = (float(inverter_surge_w)
                        if inverter_surge_w is not None else None)
    fit = _fit(peak, surge, inverter_w, inverter_surge_w,
               "inverter watts", "inverter surge watts", "battery capacity")
    fits_running = fit["fits_running"]
    fits_surge = fit["fits_surge"]
    fits = fit["fits"]
    runtime_hours = None
    days = None
    if fits and peak > 0:
        runtime_hours = usable_wh / peak
    if fits and daily_wh > 0:
        days = usable_wh / daily_wh
    return {
        "name": (battery.get("name") or "").strip(),
        "capacity_wh": _round(capacity_wh, 0),
        "capacity_ah": battery.get("capacity_ah"),
        "capacity_v": battery.get("capacity_v"),
        "inverter_w": _round(inverter_w, 0) if inverter_w is not None else None,
        "inverter_surge_w": (_round(inverter_surge_w, 0)
                             if inverter_surge_w is not None else None),
        "efficiency_pct": battery.get("efficiency_pct", 90),
        "dod_pct": battery.get("dod_pct", 80),
        "usable_wh": _round(usable_wh, 0),
        **fit,
        "runtime_hours": _round(runtime_hours, 1),
        "days": _round(days, 1),
    }


def calculate_power(setup):
    """The whole calculation: totals, generator, battery, verdict.

    Raises ValueError on a bad setup. The verdict is a plain
    summary the UI can show as-is.
    """
    cleaned = clean_setup(setup)
    totals = device_totals(cleaned["devices"])
    generator = generator_results(cleaned, totals)
    battery = battery_results(cleaned, totals)
    has_devices = len(cleaned["devices"]) > 0
    if not has_devices:
        verdict = {"has_devices": False,
                   "summary": "No devices yet — add the things you want to run."}
    else:
        parts = []
        if generator is None and battery is None:
            parts.append("Add your generator and battery backup to see "
                         "whether this load runs on either.")
        if generator is not None:
            parts.append(
                "Generator: " + ("fits" if generator["fits"]
                                 else "does not fit")
                + (f" — {generator['runtime_hours']} h on the fuel on hand"
                   if generator["runtime_hours"] is not None else "")
                + f" (limited by {generator['limiting_factor']}).")
        if battery is not None:
            parts.append(
                "Battery: " + ("fits" if battery["fits"]
                               else "does not fit")
                + (f" — {battery['runtime_hours']} h on the battery"
                   if battery["runtime_hours"] is not None else "")
                + f" (limited by {battery['limiting_factor']}).")
        verdict = {"has_devices": True, "summary": " ".join(parts)}
    return {
        "setup": cleaned,
        "totals": totals,
        "generator": generator,
        "battery": battery,
        "verdict": verdict,
    }


class PowerStore:
    """SQLite-backed power setup. One row, key 'setup', holding the
    whole setup as JSON — the setup is one document, not a list.
    One connection per call, serialised, mirroring DrawingStore."""

    def __init__(self, db_path):
        self.db_path = db_path
        self._lock = threading.Lock()

    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        return conn

    def load(self):
        """The saved setup, or an empty default when nothing is saved.

        Raises sqlite3.Error if the database cannot be read (a corrupt
        DB must surface as an error, never as an empty store).
        """
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value FROM power_setup WHERE key = ?",
                    (SETUP_KEY,)).fetchone()
                if row is None:
                    return default_setup()
                return clean_setup(json.loads(row["value"]))
            finally:
                conn.close()

    def save(self, setup):
        """Save a setup. Raises ValueError on bad input."""
        cleaned = clean_setup(setup)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO power_setup (key, value)"
                    " VALUES (?, ?)",
                    (SETUP_KEY, json.dumps(cleaned, sort_keys=True)),
                )
                conn.commit()
                return cleaned
            finally:
                conn.close()
