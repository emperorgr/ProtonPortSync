# Changelog

## Known limitations

The Windows and macOS fixes in the entries below could not be run on those platforms by the author.
They are verified by the CI runs and by testers. The macOS and Linux versions have been tested against
mock qBittorrent and mock gateway servers only; a real ProtonVPN connection has not been tested yet.

## 1.3.1 - unreleased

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

## macOS 0.2.1-beta.1 - unreleased (separate from the Windows version)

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

## Linux 0.2.1-beta.1 - unreleased (separate from the Windows version)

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
