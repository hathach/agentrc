# HIL flashers

The `hil` skill's Flashers API, for code that calls `scripts/hil_flash.py` or `scripts/hil_openocd_esp.py`.
`SKILL.md` (Flashers) beside this file keeps the operator rules: the ST-LINK route, `openocd_esp`'s security,
pending record and lock refusals, its `pending` and `end` commands, and what rc 0 proves.

- A flasher is a dict: `name` (`jlink`, `stlink`, `openocd`, `lm4flash`, `esptool`, `pyocd`), `uid` (the probe's
  serial), `args` (passed to the tool as the words a shell would split them into, never expanded), and optionally
  `vid_pid` (openocd's complete `0xVVVV 0xPPPP` pairs; pyocd requires exactly one) and `verify`. A malformed `vid_pid`
  raises `ValueError` before the tool runs. openocd over stlink, ti-icdi or WCH-Link (`target/wch-riscv.cfg`) also gets
  its probe's `adapter usb location`, found from `uid`, so it opens no other probe of its kind; `adapter serial` still
  checks the one it opens. A `uid` that matches no device or several raises `RuntimeError` before the tool runs. Every
  call takes an explicit `timeout`; `run=` injects the caller's runner, by default `scripts/hil_process.py`'s `run_cmd`.
  Every command is an argv list, never a shell string: a runner is called as `run(argv, timeout=...)`, and for esptool
  `run(argv, cwd=..., env=..., timeout=...)`, `env` the variables to add to the inherited environment (`run_cmd(env=)`
  and `run_tracked(env=)` take it). `flash_esptool(esptool=)` names the esptool executable, by default `esptool` on
  PATH. `reset_esptool` resets through the ROM loader (`chip_id` without the stub, then a hard reset); lm4flash has no
  reset-only mode. A reset that exits 0 has not necessarily reached the target: `reset_problem(name, op)` reads its
  output for the target's answer. A J-Link session can exit 0 with every command failed: `jlink_problem(op)` judges its
  last attempt, each command from its own output chunk against the command file it ran (`jlink_judgment`, from recorded
  transcripts; an unknown command or output shape fails). `jlink_verify_differs(op)` names the `verifybin` a session
  stopped at having read the target and found it different, the one failure that proves something about the target; any
  other failure gives None. `esptool_problem(op)` judges a `flash_esptool` by its last attempt's exit status and the
  known failures esptool exits 0 on (a refused reset, a skipped empty image), `esptool_runtime()` the esptool the flash
  and its helper sessions run (one package, the one `scripts/esptool_session.py` imports too, its version), and
  `esptool_port(uid)` the one tty for a probe serial, refusing an ambiguous or missing one.
- A flash or reset returns an `Operation`: the last run's `CompletedProcess`
  fields plus `attempts`, each run's command, command file, output and rc on
  its own, never concatenated; `retried` is every attempt but the last. An
  exception from the runner carries the operation so far as `.operation`. Only
  a J-Link crash is rerun, and only when the caller passes `crash_retries`.
- Each attempt has a `kind`: `exited`, `timed_out` (rc 124, or a raised
  `TimeoutExpired` whose partial output it keeps), `interrupted` (a
  `BaseException` that is not an `Exception`, or an exception with a true
  `interrupted` attribute) or `error` (any other exception, such as a launch
  failure), the exception itself as `error`, a `cleanup` status and a
  `receipt`. A runner reports the last two as `cleanup` (`done`, `pending`,
  `unknown`) and `receipt` attributes on its result or exception. Only an
  explicit `done` counts: a missing attribute or any other value is
  `unknown`, the default runner's included, since `run_cmd` abandons a
  survivor of its bounded reap and a tool's exit does not prove its
  descendants exited. The operation's `cleanup` is its worst attempt's
  (`pending`, then `unknown`, then `done`) and `receipts` lists every
  receipt. A J-Link crash is not rerun after an attempt reported `pending`
  or a receipt.
- `flash_jlink` and `reset_jlink` write their command file in `workdir`, the
  current directory by default.
- `run_jlink_commands` and `run_stlink_commands` run one probe session of the
  caller's commands with the caller's connection profile, from a unique
  command file in `workdir`; `sysresetreq_jlink` and `sysresetreq_stlink` write
  AIRCR SYSRESETREQ through such a session, a reset distinct from the probe's
  (`reset_jlink`, `reset_stlink`). Their results are raw: judging the
  transcript and recovering stay the caller's. `run_jlink_commands` and
  `sysresetreq_jlink` take an optional `retry_if(attempt)`: while it answers
  true the whole session reruns, at most `retries` times (default 1),
  `retry_delay` s apart, each run its own `timeout`. A rerun is refused after
  an attempt whose cleanup is not an explicit `done` or that names a receipt;
  the operation's `retry_refused` then says why.
- `run_openocd_commands` runs one `openocd_cmd_base` session: `init`, the
  caller's Tcl commands and `shutdown`, from a unique script in `workdir`;
  `sysresetreq_openocd` writes AIRCR SYSRESETREQ through it. openocd logs to
  stderr and stops at the first failing command with exit 1. Neither takes
  `retry_if`: judging, retrying and recovering stay the caller's.
- `openocd_esp` is `scripts/hil_openocd_esp.py`'s (`flash_openocd_esp`, `reset_openocd_esp`): an Espressif chip's
  built-in USB-Serial/JTAG through openocd-esp32 v0.12.0-esp32-20260703 only, found by `HIL_OPENOCD_ESP`, else `openocd`
  on PATH. `uid` is the USJ serial; `args` is `-f board/<chip>-builtin.cfg` or `-f interface/esp_usb_jtag.cfg -f
  target/<chip>.cfg` and nothing else. Its FTDI JTAG route (`is_ftdi`) takes one board cfg of `FTDI_BOARDS` instead (`-f
  board/esp32s3-ftdi.cfg`, an ESP-Prog), `uid` the FTDI adapter's serial, pinned by bus-port as a USJ is
  (`ftdi_location`). An adapter with no serial string (iSerialNumber 0) cannot be named, and never blocks a lookup by
  serial. Its probe-busy node is the adapter's (`ftdi_node`) and its pending record `jtag-<uid>`. Both routes are
  convoy-safe: openocd-esp32 opens only the FTDI ids, or every 303a:1001 on a USJ route's revive, and usbtest, whose
  testusb ioctl is what wedges a node, binds neither. A USJ route's caller hard-resets the chip out of its ROM loader
  first and needs no wait of its own (`BOOT_SETTLE`). A command whose log shows a failed target event hook fails
  although openocd answers success. A flash takes the caller's ordered segments (sector-aligned offset, raw binary file,
  size, optionally its `sha256`), verifies each and reads every one back; `segments_from_flash_args(build_dir, chip,
  timeout=)` gives them from an ESP-IDF build's `flash_args`, refusing a build openocd would not write as esptool does.
  A USJ flash whose probe fails as `stub_cannot_map` says (the flasher stub faults reading the flash map of an image the
  bootloader did not boot) rewrites the segments on the ROM loader through `esptool_session.py`, whose security read
  must find both off first, then flashes again; the Operation is the second session's, with `session['romRewrite']`.
  With no time left before a step it is the first session's: after a rewrite, its `romRewrite` carries `unverified` and
  no openocd read-back followed, so `romRewrite` alone never proves a verified image. `read_security` reads the chip's
  security state (SKILL.md, Flashers) and hard-resets the chip, its child run tracked by default (state in `workdir`,
  `reap_grace=` and `verbose=` passed on), and raises with its receipts otherwise. `ops=` adds esptool_session read or
  md5 ops to that one session (a snapshot of the flash before writing), their results as `.results`.
  `security_evidence(result, chip=, source=)` reads a `security` op result. `latch(serial, op, what)` lists what an
  Operation left, so a consumer's fake provider lists as this one does. SIGINT and SIGTERM reach each operation's run
  but are held from its end until what it left is listed, then delivered. The default security read lists its
  run_tracked state dir in the pending record (SKILL.md, Flashers) the same way (a `trackedDir` entry), ended once its
  owner no longer holds the marker lock it took before listing it (`aheadLock`, so the dir still empty before the child
  starts is not done; one that is not a regular `ahead_<hex>.lock` file in that dir keeps it refusing) and `recheck_dir`
  finds every operation there done (checked without tidying, so a receipt listed apart keeps its files), and withdrawn
  once the child's own receipt is listed. `pending_entries(serial)` reads what is open without clearing it, split for
  `hil_lock.log_cleanup_failure`: `receipts` (tracked children), `retained` (sessions) and `unrecheckable` (unreceipted
  or unrecognised entries, and an unreadable record as `{unreadable, error}`). `pending_refusal` clears entries that
  have ended, so a run that must not retry after a child it left pending keeps its own latch for that run.
  `read_security(quiet=True)` drops the COMMAND FAILED banner for a caller that reports the failure. An interrupt (a CI
  cancel's SIGINT or SIGTERM raised as `KeyboardInterrupt`) while a command's answer is awaited, after init and before
  the end, still ends the session: the answer is read and recorded, then `reset run` and the confirmed shutdown, all
  within `CLEANUP_TIMEOUT` of the interrupt, which then propagates with cleanup `done` (its entry withdrawn in that time
  too, else kept and named in `withdrawError`); a second signal waits until the operation is listed. An interrupt once
  the end has sent `shutdown` (its exit wait) leaves cleanup `done` if openocd has exited by then, else `pending`. An
  end that fails once `shutdown` ran and openocd's exit is confirmed (a nonzero exit, or an FTDI session's failed `reset
  run` ended by `shutdown` alone with its adapter proven gone) still fails the operation, with cleanup `done`. An
  interrupt anywhere else before the end completed, or a drain or end that fails before that or runs out of that time,
  leaves cleanup `pending` as before, or `unknown` once the server exited on its own, and listing a pending one has no
  deadline. `session_state(receipt)` is a session's state for lock retention, by pid and start time alone, from
  `hil_openocd_esp_receipt.py`, which loads alone for a lock keeper. The module and function docstrings have the
  mechanics, `usj_tty`, `ftdi_tty` and `usj_node` included.
