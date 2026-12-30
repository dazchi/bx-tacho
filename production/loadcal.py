# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Darren Chi
"""Load calibration over Bluetooth, guided (the Load calibration tab).

Takes the first BX Tacho that shows up, opens its console with the code on
its display (read by the camera: oledcode.py), and in diag mode measures each
launcher without and with a bey, the user pressing Enter at each step. One
setting per colour that fits all of its launchers is worked out as the web
app's "Several launchers" guide does (web/js/calguide.js), saved and read
back. Then a launch on each colour shows that RPM is measured.

Everything runs on one asyncio loop in its own thread; the page talks to it
through LoadCal's methods, which any thread may call.
"""

import asyncio
import math
import re
import threading
import time

try:
    import blecon
    MISSING = None
except ImportError as e:
    blecon = None
    MISSING = e.name
try:
    import oledcode
    CAMERA_MISSING = None
except ImportError as e:
    oledcode = None
    CAMERA_MISSING = e.name

COLOURS = ('white', 'black')          # calibrated in this order...
LAUNCH_ORDER = ('black', 'white')     # ...and launched in this one
MAX_LAUNCHERS = 8                     # of a colour
DEFAULT_LAUNCHERS = {'white': 1, 'black': 2}

# ---------------------------------------------------------------- the setting for several launchers

# As web/js/calguide.js, which explains them; keep the two alike
LOADED_PCT = 90
RELEASED_PCT = 40
MIN_CONTRAST_MV = 25                  # the firmware's LOAD_MIN_CONTRAST_MV (load.h)
MIN_MARGIN_MV = 5
TIGHT_MARGIN_MV = 10
SPIN_FACTOR = 0.91
MIN_WINDOW_MV = math.ceil(2 * MIN_MARGIN_MV + MIN_CONTRAST_MV * (LOADED_PCT - RELEASED_PCT) / 100)
THIRDS_MIN_WINDOW_MV = math.ceil(MIN_CONTRAST_MV * 3 / 2)


def _round(x):
    return math.floor(x + 0.5)        # as JavaScript's Math.round


def suggest(rows):
    """The empty / loaded levels that fit all launchers of a colour, from
    [{'empty': mV, 'loaded': mV}]. 'verdict': ok | tight, or impossible (their
    readings overlap: no setting fits), then without empty, loaded, ..."""
    emax_at = max(range(len(rows)), key=lambda i: (rows[i]['empty'], -i))
    lmin_at = min(range(len(rows)), key=lambda i: (rows[i]['loaded'], i))
    emax, lmin = rows[emax_at]['empty'], rows[lmin_at]['loaded']
    w = lmin - emax
    out = {'emax': emax, 'emax_at': emax_at, 'lmin': lmin, 'lmin_at': lmin_at, 'w': w}
    if len(rows) == 1:
        empty, loaded = emax, lmin
    elif w >= THIRDS_MIN_WINDOW_MV:
        empty = _round(emax + w / 15)
        loaded = _round(empty + w * 2 / 3)
    elif w >= MIN_WINDOW_MV:
        empty = _round(emax + (w - MIN_CONTRAST_MV * (RELEASED_PCT + LOADED_PCT) / 100) / 2)
        loaded = empty + MIN_CONTRAST_MV
    else:
        return {'verdict': 'impossible', **out}
    released = _round(empty + (loaded - empty) * RELEASED_PCT / 100)
    loaded_at = _round(empty + (loaded - empty) * LOADED_PCT / 100)
    margins = released - emax, lmin - loaded_at
    return {'verdict': 'tight' if min(margins) < TIGHT_MARGIN_MV else 'ok', 'empty': empty, 'loaded': loaded,
            'released': released, 'loaded_at': loaded_at, 'margin_released': margins[0], 'margin_loaded': margins[1],
            'spin_ok': lmin * SPIN_FACTOR > released, **out}


