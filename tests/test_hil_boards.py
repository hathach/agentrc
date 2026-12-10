"""skills/hil/scripts/hil_boards.py: the farm's board registry gives each roster entry its
board's flasher by probe serial. The shipped registry validates, a probe matches exactly, and
a registered board's own flasher, an unknown probe, an entry with neither, or a bench board
claiming a registered probe are refused. Its `dev_attached` reaches the resolved entry's top
level; a roster's own copy is compared and warned about, never refused, during the migration.
Its `debug` route does too; a roster's own that differs is refused as drift, an equal one warned about.
Every shipped `flasher_recover` records its hardware demonstration in its `note`."""
import contextlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, tmpdir  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'skills' / 'hil' / 'scripts' / 'hil_boards.py'

spec = importlib.util.spec_from_file_location('agentrc_hil_boards', SCRIPT)
hb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hb)

JLINK = {'name': 'jlink', 'args': '-device MK64FN1M0xxx12'}
RECOVER = {'name': 'openocd', 'args': '-f interface/jlink.cfg -f target/k60.cfg'}
OPENOCD = {'name': 'openocd', 'vid_pid': '0x2e8a 0x000c', 'args': '-f x.cfg'}
REG = {'boards': {
    '000621000000': {'name': 'k64f', 'flasher': JLINK, 'flasher_recover': RECOVER},
    'E661': {'name': 'max32', 'flasher': OPENOCD},
}}


def setUpModule():
    guard_survivors(__name__)


class Base(unittest.TestCase):
    def registry(self, doc):
        path = tmpdir(self) / 'boards.json'
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return str(path)


DATE = r'\d{4}-\d{2}-\d{2}'
# a span where the evidence dates its runs only as a set
DEMONSTRATED = re.compile(rf'(reset and reflash|reset only), demonstrated on [\w.-]+ {DATE}(\.\.{DATE})? '
                          r'\([\w.-]+/[\w.-]+#\d+\)')

def undemonstrated(boards) -> list:
    """Names of the `flasher_recover` entries whose `note` does not record their demonstration."""
    return [e['name'] for e in boards.values() if 'flasher_recover' in e
            and not DEMONSTRATED.fullmatch(str(e['flasher_recover'].get('note', '')).strip())]


class Shipped(Base):
    def test_it_validates(self):
        self.assertGreater(len(hb.registry()), 30)
        self.assertTrue(any('dev_attached' in e for e in hb.registry().values()))

    def test_every_recover_entry_records_its_hardware_demonstration(self):
        # a recovery flasher arms in-run wedge recovery, so it ships only once it worked on the board's rig
        self.assertEqual(undemonstrated(hb.registry()), [])

    def test_a_missing_blank_or_unshaped_note_is_undemonstrated(self):
        good = 'reset only, demonstrated on ci.lan 2026-10-17 (hathach/tinyusb#4240)'
        boards = {str(i): {'name': f'b{i}', 'flasher': JLINK, 'flasher_recover': {**RECOVER, **extra}}
                  for i, extra in enumerate(({}, {'note': ''}, {'note': '   '}, {'note': 'works'},
                                             {'note': 'reset, demonstrated on ci.lan 2026-10-17 (#4240)'},
                                             {'note': good}, {'note': good.replace('reset only', 'reset and reflash')},
                                             {'note': good.replace('2026-10-17', '2026-08-17..2026-09-22')}))}
        boards['x'] = {'name': 'jlink only', 'flasher': JLINK}
        self.assertEqual(undemonstrated(boards), ['b0', 'b1', 'b2', 'b3', 'b4'])


# ci.lan's ESP group (hathach/agentrc#607): probe -> lock name
ESP_GROUP = {'60:55:F9:F9:91:2C': 'adafruit_metro_esp32p4', '30:ED:A0:E0:C9:02': 'espressif_p4_function_ev',
             '30:ED:A0:F4:0A:94': 'espressif_s31_function_core', '30:ED:A0:F3:FE:04': 'espressif_s31_korvo_1',
             '86666369': 'adafruit_metro_esp32s3', '3ea619acd1cdeb11a0a0b806e93fd3f1': 'espressif_s3_devkitm'}


class ShippedEspGroup(unittest.TestCase):
    def test_each_probe_resolves_to_its_board(self):
        roster = {'boards': [{'name': f'b{i}', 'uid': f'U{i}', 'probe': p} for i, p in enumerate(ESP_GROUP)]}
        for entry, out in zip(roster['boards'], hb.resolve_roster(roster)['boards']):
            with self.subTest(entry['probe']):
                self.assertEqual(hb.lock_name(entry), ESP_GROUP[entry['probe']])
                self.assertEqual(out['flasher']['uid'], entry['probe'])

    def test_the_retired_esp_wiring_is_gone(self):
        self.assertNotIn('4ea4f48f6bc3ee11bbb9d00f9e1b1c54', hb.registry())


# ci.lan's ST-LINK boards flash through openocd: STM32_Programmer_CLI 2.23.0 given one ST-LINK's
# sn= drove another on a host with both a V2-1 and a V3 (hfp, 2026-12-10)
STLINK_GROUP = {'004C00343137510F39383538': ('stm32h743nucleo', 'stm32h7x'),
                '066FFF495087534867063844': ('stm32g0b1nucleo', 'stm32g0x'),
                '0668FF575457657187061314': ('stm32u083nucleo', 'stm32u0x')}


