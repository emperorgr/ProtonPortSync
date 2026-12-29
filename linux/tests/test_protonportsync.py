"""Tests for the Linux ProtonPortSync: parsing, interface detection, the systemd unit, the keyring
(against a fake secret-tool), purge safety, setup, and end-to-end runs of sync_cycle against a mock
qBittorrent WebAPI and a mock ProtonVPN NAT-PMP gateway, all on 127.0.0.1.

    python3 -m unittest discover -s tests -v        (from the linux/ folder)

No test touches a real keyring: setUpModule puts a fake secret-tool first on PATH for the whole module.
The mocks here are shared with test_extras.py, which is identical in the macos/ and linux/ folders.
"""
import contextlib
import http.server
import io
import json
import logging
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import protonportsync as pps  # noqa: E402

ROUTE_PROTON0 = "10.2.0.1 dev proton0 src 10.2.0.2 uid 1000 \\    cache\n"
ROUTE_WG = "10.2.0.1 dev wg0 src 10.2.0.2 uid 1000 \\    cache\n"
ROUTE_ETH0 = "10.2.0.1 via 192.168.1.1 dev eth0 src 192.168.1.20 uid 1000 \\    cache\n"
IP_ADDR = """1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever
2: eth0    inet 192.168.1.20/24 brd 192.168.1.255 scope global eth0\\       valid_lft forever
5: proton0    inet 10.2.0.2/32 scope global proton0\\       valid_lft forever preferred_lft forever
"""
CFG = {'username': 'admin'}

# Test double for libsecret's secret-tool. Values live in $FAKE_KEYRING_DIR, one file per account;
# every call is appended to calls.log, arguments included (never the password, which comes on stdin).
FAKE_SECRET_TOOL = """#!/bin/sh
dir="$FAKE_KEYRING_DIR"
cmd="$1"
shift
account=""
while [ $# -gt 0 ]; do
    if [ "$1" = "account" ]; then account="$2"; fi
    shift
done
echo "$cmd $*" >> "$dir/calls.log"
case "$cmd" in
    store) cat > "$dir/$account" ;;
    lookup) [ -f "$dir/$account" ] || exit 1; cat "$dir/$account" ;;
    clear) rm -f "$dir/$account" ;;
    *) exit 2 ;;
esac
"""

_KEYRING = {}


def setUpModule():
    root = tempfile.mkdtemp(prefix='pps-test-keyring-')
    bindir, store = os.path.join(root, 'bin'), os.path.join(root, 'store')
    os.makedirs(bindir)
    os.makedirs(store)
    tool = os.path.join(bindir, 'secret-tool')
    with open(tool, 'w') as fh:
        fh.write(FAKE_SECRET_TOOL)
    os.chmod(tool, 0o755)
    patcher = mock.patch.dict(os.environ, {'PATH': bindir + os.pathsep + os.environ.get('PATH', ''),
                                           'FAKE_KEYRING_DIR': store})
    patcher.start()
    _KEYRING.update(root=root, store=store, patcher=patcher)


def tearDownModule():
    _KEYRING['patcher'].stop()
    shutil.rmtree(_KEYRING['root'], ignore_errors=True)


def reset_keyring():
    for name in os.listdir(_KEYRING['store']):
        os.remove(os.path.join(_KEYRING['store'], name))


def keyring_calls():
    path = os.path.join(_KEYRING['store'], 'calls.log')
    if not os.path.exists(path):
        return ''
    with open(path) as fh:
        return fh.read()


def patched(testcase, obj, name, value):
    """Replace obj.name for the length of one test. The original comes back even when the test fails."""
    patcher = mock.patch.object(obj, name, value)
    patcher.start()
    testcase.addCleanup(patcher.stop)
    return value


def patched_env(testcase, remove=(), **values):
    """Set or remove environment variables for one test; os.environ is restored exactly afterwards."""
    patcher = mock.patch.dict(os.environ, values)
    patcher.start()
    testcase.addCleanup(patcher.stop)
    for name in remove:
        os.environ.pop(name, None)


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append('%s %s' % (record.levelname, record.getMessage()))

    def has(self, pattern):
        return any(re.search(pattern, line) for line in self.lines)


