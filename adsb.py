"""ADS-B aircraft tracking for the hub (plane half of our own
drone + plane tracker, bug-log item 37).

Planes broadcast ADS-B (Automatic Dependent Surveillance-Broadcast)
on 1090 MHz: identity, altitude, speed, and GPS position, in the
clear, about twice a second. An RTL-SDR tuned to 1090 MHz can hear
them for tens of kilometres with a decent antenna, and this module
decodes them in pure Python and plots them on the hub's map.

Pipeline (the same public approach as District47 SkyWatch's native
ADS-B decoder — skywatch/adsb/native.py — but written for this hub,
not copied): open the RTL-SDR at 2 MS/s on 1090 MHz, compute the
magnitude |I + jQ|, slide a Mode-S preamble matched filter across
it, slice the 112 PPM bits after each candidate preamble, hex-encode,
verify the Mode-S CRC, and hand the message to pyModeS for the
CPR position / altitude / callsign / velocity. A tracker holds the
live aircraft in memory (no database — tracks are transient) and
drops any aircraft unheard for 60 s. The endpoint never invents an
aircraft: with no library, no device, or no signal it says so, with
a human reason.

Physics that bound this module (do not try to work around them):
one dongle is one frequency — 1090 MHz occupies the RTL-SDR, so
UAT 978 would need a second dongle. The RTL-SDR V4 cannot receive
2.4/5.8 GHz, so DJI OcuSync DroneID is out of scope (the drone /
Remote ID half comes later). 900 MHz ELRS/Crossfire is detection
only (no position) and is also out of scope here.

Dependencies: pyrtlsdr, pyModeS, numpy — all pip-installable, no
compiler, no non-Python binary beyond librtlsdr.dll (which the
RTL-SDR Blog driver provides). The module is import-safe without
them: the link reports no_library and the hub still starts.
"""

import copy
import os
import threading
import time
from datetime import datetime, timezone

try:
    import numpy as np
    _HAVE_NUMPY = True
except Exception:  # noqa: BLE001, F401 - any load failure (not just a missing module) means no_library; the hub must still start
    np = None
    _HAVE_NUMPY = False

try:
    import pyModeS as _pymodes
    from pyModeS.position import airborne_position_pair as _cpr_pair
    _HAVE_PYMODES = True
except Exception:  # noqa: BLE001, F401 - any load failure (not just a missing module) means no_library; the hub must still start
    _pymodes = None
    _cpr_pair = None
    _HAVE_PYMODES = False

# pyrtlsdr loads rtlsdr.dll via ctypes. pyrtlsdr 0.4+ binds
# symbols at import time (rtlsdr_set_dithering and the GPIO
# helpers) that only the librtlsdr FORK exports — neither the
# Osmocom nor the rtl-sdr-blog driver DLL has them, so a plain
# `pip install pyrtlsdr` fails to import against either DLL
# (verified live 2026-11-30: both the SDR++ DLL and the
# rtl-sdr-blog release DLL lack rtlsdr_set_dithering). The fix
# is the [lib] extra: `pip install "pyrtlsdr[lib]"` installs
# pyrtlsdrlib, which bundles a librtlsdr binary that exports
# all 8 symbols, and pyrtlsdr loads that bundled DLL. The hub
# folder must NOT contain its own rtlsdr.dll — adsb.py used to
# add its own directory to the DLL search path so a copied DLL
# would be found, but that made a stale hub DLL take precedence
# over the bundled one and break the import again. The deploy
# script deletes any hub rtlsdr.dll for the same reason. (The
# SDR++ folder keeps its own DLL for SDR++ itself, which does
# not need the dithering/GPIO symbols.)

try:
    from rtlsdr import RtlSdr as _RtlSdr
    _HAVE_PYRTLSDR = True
except Exception:  # noqa: BLE001, F401 - a stale rtlsdr.dll raises AttributeError (not ImportError) at import time; any load failure means no_library, and the hub must still start
    _RtlSdr = None
    _HAVE_PYRTLSDR = False