class ShippedStlinkGroup(unittest.TestCase):
    def test_each_probe_flashes_its_board_through_openocd(self):
        roster = {'boards': [{'name': f'b{i}', 'uid': f'U{i}', 'probe': p} for i, p in enumerate(STLINK_GROUP)]}
        for entry, out in zip(roster['boards'], hb.resolve_roster(roster)['boards']):
            name, target = STLINK_GROUP[entry['probe']]
            with self.subTest(name):
                self.assertEqual(hb.lock_name(entry), name)
                self.assertEqual(out['flasher'], {'name': 'openocd', 'uid': entry['probe'],
                                                  'args': f'-f interface/stlink.cfg -f target/{target}.cfg'})


class Resolve(Base):
    def setUp(self):
        self.path = self.registry(REG)

    def test_a_registered_board_gets_its_flashers_in_a_new_dict(self):
        entry = {'name': 'frdm_k64f', 'uid': 'AAAA', 'probe': '000621000000', 'tests': {'device': True}}
        out = hb.resolve(entry, self.path)
        self.assertEqual(out, {**entry, 'flasher': {**JLINK, 'uid': '000621000000'}, 'flasher_recover': RECOVER})
        out['flasher_recover']['args'] = 'x'
        self.assertEqual(hb.resolve(entry, self.path)['flasher_recover'], RECOVER)
        self.assertNotIn('flasher', entry)

    def test_the_uid_is_the_rosters_own(self):
        for uid in ('BBBB', 'BBBB0000'):
            out = hb.resolve({'name': 'm', 'uid': uid, 'probe': 'E661'}, self.path)
            self.assertEqual((out['uid'], out['flasher']), (uid, {**OPENOCD, 'uid': 'E661'}))

    def test_a_probe_matches_exactly(self):
        hb.resolve({'name': 'm', 'uid': 'M', 'probe': 'E661'}, self.path)['flasher']['args'] = 'x'
        self.assertEqual(hb.registry(self.path)['E661']['flasher'], OPENOCD)
        for probe in ('e661', '621000000', 'E6610', 1):
            with self.subTest(probe), self.assertRaisesRegex(ValueError, 'is not in agentrc'):
                hb.resolve({'name': 'm', 'uid': 'M', 'probe': probe}, self.path)

    def test_a_registered_board_with_its_own_flasher_is_refused(self):
        for extra in ({'flasher': {**JLINK, 'uid': '000621000000'}}, {'flasher_recover': RECOVER}):
            with self.subTest(extra), self.assertRaisesRegex(ValueError, 'drop them from the roster'):
                hb.resolve({'name': 'k', 'uid': 'K', 'probe': '000621000000', **extra}, self.path)

    def test_an_unregistered_bench_board_keeps_its_own(self):
        bench = {'name': 'bench', 'uid': 'CCCC', 'flasher': {'name': 'stlink', 'uid': '0673'}}
        self.assertEqual(hb.resolve(bench, self.path), bench)

    def test_an_entry_with_neither_probe_nor_flasher_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'bench: board CCCC names neither a registered probe nor a flasher'):
            hb.resolve({'name': 'bench', 'uid': 'CCCC'}, self.path)

    def test_a_bench_board_on_a_registered_probe_is_refused(self):
        for probe, key in (('000621000000', '000621000000'), ('621000000', '000621000000'), ('e661', 'E661')):
            with self.subTest(probe), self.assertRaisesRegex(ValueError, f'is registered .*"probe": "{key}"'):
                hb.resolve({'name': 'b', 'uid': 'CCCC', 'flasher': {'name': 'jlink', 'uid': probe}}, self.path)

    def test_a_malformed_bench_flasher_or_entry_is_refused(self):
        for entry, why in (({'name': 'b', 'uid': 'C', 'flasher': {'name': 'jtag', 'uid': '1'}}, 'name'),
                           ({'name': 'b', 'uid': 'C', 'flasher': {'name': 'jlink'}}, 'no uid'),
                           ({'name': 'b', 'uid': 'C', 'flasher': {'name': 'jlink', 'uid': '1', 'verify': 1}},
                            'verify'),
                           ({'name': 'b', 'uid': 'C', 'flasher': {'name': 'jlink', 'uid': '1'},
                             'flasher_recover': {'name': 'openocd', 'uid': '1'}}, 'unknown key'),
                           ({'name': 'b', 'uid': 'C', 'flasher': {'name': 'openocd', 'uid': '1',
                                                                  'vid_pid': '2e8a:000c'}}, 'vid_pid'),
                           ({'name': 'b', 'uid': 'C', 'flasher': {'name': 'openocd', 'uid': '1'},
                             'flasher_recover': {'name': 'openocd', 'vid_pid': '0x2e8a 0x000c\nshutdown'}}, 'vid_pid'),
                           ({'name': 'b', 'flasher': {'name': 'jlink', 'uid': '1'}}, 'no uid'),
                           ({'name': 'b', 'uid': ' ', 'probe': 'E661'}, 'no uid')):
            with self.subTest(entry), self.assertRaisesRegex(ValueError, why):
                hb.resolve(entry, self.path)

    def test_the_wch_dev_pc_flashers_resolve_as_tinyusb_rosters_spell_them(self):
        hydra = {'name': 'hydrausb3_v1', 'flasher': {
            'name': 'openocd', 'uid': 'D3008F0657DB', 'args': '-f target/wch-riscv.cfg', 'verify': False,
            'args_program': '-c "halt" -c "reg dcsr 0x40000003" -c "resume" -c "riscv dmi_write 0x10 0"'}}
        nano = {'name': 'nanoch32h417', 'flasher': {'name': 'wch_uart_loader', 'uid': 'E8E68F066EEE', 'args': ''}}
        bare = {'name': 'nano2', 'flasher': {'name': 'wch_uart_loader', 'uid': 'E8E68F066EEF'}}
        for entry in (hydra, nano, bare):
            entry['uid'] = 'U'
            self.assertEqual(hb.resolve(entry, self.path), entry)

    def test_the_wch_flasher_forms_go_no_wider(self):
        for flasher, why in (({'name': 'openocd', 'uid': '1', 'args_program': ''}, 'args_program must be a non-empty'),
                             ({'name': 'openocd', 'uid': '1', 'args_program': ' '}, 'args_program must be a non-empty'),
                             ({'name': 'openocd', 'uid': '1', 'args_program': ['-c', 'halt']}, 'args_program must'),
                             ({'name': 'jlink', 'uid': '1', 'args_program': '-c halt'}, "args_program is openocd's"),
                             ({'name': 'openocd_esp', 'uid': '1', 'args_program': '-c x'}, "args_program is openocd's"),
                             ({'name': 'wch_uart_loader', 'uid': '1', 'args': '--baud 1'}, 'args must be ""'),
                             ({'name': 'wch_uart_loader', 'args': ''}, 'no uid'),
                             ({'name': 'openocd', 'uid': '1', 'args': ''}, 'args must be a non-empty'),
                             ({'name': 'wch_uart_loader', 'uid': '1', 'args_prog': 'x'}, 'unknown key'),
                             ({'name': 'wch_link', 'uid': '1'}, 'is none of')):
            with self.subTest(flasher), self.assertRaisesRegex(ValueError, why):
                hb.resolve({'name': 'b', 'uid': 'C', 'flasher': flasher}, self.path)

    def test_a_roster_resolves_both_lists_and_names_every_problem(self):
        roster = {'boards': [{'name': 'a', 'uid': 'A', 'probe': '000621000000'}],
                  'boards-skip': [{'name': 'b', 'uid': 'B', 'probe': 'E661'}],
                  'other': 1}
        out = hb.resolve_roster(roster, self.path)
        self.assertEqual(out['boards'][0]['flasher'], {**JLINK, 'uid': '000621000000'})
        self.assertEqual(out['boards-skip'][0]['flasher']['uid'], 'E661')
        self.assertEqual(out['other'], 1)
        with self.assertRaises(ValueError) as cm:
            hb.resolve_roster({'boards': [{'name': 'x', 'uid': 'X', 'probe': 'X1'},
                                          {'name': 'y', 'uid': 'Y', 'probe': 'E661', 'flasher': OPENOCD}]}, self.path)
        self.assertIn("x: probe 'X1' is not in", str(cm.exception))
        self.assertIn('y: flasher of probe E661', str(cm.exception))