def capture_logs(testcase):
    """Send the ProtonPortSync logger to a list for one test; handlers, level and propagate go back afterwards."""
    saved = (list(pps.log.handlers), pps.log.level, pps.log.propagate)

    def restore():
        for handler in list(pps.log.handlers):
            pps.log.removeHandler(handler)
            if handler not in saved[0]:
                handler.close()
        for handler in saved[0]:
            pps.log.addHandler(handler)
        pps.log.setLevel(saved[1])
        pps.log.propagate = saved[2]

    testcase.addCleanup(restore)
    for handler in list(pps.log.handlers):
        pps.log.removeHandler(handler)
    capture = Capture()
    pps.log.addHandler(capture)
    pps.log.setLevel(logging.DEBUG)
    pps.log.propagate = False
    return capture


def make_sysfs(root):
    """A fake /sys/class/net: proton0 + wg0 (WireGuard), tun0 (OpenVPN), tap0, eth0, lo."""
    def add(name, **files):
        base = os.path.join(root, name)
        os.makedirs(base)
        for fname, text in files.items():
            with open(os.path.join(base, fname), 'w') as fh:
                fh.write(text)
    add('proton0', type='65534\n', uevent='DEVTYPE=wireguard\n')
    add('wg0', type='65534\n', uevent='DEVTYPE=wireguard\n')
    add('tun0', type='65534\n', tun_flags='0x1002\n')
    add('tap0', type='1\n', tun_flags='0x1002\n')
    add('eth0', type='1\n', uevent='DEVTYPE=\n')
    add('lo', type='772\n')


def natpmp_reply(opcode, internal=1, external=44139, lifetime=60, version=0, result=0):
    """A NAT-PMP answer to a map request (opcode 1 = UDP, 2 = TCP), built field by field."""
    return struct.pack('!BBHIHHI', version, 128 + opcode, result, 1000, internal, external, lifetime)


def natpmp_refusal(opcode, result=2):
    """The 8-byte NAT-PMP error answer: the gateway refused the request with this result code."""
    return struct.pack('!BBHI', 0, 128 + opcode, result, 1000)


class MockGateway(threading.Thread):
    """ProtonVPN NAT-PMP stand-in on 127.0.0.1. Address (opcode 0) and map requests (1, 2) get normal
    answers. `canned` replaces the answer for an opcode with the given bytes, or silences it (None)."""

    def __init__(self, port_udp=44139, port_tcp=None):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.port_udp = port_udp
        self.port_tcp = port_tcp if port_tcp is not None else port_udp
        self.requests = []
        self.canned = {}
        self.stop = False

    def run(self):
        while not self.stop:
            try:
                data, addr = self.sock.recvfrom(64)
            except socket.timeout:
                continue
            except OSError:
                return
            opcode = data[1]
            self.requests.append(data)
            if opcode in self.canned:
                reply = self.canned[opcode]
            elif opcode == pps.OP_ADDRESS:
                reply = struct.pack('!BBHI', 0, 128, 0, 1000) + socket.inet_aton('203.0.113.47')
            else:
                _v, _o, _r, internal, _sug, _life = struct.unpack('!BBHHHI', data[:12])
                external = self.port_udp if opcode == pps.OP_UDP else self.port_tcp
                reply = natpmp_reply(opcode, internal, external)
            if reply is not None:
                self.sock.sendto(reply, addr)

    def close(self):
        self.stop = True
        self.sock.close()


