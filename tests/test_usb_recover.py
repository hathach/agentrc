"""usb_recover.sh's verbs, and jlink_reset.py behind its shield, against a fake sysfs tree. For the shield: modes are
recorded before any chmod and restored from the record only onto the same inodes; an
overlapping shield is refused; a failed acquisition rolls back and keeps no record; a live
foreign owner blocks unshield while a dead one does not. Never run as root: the seams
(USB_RECOVER_SYSFS/USB_RECOVER_STATE) are ignored under root and the partial-acquisition
case chmods a root-owned procfs file expecting EPERM."""
import os
import re
import sys
import unittest

if os.name == 'nt':
    raise unittest.SkipTest('usb_recover.sh drives Linux sysfs')

import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, wait_for  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'usb-kernel-recover' / 'scripts' / 'usb_recover.sh'
ATTRS = ['bNumInterfaces', 'bmAttributes', 'bMaxPower', 'configuration', 'bConfigurationValue',
         'product', 'manufacturer', 'serial', 'avoid_reset_quirk']
MODE = {'bConfigurationValue': 0o644, 'avoid_reset_quirk': 0o644}   # the rest are 0o444, as on ci.lan


def mode(path):
    return os.stat(path).st_mode & 0o777


def setUpModule():
    guard_survivors(__name__)


