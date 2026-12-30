# Changelog

## Known limitations

The Windows and macOS fixes in the entries below could not be run on those platforms by the author.
They are verified by the CI runs and by testers. The macOS and Linux versions have been tested against
mock qBittorrent and mock gateway servers only; a real ProtonVPN connection has not been tested yet.

Known limitations of the current versions:
- macOS setup passes the password to `security` as a command-line argument while it saves it to the Keychain.
  Other processes can see it in the process list for as long as that command runs.
- macOS and Linux apply the forwarded port even when the route to the gateway is not a tunnel. The cycle is
  then reported as `iface_missing` with `in_sync` false.
- Windows: after an automatic update, an older ASCII `ProtonPortSync.vbs` launcher is regenerated as UTF-16
  by the updated version. No action is needed.

## 1.3.2 - 2026-12-30

### Fixed
- Update probation: a new version is confirmed after 3 minutes with 3 in-sync cycles, or after 30 minutes with
  30 cycles that had no error. The second rule covers a service that waits for qBittorrent or a forwarded port.
- The start counter of an unconfirmed version is reset to 1 after 10 minutes without an unhandled error, so
  restarts while qBittorrent is closed cannot reach the rollback limit by themselves.
- A version that is still unconfirmed after 24 hours no longer blocks later update checks.
- A newer release installed over such an unconfirmed version keeps the last confirmed version as the rollback
  target. Before, the unconfirmed version became the target, so a rollback could return to a version that had
  never been confirmed. The confirmed backup is kept and pruning protects it. If that backup is missing or
  incomplete, the running version is backed up instead and a warning is logged.
- If copying the new files fails during such an update, the running files are restored from a temporary copy,
  and the marker goes back to the confirmed target.
- While a rollback restore is outstanding, no update is installed and a healthy start does not confirm the files.
- A rollback whose restore fails keeps its marker and is retried on the next start.
- Backups are written under a temporary name and marked `.complete` last. An incomplete backup is never
  restored, and an update is not installed without a complete one.
- An empty `update-state.json` counts as defaults. An unreadable one is logged once, and checks back off to
  one hour.
- A release chosen from the release feed is confirmed through the REST API; a draft or pre-release is dropped.
- `-Once` honours the rejected-password guard, as the background loop does.
- `IntervalSeconds` 0 means "not set" (the config value, then 20 seconds applies). The final value is never
  below 5 seconds.
- A verification warning is logged only when the port, TCP or UDP result changes, so alternating results no
  longer flood the log.
- `portCheckedUtc` in `status.json` is set only for a real answer from the port check service.
- `status.json` is written through a temporary file, with a copy as fallback, and the temporary file is removed.
- `-Update` stops only copies that run from the install folder. The folder path must be followed by a separator,
  so a similarly named folder is not matched.
- The service relaunch and the launcher use the full paths of `wscript.exe` and `powershell.exe` in System32.
- `Setup -NonInteractive` stops with its own message when the login test fails, and does not ask a question.
- The support bundle masks profile paths in their JSON-escaped form too, and has fewer false positives: IPv4
  masking applies only to four octets of 0-255, and IPv6 masking skips text that is not address-like.
- `Uninstall-ProtonPortSync.ps1` matches only its own folder (with a trailing separator) and no longer stops a
  running Setup.

## macOS 0.2.2-beta.1 - 2026-12-30 (separate from the Windows version)

### Fixed
- `setup` releases its lock before it starts the LaunchAgent, so the service is no longer left stopped.
- `run` exits with code 75 (EX_TEMPFAIL) when another instance holds the lock. launchd starts it again after
  its throttle interval, until the lock is free.
- The port change is recorded (the hook runs and `last_applied_port` is saved) as soon as qBittorrent accepts
  the port, even if the interface is then rejected or the read-back fails.
- A failed Keychain lookup is not repeated for 60 seconds, and a successful lookup is not repeated while the
  settings are unchanged.
