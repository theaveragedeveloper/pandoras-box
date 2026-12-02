"""Wi-Fi Remote ID drone tracking for the hub (bug-log item 42).

Drones broadcast Remote ID (ASTM F3411) over Wi-Fi as well as
Bluetooth: a Wi-Fi beacon (or probe response) carries the 25-byte
ASTM message in a vendor-specific information element (element
221, OUI FA:0B:BC, type 0x0D). A laptop with a monitor-mode Wi-Fi
adapter (Npcap + scapy) can hear them, and this module decodes
them in pure Python and plots them on the hub's map - the same
map, the same tracker, and the same ASTM decoder as the Bluetooth
half (remoteid.py), just a second transport.

Pipeline (the same public approach as District47 SkyWatch's
Wi-Fi Remote ID - scapy over Npcap on Windows - but written for
this hub, not copied): capture raw 802.11 management frames with
scapy, pick out Beacon / Probe Response frames, walk the tagged
parameters for the vendor IE (OUI FA:0B:BC, or the older Parrot
OUI 90:3A:E6), strip the OUI + type + counter, and decode the
25-byte ASTM F3411 message with remoteid.decode_message. The
frames are parsed from raw bytes, not from scapy's layer
dissection: scapy dissects the vendor IE as Dot11EltVendorSpecific
and elt.info is the full data starting with the OUI, so taking
elt.info[3:] as the message (as SkyWatch does) leaves the type
byte 0x0D and the counter in front and every message reads as
Basic ID with a garbage serial. Parsing raw bytes avoids that
entirely.

Physics that bound this module (do not try to work around them):
Wi-Fi Remote ID only hears drones that broadcast Remote ID over
Wi-Fi (DJI Mini 3/4 Pro, Mavic 3, Air 3 and others do; not every
drone does). A drone broadcasting only over Bluetooth Remote ID
will NOT be heard by this scanner - that is the BLE piece
(remoteid.py), already built. Monitor mode needs a compatible
adapter + Npcap on Windows; the laptop's built-in Wi-Fi cannot do
monitor mode (it is locked off in the Windows driver), so the
adapter is a USB monitor-mode adapter (Alfa AWUS036NHA is the
reference choice) and the hub never sets the mode or the channel
itself - the hub runs non-admin and WlanHelper needs admin, so
monitor mode + channel hopping are a separate admin setup step
(scripts/wifi-rid-setup.ps1) and the link captures passively on
whatever channel the adapter is on.

The DJI OUI 26:37:12 is NOT decoded here: it is DJI's
proprietary DroneID payload (a different layout from ASTM
F3411), not the ASTM message. A beacon carrying it is ignored,
never decoded as ASTM. Decoding DJI DroneID is a later piece,
not this one.

Dependencies: scapy - pip-installable, pure Python + Npcap (its
Windows capture backend). The module is import-safe without it:
scapy is imported lazily inside the link, so the module loads
and the hub still starts; the link reports no_library.
"""

import copy
import threading
import time
from datetime import datetime, timezone

from remoteid import (
    FIRST_POLL_WAIT,
    MESSAGE_SIZE,
    NO_SIGNAL_AFTER,
    RETRY_DELAY,
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_NO_DEVICE,
    STATE_NO_LIBRARY,
    STATE_NO_SIGNAL,
    STATE_STARTING,
    DroneTracker,
    decode_message,
)

# How long the endpoint waits for the link's first poll before
# serving the cached (possibly "starting") state.
FIRST_POLL_WAIT = FIRST_POLL_WAIT
# 802.11 frame-control byte 0: bits 2-3 are the type (0 =
# management), bits 4-7 the subtype (8 = Beacon, 5 = Probe
# Response). Only management Beacon / Probe Response frames carry
# the Remote ID vendor IE.
_FC_TYPE_MASK = 0x0C
_FC_TYPE_MANAGEMENT = 0x00
_FC_SUBTYPE_BEACON = 8
_FC_SUBTYPE_PROBE_RESP = 5
# 802.11 header (24 bytes) + beacon fixed fields (12 bytes:
# timestamp 8, interval 2, capabilities 2) = where the tagged
# parameters (information elements) start.
_TAGGED_PARAMS_OFFSET = 36
# 802.11 header address 2 (the transmitter MAC) is bytes 10-16.
_ADDR2_OFFSET = 10
_ADDR2_LENGTH = 6
# The Remote ID information element: element ID 221
# (vendor-specific).
_IE_VENDOR_SPECIFIC = 221
# ASTM International OUI for Open Drone ID (ASD-STAN), and the
# older Parrot OUI. The DJI OUI 26:37:12 is deliberately NOT here:
# it is DJI's proprietary DroneID payload, not ASTM.
_OUI_ASTM = bytes([0xFA, 0x0B, 0xBC])
_OUI_PARROT = bytes([0x90, 0x3A, 0xE6])
_OUIS = (_OUI_ASTM, _OUI_PARROT)
# OUI type byte for Open Drone ID.
_OUI_TYPE_ODID = 0x0D
# A Message Pack is a fixed 228-byte container.
MESSAGE_PACK_SIZE = 228


