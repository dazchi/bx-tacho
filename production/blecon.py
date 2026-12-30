# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Darren Chi
"""BX Tacho's console over Bluetooth, from this PC (bleak): the same protocol
as the web app's (web/js/bleconsole.js; firmware/main/ble_console.h).

On each connection the console is locked: BX Tacho shows a 6-digit code on
its display, to be sent first. Then one command at a time: its output, and a
control character once BX Tacho is ready for the next.
"""

import asyncio
import codecs
import re
import sys
from dataclasses import dataclass

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

DEVICE_NAME = 'BEYBLADE_TOOL01'   # firmware/main/bbp.h: Battle Pass apps look for this name
SERVICE = 'fcf60001-7902-4817-adcc-c0380ba2609d'
RX = 'fcf60002-7902-4817-adcc-c0380ba2609d'   # lines in: the code, then commands
TX = 'fcf60003-7902-4817-adcc-c0380ba2609d'   # output, notified; read: version and address

STOP, READY, HELLO, CODE = 0x03, 0x04, 0x05, 0x15

CONNECT_TIMEOUT_S = 20
HELLO_TIMEOUT_S = 10
CODE_TIMEOUT_S = 10       # to answer a code (a wrong one is answered after 1 s)
CMD_TIMEOUT_S = 10
CLOSE_TIMEOUT_S = 5
WRITE_CHUNK = 20          # bytes per write: fits the smallest Bluetooth packet
BUSY_RETRIES = 5          # the other console (USB) runs a command: try again
BUSY_WAIT_S = 0.5

RE_ADDRESS = re.compile(r'^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$')


class LinkLost(RuntimeError):
    """The Bluetooth connection dropped, or could not be made"""


class NoConsole(RuntimeError):
    """It has the name, but the console isn't among its services: a Battle Pass,
    or an old firmware"""


class InUse(RuntimeError):
    """Another program on this PC has its console open, for itself only (Windows)"""


@dataclass
class Found:
    address: str      # on macOS an ID this Mac made up
    rssi: int
    device: object    # bleak's


async def scan(skip=(), skipped=lambda found: None):
    """Wait for the first BX Tacho that shows up, leaving out the addresses in
    `skip`: `skipped` is called with those, each time they're heard"""
    first = asyncio.get_running_loop().create_future()

    def seen(device, adv):
        name = adv.local_name or device.name
        if name != DEVICE_NAME:
            return
        found = Found(device.address, adv.rssi, device)
        if device.address in skip:
            skipped(found)
        elif not first.done():
            first.set_result(found)

    async with BleakScanner(seen):
        return await first


async def open_shared(client, address):
    """Windows: when something else has a board's services open, bleak is refused
    (it asks for them alone) and only leaves them out of its list. Chrome opens
    them to be shared, and may keep them after its tab is closed. So open the
    console to be shared too, and add it to the client's services. Returns the
    Windows device, to be closed after the client, or None: it has no console."""
    if sys.platform != 'win32':
        return None
    from bleak.assigned_numbers import gatt_char_props_to_strs
    from bleak.backends.characteristic import BleakGATTCharacteristic
    from bleak.backends.service import BleakGATTService
    from winrt.windows.devices.bluetooth import BluetoothLEDevice
    from winrt.windows.devices.bluetooth.genericattributeprofile import (
        GattCommunicationStatus, GattOpenStatus, GattSharingMode)
    device = await BluetoothLEDevice.from_bluetooth_address_async(int(address.replace(':', ''), 16))
    if device is None:
        return None
    added = False
    try:
        for s in (await device.get_gatt_services_async()).services or ():
            if added or str(s.uuid) != SERVICE:
                s.close()
                continue
            opened = await s.open_async(GattSharingMode.SHARED_READ_AND_WRITE)
            if opened not in (GattOpenStatus.SUCCESS, GattOpenStatus.ALREADY_OPENED):
                s.close()
                raise InUse('another program on this PC has it open')
            chars = await s.get_characteristics_async()
            if chars.status != GattCommunicationStatus.SUCCESS:
                s.close()
                raise LinkLost('its console could not be read')
            service = BleakGATTService(s, s.attribute_handle, str(s.uuid))
            client.services.add_service(service)    # closed by the client, when it disconnects
            for c in chars.characteristics:
                client.services.add_characteristic(BleakGATTCharacteristic(
                    c, c.attribute_handle, str(c.uuid), list(gatt_char_props_to_strs(c.characteristic_properties)),
                    lambda: WRITE_CHUNK, service))
            added = True
    finally:
        if not added:
            device.close()
    return device if added else None


