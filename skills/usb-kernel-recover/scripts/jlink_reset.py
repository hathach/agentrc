#!/usr/bin/env python3
"""Reset a wedged DUT through its J-Link with JLinkExe behind usb_recover.sh's shield (rung 1, for a J-Link board
without a convoy-safe `flasher_recover`). Linux only; run as the user, never under sudo: root ignores the shield.

  jlink_reset.py <DUT busport> <probe serial> <flasher args>...

<flasher args> are the board's registry `args` as they stand, e.g. -device R7FA8M1AH. The busport is the DUT's own, not
its probe's or a hub's. JLinkExe runs only once `sudo -n usb_recover.sh shield` succeeded, and every exit after
that unshields first, an interrupt's included; a SIGKILL leaves the shield, stale, to `usb_recover.sh unshield`.

Exit 0: JLinkExe's own output shows the reset (hil_flash.jlink_problem). 1: it does not, or the unshield failed.
2 usage, 3 refused with no reset attempted, 128+n interrupted by signal n.
"""
import functools
import importlib.util
import os
import re
import shlex
import signal
import sys
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
RECOVER = os.path.join(HERE, 'usb_recover.sh')
SYSFS = os.environ.get('USB_RECOVER_SYSFS', '/sys')     # usb_recover.sh's own seam for a test, ignored there under root
SHIELD_TIMEOUT = 60     # s: over the 30 s usb_recover.sh waits for its state lock
JLINK_TIMEOUT = 60
BUSPORT_RE = re.compile(r'[0-9]+-[0-9]+(\.[0-9]+)*')


def hil_load():
    """hil_load.py of the `hil` skill beside this one, the process's one `agentrc_hil_load`."""
    loader = os.path.join(HERE, '..', '..', 'hil', 'scripts', 'hil_load.py')
    spec = importlib.util.spec_from_file_location('agentrc_hil_load', loader)
    if spec.name not in sys.modules:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules.setdefault(spec.name, mod)
    return sys.modules[spec.name].load(spec.name, spec.origin)


def say(text):
    print(f'jlink_reset: {text}', file=sys.stderr, flush=True)


def refusal(busport):
    """Why the DUT at `busport` cannot be shielded, or None; bDeviceClass is served without the device lock."""
    if os.geteuid() == 0:
        return 'run it as the user: root ignores the shield, and JLinkExe would block on the wedged device'
    if not BUSPORT_RE.fullmatch(busport):
        return f'{busport!r} is not a busport such as 13-1.6'
    try:
        with open(f'{SYSFS}/bus/usb/devices/{busport}/bDeviceClass') as f:
            cls = f.read().strip()
    except OSError as e:
        return (f'no DUT at {busport} ({e.strerror}): a parked or silent DUT has no node, so it holds no lock and '
                f'needs no shield. Never shield its hub instead')
    if cls == '09':
        return f'{busport} is a hub, shared with other boards: give the DUT\'s own busport'
    return None


def stop(sig, frame):
    raise SystemExit(128 + sig)


def main(argv):
    if len(argv) < 3:
        print(__doc__.split('\n\n')[1], file=sys.stderr)
        return 2
    busport, serial, args = argv[0], argv[1], argv[2:]
    why = refusal(busport)
    if why is None and '-device' not in (a.lower() for a in args):
        why = 'the flasher args name no -device'
    if why:
        say(f'refused: {why}')
        return 3
    flash = hil_load().load_file('skills/hil/scripts/hil_flash.py')
    if not flash.UID_RE.fullmatch(serial):
        say(f'refused: {serial!r} is not a probe serial')
        return 3
    run = functools.partial(flash.hil_process.run_cmd, quiet=True)      # quiet: every output is printed below

    def recover(verb):
        r = run(['sudo', '-n', RECOVER, verb, busport, str(os.getpid())], timeout=SHIELD_TIMEOUT)
        return r.returncode, (r.stdout or '').strip() or f'{verb}: no output, exit {r.returncode}'

    for sig in (signal.SIGINT, signal.SIGTERM):
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, stop)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:      # a lost terminal, through what holds SIGTERM below
        signal.signal(signal.SIGHUP, lambda *_: signal.raise_signal(signal.SIGTERM))
    hold = flash.hil_process.InterruptHold()                   # an interrupt waits out the shield and the unshield
    try:
        failed, output = recover('shield')
        if failed:
            say(output)
            say(f'refused: not shielded, so nothing was reset; `sudo {RECOVER} shield-status` shows any record left')
            return 3
        try:
            say(output)     # in here: a closed stderr raises, and the shield is up
            hold.deliver()
            op = flash.reset_jlink({'name': 'jlink', 'uid': serial, 'args': shlex.join(args)}, timeout=JLINK_TIMEOUT,
                                   run=run, workdir=tempfile.gettempdir())
        finally:
            hold.deferring = True
            stuck, output = recover('unshield')
            say(output)
            if stuck:
                say(f'STILL SHIELDED: run `sudo {RECOVER} unshield {busport}`')
    finally:
        hold.release()
    problem = flash.jlink_problem(op)
    print(op.stdout or '', end='')
    say(f'NOT shown to be reset: {problem}' if problem else f'reset through J-Link {serial}')
    return 1 if problem or stuck else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
