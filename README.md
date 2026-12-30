# ProtonPortSync

Keeps **qBittorrent**'s listening port automatically in sync with **ProtonVPN**'s
port-forwarding port, so you stay connectable without ever touching the port by hand.

No dependencies: pure Windows PowerShell 5.1 (already on every Windows 10/11 machine).

> **On a Mac?** There is a **beta macOS version** (Python 3, also dependency-free) in
> [`macos/`](macos/README.md). Besides the port it also follows ProtonVPN's changing `utunN`
> network interface. It needs testers - see its README.
>
> **On Linux?** There is also a **beta Linux version** (Python 3, systemd user service) in
> [`linux/`](linux/README.md). It works with the Proton VPN app, WireGuard or OpenVPN and
> needs testers too.

---

## Why a companion service instead of a qBittorrent patch?

ProtonVPN reserves **exactly one** externally reachable port per VPN session. That port:

* changes on every reconnect,
* **cannot be chosen** — NAT-PMP only honors a mapping for the already-reserved port,
* is announced by the ProtonVPN client in its log as `Port pair <port>-><port>`.

Because the port lives outside qBittorrent, the only reliable integration point is
qBittorrent's official WebAPI (`/api/v2/app/setPreferences` → `listen_port`).
Patching the C++ source would still have to shell out to the ProtonVPN log, so it
adds a fragile rebuild for no functional gain.

> Verified against ProtonVPN's NAT-PMP gateway: asking for the reserved port returns
> the **same** port on TCP **and** UDP. Asking for any other port returns a *different*
> external port that ProtonVPN does not actually forward. Discovery, not invention.

## How it works

```
ProtonVPN client log  ──►  port discovery   (client-logs*.txt, newest "Port pair X->X")
                     ──►  NAT-PMP confirm   (10.2.0.1:5351, refreshes TCP+UDP lease)
                     ──►  change detection  (only acts when the port differs)
                     ──►  qBittorrent WebAPI(setPreferences {"listen_port":X})
                     ──►  read-back verify  (confirms qBittorrent accepted it)
```

Safety rails:

* The port is applied when NAT-PMP confirms it. If the gateway does not confirm it, the port is
  still applied while the ProtonVPN log entry is **fresh** (under 5 minutes old), with a warning in
  the log. A stale entry that NAT-PMP does not confirm is skipped (state `port_unverified`), so a
  disconnected VPN does not push an old port.
* If qBittorrent already listens on the correct port, nothing is written (idempotent).
* `random_port` in qBittorrent is reported as a warning, because it would fight the sync.
* Repeated identical log lines are written once, so a steady state does not flood the log.

### qBittorrent API quirks handled

Both were verified against the qBittorrent 5.2.3 source, not guessed:

* **Login returns HTTP 200 with an empty body** on success (`AuthController::loginAction`
  calls `setStatus(Ok)` without a result). Older builds returned the literal `Ok.`.
  The tool accepts both and then *proves* the session by calling an authenticated endpoint.
  qBittorrent versions before 5.2 answer a failed login with HTTP 200 and the body `Fails.`; the
  tool recognises that as a rejected password.
* **No `Origin`/`Referer` headers are sent.** `WebApplication::isCrossOriginRequest()`
  explicitly returns `false` when both are absent ("lets be permissive here" — the
  supported path for Web API clients). Supplying them can trigger an origin mismatch.

## Setup (one time)

Either **double-click `Setup.cmd`** in the project folder, or run in PowerShell:

```powershell
cd ProtonPortSync
powershell -ExecutionPolicy Bypass -File .\ProtonPortSync.Setup.ps1 -RegisterStartup
```

You will be asked for (the ProtonVPN Logs folder only if it is not found automatically):

| Prompt        | Default                     |
|---------------|-----------------------------|
| WebUI URL     | `http://127.0.0.1:8080`     |
| Username      | `admin`                     |
| Password      | *(hidden input)*            |

