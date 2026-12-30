#!/usr/bin/env python3
"""ProtonPortSync for macOS (beta).

Keeps qBittorrent's listening port - and, optionally, its network interface -
in sync with ProtonVPN port forwarding.

Pure Python 3 standard library (3.8+), no third-party packages.

Usage:
    python3 protonportsync.py setup        one-time configuration (+ optional auto-start)
    python3 protonportsync.py status       show VPN port, interface and qBittorrent state
    python3 protonportsync.py once         run a single sync cycle
    python3 protonportsync.py run          run in the foreground (what launchd runs)
    python3 protonportsync.py install      (re)install the LaunchAgent - use this to update
    python3 protonportsync.py uninstall    remove the LaunchAgent  (--purge also removes data)
    python3 protonportsync.py support-bundle   zip with checks, recent log and settings (secrets removed)
    python3 protonportsync.py version

How it works
    1. Ask the ProtonVPN gateway (NAT-PMP, 10.2.0.1:5351) for the forwarded port.
       This is the same request Proton documents for `natpmpc -a 1 0 udp 60 -g 10.2.0.1`.
       It also keeps the 60 s lease alive.
    2. Find the utunN interface that carries the VPN traffic (it changes between
       connections, which is why it cannot be chosen once in qBittorrent's options).
    3. Push listen_port (and current_network_interface) to qBittorrent's Web UI API.
"""

import argparse
import collections
import datetime
import getpass
import json
import logging
import logging.handlers
import os
import plistlib
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import http.client
import http.cookiejar
import ipaddress
import platform
import zipfile

try:
    import fcntl
except ImportError:  # pragma: no cover - not available on Windows
    fcntl = None

__version__ = '0.2.2-beta.1'

LABEL = 'com.github.emperorgr.protonportsync'
KEYCHAIN_SERVICE = 'ProtonPortSync'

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
SETTLE_SECONDS = 0.4              # pause before reading qBittorrent preferences back
LOG_MAX_BYTES = 1024 * 1024
MIN_INTERVAL_SECONDS = 5
PORT_CHECK_FIRST_SECONDS = 120    # wait after a new port before the first internet check
PORT_CHECK_CLOSED_RETRY_SECONDS = 300
PORT_CHECK_MIN_MINUTES = 5
PORT_CHECK_DEFAULT_MINUTES = 30
BUNDLE_LOG_LINES = 1000
PASSWORD_RETRY_SECONDS = 60       # a failed Keychain lookup is not repeated sooner than this
EX_TEMPFAIL = 75                  # exit status when another instance holds the lock (launchd retries)

PLATFORM_LABEL = 'macOS'
QBT_OPTIONS = 'Settings'
TUNNEL_EXAMPLE = 'utunN'
IFACE_LOOKUP_CMD = 'route -n get 10.2.0.1'
EXTRA_LOG_NAMES = ('launchd.log',)
# The only files `uninstall --purge` deletes from the support and log folders.
PURGE_SUPPORT_FILES = ('config.json', 'status.json', 'protonportsync.py', 'ProtonPortSync.lock')
PURGE_LOG_FILES = ('ProtonPortSync.log', 'ProtonPortSync.log.1') + EXTRA_LOG_NAMES

OP_ADDRESS, OP_UDP, OP_TCP = 0, 1, 2   # RFC 6886

log = logging.getLogger('pps')
OK_LEVEL = 25
logging.addLevelName(OK_LEVEL, 'OK')
logging.addLevelName(logging.WARNING, 'WARN')


# --------------------------------------------------------------------------- paths

def support_dir():
    return os.environ.get('PROTONPORTSYNC_HOME') or \
        os.path.expanduser('~/Library/Application Support/ProtonPortSync')


def log_dir():
    if os.environ.get('PROTONPORTSYNC_LOGDIR'):
        return os.environ['PROTONPORTSYNC_LOGDIR']
    if os.environ.get('PROTONPORTSYNC_HOME'):
        return os.path.join(os.environ['PROTONPORTSYNC_HOME'], 'logs')
    return os.path.expanduser('~/Library/Logs/ProtonPortSync')


def default_config_path():
    return os.path.join(support_dir(), 'config.json')


def plist_path():
    return os.path.expanduser('~/Library/LaunchAgents/%s.plist' % LABEL)


# --------------------------------------------------------------------------- config

class ConfigError(Exception):
    pass


def read_raw_config(path):
    """The settings exactly as stored (no defaults). Returns a dict, or None if unreadable."""
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def load_config(path):
    if not os.path.exists(path):
        raise ConfigError('Config not found: %s. Run "python3 protonportsync.py setup" first.' % path)
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ConfigError('Cannot read %s: %s' % (path, exc))
    if not isinstance(raw, dict):
        raise ConfigError('config.json must contain a JSON object')
    cfg = dict(DEFAULTS)
    cfg.update(raw)
    return cfg