def _utcnow_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def wifi_frame_source(frame):
    """The transmitter MAC (802.11 header address 2) of a frame.

    Returns the lowercase colon-separated MAC, or None when the
    frame is too short to hold an address 2. Never raises.
    """
    try:
        if not isinstance(frame, (bytes, bytearray)):
            return None
        if len(frame) < _ADDR2_OFFSET + _ADDR2_LENGTH:
            return None
        return ":".join(f"{b:02x}" for b in frame[_ADDR2_OFFSET:_ADDR2_OFFSET + _ADDR2_LENGTH])
    except Exception:
        return None


def _is_beacon_or_probe_resp(frame):
    """True when the frame is a management Beacon or Probe
    Response - the only frame types that carry the Remote ID
    vendor IE."""
    if len(frame) < 1:
        return False
    fc0 = frame[0]
    if (fc0 & _FC_TYPE_MASK) != _FC_TYPE_MANAGEMENT:
        return False
    return ((fc0 >> 4) & 0xF) in (_FC_SUBTYPE_BEACON, _FC_SUBTYPE_PROBE_RESP)


def _strip_odid_framing(data):
    """The raw ASTM payload bytes in one vendor-IE data field.

    `data` is the element data after the ID and length: [OUI 3]
    [type 1] [counter 1] [25-byte message] (30 bytes), or a
    Message Pack in place of the message (233 bytes). Returns the
    payload bytes (25 for a single message, 228 for a pack), or
    None when the data is not an Open Drone ID element. The
    counter is stripped by remaining length, so a sender that
    omits it still decodes. Never raises.
    """
    if len(data) < 5:
        return None
    if data[0:3] not in _OUIS:
        return None
    if data[3] != _OUI_TYPE_ODID:
        return None
    rest = data[4:]
    # Strip the 1-byte message counter when it is present: the
    # payload is 25 bytes (a message) or 228 bytes (a pack), so
    # a rest of 26 or 229 means the counter is in front.
    if len(rest) in (MESSAGE_SIZE + 1, MESSAGE_PACK_SIZE + 1):
        rest = rest[1:]
    if len(rest) not in (MESSAGE_SIZE, MESSAGE_PACK_SIZE):
        return None
    return bytes(rest)


def extract_rid_payload(frame):
    """The raw ASTM Remote ID payload bytes in one raw 802.11
    frame (25 bytes for a single message, 228 for a Message
    Pack), or None when the frame carries no ASTM Remote ID
    element. This is the framing test seam: it pins that the
    OUI + type + counter are stripped and the 25-byte message
    is what the decoder sees. Never raises on bad input.
    """
    try:
        if not isinstance(frame, (bytes, bytearray)):
            return None
        frame = bytes(frame)
        if not _is_beacon_or_probe_resp(frame):
            return None
        if len(frame) <= _TAGGED_PARAMS_OFFSET:
            return None
        pos = _TAGGED_PARAMS_OFFSET
        while pos + 2 <= len(frame):
            elem_id = frame[pos]
            elem_len = frame[pos + 1]
            if pos + 2 + elem_len > len(frame):
                break
            if elem_id == _IE_VENDOR_SPECIFIC:
                payload = _strip_odid_framing(frame[pos + 2:pos + 2 + elem_len])
                if payload is not None:
                    return payload
            pos += 2 + elem_len
        return None
    except Exception:
        return None


def _decode_ie_payload(data):
    """Decode the ASTM message(s) in one vendor-IE data field.

    `data` is the element data after the ID and length: [OUI 3]
    [type 1] [counter 1] [25-byte message] (30 bytes), or a
    Message Pack in place of the message (233 bytes). The counter
    is stripped by remaining length, so a sender that omits it
    still decodes. Returns the list of decoded message dicts
    (possibly empty). Never raises.
    """
    rest = _strip_odid_framing(data)
    if rest is None:
        return []
    try:
        decoded = decode_message(rest)
    except Exception:
        return []
    if decoded is None:
        return []
    if decoded.get("type") == 0xF:
        return list(decoded.get("messages", []))
    return [decoded]


