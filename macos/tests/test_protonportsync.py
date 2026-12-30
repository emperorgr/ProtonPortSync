"""Tests for the macOS ProtonPortSync: parsing and interface detection, plus end-to-end runs of
sync_cycle against a mock qBittorrent WebAPI and a mock ProtonVPN NAT-PMP gateway, all on 127.0.0.1.

    python3 -m unittest discover -s tests -v        (from the macos/ folder)

The mocks here are shared with test_extras.py, which is identical in the macos/ and linux/ folders.
"""
import contextlib
import gc
import http.server
import io
import json
import logging
import os
import re
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import warnings
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import protonportsync as pps  # noqa: E402

ROUTE_UTUN4 = """   route to: 10.2.0.1
destination: 10.2.0.1
    gateway: 10.2.0.1
  interface: utun4
      flags: <UP,HOST,DONE,LLINFO,WASCLONED,IFSCOPE,IFREF>
"""
ROUTE_EN0 = """   route to: 10.2.0.1
destination: default
    gateway: 192.168.1.1
  interface: en0
"""
IFCONFIG = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
utun3: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380
\tinet6 fe80::1%utun3 prefixlen 64 scopeid 0x10
utun6: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1420
\tinet 10.2.0.2 --> 10.2.0.2 netmask 0xffffffff
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.1.20 netmask 0xffffff00 broadcast 192.168.1.255
"""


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


def touch(path, text='x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)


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

    def test_route_interface(self):
        self.assertEqual(pps.parse_route_interface(ROUTE_UTUN4), 'utun4')
        self.assertEqual(pps.parse_route_interface(ROUTE_EN0), 'en0')
        self.assertIsNone(pps.parse_route_interface('route: writing to routing socket: not in table'))

    def test_detect_interface(self):
        self.assertEqual(pps.detect_vpn_interface('10.2.0.1', lambda a: (0, ROUTE_UTUN4)), 'utun4')
        # VPN down: traffic to the gateway goes over the normal interface -> never bind to that
        self.assertIsNone(pps.detect_vpn_interface('10.2.0.1', lambda a: (0, ROUTE_EN0)))

    def test_detect_interface_ifconfig_fallback(self):
        def runner(args):
            return (1, '') if 'route' in args[0] else (0, IFCONFIG)
        self.assertEqual(pps.detect_vpn_interface('10.2.0.1', runner), 'utun6')
        self.assertIsNone(pps.parse_ifconfig_vpn(IFCONFIG, '172.16.'))

    def test_plist(self):
        data = pps.build_plist('/usr/bin/python3', '/x/protonportsync.py')
        self.assertEqual(data['ProgramArguments'], ['/usr/bin/python3', '/x/protonportsync.py', 'run'])
        self.assertTrue(data['RunAtLoad'] and data['KeepAlive'])
        self.assertEqual(data['KeepAlive'], {'SuccessfulExit': False})   # restart after a crash only

    def test_launch_agent_gets_no_password(self):
        home_dir = tempfile.TemporaryDirectory()
        self.addCleanup(home_dir.cleanup)
        home = home_dir.name
        patched_env(self, PROTONPORTSYNC_PASSWORD='s3cret-launchd-check', PROTONPORTSYNC_HOME=home)
        env = pps.install_environment()
        plist = pps.build_plist('/usr/bin/python3', '/x/protonportsync.py', None, env)
        self.assertEqual(env, {'PROTONPORTSYNC_HOME': home})
        self.assertNotIn('s3cret-launchd-check', repr(plist))
        self.assertNotIn('PROTONPORTSYNC_PASSWORD', plist['EnvironmentVariables'])


class MacMaskingTests(unittest.TestCase):
    def test_local_webui_url_before_a_full_stop_is_kept(self):
        self.assertIn('127.0.0.1:8080', pps.mask_text('Cannot reach qBittorrent at http://127.0.0.1:8080.'))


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
        self.route = ROUTE_UTUN4
        patched(self, pps, 'run_command', lambda args, timeout=10: (0, self.route))
        self.capture = capture_logs(self)
        self.state = pps.State()

    def cycle(self):
        return pps.sync_cycle(self.cfg, self.state, self.config_path)

    def test_first_sync_sets_port_and_interface_in_one_call(self):
        self.assertTrue(self.cycle())
        self.assertEqual(self.qbt.prefs['listen_port'], 44139)
        self.assertEqual(self.qbt.prefs['current_network_interface'], 'utun4')
        self.assertEqual(len(self.qbt.set_calls), 1)
        self.assertEqual(self.gw.requests[0][1], 1)       # first map request is UDP (opcode 1)
        self.assertEqual(struct.unpack('!HH', self.gw.requests[0][4:8]), (1, 0))   # internal 1, suggest 0
        self.assertEqual(pps.load_config(self.config_path)['last_applied_port'], 44139)

    def test_idempotent(self):
        self.cycle()
        self.assertTrue(self.cycle())
        self.assertEqual(len(self.qbt.set_calls), 1)
        self.assertEqual(self.qbt.logins, 1)              # session is reused

    def test_new_port_and_new_utun_after_reconnect(self):
        self.cycle()
        self.gw.port_udp = self.gw.port_tcp = 51820
        self.route = ROUTE_UTUN4.replace('utun4', 'utun5')
        self.qbt.prefs['current_interface_address'] = '10.2.0.2'
        self.assertTrue(self.cycle())
        self.assertEqual(self.qbt.prefs['listen_port'], 51820)
        self.assertEqual(self.qbt.prefs['current_network_interface'], 'utun5')
        self.assertEqual(self.qbt.prefs['current_interface_address'], '')   # stale bound address cleared

    def test_vpn_down_changes_nothing_and_never_unbinds(self):
        self.cycle()
        self.gw.close()                                   # gateway stops answering
        self.route = ROUTE_EN0
        self.assertFalse(self.cycle())
        self.assertEqual(self.qbt.prefs['listen_port'], 44139)
        self.assertEqual(self.qbt.prefs['current_network_interface'], 'utun4')

    def test_tunnel_not_found_keeps_interface_but_syncs_port(self):
        self.route = ROUTE_EN0
        # The port is applied, but the cycle is not in sync, so it reports False (Linux reports True here).
        self.assertFalse(self.cycle())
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


class MacSetupLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patched_env(self, PROTONPORTSYNC_HOME=self.tmp.name, PROTONPORTSYNC_PASSWORD='secret')
        patched(self, pps, 'NATPMP_TIMEOUT', 0.3)
        patched(self, pps, 'NATPMP_TRIES', 1)
        patched(self, pps, 'setup_logging', lambda quiet: None)
        capture_logs(self)
        pps.release_lock()
        self.addCleanup(pps.release_lock)
        patched(self, pps, 'is_macos', lambda: True)
        patched(self, pps, 'store_password', lambda username, password: True)
        self.gw = MockGateway()
        self.gw.start()
        self.addCleanup(self.gw.close)
        self.qbt = MockQbt()
        self.addCleanup(self.qbt.close)
        self.config = os.path.join(self.tmp.name, 'config.json')
        pps.save_config(self.config, dict(pps.DEFAULTS, nat_pmp_gateway='127.0.0.1', nat_pmp_port=self.gw.port))

    def test_setup_releases_the_lock_before_the_launch_agent_is_installed(self):
        seen = []

        def fake_install(args):
            seen.append(pps.acquire_lock())         # True only when setup has let go of the lock
            pps.release_lock()
            return 0
        patched(self, pps, 'cmd_install', fake_install)
        args = pps.build_parser().parse_args(
            ['setup', '--config', self.config, '--url', 'http://127.0.0.1:%d' % self.qbt.port, '--username', 'admin',
             '--no-interface', '--no-port-check', '--skip-test', '--install'])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(args.func(args), 0)
        self.assertEqual(seen, [True])
        self.assertEqual(self.qbt.prefs['listen_port'], 44139)      # the first sync ran before the install

    def test_setup_first_sync_logs_in_even_when_a_rejection_is_recorded(self):
        patched(self, sys, 'stdin', io.StringIO(''))
        now = time.time()
        with open(pps.status_path(self.config), 'w', encoding='utf-8') as fh:
            json.dump({'state': 'auth_failed', 'lastError': 'rejected'}, fh)
        os.utime(pps.status_path(self.config), (now + 3600, now + 3600))   # newer than the config setup saves
        args = pps.build_parser().parse_args(
            ['setup', '--config', self.config, '--url', 'http://127.0.0.1:%d' % self.qbt.port, '--username', 'admin',
             '--no-interface', '--no-port-check', '--skip-test', '--no-install'])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(args.func(args), 0)
        self.assertGreaterEqual(self.qbt.login_attempts, 1)

    def test_setup_prompt_quotes_the_configured_port_check_minutes(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        patched(self, sys, 'stdin', Terminal(''))
        patched(self, pps, '_yes', lambda prompt, default=True: False)
        patched(self, pps, '_ask', lambda prompt, default='': default)
        patched(self, pps, 'cmd_once', lambda args: 0)
        pps.save_config(self.config, dict(pps.DEFAULTS, port_check_minutes=17))
        args = pps.build_parser().parse_args(['setup', '--config', self.config, '--skip-test', '--no-install'])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(args.func(args), 0)
        self.assertIn('Every 17 minutes', out.getvalue())

    def test_port_check_prompt_never_promises_less_than_five_minutes(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        patched(self, sys, 'stdin', Terminal(''))
        patched(self, pps, '_yes', lambda prompt, default=True: False)
        patched(self, pps, '_ask', lambda prompt, default='': default)
        patched(self, pps, 'cmd_once', lambda args: 0)
        pps.save_config(self.config, dict(pps.DEFAULTS, port_check_minutes=2))
        args = pps.build_parser().parse_args(['setup', '--config', self.config, '--skip-test', '--no-install'])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            args.func(args)
        self.assertIn('Every 5 minutes', out.getvalue())


class MacLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patched_env(self, PROTONPORTSYNC_HOME=self.tmp.name, PROTONPORTSYNC_PASSWORD='secret')
        patched(self, pps, 'setup_logging', lambda quiet: None)
        self.logs = capture_logs(self)
        pps.release_lock()
        self.addCleanup(pps.release_lock)

    def blocked_home(self):
        """A support folder that cannot be created, because its parent is a plain file."""
        blocker = os.path.join(self.tmp.name, 'blocker')
        with open(blocker, 'w', encoding='utf-8') as fh:
            fh.write('x')
        return os.path.join(blocker, 'sub')

    def test_acquiring_again_in_the_same_process_succeeds_without_a_resource_warning(self):
        self.assertTrue(pps.acquire_lock())
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            self.assertTrue(pps.acquire_lock())
            gc.collect()
        self.assertEqual([w for w in caught if issubclass(w.category, ResourceWarning)], [])

    def test_unwritable_support_folder_raises_lock_error_with_a_clean_message(self):
        patched_env(self, PROTONPORTSYNC_HOME=self.blocked_home())
        with self.assertRaises(pps.LockError) as ctx:
            pps.acquire_lock()
        self.assertIn('Cannot create the lock file', str(ctx.exception))

    def test_run_exits_1_cleanly_when_the_lock_cannot_be_created(self):
        patched_env(self, PROTONPORTSYNC_HOME=self.blocked_home())
        args = pps.build_parser().parse_args(['run', '--config', os.path.join(self.tmp.name, 'config.json')])
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = pps.cmd_run(args)
        self.assertEqual(code, 1)
        self.assertIn('Cannot create the lock file', err.getvalue())

    def test_once_warns_and_carries_on_when_the_lock_cannot_be_created(self):
        patched_env(self, PROTONPORTSYNC_HOME=self.blocked_home())
        config = os.path.join(self.tmp.name, 'config.json')
        pps.save_config(config, dict(pps.DEFAULTS))
        patched(self, pps, 'sync_cycle', lambda cfg, state, path: True)
        patched(self, pps, 'write_status', lambda *args, **kwargs: None)
        args = pps.build_parser().parse_args(['once', '--config', config])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(args.func(args), 0)
        self.assertTrue(self.logs.has('Cannot create the lock file'))


class MacKeychainCacheTests(unittest.TestCase):
    """Keychain lookups go through the real get_password; run_command is replaced, so no Keychain is touched."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patched_env(self, PROTONPORTSYNC_HOME=self.tmp.name, remove=('PROTONPORTSYNC_PASSWORD',))
        patched(self, pps, 'NATPMP_TIMEOUT', 0.3)
        patched(self, pps, 'NATPMP_TRIES', 1)
        patched(self, pps, 'setup_logging', lambda quiet: None)
        capture_logs(self)
        pps.release_lock()
        self.addCleanup(pps.release_lock)
        patched(self, pps, 'is_macos', lambda: True)
        self.keychain = []
        self.keychain_result = (44, '')          # 44 = item not found

        def fake_run(args, timeout=10):
            if list(args[:2]) == ['/usr/bin/security', 'find-generic-password']:
                self.keychain.append(list(args))
                return self.keychain_result
            return (1, '')
        patched(self, pps, 'run_command', fake_run)
        self.gw = MockGateway()
        self.gw.start()
        self.addCleanup(self.gw.close)
        self.qbt = MockQbt()
        self.addCleanup(self.qbt.close)
        self.config_path = os.path.join(self.tmp.name, 'config.json')
        self.cfg = dict(pps.DEFAULTS, webui_url='http://127.0.0.1:%d' % self.qbt.port,
                        nat_pmp_gateway='127.0.0.1', nat_pmp_port=self.gw.port, manage_interface=False)
        pps.save_config(self.config_path, self.cfg)
        self.state = pps.State()

    def cycle(self):
        return pps.sync_cycle(self.cfg, self.state, self.config_path)

    def test_failed_keychain_lookup_is_not_repeated_for_sixty_seconds(self):
        self.assertFalse(self.cycle())
        self.assertFalse(self.cycle())
        self.assertEqual(len(self.keychain), 1)
        self.state.password_failed_until = 0.0            # the window has passed
        self.assertFalse(self.cycle())
        self.assertEqual(len(self.keychain), 2)

    def test_successful_session_does_not_reread_the_keychain_on_every_cycle(self):
        self.keychain_result = (0, 'secret\n')
        self.assertTrue(self.cycle())
        self.assertTrue(self.cycle())
        settled = len(self.keychain)
        for _ in range(3):
            self.assertTrue(self.cycle())
        self.assertEqual(len(self.keychain), settled)    # steady state: no more Keychain reads
        self.assertLessEqual(len(self.keychain), 2)      # one re-read follows the first config write
        self.assertEqual(self.qbt.logins, 1)


