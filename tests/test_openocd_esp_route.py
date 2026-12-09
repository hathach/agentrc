"""openocd_esp_route: an openocd_esp flasher's route and the no-serial-string check, loadable without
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
    def test_ftdi_board_cfgs(self):
        self.assertEqual(route.route({'uid': 'ABC123', 'args': '-f board/esp32s3-ftdi.cfg'}),
                         ('esp32s3', ['board/esp32s3-ftdi.cfg']))
        self.assertTrue(route.is_ftdi_route(['board/esp32s3-ftdi.cfg']))

    def test_usj_routes(self):
        self.assertEqual(route.route({'uid': 'AA:BB', 'args': '-f board/esp32p4-builtin.cfg'}),
                         ('esp32p4', ['board/esp32p4-builtin.cfg']))
        self.assertFalse(route.is_ftdi_route(['board/esp32p4-builtin.cfg']))
        with self.assertRaisesRegex(ValueError, 'and nothing else'):
            route.route({'uid': 'AA:BB', 'args': '-f board/esp32p4-builtin.cfg -c init'})

    def test_args_that_are_not_a_string_are_refused(self):
        for args in (42, ['-f', 'board/esp32p4-builtin.cfg'], {'f': 'x'}):
            with self.assertRaisesRegex(ValueError, 'want a string'):
                route.route({'uid': 'AA:BB', 'args': args})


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


@unittest.skipIf(os.name == 'nt', 'hil_openocd_esp is Linux only')
class Reexport(unittest.TestCase):
    def test_hil_openocd_esp_binds_the_same_public_objects(self):
        oe = sys.modules.get('agentrc_hil_openocd_esp') or load('hil_openocd_esp')
        rm = oe.route_mod
        for name in ('FTDI_BOARDS', 'FTDI_VID_PIDS'):
            self.assertIs(getattr(oe, name), getattr(rm, name), name)


if __name__ == '__main__':
    unittest.main()