# The board itself (the Database tab checks these too, from state.data['load']['limits']).
# A black launcher's own span, with a bey minus without. The boards of the
# second batch read 68-106 mV; much less is the board: a weak ITR8307, or one
# tilted or sitting too high. The setting saved says little about that: it is
# squeezed to fit all launchers, whichever they are.
BLACK_SPAN_MIN_MV = 60
# Faster than anyone launches (this batch: 4400-6800 rpm). The firmware itself
# only drops edges above 30000 rpm, so false ones can still pass for a launch.
MAX_LAUNCH_RPM = 15000


def warnings(rows, settings):
    """What may go wrong with the settings found, in words ([] if nothing)"""
    out = []
    for i, r in enumerate(rows['black']):
        span = r['loaded'] - r['empty']
        if span < BLACK_SPAN_MIN_MV:
            out.append(f'black launcher {i + 1}: a bey changes the reading by only {span} mV (under '
                       f'{BLACK_SPAN_MIN_MV}): check how the ITR8307 sits (tilt, height)')
    for c in COLOURS:
        s = settings.get(c)
        if not s:
            continue
        if s['verdict'] == 'tight':
            out.append(f'{c}: little margin ({s["margin_released"]} / {s["margin_loaded"]} mV)')
        if not s['spin_ok']:
            out.append(f'{c}: a spinning bey on launcher {s["lmin_at"] + 1} comes close to the released level')
    black, white = settings.get('black'), settings.get('white')
    if black and white:
        # It takes a reading above white's loaded threshold for a white
        # launcher, below black's released one for a black one
        top = max(v for r in rows['black'] for v in r.values())
        if top >= white['loaded_at']:
            out.append(f'a black launcher reads {top} mV: taken for a white one (above {white["loaded_at"]} mV)')
        low = min(r['empty'] for r in rows['white'])
        if low <= black['released']:
            out.append(f'a white launcher reads {low} mV: taken for a black one (below {black["released"]} mV)')
    return out


# ---------------------------------------------------------------- talking to the board

SAMPLES = 5                           # readings averaged for a level, about a second
MAX_SPREAD_MV = 30                    # between them; more: still being handled
CODE_REFRESH_S = 110                  # a code is good (and shown) for 120 s: ask for a new one before
SAME_READINGS = 2                     # pictures in a row that must show the same code
CONNECT_TRIES = 3                     # then that board is left alone, for another one
KNOWN_AFTER_S = 2                     # no new board for this long: offer one that was done already
RETRY_PAUSE_S = 1.0
LAUNCH_POLL_S = 0.7
TRACE_EDGES = 200                     # of a launch, for its curve: the most `launch` prints
TRACE_TIMEOUT_S = 30                  # about 9 KB over Bluetooth
CLEANUP_S = 6

RE_READING = re.compile(r'LOAD_SENSE \(LED on - off\) (-?\d+) mV')
ADC_ERROR_MV = -100000                # an ADC error prints INT_MIN
RE_LAUNCHER = re.compile(r'^launcher\s*:\s*(black|white)', re.M)
RE_LOAD = re.compile(r'^load\s*:\s*(LOADED|empty), (-?\d+) mV', re.M)
RE_LAST = re.compile(r'^last launch\s*:\s*peak (\d+) rpm, max (\d+) rpm, (\d+) revs, (\d+) ms', re.M)
RE_TOTAL = re.compile(r'^battle pass\s*:.*?(\d+) total', re.M)


# `launch` prints a line for each edge: number, time (ms), interval (us) and the
# RPM over the revolution that ends with it (neither for the first one)
RE_EDGE = re.compile(r'^\s*\d+\s+(\d+\.\d+)(?:\s+\d+)?(?:\s+(\d+))?\s*$', re.M)
RE_EDGES = re.compile(r'^(\d+) edges \(showing (\d+)\), (\d+) edge\(s\)/rev', re.M)
RE_DROPPED = re.compile(r'^\s*(\d+\.\d+)\s+-- dropped', re.M)
RE_RELEASE = re.compile(r'release at \+(\d+\.\d+) ms')