class Identity(Base):
    """Every board is identified by serials: a bus-port, a serial-less flag or a "0" uid is refused."""

    def setUp(self):
        self.path = self.registry(REG)
        self.bench = {'name': 'b', 'uid': 'C', 'flasher': {'name': 'openocd_esp', 'uid': 'FT1',
                                                           'args': '-f board/esp32s3-ftdi.cfg'}}
        self.registered = {'name': 'k', 'uid': 'K', 'probe': '000621000000'}

    def refused(self, entry, why):
        with self.subTest(entry), self.assertRaisesRegex(ValueError, why):
            hb.resolve(entry, self.path)

    def test_usb_port_and_no_serial_are_refused(self):
        why = 'a board is identified by its serial, never a bus-port; drop '
        for entry in (self.bench, self.registered):
            self.refused({**entry, 'usb_port': '11-1.3'}, f'{entry["name"]}: usb_port: {why}usb_port')
            for flag in (True, False):
                self.refused({**entry, 'no_serial': flag}, f'no_serial: {why}no_serial')
            self.refused({**entry, 'usb_port': '11-1.3', 'no_serial': True},
                         f'usb_port, no_serial: {why}usb_port and no_serial')
        self.refused({**self.bench, 'debug': {'openocd': '-f x.cfg', 'usb_port': '11-1.2'}},
                     f'debug.usb_port: {why}debug.usb_port')

    def test_an_empty_or_zero_uid_is_refused(self):
        for uid in ('', ' ', None):
            self.refused({**self.bench, 'uid': uid}, 'b: no uid')
        self.refused({k: v for k, v in self.bench.items() if k != 'uid'}, 'b: no uid')
        self.refused({**self.registered, 'uid': '0'}, 'k: uid "0" is no serial')

    def test_a_uids_value_that_is_no_serial_is_refused(self):
        for uids in ({'default': '0'}, {'default': ''}, {'default': ' '}, {'default': 7}, {'default': None}):
            self.refused({**self.bench, 'uids': uids}, r'b: uids\.default .*want the serial that image reports')
        self.refused({**self.bench, 'uids': ['C']}, 'b: uids .*want an object of image')
        entry = {**self.bench, 'uids': {'hwcdc': 'C', 'default': 'D'}}
        self.assertEqual(hb.resolve(entry, self.path), entry)

    def test_a_bus_port_identity_is_refused(self):
        why = 'is a bus-port, which moves: a board is identified by its serial'
        for value in ('port:any', 'port:3-1.5', 'port:', '3-1.5', '21-1'):
            self.refused({**self.bench, 'uid': value}, f"b: uid '{re.escape(value)}' {why}")
            self.refused({**self.bench, 'uids': {'default': value}}, f'b: uids.default .*{why}')
            self.refused({**self.bench, 'flasher': {**self.bench['flasher'], 'uid': value}}, f'b: flasher.uid .*{why}')
            self.refused({**self.registered, 'probe': value}, f'k: probe .*{why}')
            self.refused({**self.registered, 'debug': {'openocd': '-f x.cfg', 'uid': value}}, f'k: debug.uid .*{why}')

    def test_every_list_and_lookup_refuses_them(self):
        bad = {**self.registered, 'name': 'p', 'usb_port': '11-1.3'}
        for key in ('boards', 'boards-skip'):
            roster = {'boards': [self.bench], key: [bad]} if key != 'boards' else {'boards': [bad]}
            with self.subTest(key), self.assertRaisesRegex(ValueError, 'p: usb_port: a board is identified'):
                hb.resolve_roster(roster, self.path)
        path = tmpdir(self) / 'r.json'
        path.write_text(json.dumps({'boards': [self.bench], 'boards-skip': [bad]}))
        with self.assertRaisesRegex(ValueError, 'p: usb_port: a board is identified'):
            hb.board(str(path), 'p', parked=True, path=self.path)