# How long the endpoint waits for the link's first poll before
# serving the cached (possibly "starting") state.
FIRST_POLL_WAIT = 3.0
# Receiver: 2 MS/s gives 2 samples per Mode-S bit (1 us per bit).
SAMPLE_RATE = 2_000_000
CENTER_FREQ = 1_090_000_000
# IQ samples read per chunk (~0.13 s at 2 MS/s).
CHUNK_SAMPLES = 256 * 1024
# A Mode-S frame is 8 us of preamble + 112 us of data = 120 us,
# which is 240 samples at 2 MS/s.
FRAME_SAMPLES = 240
PREAMBLE_LEN = 16
# How long an aircraft stays on the map after its last sighting.
STALE_AFTER = 60.0
# How far apart the even and odd halves of a CPR pair may be and
# still count as one position (DO-260B: 10 s).
PAIR_WINDOW = 10.0
# How long the receiver may run with no valid frame before it
# reports no_signal (antenna / gain, or genuinely quiet airspace).
NO_SIGNAL_AFTER = 60.0
# Cap on tracked aircraft (a busy sky near Boston is dozens, not
# hundreds; the cap is a safety valve, not a target).
MAX_AIRCRAFT = 200
# How long the link waits before retrying a missing device (the
# driver may be installed, or the dongle plugged in, meanwhile).
RETRY_DELAY = 10.0

# States the snapshot's "state" field can hold. "connected" is True
# while the device is open and reading (states connected and
# no_signal); the other states mean the receiver is not running.
STATE_STARTING = "starting"
STATE_CONNECTED = "connected"
STATE_NO_LIBRARY = "no_library"
STATE_NO_DEVICE = "no_device"
STATE_NO_SIGNAL = "no_signal"
STATE_DISCONNECTED = "disconnected"

# Mode-S preamble at 2 MS/s (0.5 us per sample): pulses at 0, 1.0,
# 3.5 and 4.5 us, i.e. samples 0, 2, 7 and 9 of a 16-sample window.
_PREAMBLE_PULSES = (0, 2, 7, 9)
_PREAMBLE_VALLEYS = (1, 5, 8, 10)
# Mode-S CRC-24 generator polynomial (0xFFF409), the 24-bit form
# with the x^24 term implicit. Verified against pyModeS.util.crc:
# it returns 0 for every known-good frame below, non-zero for a
# corrupted one.
_CRC_POLY = 0xFFF409


def _utcnow_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _crc24(data):
    """Mode-S CRC-24 over bytes; 0 means the message is intact.

    This is the syndrome: for a valid 112-bit Mode-S frame the
    parity field was chosen so the CRC over the whole message is 0.
    (Checked against pyModeS.util.crc on the known vectors: 0 for
    the even, odd, callsign and velocity frames, non-zero for a
    corrupted frame.)
    """
    crc = 0
    for byte in data:
        crc ^= (byte << 16)
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= _CRC_POLY
            crc &= 0xFFFFFF
    return crc


def _bits_to_hex(bits):
    out = []
    for i in range(0, len(bits), 4):
        nibble = 0
        for bit in bits[i:i + 4]:
            nibble = (nibble << 1) | bit
        out.append("%X" % nibble)
    return "".join(out)


def _slice_frame(mag, start):
    """PPM-decode the 112 bits after a preamble at `start`.

    Each bit is 1 us (2 samples): a "1" puts the pulse in the
    first half, a "0" in the second half. Returns the hex string
    when the CRC passes and the downlink format is ADS-B
    (DF17/DF18), else None.
    """
    bits = []
    base = start + PREAMBLE_LEN
    for j in range(112):
        a = mag[base + 2 * j]
        b = mag[base + 2 * j + 1]
        bits.append(1 if a > b else 0)
    hexmsg = _bits_to_hex(bits)
    try:
        raw = bytes.fromhex(hexmsg)
    except ValueError:
        return None
    if _crc24(raw) != 0:
        return None
    if (raw[0] >> 3) not in (17, 18):
        return None
    return hexmsg


