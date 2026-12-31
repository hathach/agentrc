---
name: dev-machine-sync
description: Bring a second dev machine (a laptop, a new PC) up to the main PC's development setup over SSH, one way - apt packages, git checkouts at the same paths and commits, SDKs, toolchains, Arduino cores and libraries, the Calibre library, udev rules, settings files. Use when the user asks to sync, mirror, update or compare another machine's dev setup with this one. Not for CI rigs (hil-farm-setup).
---

# Syncing a dev machine

`scripts/dev_sync.py` runs on the main PC, the source, and changes the target over SSH; its docstring has every kind
of item, option and exit code. The target pulls from git and installs for itself; only the Calibre library, settings
files and tools with no download are copied from here.

```bash
S=<skill dir>/scripts/dev_sync.py
python3 $S diff <target> [--only <id>]...                    # changes nothing, prints a token
python3 $S apply <target> --proceed <token> [--only <id>]... # exactly what that diff showed
```

## The list

What to sync is a private file on the main PC, `~/.config/agentrc/dev-machine-sync/<target>.toml`. Machine names and
the owner's paths belong there, never in this repository. Nothing outside it is read or touched. An example of every
kind:

```toml
ssh = "me@laptop"            # default: the target's name

[[item]]
id = "build-packages"
kind = "apt"
packages = ["cmake", "ninja-build"]

[[item]]
id = "sdk"
kind = "repo"                # pinned to the commit checked out here
path = "code/sdk"
install = ["./install.sh", "all"]
outputs = [".sdk/tools/*"]

[[item]]
id = "agentrc"
kind = "repo"
path = "code/agentrc"
follow = "origin/main"       # a published branch, fast-forwarded
install = ["./install.py", "install", "--skill"]

[[item]]
id = "arduino-libraries"
kind = "repo"
path = "Arduino/libraries/*" # one item per git checkout

[[item]]
id = "arduino-cli"
kind = "tool"
path = "app/arduino-cli-1.2.3"
url = "https://example.com/arduino-cli_1.2.3_Linux_64bit.tar.gz"
sha256 = "0000000000000000000000000000000000000000000000000000000000000000"
strip = 0

[[item]]
id = "arduino-cli-link"
kind = "link"
path = "bin/arduino-cli"
to = "app/arduino-cli-1.2.3/arduino-cli"
needs = ["arduino-cli"]

[[item]]
id = "arduino"
kind = "arduino"
needs = ["arduino-cli-link"]

[[item]]
id = "books"
kind = "library"
path = "Documents/library"

[[item]]
id = "udev"
kind = "file"
path = "/etc/udev/rules.d/*.rules"

[[item]]
id = "profile"
kind = "review"
path = ".profile"

[[item]]
id = "versions"
kind = "check"
programs = ["uv", "pyocd"]
```

Write or extend it with the owner: compare the two machines read-only, propose the items the named projects need, and
let them cut. Take a download's checksum from its vendor. Not everything found on the main PC belongs on the target:
`apt-mark showmanual` there is mostly not development.

## Running it

1. `diff`, and show the owner every line: what changes, what is blocked, what stays on the main PC. Unpushed commits
   and uncommitted changes never go over; the owner pushes what they want there.
2. Apply only on their yes to that diff. `--only` takes one part at a time, with its own `diff` and token. Run long
   applies in the background.
3. `diff` again: it is the verification. Then prove the setup itself by building one project per toolchain there.

- **Blocked** is the target's or the main PC's own work in the way. Report it; never stash, reset, clean, commit or
  push to get past it.
- **`review`** files mix settings with tokens. Read the differences yourself without printing a value, propose each
  edit, and make it, after a backup, once the owner agrees. Keep what belongs to that machine, such as its signing key.
- **`differs`** on a tool or a check changes nothing: a new version is a new directory and a new item.
- **`partly`**: the item is done but for what its notes say was left; an item that needs it waits.
- **The Calibre library** must be closed on both machines, its content server and any file sync included, until the
  apply ends. The old library stays beside the new one; the owner deletes it.
- **No answer from the target**: what it was doing may still run there, which `diff` does not see. Check its lock with
  `ssh <target> flock -n .local/state/dev-machine-sync/lock true`, with the list's `ssh` value in place of `<target>`
  when it sets one: exit 1 means it still runs, 0 that it ended. Then run `diff` again.
- **A copied tool's `.env`, `.netrc` and the like** are named in `diff`, not blocked: an SDK may ship harmless ones. The
  owner decides before apply.
- An installer run by `install` writes where it likes. Read it before listing it.
- **An Arduino core that is a git checkout** brings no compiler: list its own download step as `install` (`python3
  get.py` in its `tools/`), or the board package's directory under `.arduino15/packages/` as a `tool`.

## The owner's steps

Credentials never go over: SSH and signing keys, API tokens, and the logins of `gh`, the agents, browsers and password
managers. List what the target still lacks for the owner to do there.

Also theirs: apt sources and keys, kernels and drivers (a kernel upgrade without its headers package leaves DKMS
modules unbuilt), display settings.