def decode_wifi_beacon(frame):
    """Decode the Remote ID messages in one raw 802.11 frame.

    `frame` is the raw frame bytes (as `bytes(pkt)` from scapy).
    Returns the list of decoded ASTM message dicts (empty when
    the frame is not a Beacon / Probe Response, carries no ASTM
    Remote ID element, or nothing decodable). The DJI OUI
    26:37:12 is ignored, never decoded as ASTM. Never raises on
    bad input.
    """
    try:
        if not isinstance(frame, (bytes, bytearray)):
            return []
        frame = bytes(frame)
        if not _is_beacon_or_probe_resp(frame):
            return []
        if len(frame) <= _TAGGED_PARAMS_OFFSET:
            return []
        out = []
        pos = _TAGGED_PARAMS_OFFSET
        while pos + 2 <= len(frame):
            elem_id = frame[pos]
            elem_len = frame[pos + 1]
            if pos + 2 + elem_len > len(frame):
                break
            if elem_id == _IE_VENDOR_SPECIFIC:
                out.extend(_decode_ie_payload(frame[pos + 2:pos + 2 + elem_len]))
            pos += 2 + elem_len
        return out
    except Exception:
        return []


def _have_scapy():
    """True when scapy is importable (checked without importing
    it, so the check is fast and has no side effects)."""
    try:
        import importlib.util
        return importlib.util.find_spec("scapy") is not None
    except Exception:
        return False


def _read_channel(interface):
    """The channel the adapter is on, best-effort (a WlanHelper
    query - reading needs no admin). Returns an int, or None when
    it cannot be read (no WlanHelper, no such interface, or any
    error). Never raises."""
    if not interface:
        return None
    try:
        import subprocess
        out = subprocess.run(
            ["WlanHelper.exe", interface, "channel"],
            capture_output=True, text=True, timeout=5)
        text = (out.stdout or "").strip()
        return int(text) if text.isdigit() else None
    except Exception:
        return None


class _ScapyCapture:
    """The real capture: scapy sniff() in a daemon thread (sniff
    is blocking, so it runs off the link's thread). The callback
    receives a scapy packet; the link converts it to raw bytes."""

    def __init__(self, interface, callback):
        self._iface = interface
        self._callback = callback
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run,
                                        name="wifirid-capture",
                                        daemon=True)
        self._thread.start()

    def _run(self):
        # scapy is imported lazily, here - importing it at module
        # load would slow every hub start by a second or two.
        from scapy.all import sniff
        sniff(iface=self._iface, prn=self._callback, store=False,
              stop_filter=lambda _p: self._stop.is_set())

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            # sniff only checks stop_filter when a packet arrives,
            # so a quiet channel may leave the thread behind;
            # it is a daemon, and the join is best-effort.
            self._thread.join(timeout=2.0)


def _default_capture_factory(interface, callback):
    """Create a _ScapyCapture (real library). Raises when scapy is
    missing - which the link reports as no_library before it gets
    here."""
    return _ScapyCapture(interface, callback)


