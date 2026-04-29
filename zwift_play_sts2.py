#!/usr/bin/env python3
"""
zwift_play_sts2.py — Zwift Click → Slay the Spire 2 controller bridge

SETUP (one-time):
  pip3 install bleak blackboxprotobuf

  No other deps — mouse/keyboard uses CoreGraphics (built into macOS).

macOS permissions (one-time, prompted on first use):
  • Bluetooth:     System Settings → Privacy & Security → Bluetooth → Terminal
  • Accessibility: System Settings → Privacy & Security → Accessibility → Terminal

USAGE:
  # Step 1: find which bit = which physical button
  python3 zwift_play_sts2.py --debug

  # Step 2: play
  python3 zwift_play_sts2.py

Protocol: type-0x23 messages stream a 32-bit bitmask of button states at ~60Hz.
Bit value 0 = pressed, 1 = released.
"""

import argparse
import asyncio
import ctypes
import json
import logging
import sys
from typing import Any, Dict

import blackboxprotobuf as bbpb
from bleak import BleakClient, BleakScanner
from bleak.backends.characteristic import BleakGATTCharacteristic

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
log = logging.getLogger("ZwiftClick")

# ── BLE ────────────────────────────────────────────────────────────────────────
DEVICE_NAME        = "Zwift Click"
ZWIFT_ASYNC_UUID   = "00000002-19CA-4651-86E5-FA29DCDD09D1"
ZWIFT_SYNC_TX_UUID = "00000004-19CA-4651-86E5-FA29DCDD09D1"
ZWIFT_SYNC_RX_UUID = "00000003-19CA-4651-86E5-FA29DCDD09D1"
RIDE_ON            = b"RideOn"

MSG_BUTTON = 0x23   # streams 32-bit button bitmask; bit=0 → pressed

# ── CoreGraphics (built-in macOS) for mouse ────────────────────────────────────
_AS = ctypes.CDLL(
    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
)

class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

_AS.CGEventCreate.restype               = ctypes.c_void_p
_AS.CGEventCreate.argtypes              = [ctypes.c_void_p]
_AS.CGEventGetLocation.restype          = _CGPoint
_AS.CGEventGetLocation.argtypes         = [ctypes.c_void_p]
_AS.CGWarpMouseCursorPosition.restype   = ctypes.c_int32
_AS.CGWarpMouseCursorPosition.argtypes  = [_CGPoint]
_AS.CGEventCreateMouseEvent.restype     = ctypes.c_void_p
_AS.CGEventCreateMouseEvent.argtypes    = [ctypes.c_void_p, ctypes.c_uint32,
                                            _CGPoint, ctypes.c_uint32]
_AS.CGEventCreateScrollWheelEvent.restype  = ctypes.c_void_p
_AS.CGEventCreateScrollWheelEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                               ctypes.c_uint32, ctypes.c_int32]
_AS.CGEventCreateKeyboardEvent.restype  = ctypes.c_void_p
_AS.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
_AS.CGEventPost.restype  = None
_AS.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
_AS.CFRelease.restype    = None
_AS.CFRelease.argtypes   = [ctypes.c_void_p]

_kCGHIDEventTap         = 0
_kCGEventLeftMouseDown  = 1
_kCGEventLeftMouseUp    = 2
_kCGEventRightMouseDown = 3
_kCGEventRightMouseUp   = 4
_kCGScrollEventUnitLine = 1
_kCGMouseButtonLeft     = 0
_kCGMouseButtonRight    = 1

_KEY_CODES: Dict[str, int] = {
    "a": 0,  "s": 1,  "d": 2,  "f": 3,  "h": 4,  "g": 5,  "z": 6,
    "x": 7,  "c": 8,  "v": 9,  "b": 11, "q": 12, "w": 13, "e": 14,
    "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
    "6": 22, "5": 23, "9": 25, "7": 26, "8": 28, "0": 29,
    "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38,
    "k": 40, "n": 45, "m": 46,
    "tab": 48, "space": 49, "escape": 53, "return": 36, "enter": 76,
    "up": 126, "down": 125, "left": 123, "right": 124,
}