class Tree(unittest.TestCase):
    """A fake sysfs tree with a root hub, a hub and two leaves, and a scratch state dir."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.sys = Path(self.td.name) / 'sys'
        self.state = Path(self.td.name) / 'state'
        self.dev = self.sys / 'bus/usb/devices'
        self.dev.mkdir(parents=True)
        self.add('usb13')
        self.add('13-1', skip=('manufacturer', 'serial'))   # hubs carry no strings, like the rig's
        self.add('13-1.6')
        self.add('13-1.7')
        self.owner = subprocess.Popen(['sleep', '300'])
        self.addCleanup(self.owner.wait)
        self.addCleanup(self.owner.kill)

    def add(self, name, skip=()):
        d = self.dev / name
        d.mkdir()
        for a in ATTRS:
            if a in skip:
                continue
            (d / a).write_text(f'{name} {a}\n')
            os.chmod(d / a, MODE.get(a, 0o444))

    def run_script(self, *args, ok=True, env=None, code=None):
        env = {**os.environ, 'USB_RECOVER_SYSFS': str(self.sys), 'USB_RECOVER_STATE': str(self.state), **(env or {})}
        r = subprocess.run(['bash', str(SCRIPT), *args], env=env, capture_output=True, text=True)
        if code is not None:
            self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        elif ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        else:
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def modes(self, *names):
        return {f'{n}/{a}': mode(self.dev / n / a) for n in names for a in ATTRS if (self.dev / n / a).exists()}


@unittest.skipIf(os.geteuid() == 0, 'the fake-tree seams are ignored under root')
class Shield(Tree):
    def test_shield_records_then_zeroes_leaf_parent_and_root_and_unshield_restores(self):
        before = self.modes('usb13', '13-1', '13-1.6', '13-1.7')
        out = self.run_script('shield', '13-1.6', str(self.owner.pid))
        self.assertIn('shielded 13-1.6: 25 attribute(s) on 13-1.6,13-1,usb13', out)
        rec = (self.state / '13-1.6').read_text()
        self.assertIn(f'owner {self.owner.pid} ', rec)
        self.assertIn('attr 13-1/bConfigurationValue ', rec)
        self.assertIn('absent 13-1/serial', rec)
        after = self.modes('usb13', '13-1', '13-1.6', '13-1.7')
        for k, m in after.items():
            self.assertEqual(m, before[k] if k.startswith('13-1.7/') else 0, k)   # the sibling is untouched
        # a recorded 644 comes back as 644, which copying from a 444 sibling attribute never could
        out = self.run_script('unshield', '13-1.6', str(self.owner.pid))
        self.assertIn('restored 25 attribute(s), 0 gone', out)
        self.assertEqual(self.modes('usb13', '13-1', '13-1.6', '13-1.7'), before)
        self.assertFalse((self.state / '13-1.6').exists())

    def test_a_shield_on_a_root_port_device_covers_leaf_and_root_only(self):
        out = self.run_script('shield', '13-1', str(self.owner.pid))
        self.assertIn('on 13-1,usb13 ', out)
        self.assertEqual(mode(self.dev / '13-1.6/serial'), 0o444)

    def test_overlapping_shields_are_refused_and_touch_nothing(self):
        self.run_script('shield', '13-1.6', str(self.owner.pid))
        before = self.modes('13-1.7')
        out = self.run_script('shield', '13-1.7', str(self.owner.pid), ok=False)
        self.assertIn('already covered by the shield on 13-1.6', out)
        self.assertEqual(self.modes('13-1.7'), before)
        self.assertFalse((self.state / '13-1.7').exists())

    def test_an_attribute_that_is_not_a_regular_file_stops_the_shield_before_any_change(self):
        (self.dev / 'usb13/product').unlink()
        os.symlink('/proc/version', self.dev / 'usb13/product')
        before = self.modes('13-1', '13-1.6')
        out = self.run_script('shield', '13-1.6', str(self.owner.pid), ok=False)
        self.assertIn('cannot inspect usb13/product (not a regular file); nothing changed', out)
        self.assertEqual(self.modes('13-1', '13-1.6'), before)
        self.assertEqual([p.name for p in self.state.glob('*')], ['.lock'])

    def test_a_failed_acquisition_rolls_back_and_keeps_no_record(self):
        # the root hub is a REAL one: its attributes stat fine but refuse chmod to a
        # non-root caller (EPERM), after the leaf and parent were already zeroed
        real = Path('/sys/bus/usb/devices/usb1')
        if not (real / 'serial').exists():
            self.skipTest('no real root hub to borrow')
        shutil.rmtree(self.dev / 'usb13')
        os.symlink(real, self.dev / 'usb13')
        real_modes = {a: mode(real / a) for a in ATTRS if (real / a).exists()}
        before = self.modes('13-1', '13-1.6')
        out = self.run_script('shield', '13-1.6', str(self.owner.pid), ok=False)
        self.assertIn('chmod 000 usb13/', out)
        self.assertIn('rolled back 16 attribute(s), no record kept', out)
        self.assertEqual(self.modes('13-1', '13-1.6'), before)
        self.assertEqual({a: mode(real / a) for a in real_modes}, real_modes)
        self.assertEqual([p.name for p in self.state.glob('*')], ['.lock'])

    def test_concurrent_shields_on_a_shared_hub_admit_exactly_one(self):
        env = dict(os.environ, USB_RECOVER_SYSFS=str(self.sys), USB_RECOVER_STATE=str(self.state))
        procs = [subprocess.Popen(['bash', str(SCRIPT), 'shield', bp, str(self.owner.pid)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                 for bp in ('13-1.6', '13-1.7')]
        outs = [(p.wait(), p.communicate()[0]) for p in procs]
        codes = sorted(rc for rc, _ in outs)
        self.assertEqual(codes, [0, 1], outs)
        loser = next(o for rc, o in outs if rc)
        self.assertIn('already covered by the shield on', loser)
        winner, = [bp for bp in ('13-1.6', '13-1.7') if (self.state / bp).exists()]
        other = '13-1.7' if winner == '13-1.6' else '13-1.6'
        self.assertEqual(mode(self.dev / other / 'serial'), 0o444)
        self.assertEqual(mode(self.dev / 'usb13/serial'), 0)

    def test_an_attribute_that_cannot_be_inspected_keeps_the_record(self):
        self.run_script('shield', '13-1.6', str(self.owner.pid))
        os.chmod(self.dev / 'usb13', 0)           # EACCES on every root-hub attribute, not ENOENT
        self.addCleanup(os.chmod, self.dev / 'usb13', 0o755)
        out = self.run_script('unshield', '13-1.6', str(self.owner.pid), ok=False)
        self.assertIn('could not restore usb13/', out)
        self.assertIn('record', out)
        self.assertIn('kept (restored 16, gone 0)', out)
        self.assertTrue((self.state / '13-1.6').exists())
        self.assertIn('9 uninspectable', self.run_script('shield-status'))
        os.chmod(self.dev / 'usb13', 0o755)
        out = self.run_script('unshield', '13-1.6', str(self.owner.pid))
        self.assertIn('restored 25 attribute(s)', out)     # the 16 again (same mode) plus the 9
        self.assertEqual(mode(self.dev / 'usb13/bConfigurationValue'), 0o644)

    def test_unshield_skips_objects_that_re_enumerated_or_vanished(self):
        self.run_script('shield', '13-1.6', str(self.owner.pid))
        # the leaf re-enumerated: same path, new inodes, kernel-fresh modes. The old objects are
        # moved aside, not deleted: a filesystem that reuses freed inode numbers (CI's does) would
        # otherwise hand the new leaf the old inodes and the script would rightly restore them.
        gone = Path(self.td.name) / 'gone'
        gone.mkdir()
        (self.dev / '13-1.6').rename(gone / '13-1.6')
        self.add('13-1.6')
        # the parent hub vanished entirely
        (self.dev / '13-1').rename(gone / '13-1')
        out = self.run_script('unshield', '13-1.6', str(self.owner.pid))
        self.assertIn('restored 9 attribute(s), 16 gone', out)
        self.assertEqual(mode(self.dev / 'usb13/bConfigurationValue'), 0o644)
        self.assertEqual(mode(self.dev / '13-1.6/serial'), 0o444)      # the new object's own mode, untouched
        self.assertFalse((self.state / '13-1.6').exists())

    def test_a_live_foreign_owner_blocks_unshield_and_a_dead_one_does_not(self):
        self.run_script('shield', '13-1.6', str(self.owner.pid))
        out = self.run_script('unshield', '13-1.6', str(os.getpid()), ok=False)
        self.assertIn(f'shielded by live pid {self.owner.pid}', out)
        out = self.run_script('unshield', '13-1.6', ok=False)
        self.assertIn('live pid', out)
        self.assertEqual(mode(self.dev / 'usb13/serial'), 0)
        self.assertIn(f'owner pid {self.owner.pid} alive; 25 attribute(s) still shielded', self.run_script('shield-status'))
        self.owner.send_signal(signal.SIGKILL)
        self.owner.wait()
        self.assertIn(f'owner pid {self.owner.pid} dead', self.run_script('shield-status', '13-1.6'))
        out = self.run_script('unshield', '13-1.6')       # stale record: no pid needed
        self.assertIn('restored 25', out)
        self.assertIn('no shields recorded', self.run_script('shield-status'))

    def test_a_reused_pid_is_not_the_owner(self):
        self.run_script('shield', '13-1.6', str(self.owner.pid))
        rec = self.state / '13-1.6'
        lines = rec.read_text().splitlines()
        pid, start, boot = lines[0].split()[1:]
        lines[0] = f'owner {pid} {int(start) - 1} {boot}'     # same pid, different start time
        rec.write_text('\n'.join(lines) + '\n')
        self.assertIn('dead', self.run_script('shield-status', '13-1.6'))

    def test_a_failed_rollback_keeps_the_record_for_a_later_unshield(self):
        real = Path('/sys/bus/usb/devices/usb1')
        if not (real / 'serial').exists():
            self.skipTest('no real root hub to borrow')
        shutil.rmtree(self.dev / 'usb13')
        os.symlink(real, self.dev / 'usb13')            # acquisition fails at the root hub (EPERM)...
        env = {'USB_RECOVER_TEST_FAIL_CHMOD': str(self.dev / '13-1/bMaxPower')}   # ...and one rollback chmod fails
        out = self.run_script('shield', '13-1.6', str(self.owner.pid), ok=False, env=env)
        self.assertIn('rollback incomplete: 13-1/bMaxPower (chmod failed: injected)', out)
        self.assertIn('KEPT for unshield', out)
        self.assertTrue((self.state / '13-1.6').exists())
        self.assertEqual(mode(self.dev / '13-1/bMaxPower'), 0)
        self.assertIn('1 attribute(s) still shielded, 24 recorded but not shielded', self.run_script('shield-status'))
        out = self.run_script('unshield', '13-1.6', str(self.owner.pid))
        self.assertIn('restored 25 attribute(s), 0 gone', out)
        self.assertEqual(mode(self.dev / '13-1/bMaxPower'), 0o444)
        self.assertFalse((self.state / '13-1.6').exists())

    def counted(self, *args, ok=True):
        """run_script with python3 behind a counter: (output, interpreter starts)."""
        bindir = Path(self.td.name) / 'bin'
        log = Path(self.td.name) / 'py.log'
        if not bindir.exists():
            bindir.mkdir()
            real = shutil.which('python3')
            (bindir / 'python3').write_text(f'#!/bin/sh\necho x >> {log}\nexec {real} "$@"\n')
            os.chmod(bindir / 'python3', 0o755)
        log.write_text('')
        out = self.run_script(*args, ok=ok, env={'PATH': f'{bindir}:{os.environ["PATH"]}'})
        return out, len(log.read_text().split())

    def test_each_verb_starts_one_interpreter_for_every_attribute(self):
        """One python3 per attribute was 52 starts to shield one leaf and 25 to unshield it."""
        self.assertEqual(self.counted('shield', '13-1.6', str(self.owner.pid))[1], 1)
        self.assertEqual(self.counted('shield', '13-1.7', str(self.owner.pid), ok=False)[1], 0)   # overlap: refused in bash
        saved = Path(self.td.name) / 'saved'
        (self.state / '13-1.6').rename(saved)           # out of the way of the overlap check
        self.counted('shield', '13-1.7', str(self.owner.pid))
        saved.rename(self.state / '13-1.6')
        out, n = self.counted('shield-status')
        self.assertEqual(n, 1, 'two records, one interpreter')
        self.assertIn('13-1.6: owner pid', out)
        self.assertIn('13-1.7: owner pid', out)
        self.assertEqual(self.counted('unshield', '13-1.6', str(self.owner.pid))[1], 1)

    def test_a_failed_shield_rolls_back_in_the_same_interpreter(self):
        real = Path('/sys/bus/usb/devices/usb1')
        if not (real / 'serial').exists():
            self.skipTest('no real root hub to borrow')
        shutil.rmtree(self.dev / 'usb13')
        os.symlink(real, self.dev / 'usb13')            # acquisition fails at the root hub (EPERM)
        out, n = self.counted('shield', '13-1.6', str(self.owner.pid), ok=False)
        self.assertIn('rolled back', out)
        self.assertEqual(n, 1)

    def test_the_other_actions_still_dispatch(self):
        out = self.run_script('resolve', '/dev/null', ok=False)
        self.assertIn('could not find parent USB device', out)
        self.assertNotIn('command not found', out)

    def test_arguments_are_checked(self):
        self.assertIn('bad usb path', self.run_script('shield', '../etc', str(self.owner.pid), ok=False))
        self.assertIn('is not a pid', self.run_script('shield', '13-1.6', ok=False))
        self.assertIn('not a running process', self.run_script('shield', '13-1.6', '4194300', ok=False))
        self.assertIn('no such usb object', self.run_script('shield', '13-2', str(self.owner.pid), ok=False))
        self.assertIn('no shield record', self.run_script('unshield', '13-1.6', ok=False))

    def test_usage_lists_the_full_path_and_every_verb_but_no_record_format(self):
        out = self.run_script(ok=False)
        self.assertIn('sudo <skill dir>/scripts/usb_recover.sh <verb>', out)
        for verb in ('authorized', 'hub-authorize', 'root-cycle', 'hub-cycle', 'pci-rebind', 'pci-bind', 'resolve',
                     'shield ', 'unshield', 'shield-status', 'verbs'):
            self.assertIn(f'#   {verb}', out)
        self.assertNotIn('owner <pid>', out)



# every delay shrunk but supervised's 0.2 s poll: it counts those to its bound, which would end early; `sleep`
# resolved before the stub shadows it on PATH
SHORT_SLEEP = f'[ "$1" = 0.2 ] || set -- 0.05\nexec {shutil.which("sleep")} "$1"\n'
SLEEP = f'#!/bin/sh\n{SHORT_SLEEP}'
WRITE_BOUND = '2'   # s: what a hung request costs a test, and what one that must succeed gets
# a stub's re-enumeration of $TARGET: a copy (new inode) behind the same link, the original kept as $old.gone
REENUM_SH = ('old=$(readlink "$USB_RECOVER_SYSFS/bus/usb/devices/$TARGET"); '
             'mv "$old" "$old.gone" && cp -r "$old.gone" "$old"')
UDEVADM = '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$UDEVADM_ARGV"\n[ -n "$UDEVADM_PATH" ] || exit 1\necho "$UDEVADM_PATH"\n'


def default_signals():
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):    # a worker may start us with SIGINT ignored
        signal.signal(sig, signal.SIG_DFL)


class VerbTree(Tree):
    """The fake tree with udevadm and sleep stubs on PATH."""

    def setUp(self):
        super().setUp()
        self.stubs = Path(self.td.name) / 'bin'
        self.stubs.mkdir()
        self.argv = Path(self.td.name) / 'argv'
        # the script's settle sleeps (authorized, pci-rebind, the root-cycle poll) shrink 20x
        for name, text in (('udevadm', UDEVADM), ('sleep', SLEEP)):
            (self.stubs / name).write_text(text)
            (self.stubs / name).chmod(0o755)
        # sysfs busports are symlinks: re-enumeration replaces the target directory behind the same link
        self.targets = Path(self.td.name) / 'targets'
        self.targets.mkdir()
        (self.dev / '13-1.6').rename(self.targets / '13-1.6.gen1')
        (self.dev / '13-1.6').symlink_to(self.targets / '13-1.6.gen1')
        self.stub_env = {'PATH': f'{self.stubs}:{os.environ["PATH"]}', 'UDEVADM_ARGV': str(self.argv),
                         'TARGET': '13-1.6'}
        for d in ('13-1.6', '13-1.7'):
            os.chmod(self.dev / d / 'serial', 0o644)
            (self.dev / d / 'authorized').write_text('1\n')
            (self.dev / d / 'idVendor').write_text('2e8a\n')
            (self.dev / d / 'idProduct').write_text('000c\n')
            (self.dev / d / 'devnum').write_text('7\n')
        (self.dev / '13-1.6' / 'serial').write_text('PROBE-SN\n')
        pci = self.sys / 'bus/pci'
        for addr, cls, drv in (('0000:05:00.0', '0x0c0330', 'xhci_hcd'), ('0000:06:00.0', '0x0c0330', None),
                               ('0000:07:00.0', '0x020000', 'e1000e')):
            d = pci / 'devices' / addr
            d.mkdir(parents=True)
            (d / 'class').write_text(cls + '\n')
            if drv:
                (pci / 'drivers' / drv).mkdir(parents=True, exist_ok=True)
                (d / 'driver').symlink_to(pci / 'drivers' / drv)
        for drv in ('xhci_hcd', 'xhci-pci-renesas'):
            (pci / 'drivers' / drv).mkdir(parents=True, exist_ok=True)
            for f in ('bind', 'unbind'):
                (pci / 'drivers' / drv / f).write_text('')

    def verb(self, *args, ok=True, code=None, **env):
        return self.run_script(*args, ok=ok, env={**self.stub_env, **env}, code=code)

    def start(self, *args, **env):
        """The script in the background, in its own process group, for a test to signal."""
        e = {**os.environ, 'USB_RECOVER_SYSFS': str(self.sys), 'USB_RECOVER_STATE': str(self.state),
             **self.stub_env, **env}
        p = subprocess.Popen(['bash', str(SCRIPT), *args], env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, start_new_session=True, preexec_fn=default_signals)
        self.addCleanup(p.wait)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        return p

    def reap_survivor(self, pidfile):
        """The pid a stub left in PIDFILE when it outlived the script, killed at cleanup."""
        pid = int(Path(pidfile).read_text())
        self.addCleanup(lambda: os.path.exists(f'/proc/{pid}') and os.kill(pid, signal.SIGKILL))
        return pid

    def fifo(self, path):
        """Replace the attribute with a FIFO held open here, so every write to it is kept in order."""
        path.unlink()
        os.mkfifo(path)
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        return fd

    def writes(self, fd):
        try:
            return os.read(fd, 4096).decode()
        except BlockingIOError:
            return ''


@unittest.skipIf(os.geteuid() == 0, 'the fake-tree seams are ignored under root')
class Verbs(VerbTree):
    """authorized, pci-rebind, pci-bind and resolve against the fake tree, with a udevadm stub
    on PATH: argument checks and the exact calls."""

    def test_authorized_writes_zero_then_one(self):
        auth = self.fifo(self.dev / '13-1.6' / 'authorized')
        out = self.verb('authorized', '13-1.6')
        self.assertIn('re-authorized 13-1.6', out)
        self.assertEqual(self.writes(auth), '0\n1\n')
        self.assertIn('bad usb path', self.verb('authorized', '../x', code=3))
        self.assertIn('no such usb device: 13-9', self.verb('authorized', '13-9', code=3))
        (self.dev / '13-1.6' / 'authorized').unlink()
        self.assertIn('no such usb device: 13-1.6', self.verb('authorized', '13-1.6', code=3))

    def test_verbs_lists_every_verb_without_a_target(self):
        out = self.verb('verbs', code=0)
        arms = re.findall(r'^  ([a-z-]+)\)$', SCRIPT.read_text(), re.M)
        self.assertIn('hub-authorize', arms)
        self.assertEqual(sorted(out.split()), sorted(arms))
        self.assertEqual(out, ''.join(f'{v}\n' for v in out.split()))

    def test_pci_rebind_unbinds_then_binds_the_usb_controller_only(self):
        unbind = self.fifo(self.sys / 'bus/pci/drivers/xhci_hcd/unbind')
        bind = self.fifo(self.sys / 'bus/pci/drivers/xhci_hcd/bind')
        seen = []
        import threading
        stop = threading.Event()

        def watch():      # which of the two receives its write first
            while not stop.is_set():
                for name, fd in (('unbind', unbind), ('bind', bind)):
                    got = self.writes(fd)
                    if got:
                        seen.append((name, got))
                time.sleep(0.01)
        th = threading.Thread(target=watch, daemon=True)
        th.start()
        out = self.verb('pci-rebind', '0000:05:00.0')
        stop.set()
        th.join()
        for name, fd in (('unbind', unbind), ('bind', bind)):     # whatever landed after the last poll
            got = self.writes(fd)
            if got:
                seen.append((name, got))
        self.assertIn('rebound pci 0000:05:00.0 (xhci_hcd)', out)
        self.assertEqual(seen, [('unbind', '0000:05:00.0\n'), ('bind', '0000:05:00.0\n')])
        # every refusal before the unbind is exit 3, which hil_reserve.py reads as nothing written
        self.assertIn('is not a USB controller (class 0x020000)', self.verb('pci-rebind', '0000:07:00.0', code=3))
        self.assertIn('no driver bound to 0000:06:00.0', self.verb('pci-rebind', '0000:06:00.0', code=3))
        self.assertIn('bad pci addr', self.verb('pci-rebind', '05:00.0', code=3))
        self.assertIn('no such pci device: 0000:09:00.0', self.verb('pci-rebind', '0000:09:00.0', code=3))

    def test_pci_bind_refuses_a_bound_controller_and_tries_the_xhci_drivers_in_order(self):
        self.assertIn('already has a driver bound', self.verb('pci-bind', '0000:05:00.0', code=3))
        self.assertIn('is not a USB controller', self.verb('pci-bind', '0000:07:00.0', code=3))
        out = self.verb('pci-bind', '0000:06:00.0')
        self.assertIn('bound pci 0000:06:00.0 (xhci-pci-renesas)', out)       # the first candidate that binds
        self.assertEqual((self.sys / 'bus/pci/drivers/xhci-pci-renesas/bind').read_text(), '0000:06:00.0\n')
        renesas = self.sys / 'bus/pci/drivers/xhci-pci-renesas/bind'
        renesas.unlink()
        renesas.mkdir()                                                        # its write fails: fall through
        out = self.verb('pci-bind', '0000:06:00.0')
        self.assertIn('bound pci 0000:06:00.0 (xhci_hcd)', out)
        out = self.verb('pci-bind', '0000:06:00.0', 'xhci_hcd')
        self.assertIn('bound pci 0000:06:00.0 (xhci_hcd)', out)
        self.assertIn('no such pci driver: nope', self.verb('pci-bind', '0000:06:00.0', 'nope', code=3))
        self.assertIn('bad driver name', self.verb('pci-bind', '0000:06:00.0', '../x', code=3))
        (self.sys / 'bus/pci/drivers/xhci_hcd/bind').rename(self.sys / 'bus/pci/drivers/xhci_hcd/bind.off')
        self.assertIn('could not bind 0000:06:00.0 with a known xHCI driver',     # bind writes were tried
                      self.verb('pci-bind', '0000:06:00.0', code=1))
        renesas.rmdir()                                                        # no candidate: nothing written
        self.assertIn('no known xHCI driver is loaded to bind 0000:06:00.0',
                      self.verb('pci-bind', '0000:06:00.0', code=3))

    def test_resolve_walks_up_to_the_usb_device(self):
        for a in ('busnum', 'devnum', 'authorized'):
            (self.dev / '13-1.6' / a).write_text('1\n')
        iface = self.dev / '13-1.6' / '13-1.6:1.0' / 'tty' / 'ttyACM3'
        iface.mkdir(parents=True)
        node = Path(self.td.name) / 'ttyACM3'
        node.write_text('')
        out = self.verb('resolve', str(node), UDEVADM_PATH='/bus/usb/devices/13-1.6/13-1.6:1.0/tty/ttyACM3')
        self.assertEqual(out.strip(), '13-1.6')
        self.assertEqual(self.argv.read_text().split(), ['info', '-q', 'path', '-n', str(node)])
        self.assertIn('could not find parent USB device', self.verb('resolve', str(node), UDEVADM_PATH='/class/tty', ok=False))
        self.assertIn('udevadm failed', self.verb('resolve', str(node), UDEVADM_PATH='', ok=False))
        self.assertIn('no such device node', self.verb('resolve', str(node) + '.missing', ok=False))

    def test_shield_status_distinguishes_no_state_from_state_it_cannot_inspect(self):
        self.assertIn('no shields recorded', self.run_script('shield-status'))        # no dir at all
        self.state.mkdir()
        os.chmod(self.state, 0)
        self.addCleanup(os.chmod, self.state, 0o700)
        out = self.run_script('shield-status', ok=False)
        self.assertIn(f'cannot inspect {self.state} (', out)
        self.assertNotIn('no shields', out)
        os.chmod(self.state, 0o700)
        rec = self.state / '13-1.6'
        rec.write_text('owner 1 1 x\n')
        os.chmod(self.state, 0o400)                                                 # listable, not searchable
        out = self.run_script('shield-status', ok=False)
        self.assertIn('no search permission', out)
        self.assertNotIn('no shields', out)
        os.chmod(self.state, 0o700)
        os.chmod(rec, 0)                                                            # a record it cannot read
        self.addCleanup(os.chmod, rec, 0o600)
        out = self.run_script('shield-status', ok=False)
        self.assertIn(f'cannot inspect {rec} (run with sudo)', out)
        parent = Path(self.td.name) / 'closed'
        parent.mkdir()
        os.chmod(parent, 0)                                                         # an inaccessible ancestor
        self.addCleanup(os.chmod, parent, 0o700)
        out = self.run_script('shield-status', ok=False, env={'USB_RECOVER_STATE': str(parent / 'state')})
        self.assertIn('cannot inspect', out)
        self.assertNotIn('no shields', out)


UHUBCTL_CALLED = '#!/bin/sh\necho "$@" >> "$UHUBCTL_CALLS"\n'   # neither cycle may reach it
# the poll's sleep re-enumerates the target once the port came back on (disable reads 0);
# OFF_HANG stretches the off delay (`sleep 2`) so a test can interrupt it
REENUM_SLEEP = f'''#!/bin/sh
[ -n "$OFF_HANG" ] && [ "$1" = 2 ] && exec {shutil.which("sleep")} 30
if [ -n "$REENUM" ] && [ "$(wc -l < "$WRITES" 2>/dev/null)" = 2 ] && [ ! -e "$REENUM.done" ]; then
  {REENUM_SH}
  touch "$REENUM.done"
fi
{SHORT_SLEEP}'''
# `sh -c WRITE sh FILE VALUE`: logs every write, hangs that of $HANG_VALUE and holds that of 0 back $SLOW_ON s
SH = f'''#!/bin/sh
[ "$1" = -c ] && [ -n "$WRITES" ] && echo "$5" >> "$WRITES"
[ "$1" = -c ] && [ -n "$HANG_VALUE" ] && [ "$5" = "$HANG_VALUE" ] && exec {shutil.which("sleep")} 1000
[ "$1" = -c ] && [ -n "$SLOW_ON" ] && [ "$5" = 0 ] && {shutil.which("sleep")} "$SLOW_ON"
exec {shutil.which("sh")} "$@"
'''


@unittest.skipIf(os.geteuid() == 0, 'the fake-tree seams are ignored under root')
class HubCycle(VerbTree):
    """hub-cycle writes the hub port's `disable` 1 then 0 for a leaf, never calls uhubctl,
    refuses everything else before any write (exit 3), restores power after a failed or
    interrupted cycle, and succeeds only when the target re-enumerated."""

    def setUp(self):
        super().setUp()
        (self.dev / '13-1' / 'bDeviceClass').write_text('09\n')
        (self.targets / '13-1.6.gen1' / 'bDeviceClass').write_text('00\n')
        port = self.dev / '13-1' / '13-1:1.0' / '13-1-port6'
        port.mkdir(parents=True)
        self.disable = port / 'disable'
        self.disable.write_text('0\n')
        self.write_log = Path(self.td.name) / 'writes'
        self.uhubctl_calls = Path(self.td.name) / 'uhubctl-calls'
        for name, text in (('uhubctl', UHUBCTL_CALLED), ('sleep', REENUM_SLEEP), ('sh', SH)):
            (self.stubs / name).write_text(text)
            (self.stubs / name).chmod(0o755)
        self.stub_env.update(UHUBCTL_CALLS=str(self.uhubctl_calls), DISABLE=str(self.disable),
                             WRITES=str(self.write_log), USB_RECOVER_PORT_WRITE_TIMEOUT=WRITE_BOUND)

    def cycle(self, *args, code=None, **env):
        return self.verb('hub-cycle', *args, code=code, **env)

    def written(self):
        return self.write_log.read_text().split() if self.write_log.exists() else []

    def test_a_leaf_is_cycled_off_then_on_and_must_re_enumerate(self):
        out = self.cycle('13-1.6', 'PROBE-SN', REENUM=str(Path(self.td.name) / 'reenum'))
        self.assertIn('hub-cycled 13-1 port 6: 13-1.6 re-enumerated', out)
        self.assertEqual(self.written(), ['1', '0'])
        self.assertEqual(self.disable.read_text().strip(), '0')
        out = self.cycle('13-1.6', code=1)                       # no re-enumeration: a failure
        self.assertIn('did not re-enumerate after cycling 13-1 port 6', out)
        self.assertFalse(self.uhubctl_calls.exists())

    def test_everything_else_is_refused_before_any_write(self):
        cases = [(('13-1',), 'on a root port'),
                 (('13-1.6', 'OTHER-SN'), "expected 'OTHER-SN'"),
                 (('13-1.9',), 'no such usb device')]
        serial = self.targets / '13-1.6.gen1' / 'serial'
        serial.unlink()
        self.assertIn('has no readable serial', self.cycle('13-1.6', code=3))
        serial.write_text('PROBE-SN\n')
        (self.targets / '13-1.6.gen1' / 'bDeviceClass').unlink()
        self.assertIn("cannot read 13-1.6's class", self.cycle('13-1.6', code=3))
        (self.targets / '13-1.6.gen1' / 'bDeviceClass').write_text('00\n')
        for args, says in cases:
            with self.subTest(says=says):
                self.assertIn(says, self.cycle(*args, code=3))
                self.assertEqual(self.written(), [])
        (self.targets / '13-1.6.gen1' / 'bDeviceClass').write_text('09\n')
        self.assertIn('is a hub; only a leaf', self.cycle('13-1.6', code=3))
        (self.targets / '13-1.6.gen1' / 'bDeviceClass').write_text('00\n')
        (self.dev / '13-1' / 'bDeviceClass').write_text('00\n')
        self.assertIn('13-1 is not a hub', self.cycle('13-1.6', code=3))
        (self.dev / '13-1' / 'bDeviceClass').write_text('09\n')
        self.disable.unlink()
        self.assertIn('no port control file', self.cycle('13-1.6', code=3))
        self.assertEqual(self.written(), [])
        self.assertFalse(self.uhubctl_calls.exists())

    def test_a_wedged_leaf_is_left_to_root_cycle(self):
        serial = self.targets / '13-1.6.gen1' / 'serial'
        serial.unlink()
        os.mkfifo(serial)                                         # a read that never answers
        self.assertIn('did not answer (wedged)', self.cycle('13-1.6', code=3))
        self.assertEqual(self.written(), [])
        self.assertFalse(self.uhubctl_calls.exists())

    def test_a_hung_off_write_still_powers_the_port_back_on(self):
        out = self.cycle('13-1.6', code=1, HANG_VALUE='1')
        self.assertIn('failed (off 124, on 0); power-on restored', out)
        self.assertEqual(self.written(), ['1', '0'])

    def test_a_timeout_that_is_not_a_positive_integer_is_never_evaluated(self):
        marker = Path(self.td.name) / 'evaluated'
        out = self.cycle('13-1.6', REENUM=str(Path(self.td.name) / 'reenum'),
                         USB_RECOVER_PORT_WRITE_TIMEOUT=f'PPID[$(touch {marker})]')
        self.assertIn('re-enumerated', out)
        self.assertEqual(self.written(), ['1', '0'])
        self.assertFalse(marker.exists())

    def test_a_signal_just_after_the_off_was_reaped_does_not_fail_the_power_on(self):
        """bash (5.2.37 trap.c:557) notes a signal for `wait` until another builtin runs, so the next `wait`
        answers 128+n for a request that exited 0. An exported `wait` holds the shell there, on assignments and
        [[ ]] only, once the off's own has returned."""
        reaped = Path(self.td.name) / 'reaped'
        wait = ('() { builtin wait "$@"; waited=$?; if [[ ! -e "$REAPED" ]]; then > "$REAPED"; '
                'until [[ -n "$interrupted" ]]; do waited=$waited; done; fi; return $waited; }')
        p = self.start('hub-cycle', '13-1.6', REAPED=str(reaped), **{'BASH_FUNC_wait%%': wait})
        wait_for(self, reaped.exists, 'the off request never returned')
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 1, out)
        self.assertIn('failed (off 0, on 0, interrupted); power-on restored', out)
        self.assertEqual(self.written(), ['1', '0'])

    def test_a_failed_on_write_is_reported_not_restored(self):
        out = self.cycle('13-1.6', code=1, HANG_VALUE='0')
        self.assertIn('power-on NOT restored', out)

    def test_a_group_signal_during_the_off_delay_still_powers_the_port_back_on(self):
        """hil_reserve forwards SIGTERM to the command's process group, sleep included."""
        p = self.start('hub-cycle', '13-1.6', OFF_HANG='1')
        for _ in range(500):
            if self.written() == ['1']:
                break
            time.sleep(0.01)
        time.sleep(0.2)                                           # into the off delay
        os.killpg(p.pid, signal.SIGTERM)
        out, _ = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 1, out)
        self.assertIn('interrupted); power-on restored', out)
        self.assertEqual(self.written(), ['1', '0'])
        self.assertEqual(self.disable.read_text().strip(), '0')

    def test_an_interrupted_cycle_powers_the_port_back_on_and_fails(self):
        """A slow power-on included: the restore gets its whole bound."""
        p = self.start('hub-cycle', '13-1.6', HANG_VALUE='1', SLOW_ON='1')
        for _ in range(200):
            if self.written():
                break
            time.sleep(0.01)
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 1, out)
        self.assertIn('interrupted); power-on restored', out)
        self.assertEqual(self.written(), ['1', '0'])