After the login test, Setup asks whether to install updates automatically (default: yes) and whether
to enable the internet port check (default: no). Both questions can be answered in advance with the
switches below.

The password is encrypted with **Windows DPAPI (CurrentUser)** — it is readable only
by your Windows account on this machine, never stored in plaintext.

`-RegisterStartup` installs a hidden logon task (`ProtonPortSync`) that starts the
service in the background. Omit it to run manually. `Setup.cmd` always passes `-RegisterStartup`.

### Setup switches

| Switch | Meaning |
|---|---|
| `-WebUiUrl`, `-Username` | Web UI address and user name (defaults `http://127.0.0.1:8080`, `admin`). |
| `-Password` | Password on the command line. It works, but Setup warns that other processes can see it and that it can end up in shell history. Prefer the prompt or `$env:PROTONPORTSYNC_PASSWORD`. |
| `-LogDirectory` | The ProtonVPN Logs folder, when it is not found automatically. |
| `-RegisterStartup` | Install the hidden logon task and its 10-minute watchdog, and start it. |
| `-SkipTest` | Save without testing the login first. |
| `-NonInteractive` | Never prompt (see below). |
| `-AutoUpdate` / `-NoAutoUpdate` | Answer the automatic-update question without asking. |
| `-PortCheck` / `-NoPortCheck` | Answer the internet port check question without asking. |

**`-NonInteractive`** is for scripts and unattended setup:

* It needs a password: pass `-Password`, or set `$env:PROTONPORTSYNC_PASSWORD`. Without one Setup
  stops with `No password: pass -Password or set $env:PROTONPORTSYNC_PASSWORD (-NonInteractive does not prompt).`
* If the ProtonVPN Logs folder is not found automatically, pass `-LogDirectory`. Otherwise Setup stops with
  `ProtonVPN Logs folder not found. Pass it with -LogDirectory (-NonInteractive does not prompt).`
* A failed login test stops Setup with `Connection test failed; not saving (non-interactive).` (there is no
  "save anyway" question).
* Defaults: automatic updates **on** and the port check **off**, unless `-NoAutoUpdate` or `-PortCheck`
  say otherwise. Earlier answers in `config.json` are not kept for these two settings.

```powershell
$env:PROTONPORTSYNC_PASSWORD = 'yourpass'
.\ProtonPortSync.Setup.ps1 -NonInteractive -WebUiUrl http://127.0.0.1:8080 -Username admin -RegisterStartup
```

The environment variable keeps the password off the process command line. The line that sets it
is still typed, though, and PowerShell may keep it in its history (PSReadLine). After the run, remove
the variable with `Remove-Item Env:PROTONPORTSYNC_PASSWORD` and delete that line from the history file
shown by `(Get-PSReadLineOption).HistorySavePath`.

### Double-click launchers

* **`Setup.cmd`** runs Setup with `-RegisterStartup` and waits for a key before closing.
* **`Status.cmd`** runs `-Status` and waits for a key before closing.

Both start the scripts in the folder they are in, using the full path, so they work wherever the folder is.

## Updating

### Automatic updates (version 1.2.0 and newer)

The background service checks this project's GitHub releases every 6 hours and installs a
newer version **by itself, with no prompt and no action from you**. It then restarts itself
on the new version within seconds. Your settings, encrypted password and logs are never
touched, and nothing needs to be set up again.

How it stays safe:

* **Only tags of the form `vX.Y.Z` count**: a lowercase `v`, three numbers, nothing after them.
  Pre-releases (`v1.3.0-beta.1`), tags without the `v` and the macOS test builds (`macos-v...`) are ignored.
* The public release feed is read first, the REST API is the fallback. The feed does not carry the
  pre-release flag, so the release it picks is checked once more through the REST API. A draft or
  pre-release is dropped. If that check cannot be made (rate limit, network), the feed result stands.
* Only a fixed list of file names is taken from the archive (the scripts, `*.cmd`, the README,
  CHANGELOG, LICENSE). Paths inside the zip are never used, Windows device names are skipped, and the
  extracted files are capped at 5 MB.
