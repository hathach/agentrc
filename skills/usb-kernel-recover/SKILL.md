---
name: usb-kernel-recover
description: Use when a USB device or fixture on a HIL host (a rig, a bench PC) is wedged, not enumerating, or when processes touching USB (testusb, JLinkExe, uhubctl, openocd, libusb tools) hang in D state. Linux-host side only; a bus owned by a TinyUSB host is out of reach. Who may run which rung, the board's recovery flasher and the host's rosters come from the project's HIL contract.
---

# USB recovery on a HIL host (Linux kernel side)

**The rule:** a wedged usbfs ioctl holds that device's `device_lock`
(`usbdev_do_ioctl` takes `usb_lock_device`, the uninterruptible variant —
v6.12.96 devio.c:2609) and the driver under it waits in a plain
`wait_for_completion()` with no timeout (usbtest.c:1404; `usb_sg_wait`,
message.c:765). Nothing that also takes that lock can help. Only two levers
don't: **failing the URB at the device** (rung 1) and **the port-side data-line
drop** (rung 2).

The project's HIL contract (`hil` skill) owns the rest: which rung a dispatch may
reach, the board's recovery flasher, the rosters a host-wide reservation covers, and
the host's own layout and limits. `<skill dir>` below is this skill's directory, the
installed copy or the project's pinned one, as its contract says; the script runs
under `sudo` by path.

## 1. Triage: find the holder

```bash
ps -eo pid,stat,etimes,wchan:22,args | awk '$2 ~ /D/'
sudo cat /proc/<pid>/stack          # never opens the node, so it cannot block
```

- **`S` = victim.** Lock-taking sysfs *reads* use `usb_lock_device_interruptible`
  (sysfs.c:124-139, 11 sites), so readers are killable and `timeout` bounds them.
  Ignore them; they unwind by themselves.
- **`D` = the holder, or a writer that took the uninterruptible path.**

| Stack shows | Meaning | Go to |
|---|---|---|
| `test_queue [usbtest]` → `usbtest_ioctl` → `usbdev_ioctl` | **owner, holds the lock**, waiting on queued transfers | rung 1 (DUT), then recheck; park-flash if no disconnect follows |
| `usbdev_ioctl` + another driver-module wait | **owner, holds the lock** | inspect the wait; rung 3 — terminal if the permitted reset/disconnect cannot release it |
| `usbdev_ioctl`, no driver frames | owner waiting on a URB | rung 1 (DUT) / rung 2 (probe) |
| `usbdev_open`, sysfs reads | victim | ignore |
| `tee .../usbtest/bind`, `unbind` | **victim that SPREADS it** | stop issuing them |
| `hub_event` in a kworker | teardown stuck behind an owner | find and recover the owner first; rung 3 if its wait cannot be released |

Driver-bind writes are not passive: `__device_driver_lock` (drivers/base/dd.c)
takes `device_lock()` uninterruptibly **and `device_lock(parent)`**, because
`usb_bus_type` sets `.need_parent_lock = true` (driver.c:2048) — each one holds
the HUB's lock, which is how one wedged port takes a whole bus down.

A `test_queue` owner waits with no timeout for its queued URBs (usbtest.c:2126,
v6.12.113); `complicated_callback` stops resubmitting after a failed URB and
completes the wait once none is pending (usbtest.c:1926-1968). One occurrence
(ci.lan, 2026-11-24, tinyusb's `ea4088_quickstart`, `testusb -t 28`) cleared at
rung 1 with no reboot. In this occurrence the reset was followed by disconnect,
the queue's error report (`during the test, 32 errors out of 0`, with `-g 32`
queued URBs on test 28, a bulk read) and owner exit, consistent with outstanding
transfers completing or failing until the callback released the wait (rung 1's
mechanism).

For this `test_queue` case:

- **Cleared:** the owner exits, the DUT re-enumerates and a fresh D-state check
  finds no holder. A flasher exit or a disconnect line alone is not enough.
- **Disconnected, owner still in D state:** rung 3 only once rung 1 has issued
  the reset — the flasher reported it, or, where the reset cannot reach the
  peripheral, park-flash's flasher reported a successful flash — and a fresh
  D-state check, taken after the disconnect and the pending URB completions had
  time to settle, still finds the owner.
