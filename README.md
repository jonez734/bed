# bed — BBS Engine Daemon

A small WebSocket daemon that sits in front of a `bbsengine6`
game router (empyre, casino, mistermcfeely, murdermotel, zoid6,
…), terminates JSON-over-WebSocket, and lets the game own the
wire protocol.

> **See [`SPEC.md`](SPEC.md)** for the entry-point specification:
> what works now, phase gates, code that moved from `bed` to
> `bbsengine6`, and per-service specs.
>
> **See [`handbook/`](handbook/)** for the long-form docs:
> bearer-token wire protocol, architecture, FHS/UAPI install,
> per-game adopters.
>
> **See [`specs/`](specs/)** for per-service specs: auth, message,
> bank, ping (implemented) + echo, menu, help, key_f2, sink,
> postoffice (planned).

## Quick start

```bash
pip install -e .
bed --router zoid6.api.handler.MonikerAuthRouter
```

`--config` is optional. When the operator omits it, `bed` walks
this precedence (highest wins):

1. `--config <path>` on the command line
2. `$BED_CONFIG` environment variable
3. The packaged default (`bed/data/bed.json` inside the wheel,
   always present after `pip install bed`)

bed reads nothing from `/etc`. A read-only root filesystem must
work, so there is no `/etc/bed` config, no `install-etc` target, and
no factory copy into `/etc`. The systemd unit runs `bed` with no
`--config`, so it uses the packaged default.

For development with an alternative configuration:

```bash
bed --config /path/to/bed.json --router zoid6.api.handler.MonikerAuthRouter
```

The `zoid6` console script (from the [`zoid6`](../zoid6/) package)
applies the same rule (`$ZOID6_CONFIG`, then the packaged
`zoid6.json`), so most callers want:

```bash
pip install -e . -e ../bbsengine6/py/src -e ../zoid6/src
zoid6
```

### Database setup

Bed bootstraps the database automatically on daemon start. If you
want to run the bootstrap standalone, or audit the schema
without starting the daemon:

```bash
bed-startup
# or: python -m bed.startup
```

`bed-startup` runs `bbsengine6.startup` first (creating the
`engine` schema, core roles `member`/`web`/`sysop`/`term`, and
all SECURITY DEFINER functions), then creates the `bed` role with
LOGIN and grants it USAGE on the `engine` schema. The role is
idempotent — re-running after the role already exists is a no-op.

### systemd service (per-service venv)

The system Python may be too new for `bed`'s requirement
(`>=3.9,<3.13`). `bed` owns a per-service venv under its account
home, `$(BED_HOME)/venv` (owned by `bed:bed`). `BED_HOME` is the one
variable for the account home; it is a placeholder (`/home/NEEDINFO`)
until the real path is chosen. Without `--prefix`, `install-venv` uses
the active venv, and `$(BED_HOME)/venv` only when none is active. Consumers of bed
(`zoid6`, games) own their own venvs and install the bed wheel
into theirs via `pip install`. The dep direction is
`zoid6 → bed`; bed does not depend on zoid6.

One-command install:

```bash
cd /path/to/bed && sudo make install && sudo systemctl enable --now bed
```

Install the systemd unit and start the service:

```bash
cd /path/to/bed/src && sudo make install-systemd && sudo systemctl restart bed
```

#### Dev/editable install (no sudo, into the active venv)

`make deploy-venv` (alias: `make deploy`) installs bed into the
**active** venv — the one from which `make` was invoked. This is
the canonical dev/edit loop target. By default it builds a fresh
wheel for both `bbsengine6` and `bed` and installs them via
`pip install`. Set any of the three accepted names to flip the
install to editable mode:

```bash
make deploy EDITABLE=1              # canonical, recommended
make deploy DEPLOY_EDITABLE=1       # set by `deploytool --editable`
make deploy DEV=1                   # legacy alias (one release)
```

In editable mode, bed is installed via `$(MAKE) -C src install`
(which `bed/src/Makefile` resolves to `pip install -e .`).
Source-tree edits are picked up on next interpreter start without
a rebuild.

#### Prerequisites

`make install-venv` (called by `make install`) requires `build`,
`setuptools`, and `wheel` in the invoking user's pip environment:

```bash
pip install --user build setuptools wheel
```

It also expects the local sibling repo `../bbsengine6/py` and
builds wheels for `bbsengine6` and `bed` itself into `/tmp` so
they can be installed into the shared venv via
`sudo -u $(VENV_OWNER) $(VENV_DIR)/bin/pip install`. `getdate_next`
is no longer built inline — pip resolves `getdate-next` as a
transitive runtime dep of `bbsengine6`.

#### SELinux + setgid build trees

On SELinux-enforcing hosts (Fedora, RHEL) running inside a
`NoNewPrivs` container, the project tree typically carries the
setgid bit (mode `0o2775`). `python -m build` then fails with
`Errno 1: Operation not permitted` because setuptools
`bdist_wheel.egg2dist` calls `shutil.copystat(<egg-info>,
<dist-info>)` and the source egg-info has mode `0o2775`
(setgid inherited). The build process lacks `CAP_FSETID`, so
the `os.chmod` of the freshly-created `<dist-info>/` raises EPERM.

The `Makefile` defends against this with a `PREPARE_BUILD` helper
that drops the setgid bit on `<proj>/build/` before each
`python -m build`. The fix is automatic and needs no operator
action.

#### SELinux

On systems with SELinux enforcing (Fedora, RHEL, CentOS), the
venv binaries under `$(BED_HOME)/venv/bin/` get labeled
`var_lib_t` by default. systemd cannot execute scripts with this
context — it causes a 203/EXEC error.

`make install-venv` adds a `semanage` rule and runs `restorecon`
automatically when available. If you install manually, run:

```bash
sudo semanage fcontext -a -t bin_t "$BED_HOME/venv/bin(/.*)?"
sudo restorecon -R $BED_HOME/venv/bin/
```

Without `semanage`, `restorecon` will restore the default
`var_lib_t` label and the 203 error will persist.

#### One-command install

```bash
cd /path/to/bed && sudo make install && sudo systemctl enable --now bed
```

This chains: `install-sysusers` → `install-tmpfiles` →
`install-venv` → `install-systemd`. `install-venv` refuses a wheel
without the packaged `bed.json`.

The unit at `src/bed/daemon/bed.service` runs as `User=bed` and
uses a templated `ExecStart=@VENV_DIR@/bin/bed` with no `--config`.
`install-systemd` substitutes `$(VENV_DIR)` and `$(BED_HOME)`.
bed does not share this venv with any other service; any consumer
that needs `import bed` installs the bed wheel into its own
per-service venv.

In another terminal:

```bash
wscat -c ws://127.0.0.1:8765
> {"type":"auth","moniker":"alice","password":"…"}
< {"type":"auth_result","success":true,"moniker":"alice",…,
   "token":"…","session_id":"…","expires_at":"…","balance":0}
```

Or use the `ping` console script for a no-credential smoke test:

```bash
pip install -e .
ping --url ws://127.0.0.1:8765
```

The `auth` / `bank` / `message` console scripts are documented in
their respective specs:

- `bed auth` → [`specs/auth.md`](specs/auth.md)
- `bed bank` → [`specs/bank.md`](specs/bank.md)
- `bed message` → [`specs/message.md`](specs/message.md)

## Logging

bed writes its engine log through Python's `logging` module, under the
`bbsengine6` logger. Callers use `bbsengine6.util.logentry()`, which formats
the structured fields and sends the record to that logger. The default
handler is a `logging.handlers.SysLogHandler` on `/dev/log`, so the records
reach the system log (syslog or the journal) through `logging`, not by writing
to syslog directly.

Two consequences for operators:

- If `/dev/log` does not exist, the handler cannot connect, and log records
  are dropped silently. Check it on a new host: `ls -l /dev/log`.
- The handler is created on the first `logentry()` call, so it is absent until
  bed logs something.

bed logs these lines with `logentry()`:

| Line | When |
|------|------|
| `startup completed, <n> modules enabled` | the daemon started and its services are registered |
| `startup_failed stage=<stage> ...` (error) | a startup failure, with the stage that failed (`database_readiness`, `database_bootstrap`, `router_load`, `bind`) and the concrete values |

