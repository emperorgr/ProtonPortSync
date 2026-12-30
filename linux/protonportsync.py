#!/usr/bin/env python3
"""ProtonPortSync for Linux (beta).

Keeps qBittorrent's listening port - and, optionally, its network interface -
in sync with ProtonVPN port forwarding.

Pure Python 3 standard library (3.8+), no third-party packages.

Usage:
    python3 protonportsync.py setup        one-time configuration (+ optional auto-start)
    python3 protonportsync.py status       show VPN port, interface and qBittorrent state
    python3 protonportsync.py once         run a single sync cycle
    python3 protonportsync.py run          run in the foreground (what systemd runs)
    python3 protonportsync.py install      (re)install the systemd user service - use this to update
    python3 protonportsync.py uninstall    remove the service  (--purge also removes data)
    python3 protonportsync.py support-bundle   zip with checks, recent log and settings (secrets removed)
    python3 protonportsync.py version

How it works
    1. Ask the ProtonVPN gateway (NAT-PMP, 10.2.0.1:5351) for the forwarded port.
       This is the same request Proton documents for `natpmpc -a 1 0 udp 60 -g 10.2.0.1`.
       It also keeps the 60 s lease alive.
    2. Find the tunnel interface (proton0, wg0, tun0 ...) that carries the VPN traffic,
       so qBittorrent can be bound to it even when the name changes between setups.
    3. Push listen_port (and current_network_interface) to qBittorrent's Web UI API.
"""

import argparse
import datetime
import getpass
import glob
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import http.client
import http.cookiejar
import ipaddress
import platform
import signal
import tempfile
import threading
import zipfile

try:
    import fcntl
except ImportError:  # pragma: no cover - not available on Windows
    fcntl = None

__version__ = '0.2.2-beta.1'
SYSFS_NET = '/sys/class/net'

SERVICE_NAME = 'protonportsync.service'
KEYRING_SERVICE = 'ProtonPortSync'

DEFAULTS = {
    'webui_url': 'http://127.0.0.1:8080',
    'username': 'admin',
    'nat_pmp_gateway': '10.2.0.1',
    'nat_pmp_port': 5351,
    'interval_seconds': 20,
    'manage_interface': True,
    'last_applied_port': 0,
    'status_file': True,
    'on_port_change': '',
    'port_check': False,
    'port_check_url': 'https://portcheck.transmissionbt.com/{port}',
    'port_check_minutes': 30,
}

NATPMP_TIMEOUT = 2.0      # seconds per attempt (tests lower this)
NATPMP_TRIES = 2
NATPMP_LIFETIME = 60
HTTP_TIMEOUT = 8
BAN_BACKOFF_SECONDS = 300
HEARTBEAT_SECONDS = 30 * 60
STATUS_WRITE_SECONDS = 300
HOOK_TIMEOUT = 15
HOOK_JOIN_SECONDS = 2            # a sync cycle waits this long for a quick hook before moving on
RESTART_SECONDS = 30             # systemd: pause before restarting after a failure
EXIT_BUSY = 75                   # EX_TEMPFAIL: another instance holds the lock; systemd restarts on non-zero exit
PASSWORD_RETRY_SECONDS = 60      # a failed password lookup (e.g. locked keyring) is not repeated sooner
APPLY_SETTLE_SECONDS = 0.4       # pause after setPreferences before reading the values back
MIN_INTERVAL_SECONDS = 5
MIN_BAN_WAIT_SECONDS = 30
PORT_CHECK_SETTLE_SECONDS = 120  # first check after a new port, and retry after one closed answer
PORT_CHECK_CLOSED_RECHECK_SECONDS = 300
PORT_CHECK_MIN_MINUTES = 5
PORT_CHECK_CLOSED_AFTER = 2      # closed answers in a row before we report the port as closed
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 1
BUNDLE_LOG_LINES = 1000
LOCAL_HOSTS = ('127.0.0.1', 'localhost', '::1')
REMOTE_HOST_TEXT = '(remote-host)'

PLATFORM_LABEL = 'Linux'
QBT_OPTIONS = 'Tools > Options'
TUNNEL_EXAMPLE = 'proton0, wg0, tun0 ...'
IFACE_LOOKUP_CMD = 'ip -o route get 10.2.0.1'
EXTRA_LOG_NAMES = ()

OP_ADDRESS, OP_UDP, OP_TCP = 0, 1, 2   # RFC 6886

log = logging.getLogger('pps')
OK_LEVEL = 25
logging.addLevelName(OK_LEVEL, 'OK')
logging.addLevelName(logging.WARNING, 'WARN')


# --------------------------------------------------------------------------- paths

def _xdg(env, fallback):
    value = os.environ.get(env)
    return value if value and os.path.isabs(value) else os.path.expanduser(fallback)


def config_dir():
    """config.json (and the password file, if used) live here."""
    if os.environ.get('PROTONPORTSYNC_HOME'):
        return os.environ['PROTONPORTSYNC_HOME']
    return os.path.join(_xdg('XDG_CONFIG_HOME', '~/.config'), 'protonportsync')


def support_dir():
    """The private copy of the script and the single-instance lock."""
    if os.environ.get('PROTONPORTSYNC_HOME'):
        return os.environ['PROTONPORTSYNC_HOME']
    return os.path.join(_xdg('XDG_DATA_HOME', '~/.local/share'), 'protonportsync')


def log_dir():
    if os.environ.get('PROTONPORTSYNC_LOGDIR'):
        return os.environ['PROTONPORTSYNC_LOGDIR']
    if os.environ.get('PROTONPORTSYNC_HOME'):
        return os.path.join(os.environ['PROTONPORTSYNC_HOME'], 'logs')
    return os.path.join(_xdg('XDG_STATE_HOME', '~/.local/state'), 'protonportsync')


def default_config_path():
    return os.path.join(config_dir(), 'config.json')


def password_file():
    return os.path.join(config_dir(), 'password')


def unit_path():
    return os.path.join(_xdg('XDG_CONFIG_HOME', '~/.config'), 'systemd', 'user', SERVICE_NAME)


# --------------------------------------------------------------------------- config

class ConfigError(Exception):
    pass


def load_config(path):
    if not os.path.exists(path):
        raise ConfigError('Config not found: %s. Run "python3 protonportsync.py setup" first.' % path)
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ConfigError('Cannot read %s: %s' % (path, exc))
    if not isinstance(raw, dict):
        raise ConfigError('Cannot read %s: the file must contain a JSON object' % path)
    cfg = dict(DEFAULTS)
    cfg.update(raw)
    return cfg


