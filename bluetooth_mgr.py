"""Bluetooth discovery and pairing for the DYMO MobileLabeler via BlueZ (D-Bus + bluetoothctl).

Discovery logic comes from ../APIS/dymolabeller/discover_printers.py (Classic + BLE).
"""
import asyncio
import re
import subprocess
import threading

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus

BLUEZ_SERVICE = "org.bluez"
OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

PRINTER_NAME_RE = re.compile(
    r"(dymo|label|printer|mobilelabeler|\bml\b|brother|zebra|niimbot|phomemo|epson|hp|canon)",
    re.IGNORECASE,
)
PRINTER_UUID_PREFIXES = ("00001101", "00001126", "00001118")
ADDR_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")

_bt_lock = threading.Lock()  # one Bluetooth discovery/pairing action at a time


class BluetoothError(RuntimeError):
    pass


def clean_name(name: str) -> str:
    return "".join(ch for ch in (name or "") if ch.isprintable()).strip()


def unwrap(variant):
    return variant.value if hasattr(variant, "value") else variant


def is_likely_printer(dev: dict) -> bool:
    name = dev.get("name") or ""
    if PRINTER_NAME_RE.search(name):
        return True
    dev_class = dev.get("class")
    if isinstance(dev_class, int):
        major = (dev_class >> 8) & 0x1F
        minor = (dev_class >> 2) & 0x3F
        if major == 6 and (minor & 0x20):
            return True
    uuids = [u.lower() for u in dev.get("uuids", [])]
    return any(u.startswith(PRINTER_UUID_PREFIXES) for u in uuids)


async def _call(bus, path, iface, member, signature=None, body=None):
    msg = Message(destination=BLUEZ_SERVICE, path=path, interface=iface, member=member,
                  signature=signature or "", body=body or [])
    reply = await bus.call(msg)
    if reply.message_type == MessageType.ERROR:
        raise BluetoothError(f"{reply.error_name}: {reply.body}")
    return reply.body


async def _list(scan_seconds: float) -> dict:
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        objects = (await _call(bus, "/", OBJECT_MANAGER_IFACE, "GetManagedObjects"))[0]
        adapters = [p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces]
        if not adapters:
            raise BluetoothError("No Bluetooth adapter found on this host.")
        adapter = adapters[0]
        powered = bool(unwrap(objects[adapter][ADAPTER_IFACE].get("Powered", False)))
        if not powered:
            raise BluetoothError("The Bluetooth adapter is powered off. Run 'bluetoothctl power on' first.")

        if scan_seconds > 0:
            started_here = False
            try:
                await _call(bus, adapter, ADAPTER_IFACE, "SetDiscoveryFilter",
                            "a{sv}", [{"Transport": Variant("s", "bredr")}])
            except BluetoothError:
                pass
            try:
                await _call(bus, adapter, ADAPTER_IFACE, "StartDiscovery")
                started_here = True
            except BluetoothError as exc:
                if "InProgress" not in str(exc):
                    raise
            try:
                await asyncio.sleep(scan_seconds)
            finally:
                if started_here:
                    try:
                        await _call(bus, adapter, ADAPTER_IFACE, "StopDiscovery")
                    except BluetoothError:
                        pass
                try:
                    await _call(bus, adapter, ADAPTER_IFACE, "SetDiscoveryFilter", "a{sv}", [{}])
                except BluetoothError:
                    pass
            objects = (await _call(bus, "/", OBJECT_MANAGER_IFACE, "GetManagedObjects"))[0]

        devices = []
        for path, ifaces in objects.items():
            props = ifaces.get(DEVICE_IFACE)
            if not props:
                continue
            address = unwrap(props.get("Address", ""))
            if not address:
                continue
            name = clean_name(unwrap(props.get("Name", "")) or unwrap(props.get("Alias", ""))) or "(unnamed)"
            rssi = unwrap(props.get("RSSI", None))
            dev = {
                "name": name,
                "address": address,
                "rssi": rssi if isinstance(rssi, int) else None,
                "paired": bool(unwrap(props.get("Paired", False))),
                "trusted": bool(unwrap(props.get("Trusted", False))),
                "connected": bool(unwrap(props.get("Connected", False))),
                "class": unwrap(props.get("Class", None)),
                "uuids": list(unwrap(props.get("UUIDs", []))),
            }
            dev["likely_printer"] = is_likely_printer(dev)
            if scan_seconds <= 0 and not dev["paired"]:
                continue  # without a scan only show devices BlueZ already knows as paired
            devices.append(dev)
        devices.sort(key=lambda d: (
            not d["likely_printer"],
            not d["paired"],
            d["name"] == "(unnamed)" or d["name"].replace("-", ":").upper() == d["address"].upper(),
            -(d["rssi"] if isinstance(d["rssi"], int) else -999),
            d["name"].lower(),
        ))
        return {"adapter": adapter, "devices": devices}
    finally:
        bus.disconnect()