def demodulate(magnitude):
    """Find Mode-S/ADS-B frames in magnitude samples (2 MS/s).

    `magnitude` is a 1-D array of |I + jQ|. Returns the list of
    CRC-valid 112-bit ADS-B hex messages found, in order. The
    detector is deliberately permissive — a preamble matched
    filter plus a threshold — because the CRC gate makes a false
    positive essentially impossible (2^-24 per candidate), while
    a missed frame is harmless: ADS-B repeats twice a second.
    Returns [] when numpy is missing.
    """
    if not _HAVE_NUMPY or magnitude is None:
        return []
    mag = np.asarray(magnitude, dtype=float)
    if len(mag) < FRAME_SAMPLES:
        return []
    # Bipolar preamble pattern: +1 at the pulse samples, -0.5 at a
    # few valley samples, so a wide noise burst does not look like
    # a preamble.
    pattern = np.zeros(PREAMBLE_LEN)
    for i in _PREAMBLE_PULSES:
        pattern[i] = 1.0
    for i in _PREAMBLE_VALLEYS:
        pattern[i] = -0.5
    corr = np.correlate(mag, pattern, mode="valid")
    # The median magnitude is the quiet level; a real preamble
    # stands well above it.
    noise = float(np.median(mag))
    threshold = max(4.0 * noise, 0.5)
    out = []
    above = np.where(corr >= threshold)[0]
    if len(above) == 0:
        return out
    # Group consecutive above-threshold indices into runs and take
    # the strongest sample of each run as the candidate: one strong
    # preamble must not fire on every adjacent sample.
    runs = []
    start = above[0]
    prev = above[0]
    for idx in above[1:]:
        if idx == prev + 1:
            prev = idx
            continue
        runs.append((start, prev))
        start = idx
        prev = idx
    runs.append((start, prev))
    i = 0
    n = len(mag)
    for lo, hi in runs:
        cand = lo + int(np.argmax(corr[lo:hi + 1]))
        if cand < i:
            continue
        if cand + FRAME_SAMPLES > n:
            continue
        hexmsg = _slice_frame(mag, cand)
        if hexmsg is not None:
            out.append(hexmsg)
            i = cand + FRAME_SAMPLES
    return out


def decode_message(hexmsg):
    """Decode one 112-bit Mode-S hex message via pyModeS.

    Returns the decoded dict (df, icao, typecode, altitude,
    callsign, groundspeed, track, vertical_rate, cpr_format,
    cpr_lat, cpr_lon), or None when the message is not a valid
    DF17/DF18 ADS-B frame (bad CRC, wrong length, wrong DF, or
    pyModeS missing). A 56-bit DF11 all-call reply is not ADS-B
    and is ignored.
    """
    if not _HAVE_PYMODES:
        return None
    if not isinstance(hexmsg, str) or len(hexmsg) != 28:
        return None
    try:
        raw = bytes.fromhex(hexmsg)
    except ValueError:
        return None
    if _crc24(raw) != 0:
        return None
    if (raw[0] >> 3) not in (17, 18):
        return None
    try:
        decoded = _pymodes.decode(hexmsg)
    except Exception:
        return None
    if not decoded or decoded.get("crc_valid") is not True:
        return None
    return dict(decoded)