class MockQbt:
    """qBittorrent WebAPI v2 stand-in: cookie login, preferences, setPreferences. Switches:
    ban (every login answers 403 'banned'), legacy_fails (a wrong password answers 200 'Fails.'
    as older releases did), expire_next (the next preferences read gets a 403, as after a session
    timeout), reject_keys (setPreferences keys that are answered OK but not applied)."""

    def __init__(self):
        self.prefs = {'listen_port': 51274, 'random_port': False, 'upnp': False,
                      'current_network_interface': '', 'current_interface_address': ''}
        self.logins = 0            # successful logins
        self.login_attempts = 0    # every login request
        self.failed_logins = 0
        self.set_calls = []
        self.ban = False
        self.legacy_fails = False
        self.expire_next = False
        self.reject_keys = set()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body='', headers=None):
                data = body.encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _authed(self):
                return 'SID=abc123' in (self.headers.get('Cookie') or '')

            def _form(self):
                n = int(self.headers.get('Content-Length') or 0)
                return dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))

            def do_GET(self):
                if self.path.startswith('/api/v2/app/version'):
                    return self._send(200, 'v5.2.3') if self._authed() else self._send(403, 'Forbidden')
                if self.path.startswith('/api/v2/app/preferences'):
                    if not self._authed():
                        return self._send(403, 'Forbidden')
                    if outer.expire_next:
                        outer.expire_next = False
                        return self._send(403, 'Forbidden')
                    return self._send(200, json.dumps(outer.prefs), {'Content-Type': 'application/json'})
                self._send(404)

            def do_POST(self):
                form = self._form()
                if self.path.startswith('/api/v2/auth/login'):
                    outer.login_attempts += 1
                    if outer.ban:
                        return self._send(403, 'Your IP address has been banned after too many failed '
                                               'authentication attempts.')
                    if form.get('username') == 'admin' and form.get('password') == 'secret':
                        outer.logins += 1
                        return self._send(200, '', {'Set-Cookie': 'SID=abc123; path=/'})
                    outer.failed_logins += 1
                    if outer.legacy_fails:
                        return self._send(200, 'Fails.')
                    return self._send(401, 'Fails.')
                if self.path.startswith('/api/v2/app/setPreferences'):
                    if not self._authed():
                        return self._send(403, 'Forbidden')
                    changes = json.loads(form['json'])
                    outer.set_calls.append(changes)
                    outer.prefs.update({k: v for k, v in changes.items() if k not in outer.reject_keys})
                    return self._send(200)
                self._send(404)

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ParsingTests(unittest.TestCase):
    def test_request_packets(self):
        self.assertEqual(pps.build_request(pps.OP_ADDRESS), b'\x00\x00')
        pkt = pps.build_request(pps.OP_UDP, 1, 0, 60)
        self.assertEqual(len(pkt), 12)
        self.assertEqual(struct.unpack('!BBHHHI', pkt), (0, 1, 0, 1, 0, 60))

    def test_response_parsing(self):
        reply = struct.pack('!BBHIHHI', 0, 129, 0, 5, 1, 53186, 60)
        self.assertEqual(pps.parse_response(reply, pps.OP_UDP), (1, 53186, 60))
        addr = struct.pack('!BBHI', 0, 128, 0, 5) + socket.inet_aton('1.2.3.4')
        self.assertEqual(pps.parse_response(addr, pps.OP_ADDRESS), '1.2.3.4')
        self.assertIsNone(pps.parse_response(b'\x00\x81', pps.OP_UDP))
        self.assertIsNone(pps.parse_response(reply, pps.OP_TCP))      # wrong opcode
        with self.assertRaises(pps.NatPmpError):
            pps.parse_response(struct.pack('!BBHI', 0, 129, 2, 5) + b'\x00' * 8, pps.OP_UDP)

    def test_route_dev(self):
        self.assertEqual(pps.parse_route_dev(ROUTE_PROTON0), 'proton0')
        self.assertEqual(pps.parse_route_dev(ROUTE_ETH0), 'eth0')
        self.assertIsNone(pps.parse_route_dev('RTNETLINK answers: Network is unreachable'))

    def test_is_tunnel_interface(self):
        with tempfile.TemporaryDirectory() as root:
            make_sysfs(root)
            for name in ('proton0', 'wg0', 'tun0', 'tap0'):
                self.assertTrue(pps.is_tunnel_interface(name, root), name)
            for name in ('eth0', 'lo', 'missing0', '', '../etc'):
                self.assertFalse(pps.is_tunnel_interface(name, root), name)

    def test_detect_interface(self):
        with tempfile.TemporaryDirectory() as root:
            make_sysfs(root)
            self.assertEqual(pps.detect_vpn_interface('10.2.0.1', lambda a: (0, ROUTE_PROTON0), root), 'proton0')
            self.assertEqual(pps.detect_vpn_interface('10.2.0.1', lambda a: (0, ROUTE_WG), root), 'wg0')
            # VPN down: traffic to the gateway goes over the normal card -> never bind to that
            self.assertIsNone(pps.detect_vpn_interface('10.2.0.1', lambda a: (0, ROUTE_ETH0), root))

    def test_detect_interface_ip_addr_fallback(self):
        def runner(args):
            return (1, '') if 'route' in args else (0, IP_ADDR)
        with tempfile.TemporaryDirectory() as root:
            make_sysfs(root)
            self.assertEqual(pps.detect_vpn_interface('10.2.0.1', runner, root), 'proton0')
            self.assertIsNone(pps.parse_ip_addr_vpn(IP_ADDR, '172.16.', root))
            self.assertIsNone(pps.detect_vpn_interface('10.2.0.1', lambda a: (127, ''), root))   # no `ip` at all

    def test_paths_follow_xdg(self):
        patched_env(self, remove=('PROTONPORTSYNC_HOME', 'PROTONPORTSYNC_LOGDIR'),
                    XDG_CONFIG_HOME='/x/cfg', XDG_DATA_HOME='/x/data', XDG_STATE_HOME='/x/state')
        self.assertEqual(pps.default_config_path(), '/x/cfg/protonportsync/config.json')
        self.assertEqual(pps.support_dir(), '/x/data/protonportsync')
        self.assertEqual(pps.log_dir(), '/x/state/protonportsync')
        self.assertEqual(pps.unit_path(), '/x/cfg/systemd/user/protonportsync.service')