def _atomic_write(path, text, mode=0o600):
    """Write text to path via a uniquely named temp file in the same folder: fsync, then rename.
    The file is private (mode 600) from the moment it is created."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=os.path.basename(path) + '.', suffix='.tmp')
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_config(path, cfg):
    _atomic_write(path, json.dumps(cfg, indent=2, sort_keys=True) + '\n')


def save_last_applied_port(path, port):
    """Change only last_applied_port. The file is re-read first so edits made since startup survive."""
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ConfigError('Cannot read %s: %s' % (path, exc))
    if not isinstance(raw, dict):
        raise ConfigError('Cannot read %s: the file must contain a JSON object' % path)
    raw['last_applied_port'] = port
    _atomic_write(path, json.dumps(raw, indent=2, sort_keys=True) + '\n')


# --------------------------------------------------------------------------- helpers

def run_command(args, timeout=10, input_text=None):
    """Run a command and return (returncode, stdout). Never raises."""
    try:
        proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              input=input_text, timeout=timeout, encoding='utf-8', errors='replace')
        return proc.returncode, proc.stdout
    except FileNotFoundError:
        return 127, ''
    except (subprocess.TimeoutExpired, OSError):
        return 1, ''


def is_linux():
    return sys.platform.startswith('linux')




# --------------------------------------------------------------------------- password

def _secret_tool(*args, **kw):
    return run_command(['secret-tool'] + list(args), **kw)


def get_password(cfg):
    """Order: environment variable, password file, desktop keyring (libsecret)."""
    env = os.environ.get('PROTONPORTSYNC_PASSWORD')
    if env:
        return env
    path = password_file()
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                value = fh.read().rstrip('\r\n')
            if value:
                return value
        except OSError as exc:
            raise ConfigError('Cannot read %s: %s' % (path, exc))
    rc, out = _secret_tool('lookup', 'service', KEYRING_SERVICE, 'account', cfg['username'])
    if rc == 0 and out:
        return out.rstrip('\n')
    raise ConfigError('Password not found (no password file and nothing in the keyring). '
                      'Run "python3 protonportsync.py setup" again.')


def keyring_available():
    return shutil.which('secret-tool') is not None


def store_password_keyring(username, password):
    """Store in the desktop keyring. The password goes through stdin, never through argv."""
    rc, _ = _secret_tool('store', '--label=ProtonPortSync qBittorrent password',
                         'service', KEYRING_SERVICE, 'account', username, input_text=password)
    if rc != 0:
        return False
    rc, out = _secret_tool('lookup', 'service', KEYRING_SERVICE, 'account', username)
    return rc == 0 and out.rstrip('\n') == password


def store_password_file(password):
    """Plain file readable only by the current user (mode 600)."""
    _atomic_write(password_file(), password + '\n')


def delete_password(username):
    if keyring_available():
        _secret_tool('clear', 'service', KEYRING_SERVICE, 'account', username)
    try:
        os.remove(password_file())
    except OSError:
        pass


# --------------------------------------------------------------------------- NAT-PMP

class NatPmpError(Exception):
    pass


def build_request(opcode, internal_port=0, suggested_port=0, lifetime=0):
    if opcode == OP_ADDRESS:
        return struct.pack('!BB', 0, 0)
    return struct.pack('!BBHHHI', 0, opcode, 0, internal_port, suggested_port, lifetime)


def parse_response(data, opcode, internal_port=None):
    """Return the external IP (opcode 0) or (internal, external, lifetime).
    None if the packet is too short or is not the reply to this opcode.
    Raises NatPmpError for refusals and for replies that cannot be applied."""
    if len(data) < 8:
        return None
    version, op, result = struct.unpack('!BBH', data[:4])
    if version != 0:
        raise NatPmpError('unsupported NAT-PMP version %d' % version)
    if op != opcode + 128:
        return None
    if result != 0:
        raise NatPmpError('gateway refused (result %d)' % result)
    if opcode == OP_ADDRESS:
        if len(data) < 12:
            return None
        return socket.inet_ntoa(data[8:12])
    if len(data) < 16:
        return None
    internal, external, lifetime = struct.unpack('!HHI', data[8:16])
    if internal_port is not None and internal != internal_port:
        raise NatPmpError('reply is for internal port %d, not %d' % (internal, internal_port))
    if external == 0:
        raise NatPmpError('gateway returned port 0')
    if lifetime == 0:
        raise NatPmpError('gateway returned a zero lifetime (mapping removed)')
    return internal, external, lifetime


def natpmp_exchange(gateway, port, opcode, internal_port=0, suggested_port=0, lifetime=0):
    """Send one request. Returns the parsed reply, or None when the gateway does not answer at all.
    Raises NatPmpError when it answers with a refusal or with a reply that does not match the request."""
    packet = build_request(opcode, internal_port, suggested_port, lifetime)
    expect_port = internal_port if opcode != OP_ADDRESS else None
    for _ in range(NATPMP_TRIES):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(NATPMP_TIMEOUT)
            sock.connect((gateway, port))     # connect() makes the kernel drop other senders
            sock.send(packet)
            data = sock.recv(64)
        except socket.timeout:
            continue
        except OSError:
            return None                        # network unreachable / refused: no gateway answer
        finally:
            sock.close()
        reply = parse_response(data, opcode, expect_port)
        if reply is None:
            raise NatPmpError('malformed reply from the gateway')
        return reply
    return None


def discover_port(cfg):
    """Ask the gateway for the forwarded port on UDP and TCP.
    Returns (port, 'ok') when both agree, (None, 'vpn_down') when the gateway does not answer at all,
    and (None, 'port_unverified') when it answers but no usable, matching port is confirmed."""
    gw, gp = cfg['nat_pmp_gateway'], int(cfg['nat_pmp_port'])
    try:
        udp = natpmp_exchange(gw, gp, OP_UDP, internal_port=1, suggested_port=0, lifetime=NATPMP_LIFETIME)
    except NatPmpError as exc:
        log.warning('ProtonVPN gateway %s: %s for UDP; not applying.', gw, exc)
        return None, 'port_unverified'
    if udp is None:
        log.warning('No answer from the ProtonVPN gateway %s - is the VPN connected with port forwarding on?', gw)
        return None, 'vpn_down'
    try:
        tcp = natpmp_exchange(gw, gp, OP_TCP, internal_port=1, suggested_port=0, lifetime=NATPMP_LIFETIME)
    except NatPmpError as exc:
        log.warning('ProtonVPN gateway %s: %s for TCP; not applying.', gw, exc)
        return None, 'port_unverified'
    if tcp is None:
        log.warning('Gateway answered for UDP (port %d) but not for TCP; not applying.', udp[1])
        return None, 'port_unverified'
    if udp[1] != tcp[1]:
        log.warning('Gateway returned different ports for UDP (%d) and TCP (%d); not applying.', udp[1], tcp[1])
        return None, 'port_unverified'
    return udp[1], 'ok'


def get_public_ip(cfg):
    try:
        ip = natpmp_exchange(cfg['nat_pmp_gateway'], int(cfg['nat_pmp_port']), OP_ADDRESS)
    except NatPmpError:
        return None
    return ip if isinstance(ip, str) else None


# --------------------------------------------------------------------------- VPN interface

_ROUTE_DEV = re.compile(r'\bdev\s+(\S+)')
_ADDR_LINE = re.compile(r'^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)')


def parse_route_dev(text):
    """`ip -o route get 10.2.0.1` -> '10.2.0.1 dev proton0 src 10.2.0.2 uid 1000' -> 'proton0'."""
    match = _ROUTE_DEV.search(text or '')
    return match.group(1) if match else None


def parse_ip_addr_vpns(text, prefix, sysfs=None):
    """Every tunnel interface that has an IPv4 address starting with prefix."""
    found = []
    for line in (text or '').splitlines():
        match = _ADDR_LINE.match(line)
        if match and match.group(2).startswith(prefix) and is_tunnel_interface(match.group(1), sysfs):
            if match.group(1) not in found:
                found.append(match.group(1))
    return found


def parse_ip_addr_vpn(text, prefix, sysfs=None):
    """First tunnel interface that has an IPv4 address starting with prefix, or None."""
    found = parse_ip_addr_vpns(text, prefix, sysfs)
    return found[0] if found else None


def _read(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            return fh.read()
    except OSError:
        return ''


def is_tunnel_interface(name, sysfs=None):
    """True for tun/tap, WireGuard and other point-to-point tunnels; False for eth0, wlan0 ...
    This is what stops us from ever binding qBittorrent to the normal network card when the
    VPN is down (the route to the gateway then goes out through eth0)."""
    base = os.path.join(sysfs or SYSFS_NET, name)
    if not name or '/' in name or not os.path.isdir(base):
        return False
    if os.path.exists(os.path.join(base, 'tun_flags')):          # tun/tap (OpenVPN)
        return True
    if 'DEVTYPE=wireguard' in _read(os.path.join(base, 'uevent')):
        return True
    return _read(os.path.join(base, 'type')).strip() == '65534'  # ARPHRD_NONE: raw IP tunnels


def detect_vpn_interface(gateway, runner=None, sysfs=None):
    """Name of the tunnel interface that carries traffic to the VPN gateway, or None."""
    runner = runner or run_command
    rc, out = runner(['ip', '-o', 'route', 'get', gateway])
    if rc == 0:
        dev = parse_route_dev(out)
        return dev if dev and is_tunnel_interface(dev, sysfs) else None
    # `ip route get` failed: only trust a tunnel holding a gateway-prefix address if it is the only one
    rc, out = runner(['ip', '-o', '-4', 'addr', 'show'])
    if rc == 0:
        found = parse_ip_addr_vpns(out, '.'.join(gateway.split('.')[:2]) + '.', sysfs)
        return found[0] if len(found) == 1 else None
    return None


# --------------------------------------------------------------------------- qBittorrent

class QbtError(Exception):
    pass


class QbtAuthError(QbtError):
    pass


class QbtBanned(QbtError):
    pass


class QbtUnreachable(QbtError):
    pass


class QbtSessionExpired(QbtError):
    pass


class Qbt:
    """Minimal qBittorrent WebAPI v2 client.

    No Origin/Referer header is sent: qBittorrent's CSRF check explicitly allows
    API clients that send neither.
    """

    def __init__(self, base_url, username, password):
        self.base = base_url.rstrip('/')
        self.username = username
        self.password = password
        self.jar = http.cookiejar.CookieJar()
        # No proxy: the WebUI is local or on the LAN, and an HTTP(S)_PROXY variable must not divert it.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                  urllib.request.HTTPCookieProcessor(self.jar))

    def _call(self, path, data=None, login=False):
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode('utf-8')
        request = urllib.request.Request(self.base + path, data=body)
        try:
            with self.opener.open(request, timeout=HTTP_TIMEOUT) as resp:
                return resp.status, resp.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as exc:
            text = ''
            try:
                text = exc.read().decode('utf-8', 'replace')
            except Exception:
                pass
            if login:
                if exc.code == 401:
                    raise QbtAuthError('qBittorrent rejected the username/password (401 Unauthorized).')
                if exc.code == 403:
                    if 'banned' in text.lower():
                        raise QbtBanned('qBittorrent has banned this IP after repeated failed logins. '
                                        'Restart qBittorrent (clears the in-memory ban) or wait for it to expire.')
                    raise QbtError('qBittorrent refused the login (403). %s' % text.strip())
            if exc.code in (401, 403):
                raise QbtSessionExpired('session expired (HTTP %d)' % exc.code)
            raise QbtError('qBittorrent returned HTTP %d for %s' % (exc.code, path))
        except (urllib.error.URLError, socket.timeout, ConnectionError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, 'reason', exc)
            raise QbtUnreachable('qBittorrent WebAPI unreachable: %s' % reason)

    def login(self):
        _status, text = self._call('/api/v2/auth/login',
                                   {'username': self.username, 'password': self.password}, login=True)
        text = text.strip()
        if text == 'Fails.':
            raise QbtAuthError('qBittorrent rejected the username/password.')
        if text and not text.startswith('Ok.'):
            raise QbtError("Unexpected login response from qBittorrent: '%s'" % text)
        # Definitive check: an authenticated endpoint must answer with this session.
        try:
            self._call('/api/v2/app/version')
        except QbtSessionExpired:
            raise QbtError('Login did not establish an authenticated session.')

    def preferences(self):
        _status, text = self._call('/api/v2/app/preferences')
        try:
            return json.loads(text)
        except ValueError:
            raise QbtError('qBittorrent returned unreadable preferences.')

    def set_preferences(self, changes):
        self._call('/api/v2/app/setPreferences', {'json': json.dumps(changes, separators=(',', ':'))})


# --------------------------------------------------------------------------- sync

class State:
    def __init__(self):
        self.qbt = None
        self.qbt_key = None
        self.last_port = None
        self.auth_failed_stamp = None
        self.auth_failed_hash = None      # short SHA-256 of the password qBittorrent rejected
        self.auth_recheck_at = 0.0
        self.password_failed_until = 0.0  # a failed keyring/file lookup is not repeated before this time
        self.password_error = ''
        self.ban_until = 0.0
        self.http_warned = False
        self.iface_missing_logged = False
        self.warned = set()
        self.cycle = None
        self.last_port_change = None
        self.port_reachable = None
        self.port_checked_utc = None
        self.port_checked_port = None
        self.next_port_check = None
        self.port_closed_count = 0
        self.status_signature = None
        self.status_written_at = 0.0

    def warn_once(self, key, message):
        """Log a warning once per condition; re-arm it when the condition clears."""
        if key not in self.warned:
            self.warned.add(key)
            log.warning('%s', message)


def _config_stamp(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _auth_stamp(config_path):
    """Changes when the config or the password file is replaced; a rejected login is retried only then."""
    return (_config_stamp(config_path), _config_stamp(password_file()))


def _hash_password(password):
    """Short SHA-256 used to tell whether the password is still the one qBittorrent rejected."""
    return hashlib.sha256(password.encode('utf-8')).hexdigest()[:16]


def _resolve_password(cfg, state):
    """get_password, except that a failed lookup is remembered for PASSWORD_RETRY_SECONDS."""
    now = time.time()
    if state.password_failed_until > now:
        raise ConfigError(state.password_error)
    try:
        password = get_password(cfg)
    except ConfigError as exc:
        state.password_failed_until = now + PASSWORD_RETRY_SECONDS
        state.password_error = str(exc)
        raise
    state.password_failed_until = 0.0
    return password


def _connect(cfg, state, force=False):
    """Reuse the qBittorrent session unless forced, missing, or its URL or username changed.
    The password is resolved only when a login is really needed."""
    key = (cfg['webui_url'], cfg['username'])
    if not force and state.qbt is not None and state.qbt_key == key:
        return state.qbt
    password = _resolve_password(cfg, state)
    client = Qbt(cfg['webui_url'], cfg['username'], password)
    try:
        client.login()
    except QbtAuthError:
        state.auth_failed_hash = _hash_password(password)
        raise
    state.qbt = client
    state.qbt_key = key
    return client


def _still_rejected(cfg, state):
    """True while the password qBittorrent rejected is the one in use. Rechecked at most every
    PASSWORD_RETRY_SECONDS so the keyring is not read on every cycle. Unresolvable counts as unchanged."""
    now = time.time()
    if now < state.auth_recheck_at:
        return True
    state.auth_recheck_at = now + PASSWORD_RETRY_SECONDS
    try:
        password = _resolve_password(cfg, state)
    except ConfigError:
        return True
    return _hash_password(password) == state.auth_failed_hash


def _rejection_record(config_path):
    """The password hash that status.json records as rejected, when that record is still current:
    status.json says auth_failed and neither the config nor the password file is newer than it.
    Otherwise None. Reads no password."""
    path = status_path(config_path)
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    stamp = _config_stamp(path)
    if not isinstance(data, dict) or data.get('state') != 'auth_failed' or stamp is None:
        return None
    changed = [t for t in (_config_stamp(config_path), _config_stamp(password_file())) if t is not None]
    if not all(t <= stamp for t in changed):
        return None
    value = data.get('rejectedPasswordHash')
    return value if isinstance(value, str) and value else None


def _persisted_rejection(cfg, config_path):
    """The rejected-password hash from status.json when the password in use now is that same password,
    else None. The password is read only when status.json records a rejection."""
    stored = _rejection_record(config_path)
    if stored is None:
        return None
    try:
        return stored if _hash_password(get_password(cfg)) == stored else None
    except ConfigError:
        return None


def sync_cycle(cfg, state, config_path):
    """One detection + push cycle. Returns True when the forwarded port was applied and qBittorrent
    accepted every requested change. Check state.cycle['in_sync'] for the exact status."""
    state.cycle = new_cycle()
    port, outcome = discover_port(cfg)
    if port is None:
        if outcome == 'vpn_down':
            state.cycle['state'] = 'vpn_down'
        else:
            state.cycle.update(state='port_unverified', vpn_connected=True,
                               error='The VPN gateway answered but did not confirm a forwarded port.')
        return False
    state.cycle['vpn_connected'] = True
    state.cycle['forwarded_port'] = port
    if state.last_port != port:
        state.last_port = port
        log.info('Detected ProtonVPN forwarded port %d (VPN IP %s)', port, get_public_ip(cfg) or 'unknown')

    iface = None
    if cfg['manage_interface']:
        iface = detect_vpn_interface(cfg['nat_pmp_gateway'])
        if iface is None and not state.iface_missing_logged:
            state.iface_missing_logged = True
            log.warning('Could not find the VPN tunnel interface (proton0, wg0, tun0 ...); leaving the qBittorrent '
                        'network interface setting unchanged.')
        elif iface is not None:
            state.iface_missing_logged = False

    # After a rejected password do NOT keep retrying: five bad logins get this IP banned.
    if state.auth_failed_stamp is not None:
        if _auth_stamp(config_path) == state.auth_failed_stamp and _still_rejected(cfg, state):
            state.cycle.update(state='auth_failed', error='qBittorrent rejected the username or password.')
            return False
        state.auth_failed_stamp = None
        state.auth_failed_hash = None
        log.info('Configuration or password changed; retrying qBittorrent login.')

    parsed = urllib.parse.urlparse(cfg['webui_url'])
    if (not state.http_warned and parsed.scheme == 'http'
            and parsed.hostname not in ('127.0.0.1', 'localhost', '::1')):
        state.http_warned = True
        log.warning('WebUI URL is plain HTTP on a non-local address: the password is sent unencrypted.')

    try:
        client = _connect(cfg, state)
        try:
            prefs = client.preferences()
        except (QbtSessionExpired, QbtUnreachable):
            state.qbt = None                      # expired session or qBittorrent restarted
            client = _connect(cfg, state, force=True)
            prefs = client.preferences()

        state.cycle['qbittorrent_port'] = int(prefs.get('listen_port', 0))
        if prefs.get('random_port'):
            state.warn_once('random_port', 'qBittorrent has "random_port" enabled - it will override this sync. Disable it.')
        else:
            state.warned.discard('random_port')
        if prefs.get('upnp'):
            state.warn_once('upnp', 'qBittorrent has "Use UPnP / NAT-PMP port forwarding" enabled - '
                                    'Proton recommends disabling it.')
        else:
            state.warned.discard('upnp')

        changes = {}
        if int(prefs.get('listen_port', 0)) != port:
            changes['listen_port'] = port
        current_iface = prefs.get('current_network_interface', '')
        if iface and current_iface != iface:
            changes['current_network_interface'] = iface
            if prefs.get('current_interface_address'):
                changes['current_interface_address'] = ''     # a stale bound address would break the bind

        if not changes:
            where = ' via %s' % iface if iface else ''
            log.log(OK_LEVEL, 'qBittorrent already listens on %d%s; nothing to do.', port, where)
        else:
            wants_port = 'listen_port' in changes
            wants_iface = 'current_network_interface' in changes
            old_port = int(prefs.get('listen_port', 0))
            client.set_preferences(changes)
            time.sleep(APPLY_SETTLE_SECONDS)
            try:
                after = client.preferences()
            except QbtError:
                if wants_port:                        # the write was accepted; only the read-back failed
                    _record_port_change(cfg, state, config_path, old_port, port)
                raise
            # Recorded before the interface check, so a rejected interface does not hide the port change.
            if wants_port and int(after.get('listen_port', 0)) == port:
                _record_port_change(cfg, state, config_path, old_port, port)
            if wants_port and int(after.get('listen_port', 0)) != port:
                log.error('qBittorrent did not accept the new port (still %s).', after.get('listen_port'))
                state.cycle.update(state='error', qbittorrent_port=int(after.get('listen_port', 0)),
                                   error='qBittorrent did not accept the new port.')
                return False
            iface_rejected = wants_iface and after.get('current_network_interface') != iface
            parts = []
            if wants_port:
                parts.append('listen_port %s -> %d' % (prefs.get('listen_port'), port))
            if wants_iface:
                parts.append('network interface "%s" -> "%s"' % (current_iface, iface))
            state.cycle['qbittorrent_port'] = int(after.get('listen_port', 0))
            if iface_rejected:
                log.error('qBittorrent did not accept network interface "%s" (still "%s").',
                          iface, after.get('current_network_interface'))
                state.cycle.update(state='error', in_sync=False,
                                   error='qBittorrent did not accept the network interface')
                return False
            log.log(OK_LEVEL, 'Updated qBittorrent: %s', ', '.join(parts))

        if cfg['manage_interface'] and iface is None:
            # The port is applied, but without the tunnel binding this is not a full sync.
            state.cycle.update(state='iface_missing', in_sync=False,
                               error='Could not find the VPN tunnel interface (proton0, wg0, tun0 ...).')
        else:
            state.cycle.update(state='in_sync', in_sync=True)
        if cfg.get('last_applied_port') != port:
            cfg['last_applied_port'] = port
            try:
                save_last_applied_port(config_path, port)
            except (OSError, ConfigError):
                pass
        return True

    except QbtBanned as exc:
        state.cycle.update(state='qbt_banned', error=str(exc))
        state.ban_until = time.time() + BAN_BACKOFF_SECONDS
        log.error('%s', exc)
    except QbtAuthError as exc:
        state.cycle.update(state='auth_failed', error=str(exc))
        state.auth_failed_stamp = _auth_stamp(config_path)
        state.qbt = None
        log.error('%s Not retrying until the configuration changes - run "setup" again.', exc)
    except QbtUnreachable as exc:
        state.cycle.update(state='qbt_unreachable', error=str(exc))
        state.qbt = None
        log.warning('%s', exc)
    except ConfigError as exc:
        state.cycle.update(state='error', error=str(exc))
        log.error('%s', exc)
    except QbtError as exc:
        state.cycle.update(state='error', error=str(exc))
        state.qbt = None
        log.error('qBittorrent sync failed: %s', exc)
    return False


# --------------------------------------------------------------------------- status file, hook, checks, bundle

def status_path(config_path):
    return os.path.join(os.path.dirname(os.path.abspath(config_path)), 'status.json')


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def new_cycle():
    return {'state': 'starting', 'in_sync': False, 'vpn_connected': False,
            'forwarded_port': None, 'qbittorrent_port': None, 'error': None}


def write_status(cfg, state, path, force=False, now=None):
    """Write status.json. Only rewritten when something besides the timestamp changed,
    or every STATUS_WRITE_SECONDS, to avoid needless disk writes."""
    if not cfg.get('status_file', True) or not state.cycle:
        return
    cyc = state.cycle
    data = {
        'version': __version__,
        'state': cyc['state'],
        'inSync': bool(cyc['in_sync']),
        'vpnConnected': bool(cyc['vpn_connected']),
        'forwardedPort': cyc['forwarded_port'],
        'qbittorrentPort': cyc['qbittorrent_port'],
        'lastPortChangeUtc': state.last_port_change,
        'lastError': cyc['error'],
        'portReachable': state.port_reachable,
        'portCheckedUtc': state.port_checked_utc,
    }
    if cyc['state'] == 'auth_failed' and state.auth_failed_hash:
        data['rejectedPasswordHash'] = state.auth_failed_hash     # a hash, never the password itself
    signature = json.dumps(data, sort_keys=True)
    now = time.time() if now is None else now
    if (not force and signature == state.status_signature
            and now - state.status_written_at < STATUS_WRITE_SECONDS):
        return
    data['updatedUtc'] = _iso(now)
    try:
        _atomic_write(path, json.dumps(data, indent=2) + '\n')
        state.status_signature = signature
        state.status_written_at = now
    except OSError:
        pass


def _kill_group(proc):
    """Stop a hook and anything it started (it runs in its own process group)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def run_hook(cfg, old_port, new_port):
    """Run the program named in on_port_change after qBittorrent accepted a new port.
    The details arrive in environment variables: PPS_EVENT, PPS_NEW_PORT, PPS_OLD_PORT, PPS_VERSION.
    The password is never handed to the hook. Waits at most HOOK_TIMEOUT seconds."""
    raw = str(cfg.get('on_port_change') or '').strip().strip('"')
    if not raw:
        return
    if not os.path.isabs(raw) or not os.path.isfile(raw):
        log.warning('on_port_change: file not found: %s (give the full path to a script or program).', raw)
        return
    if raw.endswith('.py'):
        argv = [sys.executable or 'python3', raw]
    elif os.access(raw, os.X_OK):
        argv = [raw]
    else:
        log.warning('on_port_change: %s is not executable (run chmod +x on it, or use a .py file).', raw)
        return
    env = {k: v for k, v in os.environ.items() if k != 'PROTONPORTSYNC_PASSWORD'}
    env.update(PPS_EVENT='port_changed', PPS_NEW_PORT=str(new_port),
               PPS_OLD_PORT=str(old_port), PPS_VERSION=__version__)
    try:
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        log.warning('on_port_change: could not run %s - %s', raw, exc)
        return
    try:
        code = proc.wait(timeout=HOOK_TIMEOUT)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        log.warning('on_port_change: %s did not finish within %d seconds and was stopped.', raw, HOOK_TIMEOUT)
        return
    if code != 0:
        log.warning('on_port_change: %s exited with code %d.', raw, code)
    else:
        log.info('on_port_change: ran %s.', raw)