# `sh -c WRITE sh FILE VALUE` from reauthorize: logs "<value> <its directory>" for every write; the
# value in HANG_VALUE hangs, FAIL_VALUE fails, SURVIVE_VALUE ignores USR2 (the tests' KILL_SIG);
# REPLACE re-enumerates the target (a copy, new inode, behind the same link) before the first write
AUTH_SH = f'''#!/bin/sh
[ "$1" = -c ] || exec {shutil.which("sh")} "$@"
if [ -n "$REPLACE" ] && [ ! -e "$REPLACE" ]; then
  {REENUM_SH}
  echo new > "$old/authorized"; touch "$REPLACE"
fi
echo "$5 $(pwd -P)" >> "$WRITES"
[ "$5" = "$HANG_VALUE" ] && exec {shutil.which("sleep")} 1000
[ "$5" = "$FAIL_VALUE" ] && exit 1
if [ "$5" = "$SURVIVE_VALUE" ]; then echo $$ > "$WRITES.pid"; trap '' USR2; exec {shutil.which("sleep")} 30 >/dev/null 2>&1; fi
exec {shutil.which("sh")} "$@"
'''
# SETTLE_HANG stretches the settle (`sleep 1`) so a test can interrupt it; SETTLE_REPLACE
# re-enumerates the target during it, between the 0-write and the 1-write
AUTH_SLEEP = f'''#!/bin/sh
[ -n "$SETTLE_HANG" ] && [ "$1" = 1 ] && touch "$SETTLE_HANG" && exec {shutil.which("sleep")} 30
if [ -n "$SETTLE_REPLACE" ] && [ "$1" = 1 ]; then
  {REENUM_SH}
  echo new > "$old/authorized"
fi
{SHORT_SLEEP}'''