class AircraftTracker:
    """Live aircraft, in memory (tracks are transient: no database).

    `update()` takes a decoded message dict (from decode_message)
    and a timestamp (seconds). `aircraft(now)` returns the live
    list, staleness-pruned. CPR positions come from an even + odd
    pair within PAIR_WINDOW: the newer frame defines the reported
    position (DO-260B). The tracker never invents an aircraft — an
    empty tracker returns an empty list, and a position appears
    only once both halves of a pair have been heard.
    """

    def __init__(self, stale_after=STALE_AFTER, pair_window=PAIR_WINDOW):
        self._stale_after = float(stale_after)
        self._pair_window = float(pair_window)
        self._aircraft = {}
        self._pending = {}
        # The API reads the tracker (aircraft()) on one thread while
        # the receiver thread writes it (update()); the lock makes
        # the snapshot atomic, like DroneTracker. Without it a
        # cap-deletion between list() and the lookup raised KeyError.
        self._lock = threading.Lock()

    def update(self, decoded, timestamp):
        """Fold one decoded message into the live aircraft."""
        with self._lock:
            if not decoded or not isinstance(decoded, dict):
                return
            icao = decoded.get("icao")
            if not icao or not isinstance(icao, str):
                return
            rec = self._aircraft.setdefault(
                icao, {"icao": icao, "callsign": None, "lat": None,
                       "lon": None, "altitude_ft": None, "speed_kt": None,
                       "heading_deg": None, "vertical_rate_fpm": None,
                       "last_seen": timestamp})
            if len(self._aircraft) > MAX_AIRCRAFT:
                # Safety valve: drop the stalest aircraft first.
                oldest = min(self._aircraft,
                             key=lambda k: self._aircraft[k]["last_seen"])
                del self._aircraft[oldest]
                self._pending.pop(oldest, None)
            rec["last_seen"] = timestamp
            if decoded.get("callsign"):
                rec["callsign"] = str(decoded["callsign"]).strip() or None
            if decoded.get("altitude") is not None:
                rec["altitude_ft"] = decoded["altitude"]
            if decoded.get("groundspeed") is not None:
                rec["speed_kt"] = decoded["groundspeed"]
            if decoded.get("track") is not None:
                rec["heading_deg"] = round(float(decoded["track"]), 1)
            if decoded.get("vertical_rate") is not None:
                rec["vertical_rate_fpm"] = decoded["vertical_rate"]
            # Airborne position (BDS 0,5): the CPR half is buffered
            # until its pair arrives within the window.
            if decoded.get("bds") == "0,5" and decoded.get("cpr_format") in (0, 1):
                self._update_position(icao, decoded, timestamp)

    def _update_position(self, icao, decoded, timestamp):
        # Called from update() with self._lock held; it touches
        # _pending and _aircraft, so it must not acquire the lock
        # itself (a plain Lock would deadlock).
        fmt = decoded["cpr_format"]
        key = "even" if fmt == 0 else "odd"
        pending = self._pending.setdefault(icao, {})
        pending[key] = (decoded["cpr_lat"], decoded["cpr_lon"], timestamp)
        other = "odd" if key == "even" else "even"
        if other not in pending:
            return
        if abs(timestamp - pending[other][2]) > self._pair_window:
            return
        if _cpr_pair is None:
            return
        even = pending["even"]
        odd = pending["odd"]
        even_is_newer = even[2] >= odd[2]
        try:
            pos = _cpr_pair(even[0], even[1], odd[0], odd[1],
                            even_is_newer=even_is_newer)
        except Exception:
            return
        if pos is None:
            return
        lat, lon = pos
        self._aircraft[icao]["lat"] = round(lat, 5)
        self._aircraft[icao]["lon"] = round(lon, 5)

    def aircraft(self, now):
        """Live aircraft, staleness-pruned, sorted by callsign/ICAO."""
        with self._lock:
            out = []
            for icao in list(self._aircraft):
                rec = self._aircraft[icao]
                if now - rec["last_seen"] > self._stale_after:
                    del self._aircraft[icao]
                    self._pending.pop(icao, None)
                    continue
                out.append({
                    "icao": icao,
                    "callsign": rec["callsign"],
                    "lat": rec["lat"],
                    "lon": rec["lon"],
                    "altitude_ft": rec["altitude_ft"],
                    "speed_kt": rec["speed_kt"],
                    "heading_deg": rec["heading_deg"],
                    "vertical_rate_fpm": rec["vertical_rate_fpm"],
                    "last_seen": rec["last_seen"],
                    "age_s": round(now - rec["last_seen"], 1),
                })
            out.sort(key=lambda a: (a.get("callsign") or a["icao"]))
            return out


