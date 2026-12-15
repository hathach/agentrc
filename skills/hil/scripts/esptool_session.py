#!/usr/bin/env python3
"""One esptool connection for a HIL runner (`hil` skill), run as its own child so the runner can time it out,
kill it and see it survive: connect into download mode, run the ops in order, then reset or not. Stdlib only
besides the esptool it drives, whose version the result line reports.

  esptool_session.py --port DEV --chip CHIP --baud N --after hard-reset|no-reset OPS.json

OPS.json is a list of {"op": "read", "addr", "size", "file"}, {"op": "md5", "addr", "size"} and {"op": "write",
"addr", "file"}. A {"op": "security"} first reads the chip's flash encryption and secure boot state on the ROM loader,
before the stub runs; a write is refused unless that read found both off. A write keeps the image header as given
(flash mode, frequency and size `keep`); esptool's write_flash checks the flash's MD5 after it. No write runs unless
every write fits the detected flash size, so a later write's refusal never follows an earlier one's write.
The last stdout line is JSON: {"ok": true, "esptool", "results": [...]} or {"ok": false, "esptool", "error",
"results"}, the results of the ops that completed and `esptool` null when it could not be imported; exit 0 or 1
with it.
"""

import argparse
import json
import os
import sys

sys.dont_write_bytecode = True

FILES = ()   # loads and launches nothing by path (hil_load.py)


def security(esp):
    """The chip's flash encryption and secure boot state from two sources, both on the ROM loader: esptool's
    GET_SECURITY_INFO (loader.py get_security_info: flags bit 0 SECURE_BOOT_EN, flash_crypt_cnt enabled when its
    count of 1 bits is odd) and its eFuse register reads (targets/*.py get_flash_encryption_enabled,
    get_secure_boot_enabled; on the P4 EFUSE_RD_REPEAT_DATA1_REG [20:18] SPI_BOOT_CRYPT_CNT and
    EFUSE_RD_REPEAT_DATA2_REG [20] SECURE_BOOT_EN)."""
    if esp.IS_STUB:
        raise RuntimeError('the chip already runs the flasher stub; its security state is read from the ROM loader')
    si = esp.get_security_info(cache=False)

    def state(on):
        return 'on' if on else 'off'
    return {'flags': si['flags'], 'flashCryptCnt': si['flash_crypt_cnt'],
            'rom': {'flashEncryption': state(bin(si['flash_crypt_cnt']).count('1') % 2),
                    'secureBoot': state(si['parsed_flags']['SECURE_BOOT_EN'])},
            'efuse': {'flashEncryption': state(esp.get_flash_encryption_enabled()),
                      'secureBoot': state(esp.get_secure_boot_enabled())}}


def run(esp, op):
    kind = op['op']
    if kind == 'read':
        data = esp.read_flash(op['addr'], op['size'])
        with open(op['file'], 'wb') as f:
            f.write(data)
        return {'size': len(data)}
    if kind == 'md5':
        return {'md5': esp.flash_md5sum(op['addr'], op['size'])}
    if kind == 'write':
        from esptool import cmds
        with open(op['file'], 'rb') as f:
            data = f.read()
        cmds.write_flash(esp, [(op['addr'], data)], flash_freq='keep', flash_mode='keep', flash_size='keep')
        return {'size': len(data)}
    raise ValueError(f'unknown op {kind!r}')


def check_fit(esp, ops):
    """Refuse every write op unless all end within the flash size esptool detects, the bound its write_flash checks
    per call (cmds.write_flash), so no write lands before a later one is refused, leaving a mixed image."""
    from esptool import cmds
    size = cmds.flash_size_bytes(cmds.detect_flash_size(esp))
    if size is None:
        raise RuntimeError('the flash size is not detected: a write is refused without it')
    for op in (o for o in ops if o['op'] == 'write'):
        if (end := op['addr'] + os.path.getsize(op['file'])) > size:
            raise ValueError(f"write of {op['file']} at 0x{op['addr']:x} ends at 0x{end:x}, past the {size}-byte "
                             f"flash: nothing written")


def writable(sec) -> bool:
    """Is a plaintext write admitted, as the provider's security_evidence admits a flash: SPI_BOOT_CRYPT_CNT 0 and
    SECURE_BOOT_EN clear (a nonzero even count reads off on both sources here, yet the ESP32-S3 TRM's XTS-AES chapter
    reads 3 as on), and both sources off?"""
    return (sec is not None and sec['flashCryptCnt'] == 0 and not sec['flags'] & 1
            and all(sec[src][key] == 'off' for src in ('rom', 'efuse') for key in ('flashEncryption', 'secureBoot')))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', required=True)
    ap.add_argument('--chip', required=True)
    ap.add_argument('--baud', type=int, required=True)
    ap.add_argument('--after', choices=('hard-reset', 'no-reset'), required=True)
    ap.add_argument('ops')
    args = ap.parse_args()
    results, esp, version = [], None, None
    try:
        import esptool
        version = esptool.__version__
        from esptool import cmds
        ops = json.load(open(args.ops))
        if any(op['op'] == 'security' for op in ops[1:]):
            raise ValueError('a security op comes first, before the stub runs')
        esp = cmds.detect_chip(args.port, connect_mode='default-reset')
        if esp.CHIP_NAME.lower().replace('-', '') != args.chip:
            raise RuntimeError(f'the port reaches a {esp.CHIP_NAME}, not an {args.chip}')
        sec = None
        if ops and ops[0]['op'] == 'security':
            sec = security(esp)
            results.append(dict(sec, op='security'))
            ops = ops[1:]
        if any(op['op'] == 'write' for op in ops) and not writable(sec):
            raise RuntimeError('a write needs a security op first that reads flash encryption and secure boot off')
        esp = cmds.run_stub(esp)
        esp.change_baud(args.baud)
        cmds.attach_flash(esp)
        if any(op['op'] == 'write' for op in ops):
            check_fit(esp, ops)
        for op in ops:
            results.append(dict(run(esp, op), op=op['op']))
        if args.after == 'hard-reset':
            cmds.reset_chip(esp, 'hard-reset')
        out = {'ok': True, 'esptool': version, 'results': results}
    except Exception as e:   # every failure is reported, never raised past the JSON line
        out = {'ok': False, 'esptool': version, 'error': f'{type(e).__name__}: {e}', 'results': results}
    finally:
        if esp is not None:
            esp._port.close()
    print(json.dumps(out), flush=True)
    return 0 if out['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