@unittest.skipIf(os.geteuid() == 0, 'the fake-tree seams are ignored under root')
class HubAuthorize(VerbTree):
    """hub-authorize writes the hub's `authorized` 0 then 1 in the directory it checked against the
    caller's token, refuses every mismatch before any write (exit 3), writes 1 after a failed or
    interrupted 0 unless a writer survived, and never exits 3 once a write was attempted."""

    def setUp(self):
        super().setUp()
        (self.dev / '13-1').rename(self.targets / '13-1.gen1')
        (self.dev / '13-1').symlink_to(self.targets / '13-1.gen1')
        self.hub = self.targets / '13-1.gen1'
        for a, v in (('bDeviceClass', '09'), ('idVendor', '05e3'), ('idProduct', '0610'), ('busnum', '13'),
                     ('devnum', '2'), ('authorized', '1')):
            (self.hub / a).write_text(v + '\n')
        self.write_log = Path(self.td.name) / 'writes'
        for name, text in (('sh', AUTH_SH), ('sleep', AUTH_SLEEP)):
            (self.stubs / name).write_text(text)
            (self.stubs / name).chmod(0o755)
        self.stub_env.update(WRITES=str(self.write_log), TARGET='13-1', USB_RECOVER_PORT_WRITE_TIMEOUT=WRITE_BOUND,
                             USB_RECOVER_TEST_KILL_SIG='USR2')

    def token(self, name='13-1', **change):
        d = (self.dev / name).resolve()
        st = os.stat(d)
        f = {'st_dev': st.st_dev, 'st_ino': st.st_ino,
             **{a: (d / a).read_text().strip() for a in ('idVendor', 'idProduct', 'busnum', 'devnum')}, **change}
        return ':'.join(str(f[k]) for k in ('st_dev', 'st_ino', 'idVendor', 'idProduct', 'busnum', 'devnum'))

    def written(self):
        return [line.split() for line in self.write_log.read_text().splitlines()] if self.write_log.exists() else []

    def values(self):
        return [v for v, _ in self.written()]

    def await_file(self, path):
        for _ in range(500):
            if path.exists() and path.read_text():
                return
            time.sleep(0.01)
        self.fail(f'{path} never appeared')

    def test_the_hub_is_deauthorized_then_reauthorized_in_its_own_directory(self):
        out = self.verb('hub-authorize', '13-1', self.token(), code=0)
        self.assertIn('hub-authorize: 13-1 is hub 05e3:0610 (bus 13 dev 2)', out)
        self.assertIn('authorization sequence completed for 13-1; recovery of its children is for the caller', out)
        self.assertEqual(self.written(), [['0', str(self.hub)], ['1', str(self.hub)]])
        self.assertEqual((self.hub / 'authorized').read_text(), '1\n')

    def test_a_missing_or_malformed_token_is_refused_before_any_write(self):
        tok = self.token()
        for args in (('13-1',), ('13-1', ''), ('13-1', 'x'), ('13-1', tok.rsplit(':', 1)[0]),
                     ('13-1', tok + ':1'), ('13-1', tok.replace('05e3', '05E3')), ('13-1', tok.replace('05e3', '5e3'))):
            with self.subTest(args=args):
                self.assertIn('is not st_dev:st_ino:idVendor:idProduct:busnum:devnum',
                              self.verb('hub-authorize', *args, code=3))
        self.assertIn('bad usb path', self.verb('hub-authorize', '../x', tok, code=3))
        self.assertIn('no such usb device: 13-9', self.verb('hub-authorize', '13-9', tok, code=3))
        self.assertEqual(self.written(), [])

    def test_every_field_that_differs_from_the_token_is_refused_by_name(self):
        st = os.stat(self.hub)
        for field, value in (('st_dev', st.st_dev + 1), ('st_ino', st.st_ino + 1), ('idVendor', '05e4'),
                             ('idProduct', '0611'), ('busnum', '14'), ('devnum', '3')):
            with self.subTest(field=field):
                out = self.verb('hub-authorize', '13-1', self.token(**{field: value}), code=3)
                self.assertIn(f"13-1's {field} is '", out)
                self.assertIn(f"the token's is '{value}' — stale busport or a replaced device", out)
        self.assertEqual(self.written(), [])

    def test_a_re_enumerated_hub_with_the_same_descriptors_and_address_is_refused(self):
        tok = self.token()
        # moved aside, not deleted, so the copy cannot be handed the freed inode
        self.hub.rename(self.targets / '13-1.gone')
        shutil.copytree(self.targets / '13-1.gone', self.hub)
        self.assertIn("13-1's st_ino is", self.verb('hub-authorize', '13-1', tok, code=3))
        self.assertEqual(self.written(), [])

    def test_a_device_that_is_not_a_hub_is_refused(self):
        (self.dev / '13-1.6' / 'busnum').write_text('13\n')
        (self.dev / '13-1.6' / 'bDeviceClass').write_text('00\n')
        leaf = self.token('13-1.6')
        self.assertIn('13-1.6 is not a hub (class 00)', self.verb('hub-authorize', '13-1.6', leaf, code=3))
        tok = self.token()
        (self.hub / 'bDeviceClass').write_text('00\n')
        self.assertIn('13-1 is not a hub (class 00)', self.verb('hub-authorize', '13-1', tok, code=3))
        (self.hub / 'bDeviceClass').unlink()
        self.assertIn("cannot read 13-1's class", self.verb('hub-authorize', '13-1', tok, code=3))
        self.assertEqual(self.written(), [])

    def test_authorized_must_exist_and_read_1(self):
        tok = self.token()
        (self.hub / 'authorized').write_text('0\n')
        self.assertIn("13-1's authorized reads '0', not 1", self.verb('hub-authorize', '13-1', tok, code=3))
        (self.hub / 'authorized').unlink()
        self.assertIn("cannot read 13-1's authorized", self.verb('hub-authorize', '13-1', tok, code=3))
        self.assertEqual(self.written(), [])

    def test_a_hub_replaced_after_the_check_is_never_written_through_the_busport(self):
        out = self.verb('hub-authorize', '13-1', self.token(), code=0, REPLACE=str(Path(self.td.name) / 'replaced'))
        self.assertIn('authorization sequence completed', out)
        gone = str(self.targets / '13-1.gen1.gone')
        self.assertEqual(self.written(), [['0', gone], ['1', gone]])
        self.assertEqual((self.hub / 'authorized').read_text(), 'new\n')    # the replacement is untouched

    def test_a_hub_replaced_during_the_settle_gets_its_authorization_in_the_retained_directory(self):
        out = self.verb('hub-authorize', '13-1', self.token(), code=0, SETTLE_REPLACE='1')
        self.assertIn('authorization sequence completed', out)
        gone = self.targets / '13-1.gen1.gone'
        self.assertEqual(self.written(), [['0', str(self.hub)], ['1', str(gone)]])   # the 0 went in before the move
        self.assertEqual((gone / 'authorized').read_text(), '1\n')
        self.assertEqual((self.hub / 'authorized').read_text(), 'new\n')    # the replacement is untouched

    def test_a_failed_or_hung_deauthorization_is_followed_by_one_authorization(self):
        for env, says in (({'FAIL_VALUE': '0'}, 'failed (off 1, on 0); authorization restored'),
                          ({'HANG_VALUE': '0'}, 'failed (off 124, on 0); authorization restored')):
            with self.subTest(env=env):
                self.write_log.unlink(missing_ok=True)
                self.assertIn(says, self.verb('hub-authorize', '13-1', self.token(), code=1, **env))
                self.assertEqual(self.values(), ['0', '1'])

    def test_a_failed_authorization_is_reported_and_never_exit_3(self):
        out = self.verb('hub-authorize', '13-1', self.token(), code=1, FAIL_VALUE='1')
        self.assertIn('failed (off 0, on 1); authorization NOT restored (1)', out)
        self.assertEqual(self.values(), ['0', '1'])

    def test_a_surviving_deauthorization_gets_no_competing_write(self):
        out = self.verb('hub-authorize', '13-1', self.token(), code=1, SURVIVE_VALUE='0')
        pid = self.reap_survivor(f'{self.write_log}.pid')
        self.assertIn(f'failed (off 125, on 0); authorization not attempted: pid {pid} survived', out)
        self.assertEqual(self.values(), ['0'])

    def test_a_surviving_authorization_is_reported(self):
        out = self.verb('hub-authorize', '13-1', self.token(), code=1, SURVIVE_VALUE='1')
        pid = self.reap_survivor(f'{self.write_log}.pid')
        self.assertIn(f'(off 0, on 125); authorization NOT restored (125): pid {pid} survived', out)

    def test_a_signal_during_the_deauthorization_still_authorizes(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig.name):
                self.write_log.unlink(missing_ok=True)
                p = self.start('hub-authorize', '13-1', self.token(), HANG_VALUE='0')
                self.await_file(self.write_log)
                p.send_signal(sig)
                out, _ = p.communicate(timeout=10)
                self.assertEqual(p.returncode, 1, out)
                self.assertIn('failed (off 124, on 0, interrupted); authorization restored', out)
                self.assertEqual(self.values(), ['0', '1'])

    def test_a_group_signal_during_the_settle_still_authorizes(self):
        hang = Path(self.td.name) / 'settling'
        p = self.start('hub-authorize', '13-1', self.token(), SETTLE_HANG=str(hang))
        for _ in range(500):
            if hang.exists():
                break
            time.sleep(0.01)
        os.killpg(p.pid, signal.SIGTERM)
        out, _ = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 1, out)
        self.assertIn('failed (off 0, on 0, interrupted); authorization restored', out)
        self.assertEqual(self.values(), ['0', '1'])
        self.assertEqual((self.hub / 'authorized').read_text(), '1\n')

    def test_authorized_shares_the_bounded_sequence_without_a_token(self):
        out = self.verb('authorized', '13-1.6', code=1, HANG_VALUE='0', TARGET='13-1.6')
        self.assertIn('authorized: authorization of 13-1.6 failed (off 124, on 0); authorization restored', out)
        self.assertEqual(self.values(), ['0', '1'])


