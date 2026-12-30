# ProtonPortSync for Linux (beta)

Keeps **qBittorrent**'s listening port - and its **network interface** - in sync with
**ProtonVPN** port forwarding on Linux, so you stay connectable without touching settings
by hand.

> **Beta.** This version has passed automated tests against a mock qBittorrent and a mock
> ProtonVPN gateway, but it has **not yet been run on a real Linux machine with real
> ProtonVPN**. See [Help wanted](#help-wanted---what-to-report) - your test report is the point
> of this release.

No dependencies: Python 3 standard library only (3.8+). Optional: `secret-tool` for the
desktop keyring.

## What it does

ProtonVPN gives you one forwarded port per VPN session, and it changes on every reconnect.
This tool:

1. Asks the ProtonVPN gateway for the forwarded port (NAT-PMP - the same request Proton's
   own manual setup guide uses with `natpmpc`). This works with the **Proton VPN app, plain
   WireGuard or OpenVPN** - it does not depend on any app's log.
2. Works out which tunnel interface (`proton0`, `wg0`, `tun0` ...) carries the VPN traffic.
3. Sets qBittorrent's `listen_port` and network interface through its Web UI API, in a single
   request, and reads them back to check.

Safety rules:

* **It never unbinds.** If the VPN drops, qBittorrent stays bound to the old (now missing)
  interface, so torrents stop instead of leaking over your normal connection. It never binds
  to `eth0`/`wlan0`: only tunnel devices are accepted (tun/tap, WireGuard, and raw-IP tunnels).
* **Only a verified port is applied.** The gateway must answer for UDP and for TCP, each answer
  must be a valid NAT-PMP reply to the request (same opcode and internal port, no refusal, non-zero
  external port and lifetime), and UDP and TCP must return the same port. Otherwise nothing is written.
* **The port and the tunnel are reported separately.** If the tunnel cannot be found, the port is still
  set, but the cycle is not in sync (`in_sync` false, state `iface_missing`). If qBittorrent refuses the
  interface, the state is `error` and `in_sync` is false.
* Nothing is written when qBittorrent is already correct.
* A wrong Web UI password is tried **once**, then it stops until you run `setup` again, so
  qBittorrent cannot ban your IP. `once` follows the same rule. A changed password (keyring entry,
  password file or `PROTONPORTSYNC_PASSWORD`) is tried again.
* Your password goes into the **desktop keyring** (libsecret) when available, otherwise into
  a file that only your user can read (mode 600). It is never put in the config file or on a
  command line. A failed keyring or file lookup is not repeated for 60 seconds.

You can turn the interface handling off during setup (`--no-interface`).

## Requirements

* Linux with **Python 3.8+** (`python3 --version`) and the `ip` command (package `iproute2`,
  present on practically every distribution).
* A running **systemd user session** for auto-start (any current desktop distribution).
  Without systemd you can still run `python3 protonportsync.py run` from your own autostart.
* Proton VPN (paid plan) with **port forwarding on**, connected to a P2P server.
* qBittorrent → *Tools → Options → Web UI*: **enabled**, with a username and password.
* qBittorrent → *Tools → Options → Connection*: **Random port off**, and
  **"Use UPnP / NAT-PMP port forwarding from my router" off**.
* Optional, for keyring storage: `secret-tool` (Debian/Ubuntu: `libsecret-tools`,
  Fedora: `libsecret`, Arch: `libsecret`).

## Install

1. Download the latest **Linux beta** zip from the
   [Releases](https://github.com/emperorgr/ProtonPortSync/releases) page and unzip it.
2. Open a terminal in the unzipped folder and run setup:

   ```sh
   cd ~/Downloads/ProtonPortSync-Linux-*
   python3 protonportsync.py setup
   ```

   It asks for your Web UI address (default `http://127.0.0.1:8080`), username and password,
   tests the login, saves the settings, runs a first sync, and offers to **start
   automatically at login** (a systemd user service that also restarts itself). It also asks
   whether to bind qBittorrent to the VPN interface (yes by default) and whether to enable the
   internet port check (no by default).

   No keyring? Setup asks whether to keep the password in `~/.config/protonportsync/password`
   instead (mode 600; the default answer is no). Without a keyring and without a terminal, setup
   stops unless you pass `--password-file`, so the password is never saved as a plain file without
   your say-so.

Where things live (XDG standard): settings in `~/.config/protonportsync`, the service's own copy
of the script in `~/.local/share/protonportsync`, logs in `~/.local/state/protonportsync`.
You can delete the download folder afterwards. If you set `PROTONPORTSYNC_HOME` or `PROTONPORTSYNC_LOGDIR`
when you run `install`, they are written into the unit as quoted `Environment=` values.
`setup` releases its own lock before it starts the service, so the new service can take it.

**Headless machine?** A user service normally stops when you log out. Run
`loginctl enable-linger` once and it keeps running.

**qBittorrent in Docker?** Use the container's published Web UI address in setup. Note that the
tunnel interface name is only meaningful when qBittorrent runs on the same host network as
the VPN; otherwise run setup with `--no-interface`.

## Command reference

```sh
python3 protonportsync.py [--config PATH] <command> [options]
```

`--config PATH` may be given before or after the command. The default is
`~/.config/protonportsync/config.json`.

| Command | What it does |
|---|---|
| `setup` | One-time configuration; stores the password (keyring or mode-600 file); optionally installs the systemd user service |
| `status` | Shows the VPN port, tunnel, qBittorrent state and the checks. Changes no settings |
| `once` | Runs one sync cycle |
| `run` | Runs the service loop in the foreground (what systemd runs). `--interval N` sets the poll interval in seconds (default `interval_seconds` from config.json, 20; minimum 5) |
| `install` | Copies the script to the data folder and (re)installs the systemd user service. Use it to update |
| `uninstall` | Removes the service. `--purge` also deletes settings, the saved password and logs |
| `support-bundle` | Writes a zip for a bug report (see below) |
| `version` | Prints the version |
| `print-unit` | Prints the systemd unit file (for debugging) |

Options of `setup`:

| Option | Meaning |
|---|---|
| `--url URL` | Web UI address (no question asked) |
| `--username NAME` | Web UI user name (no question asked) |
| `--password-stdin` | Reads the password from stdin. Otherwise `PROTONPORTSYNC_PASSWORD` is used, or a hidden prompt |
| `--password-file` | Stores the password in a mode-600 file instead of the keyring |
| `--skip-test` | Saves without testing the login first |
| `--no-interface` | Does not manage the qBittorrent network interface |
| `--port-check` / `--no-port-check` | Turns the internet port check on or off without asking |
| `--install` / `--no-install` | Installs or does not install the service without asking |

When `--url` is given, the interface and port-check questions are skipped and keep their current values
(or the defaults) unless you pass the matching option.

## Daily use

```sh
python3 ~/.local/share/protonportsync/protonportsync.py status   # port, interface, IN SYNC?
python3 ~/.local/share/protonportsync/protonportsync.py once     # one sync cycle now
tail -f ~/.local/state/protonportsync/ProtonPortSync.log
systemctl --user status protonportsync
```

Steady state is quiet on purpose: a line is written only when something changes, plus a
heartbeat every 30 minutes.

The log is `~/.local/state/protonportsync/ProtonPortSync.log`. It rotates at 1 MB and keeps one
backup, `ProtonPortSync.log.1`. Log, status and settings files are created with mode 600.

The password lookup order is: the `PROTONPORTSYNC_PASSWORD` environment variable, then the password
file, then the keyring.

## Status, checks and extras (0.2.0 and newer)

**Checks with fix hints.** `python3 protonportsync.py status` ends with a short list of findings in plain language, each with
what to do about it: VPN not connected, Port Forwarding off, qBittorrent unreachable / wrong password /
banned, random port on, UPnP on, qBittorrent not bound to the VPN tunnel, port mismatch. It changes no settings (it does refresh the gateway's port mapping, as the service does).

**`status.json`.** The service writes `status.json` next to `config.json` (`~/.config/protonportsync/`) after every
change, and at least every 5 minutes. Handy for your own scripts, widgets or monitoring:

```json
{ "version": "0.2.2-beta.1", "state": "in_sync", "inSync": true, "vpnConnected": true,
  "forwardedPort": 51820, "qbittorrentPort": 51820, "lastPortChangeUtc": "2026-11-28T09:14:02Z",
  "lastError": null, "portReachable": null, "portCheckedUtc": null, "updatedUtc": "2026-11-28T09:20:10Z" }
```

`state` is one of `in_sync`, `vpn_down` (no answer from the gateway), `port_unverified` (the gateway
answered but UDP and TCP do not give a usable, matching port), `iface_missing` (no tunnel found),
`qbt_unreachable`, `auth_failed`, `qbt_banned` or `error` (for example qBittorrent refused the port or
the interface). Turn the file off with `"status_file": false` in `config.json`.

**`status` and `once` with a rejected password.** Neither retries a rejected password. If `status.json` records
`auth_failed` and neither `config.json` nor the password file has changed since, they report that and do not
log in again. `status.json` then also holds `rejectedPasswordHash`: 16 hex characters of the SHA-256 of the
rejected password, so the tool can tell whether it is still the same password. The password itself is not
stored. In a support bundle the value is replaced with `(removed)`. `setup` always tries the password it has just saved.

**Run your own script when the port changes.** Set `on_port_change` in `config.json` to the full path of
an executable script or program (or a `.py` file). It runs after qBittorrent has accepted a new port and is
stopped if it takes longer than 15 seconds (with the programs it started). The details arrive as
environment variables: `PPS_EVENT` (`port_changed`), `PPS_NEW_PORT`, `PPS_OLD_PORT`, `PPS_VERSION`. The
password is never passed on to it. Make the script executable with `chmod +x`.

```sh
#!/bin/sh
echo "$(date) port $PPS_OLD_PORT -> $PPS_NEW_PORT" >> "$HOME/port-changes.txt"
```

**Optional: is the port really open?** Off by default; `setup` asks (or set `"port_check": true`). The first
check comes 2 minutes after a new port, then one every `port_check_minutes` (default 30, never less than 5).
The service asks `portcheck.transmissionbt.com` (change it with `port_check_url`, `{port}` is replaced)
whether your forwarded port answers from the internet. It only logs a warning and updates `status.json`; it
never changes anything. "Closed" is reported after two closed results in a row, and a service that does not
answer is never treated as "closed". That service sees your VPN IP address and the port number.

**Support bundle.** `python3 protonportsync.py support-bundle` puts a zip on your Desktop (or in your home folder) with:

* `report.txt`: the checks, with their hints,
* `config.json`: settings with the user name replaced by `(set)`,
* `status.json`,
* the recent log: `ProtonPortSync.log` and `ProtonPortSync.log.1` (last 1000 lines of each).

The zip is created with mode 600 (readable only by your user).

Masked: your user name, public IP addresses, IPv6 addresses (except `::1`), remote hostnames, the path and
query of a remote WebUI URL, credentials in URLs, and your home folder path. Look inside before you share it.

## Tunnel detection

The tunnel is any interface that carries the route to the gateway (`ip -o route get 10.2.0.1`) and is one of:
a tun/tap device (OpenVPN), a WireGuard device, or a raw-IP tunnel (`ARPHRD` type 65534). Normal network
cards are never accepted. If `ip route get` fails, the tool uses a tunnel with a `10.2.x.x` address only when
exactly one such tunnel exists.

## Updating to a new build

Settings and your password are kept outside the download, so you do **not** run `setup` again:

1. Download and unzip the new release.
2. From the new folder: `python3 protonportsync.py install`
   (replaces the service's copy and restarts it).
3. Check: `python3 protonportsync.py status`.

## Uninstall

```sh
python3 protonportsync.py uninstall            # remove the service, keep settings
python3 protonportsync.py uninstall --purge    # also delete settings, saved password and logs
```

`--purge` deletes only the files the tool creates (`config.json`, `password`, `status.json`, the lock file,
`ProtonPortSync.log` and `ProtonPortSync.log.1`), plus leftover `*.tmp` files from them. A folder is removed
only if it is then empty. It refuses to touch `/` or your home folder. A `--config` file inside those folders is
removed with them; a settings file outside them is kept and reported.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `No answer from the ProtonVPN gateway` (state `vpn_down`) | VPN not connected, not a P2P server, or port forwarding is off in the Proton app / config. |
| Gateway answers but ports differ or are missing (state `port_unverified`) | Nothing is written. Reconnect the VPN to get a fresh port. |
| `Could not find the VPN tunnel interface` (state `iface_missing`) | Port sync still works, but the interface is not changed. Run `ip -o route get 10.2.0.1` while connected and report the output. |
| `qBittorrent did not accept network interface` (state `error`) | qBittorrent kept its old interface. Check *Options → Advanced → Network interface*. |
| `Cannot create the lock file` | The data folder is not writable. `run` stops with exit status 1; fix the folder's permissions and start it again. |
| `Password not found` | The service could not read the keyring (locked, or no session bus) and there is no password file. Run `setup --password-file`. |
| `Aborted: no password was saved` | `setup` ran without a terminal and without a keyring. Run it again with `--password-file`. |
| `rejected the username/password` | Wrong Web UI credentials. Run `setup` again. |
| `banned this IP` | Too many failed logins. Restart qBittorrent (clears the ban); the tool waits 5 minutes. |
| Port keeps reverting | Turn off *Random port* in qBittorrent's connection settings. |
| Service not running after reboot | Make sure `systemctl --user is-enabled protonportsync` says enabled; headless boxes need `loginctl enable-linger`. |

The service restarts itself after a failure (`Restart=on-failure`, 30 seconds apart). When another instance
already holds the lock, `run` exits with code 75 and systemd retries it every 30 seconds until the lock is free,
so two copies never run side by side.

## Help wanted - what to report

Built from Proton's documentation and automated tests, so a few things need a real machine to
confirm. Please report (redact your public/VPN IP addresses):

1. Which setup: Proton VPN app, WireGuard config, or OpenVPN? Which distribution?
2. Did `setup` finish, and does `status` say **IN SYNC** while connected?
3. Is the port shown by `status` the **same port the Proton VPN app/website shows**?
4. Did qBittorrent accept the interface (*Options → Advanced → Network interface*)? After you
   **disconnect and reconnect**, did it follow?
5. Does it start at login and survive a reboot? Did the keyring work under systemd?
6. If something failed: the output of `status`, the last lines of
   `~/.local/state/protonportsync/ProtonPortSync.log`, and `ip -o route get 10.2.0.1`. Did the state show
   `iface_missing` or `port_unverified`?

New in 0.2: does `support-bundle` produce a zip that looks right and has nothing private in it? Do the
`status` checks tell you something true (and fix hints that fit your setup)? If you use `on_port_change`,
did your script run?

Open an [issue](https://github.com/emperorgr/ProtonPortSync/issues) or reply on the Reddit
thread.

## Tests

```sh
cd linux
python3 -m unittest discover -s tests -v
```

Covers NAT-PMP packets and replies, tunnel detection (against a fake `/sys/class/net`), the systemd unit,
XDG paths, the private password file, the status file, the port-change hook, the internet port check, the
health checks, masking and the support bundle, and end-to-end runs against a mock qBittorrent API and a mock
gateway (port change, new tunnel after reconnect, VPN down, mismatched ports, wrong password, qBittorrent not
running).

## Differences from the other versions

| | Windows | macOS (beta) | Linux (beta) |
|---|---|---|---|
| Language | PowerShell 5.1 | Python 3 | Python 3 |
| Finds the port from | Proton app log + NAT-PMP | NAT-PMP only | NAT-PMP only |
| Network interface | Set once by hand | Detected (`utunN`) | Detected (`proton0`, `wg0`, `tun0` ...) |
| Password storage | Windows DPAPI | macOS Keychain | Keyring (libsecret) or mode-600 file |
| Background service | Scheduled task | launchd agent | systemd user service |
| Auto-update | Yes (1.2.0+) | No | No |

Independent, unofficial project; not affiliated with Proton AG or the qBittorrent project.
MIT licensed - see [LICENSE](../LICENSE).