Read them with `journalctl -u bed` when the system log is the journal, or
through the syslog file your host uses.

## Routers

| FQCN | Behavior |
|---|---|
| `bbsengine6.net.defaultrouter.DefaultRouter` | no-credential stub; wscat / development |
| `bed.defaultrouter.DefaultRouter` | bank + auth services |
| `zoid6.api.handler.MonikerAuthRouter` | verifies the moniker exists; any password accepted |
| `zoid6.api.handler.MessageRouter` | full zoid6 unified router |
| any custom router | your game; `bed` wires AuthService alongside |

`bed` automatically registers `AuthService` (bearer tokens,
reconnect, refresh, revoke) before any non-`DefaultRouter` runs.
When the router is anything other than the bbsengine6 no-credential
stub, `MessageService` (server-push via PG `LISTEN`/`NOTIFY` on
`engine_message_recipient`) and `BankService` (bed-native empyre
shape: `bank_balance` / `bank_add` / `bank_remove` /
`bank_history`) are also auto-registered. Opt out with
`--no-message-service` or `--no-bank-service`. Using
`bed.defaultrouter.DefaultRouter` exposes the full 9-message bank
surface (`bank_balance`, `bank_add`, `bank_remove`,
`bank_transfer_request`, `bank_transfer_approve`,
`bank_transfer_reject`, `bank_pending`, `bank_history`,
`bank_list_all`) via `bbsengine6.bank.BankServiceHandler`. See
[`handbook/BED_AUTH.md`](handbook/BED_AUTH.md) for the auth wire
protocol, TTL knobs, and threat model.

## CLI flags

```
--host HOST                default: 127.0.0.1 (sugar for a single --bind)
--port PORT                default: 8765 (sugar for a single --bind)
--bind HOST:PORT           repeatable; one listener per (host, port).
                           A name like 'localhost' fans out to both
                           IPv4 and IPv6 listeners.
--router DOTTED.NAME       default: bbsengine6.net.defaultrouter.DefaultRouter
--config PATH              default: $BED_CONFIG > packaged
                           (bed/data/bed.json in the wheel)
--bed-secret PATH          default: ~/.config/bed/bed.secret
--token-ttl SECONDS        default: 900
--token-persistence MODE   default: memory  (none | memory | db)
--credential-provider N    default: password  (password | moniker-only)
--bed-instance-id UUID     default: auto-generated, persisted with the secret
--autorestart              (default: from bed.json, or False)
--restart-delay N          default: 5
--max-restarts N           default: 10
--pidfile PATH
--foreground / -f
--debug
--no-message-service       Disable in-process MessageService (PG LISTEN/NOTIFY)
--no-bank-service          Disable in-process bed-native BankService
```

Run `bed --help` for the authoritative list.

### Multi-bind

A daemon can listen on more than one address at once. State
(services, session manager, channel state, auth context) is
shared across every listener so a service registered once reaches
every bind.

```bash
# IPv4 + IPv6 on the same port, both stacks reachable:
bed --bind 127.0.0.1:8765 --bind '[::1]:8765 ...

# 'localhost' resolves to both A and AAAA so this is equivalent
# to the explicit two-line form above (on hosts whose /etc/hosts
# lists both 127.0.0.1 and ::1 for localhost):
bed --bind localhost:8765 ...
```

Same shape via `bed.json`:

```json
{
  "bind": [
    {"host": "127.0.0.1", "port": 8765},
    {"host": "::1",        "port": 8765}
  ]
}
```

The legacy `"bind": {"host": "...", "port": ...}` dict shape and
the singleton `--host` / `--port` flags still work; precedence is
`--bind` (CLI) > JSON `bind` list > JSON `bind` dict >
`--host`/`--port` > argparse default (`127.0.0.1:8765`).

A multi-bind start logs one line per listener plus a summary:

```
BED WebSocket listener: family=inet  host=127.0.0.1 port=8765
BED WebSocket listener: family=inet6 host=::1       port=8765
BED started on 2 listeners: inet 127.0.0.1:8765, inet6 ::1:8765
```