def _start_hook(cfg, old_port, new_port):
    """Run the hook in a daemon thread so a stuck hook cannot hold up the sync loop. Wait briefly
    so that a quick hook has finished before the cycle reports back."""
    worker = threading.Thread(target=run_hook, args=(cfg, old_port, new_port), daemon=True)
    worker.start()
    worker.join(HOOK_JOIN_SECONDS)


def _record_port_change(cfg, state, config_path, old_port, port):
    """qBittorrent accepted a new listen_port: note the time, run the hook and persist last_applied_port."""
    state.last_port_change = _iso(time.time())
    _start_hook(cfg, old_port, port)
    cfg['last_applied_port'] = port
    try:
        save_last_applied_port(config_path, port)
    except (OSError, ConfigError):
        pass


def fetch_text(url, timeout=10):
    """Small GET returning text, or None on any failure (tests replace this)."""
    try:
        request = urllib.request.Request(url, headers={'User-Agent': 'ProtonPortSync/%s' % __version__})
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.read(200).decode('ascii', 'replace')
    except Exception:
        return None


def check_port_reachable(cfg, port):
    """True = open, False = closed, None = unknown (service unavailable or odd answer)."""
    template = str(cfg.get('port_check_url') or DEFAULTS['port_check_url'])
    text = fetch_text(template.replace('{port}', str(int(port))))
    if text is None:
        return None
    text = text.strip()
    return True if text == '1' else False if text == '0' else None