def atomic_write(path, text):
    """Write text to path through a uniquely named temp file in the same folder: fsync, then
    rename over the target. The file is created 0600 (mkstemp), so it is private from the start."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=os.path.basename(path) + '.', suffix='.tmp')
    try:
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
    atomic_write(path, json.dumps(cfg, indent=2, sort_keys=True) + '\n')


# --------------------------------------------------------------------------- helpers

def run_command(args, timeout=10, input_data=None, stderr_too=False):
    """Run a command and return (returncode, stdout). Never raises.

    input_data (bytes) is written to the command's stdin. stderr_too appends stderr to the returned
    text, for tools that print their result there (`security find-generic-password -g`)."""
    try:
        proc = subprocess.run(args, input=input_data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
        text = proc.stdout.decode('utf-8', 'replace')
        if stderr_too:
            text += proc.stderr.decode('utf-8', 'replace')
        return proc.returncode, text
    except FileNotFoundError:
        return 127, ''
    except (subprocess.TimeoutExpired, OSError):
        return 1, ''


def is_macos():
    return sys.platform == 'darwin'


# --------------------------------------------------------------------------- keychain

class KeychainError(Exception):
    """A password that cannot be stored safely. The message is meant for the user."""


# `security -i` reads each command line into a 4096-byte buffer (SecurityTool, readline with
# MAX_LINE_LEN). The limit below counts the whole encoded line, including its newline.
KEYCHAIN_LINE_LIMIT = 4095


def _security_quote(text):
    """Quote one argument for the tokenizer of `security -i`. Inside double quotes that tokenizer
    keeps spaces, single quotes, $, # and non-ASCII text as they are; a backslash escapes the next
    character, so backslash and double quote are escaped."""
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _read_keychain_password(username):
    """The stored password, or None when the item is missing or cannot be read. It is the same item
    get_password reads, but PROTONPORTSYNC_PASSWORD is ignored.

    `find-generic-password -w` prints non-ASCII passwords as hex of their UTF-8 bytes, so a printable
    password that looks like hex would be misread. `-g` prints `password: "text"` for text and
    `password: 0x<hex>  "<display>"` for data, so the two forms can be told apart."""
    rc, text = run_command(['/usr/bin/security', 'find-generic-password',
                            '-a', username, '-s', KEYCHAIN_SERVICE, '-g'], stderr_too=True)
    if rc != 0:
        return None
    for line in text.splitlines():
        if line.startswith('password: '):
            return _parse_password_value(line[len('password: '):])
    return None


def _parse_password_value(value):
    match = re.match(r'0x([0-9A-Fa-f]+)(?:  ".*")?$', value)
    if match:
        try:
            return bytes.fromhex(match.group(1)).decode('utf-8')
        except ValueError:          # odd number of digits, or bytes that are not UTF-8
            return None
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    return None


def get_password(cfg):
    env = os.environ.get('PROTONPORTSYNC_PASSWORD')
    if env:
        return env
    if not is_macos():
        raise ConfigError('No Keychain on this platform; set PROTONPORTSYNC_PASSWORD.')
    password = _read_keychain_password(cfg['username'])
    if not password:
        raise ConfigError('Password not found in the macOS Keychain. Run "python3 protonportsync.py setup" again.')
    return password


def store_password(username, password):
    """Store the password in the login Keychain and read it back. Returns True only when the stored
    value equals the password.

    The password is not an argument: the command is written to `security -i` on stdin, so `ps`
    shows only ['/usr/bin/security', '-i']. There is no fallback to the command line. A password
    with a line break or NUL, an empty one, or one whose line would not fit the tool's buffer raises
    KeychainError. The exit status of `security -i` is not trusted (a failed command does not
    always make it fail), so the item is read back and compared."""
    if not password:
        raise KeychainError('The password is empty. Nothing was saved.')
    for label, text in (('user name', username), ('password', password)):
        if any(ch in text for ch in ('\n', '\r', '\x00')):
            raise KeychainError('The %s contains a line break or a NUL character, which the macOS '
                                'security tool cannot store. Nothing was saved.' % label)
    try:
        line = ' '.join(['add-generic-password',
                         '-a', _security_quote(username),
                         '-s', _security_quote(KEYCHAIN_SERVICE),
                         '-w', _security_quote(password),
                         '-U']) + '\n'
        data = line.encode('utf-8')
    except UnicodeEncodeError:
        raise KeychainError('The password is not valid text and cannot be stored. Nothing was saved.')
    if len(data) > KEYCHAIN_LINE_LIMIT:
        raise KeychainError('The password is too long for the macOS security tool (more than about '
                            '4000 bytes once encoded). Choose a shorter password. Nothing was saved.')
    rc, _ = run_command(['/usr/bin/security', '-i'], input_data=data)
    if rc != 0:
        return False
    return _read_keychain_password(username) == password


def delete_password(username):
    run_command(['/usr/bin/security', 'delete-generic-password', '-a', username, '-s', KEYCHAIN_SERVICE])


# --------------------------------------------------------------------------- NAT-PMP

class NatPmpError(Exception):
    pass


def build_request(opcode, internal_port=0, suggested_port=0, lifetime=0):
    if opcode == OP_ADDRESS:
        return struct.pack('!BB', 0, 0)
    return struct.pack('!BBHHHI', 0, opcode, 0, internal_port, suggested_port, lifetime)


def parse_response(data, opcode, internal_port=None):
    """Return the external IP (opcode 0) or (internal, external, lifetime).

    None for a short packet or a reply to another opcode. NatPmpError for a refusal (result code),
    a non-zero version, an internal port other than the one requested, a zero external port or a
    zero lifetime (the gateway deleted the mapping)."""
    if len(data) < 8:
        return None
    version, op, result = struct.unpack('!BBH', data[:4])
    if op != opcode + 128:
        return None
    if version != 0:
        raise NatPmpError('unsupported NAT-PMP version %d' % version)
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
        raise NatPmpError('gateway answered for internal port %d, not %d' % (internal, internal_port))
    if external == 0:
        raise NatPmpError('gateway returned external port 0')
    if lifetime == 0:
        raise NatPmpError('gateway returned a zero lifetime')
    return internal, external, lifetime


def natpmp_exchange(gateway, port, opcode, internal_port=0, suggested_port=0, lifetime=0):
    """Send one request. Returns the parsed reply, or None when the gateway did not answer
    (timeout or unreachable). Raises NatPmpError when it answered but refused or sent an invalid reply."""
    packet = build_request(opcode, internal_port, suggested_port, lifetime)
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
            return None                        # network unreachable / refused: VPN is down
        finally:
            sock.close()
        reply = parse_response(data, opcode, internal_port)
        if reply is None:
            raise NatPmpError('unexpected reply from the gateway')
        return reply
    return None


PortLookup = collections.namedtuple('PortLookup', 'answered udp tcp port problem')


def lookup_forwarded_port(cfg):
    """Ask the gateway for the forwarded port on UDP and TCP and validate both answers.

    answered: the gateway replied to at least one request (False = no answer at all).
    udp, tcp: the external ports the gateway gave (None if missing).
    port:     the port to apply, only when UDP and TCP agree and are valid; otherwise None.
    problem:  plain-language reason when port is None ('' when port is set)."""
    gw, gp = cfg['nat_pmp_gateway'], int(cfg['nat_pmp_port'])
    try:
        udp = natpmp_exchange(gw, gp, OP_UDP, internal_port=1, suggested_port=0, lifetime=NATPMP_LIFETIME)
    except NatPmpError as exc:
        return PortLookup(True, None, None, None, str(exc))
    if udp is None:
        return PortLookup(False, None, None, None,
                          'No answer from the ProtonVPN gateway %s - is the VPN connected with port forwarding on?' % gw)
    try:
        tcp = natpmp_exchange(gw, gp, OP_TCP, internal_port=1, suggested_port=0, lifetime=NATPMP_LIFETIME)
    except NatPmpError as exc:
        return PortLookup(True, udp[1], None, None, 'gateway refused the TCP mapping: %s' % exc)
    if tcp is None:
        return PortLookup(True, udp[1], None, None,
                          'Gateway answered for UDP (port %d) but not for TCP; not applying.' % udp[1])
    if udp[1] != tcp[1]:
        return PortLookup(True, udp[1], tcp[1], None,
                          'Gateway returned different ports for UDP (%d) and TCP (%d); not applying.' % (udp[1], tcp[1]))
    if not 1 <= udp[1] <= 65535:
        return PortLookup(True, udp[1], tcp[1], None, 'Gateway returned an out-of-range port (%d).' % udp[1])
    return PortLookup(True, udp[1], tcp[1], udp[1], '')


def get_public_ip(cfg):
    try:
        ip = natpmp_exchange(cfg['nat_pmp_gateway'], int(cfg['nat_pmp_port']), OP_ADDRESS)
    except NatPmpError:
        return None
    return ip if isinstance(ip, str) else None


# --------------------------------------------------------------------------- VPN interface

_ROUTE_IFACE = re.compile(r'^\s*interface:\s*(\S+)\s*$', re.M)
_UTUN = re.compile(r'^utun\d+$')


def parse_route_interface(text):
    match = _ROUTE_IFACE.search(text or '')
    return match.group(1) if match else None


def parse_ifconfig_vpn(text, prefix):
    """Fallback: first utunN interface that has an inet address starting with prefix."""
    current = None
    for line in (text or '').splitlines():
        header = re.match(r'^(\S+?):\s+flags=', line)
        if header:
            current = header.group(1)
            continue
        if current and _UTUN.match(current) and re.match(r'^\s+inet\s+%s' % re.escape(prefix), line):
            return current
    return None


def detect_vpn_interface(gateway, runner=None):
    """Name of the utunN interface that carries traffic to the VPN gateway, or None."""
    runner = runner or run_command
    rc, out = runner(['/sbin/route', '-n', 'get', gateway])
    if rc == 0:
        iface = parse_route_interface(out)
        return iface if iface and _UTUN.match(iface) else None
    # `route` unavailable or failed: look for a tunnel holding a 10.2.x.x address
    rc, out = runner(['/sbin/ifconfig'])
    if rc == 0:
        return parse_ifconfig_vpn(out, '.'.join(gateway.split('.')[:2]) + '.')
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
        # What this session was made with; _connect rebuilds the client when any of it changes.
        self.identity = (self.base, username, password)
        self.jar = http.cookiejar.CookieJar()
        # ProxyHandler({}): WebUI is normally local, so proxy variables (http_proxy etc.) must not apply.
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
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, ConnectionError, OSError) as exc:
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
        self.password = None           # read from the Keychain again only when the settings change
        self.password_key = None
        self.password_failed_key = None       # settings identity of the last failed Keychain lookup
        self.password_failed_until = 0.0
        self.password_failed_message = ''
        self.last_port = None
        self.auth_failed_stamp = None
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


def _current_password(cfg, state, config_path):
    """The WebUI password. The Keychain is read again only when the settings file or the user
    name changes (or after a forced reconnect), not on every cycle."""
    key = (_config_stamp(config_path), cfg['username'])
    if state.password is None or state.password_key != key:
        if state.password_failed_key == key and time.time() < state.password_failed_until:
            raise ConfigError(state.password_failed_message)
        try:
            state.password = get_password(cfg)
        except ConfigError as exc:
            # Each failed lookup starts a `security` process: do not repeat it on every cycle.
            state.password_failed_key = key
            state.password_failed_until = time.time() + PASSWORD_RETRY_SECONDS
            state.password_failed_message = str(exc)
            raise
        state.password_key = key
        state.password_failed_key = None
    return state.password


def _connect(cfg, state, config_path, force=False):
    """A logged-in client. Made again when forced, when there is none, or when the WebUI URL,
    user name or password differ from the ones the current client was made with."""
    if force:
        state.password_key = None
    password = _current_password(cfg, state, config_path)
    wanted = (cfg['webui_url'].rstrip('/'), cfg['username'], password)
    if force or state.qbt is None or state.qbt.identity != wanted:
        client = Qbt(cfg['webui_url'], cfg['username'], password)
        client.login()
        state.qbt = client
    return state.qbt


def persist_last_applied(config_path, port):
    """Record last_applied_port in the settings file. The file is re-read first and only that key
    changes, so settings edited while this cycle ran are not overwritten. Never creates the file."""
    raw = read_raw_config(config_path)
    if raw is None:
        return
    raw['last_applied_port'] = port
    try:
        save_config(config_path, raw)
    except OSError:
        pass


def _record_port_change(cfg, state, config_path, old_port, port):
    """qBittorrent accepted a new listen_port: note the time, run the hook and persist last_applied_port."""
    state.last_port_change = _iso(time.time())
    run_hook(cfg, old_port, port)
    cfg['last_applied_port'] = port
    persist_last_applied(config_path, port)


def sync_cycle(cfg, state, config_path):
    """One detection + push cycle. Returns True only when qBittorrent is in sync with the VPN."""
    state.cycle = new_cycle()
    look = lookup_forwarded_port(cfg)
    if not look.answered:
        log.warning('%s', look.problem)
        state.cycle['state'] = 'vpn_down'
        return False
    state.cycle['vpn_connected'] = True
    if look.port is None:                       # the gateway answered, but no usable port
        log.warning('%s', look.problem)
        state.cycle.update(state='port_unverified', error=look.problem)
        return False
    port = look.port
    state.cycle['forwarded_port'] = port
    if state.last_port != port:
        state.last_port = port
        log.info('Detected ProtonVPN forwarded port %d (VPN IP %s)', port, get_public_ip(cfg) or 'unknown')

    iface = None
    if cfg['manage_interface']:
        iface = detect_vpn_interface(cfg['nat_pmp_gateway'])
        if iface is None and not state.iface_missing_logged:
            state.iface_missing_logged = True
            log.warning('Could not find the VPN tunnel interface (utunN); leaving the qBittorrent '
                        'network interface setting unchanged.')
        elif iface is not None:
            state.iface_missing_logged = False

    # After a rejected password do NOT keep retrying: five bad logins get this IP banned.
    if state.auth_failed_stamp is not None:
        if _config_stamp(config_path) == state.auth_failed_stamp:
            state.cycle.update(state='auth_failed', error='qBittorrent rejected the username or password.')
            return False
        state.auth_failed_stamp = None
        log.info('Configuration changed; retrying qBittorrent login.')

    parsed = urllib.parse.urlparse(cfg['webui_url'])
    if (not state.http_warned and parsed.scheme == 'http'
            and parsed.hostname not in ('127.0.0.1', 'localhost', '::1')):
        state.http_warned = True
        log.warning('WebUI URL is plain HTTP on a non-local address: the password is sent unencrypted.')

    try:
        client = _connect(cfg, state, config_path)
        try:
            prefs = client.preferences()
        except (QbtSessionExpired, QbtUnreachable):
            state.qbt = None                      # expired session or qBittorrent restarted
            client = _connect(cfg, state, config_path, force=True)
            prefs = client.preferences()

        old_port = int(prefs.get('listen_port', 0))
        state.cycle['qbittorrent_port'] = old_port
        if prefs.get('random_port'):
            state.warn_once('random_port', 'qBittorrent has "random_port" enabled - it will override this sync. Disable it.')
        else:
            state.warned.discard('random_port')
        if prefs.get('upnp'):
            state.warn_once('upnp', 'qBittorrent has "Use UPnP / NAT-PMP port forwarding" enabled - '
                                    'Proton recommends disabling it.')
        else:
            state.warned.discard('upnp')

        current_iface = prefs.get('current_network_interface', '') or ''
        changes = {}
        if old_port != port:
            changes['listen_port'] = port
        if iface and current_iface != iface:
            changes['current_network_interface'] = iface
            if prefs.get('current_interface_address'):
                changes['current_interface_address'] = ''     # a stale bound address would break the bind

        after = prefs
        if changes:
            client.set_preferences(changes)
            port_written = 'listen_port' in changes
            time.sleep(SETTLE_SECONDS)
            try:
                after = client.preferences()
            except QbtError:
                if port_written:                  # the write was accepted; only the read-back failed
                    _record_port_change(cfg, state, config_path, old_port, port)
                raise
            # Recorded before the interface check, so a rejected interface does not hide the port change.
            if port_written and int(after.get('listen_port', 0)) == port:
                _record_port_change(cfg, state, config_path, old_port, port)
        now_port = int(after.get('listen_port', 0))
        state.cycle['qbittorrent_port'] = now_port
        if now_port != port:
            log.error('qBittorrent did not accept the new port (still %s).', now_port)
            state.cycle.update(state='error', error='qBittorrent did not accept the new port.')
            return False
        if 'current_network_interface' in changes and (after.get('current_network_interface') or '') != iface:
            state.warn_once('iface_rejected', 'qBittorrent did not accept network interface "%s" (still "%s").'
                            % (iface, after.get('current_network_interface') or ''))
            state.cycle.update(state='error', error='qBittorrent did not accept the network interface',
                               in_sync=False)
            return False
        state.warned.discard('iface_rejected')

        # Everything requested was accepted from here on.
        if changes:
            parts = []
            if 'listen_port' in changes:
                parts.append('listen_port %d -> %d' % (old_port, port))
            if 'current_network_interface' in changes:
                parts.append('network interface "%s" -> "%s"' % (current_iface, iface))
            log.log(OK_LEVEL, 'Updated qBittorrent: %s', ', '.join(parts))
        else:
            where = ' via %s' % iface if iface else ''
            log.log(OK_LEVEL, 'qBittorrent already listens on %d%s; nothing to do.', port, where)
        if cfg.get('last_applied_port') != port:
            cfg['last_applied_port'] = port
            persist_last_applied(config_path, port)

        if cfg['manage_interface'] and iface is None:
            # The port is applied, but the cycle is not in sync: status reports the same thing.
            state.cycle.update(state='iface_missing', in_sync=False,
                               error='Could not find the VPN tunnel interface (%s); the qBittorrent '
                                     'network interface was not changed.' % TUNNEL_EXAMPLE)
            return False
        state.cycle.update(state='in_sync', in_sync=True)
        return True

    except QbtBanned as exc:
        state.cycle.update(state='qbt_banned', error=str(exc))
        state.ban_until = time.time() + BAN_BACKOFF_SECONDS
        log.error('%s', exc)
    except QbtAuthError as exc:
        state.cycle.update(state='auth_failed', error=str(exc))
        state.auth_failed_stamp = _config_stamp(config_path)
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
    signature = json.dumps(data, sort_keys=True)
    now = time.time() if now is None else now
    if (not force and signature == state.status_signature
            and now - state.status_written_at < STATUS_WRITE_SECONDS):
        return
    data['updatedUtc'] = _iso(now)
    try:
        atomic_write(path, json.dumps(data, indent=2) + '\n')
        state.status_signature = signature
        state.status_written_at = now
    except OSError:
        pass


def run_hook(cfg, old_port, new_port):
    """Run the program named in on_port_change after qBittorrent accepted a new port.
    The details arrive in environment variables: PPS_EVENT, PPS_NEW_PORT, PPS_OLD_PORT, PPS_VERSION."""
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
    env = dict(os.environ, PPS_EVENT='port_changed', PPS_NEW_PORT=str(new_port),
               PPS_OLD_PORT=str(old_port), PPS_VERSION=__version__)
    env.pop('PROTONPORTSYNC_PASSWORD', None)      # setup-time secret: never handed to user programs
    try:
        # A new session gives the hook its own process group, so a timeout can stop its children too.
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        log.warning('on_port_change: could not run %s - %s', raw, exc)
        return
    try:
        code = proc.wait(timeout=HOOK_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait()
        log.warning('on_port_change: %s did not finish within %d seconds and was stopped.', raw, HOOK_TIMEOUT)
        return
    if code != 0:
        log.warning('on_port_change: %s exited with code %d.', raw, code)
    else:
        log.info('on_port_change: ran %s.', raw)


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
        return max(PORT_CHECK_MIN_MINUTES, int(cfg.get('port_check_minutes') or PORT_CHECK_DEFAULT_MINUTES))
    except (TypeError, ValueError):
        return PORT_CHECK_DEFAULT_MINUTES


def port_check_if_due(cfg, state, now=None):
    """Optional internet check of the forwarded port. Warns only, never changes anything.
    Starts 2 minutes after a new port; "closed" is reported after two closed answers in a row;
    an unreachable check service is never reported as closed."""
    if not cfg.get('port_check'):
        return
    cyc = state.cycle
    if not cyc or not cyc['in_sync'] or not cyc['forwarded_port']:
        state.port_closed_count = 0
        return
    now = time.time() if now is None else now
    port = int(cyc['forwarded_port'])
    if state.port_checked_port != port:
        state.port_checked_port = port
        state.port_reachable = None
        state.port_closed_count = 0
        state.next_port_check = now + PORT_CHECK_FIRST_SECONDS
    if state.next_port_check is None:
        state.next_port_check = now + PORT_CHECK_FIRST_SECONDS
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
        if state.port_closed_count >= 2:
            state.port_reachable = False
            log.warning('Port %d looks CLOSED from the internet. Check that qBittorrent is running and not '
                        'blocked by a firewall, and that you are on a P2P server with port forwarding on.', port)
            state.next_port_check = now + PORT_CHECK_CLOSED_RETRY_SECONDS   # look again soon so the status recovers quickly
        else:
            state.next_port_check = now + PORT_CHECK_FIRST_SECONDS
    else:
        log.info('Port check service gave no usable answer; will try again later.')


def auth_failure_recorded(config_path):
    """(True, message) when status.json (written by the service) records a rejected password and
    config.json has not changed since. Then `status` must not try a fresh login: five bad logins ban the IP."""
    path = status_path(config_path)
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        status_mtime = os.stat(path).st_mtime
        config_mtime = os.stat(config_path).st_mtime
    except (OSError, ValueError):
        return False, ''
    if not isinstance(data, dict) or data.get('state') != 'auth_failed' or config_mtime > status_mtime:
        return False, ''
    return True, str(data.get('lastError') or 'qBittorrent rejected the username or password.')


def gather_snapshot(cfg, config_path=None):
    """Everything `status` and `support-bundle` report on (talks to the VPN gateway and qBittorrent)."""
    config_path = config_path or default_config_path()
    snap = {'version': __version__, 'webui_url': cfg['webui_url'], 'vpn_ip': get_public_ip(cfg),
            'udp': None, 'tcp': None, 'port': None, 'vpn_iface': None,
            'manage_interface': bool(cfg.get('manage_interface')),
            'qbt_ok': False, 'qbt_error': '', 'qbt_error_kind': '', 'qbt_port': None, 'qbt_iface': '',
            'random_port': False, 'upnp': False, 'in_sync': False, 'port_reachable': None}
    if snap['vpn_ip']:
        look = lookup_forwarded_port(cfg)
        snap['udp'], snap['tcp'], snap['port'] = look.udp, look.tcp, look.port
    snap['vpn_iface'] = detect_vpn_interface(cfg['nat_pmp_gateway'])
    try:
        recorded, message = auth_failure_recorded(config_path)
        if recorded:
            raise QbtAuthError(message)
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


_URL = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://)([^\s'\"<>]+)")     # the whole URL, path and query included
_IPV6 = re.compile(r'(?<![0-9A-Za-z:])((?:[0-9A-Fa-f]{0,4}:){2,7}(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9A-Fa-f]{0,4}))'
                   r'(?:%[0-9A-Za-z_.-]{1,64})?(?![0-9A-Za-z:]|\.\d)')
_LOOPBACK_V6 = ipaddress.IPv6Address('::1')


def _is_local_host(host):
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_URL_TRAILING = '.,;:)]'    # punctuation that ends a sentence or a bracket, not a URL


def _mask_url(match):
    """Keep scheme, port and (for a local host) the host; drop user name, password, path, query and
    fragment, and any remote host. Never raises: a URL that cannot be parsed is replaced as a whole."""
    scheme, token = match.group(1), match.group(2)
    core = token
    while core and core[-1] in _URL_TRAILING:    # 'http://127.0.0.1:8080.' -> the full stop is not the port
        if core[-1] == ']' and '[' in core:      # keep the brackets of an IPv6 literal: http://[::1]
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
    return scheme + '(remote-host)' + suffix + trail


def _mask_ipv6(match):
    core = match.group(1)
    if not any(core.split(':')):
        return match.group(0)                    # a bare '::' (as in 'a :: b') has no address in it
    try:
        ip = ipaddress.IPv6Address(core)
    except ValueError:
        return match.group(0)                    # not an address (e.g. a clock time): leave it alone
    return match.group(0) if ip == _LOOPBACK_V6 else '(ipv6)'


def mask_text(text):
    """Mask what should not be shared: URL user names and passwords, non-local WebUI hosts,
    IPv6 addresses (except ::1), public IPv4 addresses and the home folder path."""
    text = _URL.sub(_mask_url, str(text or ''))
    text = _IPV6.sub(_mask_ipv6, text)
    text = _IPV4.sub(_mask_ip, text)
    home = os.path.expanduser('~')
    if home and len(home) > 1:
        text = text.replace(home, '~')
    return text


def masked_config(cfg):
    copy = dict(cfg)
    copy['username'] = '(set)' if copy.get('username') else ''
    copy['webui_url'] = mask_text(copy.get('webui_url', ''))
    return mask_text(json.dumps(copy, indent=2, sort_keys=True))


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
    return mask_text('\n'.join(lines) + '\n')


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
        entries.append(('status.json', mask_text(status)))
    names = ['ProtonPortSync.log', 'ProtonPortSync.log.1'] + list(EXTRA_LOG_NAMES)
    for name in names:
        text = _tail(os.path.join(log_dir(), name))
        if text is not None:
            entries.append((name, mask_text(text)))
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
    print('Public IP addresses and your home folder path are removed. Look inside before sharing,')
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


class PrivateRotatingHandler(logging.handlers.RotatingFileHandler):
    """Rotating log whose file (including the one created after a rollover) is mode 0600."""

    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.chmod(self.baseFilename, 0o600)    # a file created by an older version may be wider
        except OSError:
            pass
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
        fh = PrivateRotatingHandler(os.path.join(log_dir(), 'ProtonPortSync.log'),
                                    maxBytes=LOG_MAX_BYTES, backupCount=1, encoding='utf-8')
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
        # O_RDWR|O_CREAT without O_TRUNC: open(..., 'w') would empty the file while another process holds it.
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
    """Let go of the single-instance lock so a service started later can take it."""
    global _lock_handle
    if _lock_handle is not None:
        _lock_handle.close()
        _lock_handle = None


# --------------------------------------------------------------------------- commands

def cmd_once(args):
    setup_logging(quiet=False)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(exc)
        return 1
    if not getattr(args, 'after_setup', False):
        # A password that qBittorrent rejected is not tried again until the settings change (five bad
        # logins ban the IP). setup sets after_setup: it has just saved the password it is testing.
        recorded, message = auth_failure_recorded(args.config)
        if recorded:
            log.error('%s Not retrying until the configuration changes - run "setup" again.', message)
            return 1
    try:
        owned = acquire_lock()
    except LockError as exc:
        log.warning('%s; continuing without the single-instance lock.', exc)
        owned = False
    else:
        if not owned:
            # The service is running. The one-off sync still goes ahead; both writers use atomic writes.
            log.info('The background service is running; doing a one-off sync alongside it.')
    log.info('Running single sync cycle (version %s).', __version__)
    state = State()
    try:
        ok = sync_cycle(cfg, state, args.config)
        write_status(cfg, state, status_path(args.config), force=True)
    finally:
        if owned:
            release_lock()        # released before returning: setup may start the service right after this
    return 0 if ok else 1


def _interval(args, cfg):
    """Seconds between cycles: the --interval option if given, else interval_seconds from the settings."""
    try:
        seconds = int(args.interval or cfg['interval_seconds'])
    except (TypeError, ValueError):
        seconds = DEFAULTS['interval_seconds']
    return max(MIN_INTERVAL_SECONDS, seconds)


def cmd_run(args):
    setup_logging(quiet=not sys.stdout.isatty())
    try:
        locked = acquire_lock()
    except LockError as exc:
        log.error('%s', exc)
        print(exc, file=sys.stderr)
        return 1
    if not locked:
        # Exit 75 (EX_TEMPFAIL), not 0: launchd restarts a service that exits non-zero, after ThrottleInterval.
        log.error('ProtonPortSync is already running in the background (the service holds the lock), so this '
                  'run was not started. Exiting with code %d; the running service is not affected.', EX_TEMPFAIL)
        return EX_TEMPFAIL
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error('%s', exc)
        print(exc)
        return 1
    log.info('ProtonPortSync %s started (interval %ds, WebUI %s).', __version__,
             _interval(args, cfg), cfg['webui_url'])
    state = State()
    last_heartbeat = time.time()
    while True:
        try:
            cfg = load_config(args.config)    # pick up edits (interval too); keep the last good config otherwise
        except ConfigError:
            pass
        interval = _interval(args, cfg)
        try:
            in_sync = sync_cycle(cfg, state, args.config)
        except Exception as exc:               # never let one bad cycle kill the service
            log.error('Unexpected error: %s', exc)
            in_sync = False
            if state.cycle is not None:
                state.cycle.update(state='error', error=str(exc))
        try:
            port_check_if_due(cfg, state)
            write_status(cfg, state, status_path(args.config))
        except Exception as exc:
            log.warning('Status/port-check step failed: %s', exc)
        if time.time() - last_heartbeat >= HEARTBEAT_SECONDS:
            last_heartbeat = time.time()
            log.info('Heartbeat: service alive, %s (port %s)',
                     'in sync' if in_sync else 'NOT in sync', cfg.get('last_applied_port'),
                     extra={'force': True})
        wait = interval
        if state.ban_until > time.time():
            wait = max(30, int(state.ban_until - time.time()))
        time.sleep(wait)


def service_status_line():
    if not is_macos():
        return None
    rc, _ = run_command(['/bin/launchctl', 'print', 'gui/%d/%s' % (os.getuid(), LABEL)])
    return 'installed (launchd)' if rc == 0 else 'not installed'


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


def install_environment():
    """Folder overrides in effect at install time; the service must see the same ones."""
    return {key: os.environ[key] for key in ('PROTONPORTSYNC_HOME', 'PROTONPORTSYNC_LOGDIR')
            if os.environ.get(key)}


def build_plist(python, script, config_path=None, env=None):
    out = os.path.join(log_dir(), 'launchd.log')
    arguments = [python, script]
    if config_path:
        arguments += ['--config', os.path.abspath(config_path)]
    arguments.append('run')
    plist = {
        'Label': LABEL,
        'ProgramArguments': arguments,
        'RunAtLoad': True,
        # Restart after a crash, but not after a clean exit (exit 0 = another instance holds the lock).
        'KeepAlive': {'SuccessfulExit': False},
        'ThrottleInterval': 30,
        'ProcessType': 'Background',
        'StandardOutPath': out,
        'StandardErrorPath': out,
    }
    if env:
        plist['EnvironmentVariables'] = dict(env)
    return plist


def _domain():
    return 'gui/%d' % os.getuid()


def cmd_install(args):
    if not is_macos():
        print('The LaunchAgent can only be installed on macOS.')
        return 1
    try:
        load_config(args.config)
    except ConfigError as exc:
        print(exc)
        return 1
    os.makedirs(support_dir(), exist_ok=True)
    os.makedirs(log_dir(), exist_ok=True)
    # Run from a private copy so deleting/moving the download folder cannot break the service
    # (and macOS privacy rules for Downloads/Desktop do not apply to it).
    dest = os.path.join(support_dir(), 'protonportsync.py')
    if os.path.abspath(__file__) != os.path.abspath(dest):
        shutil.copy2(os.path.abspath(__file__), dest)
    os.chmod(dest, 0o755)
    python = sys.executable or '/usr/bin/python3'
    path = plist_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    custom_config = os.path.abspath(args.config) != os.path.abspath(default_config_path())
    with open(path, 'wb') as fh:
        plistlib.dump(build_plist(python, dest, args.config if custom_config else None,
                                  install_environment()), fh)
    release_lock()                  # the service started below must be able to take the lock
    run_command(['/bin/launchctl', 'bootout', '%s/%s' % (_domain(), LABEL)])   # stop an old copy, ignore errors
    rc, _ = run_command(['/bin/launchctl', 'bootstrap', _domain(), path])
    if rc != 0:
        rc, _ = run_command(['/bin/launchctl', 'load', '-w', path])
    if rc != 0:
        print('Could not start the service with launchctl. Try: launchctl bootstrap %s "%s"' % (_domain(), path))
        return 1
    run_command(['/bin/launchctl', 'kickstart', '-k', '%s/%s' % (_domain(), LABEL)])
    print('Installed. ProtonPortSync %s now starts at login and restarts itself if it stops.' % __version__)
    print('Log file: %s' % os.path.join(log_dir(), 'ProtonPortSync.log'))
    return 0


def cmd_uninstall(args):
    if is_macos():
        run_command(['/bin/launchctl', 'bootout', '%s/%s' % (_domain(), LABEL)])
        if os.path.exists(plist_path()):
            os.remove(plist_path())
    installed = os.path.join(support_dir(), 'protonportsync.py')
    if os.path.exists(installed):
        os.remove(installed)
    if args.purge:
        damaged = False
        try:
            username = load_config(args.config)['username']
        except ConfigError:
            damaged = os.path.exists(args.config)
            username = _raw_username(args.config) if damaged else DEFAULTS['username']
        if is_macos() and username:
            delete_password(username)
        custom = os.path.abspath(args.config)
        plan = [(support_dir(), PURGE_SUPPORT_FILES), (log_dir(), PURGE_LOG_FILES)]
        app_dirs = [os.path.realpath(d) for d in (support_dir(), log_dir())]
        if os.path.realpath(os.path.dirname(custom)) in app_dirs:
            plan.append((os.path.dirname(custom), (os.path.basename(custom), os.path.basename(status_path(custom)))))
        _purge_files(plan)
        print('Removed the service, settings and logs.')
        if damaged and is_macos():
            if username:
                print('The settings file could not be read, so the Keychain entry may still exist. Remove the '
                      'item for account "%s" (service "%s") by hand in Keychain Access.' % (username, KEYCHAIN_SERVICE))
            else:
                print('The settings file could not be read, so its user name is unknown. Remove the "%s" item '
                      'from Keychain Access by hand.' % KEYCHAIN_SERVICE)
        elif is_macos():
            print('Keychain entry removed.')
        for path in (custom, status_path(custom)):
            if os.path.exists(path):
                print('Note: %s was not deleted (it is outside the ProtonPortSync folders). '
                      'Remove it yourself if you no longer need it.' % path)
    else:
        print('Removed the service. Settings and logs were kept (use --purge to delete them too).')
    return 0


def _purge_files(plan):
    """Delete only the known files in each folder, then remove each folder that is left empty.
    A folder must be absolute and must not be / or the home folder; anything else is skipped with a note."""
    home = os.path.realpath(os.path.expanduser('~'))
    folders = []
    for folder, names in plan:
        if not folder or not os.path.isabs(folder):
            print('Skipped %s: the folder path is not absolute.' % folder)
            continue
        real = os.path.realpath(folder)
        if real in (os.path.sep, home):
            print('Skipped %s: it is not a ProtonPortSync folder.' % real)
            continue
        if not os.path.isdir(real):
            continue
        for name in names:
            try:
                os.remove(os.path.join(real, name))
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


def _raw_username(path):
    """Best effort: the user name from a settings file that cannot be loaded, even when its JSON is damaged."""
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            text = fh.read()
    except OSError:
        return None
    try:
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get('username'), str):
            return data['username']
    except ValueError:
        pass
    match = re.search(r'"username"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    return match.group(1) if match else None


def _ask(prompt, default=''):
    answer = input('%s%s: ' % (prompt, ' [%s]' % default if default else '')).strip()
    return answer or default


def _yes(prompt, default=True):
    answer = input('%s [%s]: ' % (prompt, 'Y/n' if default else 'y/N')).strip().lower()
    if not answer:
        return default
    return answer in ('y', 'yes')


def cmd_setup(args):
    setup_logging(quiet=True)
    interactive = sys.stdin.isatty()
    try:
        cfg = load_config(args.config)      # already merged with DEFAULTS
    except ConfigError:
        cfg = dict(DEFAULTS)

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
        print('Every %d minutes ProtonPortSync can ask a public web service (portcheck.transmissionbt.com)'
              % port_check_minutes(cfg))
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
    if is_macos():
        try:
            stored = store_password(cfg['username'], password)
        except KeychainError as exc:
            print(exc)
            return 1
        if stored:
            print('Password stored in the macOS Keychain.')
        else:
            print('Could not write to the Keychain. Aborting so no password is left unprotected.')
            return 1
    else:
        print('Not macOS: set PROTONPORTSYNC_PASSWORD in the environment of the service.')
    save_config(args.config, cfg)
    print('Saved to %s' % args.config)

    print('\n== First sync')
    args.after_setup = True       # a password was just saved: try it even if an earlier one was rejected
    previous = os.environ.get('PROTONPORTSYNC_PASSWORD')
    os.environ['PROTONPORTSYNC_PASSWORD'] = password
    try:
        cmd_once(args)
    finally:
        if previous is None:
            os.environ.pop('PROTONPORTSYNC_PASSWORD', None)
        else:
            os.environ['PROTONPORTSYNC_PASSWORD'] = previous
    release_lock()                # the service may be started next: this process must not hold the lock

    want_install = args.install or (interactive and not args.no_install and
                                    _yes('\nStart automatically at login?', True))
    if want_install:
        return cmd_install(args)
    print('\nDone. Run "python3 protonportsync.py status" to check, or "install" to start at login.')
    return 0


def cmd_version(_args):
    print('ProtonPortSync for macOS %s' % __version__)
    return 0


def cmd_print_plist(args):
    custom_config = os.path.abspath(args.config) != os.path.abspath(default_config_path())
    sys.stdout.write(plistlib.dumps(build_plist(sys.executable or '/usr/bin/python3',
                                                os.path.join(support_dir(), 'protonportsync.py'),
                                                args.config if custom_config else None,
                                                install_environment())).decode('utf-8'))
    return 0


class _ConfigAction(argparse.Action):
    """--config. Records in `flag` that it was given (before or after the subcommand), so main() can
    warn when the two differ. The value itself is stored in `dest` as usual."""

    def __init__(self, option_strings, dest, flag, **kwargs):
        self.flag = flag
        super().__init__(option_strings, dest, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, self.flag, values)


def build_parser():
    parser = argparse.ArgumentParser(prog='protonportsync.py',
                                     description='Keep qBittorrent in sync with ProtonVPN port forwarding.')
    parser.add_argument('--config', action=_ConfigAction, flag='_top_config', default=default_config_path(),
                        help='path to config.json')
    sub = parser.add_subparsers(dest='command')

    def add(name, **kwargs):
        # --config is also accepted after the subcommand; SUPPRESS keeps the top-level value when it is not given.
        subparser = sub.add_parser(name, **kwargs)
        subparser.add_argument('--config', action=_ConfigAction, flag='_sub_config', default=argparse.SUPPRESS,
                               help='path to config.json')
        return subparser

    add('status', help='show current state').set_defaults(func=cmd_status)
    add('once', help='run one sync cycle').set_defaults(func=cmd_once)
    run = add('run', help='run in the foreground')
    run.add_argument('--interval', type=int, default=0,
                     help='poll interval in seconds (default: interval_seconds from config (20))')
    run.set_defaults(func=cmd_run)
    add('install', help='install/update the LaunchAgent').set_defaults(func=cmd_install)
    un = add('uninstall', help='remove the LaunchAgent')
    un.add_argument('--purge', action='store_true', help='also delete settings, Keychain entry and logs')
    un.set_defaults(func=cmd_uninstall)
    st = add('setup', help='one-time configuration')
    st.add_argument('--url')
    st.add_argument('--username')
    st.add_argument('--password-stdin', action='store_true', help='read the password from stdin')
    st.add_argument('--no-interface', action='store_true', help='do not manage the qBittorrent network interface')
    st.add_argument('--skip-test', action='store_true')
    st.add_argument('--port-check', action='store_true', help='turn the internet port check on without asking')
    st.add_argument('--no-port-check', action='store_true', help='turn the internet port check off without asking')
    st.add_argument('--install', action='store_true', help='install the LaunchAgent without asking')
    st.add_argument('--no-install', action='store_true', help='do not ask about the LaunchAgent')
    st.set_defaults(func=cmd_setup)
    add('support-bundle', help='zip with checks, log and settings to attach to a bug report').set_defaults(func=cmd_support_bundle)
    sub.add_parser('version', help='print the version').set_defaults(func=cmd_version)
    add('print-plist', help='print the LaunchAgent plist (debug)').set_defaults(func=cmd_print_plist)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    top, sub = vars(args).pop('_top_config', None), vars(args).pop('_sub_config', None)
    if top is not None and sub is not None and os.path.abspath(top) != os.path.abspath(sub):
        print('Warning: --config is given before and after the command with different values (%s and %s). '
              'Using %s.' % (top, sub, sub), file=sys.stderr)
    if not getattr(args, 'func', None):
        parser.print_help()
        return 0
    try:
        return args.func(args) or 0
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