# root_port_cycle.py: logs each run; RPC_<VERB> = ok (default) | fail | refuse | exit143 | hang (killed at the
# bound) | survive (ignores USR2, the tests' KILL_SIG, so it outlives the "SIGKILL") | slow (0.5 s,
# then ok); hang and slow touch $RPC_CALLS.hang on entry; a clean `on` re-enumerates the target
RPC = f'''#!/bin/sh
echo "$*" >> "$RPC_CALLS"
eval "mode=\\${{RPC_$1:-ok}}"
case "$mode" in
  fail) exit 1 ;;
  refuse) echo "root_port_cycle: $1 refused: stub" >&2; exit 3 ;;
  exit143) exit 143 ;;
  hang) touch "$RPC_CALLS.hang"; exec {shutil.which("sleep")} 30 ;;
  survive) echo $$ > "$RPC_CALLS.pid"; trap '' USR2; exec {shutil.which("sleep")} 30 >/dev/null 2>&1 ;;
  slow) touch "$RPC_CALLS.hang"; {shutil.which("sleep")} 0.5 ;;
esac
[ "$1" = check ] && echo 189:1536:4242
if [ "$1" = on ] && [ -n "$REENUM" ]; then
  {REENUM_SH}
fi
exit 0
'''
# OFF_HANG stretches the off delay (`sleep 5`) so a test can interrupt it
ROOT_SLEEP = f'''#!/bin/sh
[ -n "$OFF_HANG" ] && [ "$1" = 5 ] && touch "$RPC_CALLS.hang" && exec {shutil.which("sleep")} 30
{SHORT_SLEEP}'''