def port_check_minutes(cfg):
    """The configured interval between internet port checks (at least PORT_CHECK_MIN_MINUTES)."""
    try:
        return max(PORT_CHECK_MIN_MINUTES, int(cfg.get('port_check_minutes') or DEFAULTS['port_check_minutes']))
    except (TypeError, ValueError):
        return DEFAULTS['port_check_minutes']


def port_check_if_due(cfg, state, now=None):
    """Optional internet check of the forwarded port. Warns only, never changes anything.
    Starts 2 minutes after a new port; "closed" is reported after two closed answers in a row;
    an unreachable check service is never reported as closed. Out of sync: the result is forgotten."""
    if not cfg.get('port_check'):
        return
    cyc = state.cycle
    if not cyc or not cyc['in_sync'] or not cyc['forwarded_port']:
        state.port_closed_count = 0
        state.port_reachable = None
        state.port_checked_port = None
        state.port_checked_utc = None
        return
    now = time.time() if now is None else now
    port = int(cyc['forwarded_port'])
    if state.port_checked_port != port:
        state.port_checked_port = port
        state.port_reachable = None
        state.port_closed_count = 0
        state.next_port_check = now + PORT_CHECK_SETTLE_SECONDS
    if state.next_port_check is None:
        state.next_port_check = now + PORT_CHECK_SETTLE_SECONDS
    if now < state.next_port_check:
        return
    state.next_port_check = now + port_check_minutes(cfg) * 60
    result = check_port_reachable(cfg, port)
    state.port_checked_utc = _iso(now)
    if result is True:
        state.port_closed_count = 0
        state.port_reachable = True
        log.log(OK_LEVEL, 'Port %d is reachable from the internet.', port)
    elif result is False:
        state.port_closed_count += 1
        if state.port_closed_count >= PORT_CHECK_CLOSED_AFTER:
            state.port_reachable = False
            log.warning('Port %d looks CLOSED from the internet. Check that qBittorrent is running and not '
                        'blocked by a firewall, and that you are on a P2P server with port forwarding on.', port)
            state.next_port_check = now + PORT_CHECK_CLOSED_RECHECK_SECONDS   # recover the status quickly
        else:
            state.next_port_check = now + PORT_CHECK_SETTLE_SECONDS
    else:
        log.info('Port check service gave no usable answer; will try again later.')


def _map_or_none(gw, gp, opcode):
    """One port-mapping request; None when the gateway does not answer or refuses."""
    try:
        return natpmp_exchange(gw, gp, opcode, 1, 0, NATPMP_LIFETIME)
    except NatPmpError:
        return None


