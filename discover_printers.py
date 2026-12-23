#!/usr/bin/env python3
"""Discover Bluetooth printers (Classic + BLE) via BlueZ and pick one interactively."""

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

BLUEZ_SERVICE = "org.bluez"
OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"

PRINTER_NAME_RE = re.compile(
    r"(dymo|label|printer|mobilelabeler|\bml\b|brother|zebra|niimbot|phomemo|epson|hp|canon)",
    re.IGNORECASE,
)
# Bluetooth UUIDs commonly exposed by printers:
# 1101 = Serial Port Profile (SPP), 1126 = HCRP Print, 1118 = Direct Printing
PRINTER_UUID_PREFIXES = ("00001101", "00001126", "00001118")

OUTPUT_FILE = Path(__file__).resolve().parent / "selected_printer.json"


def unwrap(variant):
    return variant.value if hasattr(variant, "value") else variant


def is_likely_printer(dev: dict) -> bool:
    name = dev.get("name") or ""
    if PRINTER_NAME_RE.search(name):
        return True
    # Major device class 0x06 (bits 8..12) is Imaging; minor bit 0x80 is Printer
    dev_class = dev.get("class")
    if isinstance(dev_class, int):
        major = (dev_class >> 8) & 0x1F
        minor = (dev_class >> 2) & 0x3F
        if major == 6 and (minor & 0x20):
            return True
    uuids = [u.lower() for u in dev.get("uuids", [])]
    return any(u.startswith(PRINTER_UUID_PREFIXES) for u in uuids)


async def dbus_call(bus: MessageBus, path: str, iface: str, member: str):
    msg = Message(
        destination=BLUEZ_SERVICE,
        path=path,
        interface=iface,
        member=member,
    )
    reply = await bus.call(msg)
    if reply.message_type == MessageType.ERROR:
        raise RuntimeError(f"{reply.error_name}: {reply.body}")
    return reply.body


async def discover_devices(timeout: float) -> list[dict]:
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        objects = (await dbus_call(bus, "/", OBJECT_MANAGER_IFACE, "GetManagedObjects"))[0]
        adapters = [path for path, ifaces in objects.items() if ADAPTER_IFACE in ifaces]
        if not adapters:
            raise RuntimeError("No Bluetooth adapter found on this host.")

        adapter_path = adapters[0]
        adapter_props = objects[adapter_path][ADAPTER_IFACE]
        if not unwrap(adapter_props.get("Powered", False)):
            raise RuntimeError("Bluetooth adapter is powered off. Run 'bluetoothctl power on' first.")

        started_here = False
        try:
            await dbus_call(bus, adapter_path, ADAPTER_IFACE, "StartDiscovery")
            started_here = True
        except RuntimeError as exc:
            if "InProgress" not in str(exc):
                raise

        try:
            print(f"Scanning for Bluetooth devices for {timeout:.0f} seconds...", flush=True)
            await asyncio.sleep(timeout)
        finally:
            if started_here:
                try:
                    await dbus_call(bus, adapter_path, ADAPTER_IFACE, "StopDiscovery")
                except RuntimeError:
                    pass

        objects = (await dbus_call(bus, "/", OBJECT_MANAGER_IFACE, "GetManagedObjects"))[0]
        devices = []
        for path, ifaces in objects.items():
            props = ifaces.get(DEVICE_IFACE)
            if not props:
                continue
            address = unwrap(props.get("Address", ""))
            if not address:
                continue
            name = unwrap(props.get("Name", "")) or unwrap(props.get("Alias", "")) or "(unnamed)"
            rssi = unwrap(props.get("RSSI", None))
            paired = bool(unwrap(props.get("Paired", False)))
            connected = bool(unwrap(props.get("Connected", False)))
            dev_class = unwrap(props.get("Class", None))
            uuids = list(unwrap(props.get("UUIDs", [])))
            addr_type = unwrap(props.get("AddressType", ""))

            dev = {
                "name": name,
                "address": address,
                "rssi": rssi,
                "paired": paired,
                "connected": connected,
                "class": dev_class,
                "uuids": uuids,
                "address_type": addr_type,
                "dbus_path": path,
            }
            dev["likely_printer"] = is_likely_printer(dev)
            devices.append(dev)

        # Put likely printers first, then named devices, then strongest signal
        devices.sort(
            key=lambda d: (
                not d["likely_printer"],
                d["name"] == "(unnamed)" or d["name"].replace("-", ":") == d["address"],
                -(d["rssi"] if isinstance(d["rssi"], int) else -999),
                d["name"].lower(),
            )
        )
        return devices
    finally:
        bus.disconnect()


def print_devices(devices: list[dict]) -> None:
    if not devices:
        print("\nNo Bluetooth devices found.")
        return

    print()
    print(f"{'#':>3}  {'Name':<28}  {'Address':<17}  {'RSSI':>5}  {'Status'}")
    print("-" * 78)
    for idx, dev in enumerate(devices, start=1):
        name = dev["name"][:28]
        rssi = f"{dev['rssi']}dB" if isinstance(dev["rssi"], int) else "  -  "
        tags = []
        if dev["likely_printer"]:
            tags.append("printer?")
        if dev["connected"]:
            tags.append("connected")
        elif dev["paired"]:
            tags.append("paired")
        status = ", ".join(tags) if tags else "-"
        print(f"{idx:>3}  {name:<28}  {dev['address']:<17}  {rssi:>5}  {status}")
    print()


def choose_device(devices: list[dict]) -> dict | str | None:
    while True:
        try:
            choice = input("Select printer number (or 'r' to rescan, 'q' to quit): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return None

        if choice in ("q", "quit", "exit"):
            return None
        if choice in ("r", "rescan"):
            return "rescan"
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(devices):
                return devices[idx - 1]
        print(f"Please enter a number between 1 and {len(devices)}, 'r' to rescan, or 'q' to quit.")


async def main() -> int:
    parser = argparse.ArgumentParser(description="Discover and select a Bluetooth printer.")
    parser.add_argument("-t", "--timeout", type=float, default=8.0, help="Scan duration in seconds (default: 8)")
    parser.add_argument("--printers-only", action="store_true", help="Only show devices that look like printers")
    parser.add_argument("--list-only", action="store_true", help="List devices and exit without prompting")
    args = parser.parse_args()

    while True:
        devices = await discover_devices(args.timeout)
        if args.printers_only:
            devices = [d for d in devices if d["likely_printer"]]

        print_devices(devices)
        if args.list_only:
            return 0

        if not devices:
            again = input("Press 'r' to rescan or 'q' to quit: ").strip().lower()
            if again in ("r", "rescan"):
                continue
            return 1

        picked = choose_device(devices)
        if picked == "rescan":
            continue
        if picked is None:
            print("Cancelled.")
            return 0

        OUTPUT_FILE.write_text(json.dumps(picked, indent=2) + "\n", encoding="utf-8")
        print(f"\nSelected: {picked['name']} ({picked['address']})")
        print(f"Saved to: {OUTPUT_FILE}")
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