def _cur_pos():
    ev = _AS.CGEventCreate(None)
    pt = _AS.CGEventGetLocation(ev)
    _AS.CFRelease(ev)
    return pt.x, pt.y

def cg_mouse_move(dx: int, dy: int) -> None:
    x, y = _cur_pos()
    _AS.CGWarpMouseCursorPosition(_CGPoint(x + dx, y + dy))

def cg_mouse_click(button: str, down: bool) -> None:
    x, y = _cur_pos()
    pt = _CGPoint(x, y)
    if button == "left":
        etype, btn = (_kCGEventLeftMouseDown if down else _kCGEventLeftMouseUp), _kCGMouseButtonLeft
    else:
        etype, btn = (_kCGEventRightMouseDown if down else _kCGEventRightMouseUp), _kCGMouseButtonRight
    ev = _AS.CGEventCreateMouseEvent(None, etype, pt, btn)
    _AS.CGEventPost(_kCGHIDEventTap, ev)
    _AS.CFRelease(ev)

def cg_scroll(lines: int) -> None:
    ev = _AS.CGEventCreateScrollWheelEvent(None, _kCGScrollEventUnitLine, 1, lines)
    _AS.CGEventPost(_kCGHIDEventTap, ev)
    _AS.CFRelease(ev)

def cg_key_tap(key: str) -> None:
    code = _KEY_CODES.get(key.lower())
    if code is None:
        return
    for down in (True, False):
        ev = _AS.CGEventCreateKeyboardEvent(None, code, down)
        _AS.CGEventPost(_kCGHIDEventTap, ev)
        _AS.CFRelease(ev)


# ── Button mapping ─────────────────────────────────────────────────────────────
# Key:   bit number (0-31) from the bitmask
# Value: action tuple:
#   ('key',          'e' | 'escape' | ...)   tap key on press
#   ('mouse_click',  'left' | 'right')        hold while button held
#   ('mouse_move',   dx, dy)                  continuous move while held
#   ('mouse_scroll', lines)                   scroll on press (+up, -down)
#
# Run --debug to discover which bit number = which physical button, then fill in below.
MOUSE_SPEED   = 27
MOVE_INTERVAL = 0.016

BUTTON_MAPPING: Dict[int, Any] = {
    1:  ("mouse_move",   0, -MOUSE_SPEED),  # UP    → cursor up
    3:  ("mouse_move",   0, +MOUSE_SPEED),  # DOWN  → cursor down
    0:  ("mouse_move",  -MOUSE_SPEED, 0),   # LEFT  → cursor left
    2:  ("mouse_move",  +MOUSE_SPEED, 0),   # RIGHT → cursor right
    4:  ("mouse_click",  "left"),            # A     → left click (play card)
    5:  ("key",          "escape"),          # B     → Escape (cancel)
    6:  ("key",          "e"),               # Y     → End Turn
    7:  ("key",          "d"),               # Z     → View Deck
    12: ("mouse_scroll",  3),               # +     → scroll up
    8:  ("mouse_scroll", -3),               # -     → scroll down
}


# ── Dispatch ───────────────────────────────────────────────────────────────────
_held_moves: Dict[int, asyncio.Task] = {}

async def _repeat_move(dx: int, dy: int) -> None:
    while True:
        cg_mouse_move(dx, dy)
        await asyncio.sleep(MOVE_INTERVAL)

def dispatch(bit: int, pressed: bool, debug: bool) -> None:
    if debug:
        state = "▼ PRESSED " if pressed else "▲ released"
        log.info(f"  Bit {bit:2d}  {state}")
        return

    action = BUTTON_MAPPING.get(bit)
    if action is None:
        return
    kind = action[0]

    if kind == "mouse_move":
        dx, dy = action[1], action[2]
        if pressed:
            if bit not in _held_moves:
                _held_moves[bit] = asyncio.create_task(_repeat_move(dx, dy))
        else:
            task = _held_moves.pop(bit, None)
            if task:
                task.cancel()
    elif kind == "mouse_click":
        cg_mouse_click(action[1], pressed)
    elif kind == "mouse_scroll":
        if pressed:
            cg_scroll(action[1])
    elif kind == "key":
        if pressed:
            cg_key_tap(action[1])