def gather_snapshot(cfg, config_path=None):
    """Everything `status` and `support-bundle` report on (talks to the VPN gateway and qBittorrent).
    With config_path, a login that status.json already records as rejected is not repeated."""
    gw, gp = cfg['nat_pmp_gateway'], int(cfg['nat_pmp_port'])
    snap = {'version': __version__, 'webui_url': cfg['webui_url'], 'vpn_ip': get_public_ip(cfg),
            'udp': None, 'tcp': None, 'port': None, 'vpn_iface': None,
            'manage_interface': bool(cfg.get('manage_interface')),
            'qbt_ok': False, 'qbt_error': '', 'qbt_error_kind': '', 'qbt_port': None, 'qbt_iface': '',
            'random_port': False, 'upnp': False, 'in_sync': False, 'port_reachable': None}
    if snap['vpn_ip']:
        udp = _map_or_none(gw, gp, OP_UDP)
        tcp = _map_or_none(gw, gp, OP_TCP)
        snap['udp'] = udp[1] if udp else None
        snap['tcp'] = tcp[1] if tcp else None
        if udp and tcp and udp[1] == tcp[1]:
            snap['port'] = udp[1]
    snap['vpn_iface'] = detect_vpn_interface(gw)
    try:
        if config_path and _persisted_rejection(cfg, config_path):
            raise QbtAuthError('qBittorrent rejected the username or password at the last sync. '
                               'Run "setup" again.')
        client = Qbt(cfg['webui_url'], cfg['username'], get_password(cfg))
        client.login()
        prefs = client.preferences()
        snap['qbt_ok'] = True
        snap['qbt_port'] = int(prefs.get('listen_port', 0))
        snap['qbt_iface'] = prefs.get('current_network_interface', '') or ''
        snap['random_port'] = bool(prefs.get('random_port'))
        snap['upnp'] = bool(prefs.get('upnp'))
        port_ok = snap['port'] is not None and snap['qbt_port'] == snap['port']
        iface_ok = (not snap['manage_interface']) or (snap['vpn_iface'] is not None
                                                       and snap['qbt_iface'] == snap['vpn_iface'])
        snap['in_sync'] = bool(port_ok and iface_ok)
    except QbtAuthError as exc:
        snap['qbt_error'], snap['qbt_error_kind'] = str(exc), 'auth'
    except QbtBanned as exc:
        snap['qbt_error'], snap['qbt_error_kind'] = str(exc), 'banned'
    except QbtUnreachable as exc:
        snap['qbt_error'], snap['qbt_error_kind'] = str(exc), 'unreachable'
    except (QbtError, ConfigError) as exc:
        snap['qbt_error'], snap['qbt_error_kind'] = str(exc), 'other'
    if cfg.get('port_check') and snap['port'] and snap['in_sync']:
        snap['port_reachable'] = check_port_reachable(cfg, snap['port'])
    return snap


def _item(level, message, hint=''):
    return {'level': level, 'message': message, 'hint': hint}


def health_checks(snap):
    """Plain-language findings with a fix hint each. Pure: reads the snapshot only."""
    items = []
    if not snap['vpn_ip']:
        items.append(_item('ERROR', 'ProtonVPN does not appear to be connected.',
                           'Connect Proton VPN to a P2P server.'))
    elif snap['udp'] is None and snap['tcp'] is None:
        items.append(_item('WARN', 'The VPN gateway answers, but gave no forwarded port.',
                           'Turn on Port Forwarding in the Proton VPN app (or use a config with NAT-PMP enabled) '
                           'and reconnect to a P2P-capable server.'))
    elif snap['port'] is None:
        items.append(_item('WARN', 'The gateway returned different or missing ports (UDP=%s, TCP=%s).'
                           % (snap['udp'], snap['tcp']), 'Reconnect the VPN to get a fresh port.'))

    if not snap['qbt_ok']:
        kind, msg = snap['qbt_error_kind'], snap['qbt_error']
        if kind == 'auth':
            items.append(_item('ERROR', 'qBittorrent rejected the username or password.',
                               'Run "python3 protonportsync.py setup" again and enter the Web UI password.'))
        elif kind == 'banned':
            items.append(_item('ERROR', 'qBittorrent has banned this computer after too many failed logins.',
                               'Restart qBittorrent (this clears the ban), then check the password with setup.'))
        elif kind == 'unreachable':
            items.append(_item('ERROR', 'Cannot reach qBittorrent at %s.' % snap['webui_url'],
                               'Start qBittorrent and turn on the Web UI (%s > Web UI).' % QBT_OPTIONS))
        else:
            items.append(_item('ERROR', 'qBittorrent check failed: %s' % msg,
                               'Run "python3 protonportsync.py once" and read the log.'))
    else:
        if snap['port'] is not None and snap['qbt_port'] == snap['port']:
            items.append(_item('OK', 'qBittorrent listens on the forwarded port (%d).' % snap['port']))
        elif snap['port'] is not None:
            items.append(_item('WARN', 'qBittorrent listens on %s but the VPN forwards %d.' % (snap['qbt_port'], snap['port']),
                               'The background service corrects this within a cycle. If it does not, check that '
                               'the service is running and read the log.'))
        if snap['random_port']:
            items.append(_item('WARN', 'qBittorrent has "random port" turned on, which overrides the synced port.',
                               '%s > Connection: turn off "Use random port on each start".' % QBT_OPTIONS))
        if snap['upnp']:
            items.append(_item('WARN', 'qBittorrent has UPnP / NAT-PMP port forwarding turned on.',
                               '%s > Connection: turn off "Use UPnP / NAT-PMP port forwarding from my router" '
                               '(Proton advises against it).' % QBT_OPTIONS))
        if snap['manage_interface']:
            if snap['vpn_iface'] is None:
                items.append(_item('WARN', 'Could not find the VPN tunnel interface (%s).' % TUNNEL_EXAMPLE,
                                   'Port sync still works. While connected, run "%s" and report the output.'
                                   % IFACE_LOOKUP_CMD))
            elif not snap['qbt_iface']:
                items.append(_item('WARN', 'qBittorrent is not bound to a network interface yet.',
                                   'The service sets it to "%s" on its next cycle.' % snap['vpn_iface']))
            elif snap['qbt_iface'] != snap['vpn_iface']:
                items.append(_item('WARN', 'qBittorrent is bound to "%s" but the VPN tunnel is "%s".'
                                   % (snap['qbt_iface'], snap['vpn_iface']),
                                   'The service switches it on its next cycle.'))
            else:
                items.append(_item('OK', 'qBittorrent is bound to the VPN tunnel "%s".' % snap['qbt_iface']))
        elif not snap['qbt_iface']:
            items.append(_item('WARN', 'qBittorrent is not bound to a network interface.',
                               '%s > Advanced > Network interface: pick the VPN tunnel. Otherwise, if the VPN drops, '
                               'torrents continue over your normal connection.' % QBT_OPTIONS))

    if snap['port_reachable'] is True:
        items.append(_item('OK', 'The port is reachable from the internet.'))
    elif snap['port_reachable'] is False:
        items.append(_item('WARN', 'The port looks closed from the internet.',
                           'Make sure qBittorrent is running and not blocked by a firewall, and that you are on a '
                           'P2P server with port forwarding on.'))

    if not [i for i in items if i['level'] in ('WARN', 'ERROR')]:
        items.append(_item('OK', 'Everything looks fine.'))
    return items


_IPV4 = re.compile(r'\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b')


def _mask_ip(match):
    try:
        ip = ipaddress.ip_address(match.group(0))
    except ValueError:
        return 'x.x.x.x'
    return match.group(0) if (ip.is_private or ip.is_loopback or ip.is_link_local) else 'x.x.x.x'


_IPV6 = re.compile(r'(?<![0-9A-Za-z_:])(?:[0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f:.]{0,45}(?![0-9A-Za-z_:])')
_USERINFO = re.compile(r'\b([A-Za-z][A-Za-z0-9+.\-]*://)[^\s/?#@]*@')


def _mask_ipv6(match):
    text = match.group(0)
    if not re.search(r'[0-9A-Fa-f]', text):
        return text                       # a bare '::' is ordinary punctuation, not an address
    try:
        ip = ipaddress.IPv6Address(text)
    except ValueError:
        return text
    return text if ip == ipaddress.IPv6Address('::1') else '(ipv6)'


def _is_local_host(host):
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_URL = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://)([^\s'\"<>]+)")     # the whole URL, path and query included
_URL_TRAILING = '.,;:)]'    # punctuation that ends a sentence or a bracket, not a URL


def _mask_url(match):
    """Keep scheme, port and (for a local host) the host; drop user name, password, path, query and
    fragment, and any remote host. Never raises: a URL that cannot be parsed is replaced as a whole."""
    scheme, token = match.group(1), match.group(2)
    core = token
    while core and core[-1] in _URL_TRAILING:    # 'http://127.0.0.1:8080.' -> the full stop is not the port
        if core[-1] == ']' and '[' in core:      # keep the brackets of an IPv6 literal: http://[::1]
            break
        if core[-1] == ')' and '(' in core:      # a masked 'http://(remote-host)' is masked again unchanged
            break
        core = core[:-1]
    trail = token[len(core):]
    authority = re.split(r'[/?#]', core)[0]
    try:
        parts = urllib.parse.urlsplit(scheme + authority)
        host, port = parts.hostname, parts.port
    except ValueError:
        return scheme + '(redacted)' + trail
    suffix = ':%d' % port if port else ''
    if host and _is_local_host(host):
        return scheme + ('[%s]' % host if ':' in host else host) + suffix + trail
    return scheme + REMOTE_HOST_TEXT + suffix + trail


def _remote_webui(url):
    """Hostname of a WebUI URL that points at another machine, else None."""
    try:
        host = urllib.parse.urlparse(str(url or '')).hostname
    except ValueError:
        return None
    if not host or _is_local_host(host):
        return None
    return host


