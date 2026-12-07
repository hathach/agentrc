"""openocd_esp_route: an openocd_esp flasher's route and the serial-less FTDI helpers, loadable without
hil_openocd_esp's session machinery, which re-exports them unchanged."""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'skills' / 'hil' / 'scripts'


def load(name):
    spec = importlib.util.spec_from_file_location(f'test_route_{name}', SCRIPTS / f'{name}.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


route = load('openocd_esp_route')


def setUpModule():
    guard_survivors(__name__)


class Route(unittest.TestCase):
    def test_ftdi_board_cfgs_admit_a_port_uid(self):
        for uid in ('port:any', 'port:21-1.3', 'ABC123'):
            self.assertEqual(route.route({'uid': uid, 'args': '-f board/esp32s2-kaluga-1.cfg'}),
                             ('esp32s2', ['board/esp32s2-kaluga-1.cfg']))
        self.assertTrue(route.is_ftdi_route(['board/esp32s3-ftdi.cfg']))

    def test_a_port_uid_on_a_usj_route_is_refused(self):
        for args in ('-f board/esp32s3-builtin.cfg', '-f interface/esp_usb_jtag.cfg -f target/esp32s3.cfg'):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'names only a serial-less FTDI'):
                route.route({'uid': 'port:any', 'args': args})

    def test_usj_routes(self):
        self.assertEqual(route.route({'uid': 'AA:BB', 'args': '-f board/esp32p4-builtin.cfg'}),
                         ('esp32p4', ['board/esp32p4-builtin.cfg']))
        self.assertFalse(route.is_ftdi_route(['board/esp32p4-builtin.cfg']))
        with self.assertRaisesRegex(ValueError, 'and nothing else'):
            route.route({'uid': 'AA:BB', 'args': '-f board/esp32p4-builtin.cfg -c init'})

    def test_port_uid_syntax(self):
        self.assertTrue(route.is_port_uid('port:any'))
        self.assertTrue(route.is_port_uid('port:21-1.3'))
        self.assertFalse(route.is_port_uid('port:'))
        self.assertFalse(route.is_port_uid('21-1.3'))


class NoSerialString(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.d = Path(self.td.name)

    def desc(self, iserial):
        (self.d / 'descriptors').write_bytes(bytes(16) + bytes([iserial, 1]))

    def test_proven_only_by_index_zero_and_no_attribute(self):
        self.desc(0)
        self.assertTrue(route.no_serial_string(self.d))
        (self.d / 'serial').write_text('X\n')
        self.assertFalse(route.no_serial_string(self.d))

    def test_a_nonzero_index_or_a_short_descriptor_is_no_proof(self):
        self.desc(3)
        self.assertFalse(route.no_serial_string(self.d))
        (self.d / 'descriptors').write_bytes(bytes(10))
        self.assertFalse(route.no_serial_string(self.d))
        os.remove(self.d / 'descriptors')
        self.assertFalse(route.no_serial_string(self.d))


class Reexport(unittest.TestCase):
    def test_hil_openocd_esp_binds_the_same_objects(self):
        oe = sys.modules.get('agentrc_hil_openocd_esp') or load('hil_openocd_esp')
        rm = oe.route_mod
        self.assertIs(oe.FTDI_BOARDS, rm.FTDI_BOARDS)
        self.assertIs(oe.is_port_uid, rm.is_port_uid)
        self.assertIs(oe._no_serial, rm.no_serial_string)
        self.assertIs(oe._serialless_ftdi, rm.serialless_ftdi)
        self.assertEqual(oe.PORT_ANY, 'port:any')


if __name__ == '__main__':
    unittest.main()
