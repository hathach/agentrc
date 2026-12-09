#!/usr/bin/env python3
"""An `openocd_esp` flasher's route, without the session machinery: hil_openocd_esp builds on it.
Stdlib only.

route(flasher) is (chip, cfg files) of its `args`. no_serial_string(d) rules a device out of a search by
serial.
"""

from __future__ import annotations

import os
import re
import shlex

FILES = ()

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
}
FTDI_VID_PIDS = (('0403', '6010'), ('0403', '6014'))     # those interface cfgs' `adapter usb vid_pid`
# chips whose USB-Serial/JTAG shares one PHY with the OTG: the S3's single internal PHY (ESP32-S3 TRM 33.3.1, 33.4.1);
# not the P4, USJ on FS_PHY1 and OTG_FS on FS_PHY2 by EFUSE_USB_PHY_SEL default, OTG HS on its own PHY (ESP32-P4 Chip
# Revision v1.3 TRM 48.4.1 p2448)
USJ_SHARES_OTG_PHY = ('esp32s3',)
CHIP = r'esp32[a-z0-9]*'


def route(flasher: dict) -> tuple:
    """(chip, cfg files) of an `openocd_esp` flasher's `args`, or ValueError: one FTDI board cfg, one
    builtin board cfg, or the USJ interface and a target cfg, and nothing else."""
    args = flasher.get('args') or ''
    if not isinstance(args, str):
        raise ValueError(f'openocd_esp args {args!r}: want a string of -f cfg arguments')
    args = shlex.split(args)
    if len(args) == 2 and args[0] == '-f' and args[1] in FTDI_BOARDS:
        return FTDI_BOARDS[args[1]][0], [args[1]]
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
    EEPROM, so it cannot be the adapter a search by serial asks for: its cached device descriptor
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