def list_devices(scan_seconds: float = 0) -> dict:
    with _bt_lock:
        try:
            return asyncio.run(_list(scan_seconds))
        except BluetoothError:
            raise
        except Exception as exc:
            raise BluetoothError(f"Bluetooth (BlueZ) error: {exc}") from exc


def device_info(address: str) -> dict | None:
    for d in list_devices(0)["devices"]:
        if d["address"].upper() == address.upper():
            return d
    # not paired: look it up among known (cached) devices
    for d in _known_devices():
        if d["address"].upper() == address.upper():
            return d
    return None


def _known_devices() -> list[dict]:
    out = subprocess.run(["bluetoothctl", "devices"], capture_output=True, text=True, timeout=10)
    devs = []
    for line in out.stdout.splitlines():
        parts = line.split(" ", 2)
        if len(parts) >= 2 and parts[0] == "Device":
            devs.append({"address": parts[1], "name": clean_name(parts[2] if len(parts) > 2 else "")})
    return devs


def _info_flags(address: str) -> dict:
    out = subprocess.run(["bluetoothctl", "info", address], capture_output=True, text=True, timeout=10)
    flags = {"known": out.returncode == 0 and "Device" in out.stdout}
    for key in ("Paired", "Bonded", "Trusted", "Connected"):
        m = re.search(rf"^\s*{key}:\s*(\w+)", out.stdout, re.M)
        flags[key.lower()] = bool(m and m.group(1).lower() == "yes")
    m = re.search(r"^\s*Name:\s*(.+)$", out.stdout, re.M)
    flags["name"] = clean_name(m.group(1)) if m else ""
    return flags


def _pairable() -> bool:
    out = subprocess.run(["bluetoothctl", "show"], capture_output=True, text=True, timeout=10)
    m = re.search(r"^\s*Pairable:\s*(\w+)", out.stdout, re.M)
    return bool(m and m.group(1).lower() == "yes")


def pair_and_trust(address: str) -> dict:
    """Pair (if needed) and trust a device. Restores 'pairable off' if it had to turn it on."""
    if not ADDR_RE.match(address or ""):
        raise BluetoothError("Invalid Bluetooth address.")
    steps = []
    with _bt_lock:
        flags = _info_flags(address)
        if not flags["known"]:
            raise BluetoothError(f"{address} is not known to Bluetooth yet. Scan for it first.")
        if not flags["paired"]:
            was_pairable = _pairable()
            try:
                if not was_pairable:
                    subprocess.run(["bluetoothctl", "pairable", "on"], capture_output=True, text=True, timeout=10)
                res = subprocess.run(["bluetoothctl", "pair", address],
                                     stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
                steps.append((res.stdout + res.stderr).strip())
            finally:
                if not was_pairable:
                    subprocess.run(["bluetoothctl", "pairable", "off"], capture_output=True, text=True, timeout=10)
            flags = _info_flags(address)
            if not flags["paired"]:
                raise BluetoothError("Pairing failed: " + (" | ".join(s for s in steps if s) or "no reply")
                                     + ". Make sure the printer is awake and not connected to another device.")
        if not flags["trusted"]:
            subprocess.run(["bluetoothctl", "trust", address], capture_output=True, text=True, timeout=10)
            flags = _info_flags(address)
    return {"address": address.upper(), "name": flags["name"], "paired": flags["paired"],
            "trusted": flags["trusted"], "connected": flags["connected"]}


def unpair_device(address: str) -> None:
    """Remove (unpair) a Bluetooth device from BlueZ."""
    if not ADDR_RE.match(address or ""):
        raise BluetoothError("Invalid Bluetooth address.")
    with _bt_lock:
        res = subprocess.run(["bluetoothctl", "remove", address.upper()],
                             capture_output=True, text=True, timeout=15)
        flags = _info_flags(address.upper())
        if flags["paired"]:
            msg = (res.stdout + res.stderr).strip() or "could not remove device"
            raise BluetoothError(f"Unpair failed: {msg}")
