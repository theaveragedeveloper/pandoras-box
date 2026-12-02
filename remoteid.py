"""Remote ID drone tracking for the hub (drone half of our own
drone + plane tracker, bug-log item 38).

Drones broadcast Remote ID (ASTM F3411): identity, GPS position,
altitude, velocity, and the operator's position, in the clear, as
Bluetooth Low Energy advertisements. A laptop with Bluetooth can
hear them for tens of metres, and this module decodes them in pure
Python and plots them on the hub's map.

Pipeline (the same public approach as District47 SkyWatch's
onboard Bluetooth Remote ID — bleak over WinRT on Windows — but
written for this hub, not copied): passively scan BLE
advertisements with bleak, pick out the Remote ID service data
(UUID 0xFFFA), strip the OpenDroneID framing (application code
0x0D + a counter byte) when present, and decode the 25-byte ASTM
F3411 message (Basic ID, Location/Vector, System, Operator ID,
Self-ID, Authentication, Message Pack) using the field layout from
the OpenDroneID reference library (opendroneid-core-c,
libopendroneid/opendroneid.h, Apache-2.0). A tracker holds the live
drones in memory (no database — tracks are transient) and drops
any drone unheard for 60 s. The endpoint never invents a drone:
with no library, no adapter, or no signal it says so, with a
human reason.

Physics that bound this module (do not try to work around them):
BLE Remote ID only hears drones that broadcast Remote ID over
Bluetooth (DJI Mini 3/4 Pro, Mavic 3, Air 3 and others do; not
every drone does). A drone that broadcasts only over Wi-Fi Remote
ID will NOT be heard by this scanner — that is the Wi-Fi piece,
later. BLE range is short (tens of metres, more with long-range)
— this is a nearby-drone sensor, not a wide-area one. The laptop's
Bluetooth is also used by the MeshCore L1 Pro (BLE): the scanner
is passive — it listens, it never connects — so it coexists with
the MeshCore link and never interferes with it.

Dependencies: bleak — pip-installable, no compiler, no
non-Python binary (its Windows backend is WinRT). The module is
import-safe without it: the link reports no_library and the hub
still starts.
"""

import asyncio
import copy
import struct
import threading
import time
from datetime import datetime, timezone

try:
    from bleak import BleakScanner as _BleakScanner
    _HAVE_BLEAK = True
except Exception:  # noqa: BLE001, F401 - any load failure (not just a missing module) means no_library; the hub must still start
    _BleakScanner = None
    _HAVE_BLEAK = False

# How long the endpoint waits for the link's first poll before
# serving the cached (possibly "starting") state.
FIRST_POLL_WAIT = 3.0
# A Remote ID message is always 25 bytes (ASTM F3411).
MESSAGE_SIZE = 25
# A Message Pack is a fixed 228-byte container: 3 header bytes
# plus 9 x 25-byte message slots, null-filled past the used ones.
MESSAGE_PACK_SIZE = 228
# A pack holds at most 9 messages.
MAX_PACK_MESSAGES = 9
# How long a drone stays on the map after its last sighting.
STALE_AFTER = 60.0
# How long the receiver may run with no Remote ID heard before it
# reports no_signal (Bluetooth works, but no drone is nearby).
NO_SIGNAL_AFTER = 60.0
# Cap on tracked drones (a nearby sensor sees a handful, not
# hundreds; the cap is a safety valve, not a target).
MAX_DRONES = 50
# How long the link waits before retrying a missing adapter
# (Bluetooth may be switched on, or an adapter plugged in,
# meanwhile).
RETRY_DELAY = 10.0

# States the snapshot's "state" field can hold. "connected" is True
# while the scanner is running (states connected and no_signal);
# the other states mean the receiver is not running.
STATE_STARTING = "starting"
STATE_CONNECTED = "connected"
STATE_NO_LIBRARY = "no_library"
STATE_NO_DEVICE = "no_device"
STATE_NO_SIGNAL = "no_signal"
STATE_DISCONNECTED = "disconnected"