* Before anything is replaced, every staged `.ps1` must parse, and the version inside
  `ProtonPortSync.ps1` must equal the release tag. A bad download changes nothing.
* The update is recorded as **pending before the first file is copied**. The current files are first copied to
  `%LOCALAPPDATA%\ProtonPortSync\backup\<version>`. That folder counts as complete only when its `.complete`
  marker has been written, and an update is not installed without a complete backup. Only the **3 newest
  backups** are kept.
* A new version is **confirmed** when either it has run for **3 minutes** and **3 sync cycles** ended in sync,
  or it has run for **30 minutes** and **30 cycles** had no error (this covers a service that waits for
  qBittorrent or a forwarded port).
* Every start of an unconfirmed version counts. The first **3 unconfirmed starts** are allowed. On the
  **fourth**, the next start restores the previous files (only the allow-listed names are restored) and that
  version is skipped from then on. A version that has run for 10 minutes without an unhandled error resets
  this count to 1.
* If the restore itself fails, the pending marker is kept and the restore is retried on the next start. While
  that restore is outstanding, no update is installed and a healthy start does not confirm the files.
* While an update is still unconfirmed, no second update is installed, for up to **24 hours**. After that an
  unconfirmed update no longer blocks the check. A newer release installed then keeps the last **confirmed**
  version as the rollback target: its backup is kept, and the unconfirmed version is not backed up as a target.
  A rollback returns to the confirmed version. If that backup is missing or incomplete, the running version is
  backed up instead and a warning is logged.
* If copying the new files fails, the running files are restored from a temporary copy, and the marker goes
  back to the confirmed target with its counters.
* The state file `update-state.json` that holds this bookkeeping is written atomically. An empty file counts as
  defaults. If the file exists but cannot be read, it is never overwritten, the checks back off to one hour, and
  no update is installed until it is fixed or deleted.
* A folder that is a **git checkout** is never auto-updated (use `git pull`).
* The log says what happened: `Updated ProtonPortSync 1.2.0 -> 1.2.1. Restarting.`

**Trust, stated plainly:** automatic updates run code that the service downloads from this repository's
releases, over HTTPS, with your user rights. The releases are **not signed**. The checks above confirm the
tag, the archive layout and the version number, not the author's identity by a cryptographic signature.
If you do not want that, say no in Setup, or turn it off later with this line in
`%LOCALAPPDATA%\ProtonPortSync\config.json`:

```json
"AutoUpdate": false
```

`"UpdateCheckHours": 6` sets the interval (1 to 168 hours). Setup skips the question with `-AutoUpdate`
or `-NoAutoUpdate`; re-running Setup keeps your earlier answer as the default.

Commands for doing it by hand:

```powershell
.\ProtonPortSync.ps1 -CheckUpdate   # is a newer version out? (installs nothing)
.\ProtonPortSync.ps1 -Update        # install it now and restart the background service
```

> **Upgrading from 1.1.x to 1.2.0 is manual, once:** older versions do not contain the
> updater. Use the manual steps below. From 1.2.0 on, updates install themselves.

### Manual update (any version)

Your settings (`config.json`, the encrypted password) and the log live in
`%LOCALAPPDATA%\ProtonPortSync`, outside the project folder, so an update never touches them
and you do **not** need to run Setup again.