UDISK = {'vid_pid': 'abcd:1234', 'serial': '\u0409', 'is_msc': True, 'block_size': 512, 'block_count': 1966080,
         'msc_inquiry': 'General  UDisk            5.00'}
CH340 = {'vid_pid': '1a86:7523', 'note': 'no serial read'}


class DevAttached(Base):
    def setUp(self):
        hb._warned.clear()
        self.path = self.registry({'boards': {**REG['boards'], 'E663': {'name': 'pico2', 'flasher': OPENOCD,
                                                                        'dev_attached': [UDISK, CH340]}}})

    def resolve(self, entry):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = hb.resolve(entry, self.path)
        return out, err.getvalue()

    def test_the_registry_copy_is_at_the_top_level_in_a_new_dict(self):
        out, err = self.resolve({'name': 'p', 'uid': 'P', 'probe': 'E663', 'tests': {'host': True}})
        self.assertEqual((out['dev_attached'], out['tests'], err), ([UDISK, CH340], {'host': True}, ''))
        out['dev_attached'][0]['serial'] = 'x'
        self.assertEqual(hb.registry(self.path)['E663']['dev_attached'][0], UDISK)
        self.assertNotIn('dev_attached', self.resolve({'name': 'k', 'uid': 'K', 'probe': '000621000000'})[0])

    def test_an_equal_legacy_copy_stays_nested_with_a_warning(self):
        tinyusb = [{**UDISK, 'vid_pid': 'ABCD_1234'}, {'vid_pid': '1a86_7523', 'serial': '0'}]
        arduino = [{'vid_pid': 'abcd:1234', 'serial': '\u0409'}, {'vid_pid': '1a86:7523', 'serial': '0'}]
        entry = {'name': 'p', 'uid': 'P', 'probe': 'E663', 'tests': {'dev_attached': tinyusb},
                 'arduino': {'dev_attached': arduino}}
        out, err = self.resolve(entry)
        self.assertEqual((out['tests']['dev_attached'], out['arduino']['dev_attached']), (tinyusb, arduino))
        self.assertEqual(out['dev_attached'], [UDISK, CH340])
        self.assertIn('p: tests.dev_attached duplicates agentrc', err)
        self.assertIn('p: arduino.dev_attached duplicates agentrc', err)
        self.assertEqual(self.resolve(entry)[1], '')   # once per message

    def test_each_rosters_copy_warns_naming_its_file(self):
        entry = {'name': 'p', 'uid': 'P', 'probe': 'E663', 'tests': {'dev_attached': [UDISK, CH340]}}
        for roster in ('a.json', 'b.json'):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                hb.resolve(entry, self.path, roster=roster)
            self.assertEqual(err.getvalue(), f'hil_boards: roster {roster}: p: tests.dev_attached duplicates '
                                             "agentrc's board registry (pico2); drop it from the roster\n")

    def test_a_differing_or_malformed_legacy_copy_warns_and_is_kept(self):
        for local, why in (([{'vid_pid': '0951:1603', 'serial': 'K'}], "0951:1603 'K'"),
                           ([{'vid_pid': 'abcd:1234', 'serial': '\u0409'}], '1a86:7523 \\(no serial\\)'),
                           ([{**UDISK, 'block_count': 1}, CH340], 'block_count differ'),
                           ([UDISK, UDISK, CH340], 'listed twice'),
                           ([{'serial': 'x'}], 'without a vid_pid'),
                           ('nope', 'not a list of objects')):
            with self.subTest(local):
                hb._warned.clear()
                out, err = self.resolve({'name': 'p', 'uid': 'P', 'probe': 'E663', 'arduino': {'dev_attached': local}})
                self.assertEqual((out['arduino']['dev_attached'], out['dev_attached']), (local, [UDISK, CH340]))
                self.assertRegex(err, f'p: arduino.dev_attached differs from .*{why}.*still get the roster')

    def test_a_null_legacy_copy_warns_at_every_path(self):
        for where, entry in (('dev_attached', {'dev_attached': None}),
                             ('tests.dev_attached', {'tests': {'dev_attached': None}}),
                             ('arduino.dev_attached', {'arduino': {'dev_attached': None}})):
            with self.subTest(where):
                err = self.resolve({'name': 'p', 'uid': 'P', 'probe': 'E663', **entry})[1]
                self.assertIn(f'p: {where} differs from agentrc\'s board registry (pico2): not a list of objects', err)

    def test_a_top_level_copy_is_replaced_by_the_registrys(self):
        out, err = self.resolve({'name': 'p', 'uid': 'P', 'probe': 'E663', 'dev_attached': [UDISK]})
        self.assertEqual(out['dev_attached'], [UDISK, CH340])
        self.assertIn("the registry's replaces it", err)

    def test_without_a_registry_copy_and_on_a_bench_board_the_rosters_stands(self):
        legacy = {'tests': {'dev_attached': [{'vid_pid': '0951_1603', 'serial': 'K'}]}}
        out, err = self.resolve({'name': 'k', 'uid': 'K', 'probe': '000621000000', **legacy})
        self.assertEqual((out['tests'], 'dev_attached' in out, err), (legacy['tests'], False, ''))
        bench = {'name': 'b', 'uid': 'C', 'flasher': {'name': 'stlink', 'uid': '0673'}, 'dev_attached': ['any']}
        self.assertEqual(self.resolve(bench), (bench, ''))

    def test_malformed_registry_inventories_are_refused(self):
        for devices, why in (([], 'non-empty list'), ({'a': 1}, 'non-empty list'), (['x'], 'not an object'),
                             ([{**UDISK, 'x': 1}], 'unknown key'), ([{**UDISK, 'vid_pid': 'ABCD:1234'}], 'lowercase'),
                             ([{**UDISK, 'vid_pid': 'abcd_1234'}], 'lowercase'), ([{'serial': 'x'}], 'vid_pid'),
                             ([{**UDISK, 'serial': ''}], 'serial'), ([{**UDISK, 'serial': None}], 'serial'),
                             ([{**UDISK, 'serial': '0'}], 'serial'),
                             ([{**UDISK, 'is_msc': 1}], 'is_msc'), ([{**UDISK, 'block_count': True}], 'block_count'),
                             ([{**UDISK, 'block_size': 0}], 'block_size'), ([{**UDISK, 'note': ' '}], 'note'),
                             ([UDISK, UDISK], 'listed twice'), ([CH340, CH340], 'listed twice')):
            with self.subTest(devices), self.assertRaisesRegex(ValueError, f'A: dev_attached: .*{why}'):
                hb.registry(self.registry({'boards': {'A': {'name': 'a', 'flasher': {'name': 'jlink'},
                                                            'dev_attached': devices}}}))