# ASTM F3411 message types (high nibble of byte 0).
MSG_TYPE_BASIC_ID = 0x0
MSG_TYPE_LOCATION = 0x1
MSG_TYPE_AUTH = 0x2
MSG_TYPE_SELF_ID = 0x3
MSG_TYPE_SYSTEM = 0x4
MSG_TYPE_OPERATOR_ID = 0x5
MSG_TYPE_PACK = 0xF
_MSG_TYPE_NAMES = {
    MSG_TYPE_BASIC_ID: "basic_id",
    MSG_TYPE_LOCATION: "location",
    MSG_TYPE_AUTH: "auth",
    MSG_TYPE_SELF_ID: "self_id",
    MSG_TYPE_SYSTEM: "system",
    MSG_TYPE_OPERATOR_ID: "operator_id",
    MSG_TYPE_PACK: "message_pack",
}
# Location status values (bits 4-7 of byte 1).
STATUS_UNDECLARED = 0
STATUS_GROUND = 1
STATUS_AIRBORNE = 2
STATUS_EMERGENCY = 3
STATUS_REMOTE_ID_SYSTEM_FAILURE = 4
_STATUS_NAMES = {
    STATUS_UNDECLARED: "undeclared",
    STATUS_GROUND: "ground",
    STATUS_AIRBORNE: "airborne",
    STATUS_EMERGENCY: "emergency",
    STATUS_REMOTE_ID_SYSTEM_FAILURE: "remote_id_system_failure",
}
# BLE: Remote ID rides as service data on UUID 0xFFFA, with the
# OpenDroneID application code 0x0D ahead of the message.
REMOTE_ID_SERVICE_UUID = "0000fffa-0000-1000-8000-00805f9a34fb"
_REMOTE_ID_SERVICE_UUID_NORM = "0000fffa00001000800000805f9a34fb"
_OPENDRONEID_APP_CODE = 0x0D
# Protocol version in the low nibble of byte 0 (F3411-22).
PROTOCOL_VERSION = 2
# Nominal invalid values (ASTM F3411 / OpenDroneID): a speed of
# 255 m/s, a vertical speed of 63 m/s, an altitude of -1000 m, a
# latitude/longitude of 0/0, and a timestamp of 0xFFFF all mean
# "no value" — they decode to None, never to a plotted point.
_INV_SPEED_H = 255
_INV_SPEED_V = 63
_INV_ALTITUDE = -1000


def _utcnow_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _decode_altitude(raw):
    """An encoded altitude (uint16, 0.5 m steps, -1000 m offset).

    Raw 0 decodes to -1000 m, the "no value" marker: None, never
    a drone at -1000 m.
    """
    if raw == 0:
        return None
    return raw * 0.5 + _INV_ALTITUDE


def _decode_text(raw):
    """A fixed-width ASCII field, null-padded: None when empty."""
    try:
        text = bytes(raw).decode("ascii", errors="replace")
    except Exception:
        return None
    text = text.split("\x00")[0].strip()
    return text or None


def _decode_basic_id(data, version):
    return {
        "type": MSG_TYPE_BASIC_ID,
        "message_type": "basic_id",
        "protocol_version": version,
        "id_type": (data[1] >> 4) & 0xF,
        "ua_type": data[1] & 0xF,
        "uas_id": _decode_text(data[2:22]),
    }