- **Rung 1's flasher reports no reset, owner still in D state:** no reset
  was issued, so never rung 3. A probe it cannot reach goes to rung 2 unless
  rung 2 already ran (see the park-flash bullet); any other failure goes to
  the contract's terminal recovery.
- **No DUT `USB disconnect` line after a reported reset, owner still in D state
  at a fresh check:** park-flash next. A task holding or waiting on the DUT's
  parent hub, a device-level bind/unbind writer (`__device_driver_lock`, above)
  or a `hub_event` kworker for that hub, holds that line back: `hub_event` takes
  the hub's lock (`usb_lock_device(hdev)`) before `usb_disconnect` logs it
  (hub.c). With such a task the missing line shows neither that the reset
  missed the peripheral nor that it reached it, so it never counts as the
  disconnect rung 3 needs; park-flash's outcome, below, decides.
- **That park-flash's flasher reports a successful flash, still no
  disconnect:** if a fresh check still finds the owner, escalate to rung 3, or
  to the contract's terminal recovery where the dispatch may not reach it.
- **Park-flash reports no successful flash:** it proves nothing. A probe it
  cannot reach goes to rung 2; any other failure goes to the contract's
  terminal recovery, never rung 3. After a successful rung 2, take a fresh
  D-state check and triage again by this list: the owner gone and the DUT back
  is Cleared; an owner still holding the DUT gets rung 1 again through the
  restored probe, then a fresh check triaged by this list again, so
  park-flash runs only where a bullet above sends it. Rung 2 runs once per
  wedge: a failed root-cycle, or a probe unreachable after one, restored in
  between or not, goes to the contract's terminal recovery.
- **Owner exited, another holder remains at a fresh check:** triage that one
  by its stack.
- **No holder left, no DUT:** the lock is free, so this is no longer a kernel
  wedge. If the DUT still has a sysfs node, use section 4; with none,
  `authorized` has nothing to act on, so go straight to the board's own
  recovery (park-flash). Never rung 3.

No D state at all, but one hub's ports failing enumeration over and over: section 3a.

Map the holder to a busport with **lock-free attrs only** (`devnum`, `idVendor`,
`idProduct` are `usb_descriptor_attr*`, plain `sysfs_emit`, sysfs.c:688-705):

```bash
for d in /sys/bus/usb/devices/<bus>-*/; do
  [ "$(cat $d/devnum)" = "<devnum>" ] && echo "$d $(cat $d/idVendor):$(cat $d/idProduct)"
done
grep -l <SERIAL> /sys/bus/usb/devices/*/serial    # only on a HEALTHY device
```

## 2. Shield first (prerequisite for anything using libusb)

A wedged device blocks every enumerator that reads its locking attributes —
JLinkExe, uhubctl, openocd's HID fallback. `chmod 000` makes the VFS reject the
read before `->show()` runs, so they skip it and keep enumerating. `chmod` never
blocks (inode setattr, no `show()`), so it works on a fully wedged device.

```bash
sudo <skill dir>/scripts/usb_recover.sh shield <busport> $$    # leaf + parent hub + root hub, modes recorded first
sudo <skill dir>/scripts/usb_recover.sh shield-status          # who holds what, owner alive/dead, what re-enumerated
sudo <skill dir>/scripts/usb_recover.sh unshield <busport> $$  # restore the recorded modes; the owner pid, or none once it is dead
```

- The owner pid is the recovery session (your shell, the orchestrating process),
  not the short-lived `sudo`: a stale shield is one whose owner is gone, and
  `shield-status` says so. Never unshield blindly; a live foreign owner is refused.
- The root hub is shared, so a second shield touching it is refused: finish or
  unshield the first one.
- **Run the recovery tool as NON-root**: root has `CAP_DAC_OVERRIDE`, ignores the
  `000`, and blocks anyway.
- Leaf shields vanish on re-enumeration (new kobject, new inodes); `unshield`
  restores only the surviving originals and reports the rest as gone. It never
  copies modes from a sibling: two of the nine are 644 where the rest are 444.
- **JLinkExe always needs it**, even with `-USB`/`-SelectEmuBySN`: to find its probe
  it reads `product`, `serial` and `bNumInterfaces` of every USB device on the host
  (strace, 2026-09-21), and those are served under each device's lock.