# ── BLE device handler ─────────────────────────────────────────────────────────
class ZwiftClickDevice:
    def __init__(self, address: str, debug: bool) -> None:
        self.address  = address
        self.debug    = debug
        self._bitmask = 0xFFFFFFFF  # all released

    def _on_notify(self, char: BleakGATTCharacteristic, data: bytearray) -> None:
        if not data or data[0] != MSG_BUTTON:
            return

        try:
            pb_json, _ = bbpb.protobuf_to_json(bytes(data[1:]))
            fields = json.loads(pb_json)
        except Exception as exc:
            log.debug(f"protobuf parse error: {exc}")
            return

        new_mask = int(fields.get("1", 0xFFFFFFFF)) & 0xFFFFFFFF
        changed  = self._bitmask ^ new_mask
        self._bitmask = new_mask

        for bit in range(32):
            if changed & (1 << bit):
                pressed = not bool(new_mask & (1 << bit))
                dispatch(bit, pressed, self.debug)

    async def run(self) -> None:
        log.info(f"Connecting to {self.address} …")
        async with BleakClient(self.address) as client:
            for uuid in [ZWIFT_ASYNC_UUID, ZWIFT_SYNC_TX_UUID]:
                try:
                    await client.start_notify(uuid, self._on_notify)
                except Exception:
                    pass
            await client.write_gatt_char(ZWIFT_SYNC_RX_UUID, RIDE_ON, response=False)
            log.info(f"Connected. Press buttons now.")
            while True:
                await asyncio.sleep(1)


# ── Scanner ────────────────────────────────────────────────────────────────────
async def scan_all(timeout: float = 10.0) -> None:
    log.info(f"Scanning ALL BLE devices for {timeout:.0f}s …")
    seen: Dict[str, str] = {}

    def cb(device, _adv):
        if device.address not in seen:
            seen[device.address] = device.name or "(no name)"
            log.info(f"  {seen[device.address]:<35}  [{device.address}]")

    async with BleakScanner(cb):
        await asyncio.sleep(timeout)
    log.info(f"Done — {len(seen)} device(s).")


async def scan(name: str, timeout: float = 30.0) -> list:
    log.info(f'Scanning for "{name}" (up to {timeout:.0f}s) — put device in pairing mode.')
    found: Dict[str, str] = {}
    done  = asyncio.Event()

    def cb(device, _adv):
        if device.name and name.lower() in device.name.lower():
            if device.address not in found:
                found[device.address] = device.name
                log.info(f"  Found: {device.name}  [{device.address}]")
            done.set()

    async with BleakScanner(cb):
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    if not found:
        log.error(f'No "{name}" devices found. Try --scan-all to list everything visible.')
        sys.exit(1)

    return list(found.keys())


# ── Entry point ────────────────────────────────────────────────────────────────
async def main(debug: bool, scan_all_mode: bool, name: str) -> None:
    if scan_all_mode:
        await scan_all()
        return

    addresses = await scan(name)
    devices   = [ZwiftClickDevice(addr, debug) for addr in addresses]

    if debug:
        log.info("")
        log.info("── DEBUG MODE ──────────────────────────────────────────────────────")
        log.info("Press each physical button. Note the Bit number printed.")
        log.info("Then edit BUTTON_MAPPING at the top of this script.")
        log.info("Ctrl-C to quit.")
        log.info("────────────────────────────────────────────────────────────────────")
    else:
        log.info("")
        log.info("── ACTIVE MODE ─────────────────────────────────────────────────────")
        log.info("Ctrl-C to quit. (Slay the Spire 2 must be the focused window)")
        log.info("────────────────────────────────────────────────────────────────────")

    await asyncio.gather(*[d.run() for d in devices])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Zwift Click → Slay the Spire 2 bridge")
    parser.add_argument("--debug",    action="store_true", help="Print bit numbers for each button press")
    parser.add_argument("--scan-all", action="store_true", help="List all nearby BLE devices")
    parser.add_argument("--name",     default=DEVICE_NAME, help=f'Device name (default: "{DEVICE_NAME}")')
    args = parser.parse_args()

    try:
        asyncio.run(main(args.debug, args.scan_all, args.name))
    except KeyboardInterrupt:
        log.info("Exiting.")