@unittest.skipIf(os.geteuid() == 0, 'the fake-tree seams are ignored under root')
class RootCycle(VerbTree):
    """root-cycle runs root_port_cycle.py check, off, on (each supervised), never uhubctl or a
    `disable` write; refuses before the power-off with exit 3 and fails with 1 from it on; restores
    power after a failed or interrupted off unless a run survived; and succeeds only when the
    target re-enumerated."""

    def setUp(self):
        super().setUp()
        self.calls = Path(self.td.name) / 'rpc-calls'
        self.uhubctl_calls = Path(self.td.name) / 'uhubctl-calls'
        for name, text in (('root_port_cycle.py', RPC), ('uhubctl', UHUBCTL_CALLED), ('sleep', ROOT_SLEEP)):
            (self.stubs / name).write_text(text)
            (self.stubs / name).chmod(0o755)
        self.stub_env.update(USB_RECOVER_ROOT_PORT_CYCLE=str(self.stubs / 'root_port_cycle.py'),
                             RPC_CALLS=str(self.calls), UHUBCTL_CALLS=str(self.uhubctl_calls),
                             USB_RECOVER_PORT_WRITE_TIMEOUT=WRITE_BOUND, USB_RECOVER_TEST_KILL_SIG='USR2')

    def cycle(self, *args, code, **env):
        return self.verb('root-cycle', *args, code=code, **env)

    def ran(self):
        return [line.split()[0] for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def signal_on_hang(self, p, group=True):
        """SIGTERM once a stub entered its hang: to the process group, or to the shell only."""
        hang = Path(str(self.calls) + '.hang')
        for _ in range(500):
            if hang.exists():
                break
            time.sleep(0.01)
        hang.unlink()
        if group:
            os.killpg(p.pid, signal.SIGTERM)
        else:
            p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=10)
        return p.returncode, out

    def test_check_off_on_go_to_the_root_port_and_success_needs_a_new_inode(self):
        out = self.cycle('13-1.6', 'PROBE-SN', code=0, REENUM='1')
        self.assertIn('root-cycled 13 port 1: 13-1.6 re-enumerated (devnum 7', out)
        self.assertIn('target 13-1.6 is 2e8a:000c serial=PROBE-SN', out)
        self.assertEqual(self.calls.read_text().splitlines(),
                         ['check 13 1', 'off 13 1 189:1536:4242', 'on 13 1 189:1536:4242'])
        self.assertFalse(self.uhubctl_calls.exists())
        self.calls.unlink()
        out = self.cycle('13-1.6', code=1)                         # nothing re-enumerated: same inode
        self.assertIn('did not re-enumerate after cycling bus 13 port 1', out)
        self.assertEqual(self.ran(), ['check', 'off', 'on'])

    def test_refusals_before_the_power_off_are_exit_3(self):
        self.assertIn("has serial 'PROBE-SN', expected 'OTHER-SN'", self.cycle('13-1.6', 'OTHER-SN', code=3))
        self.assertIn('no such usb device: 13-9', self.cycle('13-9', code=3))
        self.assertIn('bad usb path', self.cycle('../x', code=3))
        self.assertEqual(self.ran(), [])
        out = self.cycle('13-1.6', code=3, RPC_check='refuse')
        self.assertIn('check refused: stub', out)
        self.assertIn('root-cycle: bus 13 port 1 refused (above); nothing switched', out)
        self.assertEqual(self.ran(), ['check'])
        self.assertFalse(self.uhubctl_calls.exists())

    def test_a_missing_serial_is_a_mismatch_not_a_timeout(self):
        (self.dev / '13-1.6' / 'serial').unlink()
        self.assertIn("has serial '', expected 'PROBE-SN'", self.cycle('13-1.6', 'PROBE-SN', code=3))
        self.assertEqual(self.ran(), [])

    def test_a_serial_that_does_not_answer_warns_and_proceeds(self):
        self.fifo(self.dev / '13-1.6' / 'serial')               # the wedge: a read that never answers
        out = self.cycle('13-1.6', 'PROBE-SN', code=0, REENUM='1')
        self.assertIn("root-cycle: WARNING 13-1.6's serial did not answer (it is wedged), so 'PROBE-SN' could NOT"
                      " be confirmed; proceeding", out)
        self.assertEqual(self.ran(), ['check', 'off', 'on'])
        self.assertIn('root-cycled 13 port 1: 13-1.6 re-enumerated', out)

    def test_a_check_that_fails_hangs_or_survives_ends_before_the_power_off(self):
        for mode, says in (('fail', 'check of bus 13 port 1 failed (1); nothing switched'),
                           ('hang', 'check of bus 13 port 1 failed (124); nothing switched'),
                           ('survive', 'check of bus 13 port 1 failed (125): pid ')):
            with self.subTest(mode=mode):
                self.calls.unlink(missing_ok=True)
                out = self.cycle('13-1.6', code=1, RPC_check=mode)
                self.assertIn(says, out)
                self.assertEqual(self.ran(), ['check'])
                if mode == 'survive':
                    pid = self.reap_survivor(f'{self.calls}.pid')
                    self.assertIn(f'pid {pid} survived; nothing switched, no further request', out)

    def test_a_failed_or_hung_off_still_powers_the_port_back_on_and_fails(self):
        for mode, code in (('fail', 1), ('hang', 124), ('refuse', 3), ('exit143', 143)):
            with self.subTest(mode=mode):
                self.calls.unlink(missing_ok=True)
                out = self.cycle('13-1.6', code=1, RPC_off=mode, REENUM='1')
                self.assertIn(f'failed (off {code}, on 0); power-on restored', out)
                self.assertEqual(self.ran(), ['check', 'off', 'on'])

    def test_a_failed_or_refused_on_is_reported_not_restored_and_never_exit_3(self):
        for mode, code in (('fail', 1), ('refuse', 3), ('exit143', 143)):
            with self.subTest(mode=mode):
                out = self.cycle('13-1.6', code=1, RPC_on=mode)
                self.assertIn(f'failed (off 0, on {code}); power-on NOT restored ({code})', out)

    def test_a_surviving_off_sends_no_on(self):
        out = self.cycle('13-1.6', code=1, RPC_off='survive')
        pid = self.reap_survivor(f'{self.calls}.pid')
        self.assertIn(f'failed (off 125, on 0); power-on not attempted: pid {pid} survived', out)
        self.assertEqual(self.ran(), ['check', 'off'])

    def test_a_surviving_on_is_reported(self):
        out = self.cycle('13-1.6', code=1, RPC_on='survive')
        pid = self.reap_survivor(f'{self.calls}.pid')
        self.assertIn(f'(off 0, on 125); power-on NOT restored (125): pid {pid} survived', out)

    def test_a_group_signal_during_the_check_aborts_without_the_power_off(self):
        rc, out = self.signal_on_hang(self.start('root-cycle', '13-1.6', RPC_check='hang'))
        self.assertEqual(rc, 1, out)
        self.assertIn('interrupted before the power-off; nothing switched', out)
        self.assertEqual(self.ran(), ['check'])

    def test_a_signal_to_the_shell_during_a_check_that_succeeds_aborts_without_the_power_off(self):
        """The check completes and prints its token; the checks before the off still stop it."""
        p = self.start('root-cycle', '13-1.6', RPC_check='slow',
                       USB_RECOVER_PORT_WRITE_TIMEOUT='10')                  # well inside the bound
        rc, out = self.signal_on_hang(p, group=False)
        self.assertNotIn('failed (', out)
        self.assertEqual(rc, 1, out)
        self.assertIn('interrupted before the power-off; nothing switched', out)
        self.assertEqual(self.ran(), ['check'])

    def test_a_signal_after_the_check_passed_but_before_the_off_still_switches_nothing(self):
        """An exported `echo` overrides the builtin and signals the shell from its `cycling` line,
        which runs after the check's verdict and before the off request."""
        echo = '() { [[ "$*" == "root-cycle: cycling "* ]] && kill -TERM $$; builtin echo "$@"; }'
        out = self.cycle('13-1.6', code=1, **{'BASH_FUNC_echo%%': echo})
        self.assertIn('interrupted before the power-off; nothing switched', out)
        self.assertNotIn('failed (', out)
        self.assertEqual(self.ran(), ['check'])

    def test_a_group_signal_during_the_off_or_its_delay_still_powers_the_port_back_on_once(self):
        for env, says in (({'RPC_off': 'hang'}, 'failed (off 143, on 0, interrupted)'),
                          ({'OFF_HANG': '1'}, 'failed (off 0, on 0, interrupted)')):
            with self.subTest(env=env):
                self.calls.unlink(missing_ok=True)
                rc, out = self.signal_on_hang(self.start('root-cycle', '13-1.6', **env))
                self.assertEqual(rc, 1, out)
                self.assertIn(f'{says}; power-on restored', out)
                self.assertEqual(self.ran(), ['check', 'off', 'on'])