- **Not needed for a convoy-safe flasher**: openocd pinned with `vid_pid` or over
  `interface/jlink.cfg`, `stlink.cfg` or `ti-icdi.cfg` (`hil_flash.convoy_safe`), and
  `STM32_Programmer_CLI`, skip a foreign device before `libusb_open` and read no other
  device's locking attributes. Over `stlink.cfg` or `ti-icdi.cfg`, another probe of the
  same kind is skipped only with `adapter usb location` pinned (rung 1). The contract's
  Recovery says which of the board's flashers is convoy-safe.
- The state dir is root-owned: `shield-status` without `sudo` cannot read it and says
  so, never "no shields".

## 3. The rungs — go straight to the one triage names

**Rung 1 — wedged DUT: reset it through its own probe.** The contract's Recovery
names the board's recovery flasher (its `flasher_recover`, else its primary flasher, both
from agentrc's board registry, `hil` skill) and the probe serial. A convoy-safe one (section 2) needs no shield, so a
J-Link board with a `flasher_recover` goes there first, not to JLinkExe below; for openocd:

```bash
openocd -c "tcl_port disabled" -c "gdb_port disabled" -c "telnet_port disabled" \
        -c "adapter serial <probe-sn>" <vid_pid> <location> <flasher args> -c "init; reset run; shutdown"
```

`<vid_pid>` is `-c "adapter usb vid_pid <ids>"`, `<ids>` verbatim from the recovery flasher's
own `vid_pid` roster field (`0xVVVV 0xPPPP` pairs), which `<flasher args>` never carries, else
empty. Over `interface/cmsis-dap.cfg` only that pin makes the command convoy-safe, and only on
the bulk backend: the HID fallback a v1 probe or a failed bulk open takes enumerates every HID
device, so a wedged HID DUT still needs the shield (section 2). An openocd flasher with neither
the pin nor a convoy-safe interface runs behind the shield too. The gdb port binds in `init`; all three
listeners are off, as in `hil_flash.openocd_cmd_base`.

Over `interface/stlink.cfg`, `interface/ti-icdi.cfg` or
`target/wch-riscv.cfg`, `<location>` is `-c "adapter usb location <bus-port>"`, else
empty: without it `jtag_libusb_open` opens every probe of that kind to read its serial,
and blocks on a wedged one. Take the probe's bus-port from udev's record, never from the
`serial` attribute, which is read under the device lock:

```bash
ports=$(for d in /sys/bus/usb/devices/[0-9]*-*/; do
  [ -e "$d/dev" ] || continue          # an interface directory: no device node
  if grep -sqxF "E:ID_SERIAL_SHORT=<probe-sn>" "/run/udev/data/c$(cat "$d/dev")"; then basename "$d"; fi
done)
echo "${ports:-none}"; [ "$(wc -w <<< "$ports")" -eq 1 ]
```

It fails unless exactly one bus-port matches: then stop. Stop too at one over 15 characters: it does not fit
`adapter usb location` (`usb_observe.usb_location_ok`); udev records no serial with a
byte outside 0x20-0x7f (an old ST-LINK/V2's raw one), and normalizes others
(`usb_observe.udev_serial`); `hil_flash._probe_busport` matches those as openocd does.

When the flasher args name `target/rp2350.cfg`, halt both cores first, as the
harness's `reset_openocd` does: openocd's SMP reset leaves core1 running while core0
resets, and an RCP fault there can leave core0 stalled in its NMI handler (`hil_flash.py`):

```bash
openocd -c "tcl_port disabled" -c "gdb_port disabled" -c "telnet_port disabled" \
        -c "adapter serial <probe-sn>" <vid_pid> <flasher args> -c init -c "catch halt" \
        -c "init; reset run; shutdown"
```

For an ST-LINK, this rung's first openocd command (not the `catch halt` one, which is the RP2350's) with
`-f interface/stlink.cfg` in its `<flasher args>`, never `STM32_Programmer_CLI sn=`, which can reset another
ST-LINK's board. The exception is a board whose recovery flasher is `stlink` (`hil` skill, Flashers): it resets
through `STM32_Programmer_CLI`.

Any other runs only behind the shield (section 2), then unshield. For a J-Link board without a `flasher_recover`,
one script shields, runs JLinkExe only if that took, and unshields on every way out, an interrupt's included:

```bash
<skill dir>/scripts/jlink_reset.py <DUT busport> <probe-sn> <flasher args>     # as the user, not under sudo
```