def _remote_host_patterns(host):
    """Where a remote WebUI host is masked: inside a URL (http://host/..., http://host:port) or in
    host:port form. A bare word such as 'qb' in ordinary text is left alone."""
    name = re.escape(host)
    return [re.compile(r'(?<=://)' + name + r'(?![\w.\-])', re.IGNORECASE),
            re.compile(r'(?<![\w.\-])' + name + r'(?=:\d+(?![\w.\-]))', re.IGNORECASE)]


def mask_text(text, webui_url=None):
    """Mask what should not be shared: URL user names and passwords, the path, query and fragment of every
    non-local URL, a remote WebUI host written as host:port, public IPv4 and IPv6 addresses, and the home
    folder path."""
    text = _USERINFO.sub(r'\1', text or '')
    text = _URL.sub(_mask_url, text)
    host = _remote_webui(webui_url)
    text = _IPV4.sub(_mask_ip, text)
    text = _IPV6.sub(_mask_ipv6, text)
    if host:
        for pattern in _remote_host_patterns(host):
            text = pattern.sub(REMOTE_HOST_TEXT, text)
    home = os.path.expanduser('~')
    if home and len(home) > 1:
        text = text.replace(home, '~')
    return text


def masked_config(cfg):
    copy = dict(cfg)
    copy['username'] = '(set)' if copy.get('username') else ''
    try:
        parsed = urllib.parse.urlparse(str(copy.get('webui_url', '')))
        if _remote_webui(copy.get('webui_url')):
            port = ':%d' % parsed.port if parsed.port else ''     # no port -> no dangling colon
            copy['webui_url'] = '%s://%s%s' % (parsed.scheme, REMOTE_HOST_TEXT, port)
    except ValueError:
        pass
    return mask_text(json.dumps(copy, indent=2, sort_keys=True), cfg.get('webui_url'))


def health_report(snap, items):
    lines = ['ProtonPortSync support report - %s UTC' % _iso(time.time()),
             'Version        : %s (%s)' % (snap['version'], PLATFORM_LABEL),
             'Python         : %s' % platform.python_version(),
             'System         : %s' % platform.platform(),
             'VPN reachable  : %s' % ('yes' if snap['vpn_ip'] else 'no'),
             'Forwarded port : %s' % (snap['port'] if snap['port'] else 'none'),
             'VPN interface  : %s' % (snap['vpn_iface'] or 'not found'),
             'qBittorrent    : %s' % ('port %s' % snap['qbt_port'] if snap['qbt_ok'] else 'error - %s' % snap['qbt_error']),
             'In sync        : %s' % snap['in_sync'], '', 'Checks']
    for item in items:
        lines.append('  [%s] %s' % (item['level'], item['message']))
        if item['hint']:
            lines.append('         -> %s' % item['hint'])
    return mask_text('\n'.join(lines) + '\n', snap.get('webui_url'))


_REJECTED_HASH = re.compile(r'("rejectedPasswordHash"\s*:\s*)"[^"]*"')


def _drop_rejected_hash(text):
    """status.json holds rejectedPasswordHash (an unsalted hash of the password) after an auth_failed.
    The support bundle never carries the hash: its value is replaced with "(removed)"."""
    return _REJECTED_HASH.sub(lambda match: match.group(1) + '"(removed)"', text)


def _tail(path, count=BUNDLE_LOG_LINES):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            return ''.join(fh.readlines()[-count:])
    except OSError:
        return None


def make_support_bundle(cfg, snap, config_path, out_dir):
    """Zip with report, masked settings, status.json and the recent log. Returns the zip path."""
    if not out_dir or not os.path.isdir(out_dir):
        out_dir = os.path.dirname(os.path.abspath(config_path))
    zip_path = os.path.join(out_dir, 'ProtonPortSync-support-%s.zip' % time.strftime('%Y%m%d-%H%M%S'))
    entries = [('report.txt', health_report(snap, health_checks(snap))),
               ('config.json', masked_config(cfg))]
    status = _tail(status_path(config_path))
    if status is not None:
        entries.append(('status.json', mask_text(_drop_rejected_hash(status), cfg.get('webui_url'))))
    names = ['ProtonPortSync.log', 'ProtonPortSync.log.1'] + list(EXTRA_LOG_NAMES)
    for name in names:
        text = _tail(os.path.join(log_dir(), name))
        if text is not None:
            entries.append((name, mask_text(text, cfg.get('webui_url'))))
    # Created 0600 from the start: the bundle holds the masked settings and the log.
    fd = os.open(zip_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as raw:
        os.fchmod(raw.fileno(), 0o600)            # also when a file of that name already existed
        with zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as zf:
            for name, text in entries:
                zf.writestr(name, text)
    return zip_path


def cmd_support_bundle(args):
    setup_logging(quiet=True)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(exc)
        return 1
    snap = gather_snapshot(cfg, args.config)
    desktop = os.path.expanduser('~/Desktop')
    path = make_support_bundle(cfg, snap, args.config, desktop if os.path.isdir(desktop) else os.path.expanduser('~'))
    print('\nSupport bundle created: %s' % path)
    print('It contains the checks, your recent log and your settings without the user name.')
    print('Public and IPv6 addresses, a remote WebUI host, URL passwords and your home folder path are')
    print('removed. Look inside before sharing,')
    print('then attach it to a GitHub issue: https://github.com/emperorgr/ProtonPortSync/issues')
    return 0


# --------------------------------------------------------------------------- logging & lock

class DedupFilter(logging.Filter):
    """Drop a record identical to the previous one, so a steady state stays quiet."""

    def __init__(self):
        super().__init__()
        self.last = None

    def filter(self, record):
        if getattr(record, 'force', False):
            self.last = None
            return True
        key = (record.levelno, record.getMessage())
        if key == self.last:
            return False
        self.last = key
        return True


class _PrivateRotatingHandler(logging.handlers.RotatingFileHandler):
    """Log file created with mode 600, including each new file after a rotation."""

    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(fd, self.mode, encoding=self.encoding)


def setup_logging(quiet):
    for handler in list(log.handlers):
        handler.close()
        log.removeHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', '%Y-%m-%d %H:%M:%S')
    dedupe = DedupFilter()
    try:
        os.makedirs(log_dir(), exist_ok=True)
        path = os.path.join(log_dir(), 'ProtonPortSync.log')
        try:
            os.chmod(path, 0o600)                 # a log left behind by an older version
        except OSError:
            pass
        fh = _PrivateRotatingHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding='utf-8')
        fh.setFormatter(fmt)
        fh.addFilter(dedupe)
        log.addHandler(fh)
    except OSError:
        pass
    if not quiet:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        sh.addFilter(DedupFilter())
        log.addHandler(sh)


_lock_handle = None


class LockError(Exception):
    pass


def acquire_lock():
    """Single-instance lock, taken without waiting. Released automatically when the process dies.
    Returns False when another process holds it. Repeated calls in one process succeed at once.
    Raises LockError when the lock file cannot be created (for example an unwritable support folder)."""
    global _lock_handle
    if fcntl is None or _lock_handle is not None:
        return True
    path = os.path.join(support_dir(), 'ProtonPortSync.lock')
    try:
        os.makedirs(support_dir(), exist_ok=True)
        # O_RDWR|O_CREAT rather than 'w': opening for write must not truncate the file another process holds.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise LockError('Cannot create the lock file %s: %s' % (path, exc.strerror or exc))
    handle = os.fdopen(fd, 'r+')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _lock_handle = handle
    return True


def release_lock():
    """Give the lock up now. Closing the file drops the flock, so another process can take it."""
    global _lock_handle
    if _lock_handle is not None:
        _lock_handle.close()
        _lock_handle = None


def _take_lock_quietly():
    """For one-shot commands: they never wait, and carry on without the lock if it cannot be made."""
    try:
        acquire_lock()
    except LockError as exc:
        log.warning('%s; continuing without the single-instance lock.', exc)


# --------------------------------------------------------------------------- commands

def _once(args, guarded):
    """One sync cycle. guarded=False is setup's own first sync: it must log in with the password just entered."""
    setup_logging(quiet=False)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(exc)
        return 1
    _take_lock_quietly()    # never waits
    log.info('Running single sync cycle (version %s).', __version__)
    state = State()
    if guarded:
        rejected = _persisted_rejection(cfg, args.config)
        if rejected:
            # status.json already records this password as rejected: do not log in again (five bad logins ban the IP).
            state.cycle = new_cycle()
            state.cycle.update(state='auth_failed', error='qBittorrent rejected the username or password.')
            state.auth_failed_hash = rejected
            log.error('qBittorrent rejected the username or password at the last sync. '
                      'Not retrying until the configuration changes - run "setup" again.')
            write_status(cfg, state, status_path(args.config), force=True)
            return 1
    ok = sync_cycle(cfg, state, args.config)
    write_status(cfg, state, status_path(args.config), force=True)
    return 0 if ok else 1


def cmd_once(args):
    return _once(args, guarded=True)


def _poll_interval(args, cfg):
    """Seconds between cycles; read again on every pass so an edited config takes effect."""
    try:
        seconds = args.interval or int(cfg['interval_seconds'])
    except (TypeError, ValueError, KeyError):
        seconds = DEFAULTS['interval_seconds']
    return max(MIN_INTERVAL_SECONDS, seconds)


