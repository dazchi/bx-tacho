# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Darren Chi
"""A BX Tacho for the tests of the Load calibration tab: bleak's scanner and
client replaced by ones that behave like the firmware's Bluetooth console
(firmware/main/ble_console.c, cli.c), and the picture its display shows.

    with fakeboard.installed(board, ...):   # these are switched on, in this order
"""

import asyncio
import contextlib
import random
from types import SimpleNamespace

import numpy as np

import blecon

HISTORY_STATUS = 'battle pass : BLE connected, {n} shots in history, {n} total, max {max}'


class FakeBoard:
    def __init__(self, serial='20D5C2000001', address='20:D5:C2:00:00:03', console=True, uid='0' * 31 + '1'):
        self.serial, self.address, self.console, self.uid = serial, address, console, uid
        self.on = True
        self.held = False             # another program has it open, for itself only
        self.partly_listed = 0        # the next connections that find only some of its services
        self.code = None              # on its display
        self.unlocked = False
        self.mode = 'run'
        self.cal = {'black': [100, 200], 'white': [490, 690]}
        self.launcher = 'black'
        self.level = 0                # what the load sensor reads now (mV)
        self.swing = 0                # ...jumping by this from one reading to the next
        self.shots = []
        self.log = []                 # commands it ran
        self.keep = True              # False: it forgets `cal load` (a fault to be noticed)

    def launch(self, rpm, launcher=None):
        self.launcher = launcher or self.launcher
        self.shots.append(rpm)

    def trace(self, revs=30, release_ms=150):
        """As cli.c, cmd_launch() prints it: speeding up until the release, then slowing down"""
        t, edges = 0.0, [0.0]
        while len(edges) <= revs:
            rpm = self.shots[-1] * (0.25 + 0.75 * t / release_ms if t < release_ms else 1 - (t - release_ms) / 4000)
            t += 60000 / rpm
            edges.append(t)
        dropped = release_ms + 40.2
        out = [f'{revs + 1} edges (showing {revs + 1}), 1 edge(s)/rev, release at +{release_ms:.1f} ms, '
               '1 edge(s) dropped by the filter', '  #   t (ms)  interval (us)  rpm (1 rev)']
        for i, t in enumerate(edges):
            if i and edges[i - 1] < release_ms <= t:
                out.append(f'     {release_ms:6.1f}   -- release (load sensor)')
            if i and edges[i - 1] < dropped <= t:
                out.append(f'     {dropped:6.1f}   -- dropped (too soon)')
            gap = t - edges[i - 1] if i else 0
            out.append(f'{i:3d}  {t:6.1f}' + (f'  {gap * 1000:13.0f}  {60000 / gap:11.0f}' if i else ''))
        return '\n'.join(out) + '\n'

    def new_code(self):
        self.code = f'{random.randrange(1000000):06d}'

    def run(self, line):
        """A command's output"""
        self.log.append(line)
        a = line.split()
        if line == 'id':
            return (f'serial      : {self.serial} (factory MAC, unique per chip)\nbluetooth   : {self.address}\n'
                    f'unique id   : ' + (f'{self.uid} (eFuse, 128 bits)' if self.uid else 'not programmed on this chip')
                    + '\nchip        : ESP32-C3 revision v0.4\n')
        if line == 'status':
            out = ['firmware    : bx-tacho v2.5.0, ESP-IDF v6.1', f'mode        : {self.mode}',
                   f'launcher    : {self.launcher}', f'load        : LOADED, {self.level} mV (100%)']
            out += [f'cal {c:7s} : load empty {e} mV (tracking {e} mV), loaded {l} mV; rpm threshold 80 mV'
                    for c, (e, l) in self.cal.items()]
            if self.shots:
                out.append(f'last launch : peak {self.shots[-1]} rpm, max {self.shots[-1] + 90} rpm, 41 revs, 512 ms')
            out += ['vbat cal    : none (nominal divider ratio). See \'cal vbat start\'.',
                    'batt curve  : rough default (\'cal batt start\' measures one)',
                    HISTORY_STATUS.format(n=len(self.shots), max=max(self.shots, default=0))]
            return '\n'.join(out) + '\n'
        if a[0] == 'launch':
            return self.trace() if self.shots else 'No finished launch yet.\n'
        if a[0] == 'diag':
            self.mode = 'diag' if a[1] == 'on' else 'run'
            return line + '\n'
        if line == 'load led auto':
            return 'load IR LED back to normal: measurements light it as they need\n'
        if a[0] == 'load':
            return ''.join(f'LOAD_SENSE (LED on - off) {self.level + (self.swing if i % 2 else 0) + random.randint(-2, 2)} mV\n'
                           for i in range(int(a[1])))
        if a[:2] == ['cal', 'load']:
            c, what, mv = a[2], a[3], int(a[4])
            if self.keep:
                self.cal[c][what == 'loaded'] = mv
            return f'{c} launcher: {what} level {mv} mV (set)\nCalibration valid, contrast 60 mV.\n'
        if line == 'history clear':
            self.shots = []
            return 'Shot history cleared: last 50 shots, total count, max and latest curve\n'
        return f"Unknown command '{a[0]}'. Type 'help' for the list.\n"