1. **Get the new files.** Either `git pull` in the project folder, or download the
   *Source code (zip)* of the latest [release](https://github.com/emperorgr/ProtonPortSync/releases/latest),
   extract the zip, open the single folder inside it, and copy its contents over the old project folder
   (overwrite when asked).
2. **Stop the running service.** The old version keeps running from memory until you stop it.
   It is a hidden `powershell.exe`; this command stops only that one:

   ```powershell
   Get-CimInstance Win32_Process |
       Where-Object { $_.CommandLine -match 'ProtonPortSync\.ps1' -and $_.ProcessId -ne $PID } |
       ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
   ```
3. **Start the new one.** Either wait up to 10 minutes for the watchdog, or start it right away:

   ```powershell
   Start-ScheduledTask -TaskName ProtonPortSync
   ```
4. **Check it.** Run `.\ProtonPortSync.ps1 -Status` (it should say `IN SYNC`), and look for
   `ProtonPortSync <version> started` in `%LOCALAPPDATA%\ProtonPortSync\ProtonPortSync.log`.

If you **moved the project folder**, run `ProtonPortSync.Setup.ps1 -RegisterStartup` once from
the new location so the logon task points at it. If you run the service manually instead of
through the task, just stop it (step 2) and start it again the way you normally do.

See [CHANGELOG.md](CHANGELOG.md) for what changed in each version.

## Daily use

```powershell
# live status: VPN IP, forwarded port, NAT-PMP confirmation, qBittorrent port, checks
.\ProtonPortSync.ps1 -Status

# run one sync cycle (useful for testing)
.\ProtonPortSync.ps1 -Once

# run in the foreground
.\ProtonPortSync.ps1

# poll interval in seconds; without this option (or with 0) IntervalSeconds in config.json is used
# (20 if that is 0 or missing). The final value is never below 5
.\ProtonPortSync.ps1 -IntervalSeconds 30

# zip with logs, checks and settings (secrets removed) to attach to a bug report
.\ProtonPortSync.ps1 -SupportBundle
```

Log file: `%LOCALAPPDATA%\ProtonPortSync\ProtonPortSync.log` (rotates at 1 MB; the previous file is kept
as `ProtonPortSync.log.old`).
Config:   `%LOCALAPPDATA%\ProtonPortSync\config.json`.

Steady state is silent on purpose (no repeated lines, also none while the VPN is down). A heartbeat is
written every 30 minutes so "no output" never looks like a dead service.

## Status, checks and extras (version 1.3.0 and newer)

**Checks with fix hints.** `-Status` now ends with a short list of findings in plain language,
each with what to do about it, for example *"qBittorrent is not bound to a network interface"*
(a leak risk if the VPN drops), *"random port is turned on"*, *"the VPN is connected but Proton has
not announced a forwarded port"* (Port Forwarding is off in the Proton app), or *"cannot reach
qBittorrent"* (Web UI switched off). It changes no settings (it does refresh the gateway's port mapping,
as the service does).

**`-Status` and `-Once` do not retry a rejected password.** If `status.json` says `auth_failed` and `config.json`
has not changed since, both show that and do not log in. Each failed login counts towards
qBittorrent's ban. The check is lifted when `config.json` changes (re-run Setup).

**`status.json`.** After every change the service writes `%LOCALAPPDATA%\ProtonPortSync\status.json`
(at least every 5 minutes), handy for your own scripts, widgets or monitoring. It is UTF-8 without a
byte-order mark:

```json
{ "version": "1.3.2", "state": "in_sync", "inSync": true, "vpnConnected": true,
  "forwardedPort": 51820, "qbittorrentPort": 51820, "lastPortChangeUtc": "2026-11-28T09:14:02Z",
  "lastError": null, "portReachable": null, "portCheckedUtc": null, "updatedUtc": "2026-11-28T09:20:10Z" }
```

`state` is one of `in_sync`, `vpn_down`, `qbt_unreachable`, `auth_failed`, `qbt_banned`,
`port_unverified`, `error`. Turn it off with `"StatusFile": false` in `config.json`.

**Run your own script when the port changes.** Set `OnPortChange` in `config.json` to the full path
of a `.ps1`, `.cmd`, `.bat` or `.exe` file (use `\\` or `/` in JSON paths). It runs hidden, after qBittorrent
has accepted a new port, and is stopped if it takes longer than 15 seconds (together with any programs it
started). The details arrive as environment variables: `PPS_EVENT` (`port_changed`), `PPS_NEW_PORT`,
`PPS_OLD_PORT`, `PPS_VERSION`. Example `notify.cmd`:

```bat
@echo off
echo %date% %time% port %PPS_OLD_PORT% -^> %PPS_NEW_PORT% >> "%USERPROFILE%\port-changes.txt"
```

**Optional: is the port really open?** Off by default. Setup asks, `-PortCheck` / `-NoPortCheck` answer
without asking, or set `"PortCheck": true`. The first check comes 2 minutes after a new port, then one
every `PortCheckMinutes` (default 30, never less than 5). The service asks `portcheck.transmissionbt.com`
(change it with `PortCheckUrl`, `{port}` is replaced) whether your forwarded port answers from the
internet. It only logs a warning and updates `status.json`; it never changes anything. "Closed" is
reported after two closed results in a row, and a service that does not answer is never treated as
"closed". This service sees your VPN IP address and the port number.

**Support bundle.** `.\ProtonPortSync.ps1 -SupportBundle` puts a zip on your Desktop with:

* `report.txt`: the checks, with their hints,
* `config.json`: settings with the password removed and the user name shown as `(set)`,
* `status.json` and `update-state.json`,
* the last 1000 lines of `ProtonPortSync.log` and of `ProtonPortSync.log.old`.

Masked: public IPv4 and IPv6 addresses, remote hostnames (in the WebUI URL and in log text), user name and
password inside URLs, and your profile folder paths, both as written and as escaped inside JSON. Private addresses such as `192.168.x.x` stay readable.
Look inside before you share it.

## Behaviour in each situation

| Situation | What happens |
|---|---|
| VPN reconnects with a new port | Detected from the log within one poll (20 s by default), confirmed via NAT-PMP, pushed to qBittorrent |
| VPN disconnects | A stale log entry (over 5 min old) that NAT-PMP does not confirm is not applied. A fresh but unconfirmed port is applied for up to 5 minutes, with a warning. Resumes automatically on reconnect |
| qBittorrent is closed | The service keeps running and retrying; it syncs on the first poll after qBittorrent starts |
| qBittorrent starts with an outdated port | It loads the old port from its own config, then the service corrects it within ~20 s |
| Windows reboot / logoff | The logon task restarts the service, which syncs within ~20 s |
| Service process killed | A 10-minute watchdog trigger relaunches it; a global mutex makes duplicates exit instantly (a mutex left behind by the killed process is taken over cleanly) |
| Wrong qBittorrent password (401) | Logged once. The service stops after the first rejection, so qBittorrent's ban counter is not fed. It tries again only after `config.json` is edited (re-run Setup) or the service restarts |
| You edit `config.json` | Picked up on the next poll, no restart needed |
| A new GitHub release appears | Installed automatically within about 6 hours, and the service restarts itself (see *Updating*); rolled back if the new version cannot stay running |

The only hard requirement is that the service is running. It starts at logon and is
supervised by the watchdog, so in normal use nothing else is needed.

## Requirements / prerequisites

* ProtonVPN connected with **Port forwarding enabled** (Plus plan feature).
* qBittorrent → *Options → Connection*: **Network Interface = ProtonVPN**, and **Random port = off**.
* qBittorrent → *Options → Web UI*: **enabled**, with a username/password.

### Portable qBittorrent (PortableApps etc.)

A portable qBittorrent works exactly like a normal install: ProtonPortSync only talks to
its Web UI and never touches its files or folder.

* Enable the Web UI once: *Tools -> Options -> Web UI -> Web User Interface (Remote control)*,
  and set a username and password. It is off by default.
* Use the same address and port in Setup (default `http://127.0.0.1:8080`).
* If qBittorrent is not running, the service simply waits and retries until it starts.
* Moving the portable app to another drive or folder changes nothing. Only the ProtonPortSync
  folder itself must stay where it was installed.

## Tests