ROUTE = {'openocd': '-f interface/cmsis-dap.cfg -f target/rp2040.cfg -c "adapter speed 5000"'}
PICO = {**OPENOCD, 'args': ROUTE['openocd']}
# the Arduino rosters' debug.openocd (Adafruit_TinyUSB_Arduino, Adafruit_SPIFlash test/hil/ci.json), by probe
ROSTER_ROUTES = {
    'E6614103E72C1D2F': '-f interface/cmsis-dap.cfg -f target/rp2040.cfg -c "adapter speed 5000"',
    'E6633861A3819D38': '-f interface/cmsis-dap.cfg -f target/rp2040.cfg -c "adapter speed 5000"',
    'E6633861A3978538': '-f interface/cmsis-dap.cfg -f target/rp2350.cfg -c "adapter speed 5000"',
    'E663AC91D3359B38': '-f interface/cmsis-dap.cfg -f target/rp2350.cfg -c "adapter speed 5000"',
    '000063728691': '-f interface/jlink.cfg -c "transport select swd" -c "adapter speed 4000" -f target/atsame5x.cfg',
}


class Debug(Base):
    def setUp(self):
        hb._warned.clear()
        self.path = self.registry({'boards': {**REG['boards'], 'E663': {'name': 'pico', 'flasher': PICO,
                                                                        'debug': {**ROUTE, 'note': 'n'}}}})

    def resolve(self, entry, **kw):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = hb.resolve(entry, self.path, **kw)
        return out, err.getvalue()

    def test_the_shipped_routes_are_the_rosters_exactly(self):
        self.assertEqual({p: e['debug']['openocd'] for p, e in hb.registry().items() if 'debug' in e}, ROSTER_ROUTES)
        for probe, args in ROSTER_ROUTES.items():
            with self.subTest(probe):
                out = hb.resolve({'name': 'b', 'uid': 'U', 'probe': probe})
                self.assertEqual(out['debug'], {'openocd': args})

    def test_a_registered_board_gets_its_route_in_a_new_dict(self):
        out, err = self.resolve({'name': 'p', 'uid': 'P', 'probe': 'E663'})
        self.assertEqual((out['debug'], err), ({**ROUTE, 'note': 'n'}, ''))
        out['debug']['openocd'] = 'x'
        self.assertEqual(hb.registry(self.path)['E663']['debug']['openocd'], ROUTE['openocd'])

    def test_an_equal_roster_route_is_accepted_with_a_warning(self):
        entry = {'name': 'p', 'uid': 'P', 'probe': 'E663', 'debug': dict(ROUTE)}
        out, err = self.resolve(entry, roster='ci.json')
        self.assertEqual(out['debug'], {**ROUTE, 'note': 'n'})
        self.assertEqual(err, "hil_boards: roster ci.json: p: debug duplicates agentrc's board registry (pico); "
                              'drop it from the roster\n')
        self.assertEqual(self.resolve(entry, roster='ci.json')[1], '')   # once per message
        self.assertIn('debug duplicates', self.resolve({**entry, 'debug': {**ROUTE, 'note': 'other'}})[1])

    def test_a_differing_roster_route_is_refused_as_drift(self):
        for debug in ({'openocd': ROUTE['openocd'] + ' '}, {'openocd': '-f interface/cmsis-dap.cfg'},
                      {**ROUTE, 'tool': 'openocd'}, {}, None, 'x'):
            with self.subTest(debug), self.assertRaisesRegex(
                    ValueError, r"p: debug .* differs from agentrc's board registry \(pico\), whose route is "
                                r"\{'openocd': .*rp2040.*\}; drop it from the roster, or correct the registry's"):
                hb.resolve({'name': 'p', 'uid': 'P', 'probe': 'E663', 'debug': debug}, self.path)
        with self.assertRaisesRegex(ValueError, 'differs'):
            hb.resolve_roster({'boards': [{'name': 'p', 'uid': 'P', 'probe': 'E663', 'debug': {}}]}, self.path)

    def test_without_a_registry_route_and_on_a_bench_board_the_rosters_stands(self):
        esp = {'openocd': '-f board/esp32p4-builtin.cfg', 'tool': 'openocd-esp32', 'uid': 'M'}
        out, err = self.resolve({'name': 'k', 'uid': 'K', 'probe': '000621000000', 'debug': esp})
        self.assertEqual((out['debug'], err), (esp, ''))
        self.assertNotIn('debug', self.resolve({'name': 'k', 'uid': 'K', 'probe': '000621000000'})[0])
        bench = {'name': 'b', 'uid': 'C', 'flasher': {'name': 'openocd', 'uid': '0673', 'args': '-f x.cfg'},
                 'debug': {'openocd': '-f y.cfg'}}
        self.assertEqual(self.resolve(bench), (bench, ''))

    def test_malformed_registry_routes_are_refused(self):
        for debug, why in (('x', 'not an object'), ({}, 'no openocd'), ({'openocd': ''}, 'openocd must be'),
                           ({'openocd': ' '}, 'openocd must be'), ({'openocd': 1}, 'openocd must be'),
                           ({**ROUTE, 'note': ''}, 'note must be'), ({**ROUTE, 'uid': 'E663'}, 'unknown key'),
                           ({**ROUTE, 'tool': 'openocd-esp32'}, 'unknown key'),
                           ({'openocd': '-c "adapter speed'}, 'openocd .*No closing quotation')):
            with self.subTest(debug), self.assertRaisesRegex(ValueError, f'A: debug: {why}'):
                hb.registry(self.registry({'boards': {'A': {'name': 'a', 'flasher': {'name': 'jlink'},
                                                            'debug': debug}}}))

    def test_a_registry_route_is_only_plain_pairs_on_its_flashers_probe(self):
        pairs, commands = 'only -f FILE and -c COMMAND pairs', 'a route\'s commands are only'
        for args, why in (('-f interface/cmsis-dap.cfg --command "adapter speed 1"', pairs),
                          ('-f interface/cmsis-dap.cfg -cadapter', pairs), ('-finterface/cmsis-dap.cfg', pairs),
                          ('-f interface/cmsis-dap.cfg -c', pairs), ('-f -c -c "adapter speed 1"', pairs),
                          ('-f interface/cmsis-dap.cfg -c "eval adapter serial X"', commands),
                          ('-f interface/cmsis-dap.cfg -c "adapter speed 1; adapter serial X"', commands),
                          ('-f interface/cmsis-dap.cfg -c "adapter speed [adapter serial X]"', commands),
                          ('-f interface/cmsis-dap.cfg -c "adapter serial X"', commands),
                          ('-f interface/cmsis-dap.cfg -c "adapter driver cmsis-dap"', commands),
                          ('-f interface/cmsis-dap.cfg -c "adapter speed 1\nshutdown"', commands),
                          ('-f interface/jlink.cfg -f target/rp2040.cfg',
                           "interface cfgs .*jlink.* are not its flasher's"),
                          ('-f target/rp2040.cfg', "interface cfgs \\[\\] are not its flasher's")):
            with self.subTest(args), self.assertRaisesRegex(ValueError, f'A: debug: .*{why}'):
                hb.registry(self.registry({'boards': {'A': {'name': 'a', 'flasher': PICO,
                                                            'debug': {'openocd': args}}}}))
        for args in (42, ['-f', 'interface/cmsis-dap.cfg']):
            with self.subTest(args), self.assertRaisesRegex(ValueError, r'A: flasher: args must be a non-empty string'):
                hb.registry(self.registry({'boards': {'A': {'name': 'a', 'flasher': {**PICO, 'args': args},
                                                            'debug': ROUTE}}}))
        # a J-Link board's route reaches its probe through openocd's jlink driver: no flasher interface to match
        jlink = '-f interface/jlink.cfg -c "transport select swd" -c "adapter speed 4000" -f target/atsame5x.cfg'
        reg = hb.registry(self.registry({'boards': {'A': {'name': 'a', 'flasher': JLINK,
                                                          'debug': {'openocd': jlink}}}}))
        self.assertEqual(reg['A']['debug']['openocd'], jlink)


