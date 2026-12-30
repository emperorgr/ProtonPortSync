# ProtonPortSync for macOS (beta)

Keeps **qBittorrent**'s listening port - and its **network interface** - in sync with
**ProtonVPN** port forwarding on a Mac, so you stay connectable without touching settings
by hand.

> **Beta.** This version has passed automated tests against a mock qBittorrent and a mock
> ProtonVPN gateway, but it has **not yet been run on a real Mac with real ProtonVPN**.
> See [Help wanted](#help-wanted---what-to-report) - your test report is the point of this
> release.

No dependencies: Python 3 standard library only.

## What it does on a Mac

ProtonVPN gives you one forwarded port per VPN session, and it changes on every reconnect.
On a Mac there is a second thing that changes: qBittorrent has no "ProtonVPN" entry in its
network interface list, only the tunnel's name (`utun4`, `utun5`, ...), and **the number can
be different each time you connect**. This tool handles both:

1. Asks the ProtonVPN gateway for the forwarded port (NAT-PMP - the same request Proton's
   own manual setup guide uses with `natpmpc`).
2. Works out which `utunN` interface carries the VPN traffic.
3. Sets qBittorrent's `listen_port` and network interface through its Web UI API, in a single
   request, and reads them back to check.

Safety rules:

* **It never unbinds.** If the VPN drops and no tunnel is found, qBittorrent stays bound to
  the old (now missing) interface, so torrents stop instead of leaking over your normal
  connection. It only ever switches to a *new* tunnel.
* **Only a verified port is applied.** The gateway must answer for UDP and for TCP, each answer
  must be a valid NAT-PMP reply to the request (same opcode and internal port, no refusal, non-zero
  external port and lifetime), and UDP and TCP must return the same port. Otherwise nothing is written.
* **The port and the tunnel are reported separately.** If the tunnel cannot be found, the port is still
  set, but the cycle is not in sync (`in_sync` false, state `iface_missing`). If qBittorrent refuses the
  interface, the state is `error` and `in_sync` is false.
* Nothing is written when qBittorrent is already correct.
* A wrong Web UI password is tried **once**, then it stops until you run `setup` again, so
  qBittorrent cannot ban your IP. `once` follows the same rule. A failed Keychain lookup is not repeated
  for 60 seconds.
* Your password is stored in the **macOS Keychain**, not in a file.

You can turn the interface handling off during setup (`--no-interface`) if you prefer to set
the interface yourself.

## Requirements

* macOS with **Python 3**. Check with `python3 --version` in Terminal. If it is missing,
  macOS offers to install Apple's command line tools; or run `xcode-select --install`.
* Proton VPN (paid plan) with **port forwarding turned on**, connected to a P2P server.
* qBittorrent → *Settings → Web UI*: **enabled**, with a username and password.
* qBittorrent → *Settings → Connection*: **Random port off**, and
  **"Use UPnP / NAT-PMP port forwarding from my router" off**.

## Install

1. Download the latest **macOS beta** zip from the
   [Releases](https://github.com/emperorgr/ProtonPortSync/releases) page and unzip it.
2. Open Terminal, go to the unzipped folder, and run setup:

   ```sh
   cd ~/Downloads/ProtonPortSync-macOS-*
   python3 protonportsync.py setup
   ```

   It asks for your Web UI address (default `http://127.0.0.1:8080`), username and password,
   tests the login, saves the settings, runs a first sync, and offers to **start automatically
   at login** (a launchd agent that also restarts itself if it ever stops). It also asks whether to
   bind qBittorrent to the VPN interface (yes by default) and whether to enable the internet port
   check (no by default).

The service runs from its own copy in `~/Library/Application Support/ProtonPortSync`, so you
can delete the download folder afterwards.

## Command reference

```sh
python3 protonportsync.py [--config PATH] <command> [options]
```

`--config PATH` may be given before or after the command. The default is
`~/Library/Application Support/ProtonPortSync/config.json`.

| Command | What it does |
|---|---|
| `setup` | One-time configuration; stores the password in the Keychain; optionally installs the LaunchAgent |
| `status` | Shows the VPN port, tunnel, qBittorrent state and the checks. Changes no settings |
| `once` | Runs one sync cycle. Like `status`, it does not log in again after a rejected password (see Safety rules) |
| `run` | Runs the service loop in the foreground (what launchd runs). `--interval N` sets the poll interval in seconds (default `interval_seconds` from config.json, 20; minimum 5). If another instance holds the lock, it exits with code 75 and launchd starts it again later |
| `install` | Copies the script to the support folder and (re)installs the LaunchAgent. Use it to update |
| `uninstall` | Removes the LaunchAgent. `--purge` also deletes the Keychain entry and the known settings, status and log files (see below) |
| `support-bundle` | Writes a zip for a bug report (see below) |
| `version` | Prints the version |
| `print-plist` | Prints the LaunchAgent plist (for debugging) |

Options of `setup`:

| Option | Meaning |
|---|---|
| `--url URL` | Web UI address (no question asked) |
| `--username NAME` | Web UI user name (no question asked) |
| `--password-stdin` | Reads the password from stdin. Otherwise `PROTONPORTSYNC_PASSWORD` is used, or a hidden prompt |
| `--skip-test` | Saves without testing the login first |
| `--no-interface` | Does not manage the qBittorrent network interface |
| `--port-check` / `--no-port-check` | Turns the internet port check on or off without asking |
| `--install` / `--no-install` | Installs or does not install the LaunchAgent without asking |

When `--url` is given, the interface and port-check questions are skipped and keep their current values
(or the defaults) unless you pass the matching option.

## Daily use

```sh
python3 protonportsync.py status     # VPN port, tunnel interface, qBittorrent state, IN SYNC?
python3 protonportsync.py once       # run one sync cycle now
tail -f ~/Library/Logs/ProtonPortSync/ProtonPortSync.log
```

Steady state is quiet on purpose: a line is written only when something changes, plus a
heartbeat every 30 minutes. If you installed it, run these from the installed copy:
`python3 ~/Library/Application\ Support/ProtonPortSync/protonportsync.py status`.

The log is `~/Library/Logs/ProtonPortSync/ProtonPortSync.log`. It rotates at 1 MB and keeps one
backup, `ProtonPortSync.log.1`. Log, status and settings files are created with mode 600. Output
of launchd itself goes to `launchd.log` in the same folder.

## Status, checks and extras (0.2.0 and newer)

**Checks with fix hints.** `python3 protonportsync.py status` ends with a short list of findings in plain language, each with
what to do about it: VPN not connected, Port Forwarding off, qBittorrent unreachable / wrong password /
banned, random port on, UPnP on, qBittorrent not bound to the VPN tunnel, port mismatch. It changes no settings (it does refresh the gateway's port mapping, as the service does).

**`status.json`.** The service writes `status.json` next to `config.json` (`~/Library/Application Support/ProtonPortSync/`) after every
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
`auth_failed` and `config.json` has not changed since, they report that and do not log in again. `setup` always
tries the password it has just saved.

**Run your own script when the port changes.** Set `on_port_change` in `config.json` to the full path of
an executable script or program (or a `.py` file). It runs after qBittorrent has accepted a new port and is
stopped if it takes longer than 15 seconds (with the programs it started). The details arrive as
environment variables: `PPS_EVENT` (`port_changed`), `PPS_NEW_PORT`, `PPS_OLD_PORT`, `PPS_VERSION`. The
settings password is never passed on to it. Make the script executable with `chmod +x`.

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
* the recent log: `ProtonPortSync.log`, `ProtonPortSync.log.1` and `launchd.log` (last 1000 lines of each).

The zip is created with mode 600 (readable only by your user).

Masked: your user name, public IP addresses, IPv6 addresses (except `::1`), remote hostnames, credentials in
URLs, the query string and path of URLs, and your home folder path. Look inside before you share it.

## Updating to a new build

Settings and your Keychain password are kept outside the download, so you do **not** run
`setup` again:

1. Download and unzip the new release.
2. In Terminal, from the new folder:

   ```sh
   python3 protonportsync.py install
   ```

   This stops the old service, replaces its copy with the new version and starts it again.
3. Check: `python3 protonportsync.py status`, and look for
   `ProtonPortSync <version> started` in the log.

## Uninstall

```sh
python3 protonportsync.py uninstall            # remove the background service, keep settings
python3 protonportsync.py uninstall --purge    # also delete settings, Keychain entry and logs
```

`--purge` deletes only the known files: `config.json`, `status.json`, the copy of the script, the lock file,
`ProtonPortSync.log`, `ProtonPortSync.log.1` and `launchd.log`. A settings file you pointed to with `--config`
is removed only when it is inside those folders; otherwise it is kept and reported. A folder is removed only
when it is then empty. The tool refuses to touch `/` or your home folder.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `No answer from the ProtonVPN gateway` (state `vpn_down`) | VPN not connected, not on a P2P server, or port forwarding is off in the Proton app. |
| Gateway answers but ports differ or are missing (state `port_unverified`) | Nothing is written. Reconnect the VPN to get a fresh port. |
| `Could not find the VPN tunnel interface` (state `iface_missing`) | The port is still set, but the tool could not match a `utunN` to the VPN, so the interface is not changed. Run `route -n get 10.2.0.1` while connected and report the output. |
| `qBittorrent did not accept network interface` (state `error`) | qBittorrent kept its old interface. Check *Settings → Advanced → Network interface*. |
| `ProtonPortSync is already running in the background` (exit code 75) | Not a fault. The running service holds the lock, so this second `run` exits and launchd starts it again later. |
| `rejected the username/password` | Wrong Web UI credentials. Run `setup` again. |
| `banned this IP` | Too many failed logins. Restart qBittorrent (clears the ban); the tool waits 5 minutes. |
| Port keeps reverting | Turn off *Random port* in qBittorrent's connection settings. |
| Keychain asks for permission | Choose **Always Allow** once; please tell us (see below). |

## Help wanted - what to report

This beta is built from Proton's documentation and automated tests, so a few things need a real
Mac to confirm. Please report (redact your public/VPN IP addresses):

1. Did `setup` finish, and does `status` say **IN SYNC** while connected to Proton?
2. Is the port shown by `status` the **same port the Proton VPN app shows**?
3. Did qBittorrent accept the interface (*Settings → Advanced → Network interface* shows
   `utunN`)? And after you **disconnect and reconnect**, did it follow to the new `utunN`?
4. Does it start at login and survive a reboot? Any **Keychain prompt** under launchd?
5. If something failed: the output of `python3 protonportsync.py status`, the last lines of
   `~/Library/Logs/ProtonPortSync/ProtonPortSync.log`, and the output of
   `route -n get 10.2.0.1` while connected. Did the state show `iface_missing` or `port_unverified`?

New in 0.2: does `support-bundle` produce a zip that looks right and has nothing private in it? Do the
`status` checks tell you something true (and fix hints that fit your setup)? If you use `on_port_change`,
did your script run?

Open an [issue](https://github.com/emperorgr/ProtonPortSync/issues) or reply on the Reddit
thread.

## Tests

```sh
cd macos
python3 -m unittest discover -s tests -v
```

Covers NAT-PMP packets and replies, route/ifconfig parsing, the status file, the port-change hook,
the internet port check, the health checks, masking and the support bundle, and end-to-end runs against a
mock qBittorrent API and a mock gateway (port change, new tunnel after reconnect, VPN down, mismatched ports,
wrong password, qBittorrent not running).

## Differences from the Windows version

| | Windows | macOS (beta) |
|---|---|---|
| Language | PowerShell 5.1 | Python 3 |
| Finds the port from | ProtonVPN app log, confirmed by NAT-PMP | NAT-PMP only (no app log needed) |
| Network interface | Set once by hand ("ProtonVPN" adapter keeps its name) | Detected and set automatically |
| Password storage | Windows DPAPI | macOS Keychain |
| Background service | Scheduled task + 10-min watchdog | launchd agent (restarts itself) |
| Automatic updates | Yes (1.2.0+) | No |

Independent, unofficial project; not affiliated with Proton AG or the qBittorrent project.
MIT licensed - see [LICENSE](../LICENSE).