class UnitTests(unittest.TestCase):
    def test_systemd_unit(self):
        unit = pps.build_unit('/usr/bin/python3', '/home/me/My Apps/protonportsync.py', '/home/me/.config/x/config.json')
        self.assertIn('ExecStart="/usr/bin/python3" "/home/me/My Apps/protonportsync.py" '
                      '--config "/home/me/.config/x/config.json" run', unit)
        self.assertIn('Restart=on-failure', unit)
        self.assertIn('RestartSec=%d' % pps.RESTART_SECONDS, unit)
        self.assertNotIn('Restart=always', unit)
        self.assertIn('WantedBy=default.target', unit)

    def test_unit_escapes_percent_and_dollar(self):
        unit = pps.build_unit('/usr/bin/python3', '/srv/100%$HOME/pps.py', '/cfg/a$b/config.json',
                              {'PROTONPORTSYNC_HOME': '/x/%h$y'})
        self.assertIn('ExecStart="/usr/bin/python3" "/srv/100%%$$HOME/pps.py" --config "/cfg/a$$b/config.json" run',
                      unit)
        self.assertIn('Environment="PROTONPORTSYNC_HOME=/x/%%h$$y"', unit)
        self.assertNotIn('100%$HOME', unit)

    def test_unit_quotes_backslash_and_quote(self):
        self.assertEqual(pps._quote_unit('a"b\\c'), '"a\\"b\\\\c"')


class PasswordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patched_env(self, remove=('PROTONPORTSYNC_PASSWORD',), PROTONPORTSYNC_HOME=self.tmp.name)
        reset_keyring()

    def test_password_file_is_private_and_read_back(self):
        pps.store_password_file('p@ss w0rd')
        self.assertEqual(os.stat(pps.password_file()).st_mode & 0o777, 0o600)
        self.assertEqual(pps.get_password(CFG), 'p@ss w0rd')

    def test_keyring_store_and_lookup(self):
        self.assertTrue(pps.keyring_available())
        self.assertTrue(pps.store_password_keyring('admin', 'kp@ss w0rd'))
        self.assertEqual(pps.get_password(CFG), 'kp@ss w0rd')

    def test_password_never_goes_on_the_command_line(self):
        self.assertTrue(pps.store_password_keyring('admin', 'argv-canary-7731'))
        calls = keyring_calls()
        self.assertIn('store', calls)
        self.assertIn('lookup', calls)
        self.assertNotIn('argv-canary-7731', calls)

    def test_lookup_is_per_account(self):
        pps.store_password_keyring('alice', 'a-pw')
        with self.assertRaises(pps.ConfigError):
            pps.get_password({'username': 'bob'})

    def test_precedence_env_then_file_then_keyring(self):
        pps.store_password_keyring('admin', 'from-keyring')
        pps.store_password_file('from-file')
        os.environ['PROTONPORTSYNC_PASSWORD'] = 'from-env'
        self.assertEqual(pps.get_password(CFG), 'from-env')
        del os.environ['PROTONPORTSYNC_PASSWORD']
        self.assertEqual(pps.get_password(CFG), 'from-file')
        os.remove(pps.password_file())
        self.assertEqual(pps.get_password(CFG), 'from-keyring')

    def test_delete_password_clears_keyring_and_file(self):
        pps.store_password_keyring('admin', 'k')
        pps.store_password_file('f')
        pps.delete_password('admin')
        self.assertIn('clear', keyring_calls())
        self.assertFalse(os.path.exists(pps.password_file()))
        with self.assertRaises(pps.ConfigError):
            pps.get_password(CFG)


class PurgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, 'home')
        os.makedirs(self.home)
        patched_env(self, HOME=self.home)

    def purge(self, plan):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            pps._purge_files(plan)
        return buf.getvalue()

    @staticmethod
    def touch(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as fh:
            fh.write('x')

    def test_only_known_files_are_removed(self):
        folder = os.path.join(self.tmp.name, 'pps')
        for name in ('config.json', 'password', 'notes.txt'):
            self.touch(os.path.join(folder, name))
        out = self.purge([(folder, ('config.json', 'password'))])
        self.assertFalse(os.path.exists(os.path.join(folder, 'config.json')))
        self.assertFalse(os.path.exists(os.path.join(folder, 'password')))
        self.assertTrue(os.path.exists(os.path.join(folder, 'notes.txt')))
        self.assertIn('Kept', out)

    def test_empty_folder_is_removed(self):
        folder = os.path.join(self.tmp.name, 'pps')
        self.touch(os.path.join(folder, 'config.json'))
        self.purge([(folder, ('config.json',))])
        self.assertFalse(os.path.exists(folder))

    def test_unsafe_folders_are_refused(self):
        keep = os.path.join(self.home, 'keep.txt')
        self.touch(keep)
        out = self.purge([('/', ('keep.txt',)), (self.home, ('keep.txt',)), ('relative/dir', ('keep.txt',))])
        self.assertTrue(os.path.exists(keep))
        self.assertTrue(os.path.isdir(self.home))
        self.assertIn('Skipped', out)


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patched_env(self, PROTONPORTSYNC_HOME=self.tmp.name, PROTONPORTSYNC_PASSWORD='secret')
        patched(self, sys, 'stdin', io.StringIO(''))      # not a terminal: setup must never prompt
        patched(self, pps, 'NATPMP_TIMEOUT', 0.3)
        patched(self, pps, 'NATPMP_TRIES', 1)
        capture_logs(self)                                  # setup_logging() swaps the handlers; put them back
        self.config = os.path.join(self.tmp.name, 'config.json')
        reset_keyring()

    def run_setup(self, argv):
        args = pps.build_parser().parse_args(['setup', '--config', self.config] + argv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = args.func(args)
        return code, buf.getvalue()

    def test_noninteractive_setup_without_keyring_or_password_file_aborts(self):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        patched_env(self, PATH=empty.name)                  # no secret-tool anywhere on PATH
        code, out = self.run_setup(['--url', 'http://127.0.0.1:9', '--username', 'admin', '--skip-test'])
        self.assertEqual(code, 1)
        self.assertIn('Aborted', out)
        self.assertFalse(os.path.exists(self.config))
        self.assertFalse(os.path.exists(pps.password_file()))

    def test_noninteractive_setup_with_password_file_saves_and_syncs(self):
        gw = MockGateway()
        gw.start()
        self.addCleanup(gw.close)
        qbt = MockQbt()
        self.addCleanup(qbt.close)
        pps.save_config(self.config, dict(pps.DEFAULTS, nat_pmp_gateway='127.0.0.1', nat_pmp_port=gw.port))
        code, _out = self.run_setup(['--url', 'http://127.0.0.1:%d' % qbt.port, '--username', 'admin',
                                     '--password-file', '--no-interface', '--no-port-check', '--no-install'])
        self.assertEqual(code, 0)
        self.assertEqual(os.stat(pps.password_file()).st_mode & 0o777, 0o600)
        with open(pps.password_file()) as fh:
            self.assertEqual(fh.read(), 'secret\n')
        self.assertNotIn('store', keyring_calls())         # the keyring was not used
        self.assertEqual(qbt.prefs['listen_port'], 44139)  # the first sync ran


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patched_env(self, PROTONPORTSYNC_HOME=self.tmp.name, PROTONPORTSYNC_PASSWORD='secret')
        patched(self, pps, 'NATPMP_TIMEOUT', 0.3)
        patched(self, pps, 'NATPMP_TRIES', 1)
        self.gw = MockGateway()
        self.gw.start()
        self.addCleanup(self.gw.close)
        self.qbt = MockQbt()
        self.addCleanup(self.qbt.close)
        self.config_path = os.path.join(self.tmp.name, 'config.json')
        self.cfg = dict(pps.DEFAULTS, webui_url='http://127.0.0.1:%d' % self.qbt.port,
                        nat_pmp_gateway='127.0.0.1', nat_pmp_port=self.gw.port)
        pps.save_config(self.config_path, self.cfg)
        self.sysfs = tempfile.TemporaryDirectory()
        self.addCleanup(self.sysfs.cleanup)
        make_sysfs(self.sysfs.name)
        patched(self, pps, 'SYSFS_NET', self.sysfs.name)
        self.route = ROUTE_PROTON0
        patched(self, pps, 'run_command', lambda args, timeout=10, input_text=None: (0, self.route))
        self.capture = capture_logs(self)
        self.state = pps.State()

    def cycle(self):
        return pps.sync_cycle(self.cfg, self.state, self.config_path)

    def test_first_sync_sets_port_and_interface_in_one_call(self):
        self.assertTrue(self.cycle())
        self.assertEqual(self.qbt.prefs['listen_port'], 44139)
        self.assertEqual(self.qbt.prefs['current_network_interface'], 'proton0')
        self.assertEqual(len(self.qbt.set_calls), 1)
        self.assertEqual(self.gw.requests[0][1], 1)       # first map request is UDP (opcode 1)
        self.assertEqual(struct.unpack('!HH', self.gw.requests[0][4:8]), (1, 0))   # internal 1, suggest 0
        self.assertEqual(pps.load_config(self.config_path)['last_applied_port'], 44139)

    def test_idempotent(self):
        self.cycle()
        self.assertTrue(self.cycle())
        self.assertEqual(len(self.qbt.set_calls), 1)
        self.assertEqual(self.qbt.logins, 1)              # session is reused

    def test_new_port_and_new_interface_after_reconnect(self):
        self.cycle()
        self.gw.port_udp = self.gw.port_tcp = 51820
        self.route = ROUTE_WG
        self.qbt.prefs['current_interface_address'] = '10.2.0.2'
        self.assertTrue(self.cycle())
        self.assertEqual(self.qbt.prefs['listen_port'], 51820)
        self.assertEqual(self.qbt.prefs['current_network_interface'], 'wg0')
        self.assertEqual(self.qbt.prefs['current_interface_address'], '')   # stale bound address cleared

    def test_vpn_down_changes_nothing_and_never_unbinds(self):
        self.cycle()
        self.gw.close()                                   # gateway stops answering
        self.route = ROUTE_ETH0
        self.assertFalse(self.cycle())
        self.assertEqual(self.qbt.prefs['listen_port'], 44139)
        self.assertEqual(self.qbt.prefs['current_network_interface'], 'proton0')

    def test_tunnel_not_found_keeps_interface_but_syncs_port(self):
        self.route = ROUTE_ETH0
        # The port is applied, but the cycle is not in sync. This script reports True here (macOS reports False).
        self.assertTrue(self.cycle())
        self.assertEqual(self.qbt.prefs['listen_port'], 44139)
        self.assertEqual(self.qbt.prefs['current_network_interface'], '')
        self.assertEqual(self.state.cycle['state'], 'iface_missing')
        self.assertFalse(self.state.cycle['in_sync'])

    def test_mismatched_tcp_udp_ports_are_rejected(self):
        self.gw.port_tcp = 44140
        self.assertFalse(self.cycle())
        self.assertEqual(self.qbt.set_calls, [])

    def test_manage_interface_off(self):
        self.cfg['manage_interface'] = False
        self.assertTrue(self.cycle())
        self.assertEqual(self.qbt.prefs['current_network_interface'], '')

    def test_wrong_password_is_tried_once_until_config_changes(self):
        os.environ['PROTONPORTSYNC_PASSWORD'] = 'wrong'
        self.assertFalse(self.cycle())
        self.assertFalse(self.cycle())
        self.assertFalse(self.cycle())
        self.assertEqual(self.qbt.failed_logins, 1)       # no retry storm -> no IP ban
        os.environ['PROTONPORTSYNC_PASSWORD'] = 'secret'
        time.sleep(0.05)
        os.utime(self.config_path, (time.time() + 5, time.time() + 5))   # config "edited"
        self.assertTrue(self.cycle())

    def test_qbittorrent_not_running(self):
        self.qbt.close()
        self.assertFalse(self.cycle())
        self.assertEqual(self.state.cycle['state'], 'qbt_unreachable')


class LinuxMaskingTests(unittest.TestCase):
    def test_local_webui_url_before_a_full_stop_is_kept(self):
        self.assertIn('127.0.0.1:8080', pps.mask_text('Cannot reach qBittorrent at http://127.0.0.1:8080.'))

    def test_remote_host_is_masked_only_as_a_host(self):
        self.assertIn('qb is the host', pps.mask_text('qb is the host; http://qb:9090/api', 'http://qb:9090'))

    def test_remote_url_without_port_has_no_dangling_colon(self):
        text = pps.masked_config(dict(pps.DEFAULTS, webui_url='http://qb.lan'))
        self.assertIn('"http://(remote-host)"', text)


if __name__ == '__main__':
    unittest.main()