class LockName(Base):
    def setUp(self):
        self.path = self.registry(REG)

    def test_a_registered_board_locks_as_its_registry_name_whatever_the_roster_calls_it(self):
        for entry in ({'name': 'frdm_k64f', 'probe': '000621000000'}, {'name': 'k64f', 'probe': '000621000000'}):
            self.assertEqual(hb.lock_name(entry, path=self.path), 'k64f')

    def test_an_unregistered_probe_is_refused(self):
        with self.assertRaisesRegex(ValueError, "probe 'NOPE' is not in agentrc"):
            hb.lock_name({'name': 'x', 'probe': 'NOPE'}, path=self.path)

    def test_a_bench_board_locks_as_its_roster_name_never_a_project_field(self):
        self.assertEqual(hb.lock_name({'name': 'bench', 'tinyuf2': {'lock': 'shared'}}, path=self.path), 'bench')


class Board(Base):
    def setUp(self):
        self.path = self.registry(REG)
        self.bench = {'name': 'bench', 'uid': 'B', 'flasher': {'name': 'jlink', 'uid': '1'}}
        self.parked = {'name': 'k', 'uid': 'K', 'probe': '000621000000'}

    def roster(self, doc, encoding='utf-8'):
        path = tmpdir(self) / 'r.json'
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding=encoding)
        return str(path)

    def test_a_named_entry_resolves_bench_or_registered(self):
        r = self.roster({'boards': [self.bench, {'name': 'm', 'uid': 'M', 'probe': 'E661'}]})
        self.assertEqual(hb.board(r, 'bench', parked=False, path=self.path), self.bench)
        self.assertEqual(hb.board(r, 'm', parked=False, path=self.path)['flasher'], {**OPENOCD, 'uid': 'E661'})

    def test_a_parked_board_needs_parked(self):
        r = self.roster({'boards': [self.bench], 'boards-skip': [self.parked]})
        with self.assertRaisesRegex(ValueError, r'k is parked \(boards-skip\)'):
            hb.board(r, 'k', parked=False, path=self.path)
        self.assertEqual(hb.board(r, 'k', parked=True, path=self.path)['flasher']['uid'], '000621000000')
        with self.assertRaises(TypeError):
            hb.board(r, 'k', path=self.path)

    def test_a_missing_or_duplicate_name_is_refused(self):
        for doc, n in (({'boards': [self.bench]}, 0),
                       ({'boards': [self.bench, self.bench]}, 2),
                       ({'boards': [self.bench], 'boards-skip': [self.bench]}, 2)):
            for parked in (False, True):
                with self.subTest(doc=doc, parked=parked), self.assertRaisesRegex(ValueError, f"{n} entries named"):
                    hb.board(self.roster(doc), 'bench' if n else 'absent', parked=parked, path=self.path)

    def test_a_bom_is_read(self):
        r = self.roster({'boards': [self.bench]}, encoding='utf-8-sig')
        self.assertEqual(hb.board(r, 'bench', parked=False, path=self.path), self.bench)

    def test_a_malformed_roster_or_entry_is_refused(self):
        for doc, why in (('{', 'Expecting'), ([], 'a roster is'), ({'boards': {}}, 'a roster is'),
                         ({'boards': [], 'boards-skip': 1}, 'a roster is'),
                         ({'boards': [self.bench, 'x']}, "boards: not an object: 'x'"),
                         ({'boards': [{'name': 'bench', 'uid': 'B'}]}, 'names neither'),
                         ({'boards': [{**self.parked, 'name': 'bench', 'uid': ''}]}, 'no uid')):
            with self.subTest(doc), self.assertRaisesRegex(ValueError, why):
                hb.board(self.roster(doc), 'bench', parked=True, path=self.path)
        with self.assertRaises(OSError):
            hb.board(str(tmpdir(self) / 'absent.json'), 'bench', parked=True, path=self.path)