Any listener failing with `EADDRINUSE`/`EACCES` or a typo'd host
(`gaierror`) is treated as a permanent bind failure: the daemon
exits 2 unless `restart_on_bind_failure` is set. On partial-bind
failure, the listeners that did open are closed before exit so no
port is held by a half-started daemon.

## Configuration

`bed.json` (CLI > file > argparse default):

```json
{
  "bed":   {"autorestart": false, "restart_delay": 5, "max_restarts": 10,
            "token_gc_interval_seconds": 300},
  "auth":  {"bed_secret_path": "~/.config/bed/bed.secret",
            "token_ttl": 900, "token_persistence": "memory",
            "credential_provider": "password", "bed_instance_id": null},
  "database": {"name": "…", "host": "…", "port": 5432,
               "user": "bed", "password": "…"},
  "bbsengine6": {"seam": {"capacity": 1000, "idle_seconds": 300,
                          "logger_name": "bbsengine6.seam"}}
}
```

`bed.token_gc_interval_seconds` is how often expired bearer tokens are removed from the token
store (default 300). It must be a positive integer; a bool, float, or string stops startup.

`bbsengine6.seam` sets the front-end seam's event settings for the process: `capacity` is the
number of events kept before a slow front end lags, `idle_seconds` is how long a front end's
subscription may go unread before it expires, and `logger_name` is where lag and expiry warnings
are logged. A missing section keeps the defaults shown above. Keys starting with `_` are comments.

The shipped default config (`src/bed/data/bed.json`, the packaged
configuration) disables
`autorestart` so that systemd owns the restart loop. Set it to
`true` for foreground-only deployments without systemd.

### Exit codes

`bed` distinguishes three failure modes at startup. The systemd
unit (`daemon/bed.service`) is configured with
`RestartPreventExitStatus=2 3` so neither of the recoverable
ones loops the unit.

| Code | Meaning |
|------|---------|
| `0`  | clean shutdown |
| `1`  | general startup failure (config missing, JSON syntax error, router load failure, pidfile collision) |
| `2`  | permanent bind failure (`EADDRINUSE` / `EACCES` / unresolvable host) with `restart_on_bind_failure=false` |
| `3`  | transient FS / network error prevented loading the explicit config with `autorestart` off |

A `3` is raised when `open()` on the explicit `--config` path
(or the resolved `$BED_CONFIG` / packaged `bed.json`) fails with
`PermissionError`, `socket.gaierror`, `EIO`, `ESTALE`, `ETXTBSY`,
`ENETUNREACH`, `EHOSTUNREACH`, `ECONNREFUSED`, or `ETIMEDOUT` —
AND the resolved `autorestart` is `False`. With `autorestart=
True` the same errors emit a `level="warning"` and load the
packaged default instead. Operator errors (`FileNotFoundError`,
`IsADirectoryError`, JSON syntax errors) always propagate (exit
`1`).

### `restart_on_bind_failure`

When the listening port is already in use (`EADDRINUSE`) or the
bind is denied (`EACCES`), the daemon exits with status **2**
and the systemd unit (`daemon/bed.service`) is configured with
`RestartPreventExitStatus=2` so it does **not** spin on that
condition.

If you want in-process retries on bind failures, set
`restart_on_bind_failure: true` in `bed.json` or pass
`--restart-on-bind-failure` on the command line. The retries
honor `restart_delay` and `max_restarts` exactly like the general
`autorestart` loop. Default is `false`.

### PID file

`bed --pidfile /run/bed.pid` writes the daemon's pid to
`/run/bed.pid` on startup and removes it on shutdown. The
pidfile lifetime matches the daemon's lifetime, not the per-
restart instance lifetime: autorestart keeps the same pid, so
the pidfile is never removed and re-created during a restart.

The systemd unit at `bed/src/bed/daemon/bed.service` does
**not** use `--pidfile` — systemd tracks the main pid natively.
`--pidfile` is for foreground / dev / test invocations.

Test-cleanup recipe: `kill $(cat /tmp/bed.pid)`, or use the
helper at `bed/tests/scripts/stop_bed.sh <pidfile>` which sends
SIGTERM, waits up to 5 seconds, then escalates to SIGKILL on the
process group as a fallback. The 5s grace is shorter than the
systemd unit's 30s `TimeoutStopSec` because tests should fail
fast; the operator can override the systemd unit if a longer
grace is desired.

