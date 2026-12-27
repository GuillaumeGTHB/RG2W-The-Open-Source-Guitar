#!/usr/bin/env python3
"""Tests of the WiFi supervisor (src/usr/local/bin/guitarfx-wifi.py) against a fake NetworkManager.

`nmcli`, `iw` and `rfkill` are replaced by a small simulator and the clock is virtual: the tests run in
milliseconds and nothing touches the real network.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.dont_write_bytecode = True
sys.path.insert(0, HERE)

from harness import Checker       # noqa: E402

spec = importlib.util.spec_from_file_location('guitarfx_wifi', os.path.join(REPO, 'src/usr/local/bin/guitarfx-wifi.py'))
wifi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wifi)

REAL_RUN = wifi.run
LOGS = []
CLOCK = [1000.0]
UPTIME = 1240.0


def esc(text):
    """Escape like `nmcli -t -e yes`."""
    return text.replace('\\', '\\\\').replace(':', '\\:')


class FakeNM:
    """Just enough of NetworkManager: one WiFi device, profiles, visible networks, AP clients."""

    def __init__(self, visible=None, profiles=None, hidden=(), state='disconnected', active='', blocked=False, clients=0):
        self.visible = dict(visible or {})          # SSID -> WPA password (None = open network)
        self.hidden = set(hidden)                   # visible to the radio but not listed by a scan
        self.stale = set()                          # switched off a moment ago: still in the lists, with an old age
        self.hidden_profiles = set()                # profiles for a hidden network
        self.scan_rc, self.scan_err = 0, ''         # failure of `iw dev wlan0 scan`
        self.busy_once = False                      # the first `iw scan` answers "busy"
        self.ap_fail = False                        # the access point cannot be created
        self.profiles = dict(profiles or {})        # name -> {'ssid', 'psk', 'mode', 'args'}
        self.state, self.active, self.blocked = state, active, blocked
        self.clients, self.iw_rc = clients, 0
        self.calls = []
        self.unblocked = 0

    def add_known(self, name, ssid, psk):
        self.profiles[name] = {'ssid': ssid, 'psk': psk, 'mode': 'infrastructure', 'args': []}
        self.visible.setdefault(ssid, psk)

    def drop(self, ssid, stale=False):
        """The network disappears (hotspot switched off): the Pi loses it if it was connected to it."""
        self.visible.pop(ssid, None)
        if stale:
            self.stale.add(ssid)
        p = self.profiles.get(self.active)
        if self.state == 'connected' and p and p['ssid'] == ssid:
            self.state, self.active = 'disconnected', ''

    def iw_scan_text(self):
        """Like `iw dev wlan0 scan`: the age is given twice (boottime and "ms ago"), as recent versions do."""
        blocks = []
        for i, ssid in enumerate([x for x in self.visible if x not in self.hidden] + sorted(self.stale - set(self.visible))):
            age = 20.0 if ssid not in self.visible else 0.15
            blocks.append('BSS aa:bb:cc:00:00:%02x(on wlan0)\n\tlast seen: %.3fs [boottime]\n\tfreq: 2437\n'
                          '\tsignal: -50.00 dBm\n\tlast seen: %d ms ago\n\tSSID: %s\n'
                          % (i, UPTIME - age, age * 1000, ssid.replace('\\', '\\\\')))
        return ''.join(blocks)

    def scans(self):
        return [c for c in self.calls if c[:4] == ['iw', 'dev', 'wlan0', 'scan']]

    def nmcli_scans(self):
        return [c for c in self.calls if c[:1] == ['nmcli'] and 'wifi' in c and 'list' in c]

    # -- helpers
    def status(self):
        return 'unavailable' if self.blocked else self.state

    def run(self, args, timeout=60):
        self.calls.append(list(args))
        prog = args[0]
        if prog == 'rfkill':
            self.blocked = False
            self.unblocked += 1
            return 0, '', ''
        if prog == 'iw':
            if self.iw_rc:
                return self.iw_rc, '', 'iw: not found'
            if args[3:4] == ['scan']:
                if self.busy_once:
                    self.busy_once = False
                    return 240, '', 'command failed: Device or resource busy (-16)'
                if self.scan_rc:
                    return self.scan_rc, '', self.scan_err
                return 0, self.iw_scan_text(), ''
            return 0, ''.join('Station aa:bb:cc:dd:ee:%02x (on wlan0)\n' % i for i in range(self.clients)), ''
        if prog != 'nmcli':
            return 127, '', 'unknown program'
        a = list(args[1:])
        fields = None
        while a and a[0] in ('--wait', '-t', '-e', '-f'):
            if a[0] == '-f':
                fields = a[1]
            a = a[2:] if a[0] in ('--wait', '-e', '-f') else a[1:]
        if a == ['--version']:
            return 0, 'nmcli tool, version 1.52', ''
        if a[:2] == ['radio', 'wifi']:
            self.blocked = False
            return 0, '', ''
        if a[:2] == ['device', 'status']:
            conn = self.active if self.status() == 'connected' else '--'
            return 0, 'eth0:ethernet:unavailable:--\nwlan0:wifi:%s:%s' % (self.status(), esc(conn)), ''
        if a[:3] == ['device', 'wifi', 'list']:
            return 0, '\n'.join(esc(s) for s in list(self.visible) + sorted(self.stale) if s not in self.hidden), ''
        if a[:2] == ['connection', 'show'] and len(a) == 2:
            return 0, '\n'.join('%s:802-11-wireless' % esc(n) for n in self.profiles), ''
        if a[:3] == ['connection', 'show', 'id']:
            p = self.profiles.get(a[3])
            if not p:
                return 10, '', 'Error: %s - no such connection profile.' % a[3]
            if fields == '802-11-wireless.hidden':
                return 0, '%s:%s' % (fields, 'yes' if a[3] in self.hidden_profiles else 'no'), ''
            return 0, '%s:%s' % (fields, p['ssid']), ''          # multiline mode: value not escaped
        if a[:3] == ['connection', 'delete', 'id']:
            if a[3] in self.profiles:
                del self.profiles[a[3]]
                if self.active == a[3]:
                    self.state, self.active = 'disconnected', ''
                return 0, '', ''
            return 10, '', 'Error: unknown connection'
        if a[:2] == ['connection', 'add']:
            rest = a[2:]
            if rest[:2] == ['save', 'no']:
                rest = rest[2:]
            kv = dict(zip(rest[::2], rest[1::2]))
            name = kv['con-name']
            self.profiles[name] = {'ssid': kv['ssid'], 'psk': kv.get('wifi-sec.psk'),
                                   'mode': kv.get('802-11-wireless.mode', 'infrastructure'), 'args': a, 'kv': kv}
            return 0, 'Connection %s added' % name, ''
        if a[:3] == ['connection', 'up', 'id']:
            p = self.profiles.get(a[3])
            if not p:
                return 10, '', 'Error: unknown connection %s' % a[3]
            if p['mode'] == 'ap' and self.ap_fail:
                return 4, '', 'Error: Connection activation failed: the access point cannot start'
            if p['mode'] == 'ap' or self._joinable(p):
                self.state, self.active = 'connected', a[3]
                return 0, 'Connection successfully activated', ''
            return 4, '', 'Error: Connection activation failed: (7) Secrets were required, but not provided.'
        if a[:2] == ['device', 'connect']:
            for name, p in self.profiles.items():
                if p['mode'] != 'ap' and self._joinable(p):
                    self.state, self.active = 'connected', name
                    return 0, '', ''
            return 10, '', 'Error: No suitable connection'
        return 2, '', 'unsupported in the fake: %r' % (a,)

    def _joinable(self, p):
        return p['ssid'] in self.visible and self.visible[p['ssid']] == p['psk']

    def added(self):
        return [c for c in self.calls if c[:2] == ['nmcli', 'connection'] and 'add' in c[:4]]


def install(nm):
    wifi.run = nm.run
    wifi._now = lambda: CLOCK[0]
    wifi._uptime = lambda: UPTIME

    def sleep(s):
        CLOCK[0] += s
    wifi._sleep = sleep
    wifi.log = LOGS.append
    LOGS.clear()
    wifi._secrets[:] = []


def sup_for(text, **kw):
    nm = FakeNM(**kw)
    install(nm)
    return nm, wifi.Supervisor(wifi.parse_config(text))


def logs():
    return '\n'.join(LOGS)


def run_for(sup, seconds, until=None):
    """The service loop, in virtual time: a check every CHECK_S. Returns the seconds elapsed (stops when until() is true)."""
    t0 = CLOCK[0]
    while CLOCK[0] - t0 < seconds:
        if until and until():
            break
        wifi._sleep(wifi.CHECK_S)
        sup.tick()
    return CLOCK[0] - t0


# ----------------------------------------------------------------------------------------------- pure functions
def t_config(c):
    cfg = wifi.parse_config('\ufeff# comment\r\nssid = My Home \r\nPASSWORD= with spaces  \r\nHIDDEN= 1 \r\n'
                            'AP_SSID=Guitar\r\nAP_PASSWORD=accesspoint1\r\nOTHER=1\r\n')
    c.eq(cfg['SSID'], 'My Home', 'SSID: surrounding spaces removed, key is case-insensitive')
    c.eq(cfg['PASSWORD'], ' with spaces  ', 'PASSWORD: spaces kept (they can be part of the password)')
    c.eq((cfg['HIDDEN'], cfg['AP_SSID'], cfg['AP_PASSWORD']), ('1', 'Guitar', 'accesspoint1'), 'other keys')
    c.check('OTHER' not in cfg, 'unknown keys ignored')
    c.eq(wifi.parse_config(b'\xef\xbb\xbfSSID=Bytes\nPASSWORD=\n')['SSID'], 'Bytes', 'bytes with a UTF-8 BOM')
    c.eq(wifi.parse_config('')['SSID'], '', 'empty file')
    c.eq(wifi.parse_config('# SSID=Commented\n')['SSID'], '', 'commented line ignored')
    c.eq(wifi.parse_config('SSID=A=B\nPASSWORD=x=y=z\n')['PASSWORD'], 'x=y=z', 'the first "=" separates key and value')

    with tempfile.TemporaryDirectory() as d:
        c.eq(wifi.read_config(os.path.join(d, 'absent'))['SSID'], '', 'missing file: empty setting')
        p = os.path.join(d, 'wifi.txt')
        with open(p, 'w', encoding='utf-8') as f:
            f.write('SSID=File\nPASSWORD=mypassword1\n')
        c.eq(wifi.read_config(p)['SSID'], 'File', 'reading a file')

    install(FakeNM())
    cfg = wifi.parse_config
    c.eq(wifi.target_from(cfg('')), None, 'nothing requested')
    c.eq(wifi.target_from(cfg('SSID=Open\n')), {'ssid': 'Open', 'psk': '', 'hidden': False}, 'open network')
    c.eq(wifi.target_from(cfg('SSID=R\nPASSWORD=mypassword1\nHIDDEN=oui\n'))['hidden'], True, 'hidden network (oui)')
    c.eq(wifi.target_from(cfg('SSID=R\nPASSWORD=mypassword1\nHIDDEN=0\n'))['hidden'], False, 'HIDDEN=0')
    c.eq(wifi.target_from(cfg('SSID=R\nPASSWORD=short\n')), None, 'password too short: setting ignored')
    c.contains(logs(), 'invalid password', 'and reported in the log')
    c.eq(wifi.target_from(cfg('SSID=' + '\u00e9' * 17 + '\nPASSWORD=mypassword1\n')), None, 'SSID longer than 32 bytes ignored')
    c.eq(wifi.target_from(cfg('SSID=R\nPASSWORD=' + 'ab' * 32 + '\n'))['psk'], 'ab' * 32, '64-digit hexadecimal key')
    c.eq(wifi.ap_from(cfg('')), {'ssid': 'RG2W', 'psk': 'rg2w-guitar'}, 'access point: default values')
    c.eq(wifi.ap_from(cfg('AP_SSID=G\nAP_PASSWORD=accesspoint1\n')), {'ssid': 'G', 'psk': 'accesspoint1'}, 'custom access point')
    c.eq(wifi.ap_from(cfg('AP_PASSWORD=short\n'))['psk'], 'rg2w-guitar', 'invalid access point password: default')

    c.eq(wifi.split_terse(r'a\:b:c\\d:'), ['a:b', 'c\\d', ''], 'splitting nmcli lines (escapes)')
    c.eq(wifi.split_terse(''), [''], 'empty line')


def t_iw_scan_parsing(c):
    text = ('BSS aa:bb:cc:00:00:01(on wlan0) -- associated\n\tlast seen: 1239.900s [boottime]\n\tsignal: -41.00 dBm\n'
            '\tlast seen: 100 ms ago\n\tSSID: Guillaume\n'
            'BSS aa:bb:cc:00:00:02(on wlan0)\n\tlast seen: 1220.000s [boottime]\n\tlast seen: 20000 ms ago\n\tSSID: Gone\n'
            'BSS aa:bb:cc:00:00:03(on wlan0)\n\tlast seen: 1.5s ago\n\tSSID: My Net\n'
            'BSS aa:bb:cc:00:00:04(on wlan0)\n\tlast seen: 1232.000s [boottime]\n\tSSID: Old boottime\n'
            'BSS aa:bb:cc:00:00:05(on wlan0)\n\tlast seen: 1238.000s [boottime]\n\tSSID: Recent boottime\n'
            'BSS aa:bb:cc:00:00:06(on wlan0)\n\tSSID: No age\n'
            'BSS aa:bb:cc:00:00:07(on wlan0)\n\tlast seen: 50 ms ago\n\tSSID: \n'
            'BSS aa:bb:cc:00:00:08(on wlan0)\n\tlast seen: 50 ms ago\n\tSSID: \\x00\\x00\\x00\n'
            'BSS aa:bb:cc:00:00:09(on wlan0)\n\tlast seen: 50 ms ago\n\tSSID: Caf\\xc3\\xa9 \\\\ 2\n')
    got = wifi.parse_iw_scan(text, 1240.0)
    c.eq(got, {'Guillaume', 'My Net', 'Recent boottime', 'No age', 'Caf\u00e9 \\ 2'},
         'iw scan: only the networks heard in the last %d s (ms ago, s ago, boottime), escapes decoded' % wifi.SEEN_MAX_S)
    c.eq(wifi.parse_iw_scan(text, None), {'Guillaume', 'My Net', 'Old boottime', 'Recent boottime', 'No age', 'Caf\u00e9 \\ 2'},
         'without the uptime, a "boottime" age cannot be used: the entry is kept (the "ms ago" ones still filter)')
    c.eq(wifi.parse_iw_scan('', 1240.0), set(), 'empty scan')
    c.eq(wifi.parse_iw_scan('garbage\n', 1240.0), set(), 'unreadable text')


def t_access_point_name(c):
    path = os.path.join(REPO, 'src/etc/NetworkManager/dnsmasq-shared.d/rg2w.conf')
    with open(path, encoding='utf-8') as f:
        lines = [x.strip() for x in f if x.strip() and not x.lstrip().startswith('#')]
    c.eq(lines, ['address=/rg2w/' + wifi.AP_ADDRESS.split('/')[0]],
         'the name http://rg2w leads to the access point address (%s)' % wifi.AP_ADDRESS.split('/')[0])


def t_run_masks_secrets(c):
    install(FakeNM())
    wifi.run = REAL_RUN                  # here the real function is tested (subprocess is simulated)
    wifi._secrets[:] = ['secret-password']
    done = mock.Mock(returncode=4, stdout='', stderr='Error: bad key secret-password for network')
    with mock.patch.object(wifi.subprocess, 'run', mock.Mock(return_value=done)):
        rc, out, err = wifi.run(['nmcli', 'x'])
    c.eq(rc, 4, 'return code passed on')
    c.lacks(err, 'secret-password', 'the password is masked in the errors')
    c.contains(err, '***', 'replaced by ***')
    with mock.patch.object(wifi.subprocess, 'run', mock.Mock(side_effect=subprocess.TimeoutExpired('nmcli', 1))):
        c.eq(wifi.run(['nmcli', 'x'])[0], 124, 'timeout: code 124')
    with mock.patch.object(wifi.subprocess, 'run', mock.Mock(side_effect=OSError('absent'))):
        c.eq(wifi.run(['nmcli', 'x'])[0], 127, 'program missing: code 127')
    with mock.patch.object(wifi.subprocess, 'run', mock.Mock(return_value=done)) as r:
        wifi.run(['nmcli', 'x'])
    c.eq(r.call_args[1]['env']['LC_ALL'], 'C', 'nmcli is run in English (its text is parsed)')


# ----------------------------------------------------------------------------------------------- boot scenarios
def t_boot_target_ok(c):
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n', visible={'Home': 'secretpass1'})
    sup.start()
    c.eq((nm.state, nm.active), ('connected', 'rg2w-wifi'), 'connected to the wifi.txt network')
    c.check('rg2w-ap' not in nm.profiles, 'no access point')
    add = nm.added()
    c.eq(len(add), 1, 'a single profile created')
    c.eq(add[0][3:5], ['save', 'no'], 'profile created with "save no": never written to disk')
    c.lacks(logs(), 'secretpass1', 'the password is not in the log')
    c.contains(logs(), 'Connected: Home', 'log: connected')
    n = len(nm.calls)
    sup.tick()
    c.eq(len(nm.calls) - n, 1, 'monitoring: a single request when everything is fine')


def t_boot_wrong_password_falls_back(c):
    nm, sup = sup_for('SSID=Home\nPASSWORD=wrongpass1\n', visible={'Home': 'rightpass1'})
    nm.add_known('OtherNet', 'OtherNet', 'gpass12345')
    sup.start()
    c.eq(nm.active, 'OtherNet', 'password refused: back to the already known network')
    c.check('rg2w-wifi' not in nm.profiles, 'the failed profile is deleted')
    c.check('rg2w-ap' not in nm.profiles, 'no access point as long as a network works')
    c.contains(logs(), 'failed', 'the failure is logged')
    c.lacks(logs(), 'wrongpass1', 'without the password')


def t_boot_no_network_starts_ap(c):
    nm, sup = sup_for('SSID=Missing\nPASSWORD=mypassword1\nAP_SSID=MyGuitar\nAP_PASSWORD=accesspoint1\n')
    sup.start()
    c.eq(nm.active, 'rg2w-ap', 'nothing in range: fallback access point')
    ap = nm.profiles['rg2w-ap']
    c.eq((ap['ssid'], ap['psk'], ap['mode']), ('MyGuitar', 'accesspoint1', 'ap'), 'access point name, password and mode')
    kv = ap['kv']
    c.eq(kv['wifi-sec.key-mgmt'], 'wpa-psk', 'protected access point (WPA2)')
    c.eq(kv['ipv4.addresses'], '192.168.4.1/24', 'address 192.168.4.1')
    c.eq(kv['connection.autoconnect'], 'no', 'never auto-connected')
    c.contains(logs(), 'fallback access point "MyGuitar" active', 'log')
    c.lacks(logs(), 'accesspoint1', 'access point password absent from the log')
    c.check(wifi._now() >= 1000, 'virtual time used')

    nm, sup = sup_for('')
    sup.start()
    c.eq(nm.profiles['rg2w-ap']['psk'], 'rg2w-guitar', 'default access point: default password')
    c.eq(nm.profiles['rg2w-ap']['ssid'], 'RG2W', 'default name RG2W')


def t_boot_variants(c):
    # NetworkManager has already connected to the right network: nothing is created
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n', visible={'Home': 'secretpass1'}, state='connected', active='Home-nm')
    nm.profiles['Home-nm'] = {'ssid': 'Home', 'psk': 'secretpass1', 'mode': 'infrastructure', 'args': []}
    sup.start()
    c.eq(nm.added(), [], 'already connected to the requested network: no profile created')
    c.eq(nm.active, 'Home-nm', 'connection kept')

    # connected elsewhere while wifi.txt asks for another visible network: switch
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n', visible={'Home': 'secretpass1'}, state='connected', active='OtherNet')
    nm.add_known('OtherNet', 'OtherNet', 'gpass12345')
    sup.start()
    c.eq(nm.active, 'rg2w-wifi', 'wifi.txt wins over another known network')

    # no setting: keep the known network
    nm, sup = sup_for('', visible={'OtherNet': 'gpass12345'}, state='connected', active='OtherNet')
    nm.add_known('OtherNet', 'OtherNet', 'gpass12345')
    sup.start()
    c.eq((nm.active, nm.added()), ('OtherNet', []), 'without wifi.txt: known network kept')

    # open network
    nm, sup = sup_for('SSID=Cafe\n', visible={'Cafe': None})
    sup.start()
    c.eq(nm.active, 'rg2w-wifi', 'open network joined')
    c.check('wifi-sec.psk' not in nm.profiles['rg2w-wifi']['kv'], 'no password in the profile')

    # hidden network: not in the scan, but reachable
    nm, sup = sup_for('SSID=Hidden\nPASSWORD=secretpass1\nHIDDEN=1\n', visible={'Hidden': 'secretpass1'}, hidden={'Hidden'})
    sup.start()
    c.eq(nm.active, 'rg2w-wifi', 'hidden network joined without being listed')
    c.eq(nm.profiles['rg2w-wifi']['kv']['802-11-wireless.hidden'], 'yes', 'profile marked hidden')
    nm, sup = sup_for('SSID=Hidden\nPASSWORD=secretpass1\n', visible={'Hidden': 'secretpass1'}, hidden={'Hidden'})
    sup.start()
    c.eq(nm.active, 'rg2w-ap', 'hidden network not declared: access point')

    # SSID with a colon (nmcli escaping)
    nm, sup = sup_for('SSID=My:Network\nPASSWORD=secretpass1\n', visible={'My:Network': 'secretpass1'})
    sup.start()
    c.eq(nm.active, 'rg2w-wifi', 'SSID containing ":" joined')
    n = len(nm.calls)
    sup.acquire()
    c.eq(len(nm.added()), 1, 'already connected to "My:Network": profile_ssid compares the names correctly (%d calls)' % (len(nm.calls) - n))

    # interface blocked (rfkill) at startup
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n', visible={'Home': 'secretpass1'}, blocked=True)
    sup.start()
    c.check(nm.unblocked >= 1, 'rfkill unblock called')
    c.eq(nm.active, 'rg2w-wifi', 'connected after the unblock')

    # service restarted while the access point is active
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n', visible={'Home': 'secretpass1'}, state='connected', active='rg2w-ap')
    nm.profiles['rg2w-ap'] = {'ssid': 'RG2W', 'psk': 'x', 'mode': 'ap', 'args': []}
    sup.start()
    c.contains(logs(), 'Leaving the access point', 'the existing access point is left')
    c.eq(nm.active, 'rg2w-wifi', 'and the requested network is joined')

    # interface missing
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n')
    nm.run_orig = nm.run
    wifi.run = lambda args, timeout=60: (0, 'eth0:ethernet:unavailable:--', '') if 'status' in args else nm.run(args, timeout)
    sup.start()
    c.eq(nm.added(), [], 'no wlan0 interface: nothing is created')
    c.contains(logs(), 'Interface wlan0 unavailable', 'and it is said')


# ----------------------------------------------------------------------------------------------- monitoring
def t_tick_lost_and_recover(c):
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n', visible={'Home': 'secretpass1'})
    sup.start()
    nm.state, nm.active = 'disconnected', ''            # the network disappears
    sup.tick()
    c.check(sup.lost_since is not None, 'loss detected')
    c.eq(nm.state, 'disconnected', 'no immediate intervention (micro-outage)')
    CLOCK[0] += wifi.LOST_S
    sup.tick()
    c.eq((nm.state, nm.active), ('connected', 'rg2w-wifi'), 'after %d s: new attempt succeeds' % wifi.LOST_S)
    c.contains(logs(), 'new attempt', 'logged')
    nm.state = 'connecting'
    sup.tick()
    c.eq(nm.state, 'connecting', 'connection in progress: left alone')


def t_lost_network_opens_access_point_at_once(c):
    # connected to the phone's hotspot, which is switched off
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=secretpass1\nAP_PASSWORD=accesspoint1\n', visible={'Guillaume': 'secretpass1'})
    nm.profiles['Guillaume'] = {'ssid': 'Guillaume', 'psk': 'secretpass1', 'mode': 'infrastructure', 'args': []}   # golden profile
    sup.start()
    c.eq(nm.active, 'rg2w-wifi', 'start: connected to Guillaume')
    nm.drop('Guillaume')
    n = len(nm.calls)
    t = run_for(sup, 120, until=lambda: nm.active == 'rg2w-ap')
    c.eq(nm.active, 'rg2w-ap', 'hotspot off: the access point RG2W opens by itself')
    c.check(t <= wifi.LOST_S + 2 * wifi.CHECK_S, 'and without waiting: %d s of checks (limit %d s)' % (t, wifi.LOST_S + 2 * wifi.CHECK_S))
    c.eq(nm.profiles['rg2w-ap']['ssid'], 'RG2W', 'named RG2W')
    c.eq(len([x for x in nm.calls[n:] if 'up' in x and 'rg2w-wifi' in x]), 0, 'no connection attempt to the absent network (no 30 s wait)')
    c.eq(len([x for x in nm.calls[n:] if 'device' in x and 'connect' in x]), 0, 'the golden profile of an absent network is not tried either')

    # NetworkManager and the radio still list the hotspot switched off a moment ago: it must not count
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=secretpass1\n', visible={'Guillaume': 'secretpass1'})
    sup.start()
    nm.drop('Guillaume', stale=True)
    n = len(nm.calls)
    run_for(sup, 120, until=lambda: nm.active == 'rg2w-ap')
    c.eq(nm.active, 'rg2w-ap', 'stale lists (nmcli and iw): access point all the same')
    ups = [x for x in nm.calls[n:] if x[:2] == ['nmcli', '--wait'] and 'up' in x and 'rg2w-wifi' in x]
    c.eq(len(ups), 0, 'no attempt to join the network heard 20 s ago (%d)' % len(ups))

    # "connecting" for too long counts as a loss
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n')
    sup.start()
    c.eq(nm.active, 'rg2w-ap', 'start without network: access point')
    nm.state, nm.active = 'connecting', ''
    n = len(nm.added())
    run_for(sup, wifi.CONNECTING_MAX_S - wifi.CHECK_S)
    c.eq(len(nm.added()), n, 'connecting for less than %d s: nothing is done' % wifi.CONNECTING_MAX_S)
    run_for(sup, 2 * wifi.CHECK_S + 1)
    c.eq(nm.active, 'rg2w-ap', 'connecting for more than %d s: access point' % wifi.CONNECTING_MAX_S)

    # an access point that cannot start: attempts are spaced, the log is not flooded
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n')
    nm.ap_fail = True
    sup.start()
    n = len([x for x in nm.added() if 'rg2w-ap' in x])
    LOGS.clear()
    run_for(sup, 200)
    tries = len([x for x in nm.added() if 'rg2w-ap' in x]) - n
    c.check(tries <= 200 // wifi.RETRY_MIN_S + 1, 'access point impossible: %d attempts in 200 s (at most one every %d s)' % (tries, wifi.RETRY_MIN_S))
    c.check(len([x for x in LOGS if 'impossible' in x]) <= 1, 'the failure is logged once')


def t_access_point_scans_and_rejoins(c):
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=secretpass1\n')
    sup.start()
    c.eq(nm.active, 'rg2w-ap', 'no network: access point')
    c.eq(len(nm.scans()), 1, 'startup: a single scan (iw) for the whole attempt')
    c.eq(len(nm.nmcli_scans()), 0, 'nmcli did not scan (iw gives a fresh answer)')
    LOGS.clear()
    n0 = len(nm.scans())
    run_for(sup, 60)
    c.eq(nm.active, 'rg2w-ap', 'the network is still absent: the access point stays')
    k = len(nm.scans()) - n0
    c.check(3 <= k <= 4, 'one scan every %d s: %d scans in 60 s' % (wifi.SCAN_S, k))
    c.eq(len(nm.nmcli_scans()), 0, 'never nmcli (it cannot scan in access point mode)')
    c.eq(len(LOGS), 0, 'nothing in the log while nothing changes (%d lines)' % len(LOGS))
    c.check(not [x for x in nm.calls if x[:3] == ['nmcli', 'connection', 'delete'] and 'rg2w-ap' in x[3:]][1:],
            'the access point never flickers between two scans')

    nm.visible['Guillaume'] = 'secretpass1'            # the hotspot is switched on
    t = run_for(sup, 120, until=lambda: nm.active == 'rg2w-wifi')
    c.eq(nm.active, 'rg2w-wifi', 'the guitar joins Guillaume by itself')
    c.check(t <= wifi.SCAN_S + wifi.CHECK_S, 'in %d s at most after the hotspot is on (%d s)' % (wifi.SCAN_S + wifi.CHECK_S, t))
    c.check('rg2w-ap' not in nm.profiles, 'access point closed')
    c.contains(logs(), 'Connected: Guillaume', 'log: connected')
    c.eq(sup.join_backoff, wifi.JOIN_BACKOFF_MIN_S, 'pause reset')

    # and back again: hotspot off, access point, hotspot on, ... (several round trips)
    for i in range(3):
        nm.drop('Guillaume')
        run_for(sup, 120, until=lambda: nm.active == 'rg2w-ap')
        c.eq(nm.active, 'rg2w-ap', 'round trip %d: hotspot off -> access point' % (i + 1))
        nm.visible['Guillaume'] = 'secretpass1'
        run_for(sup, 120, until=lambda: nm.active == 'rg2w-wifi')
        c.eq(nm.active, 'rg2w-wifi', 'round trip %d: hotspot on -> Guillaume' % (i + 1))

    # known network (not wifi.txt) coming into range
    nm, sup = sup_for('')
    nm.profiles['Guillaume'] = {'ssid': 'Guillaume', 'psk': 'gpass12345', 'mode': 'infrastructure', 'args': []}
    sup.start()
    c.eq(nm.active, 'rg2w-ap', 'known network absent: access point')
    nm.visible['Guillaume'] = 'gpass12345'
    run_for(sup, 60, until=lambda: nm.active == 'Guillaume')
    c.eq(nm.active, 'Guillaume', 'known network back: joined')

    # nothing to join: no scan at all
    nm, sup = sup_for('')
    sup.start()
    n = len(nm.scans())
    run_for(sup, 90)
    c.eq(len(nm.scans()), n, 'no network configured or known: no scan, the access point stays')
    c.eq(nm.active, 'rg2w-ap', 'access point kept')

    # the radio heard the network a moment ago (cache): not enough to leave the access point
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=secretpass1\n', visible={'Guillaume': 'secretpass1'})
    sup.start()
    nm.drop('Guillaume', stale=True)
    n = len(nm.added())
    run_for(sup, 90)
    c.eq(nm.active, 'rg2w-ap', 'old entry in the scan: the access point stays')
    c.eq(len([x for x in nm.added()[n:] if 'rg2w-wifi' in x]), 0, 'and nothing is tried')


def t_access_point_in_use_is_kept(c):
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=secretpass1\n')
    sup.start()
    nm.clients = 1
    nm.visible['Guillaume'] = 'secretpass1'
    n = len(nm.scans())
    run_for(sup, 120)
    c.eq(nm.active, 'rg2w-ap', 'a device uses the access point: it is never shut down')
    c.eq(len(nm.scans()), n, 'and no scan is made (it would cut the device off)')
    nm.clients = 0
    run_for(sup, 60, until=lambda: nm.active == 'rg2w-wifi')
    c.eq(nm.active, 'rg2w-wifi', 'the device leaves: Guillaume is joined within the next scan')


def t_access_point_scan_failures(c):
    # iw busy once (NetworkManager scanning at the same time): one more try
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=secretpass1\n')
    sup.start()
    nm.visible['Guillaume'] = 'secretpass1'
    nm.busy_once = True
    run_for(sup, 60, until=lambda: nm.active == 'rg2w-wifi')
    c.eq(nm.active, 'rg2w-wifi', 'scan "busy": second try, then joined')

    # the driver cannot scan in access point mode: blind retry every AP_RETRY_S, said once
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=secretpass1\n')
    sup.start()
    nm.scan_rc, nm.scan_err = 240, 'command failed: Operation not supported (-95)'
    nm.visible['Guillaume'] = 'secretpass1'
    LOGS.clear()
    t = run_for(sup, wifi.AP_RETRY_S + 3 * wifi.SCAN_S, until=lambda: nm.active == 'rg2w-wifi')
    c.eq(nm.active, 'rg2w-wifi', 'scan impossible: the periodic retry still brings the network back')
    c.check(t >= wifi.AP_RETRY_S - wifi.SCAN_S, 'not before the blind delay (%d s)' % t)
    c.eq(logs().count('Scan impossible while the access point is active'), 1, 'the limitation is logged once')

    # scan failing for another reason: patience, then the blind retry
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=secretpass1\n')
    sup.start()
    nm.scan_rc, nm.scan_err = 240, 'command failed: Invalid argument (-22)'
    run_for(sup, 5 * wifi.SCAN_S)
    c.eq(sup.ap_scan_dead, False, 'a few failures: not given up yet')
    run_for(sup, 3 * wifi.SCAN_S)
    c.eq(sup.ap_scan_dead, True, 'six failures in a row: blind mode')

    # hidden network: it cannot be seen by a scan, blind retry
    nm, sup = sup_for('SSID=Hidden\nPASSWORD=secretpass1\nHIDDEN=1\n', visible={}, hidden={'Hidden'})
    sup.start()
    c.eq(nm.active, 'rg2w-ap', 'hidden network absent: access point')
    n = len(nm.scans())
    run_for(sup, wifi.AP_RETRY_S - 2 * wifi.SCAN_S)
    c.eq(len(nm.scans()), n, 'hidden network: no useless scan')
    nm.visible['Hidden'] = 'secretpass1'
    run_for(sup, wifi.AP_RETRY_S + 2 * wifi.SCAN_S, until=lambda: nm.active == 'rg2w-wifi')
    c.eq(nm.active, 'rg2w-wifi', 'hidden network: found by the blind retry')


def t_visible_network_not_joined(c):
    # the network is heard but refuses the password: the access point comes back and does not flicker every 15 s
    nm, sup = sup_for('SSID=Guillaume\nPASSWORD=wrongpass1\n')
    sup.start()
    nm.visible['Guillaume'] = 'rightpass1'
    LOGS.clear()
    run_for(sup, 600)
    c.eq(nm.active, 'rg2w-ap', 'wrong password: the access point is still there afterwards')
    tries = len([x for x in nm.added() if 'rg2w-wifi' in x])
    c.check(2 <= tries <= 6, 'attempts spaced by a growing pause: %d in 10 minutes' % tries)
    c.contains(logs(), 'next attempt in 60 s', 'the pause is logged')
    c.contains(logs(), 'next attempt in 120 s', 'it doubles')
    c.lacks(logs(), 'wrongpass1', 'password never in the log')
    sup.join_block_until = 0
    nm.visible['Guillaume'] = 'wrongpass1'
    run_for(sup, 60, until=lambda: nm.active == 'rg2w-wifi')
    c.eq(nm.active, 'rg2w-wifi', 'password corrected on the phone side: joined')
    c.eq(sup.join_backoff, wifi.JOIN_BACKOFF_MIN_S, 'pause reset after a success')
    for _ in range(12):
        sup.join_backoff = min(sup.join_backoff * 2, wifi.JOIN_BACKOFF_MAX_S)
    c.eq(sup.join_backoff, wifi.JOIN_BACKOFF_MAX_S, 'the pause is capped at %d s' % wifi.JOIN_BACKOFF_MAX_S)


def t_known_network_choice(c):
    # nothing known is in range: the golden profile is not tried (no waiting), straight to the access point
    nm, sup = sup_for('')
    nm.profiles['Golden'] = {'ssid': 'Golden', 'psk': 'gpass12345', 'mode': 'infrastructure', 'args': []}
    sup.start()
    c.eq(nm.active, 'rg2w-ap', 'known network out of range: access point')
    c.check(not [x for x in nm.calls if 'device' in x and 'connect' in x], 'without trying the known network')
    # a known hidden network cannot be heard: it is still tried
    nm, sup = sup_for('')
    nm.profiles['Hid'] = {'ssid': 'Hid', 'psk': 'gpass12345', 'mode': 'infrastructure', 'args': []}
    nm.visible['Hid'] = 'gpass12345'
    nm.hidden.add('Hid')
    nm.hidden_profiles.add('Hid')
    sup.start()
    c.eq(nm.active, 'Hid', 'known hidden network: tried and joined')
    # scan impossible (iw and nmcli): everything is tried
    nm, sup = sup_for('')
    nm.add_known('Golden', 'Golden', 'gpass12345')
    nm.scan_rc, nm.scan_err = 240, 'command failed: Operation not supported (-95)'
    base = nm.run
    nm.run = lambda args, timeout=60: (1, '', 'scan failed') if args[:1] == ['nmcli'] and 'list' in args else base(args, timeout)
    install(nm)
    wifi.run = nm.run
    sup2 = wifi.Supervisor(wifi.parse_config(''))
    sup2.start()
    c.eq(nm.active, 'Golden', 'no scan works: the known network is tried anyway')


def t_tick_access_point(c):
    # "iw" missing: no way to know whether someone uses the access point -> it stays, a single warning
    nm, sup = sup_for('SSID=Home\nPASSWORD=secretpass1\n')
    sup.start()
    nm.iw_rc = 127
    nm.visible['Home'] = 'secretpass1'
    run_for(sup, 120)
    c.eq(logs().count('Command "iw" unavailable'), 1, '"iw" warning only once')
    c.eq(nm.active, 'rg2w-ap', 'and the access point stays in place')

    # blind retry (hidden network still absent): the access point comes back without noise in the log
    nm, sup = sup_for('SSID=Hid\nPASSWORD=secretpass1\nHIDDEN=1\n')
    sup.start()
    LOGS.clear()
    n = len([x for x in nm.added() if 'rg2w-ap' in x])
    run_for(sup, 3 * wifi.AP_RETRY_S + 10)
    c.eq(nm.active, 'rg2w-ap', 'the access point comes back while the network is still absent')
    c.check(len([x for x in nm.added() if 'rg2w-ap' in x]) - n >= 2, 'it was recreated at each blind retry')
    c.eq(len(LOGS), 0, 'without filling the log (%d lines)' % len(LOGS))
    c.eq(sup.quiet, False, 'quiet mode reset')


def t_loop_and_main(c):
    nm, sup = sup_for('')
    calls = {'tick': 0, 'sleep': 0}

    def tick():
        calls['tick'] += 1
        raise RuntimeError('boom')

    def sleep(s):
        calls['sleep'] += 1
        if calls['sleep'] > 4:
            raise KeyboardInterrupt
    sup.start = lambda: (_ for _ in ()).throw(RuntimeError('start failed'))
    sup.tick = tick
    wifi._sleep = sleep
    with mock.patch.object(wifi.traceback, 'print_exc'):
        try:
            sup.loop()
        except KeyboardInterrupt:
            pass
    c.eq(calls['tick'], 4, 'monitoring continues despite errors (startup and monitoring)')

    install(FakeNM())
    wifi.run = lambda args, timeout=60: (127, '', 'not found')
    wifi._sleep = lambda s: (_ for _ in ()).throw(SystemExit)
    with mock.patch.object(wifi.signal, 'signal'):
        try:
            wifi.main()
        except SystemExit:
            pass
    c.contains(logs(), 'nmcli not found', 'without nmcli: clear message, the service stays inactive')


def main():
    c = Checker('wifi')
    for fn in (t_config, t_iw_scan_parsing, t_access_point_name, t_run_masks_secrets, t_boot_target_ok, t_boot_wrong_password_falls_back,
               t_boot_no_network_starts_ap, t_boot_variants, t_tick_lost_and_recover,
               t_lost_network_opens_access_point_at_once, t_access_point_scans_and_rejoins, t_access_point_in_use_is_kept,
               t_access_point_scan_failures, t_visible_network_not_joined, t_known_network_choice, t_tick_access_point,
               t_loop_and_main):
        print('-', fn.__name__)
        c.run(fn)
    c.done()


if __name__ == '__main__':
    main()