class Registry(Base):
    def refused(self, doc, why):
        with self.assertRaisesRegex(ValueError, why):
            hb.registry(self.registry(doc))

    def test_duplicate_json_keys(self):
        self.refused('{"boards": {"A": {"name": "a", "flasher": {"name": "jlink"}}, '
                     '"A": {"name": "b", "flasher": {"name": "jlink"}}}}', 'duplicate key')

    def test_one_probe_under_two_keys(self):
        self.refused({'boards': {'000123': {'name': 'a', 'flasher': {'name': 'jlink'}},
                                 '123': {'name': 'b', 'flasher': {'name': 'jlink'}}}}, '123: the same probe as 000123')

    def test_a_name_is_a_unique_lock_file_name(self):
        fl = {'name': 'jlink'}
        self.refused({'boards': {'A': {'name': 'k64f', 'flasher': fl}, 'B': {'name': 'K64F', 'flasher': fl}}},
                     "B: name K64F is also A's")
        for name in ('a/b', '.hidden', 'a b', 'a+b', 7):
            with self.subTest(name):
                self.refused({'boards': {'A': {'name': name, 'flasher': fl}}}, 'not a plain file name')

    def test_malformed_entries(self):
        fl = {'name': 'jlink'}
        for doc, why in (({'boards': []}, 'expected'), ({'boards': {}, 'x': 1}, 'expected'),
                         ({'boards': {'A': {'flasher': fl}}}, 'name None'),
                         ({'boards': {' ': {'name': 'a', 'flasher': fl}}}, 'empty probe serial'),
                         ({'boards': {'A': {'name': 'a'}}}, 'no flasher'),
                         ({'boards': {'A': {'name': 'a', 'flasher': fl, 'x': 1}}}, 'unknown key'),
                         ({'boards': {'A': {'name': 'a', 'flasher': {'name': 'jlink', 'uid': '1'}}}}, 'unknown key'),
                         ({'boards': {'A': {'name': 'a', 'flasher': fl,
                                            'flasher_recover': {'name': 'openocd', 'uid': '1'}}}}, 'unknown key')):
            with self.subTest(doc):
                self.refused(doc, why)

    def test_a_bus_port_is_no_probe_serial(self):
        for key in ('port:any', 'port:21-1.3', 'port:', '21-1.3'):
            with self.subTest(key):
                self.refused({'boards': {key: {'name': 'a', 'flasher': {'name': 'jlink'}}}},
                             f'{re.escape(key)}: a bus-port is no probe serial .*a probe without a serial cannot join')

    def test_a_missing_registry_names_its_path(self):
        with self.assertRaisesRegex(ValueError, 'absent.json'):
            hb.registry('/nonexistent/absent.json')