class BleConsole:
    """One connection. `gone` is set when it drops."""

    def __init__(self, found):
        self.gone = asyncio.Event()
        self._address = found.address
        self._shared = None       # from open_shared()
        self.info = {}            # version, address (from reading TX)
        self._events = asyncio.Queue()   # READY or CODE, or None: gone
        self._text = ''
        self._waiting = False     # an answer is still to come
        self._decoder = codecs.getincrementaldecoder('utf-8')('replace')
        loop = asyncio.get_running_loop()
        # Windows keeps a device's services from an earlier firmware: ask the device
        self._client = BleakClient(found.device, timeout=CONNECT_TIMEOUT_S,
                                   disconnected_callback=lambda _: loop.call_soon_threadsafe(self._dropped),
                                   winrt={'use_cached_services': False})

    def _dropped(self):
        self.gone.set()
        self._events.put_nowait(None)

    def _notified(self, _, data):
        start = 0
        for i, b in enumerate(data):
            if b in (READY, CODE):
                self._text += self._decoder.decode(bytes(data[start:i]))
                self._events.put_nowait(b)
                start = i + 1
        self._text += self._decoder.decode(bytes(data[start:]))

    async def open(self):
        """Connect and open the console. True if it's locked: the code is on
        the display now."""
        try:
            await self._client.connect()
            if self._client.services.get_service(SERVICE) is None:
                self._shared = await open_shared(self._client, self._address)
            if self._client.services.get_service(SERVICE) is None:
                found = ', '.join(s.uuid[:8] for s in self._client.services) or 'none'
                raise NoConsole(f'no console over Bluetooth among its services: {found}')
            words = bytes(await self._client.read_gatt_char(TX)).decode('utf-8', 'replace').split(' ')
            self.info = {'version': words[1] if len(words) > 1 else None,
                         'address': next((w for w in words if RE_ADDRESS.match(w)), None)}
            await self._client.start_notify(TX, self._notified)
            self._waiting = True
            await self._client.write_gatt_char(RX, bytes([HELLO]), response=True)
        except (BleakError, OSError, asyncio.TimeoutError) as e:
            raise LinkLost(f'could not connect: {e or type(e).__name__}') from None
        return await self._answer(HELLO_TIMEOUT_S) == CODE

    async def _answer(self, timeout):
        try:
            b = await asyncio.wait_for(self._events.get(), timeout)
        except asyncio.TimeoutError:
            raise LinkLost(f'no answer within {timeout} s') from None
        if b is None:
            raise LinkLost('the Bluetooth connection dropped')
        self._waiting = False
        return b

    async def _send(self, line, timeout):
        """Returns (READY or CODE, the output)"""
        if self.gone.is_set():
            raise LinkLost('the Bluetooth connection dropped')
        if self._waiting:   # a command given up on (cancelled): its answer first
            await self._answer(timeout)
        self._text = ''
        self._waiting = True
        data = line.encode() + b'\n'
        try:
            for i in range(0, len(data), WRITE_CHUNK):
                await self._client.write_gatt_char(RX, data[i:i + WRITE_CHUNK], response=True)
        except (BleakError, OSError) as e:
            raise LinkLost(f'the Bluetooth connection dropped ({e})') from None
        return await self._answer(timeout), self._text

    async def unlock(self, code):
        """Send the code. False if it was wrong or had expired: a new one is on the display."""
        return (await self._send(code, CODE_TIMEOUT_S))[0] == READY

    async def cmd(self, line, timeout=CMD_TIMEOUT_S):
        """Run a command; returns its output"""
        for _ in range(BUSY_RETRIES):
            b, text = await self._send(line, timeout)
            if b == CODE:
                raise LinkLost('the console locked itself again')
            if not text.startswith('Busy:'):
                break
            await asyncio.sleep(BUSY_WAIT_S)
        return text

    async def close(self):
        try:
            await asyncio.wait_for(self._client.disconnect(), CLOSE_TIMEOUT_S)
        except (BleakError, OSError, asyncio.TimeoutError):
            pass
        if self._shared:
            self._shared.close()
            self._shared = None