def _default_sdr_factory(device_index=0):
    """Open the RTL-SDR (real library). Raises when no device is
    present — which is the expected state until the Zadig WinUSB
    driver is installed. `device_index` selects the dongle when
    more than one RTL-SDR is plugged in."""
    return _RtlSdr(device_index=device_index)


class ADSBLink:
    """One RTL-SDR, read in a background thread (like MeshCoreLink).

    `sdr_factory` is the seam for tests: a callable returning an
    object with the pyrtlsdr API (read_samples(n) -> complex IQ,
    close(), and sample_rate / center_freq / gain attributes).
    `_force_no_library` is the seam for the no_library test.
    The snapshot never blocks on the radio: snapshot() waits at
    most a few seconds for the first attempt, then serves the
    cached state.
    """

    def __init__(self, device_index=0, sdr_factory=None, log=None,
                 _force_no_library=False):
        self._device_index = device_index
        self._factory = sdr_factory
        self._log = log or (lambda msg: None)
        self._force_no_library = _force_no_library
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._first_attempt = threading.Event()
        self._tracker = AircraftTracker()
        self._frames_seen = 0
        self._last_frame_at = None
        self._connected_at = None
        self._tail = None
        self._state = {
            "connected": False,
            "state": STATE_STARTING,
            "reason": "ADS-B receiver starting — checking for the RTL-SDR.",
            "aircraft": [],
            "frames_seen": 0,
            "aircraft_tracked": 0,
            "last_frame_at": None,
            "updated_at": None,
        }
        self._thread = None

    def start(self):
        """Start the background thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run,
                                        name="adsb-link", daemon=True)
        self._thread.start()

    def stop(self):
        """Stop the background thread (best-effort; it is a daemon)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def snapshot(self, wait=None):
        """The current receiver state (a copy), with the live
        aircraft list. If wait is given, block up to that many
        seconds for the first attempt to finish, so the endpoint
        serves a real answer on first load instead of "starting"."""
        self.start()
        if wait:
            self._first_attempt.wait(timeout=wait)
        with self._lock:
            state = copy.deepcopy(self._state)
        state["aircraft"] = self._tracker.aircraft(time.time())
        state["aircraft_tracked"] = len(state["aircraft"])
        return state

    def _set(self, **fields):
        with self._lock:
            self._state.update(fields)

    def _fail(self, state, reason):
        """A terminal not-connected state: connected:false with a
        reason, never an empty success. Marks the first attempt
        done so snapshot() stops waiting."""
        self._set(connected=False, state=state, reason=reason)
        self._first_attempt.set()

    def _refresh(self):
        """Recompute the snapshot's counts and the no_signal
        state from the tracker's live aircraft."""
        now = time.time()
        with self._lock:
            self._state["frames_seen"] = self._frames_seen
            self._state["last_frame_at"] = self._last_frame_at
            self._state["updated_at"] = _utcnow_iso()
            if (self._state.get("state") == STATE_CONNECTED
                    and self._connected_at is not None
                    and now - self._connected_at > NO_SIGNAL_AFTER
                    and (self._last_frame_at is None
                         or now - self._last_frame_at > NO_SIGNAL_AFTER)):
                self._state["state"] = STATE_NO_SIGNAL
                self._state["reason"] = (
                    "Receiver is running on 1090 MHz but no aircraft "
                    "have been heard in the last minute — check the "
                    "antenna and the gain.")
            elif (self._state.get("state") == STATE_NO_SIGNAL
                    and self._last_frame_at is not None
                    and now - self._last_frame_at <= NO_SIGNAL_AFTER):
                self._state["state"] = STATE_CONNECTED
                self._state["reason"] = "Receiving ADS-B on 1090 MHz."

    def _run(self):
        try:
            self._loop_forever()
        except Exception as exc:  # noqa: BLE001 - a dead link thread must not kill the hub
            self._log(f"ads-b link thread failed: {exc}")
            self._fail(STATE_DISCONNECTED,
                       f"ADS-B receiver stopped unexpectedly ({exc}).")

    def _loop_forever(self):
        while not self._stop.is_set():
            result = self._attempt()
            if result == "no_library" or self._stop.is_set():
                # no_library is terminal until the hub restarts
                # with the library installed; anything else retries
                # after a backoff (the driver may be installed, or
                # the dongle plugged in, meanwhile).
                return
            self._stop.wait(timeout=RETRY_DELAY)

    def _attempt(self):
        """One open + read cycle. Returns "no_library" (terminal),
        "no_device", "disconnected", or "stopped"."""
        if self._force_no_library:
            self._fail(STATE_NO_LIBRARY,
                       "pyrtlsdr or pyModeS is not installed "
                       "(pip install pyrtlsdr pyModeS numpy) — the hub "
                       "cannot decode ADS-B.")
            return "no_library"
        if self._factory is None and not _HAVE_PYRTLSDR:
            self._fail(STATE_NO_LIBRARY,
                       "pyrtlsdr is not installed "
                       "(pip install pyrtlsdr) — the hub cannot open "
                       "the RTL-SDR.")
            return "no_library"
        if not _HAVE_PYMODES:
            self._fail(STATE_NO_LIBRARY,
                       "pyModeS is not installed "
                       "(pip install pyModeS) — the hub cannot decode "
                       "ADS-B.")
            return "no_library"
        if not _HAVE_NUMPY:
            self._fail(STATE_NO_LIBRARY,
                       "numpy is not installed "
                       "(pip install numpy) — the hub cannot decode "
                       "ADS-B.")
            return "no_library"
        try:
            if self._factory is not None:
                sdr = self._factory()
            else:
                sdr = _default_sdr_factory(self._device_index)
        except Exception as exc:  # noqa: BLE001 - a missing device is not a crash
            self._fail(STATE_NO_DEVICE,
                       "No RTL-SDR device found"
                       + (f" ({exc})" if str(exc) else "")
                       + " — plug in the dongle and install the Zadig "
                       "WinUSB driver for \"Bulk-In, Interface "
                       "(Interface 0)\" (USB ID 0BDA 2838 00).")
            return "no_device"
        try:
            sdr.sample_rate = SAMPLE_RATE
            sdr.center_freq = CENTER_FREQ
            sdr.gain = "auto"
        except Exception:
            pass
        self._connected_at = time.time()
        self._tail = None
        self._set(connected=True, state=STATE_CONNECTED,
                  reason="Receiving ADS-B on 1090 MHz.",
                  updated_at=_utcnow_iso())
        self._first_attempt.set()
        try:
            while not self._stop.is_set():
                try:
                    iq = sdr.read_samples(CHUNK_SAMPLES)
                except Exception as exc:  # noqa: BLE001 - a dead read ends the cycle, not the hub
                    self._log(f"ads-b read failed: {exc}")
                    break
                if iq is None or len(iq) == 0:
                    continue
                if _HAVE_NUMPY:
                    mag = np.abs(iq)
                    if self._tail is not None:
                        mag = np.concatenate([self._tail, mag])
                    self._tail = mag[-(FRAME_SAMPLES - 1):].copy() if len(mag) >= FRAME_SAMPLES else mag.copy()
                    for hexmsg in demodulate(mag):
                        self._frames_seen += 1
                        self._last_frame_at = time.time()
                        decoded = decode_message(hexmsg)
                        if decoded is not None:
                            # A malformed decoded dict must not kill
                            # the receiver thread (one bad frame once
                            # took the whole link down). Log it and
                            # drop the frame, like remoteid's
                            # _on_advertisement.
                            try:
                                self._tracker.update(decoded, time.time())
                            except Exception as exc:  # noqa: BLE001 - a bad frame must not kill the receiver
                                self._log(f"ads-b: dropping a malformed decoded frame: {exc}")
                self._refresh()
        finally:
            try:
                sdr.close()
            except Exception:
                pass
        if self._stop.is_set():
            return "stopped"
        self._set(connected=False, state=STATE_DISCONNECTED,
                  reason="The RTL-SDR stopped answering — check the USB connection.",
                  updated_at=_utcnow_iso())
        return "disconnected"
