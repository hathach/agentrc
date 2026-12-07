#!/usr/bin/env python3
"""An `openocd_esp` flasher's route and the serial-less FTDI adapters a `port:` uid names, without the
session machinery: hil_openocd_esp builds on it, and hil_reserve reads it to tell which roster port
uids name an FTDI adapter and whether a node is one. Stdlib and usb_observe only.

route(flasher) is (chip, cfg files) of its `args`, refusing a `port:` uid on a USJ route.
no_serial_string(d) and serialless_ftdi() observe the serial-less adapters such a uid can name.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ('skills/hil/scripts/hil_load.py', 'skills/hil/scripts/usb_observe.py')


def _hil_load():
    """hil_load.py from beside this file, the process's one `agentrc_hil_load`."""
    spec = importlib.util.spec_from_file_location('agentrc_hil_load', os.path.join(HERE, 'hil_load.py'))
    if spec.name not in sys.modules:
        if not os.path.isfile(spec.origin):
            raise ImportError(f'{spec.origin} is missing')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules.setdefault(spec.name, mod)
    return sys.modules[spec.name].load(spec.name, spec.origin)


hil_load = _hil_load()
hil_load.require(__file__, FILES)
usb_observe = hil_load.load_file('skills/hil/scripts/usb_observe.py')

# The FTDI JTAG routes: board cfg -> (chip, the interface cfg it sources, that cfg's lines at
# VERIFIED_OPENOCD, comments dropped): channel 0, its pin layout and speed, no selector and no command.
# mpsse.c:162-183 libusb_opens every FTDI of these ids before comparing location and serial, so another
# adapter is opened, never claimed; the location still pins which one is used.
_FTDI_COMMON = ('adapter driver ftdi', 'adapter usb vid_pid 0x0403 0x6010 0x0403 0x6014', 'ftdi channel 0')
FTDI_BOARDS = {
    'board/esp32s3-ftdi.cfg': ('esp32s3', 'interface/ftdi/esp_ftdi.cfg', (
        *_FTDI_COMMON, 'ftdi layout_init 0x0008 0xf00b', 'ftdi layout_signal LED -data 0x1000',
        'ftdi layout_signal LED2 -data 0x2000', 'ftdi layout_signal LED3 -data 0x4000',
        'ftdi layout_signal LED4 -data 0x8000', 'transport select jtag', 'adapter speed 20000')),
    'board/esp32s2-kaluga-1.cfg': ('esp32s2', 'interface/ftdi/esp32s2_kaluga_v1.cfg', (
        *_FTDI_COMMON, 'ftdi layout_init 0x0008 0x180b', 'ftdi layout_signal LED -ndata 0x0800',
        'ftdi layout_signal LED2 -ndata 0x1000', 'transport select jtag', 'adapter speed 20000')),
}
FTDI_VID_PIDS = (('0403', '6010'), ('0403', '6014'))     # those interface cfgs' `adapter usb vid_pid`
FTDI_IDS_TEXT = ', '.join(':'.join(i) for i in FTDI_VID_PIDS)
CHIP = r'esp32[a-z0-9]*'

PORT_UID = 'port:'
PORT_ANY = PORT_UID + 'any'


def is_port_uid(uid: str) -> bool:
    """Whether an FTDI route's uid names a serial-less adapter (an FT2232 without its EEPROM, as on
    ESP32-S2-Kaluga-1), which has nothing else to name it by: `port:<bus-port>`, whatever
    serial-less adapter is cabled there, or PORT_ANY, the host's only one wherever it is plugged."""
    return uid == PORT_ANY or (uid.startswith(PORT_UID)
                               and bool(usb_observe.BUSPORT_RE.fullmatch(uid[len(PORT_UID):])))


def route(flasher: dict) -> tuple:
    """(chip, cfg files) of an `openocd_esp` flasher's `args`, or ValueError: one FTDI board cfg, one
    builtin board cfg, or the USJ interface and a target cfg, and nothing else; a `port:` uid only on
    an FTDI route."""
    uid = flasher.get('uid')
    args = shlex.split(flasher.get('args') or '')
    if len(args) == 2 and args[0] == '-f' and args[1] in FTDI_BOARDS:
        return FTDI_BOARDS[args[1]][0], [args[1]]
    if isinstance(uid, str) and is_port_uid(uid):
        raise ValueError(f'openocd_esp uid {uid!r}: a port: uid names only a serial-less FTDI adapter; '
                         'a USJ is named by its serial')
    m = len(args) == 2 and args[0] == '-f' and re.fullmatch(rf'board/({CHIP})-builtin\.cfg', args[1])
    if m:
        return m[1], [args[1]]
    m = (len(args) == 4 and args[:3] == ['-f', 'interface/esp_usb_jtag.cfg', '-f']
         and re.fullmatch(rf'target/({CHIP})\.cfg', args[3]))
    if m:
        return m[1], [args[1], args[3]]
    raise ValueError(f'openocd_esp args {flasher.get("args")!r}: want "-f board/<chip>-builtin.cfg", '
                     f'"-f interface/esp_usb_jtag.cfg -f target/<chip>.cfg" or one FTDI board cfg '
                     f'({", ".join(f"-f {b}" for b in FTDI_BOARDS)}) and nothing else')


def is_ftdi_route(cfgs) -> bool:
    return cfgs[0] in FTDI_BOARDS


def no_serial_string(d) -> bool:
    """Whether the device at sysfs dir `d` has no serial string at all, such as an FT2232 without its
    EEPROM (ESP32-S2-Kaluga-1), so it cannot be the adapter asked for: its cached device descriptor
    says iSerialNumber 0 (USB 2.0 9.6.1), and it has no `serial` attribute. An absent attribute
    alone is not proof: the kernel also hides it when reading a nonzero index's string failed."""
    if os.path.lexists(os.path.join(d, 'serial')):
        return False
    try:
        # the cached descriptor, copied without the device lock (v6.12 sysfs.c descriptors_read)
        with open(os.path.join(d, 'descriptors'), 'rb') as f:
            desc = f.read(18)
    except OSError:
        return False
    return len(desc) == 18 and desc[16] == 0


def serialless_ftdi() -> str:
    """The bus-port of the host's only FTDI JTAG adapter (FTDI_VID_PIDS) without a serial string;
    RuntimeError when there is none, several, or one whose serial cannot be ruled out."""
    found, unknown = [], []
    for dev in sorted(usb_observe.usb_devices(vid='0403'), key=lambda x: x['busport']):
        if (dev['vid'], dev['pid']) not in FTDI_VID_PIDS or os.path.lexists(os.path.join(dev['dir'], 'serial')):
            continue
        # no `serial` attribute but a string index: the kernel's read of it failed, so it may have one
        (found if no_serial_string(dev['dir']) else unknown).append(dev['busport'])
    if unknown:
        raise RuntimeError(f'FTDI {PORT_ANY}: cannot rule out {", ".join(unknown)} (serial unreadable)')
    if len(found) != 1:
        raise RuntimeError(f'FTDI {PORT_ANY}: want one serial-less {FTDI_IDS_TEXT}, found {", ".join(found) or "none"}')
    return found[0]