- `once` honours the rejected-password guard. `setup` always tries the password it has just saved.
- `uninstall --purge` deletes only the known files (`config.json`, `status.json`, `protonportsync.py`, the lock,
  the log files and `launchd.log`). It refuses `/` and the home folder, and removes a folder only when it is empty.
  This now matches the Linux version.
- The support bundle zip is created with mode 600.
- Masking removes URL query strings and paths, treats `]` as the end of a URL, and does not mask a bare `::`.
- `--config` given before and after the command with different values prints a warning and uses the value after
  the command.
- `setup` shows the real port check interval.

## Linux 0.2.2-beta.1 - 2026-12-30 (separate from the Windows version)

### Fixed
- `setup` releases its lock before it starts the systemd service.
- `run` exits with code 75 when another instance holds the lock. The unit has `Restart=on-failure` with
  `RestartSec=30`, so systemd retries it every 30 seconds.
- A lock file that cannot be created is reported with its path. `run` exits with status 1; one-shot commands
  carry on without the lock.
- A failed keyring or password-file lookup is not repeated for 60 seconds.
- The rejected-password guard uses a hash of the password, stored as `rejectedPasswordHash` in `status.json`.
  A changed keyring entry, password file or environment variable is tried again. `once` honours the guard, and
  `setup` always tries the password it has just saved.
- `uninstall --purge` also removes leftover `*.tmp` files, the lock file, and a `--config` file that is inside the
  app folders. Names are matched literally.
- The support bundle zip is created with mode 600.
- Masking removes the path and query of a remote WebUI URL, bounds IPv6 matching, and does not mask a bare `::`.
- `Environment=` values in the systemd unit are quoted, and `%` is doubled.
- `--config` given before and after the command with different values prints a warning and uses the value after
  the command.

## 1.3.1 - 2026-12-30

### Fixed
- The log no longer repeats identical lines (for example while the VPN is down).
- A port number in the ProtonVPN log that is out of range or too large is skipped instead of failing the
  cycle. Each sync cycle has its own error handler, so one unexpected error does not end the service.
- `IntervalSeconds` in `config.json` is honoured (the `-IntervalSeconds` parameter still overrides it).
- The update check falls back to the GitHub REST API when the release feed cannot be read.
- A `config.json` edit made while the service runs is no longer overwritten by a stale copy: only
  `LastAppliedPort` is saved, on a fresh copy of the file.
- qBittorrent before 5.2: a failed login (`Fails.`) is recognised as a rejected password.
- `-Status` does not retry a password that qBittorrent has already rejected.
- HTTP 403 is classified: a real ban is reported as a ban, any other refusal as a refusal.
- A watchdog start that finds the service already running exits without counting as a start attempt.
- `status.json` is written as UTF-8 without a byte-order mark.
- The internet port check uses TLS 1.2.
- A `OnPortChange` hook that runs too long is stopped together with the programs it started.
- The support bundle masks public IPv4 and IPv6 addresses, remote hosts, URL credentials and the profile path.
- Uninstall stops only the processes started from its own folder.
- The generated `ProtonPortSync.vbs` launcher is UTF-16, so folders with non-ASCII names work.

### Added
- `Setup -NonInteractive` for scripted setup: it never prompts, needs a password (`-Password` or
  `PROTONPORTSYNC_PASSWORD`) and, if the ProtonVPN Logs folder is not found, `-LogDirectory`.
- `Setup.cmd` and `Status.cmd` double-click launchers, which use full paths.

### Updater hardening
- Start attempts are counted before the settings are loaded, so a version that fails at start-up counts
  towards its rollback.
- A new version is confirmed only after it has run for 3 minutes and completed 3 sync cycles without an error.
- The update state file is written atomically. An unreadable file is never overwritten, and it blocks installs.
- Only strict `vX.Y.Z` tags count, and the skip list ignores a leading `v`.
- The rollback restores only allow-listed file names.
- The pending-update marker is written before any file is copied.
- No second automatic update is installed while one is still unconfirmed.
- Extracted files are size-capped, and Windows device names (CON, NUL, COM1 ...) are not extracted.
- The next automatic check stays within 1 to 168 hours.