def _decode_location(data, version):
    status = (data[1] >> 4) & 0xF
    speed_mult = data[1] & 0x1
    ew_direction = (data[1] >> 1) & 0x1
    height_type = (data[1] >> 2) & 0x1
    # Direction is the byte plus 180 when the east/west flag is
    # set; over 359 is not a heading, it is "no value".
    direction = data[2] + (180 if ew_direction else 0)
    if direction > 359:
        direction = None
    # Horizontal speed: raw 0xFF is the invalid marker (the 255
    # m/s nominal). Otherwise the byte times the step — 0.25 m/s,
    # or 0.75 m/s when the multiplier flag is set (over 63.75).
    if data[3] == 0xFF:
        speed_horizontal = None
    else:
        speed_horizontal = data[3] * (0.75 if speed_mult else 0.25)
    # Vertical speed: a signed byte in 0.5 m/s steps; outside
    # +-62 m/s is the invalid marker (the 63 m/s nominal).
    speed_vertical_raw = data[4] if data[4] < 128 else data[4] - 256
    speed_vertical = speed_vertical_raw * 0.5
    if speed_vertical < -62 or speed_vertical > 62:
        speed_vertical = None
    # Position: signed 32-bit little-endian, 1e-7 degrees. Both
    # zero means "unknown" (a drone cannot be at 0,0 — Null
    # Island is ocean); a single zero is a real coordinate (the
    # equator, or the prime meridian). Out-of-range values are a
    # corrupt message, not a position.
    lat_raw = struct.unpack_from("<i", data, 5)[0]
    lon_raw = struct.unpack_from("<i", data, 9)[0]
    if lat_raw == 0 and lon_raw == 0:
        latitude = None
        longitude = None
    else:
        latitude = lat_raw / 1e7
        longitude = lon_raw / 1e7
        if not (-90 <= latitude <= 90):
            latitude = None
        if not (-180 <= longitude <= 180):
            longitude = None
    ts_raw = struct.unpack_from("<H", data, 21)[0]
    return {
        "type": MSG_TYPE_LOCATION,
        "message_type": "location",
        "protocol_version": version,
        "status": status,
        "status_name": _STATUS_NAMES.get(status, "unknown"),
        "direction": direction,
        "speed_horizontal": speed_horizontal,
        "speed_vertical": speed_vertical,
        "latitude": latitude,
        "longitude": longitude,
        "altitude_baro": _decode_altitude(
            struct.unpack_from("<H", data, 13)[0]),
        "altitude_geo": _decode_altitude(
            struct.unpack_from("<H", data, 15)[0]),
        "height": _decode_altitude(
            struct.unpack_from("<H", data, 17)[0]),
        "height_type": height_type,
        "horiz_accuracy": data[19] & 0xF,
        "vert_accuracy": (data[19] >> 4) & 0xF,
        "speed_accuracy": data[20] & 0xF,
        "baro_accuracy": (data[20] >> 4) & 0xF,
        "timestamp": None if ts_raw == 0xFFFF else ts_raw * 0.1,
        "ts_accuracy": data[23] & 0xF,
    }


def _decode_auth(data, version):
    return {
        "type": MSG_TYPE_AUTH,
        "message_type": "auth",
        "protocol_version": version,
        "auth_type": data[1] & 0xF,
        "data_page": (data[1] >> 4) & 0xF,
        "last_page_index": data[2],
        "length": data[3],
        "timestamp": struct.unpack_from("<I", data, 4)[0],
        "auth_data": bytes(data[8:25]).hex(),
    }


def _decode_self_id(data, version):
    return {
        "type": MSG_TYPE_SELF_ID,
        "message_type": "self_id",
        "protocol_version": version,
        "desc_type": data[1],
        "desc": _decode_text(data[2:25]),
    }


def _decode_system(data, version):
    # Operator position: signed 32-bit little-endian, 1e-7
    # degrees; both zero means "unknown", like a drone position.
    op_lat_raw = struct.unpack_from("<i", data, 2)[0]
    op_lon_raw = struct.unpack_from("<i", data, 6)[0]
    if op_lat_raw == 0 and op_lon_raw == 0:
        operator_latitude = None
        operator_longitude = None
    else:
        operator_latitude = op_lat_raw / 1e7
        operator_longitude = op_lon_raw / 1e7
        if not (-90 <= operator_latitude <= 90):
            operator_latitude = None
        if not (-180 <= operator_longitude <= 180):
            operator_longitude = None
    return {
        "type": MSG_TYPE_SYSTEM,
        "message_type": "system",
        "protocol_version": version,
        "operator_location_type": data[1] & 0x3,
        "classification_type": (data[1] >> 2) & 0x7,
        "operator_latitude": operator_latitude,
        "operator_longitude": operator_longitude,
        "area_count": struct.unpack_from("<H", data, 10)[0],
        "area_radius": data[12],
        "area_ceiling": _decode_altitude(
            struct.unpack_from("<H", data, 13)[0]),
        "area_floor": _decode_altitude(
            struct.unpack_from("<H", data, 15)[0]),
        "category_eu": (data[17] >> 4) & 0xF,
        "class_eu": data[17] & 0xF,
        "operator_altitude_geo": _decode_altitude(
            struct.unpack_from("<H", data, 18)[0]),
        # Seconds since 2019-01-01 00:00:00 UTC (ASTM F3411).
        "timestamp": struct.unpack_from("<I", data, 20)[0],
    }


