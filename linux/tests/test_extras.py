"""Tests shared by the macOS and Linux ProtonPortSync (this file is identical in both tests/ folders).

Covers status.json, the on_port_change hook, the port reachability check, health checks, masking,
the support bundle, the NAT-PMP reply rules, the failure states of sync_cycle, and the settings files.
The sync tests run against the mock qBittorrent and mock ProtonVPN gateway from test_protonportsync,
both bound to 127.0.0.1 on port 0.

    python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import logging
import os
import re
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import protonportsync as pps  # noqa: E402
from test_protonportsync import MockGateway, MockQbt, natpmp_refusal, natpmp_reply  # noqa: E402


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


def process_gone(pid, wait=3.0):
    """True once the process has exited (a zombie waiting to be reaped counts as exited)."""
    deadline = time.time() + wait
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        try:
            with open('/proc/%d/stat' % pid) as fh:
                if fh.read().rsplit(')', 1)[1].split()[0] == 'Z':
                    return True
        except (OSError, IndexError):
            pass                                  # no /proc here (macOS): keep polling kill(0)
        if time.time() > deadline:
            return False
        time.sleep(0.05)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        patched_env(self, PROTONPORTSYNC_HOME=self.dir)
        self.capture = capture_logs(self)
        self.cfg = dict(pps.DEFAULTS)

    def script(self, name, body, executable=True):
        path = os.path.join(self.dir, name)
        with open(path, 'w') as fh:
            fh.write(body)
        os.chmod(path, 0o755 if executable else 0o644)
        return path


class StatusFileTests(Base):
    def make_state(self, **cycle):
        state = pps.State()
        state.cycle = pps.new_cycle()
        state.cycle.update(state='in_sync', in_sync=True, vpn_connected=True,
                           forwarded_port=51820, qbittorrent_port=51820)
        state.cycle.update(cycle)
        state.last_port_change = '2026-01-01T00:00:00Z'
        return state

    def read(self, path):
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)

    def test_contents(self):
        path = os.path.join(self.dir, 'status.json')
        pps.write_status(self.cfg, self.make_state(), path, now=1000)
        data = self.read(path)
        self.assertEqual((data['state'], data['inSync'], data['forwardedPort'], data['qbittorrentPort']),
                         ('in_sync', True, 51820, 51820))
        self.assertEqual(data['version'], pps.__version__)
        self.assertEqual(data['lastPortChangeUtc'], '2026-01-01T00:00:00Z')
        self.assertRegex(data['updatedUtc'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertFalse(os.path.exists(path + '.tmp'))
        self.assertEqual(pps.status_path(os.path.join(self.dir, 'config.json')), path)

    def test_only_rewritten_on_change_or_after_five_minutes(self):
        path = os.path.join(self.dir, 'status.json')
        state = self.make_state()
        pps.write_status(self.cfg, state, path, now=1000)
        first = self.read(path)['updatedUtc']
        pps.write_status(self.cfg, state, path, now=1100)
        self.assertEqual(self.read(path)['updatedUtc'], first)            # unchanged, recent
        pps.write_status(self.cfg, state, path, now=1000 + pps.STATUS_WRITE_SECONDS + 1)
        self.assertNotEqual(self.read(path)['updatedUtc'], first)         # heartbeat rewrite
        state.cycle.update(state='qbt_unreachable', in_sync=False, error='refused')
        pps.write_status(self.cfg, state, path, now=1000 + pps.STATUS_WRITE_SECONDS + 2)
        data = self.read(path)
        self.assertEqual((data['state'], data['inSync'], data['lastError']), ('qbt_unreachable', False, 'refused'))

    def test_can_be_turned_off(self):
        path = os.path.join(self.dir, 'status.json')
        self.cfg['status_file'] = False
        pps.write_status(self.cfg, self.make_state(), path, now=1)
        self.assertFalse(os.path.exists(path))

    def test_status_file_is_private(self):
        path = os.path.join(self.dir, 'status.json')
        pps.write_status(self.cfg, self.make_state(), path, now=1000)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


class HookTests(Base):
    def test_nothing_configured(self):
        pps.run_hook(self.cfg, 1, 2)
        self.assertEqual(self.capture.lines, [])

    def test_refused_inputs(self):
        for value, pattern in (('relative.sh', 'file not found'),
                               (os.path.join(self.dir, 'missing.sh'), 'file not found'),
                               (self.script('plain.txt', 'x', executable=False), 'not executable')):
            self.capture.lines.clear()
            self.cfg['on_port_change'] = value
            pps.run_hook(self.cfg, 1, 2)
            self.assertTrue(self.capture.has(pattern), (value, self.capture.lines))

    def test_executable_script_gets_environment(self):
        out = os.path.join(self.dir, 'out.txt')
        self.cfg['on_port_change'] = self.script(
            'hook.sh', '#!/bin/sh\necho "$PPS_EVENT $PPS_OLD_PORT $PPS_NEW_PORT $PPS_VERSION" > "%s"\n' % out)
        pps.run_hook(self.cfg, 40000, 51820)
        with open(out) as fh:
            self.assertEqual(fh.read().strip(), 'port_changed 40000 51820 %s' % pps.__version__)
        self.assertTrue(self.capture.has('on_port_change: ran'))
        self.assertNotIn('PPS_NEW_PORT', os.environ)            # nothing leaks into this process

    def test_python_file_does_not_need_exec_bit(self):
        out = os.path.join(self.dir, 'py-out.txt')
        self.cfg['on_port_change'] = '"%s"' % self.script(
            'hook.py', 'import os\nopen(%r, "w").write(os.environ["PPS_NEW_PORT"])\n' % out, executable=False)
        pps.run_hook(self.cfg, 1, 777)
        with open(out) as fh:
            self.assertEqual(fh.read(), '777')

    def test_hook_gets_no_password(self):
        patched_env(self, PROTONPORTSYNC_PASSWORD='s3cret-hook-check')
        out = os.path.join(self.dir, 'hook-env.txt')
        self.cfg['on_port_change'] = self.script(
            'env.sh', '#!/bin/sh\necho "${PROTONPORTSYNC_PASSWORD-unset}" > "%s"\n' % out)
        pps.run_hook(self.cfg, 1, 2)
        with open(out) as fh:
            self.assertEqual(fh.read().strip(), 'unset')

    def test_failure_and_timeout_are_reported(self):
        self.cfg['on_port_change'] = self.script('fail.sh', '#!/bin/sh\nexit 3\n')
        pps.run_hook(self.cfg, 1, 2)
        self.assertTrue(self.capture.has('exited with code 3'))
        self.capture.lines.clear()
        self.cfg['on_port_change'] = self.script('slow.sh', '#!/bin/sh\nexec sleep 10\n')
        patched(self, pps, 'HOOK_TIMEOUT', 1)
        started = time.time()
        pps.run_hook(self.cfg, 1, 2)
        self.assertLess(time.time() - started, 6)
        self.assertTrue(self.capture.has('did not finish within'))

    def test_hung_hook_and_its_children_are_killed(self):
        pidfile = os.path.join(self.dir, 'child.pid')
        self.cfg['on_port_change'] = self.script(
            'hung.sh', '#!/bin/sh\nsleep 30 &\necho $! > "%s"\nwait\n' % pidfile)
        patched(self, pps, 'HOOK_TIMEOUT', 1)
        started = time.time()
        pps.run_hook(self.cfg, 1, 2)
        self.assertLess(time.time() - started, 6)
        self.assertTrue(self.capture.has('did not finish within 1 seconds and was stopped'))
        with open(pidfile) as fh:
            child = int(fh.read().strip())
        self.assertTrue(process_gone(child), 'the hook child is still running')


class PortCheckTests(Base):
    def setUp(self):
        super().setUp()
        self.answer = '1'
        self.urls = []
        patched(self, pps, 'fetch_text', lambda url, timeout=10: (self.urls.append(url), self.answer)[1])
        self.cfg['port_check'] = True
        self.cfg['port_check_url'] = 'https://check.example/{port}'
        self.state = pps.State()
        self.state.cycle = pps.new_cycle()
        self.state.cycle.update(state='in_sync', in_sync=True, forwarded_port=51820, qbittorrent_port=51820)

    def test_answers(self):
        self.assertIs(pps.check_port_reachable(self.cfg, 51820), True)
        self.assertEqual(self.urls[0], 'https://check.example/51820')
        self.answer = ' 0\n'
        self.assertIs(pps.check_port_reachable(self.cfg, 1), False)
        self.answer = '<html>oops</html>'
        self.assertIsNone(pps.check_port_reachable(self.cfg, 1))
        self.answer = None
        self.assertIsNone(pps.check_port_reachable(self.cfg, 1))

    def test_schedule_and_closed_logic(self):
        t0 = 1_000_000
        self.cfg['port_check'] = False
        pps.port_check_if_due(self.cfg, self.state, t0)
        self.assertEqual(self.urls, [])                                   # off = never contacts the service
        self.cfg['port_check'] = True
        pps.port_check_if_due(self.cfg, self.state, t0)
        self.assertEqual(self.urls, [])                                   # new port: 2 minutes to settle
        pps.port_check_if_due(self.cfg, self.state, t0 + 130)
        self.assertEqual(len(self.urls), 1)
        self.assertIs(self.state.port_reachable, True)
        pps.port_check_if_due(self.cfg, self.state, t0 + 600)
        self.assertEqual(len(self.urls), 1)                               # not before port_check_minutes
        self.answer = '0'
        pps.port_check_if_due(self.cfg, self.state, t0 + 130 + 1900)
        self.assertIs(self.state.port_reachable, True)                    # one closed answer alone: no report
        self.assertFalse(self.capture.has('CLOSED'))
        pps.port_check_if_due(self.cfg, self.state, t0 + 130 + 1900 + 130)
        self.assertIs(self.state.port_reachable, False)
        self.assertTrue(self.capture.has('looks CLOSED'))
        self.answer = None
        before = self.state.port_reachable
        pps.port_check_if_due(self.cfg, self.state, t0 + 10_000)
        self.assertIs(self.state.port_reachable, before)                  # service down: result unchanged

    def test_new_port_resets_and_out_of_sync_is_skipped(self):
        t0 = 2_000_000
        pps.port_check_if_due(self.cfg, self.state, t0)
        pps.port_check_if_due(self.cfg, self.state, t0 + 130)
        self.assertIs(self.state.port_reachable, True)
        self.state.cycle.update(forwarded_port=40404, qbittorrent_port=40404)
        pps.port_check_if_due(self.cfg, self.state, t0 + 200)
        self.assertIsNone(self.state.port_reachable)
        count = len(self.urls)
        self.state.cycle.update(in_sync=False)
        pps.port_check_if_due(self.cfg, self.state, t0 + 99_999)
        self.assertEqual(len(self.urls), count)


def make_snap(**over):
    snap = {'version': pps.__version__, 'webui_url': 'http://127.0.0.1:8080', 'vpn_ip': '203.0.113.5',
            'udp': 51820, 'tcp': 51820, 'port': 51820, 'vpn_iface': 'tun9', 'manage_interface': True,
            'qbt_ok': True, 'qbt_error': '', 'qbt_error_kind': '', 'qbt_port': 51820, 'qbt_iface': 'tun9',
            'random_port': False, 'upnp': False, 'in_sync': True, 'port_reachable': None}
    snap.update(over)
    return snap


class HealthTests(unittest.TestCase):
    def check(self, level, pattern, hint_pattern=None, **over):
        items = pps.health_checks(make_snap(**over))
        hits = [i for i in items if i['level'] == level and re.search(pattern, i['message'])]
        self.assertTrue(hits, (level, pattern, items))
        if hint_pattern:
            self.assertTrue(re.search(hint_pattern, hits[0]['hint']), hits[0])

    def test_healthy(self):
        items = pps.health_checks(make_snap())
        self.assertFalse([i for i in items if i['level'] in ('WARN', 'ERROR')])
        self.assertTrue(any('Everything looks fine' in i['message'] for i in items))

    def test_vpn_problems(self):
        self.check('ERROR', 'does not appear to be connected', 'P2P', vpn_ip=None, udp=None, tcp=None, port=None, in_sync=False)
        self.check('WARN', 'gave no forwarded port', 'Port Forwarding', udp=None, tcp=None, port=None, in_sync=False)
        self.check('WARN', 'different or missing ports', 'Reconnect', tcp=51821, port=None, in_sync=False)

    def test_qbittorrent_problems(self):
        base = dict(qbt_ok=False, qbt_port=None, qbt_iface='', in_sync=False)
        self.check('ERROR', 'Cannot reach qBittorrent at http://127.0.0.1:8080', 'Web UI', qbt_error_kind='unreachable', **base)
        self.check('ERROR', 'rejected the username', 'setup', qbt_error_kind='auth', **base)
        self.check('ERROR', 'banned', 'Restart qBittorrent', qbt_error_kind='banned', **base)
        self.check('ERROR', 'weird failure', qbt_error_kind='other', qbt_error='weird failure', **base)

    def test_settings_warnings(self):
        self.check('WARN', 'random port', 'turn off', random_port=True)
        self.check('WARN', 'UPnP', upnp=True)
        self.check('WARN', 'listens on 40000 but the VPN forwards 51820', qbt_port=40000, in_sync=False)

    def test_interface_findings(self):
        self.check('WARN', 'Could not find the VPN tunnel interface', pps.IFACE_LOOKUP_CMD, vpn_iface=None, in_sync=False)
        self.check('WARN', 'not bound to a network interface yet', 'tun9', qbt_iface='', in_sync=False)
        self.check('WARN', 'bound to "eth0" but the VPN tunnel is "tun9"', qbt_iface='eth0', in_sync=False)
        self.check('WARN', 'not bound to a network interface\\.', 'Advanced', manage_interface=False, qbt_iface='')
        self.check('OK', 'bound to the VPN tunnel "tun9"')

    def test_reachability(self):
        self.check('WARN', 'looks closed', 'firewall', port_reachable=False)
        self.check('OK', 'reachable from the internet', port_reachable=True)


class MaskAndBundleTests(Base):
    def test_mask_text(self):
        home = os.path.join(self.dir, 'home', 'alex')
        patched_env(self, HOME=home)
        masked = pps.mask_text('pub 185.107.44.9 gw 10.2.0.1 lan 192.168.1.20 lo 127.0.0.1 '
                               'b 172.20.1.1 c 172.32.0.1 path %s/hook.sh bad 999.1.1.1' % home)
        self.assertNotIn('185.107.44.9', masked)
        self.assertNotIn('172.32.0.1', masked)
        self.assertNotIn('999.1.1.1', masked)
        for kept in ('10.2.0.1', '192.168.1.20', '127.0.0.1', '172.20.1.1', '~/hook.sh'):
            self.assertIn(kept, masked)
        self.assertNotIn(home, masked)

    def test_mask_text_ipv6(self):
        masked = pps.mask_text('gateway 2001:db8::1 and [2400:cb00::2]:443, loopback ::1, clock 12:30:45')
        self.assertNotIn('2001:db8::1', masked)
        self.assertNotIn('2400:cb00::2', masked)
        self.assertIn('::1', masked)
        self.assertIn('12:30:45', masked)

    def test_masked_config(self):
        cfg = dict(self.cfg, username='alex', webui_url='http://nas.home.example:9090')
        text = pps.masked_config(cfg)
        self.assertNotIn('alex', text)
        self.assertNotIn('nas.home.example', text)
        self.assertIn('(remote-host)', text)
        self.assertIn('9090', text)
        self.assertIn('127.0.0.1:8080', pps.masked_config(dict(self.cfg, username='alex')))

    def test_masked_config_hides_credentials_and_remote_host(self):
        cfg = dict(self.cfg, username='alex', webui_url='http://admin:hunter2@nas.example.net:9090')
        text = pps.masked_config(cfg)
        for secret in ('hunter2', 'nas.example.net', 'alex'):
            self.assertNotIn(secret, text)
        self.assertIn('(remote-host)', text)

    def test_bundle(self):
        cfg_path = os.path.join(self.dir, 'config.json')
        pps.save_config(cfg_path, dict(self.cfg, username='alex'))
        os.makedirs(pps.log_dir(), exist_ok=True)
        with open(os.path.join(pps.log_dir(), 'ProtonPortSync.log'), 'w') as fh:
            for n in range(1, 1501):
                fh.write('2026-06-01 12:00:00 [INFO] line %d VPN IP 185.107.44.9\n' % n)
        with open(pps.status_path(cfg_path), 'w') as fh:
            fh.write('{"state": "in_sync"}\n')
        out_dir = os.path.join(self.dir, 'out')
        os.makedirs(out_dir)
        path = pps.make_support_bundle(dict(self.cfg, username='alex'), make_snap(), cfg_path, out_dir)
        self.assertTrue(path.startswith(out_dir) and 'ProtonPortSync-support-' in path)
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            self.assertTrue({'report.txt', 'config.json', 'status.json', 'ProtonPortSync.log'} <= names, names)
            everything = '\n'.join(zf.read(n).decode('utf-8') for n in names)
            log_lines = zf.read('ProtonPortSync.log').decode().splitlines()
        self.assertNotIn('185.107.44.9', everything)
        self.assertNotIn('alex', everything)
        self.assertEqual(len(log_lines), 1000)
        self.assertIn('line 1500', log_lines[-1])
        self.assertIn('Everything looks fine', everything)
        fallback = pps.make_support_bundle(self.cfg, make_snap(), cfg_path, os.path.join(self.dir, 'nope'))
        self.assertEqual(os.path.dirname(fallback), self.dir)

    def test_bundle_masks_remote_host_credentials_and_ipv6(self):
        remote = 'http://admin:hunter2@nas.example.net:9090'
        cfg_path = os.path.join(self.dir, 'config.json')
        cfg = dict(self.cfg, username='alex', webui_url=remote)
        pps.save_config(cfg_path, cfg)
        os.makedirs(pps.log_dir(), exist_ok=True)
        with open(os.path.join(pps.log_dir(), 'ProtonPortSync.log'), 'w') as fh:
            fh.write('2026-06-01 12:00:00 [INFO] WebUI %s via gateway 2001:db8::1\n' % remote)
        snap = make_snap(webui_url=remote, qbt_ok=False, qbt_error_kind='unreachable',
                         qbt_error='connection refused', qbt_port=None, qbt_iface='', in_sync=False)
        out_dir = os.path.join(self.dir, 'out')
        os.makedirs(out_dir)
        path = pps.make_support_bundle(cfg, snap, cfg_path, out_dir)
        with zipfile.ZipFile(path) as zf:
            parts = {n: zf.read(n).decode('utf-8') for n in zf.namelist()}
        self.assertIn('report.txt', parts)
        for name in ('report.txt', 'config.json', 'ProtonPortSync.log'):
            with self.subTest(name):
                for secret in ('hunter2', 'nas.example.net', '2001:db8::1'):
                    self.assertNotIn(secret, parts[name])
        self.assertIn('(remote-host)', parts['config.json'])


class NatPmpReplyTests(unittest.TestCase):
    def test_valid_reply_is_accepted(self):
        self.assertEqual(pps.parse_response(natpmp_reply(pps.OP_UDP), pps.OP_UDP, 1), (1, 44139, 60))

    def test_rejected_replies(self):
        cases = {
            'answer for another internal port': natpmp_reply(pps.OP_UDP, internal=2),
            'zero lifetime': natpmp_reply(pps.OP_UDP, lifetime=0),
            'NAT-PMP version 7': natpmp_reply(pps.OP_UDP, version=7),
            'external port 0': natpmp_reply(pps.OP_UDP, external=0),
            'refused (result 2)': natpmp_refusal(pps.OP_UDP, 2),
        }
        for label, packet in cases.items():
            with self.subTest(label):
                with self.assertRaises(pps.NatPmpError):
                    pps.parse_response(packet, pps.OP_UDP, 1)
        with self.assertRaisesRegex(pps.NatPmpError, r'gateway refused \(result 2\)'):
            pps.parse_response(natpmp_refusal(pps.OP_UDP, 2), pps.OP_UDP, 1)

    def test_short_or_other_opcode_is_not_a_reply(self):
        self.assertIsNone(pps.parse_response(b'\x00\x81', pps.OP_UDP, 1))
        self.assertIsNone(pps.parse_response(natpmp_reply(pps.OP_UDP), pps.OP_TCP, 1))

    def test_short_packet_on_the_wire_raises(self):
        gw = MockGateway()
        gw.start()
        self.addCleanup(gw.close)
        gw.canned[pps.OP_UDP] = b'\x00\x81\x00'
        patched(self, pps, 'NATPMP_TIMEOUT', 0.3)
        patched(self, pps, 'NATPMP_TRIES', 1)
        with self.assertRaises(pps.NatPmpError):
            pps.natpmp_exchange('127.0.0.1', gw.port, pps.OP_UDP, 1, 0, 60)


class CycleBase(Base):
    """sync_cycle against the mock gateway and mock qBittorrent. The VPN tunnel lookup returns self.iface."""
    with_hook = True

    def setUp(self):
        super().setUp()
        patched_env(self, PROTONPORTSYNC_PASSWORD='secret')
        patched(self, pps, 'NATPMP_TIMEOUT', 0.3)
        patched(self, pps, 'NATPMP_TRIES', 1)
        self.iface = None
        patched(self, pps, 'detect_vpn_interface', lambda gateway, *a, **k: self.iface)
        self.gw = self.start_gateway()
        self.qbt = self.new_qbt()
        self.config_path = os.path.join(self.dir, 'config.json')
        self.hook_out = os.path.join(self.dir, 'hook-calls.txt')
        self.cfg.update(webui_url='http://127.0.0.1:%d' % self.qbt.port, nat_pmp_gateway='127.0.0.1',
                        nat_pmp_port=self.gw.port, manage_interface=False)
        if self.with_hook:
            self.cfg['on_port_change'] = self.script(
                'hook.sh', '#!/bin/sh\necho "$PPS_OLD_PORT->$PPS_NEW_PORT" >> "%s"\n' % self.hook_out)
        pps.save_config(self.config_path, self.cfg)
        self.state = pps.State()

    def start_gateway(self):
        gw = MockGateway()
        gw.start()
        self.addCleanup(gw.close)
        return gw

    def new_qbt(self):
        qbt = MockQbt()
        self.addCleanup(qbt.close)
        return qbt

    def cycle(self):
        return pps.sync_cycle(self.cfg, self.state, self.config_path)

    def hook_calls(self):
        if not os.path.exists(self.hook_out):
            return []
        with open(self.hook_out) as fh:
            return fh.read().split()


class CycleIntegrationTests(CycleBase):
    def test_change_records_state_and_runs_hook_once(self):
        self.assertTrue(self.cycle())
        cyc = self.state.cycle
        self.assertEqual((cyc['state'], cyc['in_sync'], cyc['vpn_connected']), ('in_sync', True, True))
        self.assertEqual((cyc['forwarded_port'], cyc['qbittorrent_port']), (44139, 44139))
        self.assertEqual(self.hook_calls(), ['51274->44139'])
        self.assertRegex(self.state.last_port_change, r'^\d{4}-')
        self.assertTrue(self.cycle())
        self.assertEqual(self.hook_calls(), ['51274->44139'])            # nothing changed: hook not run again
        pps.write_status(self.cfg, self.state, pps.status_path(self.config_path), force=True)
        with open(pps.status_path(self.config_path)) as fh:
            data = json.load(fh)
        self.assertEqual((data['state'], data['forwardedPort']), ('in_sync', 44139))

    def test_failure_states(self):
        self.gw.close()
        self.assertFalse(self.cycle())
        self.assertEqual((self.state.cycle['state'], self.state.cycle['vpn_connected']), ('vpn_down', False))
        self.gw = self.start_gateway()
        self.cfg['nat_pmp_port'] = self.gw.port
        os.environ['PROTONPORTSYNC_PASSWORD'] = 'wrong'
        self.assertFalse(self.cycle())
        self.assertEqual(self.state.cycle['state'], 'auth_failed')
        self.assertFalse(self.cycle())                                    # the "tried once" guard path
        self.assertEqual(self.state.cycle['state'], 'auth_failed')
        self.qbt.close()
        os.environ['PROTONPORTSYNC_PASSWORD'] = 'secret'
        self.state = pps.State()
        self.assertFalse(self.cycle())
        self.assertEqual(self.state.cycle['state'], 'qbt_unreachable')
        self.assertIn('unreachable', self.state.cycle['error'])

    def test_snapshot_and_interface_findings(self):
        self.cfg['manage_interface'] = True
        self.iface = 'tun9'
        self.assertTrue(self.cycle())
        snap = pps.gather_snapshot(self.cfg)
        self.assertTrue(snap['qbt_ok'] and snap['in_sync'])
        self.assertEqual((snap['port'], snap['qbt_iface'], snap['vpn_iface']), (44139, 'tun9', 'tun9'))
        self.assertFalse([i for i in pps.health_checks(snap) if i['level'] in ('WARN', 'ERROR')])
        self.qbt.prefs['current_network_interface'] = ''
        snap = pps.gather_snapshot(self.cfg)
        self.assertFalse(snap['in_sync'])
        self.assertTrue(any('not bound' in i['message'] for i in pps.health_checks(snap)))


class CycleFailureTests(CycleBase):
    with_hook = False

    def test_ban_is_reported_and_backed_off(self):
        self.qbt.ban = True
        self.assertFalse(self.cycle())
        cyc = self.state.cycle
        self.assertEqual(cyc['state'], 'qbt_banned')
        self.assertIn('banned', cyc['error'])
        self.assertGreater(self.state.ban_until, time.time())
        self.assertEqual(self.qbt.set_calls, [])
        self.assertTrue(self.capture.has('banned'))

    def test_ban_shows_in_status(self):
        self.qbt.ban = True
        snap = pps.gather_snapshot(self.cfg, self.config_path)
        self.assertFalse(snap['qbt_ok'])
        self.assertEqual(snap['qbt_error_kind'], 'banned')

    def test_expired_session_relogs_exactly_once(self):
        self.assertTrue(self.cycle())
        self.assertEqual(self.qbt.logins, 1)
        self.qbt.expire_next = True
        self.assertTrue(self.cycle())
        self.assertEqual(self.qbt.logins, 2)
        self.assertEqual(self.state.cycle['state'], 'in_sync')

    def test_legacy_fails_page_is_an_auth_failure_and_not_retried(self):
        os.environ['PROTONPORTSYNC_PASSWORD'] = 'wrong'
        self.qbt.legacy_fails = True
        self.assertFalse(self.cycle())
        self.assertEqual(self.state.cycle['state'], 'auth_failed')
        self.assertFalse(self.cycle())
        self.assertEqual(self.state.cycle['state'], 'auth_failed')
        self.assertEqual(self.qbt.login_attempts, 1)

    def test_rejected_password_is_not_retried_by_status(self):
        os.environ['PROTONPORTSYNC_PASSWORD'] = 'wrong'
        self.assertFalse(self.cycle())
        pps.write_status(self.cfg, self.state, pps.status_path(self.config_path), force=True)
        before = self.qbt.login_attempts
        snap = pps.gather_snapshot(self.cfg, self.config_path)
        self.assertEqual(snap['qbt_error_kind'], 'auth')
        self.assertEqual(self.qbt.login_attempts, before)

    def test_tcp_silent_leaves_port_unverified_and_applies_nothing(self):
        self.gw.canned[pps.OP_TCP] = None
        self.assertFalse(self.cycle())
        cyc = self.state.cycle
        self.assertEqual((cyc['state'], cyc['vpn_connected']), ('port_unverified', True))
        self.assertEqual(self.qbt.set_calls, [])
        self.assertEqual(self.qbt.prefs['listen_port'], 51274)
        self.assertEqual(pps.load_config(self.config_path)['last_applied_port'], 0)

    def test_gateway_refusal_is_reported_in_state_and_log(self):
        self.gw.canned[pps.OP_UDP] = natpmp_refusal(pps.OP_UDP, 2)
        self.assertFalse(self.cycle())
        self.assertEqual(self.state.cycle['state'], 'port_unverified')
        self.assertTrue(self.capture.has('gateway refused'))
        self.assertEqual(self.qbt.set_calls, [])

    def test_malformed_gateway_replies_are_never_applied(self):
        cases = {
            'answer for another internal port': natpmp_reply(pps.OP_UDP, internal=2),
            'zero lifetime': natpmp_reply(pps.OP_UDP, lifetime=0),
            'NAT-PMP version 7': natpmp_reply(pps.OP_UDP, version=7),
            'external port 0': natpmp_reply(pps.OP_UDP, external=0),
            'short packet': b'\x00\x81\x00',
        }
        for label, packet in cases.items():
            with self.subTest(label):
                self.gw.canned[pps.OP_UDP] = packet
                self.state = pps.State()
                self.assertFalse(self.cycle())
                self.assertEqual(self.state.cycle['state'], 'port_unverified')
                self.assertEqual(self.qbt.set_calls, [])
        self.assertEqual(self.qbt.prefs['listen_port'], 51274)

    def test_refused_port_is_an_error(self):
        self.qbt.reject_keys = {'listen_port'}
        self.assertFalse(self.cycle())
        self.assertEqual(self.state.cycle['state'], 'error')
        self.assertIn('did not accept the new port', self.state.cycle['error'])
        self.assertEqual(pps.load_config(self.config_path)['last_applied_port'], 0)

    def test_rejected_interface_is_an_error_not_in_sync(self):
        self.cfg['manage_interface'] = True
        self.iface = 'tun9'
        self.qbt.prefs['listen_port'] = 44139
        self.qbt.reject_keys = {'current_network_interface'}
        self.assertFalse(self.cycle())
        cyc = self.state.cycle
        self.assertEqual((cyc['state'], cyc['in_sync']), ('error', False))
        self.assertEqual(self.qbt.prefs['current_network_interface'], '')
        self.assertTrue(self.capture.has('did not accept network interface'))

    def test_missing_tunnel_still_applies_port_but_is_not_in_sync(self):
        self.cfg['manage_interface'] = True
        self.iface = None
        self.cycle()        # the return value differs by platform (macOS False, Linux True); the state does not
        cyc = self.state.cycle
        self.assertEqual((cyc['state'], cyc['in_sync']), ('iface_missing', False))
        self.assertEqual(self.qbt.prefs['listen_port'], 44139)
        self.assertEqual(self.qbt.prefs['current_network_interface'], '')

    def test_client_is_rebuilt_when_the_webui_url_changes(self):
        self.assertTrue(self.cycle())
        other = self.new_qbt()
        self.cfg['webui_url'] = 'http://127.0.0.1:%d' % other.port
        self.assertTrue(self.cycle())
        self.assertEqual((self.qbt.logins, other.logins), (1, 1))
        self.assertTrue(self.state.qbt.base.endswith(':%d' % other.port))
        self.assertEqual(other.prefs['listen_port'], 44139)


class ConfigAndSettingsTests(Base):
    def test_non_object_or_broken_config_is_refused(self):
        path = os.path.join(self.dir, 'config.json')
        for text in ('[]', '"text"', '42', 'null', '{"webui_url": '):
            with self.subTest(text=text):
                with open(path, 'w') as fh:
                    fh.write(text)
                with self.assertRaises(pps.ConfigError):
                    pps.load_config(path)

    def test_missing_config_is_a_config_error(self):
        with self.assertRaises(pps.ConfigError):
            pps.load_config(os.path.join(self.dir, 'absent.json'))

    def test_config_flag_works_before_and_after_the_command(self):
        parser = pps.build_parser()
        self.assertEqual(parser.parse_args(['status', '--config', '/x/c.json']).config, '/x/c.json')
        self.assertEqual(parser.parse_args(['--config', '/a.json', 'status']).config, '/a.json')
        self.assertEqual(parser.parse_args(['run', '--config', '/y.json', '--interval', '7']).config, '/y.json')
        self.assertEqual(parser.parse_args(['once']).config, pps.default_config_path())

    def test_config_file_is_private_even_when_it_was_wider(self):
        path = os.path.join(self.dir, 'config.json')
        pps.save_config(path, dict(self.cfg))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        os.chmod(path, 0o644)
        pps.save_config(path, dict(self.cfg, username='alex'))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_version_is_0_2_2_beta_1(self):
        self.assertEqual(pps.__version__, '0.2.2-beta.1')

    def test_config_flag_before_and_after_the_command_is_parsed_and_later_wins(self):
        parser = pps.build_parser()
        args = parser.parse_args(['--config', '/a/config.json', 'status', '--config', '/b/config.json'])
        self.assertEqual(args.config, '/b/config.json')
        self.assertEqual(parser.parse_args(['--config', '/a/config.json', 'once']).config, '/a/config.json')


def touch(path, text='x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)


class SafetyBase(Base):
    """Shared safety tests: the single-instance lock is released after each test, and the log setup done by
    the commands is replaced by a no-op so the Capture handler keeps receiving the lines."""

    def setUp(self):
        super().setUp()
        pps.release_lock()
        self.addCleanup(pps.release_lock)
        patched(self, pps, 'setup_logging', lambda quiet: None)


class PurgeSafetyTests(SafetyBase):
    def purge(self, plan):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            pps._purge_files(plan)
        return out.getvalue()

    def test_purge_removes_only_the_named_files(self):
        folder = os.path.join(self.dir, 'pps')
        for name in ('config.json', 'status.json', 'notes.txt'):
            touch(os.path.join(folder, name))
        self.purge([(folder, ('config.json', 'status.json'))])
        self.assertFalse(os.path.exists(os.path.join(folder, 'config.json')))
        self.assertFalse(os.path.exists(os.path.join(folder, 'status.json')))
        self.assertTrue(os.path.exists(os.path.join(folder, 'notes.txt')))
        self.assertTrue(os.path.isdir(folder))

    def test_purge_refuses_root_home_and_relative_folders(self):
        home = os.path.join(self.dir, 'home')
        touch(os.path.join(home, 'keep.txt'))
        touch(os.path.join(self.dir, 'relative', 'dir', 'keep.txt'))     # a real folder, reached by a relative path
        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)
        patched_env(self, HOME=home)
        out = self.purge([(home, ('keep.txt',)), (os.sep, ('keep.txt',)), ('relative/dir', ('keep.txt',))])
        self.assertTrue(os.path.exists(os.path.join(home, 'keep.txt')))
        self.assertTrue(os.path.isdir(home))
        self.assertTrue(os.path.exists(os.path.join(self.dir, 'relative', 'dir', 'keep.txt')))
        self.assertIn('Skipped', out)

    def test_purge_removes_a_folder_only_when_it_is_left_empty(self):
        folder = os.path.join(self.dir, 'pps')
        touch(os.path.join(folder, 'config.json'))
        self.purge([(folder, ('config.json',))])
        self.assertFalse(os.path.exists(folder))


class LockAndBusyRunTests(SafetyBase):
    def lock_path(self):
        return os.path.join(self.dir, 'ProtonPortSync.lock')

    def hold_lock(self):
        """Another process's view of the lock: a second open file description holding flock."""
        import fcntl
        holder = os.open(self.lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_lock_file_is_private_and_taking_it_again_in_one_process_succeeds(self):
        self.assertTrue(pps.acquire_lock())
        self.assertEqual(os.stat(self.lock_path()).st_mode & 0o777, 0o600)
        self.assertTrue(pps.acquire_lock())

    def test_a_held_lock_is_refused_and_its_file_is_not_truncated(self):
        with open(self.lock_path(), 'w', encoding='utf-8') as fh:
            fh.write('owner 4242\n')
        self.hold_lock()
        self.assertFalse(pps.acquire_lock())
        with open(self.lock_path(), encoding='utf-8') as fh:
            self.assertEqual(fh.read(), 'owner 4242\n')

    def test_run_exits_75_with_a_message_when_another_instance_holds_the_lock(self):
        self.hold_lock()
        config = os.path.join(self.dir, 'config.json')          # absent: run must decide before loading it
        args = pps.build_parser().parse_args(['run', '--config', config])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = pps.cmd_run(args)
        self.assertEqual(code, 75)
        self.assertTrue(self.capture.has('already running'))
        self.assertTrue(self.capture.has('75'))


class RejectionGuardTests(CycleBase):
    """once must not log in again after status.json recorded a rejected password (unless the config changed)."""
    with_hook = False

    def setUp(self):
        super().setUp()
        self.addCleanup(pps.release_lock)
        patched(self, pps, 'setup_logging', lambda quiet: None)
        patched(self, pps, 'get_password', lambda cfg: 'wrong')

    def run_once(self):
        args = pps.build_parser().parse_args(['once', '--config', self.config_path])
        with contextlib.redirect_stdout(io.StringIO()):
            return pps.cmd_once(args)

    def record_rejection(self, config_newer):
        now = time.time()
        status = pps.status_path(self.config_path)
        data = {'state': 'auth_failed', 'lastError': 'qBittorrent rejected the username or password.'}
        if hasattr(pps, '_hash_password'):          # the Linux build also records a hash of the rejected password
            data['rejectedPasswordHash'] = pps._hash_password('wrong')
        with open(status, 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        os.utime(status, (now - 50, now - 50))
        config_time = now - 10 if config_newer else now - 100
        os.utime(self.config_path, (config_time, config_time))

    def test_once_exits_non_zero_without_logging_in_after_a_recorded_rejection(self):
        self.record_rejection(config_newer=False)
        self.assertEqual(self.run_once(), 1)
        self.assertEqual(self.qbt.login_attempts, 0)
        self.assertTrue(self.capture.has('Not retrying'))

    def test_once_logs_in_again_when_the_config_changed_after_the_rejection(self):
        self.record_rejection(config_newer=True)
        self.assertEqual(self.run_once(), 1)                 # still the wrong password
        self.assertEqual(self.qbt.login_attempts, 1)


class PasswordCacheTests(CycleBase):
    """The password is looked up through get_password; a failed lookup waits PASSWORD_RETRY_SECONDS and a
    working session never looks it up again."""
    with_hook = False

    def setUp(self):
        super().setUp()
        self.addCleanup(pps.release_lock)
        patched(self, pps, 'setup_logging', lambda quiet: None)
        self.password = None
        self.lookups = 0

        def fake_lookup(cfg):
            self.lookups += 1
            if self.password is None:
                raise pps.ConfigError('Password not found (test double).')
            return self.password
        patched(self, pps, 'get_password', fake_lookup)

    def test_retry_window_is_sixty_seconds(self):
        self.assertEqual(pps.PASSWORD_RETRY_SECONDS, 60)

    def test_failed_lookup_is_not_repeated_within_the_retry_window(self):
        self.assertFalse(self.cycle())
        self.assertFalse(self.cycle())
        self.assertEqual(self.lookups, 1)
        self.assertEqual(self.state.cycle['state'], 'error')
        self.state.password_failed_until = 0.0            # the window has passed
        self.assertFalse(self.cycle())
        self.assertEqual(self.lookups, 2)

    def test_working_session_does_not_look_the_password_up_on_every_cycle(self):
        self.password = 'secret'
        self.assertTrue(self.cycle())
        self.assertTrue(self.cycle())
        settled = self.lookups
        for _ in range(3):
            self.assertTrue(self.cycle())
        self.assertEqual(self.lookups, settled)          # steady state: the lookups stop
        self.assertLessEqual(self.lookups, 2)            # macOS re-reads once after its own config write
        self.assertEqual(self.qbt.logins, 1)


class MaskSharedTests(Base):
    def test_bare_double_colon_and_loopback_ipv6_are_left_alone(self):
        text = 'a :: b, loopback ::1, bracketed [::1]:8080'
        self.assertEqual(pps.mask_text(text), text)

    def test_ipv6_masking_stays_fast_on_hostile_input(self):
        for text in (':' * 60000 + 'z', 'a:' * 40000 + 'z', '1:2:3:' * 15000 + 'x'):
            started = time.time()
            pps.mask_text(text)
            self.assertLess(time.time() - started, 5)


class BundleModeTests(Base):
    def test_support_bundle_zip_is_mode_600(self):
        cfg_path = os.path.join(self.dir, 'config.json')
        pps.save_config(cfg_path, dict(self.cfg, username='alex'))
        out_dir = os.path.join(self.dir, 'out')
        os.makedirs(out_dir)
        path = pps.make_support_bundle(dict(self.cfg, username='alex'), make_snap(), cfg_path, out_dir)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