## macOS 0.2.1-beta.1 - 2026-12-30 (separate from the Windows version)

### Fixed
- A port is applied only when UDP and TCP each return a valid NAT-PMP reply that matches the request, and
  both give the same port. Refusals and malformed replies are reported, and nothing is written.
- A gateway that answers without a usable port is reported as state `port_unverified`.
- A missing tunnel or a refused interface is reported as `iface_missing` or `error`, with `in_sync` false.
- The LaunchAgent passes `--config` when the settings file is not in the default place, and the
  `PROTONPORTSYNC_*` folders that were set when `install` ran.
- The status, settings and log files are created with mode 600.
- The log rotates at 1 MB with one backup, and the support bundle includes `launchd.log`.
- Proxy environment variables are ignored for Web UI calls.
- `PROTONPORTSYNC_PASSWORD` is not passed to `on_port_change` scripts.

## Linux 0.2.1-beta.1 - 2026-12-30 (separate from the Windows version)

### Fixed
- The same NAT-PMP validation as macOS: a port is applied only when UDP and TCP agree and both replies are valid.
- The `port_unverified`, `iface_missing` and `error` states, as on macOS.
- Tunnel detection accepts raw-IP tunnels (ARPHRD type 65534) as well as tun/tap and WireGuard devices. If
  `ip route get` fails, the fallback uses a tunnel only when exactly one tunnel has a `10.2.x.x` address.
- The systemd unit passes `--config` and the `PROTONPORTSYNC_*` folders set at install, and uses `Restart=on-failure`.
- `setup` without a terminal and without a keyring stops unless `--password-file` is given, so no plaintext
  password file is created silently.
- `uninstall --purge` deletes only the files the tool creates, and refuses to touch `/` or the home folder.
- The status, settings and log files are created with mode 600; the log rotates at 1 MB with one backup.
- Proxy environment variables are ignored for Web UI calls.

## 1.3.0 - 2026-11-28

### Added
- **Checks with fix hints.** `-Status` lists problems in plain language with what to do about
  each: VPN not connected, Port Forwarding off, qBittorrent unreachable / wrong password / banned,
  random port on, UPnP on, qBittorrent **not bound to a network interface** (leak risk), port mismatch.
- **`status.json`** next to `config.json`, rewritten on every change (and at least every 5 minutes),
  for scripts and monitoring. Turn off with `"StatusFile": false`.
- **`OnPortChange` hook.** Run your own `.ps1`/`.cmd`/`.bat`/`.exe` after a port change; the ports are
  passed in `PPS_*` environment variables; 15 second limit.
- **Optional port reachability check** (`PortCheck`, off by default; Setup asks). Warns in the log when
  the forwarded port looks closed from the internet; an unavailable check service is never read as "closed".
- **`-SupportBundle`**: zip with checks, recent log, settings and status, with the password, user name,
  public IPs and profile path removed.
- Setup keeps hand-edited settings (`OnPortChange`, `PortCheckMinutes`, ...) when re-run.
- New file `ProtonPortSync.Tools.ps1` (picked up by the auto-updater) and `Test-Tools.ps1` (run in CI).

## 1.2.1 - 2026-11-25

### Fixed
- Updater: the GitHub API fallback picked the wrong release on Windows PowerShell 5.1
  (a JSON list was read as a single item). The normal release-feed path was not affected.

## 1.2.0 - 2026-11-25

### Added
- **Automatic updates.** The background service checks the GitHub releases every 6 hours
  (`UpdateCheckHours`) and installs a newer `vX.Y.Z` release on its own, then restarts itself.
  Safeguards: pre-release and `macos-v...` tags are ignored; the download is validated
  (every script must parse, version must match the tag) before anything is replaced; a
  fixed list of file names only; the old files are backed up; a version that fails to start
  3 times is rolled back and skipped; a git checkout is never touched.
  Turn off with `"AutoUpdate": false` in `config.json`.