def _decode_operator_id(data, version):
    return {
        "type": MSG_TYPE_OPERATOR_ID,
        "message_type": "operator_id",
        "protocol_version": version,
        "operator_id_type": data[1],
        "operator_id": _decode_text(data[2:22]),
    }


def _decode_pack(data, version):
    single_size = data[1]
    pack_size = data[2]
    if single_size != MESSAGE_SIZE:
        return None
    if pack_size < 1 or pack_size > MAX_PACK_MESSAGES:
        return None
    # The pack must actually contain the messages it claims.
    if len(data) < 3 + pack_size * MESSAGE_SIZE:
        return None
    messages = []
    for i in range(pack_size):
        child = data[3 + i * MESSAGE_SIZE: 3 + (i + 1) * MESSAGE_SIZE]
        decoded = decode_message(child)
        if decoded is None:
            continue
        if decoded.get("type") == MSG_TYPE_PACK:
            continue
        messages.append(decoded)
    return {
        "type": MSG_TYPE_PACK,
        "message_type": "message_pack",
        "protocol_version": version,
        "single_message_size": single_size,
        "msg_pack_size": pack_size,
        "messages": messages,
    }


def decode_message(data):
    """Decode one ASTM F3411 Remote ID message.

    `data` is one 25-byte message, or a Message Pack (3 header
    bytes plus up to 9 x 25-byte messages). Returns the decoded
    dict, or None when the message is not a valid Remote ID frame
    (wrong length, unknown type, or a malformed pack). A pack
    decodes to a dict whose "messages" list holds the decoded
    children; a bad child is skipped, never fatal to the pack.
    """
    if not isinstance(data, (bytes, bytearray)):
        return None
    data = bytes(data)
    if len(data) < 1:
        return None
    msg_type = data[0] >> 4
    version = data[0] & 0xF
    if msg_type == MSG_TYPE_PACK:
        if len(data) < 3 + MESSAGE_SIZE or len(data) > MESSAGE_PACK_SIZE:
            return None
        return _decode_pack(data, version)
    if len(data) != MESSAGE_SIZE:
        return None
    if msg_type == MSG_TYPE_BASIC_ID:
        return _decode_basic_id(data, version)
    if msg_type == MSG_TYPE_LOCATION:
        return _decode_location(data, version)
    if msg_type == MSG_TYPE_AUTH:
        return _decode_auth(data, version)
    if msg_type == MSG_TYPE_SELF_ID:
        return _decode_self_id(data, version)
    if msg_type == MSG_TYPE_SYSTEM:
        return _decode_system(data, version)
    if msg_type == MSG_TYPE_OPERATOR_ID:
        return _decode_operator_id(data, version)
    return None


def _find_remote_id_payload(service_data):
    """The Remote ID service-data payload from a BLE advertisement.

    bleak keys service data by UUID string ("0000fffa-0000-1000-
    8000-00805f9a34fb" for 0xFFFA); the short form "fffa" is
    accepted too. Anything on another UUID is not Remote ID.
    """
    if not isinstance(service_data, dict):
        return None
    for key, value in service_data.items():
        norm = str(key).lower().replace("-", "")
        if norm in (_REMOTE_ID_SERVICE_UUID_NORM, "fffa"):
            return bytes(value)
    return None