```powershell
.\Test-Detection.ps1   # log parsing, NAT-PMP confirm, bogus-port rejection, status
.\Test-E2E-Mock.ps1    # full push against a mock qBittorrent WebAPI + idempotency
.\Test-RealClient.ps1  # sets listen_port=40000 on the real client, then restores it
.\Test-Updater.ps1     # self-updater against a fake GitHub (-Live also checks the real one)
.\Test-Tools.ps1       # status.json, OnPortChange hook, port check, health checks, support bundle
```

The CI workflow runs the updater and tools tests on Windows PowerShell 5.1.

Sample passing output:

```
PASS: port=43692 internal=43692 age=1s file=client-logs.txt
TCP=True UDP=True OK=True
PASS: 203.0.113.47
PASS: correctly rejected
...
PASS: qBittorrent port synced to 43692
PASS: second run was a no-op (idempotent)
```

## Uninstall

```powershell
.\Uninstall-ProtonPortSync.ps1
```

Removes the logon task, the hidden launcher (`ProtonPortSync.vbs`) and any running instance started from
this folder. The config folder is left in place; delete `%LOCALAPPDATA%\ProtonPortSync` to remove it too.

## Troubleshooting

| Symptom (log text) | Cause / fix |
|---|---|
| `ProtonVPN log directory not found.` | Re-run Setup and pass the Logs folder (`-LogDirectory`), or set `LogDirectory` in config.json. |
| `No ProtonVPN port announcement found - is the VPN connected?` | VPN not connected, or port forwarding disabled in the ProtonVPN app. |
| `Port N not confirmed by NAT-PMP (TCP=.. UDP=..); log entry is fresh. Proceeding.` | Warning only. The port is applied because the log entry is under 5 minutes old. If it keeps appearing, the VPN is reconnecting or your plan has no port forwarding. |
| `Port N could not be verified (TCP=.. UDP=..) and the log entry is stale. Skipping.` | Nothing is applied. The gateway did not confirm the port and the log entry is over 5 minutes old. Reconnect the VPN, and check Port Forwarding in the Proton app. |
| `qBittorrent rejected the username/password (401 Unauthorized).` | Wrong Web UI password. Re-run Setup; the service does not retry until `config.json` changes. |
| `qBittorrent has banned this IP after repeated failed logins.` | HTTP 403 ban. Restart qBittorrent (this clears the in-memory ban). |
| `qBittorrent denied the request (HTTP Forbidden, not a ban).` | Not a ban. The message ends with qBittorrent's own text; check the Web UI settings in qBittorrent. |
| Port keeps reverting | Untick `Use random port on each start` in `Tools > Options > Connection` (the status check's hint reads `Tools > Options > Connection: untick "Use random port on each start".`). |

### If you ever get banned

qBittorrent bans the client IP after 5 failed logins (`WebUI\MaxAuthenticationFailCount`)
for `WebUI\BanDuration` seconds (default 3600). The ban list is **in memory only**, so
restarting qBittorrent clears it immediately. The service detects a ban and backs off for
5 minutes instead of retrying.

## Notes

* ProtonVPN's log rotates; the tool reads `client-logs*.txt` and always takes the
  newest `Port pair` line, so rotation is handled transparently.
* A warning is logged if the WebUI URL is plain `http://` on a non-local address, because the
  password would be sent unencrypted.
* Only `listen_port` is modified. No other qBittorrent setting is touched.
* Tested against qBittorrent 5.2.3 / WebAPI v2 and ProtonVPN 3.x logs.

## Disclaimer

This is an independent, unofficial project. It is not affiliated with, endorsed by or
supported by Proton AG or the qBittorrent project. "ProtonVPN" and "qBittorrent" are
trademarks of their respective owners and are used here only to describe compatibility.

Port forwarding is a paid ProtonVPN feature. Use this tool only with an account you are
entitled to use.

## Credits

Prior art: [Quantum](https://github.com/UHAXM1/Quantum) demonstrated that the ProtonVPN
client log is a workable source for the forwarded port. This project was written
independently, adds direct NAT-PMP verification, and runs on stock Windows PowerShell
without the .NET runtime.

## License

MIT — see [LICENSE](LICENSE).