class Services(list):
    def __init__(self, console):
        super().__init__(SimpleNamespace(uuid=u) for u in
                         ['00001800-0000-1000-8000-00805f9b34fb'] + [blecon.SERVICE] * bool(console))

    def get_service(self, uuid):
        return next((s for s in self if s.uuid == uuid), None)


class FakeClient:
    """bleak's BleakClient"""
    delay = 0.002                     # for each answer

    def __init__(self, device, disconnected_callback=None, **_):
        self.board, self.gone = device.board, disconnected_callback
        self.connected = False
        self.line = b''

    @property
    def services(self):
        return self.found

    async def connect(self):
        await asyncio.sleep(self.delay)
        if not self.board.on:
            raise blecon.BleakError('not found')
        self.connected = True
        self.found = Services(self.board.console and not self.board.partly_listed and not self.board.held)
        self.board.partly_listed = max(0, self.board.partly_listed - 1)
        self.board.client = self
        self.board.unlocked, self.board.code = False, None

    async def read_gatt_char(self, _):
        return bytearray(f'bx-tacho 2.5.0 {self.board.address}'.encode())

    async def start_notify(self, _, callback):
        self.notify = callback

    async def write_gatt_char(self, _, data, response):
        assert response and len(data) <= blecon.WRITE_CHUNK
        if not self.connected:
            raise blecon.BleakError('not connected')
        for b in data:
            if b == blecon.HELLO:
                self.answer('Enter the code shown on BX Tacho\'s display.\n', ask=True)
            elif b != 0x0A:
                self.line += bytes([b])
            else:
                line, self.line = self.line.decode(), b''
                if self.board.unlocked:
                    self.answer(self.board.run(line))
                elif line == self.board.code:
                    self.board.unlocked, self.board.code = True, None
                    self.answer('BX Tacho v2.5.0 console over Bluetooth.\n')
                else:
                    self.answer('Wrong code. Enter the new one on BX Tacho\'s display.\n', ask=True)

    def answer(self, text, ask=False):
        if ask:
            self.board.new_code()
        data = text.encode() + bytes([blecon.CODE if ask else blecon.READY])

        async def send():
            for i in range(0, len(data), 61):          # cut anywhere, as notifications are
                await asyncio.sleep(self.delay)
                if self.connected:
                    self.notify(None, bytearray(data[i:i + 61]))
        asyncio.get_running_loop().create_task(send())

    def drop(self):
        """The connection is lost"""
        if self.connected:
            self.connected = False
            self.board.unlocked, self.board.code = False, None
            self.gone(self)

    async def disconnect(self):
        self.drop()


@contextlib.contextmanager
def installed(*boards):
    class Scanner:
        def __init__(self, seen):
            self.seen = seen

        async def __aenter__(self):
            async def advertise():
                while True:
                    for b in boards:
                        if b.on:
                            self.seen(SimpleNamespace(address=b.address, name=None, board=b),
                                      SimpleNamespace(local_name=blecon.DEVICE_NAME, rssi=-50))
                    await asyncio.sleep(0.01)
            self.task = asyncio.create_task(advertise())

        async def __aexit__(self, *_):
            self.task.cancel()

    async def shared(client, address):
        if client.board.held:
            raise blecon.InUse('another program on this PC has it open')

    was = blecon.BleakScanner, blecon.BleakClient, blecon.open_shared
    blecon.BleakScanner, blecon.BleakClient, blecon.open_shared = Scanner, FakeClient, shared
    try:
        yield
    finally:
        blecon.BleakScanner, blecon.BleakClient, blecon.open_shared = was


def code_picture(code, width=420, height=480, scale=3, turned=False):
    """A camera's grey picture of the display showing `code`"""
    import cv2
    import oledcode
    fb = np.zeros((64, 128), np.uint8)
    fb[10] = 1
    x = (128 - (7 * 6 - 1) * 3) // 2
    for i, ch in enumerate(f'{code[:3]} {code[3:]}'):
        for col, bits in enumerate(oledcode.GLYPHS.get(ch, (0,) * 5)):
            for row in range(7):
                if bits >> row & 1:
                    fb[22 + row * 3:25 + row * 3, x + (i * 6 + col) * 3:x + (i * 6 + col) * 3 + 3] = 1
    cell = np.zeros((8, 8), np.uint8)
    cell[1:7, 1:7] = 230                               # gaps between the OLED's pixels
    lit = cv2.resize(np.kron(fb, cell), (128 * scale, 64 * scale), interpolation=cv2.INTER_AREA)
    if turned:
        lit = lit[::-1, ::-1]
    out = np.full((height, max(width, 128 * scale + 80)), 25, np.uint8)
    out[60:60 + lit.shape[0], 40:40 + lit.shape[1]] = np.maximum(25, lit)
    noise = np.random.default_rng(1).normal(0, 4, out.shape)
    return np.clip(cv2.GaussianBlur(out, (0, 0), 0.8) + noise, 0, 255).astype(np.uint8)