def cmd_run(args):
    setup_logging(quiet=not sys.stdout.isatty())
    try:
        locked = acquire_lock()
    except LockError as exc:
        log.error('%s', exc)
        print(exc, file=sys.stderr)                # the journal sees stderr even when the log is quiet
        return 1
    if not locked:
        # Non-zero on purpose: systemd (Restart=on-failure) retries after RESTART_SECONDS; a clean exit would not.
        message = ('Exiting: another ProtonPortSync instance is already running (exit code %d; systemd retries).'
                   % EXIT_BUSY)
        log.error('%s', message)
        print(message, file=sys.stderr)
        return EXIT_BUSY
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error('%s', exc)
        print(exc)
        return 1
    log.info('ProtonPortSync %s started (interval %ds, WebUI %s).', __version__, _poll_interval(args, cfg),
             cfg['webui_url'])
    state = State()
    last_heartbeat = time.time()
    while True:
        try:
            cfg = load_config(args.config)    # pick up edits; keep the last good config otherwise
        except ConfigError:
            pass
        try:
            sync_cycle(cfg, state, args.config)
        except Exception as exc:               # never let one bad cycle kill the service
            log.error('Unexpected error: %s', exc)
            if state.cycle is not None:
                state.cycle.update(state='error', in_sync=False, error=str(exc))
        try:
            port_check_if_due(cfg, state)
            write_status(cfg, state, status_path(args.config))
        except Exception as exc:
            log.warning('Status/port-check step failed: %s', exc)
        if time.time() - last_heartbeat >= HEARTBEAT_SECONDS:
            last_heartbeat = time.time()
            in_sync = bool(state.cycle and state.cycle['in_sync'])
            log.info('Heartbeat: service alive, %s (port %s)',
                     'in sync' if in_sync else 'NOT in sync', cfg.get('last_applied_port'),
                     extra={'force': True})
        wait = _poll_interval(args, cfg)
        if state.ban_until > time.time():
            wait = max(MIN_BAN_WAIT_SECONDS, int(state.ban_until - time.time()))
        time.sleep(wait)


def service_status_line():
    if not shutil.which('systemctl'):
        return None
    rc, out = run_command(['systemctl', '--user', 'is-active', SERVICE_NAME])
    text = out.strip()
    if text == 'active':
        return 'running (systemd)'
    return 'installed but %s' % (text or 'not running') if os.path.exists(unit_path()) else 'not installed'


def cmd_status(args):
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(exc)
        return 1
    setup_logging(quiet=True)
    snap = gather_snapshot(cfg, args.config)
    print()
    print('  ProtonVPN -> qBittorrent status (%s %s)' % (PLATFORM_LABEL, __version__))
    print('  ' + '-' * 40)
    print('  VPN reachable      : %s' % ('yes (%s)' % snap['vpn_ip'] if snap['vpn_ip'] else 'no'))
    if snap['vpn_ip']:
        print('  Forwarded port     : UDP=%s TCP=%s' % (snap['udp'] if snap['udp'] else 'none',
                                                      snap['tcp'] if snap['tcp'] else 'none'))
    print('  VPN interface      : %s' % (snap['vpn_iface'] or 'not found'))
    if snap['qbt_ok']:
        print('  qBittorrent port   : %d' % snap['qbt_port'])
        print('  qBittorrent iface  : %s' % (snap['qbt_iface'] or '(any)'))
        print('  Sync               : %s' % ('IN SYNC' if snap['in_sync'] else 'OUT OF SYNC'))
    else:
        print('  qBittorrent        : error - %s' % snap['qbt_error'])
    service = service_status_line()
    if service:
        print('  Background service : %s' % service)
    print()
    print('  Checks')
    for item in health_checks(snap):
        print('  [%-5s] %s' % (item['level'], item['message']))
        if item['hint']:
            print('          -> %s' % item['hint'])
    print()
    return 0


def _quote_unit(value):
    """Quote one ExecStart= word. % and $ are doubled so systemd does not expand them."""
    escaped = value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$')
    return '"%s"' % escaped


def _quote_env(value):
    """Quote one Environment= assignment. systemd does not expand $ there (no $$), but it does expand
    % specifiers, so % is doubled."""
    escaped = value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
    return '"%s"' % escaped


def _unit_env():
    """PROTONPORTSYNC_* folders set in this shell, so the service finds the same settings and logs."""
    return {k: os.path.abspath(os.environ[k]) for k in ('PROTONPORTSYNC_HOME', 'PROTONPORTSYNC_LOGDIR')
            if os.environ.get(k)}


def build_unit(python, script, config=None, env=None):
    exec_line = '%s %s' % (_quote_unit(python), _quote_unit(script))
    if config:
        exec_line += ' --config %s' % _quote_unit(config)
    exec_line += ' run'
    env_lines = ''.join('Environment=%s\n' % _quote_env('%s=%s' % (key, value))
                        for key, value in sorted((env or {}).items()))
    return (
        '[Unit]\n'
        'Description=ProtonPortSync - keep qBittorrent in sync with ProtonVPN port forwarding\n'
        '\n'
        '[Service]\n'
        'Type=simple\n'
        'ExecStart=%s\n'
        'Environment=PYTHONUNBUFFERED=1\n'
        '%s'
        'Restart=on-failure\n'
        'RestartSec=%d\n'
        '\n'
        '[Install]\n'
        'WantedBy=default.target\n' % (exec_line, env_lines, RESTART_SECONDS))


def _current_user():
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get('USER', 'user')


def _systemctl(*args):
    return run_command(['systemctl', '--user'] + list(args), timeout=30)


def cmd_install(args):
    if not is_linux():
        print('The systemd service can only be installed on Linux.')
        return 1
    if not shutil.which('systemctl'):
        print('systemctl was not found, so no service can be installed here.\n'
              'Start it yourself with: python3 protonportsync.py run')
        return 1
    try:
        load_config(args.config)
    except ConfigError as exc:
        print(exc)
        return 1
    os.makedirs(support_dir(), exist_ok=True)
    os.makedirs(log_dir(), exist_ok=True)
    # Run from a private copy so deleting/moving the download folder cannot break the service.
    dest = os.path.join(support_dir(), 'protonportsync.py')
    if os.path.abspath(__file__) != os.path.abspath(dest):
        shutil.copy2(os.path.abspath(__file__), dest)
    os.chmod(dest, 0o755)
    python = sys.executable or '/usr/bin/python3'
    path = unit_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(build_unit(python, dest, os.path.abspath(args.config), _unit_env()))
    _systemctl('daemon-reload')
    rc, _ = _systemctl('enable', '--now', SERVICE_NAME)
    if rc != 0:
        print('Could not start the service. Is a systemd user session running? Try:\n'
              '  systemctl --user enable --now %s' % SERVICE_NAME)
        return 1
    _systemctl('restart', SERVICE_NAME)          # pick up an updated copy of the script
    print('Installed. ProtonPortSync %s now starts at login and restarts itself if it stops.' % __version__)
    print('Log file: %s' % os.path.join(log_dir(), 'ProtonPortSync.log'))
    user = os.environ.get('USER') or _current_user()
    rc, out = run_command(['loginctl', 'show-user', user, '--property=Linger'])
    if rc == 0 and 'Linger=no' in out:
        print('Tip: to also run without being logged in (headless box), run: loginctl enable-linger')
    return 0


def _purge_files(plan):
    """Delete only the known files in each folder, then remove each folder that is left empty.
    Names are literal file names or glob patterns (escape literal names with glob.escape).
    A folder must be absolute and must not be / or the home folder; anything else is skipped.
    Returns the paths of the files that were removed."""
    home = os.path.realpath(os.path.expanduser('~'))
    folders = []
    removed = []
    for folder, names in plan:
        if not folder or not os.path.isabs(folder):
            continue
        real = os.path.realpath(folder)
        if real in (os.path.sep, home):
            print('Skipped %s: it is not a ProtonPortSync folder.' % real)
            continue
        if not os.path.isdir(real):
            continue
        for name in names:
            for path in glob.glob(os.path.join(glob.escape(real), name)):
                if os.path.isfile(path):
                    try:
                        os.remove(path)
                        removed.append(path)
                    except OSError:
                        pass
        if real not in folders:
            folders.append(real)
    for real in folders:
        try:
            os.rmdir(real)
        except OSError:
            if os.path.isdir(real):
                print('Kept %s (it still holds other files).' % real)
    return removed


def cmd_uninstall(args):
    if shutil.which('systemctl'):
        _systemctl('disable', '--now', SERVICE_NAME)
    if os.path.exists(unit_path()):
        os.remove(unit_path())
        if shutil.which('systemctl'):
            _systemctl('daemon-reload')
    installed = os.path.join(support_dir(), 'protonportsync.py')
    if os.path.exists(installed):
        os.remove(installed)
    if args.purge:
        username = DEFAULTS['username']
        try:
            username = load_config(args.config)['username']
        except ConfigError:
            pass
        had_password_file = os.path.exists(password_file())
        delete_password(username)                 # also removes the password file
        pw_removed = had_password_file and not os.path.exists(password_file())
        app_dirs = [os.path.realpath(d) for d in (config_dir(), support_dir(), log_dir())]
        custom = os.path.abspath(args.config)
        custom_dir = os.path.realpath(os.path.dirname(custom))
        custom_name = os.path.basename(custom)
        plan = [(config_dir(), ('config.json', 'password', 'status.json',
                                'config.json.*.tmp', 'password.*.tmp', 'status.json.*.tmp')),
                (support_dir(), ('ProtonPortSync.lock',)),
                (log_dir(), ('ProtonPortSync.log', 'ProtonPortSync.log.1'))]
        if custom_dir in app_dirs:
            # A --config file inside an app folder belongs to the app: remove it with its leftover temp files.
            plan.append((custom_dir, (glob.escape(custom_name), glob.escape(custom_name) + '.*.tmp',
                                      'status.json')))
        else:
            if os.path.exists(custom):
                print('Kept your settings file %s (it is outside the ProtonPortSync folders).' % custom)
            if os.path.exists(status_path(custom)):
                print('Kept %s (it is outside the ProtonPortSync folders).' % status_path(custom))
        removed = _purge_files(plan)
        custom_removed = custom_dir in app_dirs and os.path.join(custom_dir, custom_name) in removed
        if custom_removed:
            print('Removed your settings file %s (it was inside the ProtonPortSync folders).' % custom)
        settings_removed = custom_removed or any(os.path.basename(p) == 'config.json' for p in removed)
        logs_removed = any(os.path.basename(p).startswith('ProtonPortSync.log') for p in removed)
        what = ['the service']
        if settings_removed:
            what.append('settings')
        if pw_removed:
            what.append('saved password')
        if logs_removed:
            what.append('logs')
        print('Removed %s.' % ', '.join(what))
        if not settings_removed:
            print('No settings file was found to remove.')
    else:
        print('Removed the service. Settings and logs were kept (use --purge to delete them too).')
    return 0