JLINK_RESET = SCRIPT.with_name('jlink_reset.py')
TRANSCRIPT = Path(__file__).resolve().parent / 'data/hil_flash/jlink/V9.78-stm32f407disco-halt-r-go.txt'
# `sudo -n usb_recover.sh VERB ...`: runs it; fails $SUDO_FAIL's verb instead, and sends TERM to its caller once
# $SUDO_TERM's verb ended, before the caller can see that
SUDO = '''#!/bin/sh
shift
[ "$2" = "$SUDO_FAIL" ] && { echo "stub: $2 failed"; exit 1; }
"$@"; rc=$?
[ "$2" = "$SUDO_TERM" ] && kill -TERM $PPID
exit $rc
'''
# logs its argv, command file (its last argument) and the leaf's serial mode; $JLINK_HANG hangs it once they are logged
JLINKEXE = f'''#!/bin/sh
for f; do :; done
{{ echo "$f"; stat -c %a "$LEAF/serial"; echo "$*"; cat "$f"; }} > "$JLINK_LOG.part"
mv "$JLINK_LOG.part" "$JLINK_LOG"
[ -n "$JLINK_HANG" ] && exec {shutil.which("sleep")} 30
cat "$JLINK_OUT"
'''


@unittest.skipIf(os.geteuid() == 0, 'the fake-tree seams are ignored under root')
class JLinkReset(Tree):
    """jlink_reset.py with the real shield under a sudo stub: JLinkExe runs only behind it, and every way out
    afterwards puts the modes back."""

    def setUp(self):
        super().setUp()
        root = Path(self.td.name)
        self.stubs, self.tmp, self.log = root / 'bin', root / 'tmp', root / 'jlink-log'
        self.stubs.mkdir()
        self.tmp.mkdir()
        for name, text in (('sudo', SUDO), ('JLinkExe', JLINKEXE)):
            (self.stubs / name).write_text(text)
            (self.stubs / name).chmod(0o755)
        for name, cls in (('13-1', '09'), ('13-1.6', '00')):
            (self.dev / name / 'bDeviceClass').write_text(f'{cls}\n')
        self.before = self.modes('usb13', '13-1', '13-1.6')
        self.env = {**os.environ, 'PATH': f'{self.stubs}:{os.environ["PATH"]}', 'TMPDIR': str(self.tmp),
                    'USB_RECOVER_SYSFS': str(self.sys), 'USB_RECOVER_STATE': str(self.state),
                    'LEAF': str(self.dev / '13-1.6'), 'JLINK_LOG': str(self.log), 'JLINK_OUT': str(TRANSCRIPT)}

    def start(self, *args, **env):
        p = subprocess.Popen([sys.executable, str(JLINK_RESET), *args], env={**self.env, **env}, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=default_signals)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def reset(self, *args, code, **env):
        p = self.start(*(args or ('13-1.6', '000773661813', '-device', 'stm32f407vg')), **env)
        out, _ = p.communicate(timeout=30)
        self.assertEqual(p.returncode, code, out)
        return out

    def assert_unshielded(self):
        self.assertEqual(self.modes('usb13', '13-1', '13-1.6'), self.before)
        self.assertFalse((self.state / '13-1.6').exists())
        self.assertEqual(list(self.tmp.iterdir()), [], 'a command file was left behind')

    def test_the_reset_runs_behind_the_shield_and_is_read_from_the_output(self):
        out = self.reset(code=0)
        self.assertIn('Reset: Reset device via AIRCR.SYSRESETREQ.', out)
        self.assertIn('reset through J-Link 000773661813', out)
        path, serial_mode, argv, *script = self.log.read_text().splitlines()
        self.assertEqual(serial_mode, '0')
        self.assertIn('-USB 000773661813 -device stm32f407vg ', argv)
        self.assertEqual(script, ['halt', 'r', 'go', 'exit'])
        self.assertEqual(Path(path).parent, self.tmp)
        self.assert_unshielded()

    def test_no_jlinkexe_without_a_shield(self):
        self.run_script('shield', '13-1.7', str(self.owner.pid))        # another recovery's, over the shared hub
        held = self.modes('usb13', '13-1', '13-1.6')
        out = self.reset(code=3)
        self.assertIn('already covered by the shield on 13-1.7', out)
        self.assertIn('nothing was reset', out)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.modes('usb13', '13-1', '13-1.6'), held)

    def test_what_is_no_dut_to_shield_is_refused_before_the_shield(self):
        dut = ('000773661813', '-device', 'stm32f407vg')
        for args, says in ((('13-1.9', *dut), 'no DUT at 13-1.9'), (('13-1', *dut), '13-1 is a hub'),
                           (('../x', *dut), 'is not a busport'), (('13-1.6', 'a b', *dut[1:]), 'is not a probe serial'),
                           (('13-1.6', dut[0], '-speed', '4000'), 'name no -device')):
            with self.subTest(says=says):
                self.assertIn(says, self.reset(*args, code=3))
        self.reset('13-1.6', '000773661813', code=2)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.log.exists())

    def test_a_session_that_exits_0_without_the_reset_fails_and_is_unshielded(self):
        bad = Path(self.td.name) / 'bad.txt'
        bad.write_text(TRANSCRIPT.read_text().replace('Reset: Reset device via AIRCR.SYSRESETREQ.\n', ''))
        out = self.reset(code=1, JLINK_OUT=str(bad))
        self.assertIn("NOT shown to be reset: 'r' did not complete", out)
        self.assert_unshielded()

    def test_an_interrupted_session_is_unshielded(self):
        for sig, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 143)):
            with self.subTest(sig=sig.name):
                self.log.unlink(missing_ok=True)
                p = self.start('13-1.6', '000773661813', '-device', 'stm32f407vg', JLINK_HANG='1')
                wait_for(self, self.log.exists, 'JLinkExe never started')
                p.send_signal(sig)
                out, _ = p.communicate(timeout=30)
                self.assertEqual(p.returncode, code, out)
                self.assertIn('unshielded 13-1.6', out)
                self.assert_unshielded()

    def test_a_signal_during_the_shield_or_the_unshield_waits_for_it(self):
        out = self.reset(code=143, SUDO_TERM='shield')
        self.assertIn('unshielded 13-1.6', out)
        self.assertFalse(self.log.exists(), 'JLinkExe ran after the interrupt')
        self.assert_unshielded()
        self.assertIn('unshielded 13-1.6', self.reset(code=143, SUDO_TERM='unshield'))
        self.assert_unshielded()

    def test_a_closed_stderr_after_the_shield_still_unshields(self):
        reader, writer = os.pipe()
        os.close(reader)
        self.addCleanup(os.close, writer)
        p = subprocess.run([sys.executable, str(JLINK_RESET), '13-1.6', '000773661813', '-device', 'stm32f407vg'],
                           env=self.env, stdout=subprocess.DEVNULL, stderr=writer, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertTrue(self.state.exists(), 'the shield never ran')
        self.assertFalse(self.log.exists(), 'JLinkExe ran after the failed print')
        self.assert_unshielded()

    def test_a_failed_unshield_fails_the_run_and_names_its_command(self):
        out = self.reset(code=1, SUDO_FAIL='unshield')
        self.assertIn(f'STILL SHIELDED: run `sudo {SCRIPT} unshield 13-1.6`', out)
        self.run_script('unshield', '13-1.6')                            # its owner is gone: no pid needed
        self.assert_unshielded()


if __name__ == '__main__':
    unittest.main()