class Cli(Base):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)

    def test_roster_prints_the_resolved_roster(self):
        with tempfile.TemporaryDirectory() as td:
            roster = Path(td) / 'r.json'
            probe = next(iter(hb.registry()))
            roster.write_text(json.dumps({'boards': [{'name': 'x', 'uid': 'X', 'probe': probe}]}), encoding='utf-8-sig')
            r = self.run_cli('roster', str(roster))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)['boards'][0]['flasher'],
                             {**hb.registry()[probe]['flasher'], 'uid': probe})
            roster.write_text(json.dumps({'boards': [{'name': 'x', 'uid': 'X', 'probe': 'NOPE'}]}))
            r = self.run_cli('roster', str(roster))
            self.assertEqual((r.returncode, r.stdout), (1, ''))
            self.assertIn("probe 'NOPE' is not in", r.stderr)
        self.assertEqual(self.run_cli().returncode, 2)

    def test_lock_prints_a_boards_lock_parked_ones_included(self):
        probe, reg = next(iter(hb.registry().items()))
        with tempfile.TemporaryDirectory() as td:
            roster = Path(td) / 'r.json'
            bench = {'name': 'bench', 'uid': 'B', 'flasher': {'name': 'jlink', 'uid': '1'}}
            parked = {'name': 'its-name', 'uid': 'X', 'probe': probe}
            roster.write_text(json.dumps({'boards': [bench], 'boards-skip': [parked]}))
            self.assertEqual(self.run_cli('lock', str(roster), 'its-name').stdout, reg['name'] + '\n')
            self.assertEqual(self.run_cli('lock', str(roster), 'bench').stdout, 'bench\n')
            r = self.run_cli('lock', str(roster), 'absent')
            self.assertEqual((r.returncode, r.stdout), (1, ''))
            self.assertIn("0 entries named 'absent'", r.stderr)
            roster.write_text(json.dumps({'boards': [{'name': 'bad', 'uid': 'B'}, 7]}))
            r = self.run_cli('lock', str(roster), 'bad')
            self.assertEqual((r.returncode, r.stdout), (1, ''))
            self.assertIn('boards: not an object: 7', r.stderr)
            roster.write_text(json.dumps({'boards': [{'name': 'bad', 'uid': 'B'}]}))
            r = self.run_cli('lock', str(roster), 'bad')
            self.assertEqual((r.returncode, r.stdout), (1, ''))
            self.assertIn('names neither a registered probe nor a flasher', r.stderr)
        self.assertEqual(self.run_cli('lock', 'x').returncode, 2)


if __name__ == '__main__':
    unittest.main()