def _decode_payload(payload):
    """Decode the ASTM message(s) inside one BLE service-data payload.

    The OpenDroneID framing is [0x0D][counter][message...]: the
    application code and the counter are stripped, then what
    follows is one 25-byte message, a Message Pack, or (defensively)
    several back-to-back 25-byte messages. A bare 25-byte message
    or pack (no 0x0D prefix) decodes too. Returns the list of
    decoded message dicts, possibly empty.
    """
    if not isinstance(payload, (bytes, bytearray)):
        return []
    data = bytes(payload)
    if len(data) < 2:
        return []
    if data[0] == _OPENDRONEID_APP_CODE and len(data) >= 3:
        rest = data[2:]
        if (len(rest) == MESSAGE_SIZE
                or len(rest) == MESSAGE_PACK_SIZE
                or len(rest) % MESSAGE_SIZE == 0):
            data = rest
    if len(data) == MESSAGE_SIZE:
        decoded = decode_message(data)
        return [decoded] if decoded is not None else []
    if len(data) >= 3 + MESSAGE_SIZE and (data[0] >> 4) == MSG_TYPE_PACK:
        decoded = decode_message(data)
        if decoded is not None:
            return list(decoded.get("messages", []))
        return []
    if len(data) > MESSAGE_SIZE and len(data) % MESSAGE_SIZE == 0:
        out = []
        for i in range(0, len(data), MESSAGE_SIZE):
            decoded = decode_message(data[i:i + MESSAGE_SIZE])
            if decoded is None:
                continue
            if decoded.get("type") == MSG_TYPE_PACK:
                out.extend(decoded.get("messages", []))
            else:
                out.append(decoded)
        return out
    return []


def decode_ble_advertisement(service_data):
    """Decode the Remote ID messages in one BLE advertisement.

    `service_data` is the advertisement's service-data dict, as
    bleak reports it (UUID string -> bytes). Returns the list of
    decoded message dicts (empty when the advertisement carries no
    Remote ID, or nothing decodable). Never raises on bad input.
    """
    try:
        payload = _find_remote_id_payload(service_data)
    except Exception:
        return []
    if payload is None:
        return []
    return _decode_payload(payload)


# Fields the merge-by-serial takes from the fresher record when
# a drone heard on two transports merges into one (Task 3). The
# identity fields (id, source, first_seen, last_seen) are handled
# separately by the merge itself.
_TRACKER_MERGE_FIELDS = (
    "uas_id", "ua_type", "lat", "lon", "altitude_m",
    "altitude_baro_m", "height_m", "speed_ms", "heading_deg",
    "vertical_speed_ms", "status", "status_name", "operator_lat",
    "operator_lon", "operator_id",
)