When `--pidfile` is set, a startup error (e.g. the path's parent
directory does not exist) logs a warning and continues without
the pidfile. The daemon does not refuse to start over a missing
pidfile.

If the pidfile already exists on startup:

- **Stale pid** (the recorded process is gone) — bed logs a
  warning and overwrites. A SIGKILL'd predecessor does not
  block the next start.
- **Live pid** (the recorded process is still running) — bed
  logs an error and exits with status 1. This prevents two
  bed processes from silently sharing a pidfile.

The pidfile is opened with `O_EXCL` and retried once on a
TOCTOU race with another start, so two concurrent invocations
cannot both believe they own the file.

## Layout

```
bed/
├── src/bed/
│   ├── api/                AuthService, BankService, MessageService,
│   │                       PingService, TokenStore, SessionRegistry,
│   │                       CredentialProvider, error envelopes,
│   │                       secret loader
│   ├── client/             BedConnection, BedBankClient,
│   │                       BedBankServiceClient, BedMessageClient,
│   │                       BedMessageServiceClient, probe, singleton
│   ├── daemon/
│   │   ├── bed.service     systemd unit file
│   │   ├── bed.sysusers    systemd-sysusers config (creates bed user/group)
│   │   └── bed.tmpfiles    systemd-tmpfiles config (/var/log/bed, $BED_HOME)
│   ├── tools/              auth, bank, message, ping console-script CLIs
│   ├── data/
│   │   ├── bed.json        packaged default config
│   │   └── sql/bed_token.sql   hashed DB token-store schema (bed --install)
│   ├── _version.py         auto-stamped by `make version`
│   ├── main.py             BED daemon entry point
│   ├── startup.py          read-only runtime check; explicit install bootstraps bbsengine6 + bed role
│   ├── lib.py              argparse
│   ├── config.py           bed.json loader
│   └── defaultrouter.py    DefaultRouter stub
├── handbook/               long-form docs (mirrors bbsengine6/handbook/)
│   ├── README.md
│   ├── BED_AUTH.md         bearer-token wire protocol reference
│   ├── ARCHITECTURE.md     dep graph, code map, prerequisites
│   ├── FHS.md              FHS/UAPI install-path tree
│   └── ADOPTERS.md         per-game consumer pointers
├── specs/                  per-service specs
│   ├── README.md
│   ├── auth.md
│   ├── message.md
│   ├── bank.md
│   ├── ping.md
│   ├── echo.md
│   ├── menu.md
│   ├── help.md
│   ├── key_f2.md
│   ├── sink.md
│   └── postoffice.md
├── tests/
│   └── scripts/
│       └── stop_bed.sh     SIGTERM→SIGKILL pidfile-driven stop helper
├── pyproject.toml
├── src/Makefile            thin shim; canonical at root
└── Makefile                root install chain
```

## Console scripts

`pip install .` registers these entry points:

| Script         | Module                  | Purpose | Spec |
|----------------|-------------------------|---------|------|
| `bed`          | `bed.main:main`         | the WebSocket daemon | `SPEC.md` |
| `bed-startup`  | `bed.startup:main`      | database readiness by default; `--install` opts into owner bootstrap | `SPEC.md` |
| `auth`         | `bed.tools.auth:main`   | standalone auth CLI (login, reconnect, refresh, revoke) | `specs/auth.md` |
| `bank`         | `bed.tools.bank:main`   | standalone bank CLI (balance, add, remove, history, transfer) | `specs/bank.md` |
| `message`      | `bed.tools.message:main` | message operations plus `message inbox` (shared with Lettered Olive) | `specs/message.md` |
| `ping`         | `bed.tools.ping:main`   | smoke-test WebSocket + identity probe | `specs/ping.md` |

## Tests

```bash
cd bed
PYTHONPATH=src:../bbsengine6/py/src pytest src/bed/tests
```

Per-service test modules live alongside the source they cover
(`bed/src/bed/tests/test_<service>.py`). The auth integration
tests share a `BedServerContext` helper at
`bed/src/bed/tests/_auth_helpers.py`.

## License

GPL-2.0-or-later.