- **Setup asks whether to enable automatic updates** (`-AutoUpdate` / `-NoAutoUpdate` skip the question; re-running Setup keeps your earlier answer).
- `-CheckUpdate` (report only) and `-Update` (install now, restart the service).
- `-Status` shows the version and whether auto-update is on.
- `Test-Updater.ps1` (offline simulation of whole update cycles; `-Live` also checks the
  real GitHub feed) and CI steps that run it on Windows PowerShell 5.1.

### Note
- Upgrading from 1.1.x to 1.2.0 must be done by hand once (older versions have no updater).

## 1.1.1 - 2026-11-25

### Fixed
- TCP and UDP were swapped in the NAT-PMP check: RFC 6886 defines opcode 1 as UDP and
  opcode 2 as TCP. The sync itself was never affected (both must succeed), but the
  `TCP=`/`UDP=` values shown by `-Status` and in log warnings were reversed.

## macOS 0.2.0-beta.1 and Linux 0.2.0-beta.1 - 2026-11-28 (separate from the Windows version)

Same additions as Windows 1.3.0, in both Python versions ([`macos/`](macos/README.md), [`linux/`](linux/README.md)):

- **Checks with fix hints** at the end of `status` (VPN, Port Forwarding, qBittorrent, random port, UPnP, tunnel binding).
- **`status.json`** next to `config.json` (`"status_file": false` turns it off).
- **`on_port_change` hook**: your own script runs after a port change; ports passed in `PPS_*` environment variables.
- **Optional port reachability check** (`port_check`, off by default; `setup` asks, or `--port-check` / `--no-port-check`).
- **`support-bundle`** command: zip with checks, recent log, settings and status, with user name, public IPs and home path removed.
- 23 new tests per platform in `tests/test_extras.py` (the hook is tested with real scripts).

## Linux 0.1.0-beta.1 - 2026-11-26 (separate from the Windows version)

First test build of the Linux version in [`linux/`](linux/README.md). Python 3 standard library
only. Same approach as the macOS beta: port from NAT-PMP, automatic detection of the tunnel
interface (`proton0`, `wg0`, `tun0` ... - never a normal network card), one combined Web UI
update, never unbinds. Password in the desktop keyring (libsecret) or a mode-600 file;
systemd user service; XDG folders. Works with the Proton VPN app, WireGuard or OpenVPN.
Not yet tested on real hardware - testers wanted.

## macOS 0.1.0-beta.1 - 2026-11-25 (separate from the Windows version below)

First test build of the macOS version in [`macos/`](macos/README.md). Python 3 standard
library only. Finds the forwarded port over NAT-PMP, detects the VPN's `utunN` interface and
sets both in qBittorrent, stores the password in the Keychain and runs as a launchd agent.
Automated tests pass against mock servers; **not yet verified on a real Mac with ProtonVPN**.
The Windows scripts are unchanged by this release.

## 1.1.0 - 2026-11-21

### Fixed
- **Watchdog restart:** if the service was killed, the relaunched copy could fail with a
  fatal error because the global mutex was left abandoned. An abandoned mutex is now taken
  over, so the 10-minute watchdog reliably revives the service.
- **Self-inflicted qBittorrent ban:** after a rejected login (401) the service kept
  retrying every poll and could trip qBittorrent's 5-failure IP ban. It now logs the error
  once and stops retrying until `config.json` changes.
- Setup no longer assigns to PowerShell's reserved `$input` variable.

### Changed
- The service re-reads `config.json` every poll, so a new password or URL applies without
  restarting it.
- The slow recursive search for the ProtonVPN log folder runs at most every 5 minutes, and
  a folder that was found is remembered.
- The startup log line now includes the version.

### Security
- `Setup.ps1` reads the password from `$env:PROTONPORTSYNC_PASSWORD` when set, and warns
  that `-Password` on the command line can end up in shell history.
- Both Setup and the service warn when the WebUI URL is plain HTTP on a non-local address.

## 1.0.0

Initial release: keeps qBittorrent's listening port in sync with ProtonVPN's forwarded
port (log discovery, NAT-PMP confirmation, WebAPI update, logon task with watchdog).