class DroneTracker:
    """Live drones, in memory (tracks are transient: no database).

    Drones are keyed by (source, address) — the BLE address that
    advertised them, or the Wi-Fi transmitter MAC that beaconed
    them — the one identifier that is always present, even before
    the first Basic ID arrives (a Location can precede it). The
    UAS serial from the Basic ID is a field on the record, not the
    key, so a drone keeps its identity when the serial lands.
    `source` is "ble" (Bluetooth, the default) or "wifi". A drone
    heard on both transports — DJI drones broadcast Remote ID on
    both — merges into one record when the same serial lands on
    both: the survivor keeps the earlier id, gains source
    "ble+wifi", and takes the fresher field values, so the map
    shows one drone, not two diamonds for the same aircraft. The
    merge is stable: once two addresses merge, the merged-away
    address is remembered as an alias for the survivor, so later
    Locations from that address keep folding into the survivor
    instead of spawning a fresh, unmerged record (without the
    alias the count would flap between one and two diamonds as
    Basic IDs and Locations alternate). Aliases are dropped when
    the survivor goes stale. `update()` takes a decoded message
    dict (from decode_message, or a child of a Message Pack), an
    address, and a timestamp (seconds). `drones(now)` returns the
    live list, staleness-pruned. The tracker never invents a
    drone — an empty tracker returns an empty list, and a position
    appears only once a Location has actually been heard. Drones
    and aircraft are separate trackers (different IDs, different
    sources) — nothing here merges them.
    """

    def __init__(self, stale_after=STALE_AFTER):
        self._stale_after = float(stale_after)
        self._drones = {}
        # (source, address) -> surviving key, for addresses that
        # merged away into another record (same serial, other
        # transport). A later message from a merged-away address
        # folds into the survivor instead of spawning a fresh
        # record.
        self._aliases = {}
        self._lock = threading.Lock()

    def update(self, decoded, address, timestamp, source="ble"):
        """Fold one decoded message into the live drones."""
        if not decoded or not isinstance(decoded, dict):
            return
        if not address or not isinstance(address, str):
            return
        if source not in ("ble", "wifi"):
            source = "ble"
        msg_type = decoded.get("type")
        if msg_type == MSG_TYPE_PACK:
            for child in decoded.get("messages", []) or []:
                self.update(child, address, timestamp, source=source)
            return
        with self._lock:
            rec_key = (source, address)
            # A merged-away address folds into its survivor. If
            # the survivor is gone (pruned while no one was
            # reading), drop the alias and start fresh.
            if rec_key in self._aliases:
                aliased = self._aliases[rec_key]
                if aliased in self._drones:
                    rec_key = aliased
                else:
                    del self._aliases[rec_key]
            rec = self._drones.setdefault(
                rec_key, {"id": address, "source": source,
                          "uas_id": None,
                          "ua_type": None, "lat": None, "lon": None,
                          "altitude_m": None, "altitude_baro_m": None,
                          "height_m": None, "speed_ms": None,
                          "heading_deg": None,
                          "vertical_speed_ms": None, "status": None,
                          "status_name": None, "operator_lat": None,
                          "operator_lon": None, "operator_id": None,
                          "first_seen": timestamp,
                          "last_seen": timestamp})
            if len(self._drones) > MAX_DRONES:
                # Safety valve: drop the stalest drone first.
                oldest = min(self._drones,
                             key=lambda k: self._drones[k]["last_seen"])
                del self._drones[oldest]
            rec["last_seen"] = timestamp
            if msg_type == MSG_TYPE_BASIC_ID:
                if decoded.get("uas_id"):
                    rec["uas_id"] = decoded["uas_id"]
                if decoded.get("ua_type") is not None:
                    rec["ua_type"] = decoded["ua_type"]
            elif msg_type == MSG_TYPE_LOCATION:
                if decoded.get("latitude") is not None:
                    rec["lat"] = round(float(decoded["latitude"]), 5)
                if decoded.get("longitude") is not None:
                    rec["lon"] = round(float(decoded["longitude"]), 5)
                if decoded.get("altitude_geo") is not None:
                    rec["altitude_m"] = decoded["altitude_geo"]
                if decoded.get("altitude_baro") is not None:
                    rec["altitude_baro_m"] = decoded["altitude_baro"]
                if decoded.get("height") is not None:
                    rec["height_m"] = decoded["height"]
                if decoded.get("speed_horizontal") is not None:
                    rec["speed_ms"] = decoded["speed_horizontal"]
                if decoded.get("direction") is not None:
                    rec["heading_deg"] = decoded["direction"]
                if decoded.get("speed_vertical") is not None:
                    rec["vertical_speed_ms"] = decoded["speed_vertical"]
                if decoded.get("status") is not None:
                    rec["status"] = decoded["status"]
                    rec["status_name"] = decoded.get("status_name")
            elif msg_type == MSG_TYPE_SYSTEM:
                if decoded.get("operator_latitude") is not None:
                    rec["operator_lat"] = round(
                        float(decoded["operator_latitude"]), 5)
                if decoded.get("operator_longitude") is not None:
                    rec["operator_lon"] = round(
                        float(decoded["operator_longitude"]), 5)
            elif msg_type == MSG_TYPE_OPERATOR_ID:
                if decoded.get("operator_id"):
                    rec["operator_id"] = decoded["operator_id"]
            # Auth and Self-ID carry no tracker fields (the
            # description is not shown on the map).
            if msg_type == MSG_TYPE_BASIC_ID and rec.get("uas_id"):
                # The same serial on a second transport means the
                # same drone heard twice (BLE + Wi-Fi): merge the
                # two records into one. The survivor keeps the
                # earlier id (first_seen), gains source
                # "ble+wifi", and takes the fresher field values
                # (the record just updated is the freshest, so its
                # set fields win). A record with no serial never
                # merges — without the serial the two sightings
                # cannot be proven to be the same drone.
                for other_key in list(self._drones):
                    if other_key == rec_key:
                        continue
                    other = self._drones[other_key]
                    if other.get("uas_id") != rec["uas_id"]:
                        continue
                    if rec["first_seen"] <= other["first_seen"]:
                        survivor, survivor_key, gone_key = rec, rec_key, other_key
                    else:
                        survivor, survivor_key, gone_key = other, other_key, rec_key
                    fresher = rec if rec["last_seen"] >= other["last_seen"] else other
                    for field in _TRACKER_MERGE_FIELDS:
                        if fresher.get(field) is not None:
                            survivor[field] = fresher[field]
                    survivor["last_seen"] = max(rec["last_seen"],
                                                other["last_seen"])
                    survivor["source"] = "ble+wifi"
                    del self._drones[gone_key]
                    # The merged-away address now folds into the
                    # survivor (and anything already aliased to
                    # it is re-pointed, so chains cannot dangle).
                    for alias_key, target in list(self._aliases.items()):
                        if target == gone_key:
                            self._aliases[alias_key] = survivor_key
                    self._aliases[gone_key] = survivor_key
                    break

    def drones(self, now):
        """Live drones, staleness-pruned, sorted by serial / id."""
        out = []
        with self._lock:
            for key in list(self._drones):
                rec = self._drones[key]
                if now - rec["last_seen"] > self._stale_after:
                    del self._drones[key]
                    # A pruned survivor takes its aliases with
                    # it: a later message from a merged-away
                    # address starts a fresh record, it does not
                    # resurrect the stale one.
                    for alias_key, target in list(self._aliases.items()):
                        if target == key or alias_key == key:
                            del self._aliases[alias_key]
                    continue
                out.append({
                    "id": rec["id"],
                    "source": rec["source"],
                    "uas_id": rec["uas_id"],
                    "ua_type": rec["ua_type"],
                    "lat": rec["lat"],
                    "lon": rec["lon"],
                    "altitude_m": rec["altitude_m"],
                    "altitude_baro_m": rec["altitude_baro_m"],
                    "height_m": rec["height_m"],
                    "speed_ms": rec["speed_ms"],
                    "heading_deg": rec["heading_deg"],
                    "vertical_speed_ms": rec["vertical_speed_ms"],
                    "status": rec["status"],
                    "status_name": rec["status_name"],
                    "operator_lat": rec["operator_lat"],
                    "operator_lon": rec["operator_lon"],
                    "operator_id": rec["operator_id"],
                    "last_seen": rec["last_seen"],
                    "age_s": round(now - rec["last_seen"], 1),
                })
        out.sort(key=lambda d: (d.get("uas_id") or d["id"]))
        return out