def _ask(prompt, default=''):
    answer = input('%s%s: ' % (prompt, ' [%s]' % default if default else '')).strip()
    return answer or default


def _yes(prompt, default=True):
    answer = input('%s [%s]: ' % (prompt, 'Y/n' if default else 'y/N')).strip().lower()
    if not answer:
        return default
    return answer in ('y', 'yes')


def _remove_stale_password_file():
    """An old password file takes priority over the keyring, so it has to go."""
    try:
        os.remove(password_file())
    except FileNotFoundError:
        pass
    except OSError as exc:
        print('Warning: could not remove the old password file %s (%s). It takes priority over the keyring; '
              'delete it by hand.' % (password_file(), exc))


def cmd_setup(args):
    setup_logging(quiet=True)
    _take_lock_quietly()    # taken only when the service is not running; never waits
    interactive = sys.stdin.isatty()
    cfg = dict(DEFAULTS)
    try:
        cfg.update(load_config(args.config))
    except ConfigError:
        pass

    print('\n== qBittorrent WebUI')
    cfg['webui_url'] = (args.url or (_ask('WebUI URL', cfg['webui_url']) if interactive else cfg['webui_url'])).rstrip('/')
    cfg['username'] = args.username or (_ask('Username', cfg['username']) if interactive else cfg['username'])

    password = os.environ.get('PROTONPORTSYNC_PASSWORD')
    if args.password_stdin:
        password = sys.stdin.readline().rstrip('\n')
    if not password:
        password = getpass.getpass('Password: ')

    if args.no_interface:
        cfg['manage_interface'] = False
    elif interactive and not args.url:
        cfg['manage_interface'] = _yes('Bind qBittorrent to the VPN network interface automatically (recommended)?',
                                       cfg['manage_interface'])

    if args.no_port_check:
        cfg['port_check'] = False
    elif args.port_check:
        cfg['port_check'] = True
    elif interactive and not args.url:
        print('\n== Port check (optional)')
        host = urllib.parse.urlparse(str(cfg.get('port_check_url') or '')).hostname or 'the configured service'
        print('Every %d minutes ProtonPortSync can ask a public web service (%s)'
              % (port_check_minutes(cfg), host))
        print('whether your forwarded port is really open, and warn you in the log if not. That service')
        print('sees your VPN IP address and port number. It stays off unless you say yes.')
        cfg['port_check'] = _yes('Enable the internet port check?', bool(cfg.get('port_check')))

    if not args.skip_test:
        print('\n== Testing connection')
        try:
            client = Qbt(cfg['webui_url'], cfg['username'], password)
            client.login()
            prefs = client.preferences()
            print('Login OK. qBittorrent listen_port is %s, network interface is "%s".' %
                  (prefs.get('listen_port'), prefs.get('current_network_interface') or 'any'))
        except QbtError as exc:
            print('Connection test FAILED: %s' % exc)
            if not interactive or not _yes('Save the configuration anyway?', False):
                print('Aborted.')
                return 1

    print('\n== Saving configuration')
    stored = None
    if not args.password_file and keyring_available():
        if store_password_keyring(cfg['username'], password):
            stored = 'keyring'
            _remove_stale_password_file()
            print('Password stored in the desktop keyring (libsecret).')
        else:
            print('The desktop keyring is not available (no unlocked keyring in this session).')
    elif not args.password_file:
        print('secret-tool (libsecret-tools) is not installed, so there is no keyring to use.')
    if stored is None:
        if not args.password_file:
            if not interactive:
                print('Aborted: no password was saved. Run setup again with --password-file to keep it in a '
                      'mode-600 file, or install the desktop keyring (secret-tool).')
                return 1
            if not _yes('Save the password in a file only you can read (%s, mode 600)?' % password_file(), False):
                print('Aborted: no password was saved.')
                return 1
        store_password_file(password)
        stored = 'file'
        print('Password saved to %s (readable only by you).' % password_file())
    save_config(args.config, cfg)
    print('Saved to %s' % args.config)

    print('\n== First sync')
    previous = os.environ.get('PROTONPORTSYNC_PASSWORD')
    os.environ['PROTONPORTSYNC_PASSWORD'] = password
    try:
        _once(args, guarded=False)          # setup's own sync always logs in with the password just entered
    finally:
        if previous is None:
            os.environ.pop('PROTONPORTSYNC_PASSWORD', None)
        else:
            os.environ['PROTONPORTSYNC_PASSWORD'] = previous

    want_install = args.install or (interactive and not args.no_install and
                                    _yes('\nStart automatically at login?', True))
    if want_install:
        release_lock()      # the lock is still held by this process; the new service must be able to take it
        return cmd_install(args)
    print('\nDone. Run "python3 protonportsync.py status" to check, or "install" to start at login.')
    return 0


def cmd_version(_args):
    print('ProtonPortSync for Linux %s' % __version__)
    return 0


def cmd_print_unit(args):
    sys.stdout.write(build_unit(sys.executable or '/usr/bin/python3',
                                os.path.join(support_dir(), 'protonportsync.py'),
                                os.path.abspath(args.config), _unit_env()))
    return 0


class _ConfigAction(argparse.Action):
    """--config. Sets config, and records whether it came before the command (_top_config) or after it (_sub_config)."""

    def __call__(self, parser, namespace, values, option_string=None):
        namespace.config = values
        setattr(namespace, self.dest, values)


def _warn_config_conflict(args):
    top, sub = getattr(args, '_top_config', None), getattr(args, '_sub_config', None)
    if top is not None and sub is not None and top != sub:
        print('Warning: --config is given before and after the command with different values (%s and %s). '
              'Using %s, the one after the command.' % (top, sub, sub), file=sys.stderr)


def build_parser():
    parser = argparse.ArgumentParser(prog='protonportsync.py',
                                     description='Keep qBittorrent in sync with ProtonVPN port forwarding.')
    parser.set_defaults(config=default_config_path())
    parser.add_argument('--config', action=_ConfigAction, dest='_top_config', default=None, metavar='PATH',
                        help='path to config.json')
    # Also accepted after the command name. SUPPRESS keeps the top-level value when it is not repeated.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--config', action=_ConfigAction, dest='_sub_config', default=argparse.SUPPRESS,
                        metavar='PATH', help='path to config.json')
    sub = parser.add_subparsers(dest='command')

    def add(name, **kwargs):
        return sub.add_parser(name, parents=[common], **kwargs)

    add('status', help='show current state').set_defaults(func=cmd_status)
    add('once', help='run one sync cycle').set_defaults(func=cmd_once)
    run = add('run', help='run in the foreground')
    run.add_argument('--interval', type=int, default=0,
                     help='poll interval in seconds (default: interval_seconds from config (20))')
    run.set_defaults(func=cmd_run)
    add('install', help='install/update the systemd user service').set_defaults(func=cmd_install)
    un = add('uninstall', help='remove the systemd user service')
    un.add_argument('--purge', action='store_true', help='also delete settings, saved password and logs')
    un.set_defaults(func=cmd_uninstall)
    st = add('setup', help='one-time configuration')
    st.add_argument('--url')
    st.add_argument('--username')
    st.add_argument('--password-stdin', action='store_true', help='read the password from stdin')
    st.add_argument('--no-interface', action='store_true', help='do not manage the qBittorrent network interface')
    st.add_argument('--skip-test', action='store_true')
    st.add_argument('--port-check', action='store_true', help='turn the internet port check on without asking')
    st.add_argument('--no-port-check', action='store_true', help='turn the internet port check off without asking')
    st.add_argument('--password-file', action='store_true', help='store the password in a mode-600 file instead of the keyring')
    st.add_argument('--install', action='store_true', help='install the systemd service without asking')
    st.add_argument('--no-install', action='store_true', help='do not ask about the service')
    st.set_defaults(func=cmd_setup)
    add('support-bundle', help='zip with checks, log and settings to attach to a bug report').set_defaults(func=cmd_support_bundle)
    add('version', help='print the version').set_defaults(func=cmd_version)
    add('print-unit', help='print the systemd unit file (debug)').set_defaults(func=cmd_print_unit)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    _warn_config_conflict(args)
    if not getattr(args, 'func', None):
        parser.print_help()
        return 0
    try:
        return args.func(args) or 0
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