def parse_trace(text):
    """The launch behind `launch`'s output: points [[ms, rpm]], one per edge once
    a revolution is complete; when the load sensor saw the release (or None);
    when edges were dropped as false; whether there were more edges than shown"""
    head, release = RE_EDGES.search(text), RE_RELEASE.search(text)
    per_rev = int(head.group(3)) if head else 1
    edges = RE_EDGE.findall(text)
    return {'points': [[float(t), int(rpm)] for t, rpm in edges[per_rev:] if rpm],
            'release': float(release.group(1)) if release else None,
            'dropped': [float(t) for t in RE_DROPPED.findall(text)],
            'cut': bool(head) and int(head.group(1)) > int(head.group(2))}


class CalibrateAgain(Exception):
    """Asked for while launching"""


class Failed(RuntimeError):
    """This board can't be calibrated, or didn't measure a launch"""


class LoadCal:
    """`tool`: bx_production (what `id` and `status` print); `record(ids, status_text,
    result, detail)` saves a finished board; `link`: blecon, or a stand-in for tests"""

    def __init__(self, state, tool, record, link=blecon):
        self.state, self.tool, self.record, self.link = state, tool, record, link
        self.lock = threading.Lock()
        self.loop = None
        self.task = None
        self.requests = None          # settings of boards to do ("start")
        self.actions = None           # (step, action) from the page
        self.codes = None             # (round, code) from the camera, or typed
        self.step = 0                 # each question's number: an answer to an earlier one is dropped
        self.code_round = 0           # each code shown on the display
        self.code_seen = (None, 0)    # the code read last, and how often in a row
        self.code_refused = set()
        self.tone = 0
        self.known = {}               # address -> why it isn't taken by itself (done, or it didn't
                                      #   connect): only when no other shows up, and Enter is pressed
        self.partial = {}             # address -> readings of a board whose connection dropped
        self.con = None
        self.diag = False

    # ---- from the page (any thread)

    def start(self, white, black, clear_history):
        """Do the next board. Returns None, or why not."""
        if MISSING and self.link is None:
            return f'Python package missing ({MISSING}): run pip install -r requirements.txt, then restart the tool'
        try:
            count = {'white': int(white), 'black': int(black)}
        except (TypeError, ValueError):
            return 'enter how many launchers there are of each colour'
        if not all(0 <= n <= MAX_LAUNCHERS for n in count.values()) or not any(count.values()):
            return f'0 to {MAX_LAUNCHERS} launchers of each colour, and at least one'
        with self.lock:
            with self.state.lock:
                if self.state.data['mode'] != 'load':
                    return 'switch to the Load calibration tab first'
                if self.state.data['load']['running']:
                    return None       # Enter pressed twice
                self._set(running=True, config={**count, 'clear_history': bool(clear_history)})
        self._call(self.requests.put_nowait, count | {'clear_history': bool(clear_history)})
        return None

    def act(self, step, action):
        """'next', 'back', 'redo' or 'fail', the answer to question `step`"""
        if action not in ('next', 'back', 'redo', 'fail'):
            return 'unknown action'
        if self.actions is not None:
            self._call(self.actions.put_nowait, (step, action))
        return None

    def enter_code(self, code):
        """The code, typed by hand"""
        code = re.sub(r'\D', '', str(code))
        if len(code) != 6:
            return 'the code has 6 digits'
        if self.state.data['load']['phase'] != 'code':
            return 'BX Tacho is not asking for a code now'
        self._call(self.codes.put_nowait, (self.code_round, code))
        return None

    def frame(self, data):
        """A camera picture: looks for the code while BX Tacho shows one. For the page's overlay."""
        if oledcode is None:
            return {'error': f'Python package missing ({CAMERA_MISSING}): run pip install -r requirements.txt'}
        code_round = self.code_round
        try:
            r = oledcode.read_jpeg(data)
        except ValueError as e:
            return {'error': str(e)}
        if r is None:
            with self.lock:
                self.code_seen = (None, 0)
            return {'code': None}
        with self.lock:
            last, n = self.code_seen
            n = n + 1 if r.code == last else 1
            self.code_seen = (r.code, n)
            # Not a picture taken before the code changed, nor a reading it refused
            send = (n == SAME_READINGS and code_round == self.code_round and r.code not in self.code_refused
                    and self.state.data['load']['phase'] == 'code')
        if send:
            self._call(self.codes.put_nowait, (code_round, r.code))
        return {'code': r.code, 'score': r.score, 'corners': r.corners}

    def stop(self, wait=0):
        """Give up on the board: out of diag mode, and disconnected"""
        if self.loop and self.task:
            self._call(lambda: self.task and self.task.cancel())
            end = time.time() + wait
            while time.time() < end and self.state.data['load']['running']:
                time.sleep(0.05)

    # ---- the loop's thread

    def run(self):
        """In a thread of its own, for good"""
        asyncio.run(self._main())

    def _call(self, fn, *args):
        self.loop.call_soon_threadsafe(fn, *args)

    def _set(self, **kw):
        with self.state.lock:
            self.state.data['load'].update(kw)
            self.state.update()

    def _tone(self, kind):
        """step: a level was taken; note: look at the page; ok, bad: finished"""
        self.tone += 1
        self._set(tone=[self.tone, kind])

    def _log(self, text):
        self.state.log(f'load calibration: {text}')

    async def _main(self):
        self.requests, self.actions, self.codes = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        self.loop = asyncio.get_running_loop()
        while True:
            config = await self.requests.get()
            self.task = asyncio.create_task(self._one_board(config))
            try:
                await self.task
            except asyncio.CancelledError:
                self._log('stopped')
                self._set(phase='idle', title='Stopped', message='', note='')
            except Exception as e:   # whatever it is, the tab must not hang
                self._log(f'error: {type(e).__name__}: {e}')
                self._set(phase='failed', title='Failed', message=f'{type(e).__name__}: {e}', note='')
                self._tone('bad')
            self.task = None
            self._set(running=False, at=None, live=None, enter=None, back=False, redo=False, fail=False)

    async def _one_board(self, config):
        self._set(board=None, rows=None, at=None, live=None, settings={}, warnings=[], launches={}, traces={},
                  result=None,
                  note='', enter=None, back=False, redo=False, fail=False, title='', message='')
        ids, status, address = {}, '', None
        try:
            address = await self._connect()
            ids, status = await self._identify()
            while True:
                rows = await self._measure_all(config, address)
                settings, status = await self._save(rows)
                try:
                    launches = await self._launches(config)
                    break
                except CalibrateAgain:
                    self._log('calibrating again')
                    self.partial.pop(address)
                    self._set(settings={}, warnings=[], launches={}, traces={}, redo=False, fail=False)
            if config['clear_history']:
                await self.con.cmd('history clear')
            await self._finish(address, ids, status, 'PASS', rows, settings, launches)
        except Failed as e:
            load = self.state.data['load']
            await self._finish(address, ids, status, 'FAIL', load['rows'], load['settings'], load['launches'], str(e))
        except self._lost() as e:
            self._log(f'{ids.get("serial_mac") or address or "board"}: {e}')
            kept = address in self.partial
            self._set(phase='failed', title='Connection lost' if self.con else 'No Bluetooth', note='',
                      message=f'{e}. ' + ('Its readings are kept: press Enter to connect again and carry on.' if kept
                                          else 'Press Enter to try again.')
                              + (' Until then it stays in diag mode.' if self.diag else ''))
            self._tone('bad')
        finally:
            await self._disconnect()

    def _lost(self):
        return (self.link.LinkLost,)

    async def _disconnect(self):
        """Out of diag mode (it wouldn't measure launches in it), and off the link"""
        con, self.con = self.con, None
        if con is None:
            return
        if self.diag and not con.gone.is_set():
            try:
                await asyncio.wait_for(con.cmd('diag off'), CLEANUP_S)
            except (*self._lost(), asyncio.TimeoutError):
                self._log('could not take it out of diag mode: switch it off and on')
        self.diag = False
        await con.close()

    # ---- 1, 2: find it, and unlock its console

    async def _connect(self):
        tries = {}
        while True:
            found = await self._find()
            self.known.pop(found.address, None)
            self._set(phase='connecting', enter=None, note='', board={'address': found.address, 'rssi': found.rssi}, title='Connecting',
                      message=f'BX Tacho {found.address}, signal {found.rssi} dBm')
            con = self.link.BleConsole(found)
            self.con = con
            try:
                locked = await con.open()
                self._set(board={'address': con.info.get('address') or found.address, 'rssi': found.rssi,
                                 'firmware': con.info.get('version')})
                if locked:
                    await self._unlock(con)
                return found.address
            except self.link.InUse as e:   # connected there, so not advertising: heard again once let go
                self._log(f'{found.address}: {e}')
                self._tone('note')
                self._set(note=f'{found.address} was found, but {e}. Close that program (Chrome, if the web '
                               'app was used), then switch the board off and on.')
            except (*self._lost(), self.link.NoConsole) as e:
                # NoConsole too: tried again, and offered rather than hidden
                n = tries[found.address] = tries.get(found.address, 0) + 1
                self._log(f'{found.address}: {e}' + ('; left alone' if n == CONNECT_TRIES else ''))
                if n >= CONNECT_TRIES:
                    self.known[found.address] = f'{found.address} did not connect ({e})'
            await self._disconnect()
            await asyncio.sleep(RETRY_PAUSE_S)

    async def _find(self):
        """The first new board, or one known already if the user takes it"""
        heard = {}
        self._question(phase='scanning', board=None, enter=None, title='Looking for a BX Tacho',
                       message='Switch one on: the first that shows up is taken.')
        scan = asyncio.ensure_future(self.link.scan(set(self.known),
                                                    lambda f: heard.__setitem__(f.address, f)))
        offered = None
        start = time.monotonic()
        try:
            while True:
                await asyncio.wait({scan}, timeout=0.1)
                if scan.done():
                    return scan.result()
                near = list(heard.values())
                if offered is None and near and time.monotonic() - start > KNOWN_AFTER_S:
                    offered = max(near, key=lambda f: f.rssi)
                    self._question(enter='Calibrate it again', title='Only a board you had already',
                                   message=f'{self.known[offered.address]}. Press Enter to take it again, or switch '
                                           'on another one.')
                elif offered and self._take() == 'next':
                    return offered
        except Exception as e:   # bleak's differ by platform
            raise self.link.LinkLost(f'Bluetooth is not available on this PC: is it on? ({e})') from None
        finally:
            scan.cancel()         # and the scanner stopped, before connecting
            await asyncio.wait({scan})

    async def _unlock(self, con):
        self.code_refused.clear()
        note = ''
        while True:
            with self.lock:
                self.code_round += 1
                self.code_seen = (None, 0)
            self._set(phase='code', title='Show its display to the camera', note=note,
                      message='The BX Tacho with a 6-digit code on its display is the one connected.')
            code = await self._code(con)
            if code is None:              # about to expire: any wrong one brings a new one
                await con.unlock('-')
                note = ''
                continue
            if await con.unlock(code):
                self._log(f'unlocked with {code}')
                self._tone('step')
                self._set(note='')
                return
            self.code_refused.add(code)
            self._log(f'{code} was refused')
            note = f'{code} was wrong: reading the new code.'

    async def _code(self, con):
        """The code for the round now, or None when it's time for a new one"""
        end = time.monotonic() + CODE_REFRESH_S
        while True:
            get = asyncio.ensure_future(self.codes.get())
            gone = asyncio.ensure_future(con.gone.wait())
            try:
                await asyncio.wait({get, gone}, timeout=max(0, end - time.monotonic()),
                                   return_when=asyncio.FIRST_COMPLETED)
                if get.done():
                    code_round, code = get.result()
                    if code_round == self.code_round:
                        return code
                elif gone.done():
                    raise self.link.LinkLost('the Bluetooth connection dropped')
                else:
                    return None
            finally:
                get.cancel()
                gone.cancel()

    async def _identify(self):
        self._set(phase='saving', title='Reading the board', message='')
        text = await self.con.cmd('id')
        found = {k: p.search(text) for k, p in self.tool.ID_PATTERNS.items()}
        ids = {k: m.group(1) if m else None for k, m in found.items()}
        if not ids['serial_mac']:
            raise self.link.LinkLost('it did not answer `id`')
        if ids['unique_id'] == 'not programmed':
            ids['unique_id'] = None
        status = await self.con.cmd('status')
        version = self.tool.RE_FIRMWARE.search(status)
        ids['firmware'] = version.group(1) if version else None
        self._set(board={**self.state.data['load']['board'], 'serial': ids['serial_mac'],
                         'firmware': ids['firmware']})
        return ids, status

    # ---- 3, 4: measure

    def _take(self):
        """The answer to the question on the page, if there is one"""
        while not self.actions.empty():
            step, action = self.actions.get_nowait()
            if step == self.step:
                return action
        return None

    def _question(self, **show):
        self.step += 1
        self._set(step=self.step, **show)

    async def _readings(self, n):
        text = await self.con.cmd(f'load {n}')
        return [v for v in map(int, RE_READING.findall(text)) if v > ADC_ERROR_MV]

    async def _measure_all(self, config, address):
        await self.con.cmd('load led auto')
        if 'diag on' not in await self.con.cmd('diag on'):
            raise Failed('it did not go into diag mode')
        self.diag = True
        count = {c: config[c] for c in COLOURS}
        kept = self.partial.get(address)
        if kept and {c: len(kept[c]) for c in COLOURS} == count:
            rows = kept
            self._log('carrying on with the readings taken before')
        else:
            rows = {c: [{'empty': None, 'loaded': None} for _ in range(count[c])] for c in COLOURS}
        self.partial[address] = rows
        steps = [(c, n, what) for c in COLOURS for n in range(count[c]) for what in ('empty', 'loaded')]

        def missing():
            return next((i for i, (c, n, what) in enumerate(steps) if rows[c][n][what] is None), len(steps))

        at = missing()
        note = ''
        while at < len(steps):
            c, n, what = steps[at]
            row = rows[c][n]
            name = f'{c.capitalize()} launcher' + (f' {n + 1} of {count[c]}' if count[c] > 1 else '')
            self._question(phase='measure', enter='Measure', rows=rows, at=[c, n, what], live=None, note=note,
                           back=at > 0,
                           title=f'{name}: ' + ('no bey' if what == 'empty' else 'with a bey'),
                           message=(f'Put BX Tacho on the {name[0].lower() + name[1:]}, without a bey, and press Enter.'
                                    if what == 'empty' else 'Attach a bey and press Enter.'))
            action = None
            while action is None:
                live = await self._readings(1)
                self._set(live=live[0] if live else None)
                action = self._take()
            if action == 'back':
                at -= 1
                c, n, what = steps[at]
                rows[c][n][what] = None
                note = ''
                continue
            if action != 'next':
                continue
            self._set(message='Measuring: keep it still…', note='', enter=None, back=False)
            mv = await self._readings(SAMPLES)
            level = _round(sum(mv) / len(mv)) if mv else None
            note = self._refuse(what, row, mv, level)
            if note:
                self._tone('note')
                continue
            row[what] = level
            self._set(rows=rows)
            self._log(f'{c} launcher {n + 1} {what}: {level} mV ({min(mv)}-{max(mv)})')
            self._tone('step')
            if all(v is not None for r in rows[c] for v in r.values()):
                s = suggest(rows[c])
                if s['verdict'] == 'impossible':
                    # Their readings overlap: these launchers again, from the first
                    rows[c][:] = [{'empty': None, 'loaded': None} for _ in range(count[c])]
                    note = (f'No setting fits all {c} launchers: number {s["emax_at"] + 1} reads {s["emax"]} mV empty, '
                            f'number {s["lmin_at"] + 1} only {s["lmin"]} mV with a bey ({MIN_WINDOW_MV} mV apart '
                            'needed). Measure them again.')
                    self._log(note)
                    self._tone('note')
            at = missing()
        self._set(live=None, at=None, enter=None, back=False, note='')
        return rows

    @staticmethod
    def _refuse(what, row, mv, level):
        """Why these readings aren't taken, or ''"""
        if level is None:
            return 'No reading: press Enter to try again.'
        if max(mv) - min(mv) > MAX_SPREAD_MV:
            return f'The readings moved ({min(mv)} to {max(mv)} mV): keep it still and press Enter again.'
        if what == 'loaded' and level - row['empty'] < MIN_CONTRAST_MV:
            return (f'{level} mV is only {level - row["empty"]} mV above empty ({MIN_CONTRAST_MV} mV needed): '
                    'is the bey attached? Press Enter again, or measure the empty launcher again.')
        return ''

    async def _save(self, rows):
        self._set(phase='saving', title='Saving the calibration', message='')
        settings = {c: suggest(rows[c]) for c in COLOURS if rows[c]}
        for c, s in settings.items():
            for what in ('empty', 'loaded'):
                out = await self.con.cmd(f'cal load {c} {what} {s[what]}')
                if '(set)' not in out:
                    raise Failed(f'cal load {c} {what} {s[what]}: {out.strip()[:160] or "no answer"} '
                                 '(needs firmware 2.4.2 or later)')
        # Read back what it keeps
        status = await self.con.cmd('status')
        st = self.tool.parse_board_state(status)
        for c, s in settings.items():
            got = st.get(f'{c}_load_empty_mv'), st.get(f'{c}_load_loaded_mv')
            if got != (s['empty'], s['loaded']):
                raise Failed(f'{c}: it kept {got[0]} / {got[1]} mV instead of {s["empty"]} / {s["loaded"]} mV')
            self._log(f'{c}: saved {s["empty"]} / {s["loaded"]} mV (released below {s["released"]}, '
                      f'loaded above {s["loaded_at"]} mV)')
        warn = warnings(rows, settings)
        for w in warn:
            self._log(f'warning: {w}')
        self._set(settings=settings, warnings=warn)
        # ---- 5: back to measuring launches
        if 'diag off' not in await self.con.cmd('diag off'):
            raise Failed('it did not leave diag mode')
        self.diag = False
        return settings, status

    # ---- 6, 7: launch

    @staticmethod
    def _launch_seen(status):
        """What changes with each launch measured"""
        total, last = RE_TOTAL.search(status), RE_LAST.search(status)
        return total and total.group(1), last and last.group(0)

    async def _launches(self, config):
        launches = {}
        for c in LAUNCH_ORDER:
            if config[c]:
                launches[c] = await self._launch(c)
        return launches

    async def _launch(self, c):
        """A launch on colour `c` the user is content with, judging by its curve"""
        ask = {'phase': 'launch', 'at': [c, 0, 'launch'], 'fail': 'This board fails', 'redo': True}
        message = f'Attach a bey to a {c} launcher and launch it.'
        if c == 'white':
            message += ' Keep it attached until this page says white: that takes 3 seconds.'
        again = {**ask, 'title': f'Launch with a {c} launcher', 'message': message, 'enter': None}
        seen = self._launch_seen(await self.con.cmd('status'))
        self._question(**again, note='', live=None)
        got = None
        while True:
            await asyncio.sleep(LAUNCH_POLL_S)
            action = self._take()
            if action == 'fail':
                raise Failed(f'{c} launcher: launch curve not accepted' if got else f'no RPM on a {c} launcher')
            if action == 'redo':
                raise CalibrateAgain
            if action == 'next' and got:
                return got
            status = await self.con.cmd('status')
            launcher, load = RE_LAUNCHER.search(status), RE_LOAD.search(status)
            launcher = launcher and launcher.group(1)
            self._set(live={'launcher': launcher, 'loaded': bool(load) and load.group(1) == 'LOADED',
                            'mv': int(load.group(2)) if load else None})
            now = self._launch_seen(status)
            if now == seen:
                continue
            # A launch: also a second one, instead of answering for the first
            seen = now
            last = RE_LAST.search(status)
            rpm = int(last.group(1)) if last else 0
            trace = parse_trace(await self.con.cmd(f'launch {TRACE_EDGES}', TRACE_TIMEOUT_S))
            self._set(traces={**self.state.data['load']['traces'], c: {'rpm': rpm, **trace}})
            if 0 < rpm <= MAX_LAUNCH_RPM and launcher == c:
                got = {'rpm': rpm, 'revs': int(last.group(3)), 'ms': int(last.group(4)), 'trace': trace}
                self._log(f'{c} launcher: {rpm} rpm, {got["revs"]} revolutions, release '
                          + (f'at {trace["release"]} ms' if trace['release'] is not None else 'not seen')
                          + f', {len(trace["dropped"])} edges dropped')
                self._set(launches={**self.state.data['load']['launches'], c: got})
                self._question(**{**ask, 'title': f'{rpm} rpm: does the curve look right?', 'enter': 'Looks good',
                                  'message': 'Press Enter if it does. To try once more, just launch again.'}, note='')
                self._tone('step')
                continue
            got = None
            if rpm <= 0:
                note = 'A launch without an RPM: try again.'
            elif rpm > MAX_LAUNCH_RPM:
                self._log(f'{c} launcher: {rpm} rpm is impossible, not taken')
                note = (f'{rpm} rpm is impossible (over {MAX_LAUNCH_RPM}): the RPM sensor saw false edges. Launch '
                        'again; if it keeps happening, this board fails.')
            else:
                self._log(f'{rpm} rpm, but as a {launcher} launcher')
                note = (f'{rpm} rpm, but BX Tacho took it for a {launcher} launcher. '
                        + ('Keep the bey attached for 3 seconds before launching.' if c == 'white'
                           else 'Take it off the launcher for a moment, then try again.'))
            shown = self.state.data['load']['launches']
            self._question(**again, note=note, launches={k: v for k, v in shown.items() if k != c})
            self._tone('note')

    async def _finish(self, address, ids, status, result, rows, settings, launches, why=None):
        await self._disconnect()
        self.partial.pop(address, None)
        self.known[address] = (f'BX Tacho {ids["serial_mac"]} was done already ({result})' if ids.get('serial_mac')
                               else f'BX Tacho {address} was tried already')
        detail = {'rows': rows, 'settings': settings, 'launches': launches, 'reason': why}
        problem = self.record(ids, status, result, detail)
        self._log(f'{ids.get("serial_mac")}: {result}' + (f' ({why})' if why else ''))
        if problem:
            self._log(f'not recorded: {problem}')
        ok = result == 'PASS'
        load = self.state.data['load']
        self._set(phase='done' if ok else 'failed', result=result, title='Done' if ok else 'Failed',
                  message=(f'{why}. ' if why else '') + 'Switch it off. Press Enter for the next board.',
                  note=f'Not recorded: {problem}' if problem else '',
                  session_count=load['session_count'] + (1 if ok else 0))
        self._tone('ok' if ok else 'bad')


def initial():
    """state.data['load'] at the start"""
    return {
        'running': False,
        'phase': 'idle',              # idle | scanning | connecting | code | measure | saving | launch | done | failed
        'missing': MISSING, 'camera_missing': CAMERA_MISSING,
        'step': 0,                    # the question on the page now
        'title': '', 'message': '', 'note': '',
        'enter': None,                # what Enter does, while a question waits for it
        'back': False, 'redo': False, 'fail': False,   # which other answers it takes (fail: its button's text)
        'config': {**DEFAULT_LAUNCHERS, 'clear_history': False},
        'board': None,                # address, rssi, serial, firmware
        'rows': None,                 # {white: [{empty, loaded}], black: [...]} in mV
        'at': None,                   # [colour, launcher, empty | loaded | launch]: being done
        'live': None,                 # the reading now, or while launching {launcher, loaded, mv}
        'settings': {}, 'warnings': [], 'launches': {}, 'result': None,
        'traces': {},                 # the last launch on each colour, for its curve: rpm, and parse_trace()
        'limits': {'black_span_mv': BLACK_SPAN_MIN_MV, 'rpm': MAX_LAUNCH_RPM},
        'session_count': 0,
        'tone': [0, None],
    }