class MacPortChangeRecordingTests(unittest.TestCase):
    """A listen_port that qBittorrent accepted is recorded (hook and last_applied_port) even when the interface
    is then refused, and even when the read-back after the write fails."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patched_env(self, PROTONPORTSYNC_HOME=self.tmp.name, PROTONPORTSYNC_PASSWORD='secret')
        patched(self, pps, 'NATPMP_TIMEOUT', 0.3)
        patched(self, pps, 'NATPMP_TRIES', 1)
        patched(self, pps, 'setup_logging', lambda quiet: None)
        patched(self, pps, 'run_command', lambda args, timeout=10: (0, ROUTE_UTUN4))
        capture_logs(self)
        pps.release_lock()
        self.addCleanup(pps.release_lock)
        self.gw = MockGateway()
        self.gw.start()
        self.addCleanup(self.gw.close)
        self.qbt = MockQbt()
        self.addCleanup(self.qbt.close)
        self.hook_out = os.path.join(self.tmp.name, 'hook-calls.txt')
        hook = os.path.join(self.tmp.name, 'hook.sh')
        with open(hook, 'w', encoding='utf-8') as fh:
            fh.write('#!/bin/sh\necho "$PPS_OLD_PORT->$PPS_NEW_PORT" >> "%s"\n' % self.hook_out)
        os.chmod(hook, 0o755)
        self.config_path = os.path.join(self.tmp.name, 'config.json')
        self.cfg = dict(pps.DEFAULTS, webui_url='http://127.0.0.1:%d' % self.qbt.port,
                        nat_pmp_gateway='127.0.0.1', nat_pmp_port=self.gw.port, on_port_change=hook)
        pps.save_config(self.config_path, self.cfg)
        self.state = pps.State()

    def cycle(self):
        return pps.sync_cycle(self.cfg, self.state, self.config_path)

    def hook_calls(self):
        if not os.path.exists(self.hook_out):
            return []
        with open(self.hook_out, encoding='utf-8') as fh:
            return fh.read().split()

    def test_port_change_is_recorded_when_the_interface_is_refused(self):
        self.qbt.reject_keys = {'current_network_interface'}
        self.assertFalse(self.cycle())
        self.assertEqual(self.state.cycle['state'], 'error')
        self.assertEqual(self.hook_calls(), ['51274->44139'])
        self.assertEqual(pps.load_config(self.config_path)['last_applied_port'], 44139)

    def test_port_change_is_recorded_when_the_read_back_fails(self):
        original = pps.Qbt.preferences
        reads = []

        def flaky_read_back(client):
            reads.append(1)
            if len(reads) == 2:                    # the read after set_preferences
                raise pps.QbtUnreachable('read-back failed (test double)')
            return original(client)
        patched(self, pps.Qbt, 'preferences', flaky_read_back)
        self.assertFalse(self.cycle())
        self.assertEqual(self.qbt.prefs['listen_port'], 44139)
        self.assertEqual(self.hook_calls(), ['51274->44139'])
        self.assertEqual(pps.load_config(self.config_path)['last_applied_port'], 44139)


class MacUrlMaskingTests(unittest.TestCase):
    def test_remote_url_loses_path_query_and_fragment(self):
        self.assertEqual(pps.mask_text('open http://qb.example.net:9090/api/v2?token=abc#frag now'),
                         'open http://(remote-host):9090 now')

    def test_bracket_after_a_remote_url_is_kept(self):
        self.assertEqual(pps.mask_text('[http://qb.example.net/x]'), '[http://(remote-host)]')

    def test_other_remote_urls_lose_their_path_too(self):
        text = pps.mask_text('see http://other.example.org/secret/path?tok=1 now')
        self.assertNotIn('secret', text)
        self.assertNotIn('tok=1', text)


class MacConfigConflictTests(unittest.TestCase):
    def test_conflicting_config_values_warn_on_stderr_and_the_later_one_is_used(self):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pps.main(['--config', '/a/config.json', 'print-plist', '--config', '/b/config.json'])
        self.assertEqual(code, 0)
        self.assertIn('Warning: --config is given before and after', err.getvalue())
        self.assertIn('/b/config.json', out.getvalue())
        self.assertNotIn('/a/config.json', out.getvalue())

    def test_equal_config_values_give_no_warning(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            pps.main(['--config', '/a/config.json', 'print-plist', '--config', '/a/config.json'])
        self.assertEqual(err.getvalue(), '')


class MacPurgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.app = os.path.join(root, 'app')
        self.logs = os.path.join(root, 'logs')
        patched_env(self, PROTONPORTSYNC_HOME=self.app, PROTONPORTSYNC_LOGDIR=self.logs,
                    HOME=os.path.join(root, 'home'), remove=('PROTONPORTSYNC_PASSWORD',))
        patched(self, pps, 'setup_logging', lambda quiet: None)
        patched(self, pps, 'is_macos', lambda: True)
        patched(self, pps, 'plist_path', lambda: os.path.join(root, 'LaunchAgents', 'x.plist'))
        self.calls = []
        patched(self, pps, 'run_command', lambda args, timeout=10: (self.calls.append(list(args)), (0, ''))[1])
        patched(self, pps, 'delete_password', lambda username: self.calls.append(['delete_password', username]))

    def test_folder_names_with_glob_characters_only_touch_their_own_folder(self):
        odd = os.path.join(self.tmp.name, 'app[1]')
        sibling = os.path.join(self.tmp.name, 'app1')
        touch(os.path.join(odd, 'config.json'))
        touch(os.path.join(sibling, 'config.json'))
        with contextlib.redirect_stdout(io.StringIO()):
            pps._purge_files([(odd, ('config.json',))])
        self.assertTrue(os.path.exists(os.path.join(sibling, 'config.json')))
        self.assertFalse(os.path.exists(os.path.join(odd, 'config.json')))

    def test_uninstall_purge_removes_known_files_and_a_custom_config_inside_the_app_folder(self):
        for name in ('config.json', 'status.json', 'protonportsync.py', 'ProtonPortSync.lock', 'notes.txt'):
            touch(os.path.join(self.app, name))
        touch(os.path.join(self.app, 'my.json'), '{"username": "alex"}')
        touch(os.path.join(self.logs, 'ProtonPortSync.log'))
        args = pps.build_parser().parse_args(['uninstall', '--purge', '--config', os.path.join(self.app, 'my.json')])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(args.func(args), 0)
        for name in ('config.json', 'status.json', 'protonportsync.py', 'ProtonPortSync.lock', 'my.json'):
            self.assertFalse(os.path.exists(os.path.join(self.app, name)), name)
        self.assertFalse(os.path.exists(os.path.join(self.logs, 'ProtonPortSync.log')))
        self.assertTrue(os.path.exists(os.path.join(self.app, 'notes.txt')))
        self.assertIn(['delete_password', 'alex'], self.calls)


if __name__ == '__main__':
    unittest.main()