class WiFiRIDLink:
    """One monitor-mode Wi-Fi adapter, captured passively in a
    background thread.

    scapy is sync-only and its sniff() blocks, so this link runs
    the capture in a daemon thread (like ADSBLink) and keeps a
    snapshot the endpoint serves. The endpoint never blocks on
    the radio: snapshot() waits at most a few seconds for the
    first attempt, then serves the cached state. The capture is
    passive - it listens for beacons and never transmits - and it
    never sets the adapter's mode or channel (the hub runs
    non-admin; WlanHelper needs admin, so monitor mode + channel
    hopping are a separate admin setup step). The link shares one
    DroneTracker with the BLE link (passed in, or its own when
    omitted), so a drone heard on both transports merges by
    serial into one record.

    `capture_factory` is the seam for tests: a callable taking
    the frame callback and returning a capture with the scapy
    API (start() / stop(), calling the callback with a packet or
    with raw bytes). `_force_no_library` is the seam for the
    no_library test.
    """

    def __init__(self, interface="", tracker=None, capture_factory=None,
                 log=None, _force_no_library=False):
        self._interface = interface or ""
        self._tracker = tracker if tracker is not None else DroneTracker()
        self._factory = capture_factory
        self._log = log or (lambda msg: None)
        self._force_no_library = _force_no_library
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._first_attempt = threading.Event()
        self._frames_total = 0
        self._frames_mgmt = 0
        self._frames_rid = 0
        self._last_frame_at = None
        self._connected_at = None
        self._channel = None
        self._last_channel_read_at = 0.0
        self._last_bad_frame_log_at = 0.0
        self._capture = None
        self._state = {
            "connected": False,
            "state": STATE_STARTING,
            "reason": "Wi-Fi Remote ID receiver starting - checking for scapy and an adapter.",
            "drones": [],
            "frames_seen": 0,
            "drones_tracked": 0,
            "last_frame_at": None,
            "updated_at": None,
        }
        self._thread = None

    def start(self):
        """Start the background thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run,
                                        name="wifirid-link", daemon=True)
        self._thread.start()

    def stop(self):
        """Stop the background thread (best-effort; it is a daemon)."""
        self._stop.set()
        if self._capture is not None:
            try:
                self._capture.stop()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def snapshot(self, wait=None):
        """The current receiver state (a copy), with the live drone
        list and a "wifi" detail block. If wait is given, block up
        to that many seconds for the first attempt to finish, so
        the endpoint serves a real answer on first load instead of
        "starting"."""
        self.start()
        if wait:
            self._first_attempt.wait(timeout=wait)
        with self._lock:
            state = copy.deepcopy(self._state)
            frames_total = self._frames_total
            frames_mgmt = self._frames_mgmt
            frames_rid = self._frames_rid
            channel = self._channel
        # The monitor flag is derived from the counters, so it is
        # exact the moment a frame arrives (no background timing):
        # None = no frames yet, True = management frames seen
        # (the adapter IS in monitor mode), False = frames seen
        # but none are management (it is NOT in monitor mode).
        if frames_total == 0:
            monitor = None
        else:
            monitor = frames_mgmt > 0
        state["drones"] = self._tracker.drones(time.time())
        state["drones_tracked"] = len(state["drones"])
        state["wifi"] = {
            "connected": state["connected"],
            "state": state["state"],
            "reason": state["reason"],
            "frames_total": frames_total,
            "frames_mgmt": frames_mgmt,
            "frames_rid": frames_rid,
            "channel": channel,
            "monitor": monitor,
        }
        if monitor is False and state["state"] == STATE_CONNECTED:
            # Connected but no management frames: the adapter is
            # capturing, but it is not in monitor mode - a setup
            # problem, not "no drone nearby" (that is no_signal).
            state["reason"] = (
                "The Wi-Fi adapter is capturing but no 802.11 "
                "management frames are arriving - it is probably "
                "not in monitor mode. Run the admin setup step "
                "(wifi-rid-setup.ps1) to put it in monitor mode.")
            state["wifi"]["reason"] = state["reason"]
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

    def _log_bad_frame(self, msg):
        """Log a bad frame/packet at most once a minute. The
        receiver pattern is "logs only on state change" - a
        corrupt stream must not flood hub.log with one line per
        bad frame, but the first failure still surfaces."""
        now = time.time()
        if now - self._last_bad_frame_log_at >= 60:
            self._last_bad_frame_log_at = now
            self._log(msg)

    def _refresh(self):
        """Recompute the snapshot's counts and the no_signal
        state from the tracker's live drones."""
        now = time.time()
        # Refresh the reported channel (the hopper changes it
        # every 2 s, so a connect-time read goes stale fast).
        # Throttled to once every 10 s so it does not spawn a
        # WlanHelper process on every refresh; a failed read
        # keeps the previous value.
        if now - self._last_channel_read_at >= 10:
            self._last_channel_read_at = now
            ch = _read_channel(self._interface)
            if ch is not None:
                self._channel = ch
        with self._lock:
            self._state["frames_seen"] = self._frames_rid
            self._state["last_frame_at"] = self._last_frame_at
            self._state["updated_at"] = _utcnow_iso()
            # The monitor flag is derived from the counters:
            # frames seen but none management means the adapter
            # is NOT in monitor mode - a setup problem, not "no
            # drone nearby", so the state must NOT flip to
            # no_signal (the snapshot reason stays the
            # monitor-mode reason instead).
            monitor_false = (self._frames_total > 0
                             and self._frames_mgmt == 0)
            if (self._state.get("state") == STATE_CONNECTED
                    and self._connected_at is not None
                    and now - self._connected_at > NO_SIGNAL_AFTER
                    and (self._last_frame_at is None
                         or now - self._last_frame_at > NO_SIGNAL_AFTER)
                    and not monitor_false):
                self._state["state"] = STATE_NO_SIGNAL
                self._state["reason"] = (
                    "Listening on Wi-Fi but no Remote ID drone "
                    "has been heard in the last minute - a drone "
                    "must be nearby and broadcasting Remote ID over "
                    "Wi-Fi to appear.")
            elif (self._state.get("state") == STATE_NO_SIGNAL
                    and self._last_frame_at is not None
                    and now - self._last_frame_at <= NO_SIGNAL_AFTER):
                self._state["state"] = STATE_CONNECTED
                self._state["reason"] = "Receiving Remote ID over Wi-Fi."

    def _on_frame(self, frame, now=None):
        """One 802.11 frame: pull out any Remote ID and fold it
        into the shared tracker. A bad frame never crashes the
        capture - it is logged and dropped."""
        try:
            if now is None:
                now = time.time()
            if not isinstance(frame, (bytes, bytearray)):
                return
            frame = bytes(frame)
            with self._lock:
                self._frames_total += 1
            if not _is_beacon_or_probe_resp(frame):
                return
            with self._lock:
                self._frames_mgmt += 1
            messages = decode_wifi_beacon(frame)
            if not messages:
                return
            address = wifi_frame_source(frame)
            if not address:
                return
            for msg in messages:
                self._tracker.update(msg, address, now, source="wifi")
            with self._lock:
                self._frames_rid += len(messages)
                self._last_frame_at = now
        except Exception as exc:  # noqa: BLE001 - a bad frame is not a crash
            self._log_bad_frame(f"wifi-rid frame failed: {exc}")

    def _on_packet(self, pkt):
        """The scapy callback: a packet in, raw bytes out. Accepts
        raw bytes too (the test seam feeds bytes directly)."""
        try:
            frame = pkt if isinstance(pkt, (bytes, bytearray)) else bytes(pkt)
        except Exception as exc:  # noqa: BLE001 - a bad packet is not a crash
            self._log_bad_frame(f"wifi-rid packet failed: {exc}")
            return
        self._on_frame(frame)

    def _run(self):
        try:
            self._loop_forever()
        except Exception as exc:  # noqa: BLE001 - a dead link thread must not kill the hub
            self._log(f"wifi-rid link thread failed: {exc}")
            self._fail(STATE_DISCONNECTED,
                       f"Wi-Fi Remote ID receiver stopped unexpectedly ({exc}).")

    def _loop_forever(self):
        while not self._stop.is_set():
            result = self._attempt()
            if result == "no_library" or self._stop.is_set():
                # no_library is terminal until the hub restarts
                # with the library installed; anything else retries
                # after a backoff (an adapter may be plugged in, or
                # the interface configured, meanwhile).
                return
            time.sleep(RETRY_DELAY)

    def _attempt(self):
        """One capture cycle. Returns "no_library" (terminal),
        "no_device", "disconnected", or "stopped"."""
        if self._force_no_library:
            self._fail(STATE_NO_LIBRARY,
                       "scapy is not installed "
                       "(pip install scapy) - the hub cannot capture "
                       "Wi-Fi Remote ID. Npcap is also required on "
                       "Windows (npcap.com).")
            return "no_library"
        if not self._interface:
            self._fail(STATE_NO_DEVICE,
                       "No Wi-Fi interface configured - set "
                       "wifi_rid_interface in the hub config to the "
                       "monitor-mode adapter (scapy get_if_list() "
                       "or Wireshark's interface list shows the "
                       "names). The laptop's built-in Wi-Fi cannot "
                       "do monitor mode on Windows.")
            return "no_device"
        if self._factory is None and not _have_scapy():
            self._fail(STATE_NO_LIBRARY,
                       "scapy is not installed "
                       "(pip install scapy) - the hub cannot capture "
                       "Wi-Fi Remote ID. Npcap is also required on "
                       "Windows (npcap.com).")
            return "no_library"
        try:
            if self._factory is not None:
                self._capture = self._factory(self._on_packet)
            else:
                self._capture = _default_capture_factory(
                    self._interface, self._on_packet)
            self._capture.start()
        except Exception as exc:  # noqa: BLE001 - a missing adapter is not a crash
            self._fail(STATE_NO_DEVICE,
                       "Could not open the Wi-Fi interface"
                       + (f" ({exc})" if str(exc) else "")
                       + " - check the adapter is plugged in and "
                       "the interface name is right.")
            return "no_device"
        self._connected_at = time.time()
        self._channel = _read_channel(self._interface)
        self._set(connected=True, state=STATE_CONNECTED,
                  reason="Receiving Remote ID over Wi-Fi.",
                  updated_at=_utcnow_iso())
        self._first_attempt.set()
        try:
            while not self._stop.is_set():
                time.sleep(0.5)
                self._refresh()
        finally:
            try:
                self._capture.stop()
            except Exception:
                pass
        if self._stop.is_set():
            return "stopped"
        self._set(connected=False, state=STATE_DISCONNECTED,
                  reason="The Wi-Fi capture stopped answering - "
                  "check the adapter and restart the hub.",
                  updated_at=_utcnow_iso())
        return "disconnected"
