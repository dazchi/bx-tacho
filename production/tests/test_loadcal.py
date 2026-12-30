# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Darren Chi
"""Tests of the Load calibration tab without a board: python -m unittest discover -s tests
(in production/, with the packages of requirements.txt)"""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]

import cv2

import boarddb
import bx_production as tool
import fakeboard
import loadcal
import oledcode

FW = {'image': 'x', 'version': 'v2.5.0', 'sha': '0', 'source': 'file', 'label': 'test', 'update_error': None}
WAIT_S = 10
# What each launcher reads: (empty, loaded)
LAUNCHERS = {'white': [(490, 690)], 'black': [(100, 200), (110, 190)]}


class Suggest(unittest.TestCase):
    """The same results as web/js/calguide.js (checked with it)"""

    def test_one_launcher_keeps_its_levels(self):
        s = loadcal.suggest([{'empty': 490, 'loaded': 690}])
        self.assertEqual((s['verdict'], s['empty'], s['loaded'], s['released'], s['loaded_at']), ('ok', 490, 690, 570, 670))

    def test_two_launchers_split_the_room_in_thirds(self):
        s = loadcal.suggest([{'empty': 90, 'loaded': 190}, {'empty': 100, 'loaded': 180}])
        self.assertEqual((s['empty'], s['loaded'], s['released'], s['loaded_at']), (105, 158, 126, 153))

    def test_little_room(self):
        s = loadcal.suggest([{'empty': 100, 'loaded': 150}, {'empty': 125, 'loaded': 200}, {'empty': 90, 'loaded': 148}])
        self.assertEqual((s['verdict'], s['empty'], s['loaded']), ('tight', 120, 145))

    def test_no_room(self):
        s = loadcal.suggest([{'empty': 100, 'loaded': 150}, {'empty': 130, 'loaded': 200}])
        self.assertEqual((s['verdict'], s['emax_at'], s['lmin_at'], s['w']), ('impossible', 1, 0, 20))


class Warnings(unittest.TestCase):
    @staticmethod
    def warned(*black):
        rows = {'white': [], 'black': [{'empty': e, 'loaded': l} for e, l in black]}
        return [w for w in loadcal.warnings(rows, {'black': loadcal.suggest(rows['black'])}) if 'a bey changes' in w]

    def test_launchers_that_differ_are_not_the_boards_fault(self):
        self.assertEqual(self.warned((77, 162), (104, 179)), [])      # saved as 108 / 147: 39 mV

    def test_a_weak_sensor(self):
        self.assertEqual(len(self.warned((90, 149), (100, 160))), 1)  # 59 and 60 mV
        self.assertIn('launcher 1', self.warned((90, 149), (100, 160))[0])


class Trace(unittest.TestCase):
    def test_reads_what_the_firmware_prints(self):
        text = ('5 edges (showing 4), 1 edge(s)/rev, release not seen by the load sensor, 1 edge(s) dropped by the filter\n'
                '  #   t (ms)  interval (us)  rpm (1 rev)\n'
                '  0     0.0\n'
                '  1    20.0          20000         3000\n'
                '       21.5   -- dropped (max rpm)\n'
                '  2    35.0          15000         4000\n'
                '  3    47.0          12000         5000\n')
        self.assertEqual(loadcal.parse_trace(text), {'points': [[20.0, 3000], [35.0, 4000], [47.0, 5000]],
                                                     'release': None, 'dropped': [21.5], 'cut': True})

    def test_two_edges_a_revolution(self):
        text = ('4 edges (showing 4), 2 edge(s)/rev, release at +18.3 ms, 0 edge(s) dropped by the filter\n'
                '  0     0.0\n  1    10.0          10000\n  2    20.0          10000         3000\n'
                '  3    28.0           8000         3333\n')
        self.assertEqual(loadcal.parse_trace(text)['points'], [[20.0, 3000], [28.0, 3333]])

    def test_no_launch(self):
        self.assertEqual(loadcal.parse_trace('No finished launch yet.\n')['points'], [])


