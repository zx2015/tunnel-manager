# Copilot Instructions for tunnel-manager

Single-file Python CLI (`tunnel-manager.py`) that reads `config.yaml`, launches and
supervises SSH tunnels (local/remote/dynamic port forwards) as child processes, with
auto-reconnect, failover, and a single-instance lock. There is no package/build step —
everything lives in one script plus a `tests/` directory.

## Commands

```bash
pip install -r requirements.txt          # only dependency: PyYAML

# run full test suite
python3 -m unittest discover -v -s tests

# run a single test file / class / test
python3 -m unittest tests.test_start_tunnel -v
python3 -m unittest tests.test_start_tunnel.StartTunnelOutputHandlingTests -v
python3 -m unittest tests.test_start_tunnel.StartTunnelOutputHandlingTests.test_uses_devnull_for_stdout_and_stderr -v

# validate config without starting SSH or taking the run lock
python3 tunnel-manager.py --check-config [/path/to/config.yaml]

# run the manager
python3 tunnel-manager.py [/path/to/config.yaml]
```

There is no linter configured in this repo.

## Architecture (`tunnel-manager.py`)

- `setup_logging` — configures the root logger via `logging.basicConfig(handlers=[...],
  force=True)` (the `force=True` flag handles removing/closing any pre-existing
  handlers, so don't reintroduce manual `removeHandler`/`close()` loops). Always
  resolves relative `log_file_path` against the script directory, not CWD.
- `TunnelManager.__init__` — order matters: load+validate config → apply
  `reconnect`-section tuning (`_apply_reconnect_tuning`) → setup logging → acquire
  the singleton lock → group tunnels by host. Don't reorder these steps.
- **Configurable reconnect tuning**: `health_check_interval`, `retry_reset_after_seconds`,
  and `backoff_schedule` are **class attributes** (defaulting to the module constants
  `HEALTH_CHECK_INTERVAL`/`RETRY_RESET_AFTER_SECONDS`/`DEFAULT_BACKOFF_SCHEDULE`) that
  `__init__` may override per-instance from an optional `reconnect:` section in
  `config.yaml`. Being class attributes matters: instances built via
  `TunnelManager.__new__` (bypassing `__init__`, as tests do) still get sane defaults
  instead of raising `AttributeError`.
- **"方案 A" (Plan A) tunnel merging**: `_group_tunnels_by_host` groups all tunnels
  for the same `host` key from `tunnels_config` so `build_ssh_command` emits a single
  SSH process per host with multiple `-L`/`-R`/`-D` flags, instead of one process per
  tunnel. This reduces authentication overhead and is central to how tunnels are
  tracked (`managed_tunnels` is keyed by host, not by individual tunnel).
- `build_ssh_command` — merges global `ssh_options` with per-host overrides (host
  config wins), always forces `ControlMaster=no` (the script, not ssh, owns process
  lifecycle), and rotates through `hosts_config[...]['hostname']` (a list) via
  `hostname_index % len(hostnames)` for failover. Takes a `redact: bool = False`
  param: when `True`, `-o` option values and the `-i` identity-file path are replaced
  with `'***'` **at construction time** (not by post-hoc scanning of the finished
  argv list). This matters — an earlier implementation redacted by scanning the built
  command for `-i`/`-o` tokens and masking whatever followed, which could be fooled
  into masking the wrong token (or leaking a real secret) if an unrelated field like
  `port` happened to contain the literal string `-o`/`-i`. Building the redacted and
  unredacted commands from the same code path with full knowledge of which value is
  which avoids that class of bug entirely; see `tests/test_ssh_command_and_health_probe.py`.
- `start_tunnel` — spawns the merged SSH command with `stdout=stderr=DEVNULL`.
  **Never change this to `PIPE`** unless you also consume it continuously — an
  unread pipe fills up (~64KB) and the child process blocks, which looks like a
  "tunnel is alive but dead" hang to the health checker. This exact regression is
  guarded by `tests/test_start_tunnel.py`. Logs the `redact=True` command at INFO and
  the full unredacted command at DEBUG.
- `check_port_health` — probes the **actual configured bind host** when it's a
  specific address (honors what's in `local_bind`/`remote_bind`), and only falls back
  to a loopback address (`127.0.0.1`, or `::1` for an IPv6 wildcard) when the bind
  host is a wildcard (`0.0.0.0`/`::`) or omitted (bare port). Uses `rpartition(':')`
  to split off the port (last colon wins, so IPv4 `host:port` and bracket-less IPv6
  with an explicit port both parse correctly; a bare host with no port is not a
  supported `local_bind`/`remote_bind` format), and uses a short (1s) socket timeout
  since loopback/local connections normally respond near-instantly.
- `_probe_tunnel_health(host_key, configs)` — shared helper that probes all
  **non-`remote`** tunnel `local_bind`s for a host and **returns on the first
  failure** (doesn't keep probing the rest), bounding the worst-case blocking time
  per host to a single probe timeout rather than `N tunnels × timeout`. `remote`
  tunnels are always skipped: their `local_bind` is the local *target* address, not
  something this host listens on, so probing it doesn't reflect the tunnel's own
  health. Used both by the periodic 30s check and immediately after every successful
  `start_tunnel()` call (initial start and reconnect) — an immediate post-connect
  probe catches "process alive but port never actually bound" without waiting for
  the next `health_check_interval` window.
- `run()` — per-tick logic lives in `_monitor_tick()` (one pass over all managed
  hosts); `run()` does init (start all hosts, immediate health probe on each) +
  `while self.running: _monitor_tick(); time.sleep(1)`, all wrapped in one
  `try/except`. `_monitor_tick` records `last_health_check` using a timestamp read
  **after** the probe completes, not the `now` read before it started — the probe
  itself can take up to ~1s (the `check_port_health` timeout), so using the
  pre-probe timestamp would measure "probe-start to probe-start" instead of
  "probe-end to next probe-start", causing back-to-back probes once
  `health_check_interval` is configured close to the probe timeout. On death or
  failed health check `_monitor_tick` kills the process and
  schedules a retry via a per-host `next_retry_at` timestamp
  (`calculate_backoff_delay`, driven by `self.backoff_schedule`) instead of
  `time.sleep`ing the whole loop — **retries are non-blocking**, so one host's
  backoff never stalls monitoring/restart of other hosts. `retry_count` only resets
  to 0 after a reconnected host stays healthy for `self.retry_reset_after_seconds`,
  not immediately on reconnect, to avoid a reconnect storm against flaky remotes.
  `hostname_index` increments on every retry to fail over to the next IP in
  `hostname`. The init loop also checks `self.running` between hosts so a shutdown
  signal received during the (serial, ~1.5s-per-host) startup phase stops starting
  more hosts immediately rather than waiting for all of them to finish. **Timestamp
  freshness matters here**: the init loop reads `time.time()` freshly for *each* host
  right after that host finishes starting (not once before the whole loop) — with
  many hosts started serially, a single shared timestamp would understate
  `connected_since` for later hosts and make `retry_reset_after_seconds` fire early.
  Similarly, in `_monitor_tick`, `next_retry_at` on newly-detected failure is computed
  from a freshly re-read `time.time()` (not the `now` captured at the top of that
  host's iteration), since an intervening health probe or process-terminate/wait can
  take up to ~1-3s. If anything in `run()` (init or `_monitor_tick()`) raises an
  unexpected exception, it's caught once at the top level: logs it, calls
  `_terminate_all_tunnels()` + `_release_lock()` (so no orphaned SSH processes or a
  stale lock survive a crash), then re-raises.
- Signal handling: `_setup_signal_handlers` only flips `self.running = False`; all
  cleanup happens once in `shutdown()`, called from `run()` after the main loop
  exits — not from inside the signal handler itself, to avoid reentrancy if a second
  signal arrives mid-cleanup. `shutdown()`'s exit code is **not** unconditionally 0:
  it exits `1` if any managed host's `status` isn't `'running'` at shutdown time
  (e.g. stuck endlessly reconnecting), so a supervisor that only alerts on non-zero
  exit codes can still notice a service that was silently broken the whole time it
  was up, even though the process itself received a clean shutdown signal.
- Singleton lock: `_acquire_lock`/`_release_lock` use an advisory `fcntl.flock` on
  `/var/run/tunnel-manager.lock` (overridable via `lock_path` for tests) holding the
  PID. Second instance exits with code `2`; failure to create the lock file exits `3`.
- `--check-config` builds a `TunnelManager` via `__new__` (skips `__init__`) and calls
  `_check_config`, so config validation never triggers logging setup, lock
  acquisition, or SSH — it must stay usable by non-root/unprivileged users. `main()`
  wraps **both** the `--check-config` dispatch and the normal `TunnelManager(...).run()`
  path in one `try/except` — `SystemExit` passes straight through (that's how the
  intentional exit codes 1/2/3 already communicate results), but any other
  exception is caught once, logged via `logging.exception` (full traceback; no
  redundant `print()` — `setup_logging`'s `StreamHandler` already covers stderr, and
  Python's logging "handler of last resort" covers the pre-`setup_logging` window),
  and turned into exit code `1` instead of a raw traceback.
- **Logging-consistency convention**: every `except Exception` block that might
  swallow a genuine programming bug (not just an expected runtime failure) uses
  `logging.exception(...)` (full traceback), never `logging.error(f'...{e!r}')` or
  `str(e)` alone. This spans `check_port_health`, `_probe_after_connect`,
  `start_tunnel`, `_terminate_all_tunnels`, and `_terminate_process_safely`. If you
  add a new catch-all `except Exception` somewhere in this file, follow the same
  pattern — a one-line `repr(e)` can't distinguish "the target service really is
  down" from "this code has a bug", but a stack trace can.

## Config validation (`_validate_config`)

Strict, single source of truth shared by both normal startup and `--check-config`
(see README's "配置校验规则" table for the exact rule list). `_validate_config` is a
`@staticmethod` — it doesn't touch `self` at all, so it's safe to call as
`TunnelManager._validate_config(config)` without a fully-constructed instance. Key
nuances to preserve when touching this logic:
- For `local`/`dynamic` tunnels, `local_bind` is a local **listen** port and must be
  globally unique across the whole config.
- For `remote` tunnels, `local_bind` is a local **target** address (may legitimately
  repeat across hosts), while `remote_bind` is the port the tunnel listens on on the
  remote host and must be unique **per host** (not globally).
- Any host-level key other than `hostname`/`user`/`port` (e.g. `ProxyCommand`,
  `IdentityFile`), and any `ssh_options` key other than `ssh_command_path`, is merged
  straight into `-o key=value` ssh args by `build_ssh_command`, so it must be a
  non-empty scalar — `str`/`int`/`bool` only, **not `float`** (OpenSSH's
  integer-typed options expect integer literals; `-o Key=0.0` can be silently
  rejected by ssh with nothing but a generic "exit code 255" to go on, since stderr
  is `DEVNULL`'d). `reconnect.backoff_schedule` elements are likewise restricted to
  `int` (not `float`/`bool`) so `calculate_backoff_delay`'s `-> int` return
  annotation stays accurate; `health_check_interval`/`retry_reset_after_seconds` are
  the exception — they're pure Python-side numeric comparisons, never rendered into
  a shell command, so `float` is fine there.
- The optional `reconnect:` section (`health_check_interval`,
  `retry_reset_after_seconds`, `backoff_schedule`) is validated for type/range if
  present but is never required.
- IPv6 is explicitly out of scope for this project (per explicit product decision) —
  `check_port_health` does not handle bracketed IPv6 literals like `[::1]:8080`.

## Exit codes

`0` success/valid config, or normal shutdown with all hosts healthy. `1` config
load/validation error, an unexpected exception caught by `main()`'s top-level
`try/except`, **or** a clean shutdown (SIGINT/SIGTERM) while at least one host was
stuck in a non-`'running'` state. `2` another instance already running. `3` lock
file could not be created (e.g. no write access to `/var/run`).

## Testing conventions

- Source file is `tunnel-manager.py` (hyphenated, not importable via normal
  `import`). Tests load it via `importlib.util.spec_from_file_location` into
  `sys.modules["tunnel_manager"]` — follow this same pattern for new test files.
- Tests inject `lock_path` and `config_path` to avoid touching real
  `/var/run` or the repo's `config.yaml`.
- When patching `subprocess.Popen`, patch `tunnel_manager.subprocess.Popen` (not the
  stdlib one) and don't use the real `Popen` class as a mock `spec` inside that patch
  context — it raises `InvalidSpecError`.
- `tests/test_run_loop.py` exercises `run()`'s main-loop behavior (non-blocking
  backoff, delayed `retry_count` reset, `remote`-tunnel health-check skip,
  crash-safety cleanup on an unexpected exception, immediate post-(re)connect health
  probing, and configurable `backoff_schedule`/tuning) by patching
  `tunnel_manager.time.time`/`time.sleep` and calling `run()` **once** per test —
  `run()` re-initializes `managed_tunnels` from `grouped_configs` every call, so
  calling it a second time on the same manager silently wipes prior state instead
  of resuming it.

## Repo-specific docs

`.learnings/` contains prior investigation notes (`knowledge/`, `experience/`) — e.g.
`experience/systemd-service-setup.md` has the systemd unit file used to run this as a
service with `Restart=always`. Check there before re-deriving deployment/ops details.