- `<DUT busport>` is the wedged DUT's own (section 1 maps it), not its probe's or its hub's. A parked or silent DUT has
  no sysfs node, so it is no kernel wedge and needs no shield (section 1's no-holder case). The script refuses it, and a
  hub: never shield the hub in the DUT's place, other boards share it.
- `<flasher args>` are the board's registry `args` as they stand (`-device <DEV>`).
- Exit 0 is the reset itself, read from JLinkExe's output (`Reset: Reset device via AIRCR.SYSRESETREQ.`, or the
  device's own reset script ending; `hil_flash.jlink_problem`), since JLinkExe can exit 0 with every command failed.
  Exit 1 prints that output with the reason: an output shape it does not know counts as not shown, so read it before
  calling the reset missing. `STILL SHIELDED` names the unshield to run by hand. Exit 3: nothing was reset.

Reset **before** park-flash: non-destructive (the firmware under test survives
for autopsy), no flash wear, and no bad park image — a `wfe`/`wfi` park has
bricked SWD on mimxrt1064_evk and max32666fthr through a power cycle.
`ResetTarget` measures 128-129 ms; cleared 57 → 0, 26 → 0 and 5 → 0 D-state
processes, single shot each. Mechanism: chip reset drops the pull-up → the
device detaches → the outstanding URBs complete or fail → the completion fires →
the ioctl returns → the lock releases. A disconnect does not flush them under the
lock: `usb_disconnect` reaches `usb_hcd_flush_endpoint` (`-ESHUTDOWN`, hcd.c:1783)
only after `usb_lock_device`, so that flush runs once the owner has let go (hub.c
`usb_disconnect`; usbtest.c's warning above `usbtest_ioctl`).

Works on i.MX RT (`USBCMD.RS` = 0 detaches, RT1050 RM Rev 3 p.2453) **and on
DWC2** — measured 2026-08-16 on stm32f407disco: `r; g` gave
`usb 13-2.2: USB disconnect, device number 107`, re-enumerating 325 ms later.
(A bare **halt** does not: the core keeps running with the pull-up asserted.)

**Park-flash** is the fallback where the reset cannot reach the peripheral; the
project's harness automates it (the contract's Recovery names the flags). Delivery
must be convoy-safe: **openocd pinned with `vid_pid`** or over `interface/jlink.cfg` or
`interface/stlink.cfg` (as in Reset above), or esptool (`-p <ttyACM>`); `STM32_Programmer_CLI`
only for the `stlink` boards excepted there.
JLinkExe needs the shield (section 2).
A harness may also send Reset_TT to a full- or low-speed device's hub before a flash;
that is the harness's own pre-flash lever, not a rung here.

**Rung 2 — wedged PROBE: `root-cycle`.** A probe has no probe to reset it, so the
port-side drop is the only lever left. `scripts/root_port_cycle.py` sends
ClearPortFeature(PORT_POWER), then SetPortFeature(PORT_POWER) 5 s later, to the one root port
feeding the target, over that root hub's own usbfs node. The kernel may power the port again within those
5 s (`ROOT_OFF_SECS` in `usb_recover.sh` has the measurement). The script opens no child, no other
hub and no USB 3 companion bus (uhubctl opened every hub and the root port's children
first, agentrc#149). Its sysfs checks are lock-free, and a check run validates the
root hub and its per-port power switching before the power-off; off and on only
re-verify the root hub's identity. Each run is supervised (15 s, then SIGKILL).

It still takes the root hub's own `device_lock` (`usbdev_open`, every usbfs ioctl:
uninterruptible), so a root hub lock already held, such as `hub_wq` disconnecting the
wedged child under it, blocks it in D state. The script then names the surviving pid,
sends no further request and fails (exit 1). The reservation below then prints a BLOCKER
line with its token, logs the blocker in each board's cleanup log and keeps the host
until `hil_lock.py release --token <token>` once the survivor ended, so one in D state
holds it until the reboot; its logged failure stays open until an operator acknowledges it
(`hil_lock.py resolve`). The software rung failed, so follow the contract's terminal
recovery. It is not a guaranteed escape, only the rung that opens nothing but the root hub.

That is a different lock from the host's **board flocks**, and this rung still needs
those: it bounces every fixture under the root port, including boards another job is
mid-flash on. `hil_reserve.py` (`hil` skill) takes them all, around the cycle:

```bash
python3 <hil skill dir>/scripts/hil_reserve.py run root-cycle <busport> \
    --roster <roster> ... --reason "root-cycle <busport>"
```

One `--roster` per project with boards on this host (the contract's Hosts/rosters
names them). `hil_reserve.py --help` has its
coverage, hold and release rules; a failed cycle releases every lock unless a descendant
survives (above) or its host fence cannot be cleared. Read its BLOCKER line: `holding`
means the host is kept and its token is the one `hil_lock.py release --token` takes;
`released` means the locks are gone and the failure is only logged. A refusal
naming a runner's holder (`hil_test.py`) means CI is mid-test — wait, do not force.
Give it the wedged probe's own busport (e.g. `13-1.6`), not the hub or root port above it (`13-1`):
the script derives the root port itself, the serial guard and the success check both
read the path you pass, and `run` refuses one with no serial, as most hubs have.

What a root-port cycle reaches is the hub's business: a hub declares ganged or per-port
power switching in `wHubCharacteristics` (USB 2.0 §11.11, Table 11-13), and a host
controller may advertise `ppps` yet never drop VBUS, so unless the contract's Limits
say this host cuts power, and since the kernel may end the off time early (above), treat it as a
forced re-enumeration, never a power cycle — a device whose firmware is wedged can ride it out. Success is the
sysfs inode changing, not the requests' exit status.

**Not a rung — a healthy leaf's port power-off/on: `hub-cycle`.** For a device that
still answers, `hil_reserve.py run hub-cycle <busport>`, under the same reservation.
Success proves re-enumeration, not a power cycle. A wedged device is never hub-cycled:
the request runs under the hub's lock, so the script refuses a target whose serial
does not answer, and the rungs above own it. Its guards, timing and the hub-dependent
VBUS caveats are `usb_recover.sh`'s usage and its hub-cycle comment.

**Rung 3 — terminal case: a driver ioctl that OWNS the lock** in a wait the permitted
reset/disconnect cannot release (section 1's table). No software cure:
the task is uninterruptible and SIGKILL is queued, not delivered. Reboot with
**sysrq**, never `reboot(2)` — a graceful reboot runs `device_shutdown()`, which
takes every device lock and stalls on the wedged one.

```bash
echo b | sudo tee /proc/sysrq-trigger     # after: sync; sudo umount -a
```

**Rung 4 — hypervisor**, where the host is a VM and the contract names its
hypervisor: `qm stop <vmid> && qm start <vmid>` from the PVE host, never needed in
eight recorded wedges. A VM *reboot* is not reliable — hubs can latch across the
PCIe reset.

## 3a. If one HUB's children stop enumerating

Signature, all of it: ports of one hub that held working fixtures log the same failures on every
retry, `hub failed to enable device, error -22` or `device not accepting address N, error -22`,
each followed by `WARN: invalid context state for evaluate context command.`; those ports'
`state` (`/sys/bus/usb/devices/<hub>:1.0/<hub>-port<N>/state`, lock-free) never reaches
`configured`; other hubs on the controller enumerate; nothing is in D state (section 1). The
warning is xHCI completion code 19, Context State Error, on the Evaluate Context command that
`xhci_check_ep0_maxpacket` issues for a full-speed device after its first 8 descriptor bytes
(`xhci_evaluate_context_result`, xhci.c, v6.12.121): the controller refuses it unless the device
slot is Default, Addressed or Configured (xHCI Rev 1.2 §4.6.7, p127-128). Why the slot was in
another state is not known. One warning followed by the
device enumerating is not this case and needs nothing.

Reconfigure that hub once, under the reservation, before a controller rebind (3b) or a reboot:

```bash
python3 <hil skill dir>/scripts/hil_reserve.py run hub-authorize <hub busport> \
    --hub-id <vid:pid> --hub-board <lock> ... --roster <roster> ... --reason "hub-authorize <hub busport>"
```

`--hub-id` is the hub's own `idVendor:idProduct`; each `--hub-board` is a board whose probe the
contract's rosters put under this hub, so the reservation can demand it back while it is missing
now. What the reconfigure does is section 4's: no VBUS cut, no controller reset. Only the declared
probes and every node that was there coming back counts as success; anything else is a blocker,
and the next step is triage again (section 1), then 3b. The exception is a `released` blocker naming
the hub's `authorized` reading 0 (its 0 took, its 1 did not; a `holding` one is kept as above until
`hil_lock.py release --token` once its descendants ended, then triage again): the hub is empty, a
retry refuses that 0 and 3b's walk refuses an empty hub, so no reservation recovers it. Restore it
with the bare `sudo <skill dir>/scripts/usb_recover.sh authorized <hub busport>` under a manual hold
of every board lock on the host (the contract's Reservation), as on 2026-12-18 below, and check the
declared probes come back; failing that, a host reboot. `hil_reserve.py --help` has what it
checks, holds and judges; it needs the rig's installed `usb_recover` refreshed by `hil-farm-setup`.

Recorded on ci.lan: on 2026-12-18, hub 11-2 (1a40:0201, a 7-port MTT hub with no serial and no
per-port power switching) had logged this signature about 96 times on each of ports 1, 4, 6 and
7 since 2026-12-17 13:32; one `authorized` of 11-2 under a hold of every board lock, before this
verb existed, brought their four probes back within 2 s. On 2026-12-10, hub 21-2 logged 485 such
warnings in four hours, 474 of them on port 21-2.6, and stopped by itself before anyone touched
it. The cause is unknown on both days, and one recovery does not establish the cure.

## 3b. If the CONTROLLER is dead, not a device

Signature: `xhci-pci-renesas <addr>: Timeout while waiting for setup device
command`, devices on that controller failing to enumerate, or its buses gone —
as opposed to ONE device wedged. The rungs above cannot help; the controller
itself needs re-initialising.

```bash
python3 <hil skill dir>/scripts/hil_reserve.py run pci-rebind <pciaddr> \
    --roster <roster> ... --reason "pci-rebind <pciaddr>"   # unbind + bind the whole xHCI
python3 <hil skill dir>/scripts/hil_reserve.py run pci-bind <pciaddr> \
    --roster <roster> ... --reason "pci-bind <pciaddr>"     # only if it ends up driverless
```

On a successful rebind every fixture re-enumerates, and **the controller's bus numbers may change** (observed both ways:
buses 17 and 18 once came back as 1 and 2, while on 2026-11-24 controller 06's buses 19 and 20 held through all four of
its rebinds), so re-derive busports afterwards from the bus map the reservation prints. Every fixture
on the controller goes down with it, so it runs only under that reservation, given every roster on the host, and only
where the contract's Reservation allows it; `pci-bind` under the same reservation recovers a controller left driverless.
Prerequisites: every project on the host pinned at or after the agentrc whose `hil_lock` checks the host fence, and the
rig's root-owned `/usr/local/sbin/usb_recover`, which the reservation prefers, refreshed by `hil-farm-setup`.
`hil_reserve.py --help` has what it checks, holds and judges.

Measured on ci.lan (uPD720201, Linux 6.12.113, agentrc#236): no rebind stranded its controller in 8 of 8 attempts, 3 of
them with a live synchronous usbfs bulk URB in D state on that controller, which the unbind ended with `ESHUTDOWN`;
every node came back. A holder that keeps the device lock (a usbtest `USBDEVFS_IOCTL` wedge) is unmeasured, so do NOT
reach for it while a device-lock convoy is live — see Common mistakes.

## 4. If nothing is in D state

The device is dead or silent, not wedged. `sudo <skill dir>/scripts/usb_recover.sh authorized
<busport>` deauthorizes and reauthorizes it: `usb_set_configuration(dev, -1)`, then a
configuration chosen again (hub.c `usb_deauthorize_device`, `usb_authorize_device`). It fixes
stale driver/interface state and is no replug: the `usb_device` survives, so a leaf keeps its
sysfs node. A hub keeps its node too, but unconfiguring it unbinds the hub driver, whose
`hub_disconnect` disconnects every child and removes its ports; reconfiguring probes the hub
again, so whatever is attached enumerates afresh. Whether a child comes back is verified, never
inferred, and a hub goes through section 3a's reservation, not this bare verb. If a leaf does not
recover, triage again (section 1) rather than concluding it is wedged.
`resolve <dev-node>` maps `/dev/ttyACM3` → busport.

**It takes `usb_lock_device` uninterruptibly** (hub.c `usb_deauthorize_device`),
so it is safe only while nothing is in D state.

## 5. Before declaring the host healthy

```bash
ps -eo stat,args | awk '$1 ~ /D/' | wc -l    # must be 0
timeout 15 lsusb                             # rc 0 and a sane device count
sudo uhubctl -l <bus> -p <port>              # "0000 off" = never came back
sudo uhubctl -l <bus> -p <port> -a on
```

Observed: 5 boards missing with a completely clean D-state list, because
`usb17-port2` sat at `disable=1`. So name the fixtures you expect: each board's probe present at
its busport with a readable serial, and the kernel log quiet of new enumeration failures (section
3a's signature included) since the recovery; a device count alone does not show which are back.

## Common mistakes

- **`uhubctl -a cycle` on a root port without `-S`.** It writes sysfs
  `disable`, and `disable_store` takes `usb_lock_device(hdev)` uninterruptibly
  then calls `usb_disconnect(child)` inside it (port.c) — against a wedged child
  that blocks while holding the root hub's lock, poisoning the bus.
  `usb_recover.sh` sends the hub request over usbfs instead.
- **`echo 1 > .../remove`** to make a wedged device "go away": `remove_store` is
  the one attribute in sysfs.c taking the uninterruptible `usb_lock_device`
  (sysfs.c:765). It joins the convoy instead of clearing it.
- **`authorized` on anything wedged** — same uninterruptible lock. Driver
  unbind/bind (`/sys/bus/usb/drivers/usb/{unbind,bind}`) does the same
  unconfigure/reconfigure via `usb_generic_driver_disconnect` (generic.c) but ALSO
  takes the parent hub's lock (`need_parent_lock`), so it is strictly worse.
- **`pci-rebind` for a wedged DEVICE.** It is the cure for a dead CONTROLLER (see
  above), not for a device-lock convoy. A usbfs URB that drops the device lock
  while it waits did not strand it (§3b), but a holder that keeps the
  lock (a usbtest `USBDEVFS_IOCTL` wedge) is unmeasured, and one earlier re-bind
  hung and left the controller with **no driver** and every fixture offline.
  Recover that with `pci-bind <addr>` only once that re-bind has ended: a BLOCKER
  line reading `holding` means the reservation keeps every lock and the host
  fence, for a survivor of the re-bind or for a fence the ended re-bind could not
  clear, so run no `pci-bind` until `hil_lock.py release --token <token>`
  succeeds; a survivor that cannot end or a fence that will not clear goes to the
  contract's terminal recovery.
- **Writing `/sys/bus/pci/devices/<addr>/reset`** — a controller without FLR turns
  it into a bus reset behind a live driver: card halted, host power cycle.
- **Resetting a victim's board.** Two boards were reset innocently before anyone
  found the holder. Map by `devnum`, not by which board "should" be running.
- **Assuming one controller.** Observed: 26 D-state processes across three xHCI
  controllers, all cleared by one probe reset on one device.

## Limits

- The script's `udevadm` call runs without a timeout; the serial and product reads are
  bounded (2 s), and each port request (a `disable` write, a `root_port_cycle.py` run)
  is supervised (15 s, then SIGKILL; a survivor ends the cycle).
- `root-cycle` with a serial whose read times out warns and proceeds (the wedge
  signature is an unreadable serial): this is how `hil_reserve.py run` hands over a
  wedged target. It admits one by udev's record of its serial, written when
  the device was added and read without touching it, refuses one with neither, and
  counts the subtree restored only from sysfs reads afterwards, never from that record.
- `hil_reserve.py run root-cycle` has not been run against a real wedge; its
  hardware trial is agentrc#149. The off time above is from a healthy port.
- `jlink_reset.py` has run on a healthy target only: ci.lan's stm32f407disco, 2026-12-25. It has not met a wedged
  target or run on stm32f769disco or ra8m1_ek, the boards it is for.
- `hil_reserve.py run hub-authorize` has run once on hardware, on a healthy hub: ci.lan's 11-2,
  2026-12-18, its four declared probes back within 3 s. It has not met a stuck hub; section 3a's
  recovery was the bare verb under a full hold.
- `hil_reserve.py run pci-rebind` is measured only as §3b records; the case that
  settles the Common-mistakes entry above stays open in agentrc#236. `pci-bind` has
  not been run on hardware.
- `sudo` runs a user-owned script from a user-writable checkout: the existing trust
  boundary of the install, not widened by this skill.
- Which hubs and controllers a host has, whether a port cycle cuts power there, and
  which buses renumber are the contract's Hosts/rosters and Limits, not this page.