class CodePicture(unittest.TestCase):
    def test_reads_codes(self):
        for code in ('123456', '789012', '000000', '666999', '404040'):
            for scale in (2, 3, 6):
                r = oledcode.read(fakeboard.code_picture(code, scale=scale))
                self.assertEqual(r and r.code, code, f'scale {scale}')

    def test_reads_upside_down(self):
        self.assertEqual(oledcode.read(fakeboard.code_picture('123457', turned=True)).code, '123457')

    def test_nothing_to_read(self):
        self.assertIsNone(oledcode.read(fakeboard.code_picture('      ')))
        with self.assertRaises(ValueError):
            oledcode.read_jpeg(b'not a picture')


class Calibration(unittest.TestCase):
    """The whole tab, with a user who does what the page says"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Path(self.dir.name) / 'test.db'
        boarddb.init(self.db)
        self.state = tool.State(FW, self.db)
        self.state.update(mode='load')
        self.cal = loadcal.LoadCal(self.state, tool, tool.record_load_cal(self.state, self.db))
        self.was = loadcal.LAUNCH_POLL_S, loadcal.RETRY_PAUSE_S, loadcal.KNOWN_AFTER_S
        loadcal.LAUNCH_POLL_S = loadcal.RETRY_PAUSE_S = 0.02
        loadcal.KNOWN_AFTER_S = 0.2
        threading.Thread(target=self.cal.run, daemon=True).start()
        self.until(lambda: self.cal.loop, 'the thread')

    def tearDown(self):
        self.cal.stop(wait=WAIT_S)
        loadcal.LAUNCH_POLL_S, loadcal.RETRY_PAUSE_S, loadcal.KNOWN_AFTER_S = self.was
        self.dir.cleanup()

    @property
    def load(self):
        return self.state.data['load']

    def until(self, ready, what):
        end = time.time() + WAIT_S
        while not ready():
            if time.time() > end:
                self.fail(f'waited for {what}: {self.load}')
            time.sleep(0.002)

    def start(self, **counts):
        self.until(lambda: not self.load['running'], 'the board before')
        self.assertIsNone(self.cal.start(**({'white': 1, 'black': 2, 'clear_history': False} | counts)))

    def show_code(self, board):
        """The camera sees the display until it's unlocked"""
        self.until(lambda: board.code and self.load['phase'] == 'code', 'the code')
        end = time.time() + WAIT_S
        while not board.unlocked and time.time() < end:
            if board.code:
                self.cal.frame(cv2.imencode('.jpg', fakeboard.code_picture(board.code))[1].tobytes())
        self.assertTrue(board.unlocked, 'never unlocked')

    def asked(self, *at):
        self.until(lambda: self.load['at'] == list(at) and self.load['enter'], at)

    def answer(self, action='next'):
        step = self.load['step']
        self.cal.act(step, action)
        self.until(lambda: self.load['step'] != step or self.load['phase'] != 'measure', 'the next question')

    def measure(self, board, launchers=LAUNCHERS):
        for c in loadcal.COLOURS:
            for n, levels in enumerate(launchers.get(c, [])):
                for what, mv in zip(('empty', 'loaded'), levels):
                    self.asked(c, n, what)
                    board.level = mv
                    self.answer()

    def launch(self, board, colour, rpm=5400, as_=None):
        self.until(lambda: self.load['phase'] == 'launch' and self.load['at'][0] == colour, f'the {colour} launch')
        board.launch(rpm, as_ or colour)

    def accept(self):
        """The curve looks right"""
        self.until(lambda: self.load['phase'] == 'launch' and self.load['enter'], 'the curve')
        colour = self.load['at'][0]
        self.cal.act(self.load['step'], 'next')
        self.until(lambda: not self.load['at'] or self.load['at'][0] != colour, 'the next step')

    def finished(self, phase):
        self.until(lambda: not self.load['running'], 'the end')
        self.assertEqual(self.load['phase'], phase, self.load)

    def row(self):
        return boarddb.rows(self.db)[0]

    def test_a_board_from_start_to_end(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start(clear_history=True)
            self.show_code(board)
            self.measure(board)
            self.assertEqual(board.level, 190)
            self.launch(board, 'black', 5400)
            self.accept()
            self.launch(board, 'white', 6100)
            self.accept()
            self.finished('done')
        self.assertEqual(board.mode, 'run')
        self.assertFalse(board.client.connected)
        self.assertEqual(board.shots, [])                       # clear_history
        self.assertAlmostEqual(board.cal['white'][0], 490, delta=3)
        self.assertAlmostEqual(board.cal['black'][0], 115, delta=3)   # 110 + 80 / 15
        row = self.row()
        self.assertEqual((row['serial_mac'], row['load_cal_result'], row['firmware']), (board.serial, 'PASS', 'v2.5.0'))
        self.assertEqual([row['black_load_empty_mv'], row['black_load_loaded_mv']], board.cal['black'])
        self.assertIn('"rpm": 6100', row['load_cal_detail'])

    def test_a_wrong_code_brings_a_new_one(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start()
            self.until(lambda: board.code and self.load['phase'] == 'code', 'the code')
            first = board.code
            self.assertIsNone(self.cal.enter_code('000000' if first != '000000' else '111111'))
            self.until(lambda: 'wrong' in self.load['note'], 'the refusal')
            self.assertNotEqual(board.code, first)
            self.assertIsNone(self.cal.enter_code(f'{board.code[:3]} {board.code[3:]}'))   # typed
            self.asked('white', 0, 'empty')

    def test_no_bey_and_moving_readings_are_not_taken(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.show_code(board)
            self.asked('black', 0, 'empty')
            board.level, board.swing = 100, 60
            self.answer()
            self.assertIn('moved', self.load['note'])
            self.asked('black', 0, 'empty')
            board.swing = 0
            self.answer()
            self.asked('black', 0, 'loaded')                    # Enter without attaching a bey
            self.answer()
            self.assertIn('is the bey attached', self.load['note'])
            self.asked('black', 0, 'loaded')
            self.answer('back')
            self.asked('black', 0, 'empty')
            self.assertIsNone(self.load['rows']['black'][0]['empty'])

    def test_launchers_no_setting_fits_are_measured_again(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start(white=0)
            self.show_code(board)
            self.measure(board, {'black': [(100, 150), (140, 200)]})
            self.asked('black', 0, 'empty')
            self.assertIn('No setting fits', self.load['note'])
            self.measure(board, {'black': LAUNCHERS['black']})
            self.launch(board, 'black')
            self.accept()
            self.finished('done')

    def test_an_old_answer_does_not_skip_a_step(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start()
            self.show_code(board)
            self.asked('white', 0, 'empty')
            board.level = 490
            step = self.load['step']
            for _ in range(3):                                  # Enter pressed three times
                self.cal.act(step, 'next')
            self.asked('white', 0, 'loaded')
            time.sleep(0.2)
            self.assertEqual(self.load['at'], ['white', 0, 'loaded'])

    def test_a_lost_connection_keeps_the_readings(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start()
            self.show_code(board)
            self.asked('white', 0, 'empty')
            board.level = 490
            self.answer()
            self.asked('white', 0, 'loaded')
            self.cal._call(board.client.drop)
            self.finished('failed')
            self.assertIn('kept', self.load['message'])
            self.start()
            self.show_code(board)
            self.asked('white', 0, 'loaded')                    # carries on there

    def test_a_launch_on_the_wrong_launcher_does_not_count(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start(black=0)
            self.show_code(board)
            self.measure(board, {'white': LAUNCHERS['white']})
            self.launch(board, 'white', as_='black')
            self.until(lambda: 'took it for a black' in self.load['note'], 'the note')
            self.assertNotIn('white', self.load['launches'])
            self.launch(board, 'white', 6000)
            self.accept()
            self.finished('done')
            self.assertEqual(self.load['launches']['white']['rpm'], 6000)

    def test_an_impossible_rpm_is_not_taken(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.show_code(board)
            self.measure(board, {'black': [(100, 200)]})
            self.launch(board, 'black', 24539)
            self.until(lambda: 'impossible' in self.load['note'], 'the note')
            self.assertIsNone(self.load['enter'])               # can't be accepted
            self.assertEqual(self.load['launches'], {})
            self.assertEqual(self.load['traces']['black']['rpm'], 24539)
            self.launch(board, 'black', 5400)
            self.accept()
            self.finished('done')
        self.assertNotIn('24539', self.row()['load_cal_detail'])

    def test_no_rpm_fails_the_board(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.show_code(board)
            self.measure(board, {'black': [(100, 200)]})
            self.until(lambda: self.load['fail'], 'the launch')
            self.cal.act(self.load['step'], 'fail')
            self.finished('failed')
        self.assertEqual(self.row()['load_cal_result'], 'FAIL')
        self.assertIn('no RPM', self.row()['load_cal_detail'])

    def test_the_curve_can_be_refused_or_launched_again(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.show_code(board)
            self.measure(board, {'black': [(100, 200)]})
            self.launch(board, 'black', 3000)
            self.until(lambda: self.load['enter'], 'the curve')
            trace = self.load['traces']['black']
            self.assertEqual((len(trace['points']), trace['release'], trace['dropped'], trace['cut']),
                             (30, 150.0, [190.2], False))
            self.assertAlmostEqual(max(p[1] for p in trace['points']), 3000, delta=150)
            step = self.load['step']
            board.launch(5000)                                  # not content: once more
            self.until(lambda: self.load['step'] != step, 'the second curve')
            self.assertEqual(self.load['launches']['black']['rpm'], 5000)
            self.cal.act(step, 'next')                          # meant for the first one: too late
            time.sleep(0.2)
            self.assertTrue(self.load['running'])
            self.cal.act(self.load['step'], 'fail')
            self.finished('failed')
        self.assertIn('curve not accepted', self.row()['load_cal_detail'])

    def test_a_calibration_it_does_not_keep_fails_the_board(self):
        board = fakeboard.FakeBoard()
        board.keep = False
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.show_code(board)
            self.measure(board, {'black': [(120, 230)]})
            self.finished('failed')
        self.assertIn('instead of', self.load['message'])
        self.assertEqual(board.mode, 'run')

    def test_stop_leaves_diag_mode(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start()
            self.show_code(board)
            self.asked('white', 0, 'empty')
            self.assertEqual(board.mode, 'diag')
            self.assertEqual(tool.set_mode(self.state, 'flash'), 'a load calibration is running: stop it first')
            self.cal.stop(wait=WAIT_S)
            self.finished('idle')
            self.assertEqual(board.mode, 'run')
            self.assertFalse(board.client.connected)
            self.assertIsNone(tool.set_mode(self.state, 'flash'))

    def test_takes_the_next_board_and_not_others(self):
        battle_pass = fakeboard.FakeBoard('BP', '00:00:00:00:00:01', console=False)
        first = fakeboard.FakeBoard()
        second = fakeboard.FakeBoard('20D5C2000011', '20:D5:C2:00:00:13', uid='0' * 31 + '2')
        with fakeboard.installed(battle_pass, first, second):
            for board in (first, second):
                self.start(white=0, black=1)
                self.show_code(board)
                self.measure(board, {'black': [(100, 200)]})
                self.launch(board, 'black')
                self.accept()
                self.finished('done')
        self.assertEqual({r['serial_mac'] for r in boarddb.rows(self.db)}, {first.serial, second.serial})
        self.assertEqual(self.load['session_count'], 2)

    def test_a_board_done_already_is_offered_again(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            for levels in ((100, 200), (120, 230)):
                self.start(white=0, black=1)
                if self.load['session_count']:
                    self.until(lambda: self.load['phase'] == 'scanning' and self.load['enter'], 'the offer')
                    self.assertIn(board.serial, self.load['message'])
                    self.assertIsNone(board.code)               # not taken by itself
                    self.cal.act(self.load['step'], 'next')
                self.show_code(board)
                self.measure(board, {'black': [levels]})
                self.launch(board, 'black')
                self.accept()
                self.finished('done')
        self.assertAlmostEqual(board.cal['black'][0], 120, delta=3)

    def test_a_board_that_did_not_connect_is_offered_again(self):
        board = fakeboard.FakeBoard()
        connect = fakeboard.FakeClient.connect

        async def refuse(client):
            raise fakeboard.blecon.BleakError('unreachable')
        with fakeboard.installed(board):
            fakeboard.FakeClient.connect = refuse
            try:
                self.start(white=0, black=1)
                self.until(lambda: self.load['phase'] == 'scanning' and self.load['enter'], 'the offer')
            finally:
                fakeboard.FakeClient.connect = connect
            self.assertIn('did not connect', self.load['message'])
            self.cal.act(self.load['step'], 'next')
            self.show_code(board)
            self.asked('black', 0, 'empty')

    def test_services_partly_listed_once_is_tried_again(self):
        board = fakeboard.FakeBoard()
        board.partly_listed = 1
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.show_code(board)
            self.asked('black', 0, 'empty')

    def test_a_board_open_in_another_program_is_taken_once_free(self):
        board = fakeboard.FakeBoard()
        board.held = True
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.until(lambda: 'another program' in self.load['note'], 'the note')
            board.held = False
            self.show_code(board)
            self.assertEqual(self.load['note'], '')
            self.asked('black', 0, 'empty')

    def test_a_board_without_the_console_is_offered_not_hidden(self):
        board = fakeboard.FakeBoard()
        board.partly_listed = loadcal.CONNECT_TRIES
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.until(lambda: self.load['phase'] == 'scanning' and self.load['enter'], 'the offer')
            self.assertIn('no console over Bluetooth', self.load['message'])
            self.cal.act(self.load['step'], 'next')
            self.show_code(board)
            self.asked('black', 0, 'empty')

    def test_calibrate_again_while_launching(self):
        board = fakeboard.FakeBoard()
        with fakeboard.installed(board):
            self.start(white=0, black=1)
            self.show_code(board)
            for levels, launched in (((100, 200), False), ((110, 210), True), ((130, 240), None)):
                self.measure(board, {'black': [levels]})
                self.until(lambda: self.load['redo'], 'the launch')
                self.assertEqual(board.mode, 'run')
                if launched is None:
                    break
                if launched:                                    # also when a curve is shown already
                    self.launch(board, 'black')
                    self.until(lambda: self.load['enter'], 'the curve')
                self.cal.act(self.load['step'], 'redo')
                self.asked('black', 0, 'empty')
                self.assertEqual(board.mode, 'diag')
                self.assertEqual((self.load['launches'], self.load['traces']), ({}, {}))
            self.launch(board, 'black')
            self.accept()
            self.finished('done')
        self.assertAlmostEqual(self.row()['black_load_empty_mv'], 130, delta=3)

    def test_a_flash_clears_it(self):
        ids = {'unique_id': 'A' * 32, 'serial_mac': '20D5C2000001'}
        boarddb.save_load_cal(self.db, ids, 'PASS', {})
        self.assertEqual(self.row()['load_cal_result'], 'PASS')
        boarddb.save_flash(self.db, ids, 'v2.5.0', '0', 'COM1')
        self.assertIsNone(self.row()['load_cal_result'])


if __name__ == '__main__':
    unittest.main()