def _default_scanner_factory(callback):
    """Create a BleakScanner (real library). Raises when bleak is
    missing — which the link reports as no_library before it gets
    here."""
    return _BleakScanner(detection_callback=callback)


class RemoteIDLink:
    """One Bluetooth adapter, scanned passively in a background thread.

    bleak is asyncio-based; the hub is a sync threaded HTTP server,
    so this link runs its own asyncio event loop in a daemon thread
    (like MeshCoreLink) and keeps a snapshot the endpoint serves.
    The endpoint never blocks on the radio: snapshot() waits at
    most a few seconds for the first attempt, then serves the
    cached state. The scan is passive — it listens for
    advertisements and never connects — so it coexists with the
    MeshCore L1 Pro's BLE link and never interferes with it.

    `scanner_factory` is the seam for tests: a callable taking the
    detection callback and returning a scanner with the bleak API
    (async start() / stop(), calling the callback with
    (device, advertisement_data)). `_force_no_library` is the seam
    for the no_library test. `tracker` is the shared DroneTracker
    (the hub passes one tracker to both the BLE and the Wi-Fi
    links, so a drone heard on both transports merges by serial
    into one record); when omitted the link creates its own.
    """

    def __init__(self, scanner_factory=None, log=None,
                 tracker=None, _force_no_library=False):
        self._factory = scanner_factory
        self._log = log or (lambda msg: None)
        self._tracker = tracker if tracker is not None else DroneTracker()
        self._force_no_library = _force_no_library
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._first_attempt = threading.Event()
        self._frames_seen = 0
        self._last_frame_at = None
        self._connected_at = None
        self._state = {
            "connected": False,
            "state": STATE_STARTING,
            "reason": "Remote ID receiver starting — checking for Bluetooth.",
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
                                        name="remoteid-link", daemon=True)
        self._thread.start()

    def stop(self):
        """Stop the background thread (best-effort; it is a daemon)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def snapshot(self, wait=None):
        """The current receiver state (a copy), with the live drone
        list. If wait is given, block up to that many seconds for
        the first attempt to finish, so the endpoint serves a real
        answer on first load instead of "starting"."""
        self.start()
        if wait:
            self._first_attempt.wait(timeout=wait)
        with self._lock:
            state = copy.deepcopy(self._state)
        state["drones"] = self._tracker.drones(time.time())
        state["drones_tracked"] = len(state["drones"])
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
        state from the tracker's live drones."""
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
                    "Bluetooth is listening but no Remote ID drone "
                    "has been heard in the last minute — a drone "
                    "must be nearby and broadcasting Remote ID over "
                    "Bluetooth to appear.")
            elif (self._state.get("state") == STATE_NO_SIGNAL
                    and self._last_frame_at is not None
                    and now - self._last_frame_at <= NO_SIGNAL_AFTER):
                self._state["state"] = STATE_CONNECTED
                self._state["reason"] = "Receiving Remote ID over Bluetooth."

    def _on_advertisement(self, device, advertisement_data):
        """One BLE advertisement: pull out any Remote ID and fold
        it into the tracker. A bad advertisement never crashes the
        scanner — it is logged and dropped."""
        try:
            address = getattr(device, "address", None)
            if not address:
                return
            service_data = getattr(advertisement_data, "service_data", None)
            messages = decode_ble_advertisement(service_data or {})
            if not messages:
                return
            now = time.time()
            for msg in messages:
                self._tracker.update(msg, str(address), now)
            self._frames_seen += len(messages)
            self._last_frame_at = now
        except Exception as exc:  # noqa: BLE001 - a bad advertisement is not a crash
            self._log(f"remote-id advertisement failed: {exc}")

    def _run(self):
        try:
            loop = asyncio.new_event_loop()
            try:
                asyncio.set_event_loop(loop)
                loop.run_until_complete(self._loop_forever())
            finally:
                loop.close()
        except Exception as exc:  # noqa: BLE001 - a dead link thread must not kill the hub
            self._log(f"remote-id link thread failed: {exc}")
            self._fail(STATE_DISCONNECTED,
                       f"Remote ID receiver stopped unexpectedly ({exc}).")

    async def _loop_forever(self):
        while not self._stop.is_set():
            result = await self._attempt()
            if result == "no_library" or self._stop.is_set():
                # no_library is terminal until the hub restarts
                # with the library installed; anything else retries
                # after a backoff (Bluetooth may be switched on, or
                # an adapter plugged in, meanwhile).
                return
            await asyncio.sleep(RETRY_DELAY)

    async def _attempt(self):
        """One scan cycle. Returns "no_library" (terminal),
        "no_device", "disconnected", or "stopped"."""
        if self._force_no_library:
            self._fail(STATE_NO_LIBRARY,
                       "bleak is not installed "
                       "(pip install bleak) — the hub cannot scan "
                       "for Bluetooth Remote ID.")
            return "no_library"
        if self._factory is None and not _HAVE_BLEAK:
            self._fail(STATE_NO_LIBRARY,
                       "bleak is not installed "
                       "(pip install bleak) — the hub cannot scan "
                       "for Bluetooth Remote ID.")
            return "no_library"
        try:
            if self._factory is not None:
                scanner = self._factory(self._on_advertisement)
            else:
                scanner = _default_scanner_factory(self._on_advertisement)
            await scanner.start()
        except Exception as exc:  # noqa: BLE001 - a missing adapter is not a crash
            self._fail(STATE_NO_DEVICE,
                       "No Bluetooth adapter found"
                       + (f" ({exc})" if str(exc) else "")
                       + " — turn Bluetooth on, or plug in a "
                       "Bluetooth adapter.")
            return "no_device"
        self._connected_at = time.time()
        self._set(connected=True, state=STATE_CONNECTED,
                  reason="Receiving Remote ID over Bluetooth.",
                  updated_at=_utcnow_iso())
        self._first_attempt.set()
        try:
            while not self._stop.is_set():
                await asyncio.sleep(0.5)
                self._refresh()
        finally:
            try:
                await scanner.stop()
            except Exception:
                pass
        if self._stop.is_set():
            return "stopped"
        self._set(connected=False, state=STATE_DISCONNECTED,
                  reason="The Bluetooth scanner stopped answering — "
                  "check Bluetooth and restart the hub.",
                  updated_at=_utcnow_iso())
        return "disconnected"
