#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RG2W - WiFi supervision (systemd service guitarfx-wifi).

Settings: /boot/firmware/wifi.txt (FAT boot partition, editable from a PC or from the web page)

    SSID=MyNetwork
    PASSWORD=MyPassword           (8 to 63 characters; empty = open network)
    # optional:
    HIDDEN=1                      (hidden network)
    AP_SSID=RG2W                  (name of the fallback access point)
    AP_PASSWORD=rg2w-guitar       (8 to 63 characters)

What the service does:
  1. at startup, connects the Pi to the wifi.txt network (if that network is in range);
  2. failing that, keeps / resumes a network already known to NetworkManager;
  3. failing that, creates the fallback access point (WPA2) so the WiFi can be set from the web page;
  4. then watches every 5 s: network lost -> the access point is opened a few seconds later (no long wait);
     access point without clients -> a scan every 15 s, and as soon as the network is in range again the Pi
     leaves the access point and joins it; an access point in use by a device is never shut down.

Principles: no setting is written permanently into NetworkManager (its profile folder is a RAM overlay,
the golden profile stays the safe value); wifi.txt is only read when the service starts (systemctl restart
guitarfx-wifi to apply); the password is never written to the log.
"""
import os
import re
import signal
import subprocess
import sys
import time
import traceback

WIFI_FILE = '/boot/firmware/wifi.txt'
IFACE = 'wlan0'
PROFILE = 'rg2w-wifi'          # network requested by wifi.txt
AP_PROFILE = 'rg2w-ap'         # fallback access point
DEFAULT_AP_SSID = 'RG2W'
DEFAULT_AP_PASSWORD = 'rg2w-guitar'
AP_ADDRESS = '192.168.4.1/24'

SETTLE_S = 45                  # maximum wait for NetworkManager's auto-connection at startup
CHECK_S = 5                    # monitoring period (the state of the interface is cheap to read)
SCAN_S = 15                    # access point active: look for the network every 15 s
LOST_S = 5                     # network lost for this long -> we step in (filters a micro-outage)
CONNECTING_MAX_S = 30          # "connecting" for this long counts as lost
RETRY_MIN_S = 20               # minimum delay between two attempts after a loss (a failing access point must not loop)
AP_RETRY_S = 120               # scan impossible in access point mode (or hidden network): blind retry every 2 minutes
JOIN_BACKOFF_MIN_S = 60        # network visible but not joined (password refused...): first pause
JOIN_BACKOFF_MAX_S = 600       # ... doubled after each failure, up to 10 minutes
SEEN_MAX_S = 6                 # a network not heard for this long (iw scan) is no longer in range
CONNECT_WAIT_S = 30
AP_WAIT_S = 25

_now = time.monotonic          # replaceable by the tests
_sleep = time.sleep
_secrets = []                  # values masked in the log


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- wifi.txt
KEYS = ('SSID', 'PASSWORD', 'HIDDEN', 'AP_SSID', 'AP_PASSWORD')


def parse_config(raw):
    """Text of wifi.txt -> dict. Tolerates BOM (Notepad), Windows line endings, comments, spaces around keys."""
    text = raw.decode('utf-8-sig', errors='replace') if isinstance(raw, bytes) else raw.lstrip('\ufeff')
    cfg = {k: '' for k in KEYS}
    for line in re.split(r'\r\n|\n|\r', text):
        s = line.lstrip()
        if not s or s.startswith('#') or '=' not in s:
            continue
        key, value = s.split('=', 1)
        key = key.strip().upper()
        if key in cfg:
            cfg[key] = value.strip() if key in ('SSID', 'AP_SSID', 'HIDDEN') else value
    return cfg


def read_config(path=None):
    try:
        with open(path or WIFI_FILE, 'rb') as f:
            return parse_config(f.read())
    except OSError:
        return {k: '' for k in KEYS}


def _psk_ok(pw):
    return 8 <= len(pw) <= 63 or re.fullmatch(r'[0-9a-fA-F]{64}', pw) is not None


def target_from(cfg):
    """Requested network: {'ssid','psk','hidden'} or None (nothing requested / unusable setting)."""
    ssid, pw = cfg['SSID'], cfg['PASSWORD']
    if not ssid:
        return None
    if len(ssid.encode('utf-8')) > 32:
        log('wifi.txt: SSID too long (32 bytes maximum), setting ignored')
        return None
    if pw and not _psk_ok(pw):
        log('wifi.txt: invalid password (8 to 63 characters), setting ignored')
        return None
    return {'ssid': ssid, 'psk': pw, 'hidden': cfg['HIDDEN'].lower() in ('1', 'yes', 'true', 'oui', 'on')}


def ap_from(cfg):
    ssid = cfg['AP_SSID']
    if not ssid or len(ssid.encode('utf-8')) > 32:
        ssid = DEFAULT_AP_SSID
    pw = cfg['AP_PASSWORD']
    if not _psk_ok(pw):
        if pw:
            log('wifi.txt: invalid AP_PASSWORD (8 to 63 characters), default password used')
        pw = DEFAULT_AP_PASSWORD
    return {'ssid': ssid, 'psk': pw}


# ---------------------------------------------------------------- NetworkManager
def mask(text):
    for s in _secrets:
        if s and len(s) >= 4:
            text = text.replace(s, '***')
    return text


def run(args, timeout=60):
    """(code, output, error). LC_ALL=C: nmcli texts are parsed (states, "yes"), they must not be translated."""
    env = dict(os.environ, LC_ALL='C', LANG='C')
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or '').strip(), mask((p.stderr or '').strip())
    except subprocess.TimeoutExpired:
        return 124, '', 'timeout: ' + ' '.join(args[:3])
    except OSError as e:
        return 127, '', str(e)


def split_terse(line):
    """Split an "nmcli -t -e yes" line: separator ':'; '\\:' and '\\\\' are ordinary characters."""
    out, cur, esc = [], '', False
    for ch in line:
        if esc:
            cur += ch
            esc = False
        elif ch == '\\':
            esc = True
        elif ch == ':':
            out.append(cur)
            cur = ''
        else:
            cur += ch
    out.append(cur)
    return out


def nm(*args, timeout=60):
    return run(['nmcli'] + list(args), timeout)


def device_state():
    """(state, active profile): connected | connecting | disconnected | unavailable | unmanaged | missing | error."""
    rc, out, _ = nm('-t', '-e', 'yes', '-f', 'DEVICE,TYPE,STATE,CONNECTION', 'device', 'status', timeout=20)
    if rc != 0:
        return 'error', ''
    for line in out.splitlines():
        f = split_terse(line)
        if len(f) >= 4 and f[0] == IFACE:
            state = f[2]
            for prefix in ('connecting', 'connected', 'deactivating'):
                if state.startswith(prefix):
                    state = prefix
            return state, ('' if f[3] == '--' else f[3])
    return 'missing', ''


def profile_ssid(name):
    """SSID of a profile. "connection show" is in multiline mode: the value is not necessarily escaped."""
    rc, out, _ = nm('-t', '-f', '802-11-wireless.ssid', 'connection', 'show', 'id', name, timeout=20)
    for line in out.splitlines():
        key, sep, value = line.partition(':')
        if sep and key == '802-11-wireless.ssid':
            if re.search(r'\\[:\\]', value):          # escaped value ("\:" or "\\")
                value = re.sub(r'\\([:\\])', r'\1', value)
            return value
    return ''


def profile_hidden(name):
    """True if the profile is for a hidden network (it cannot be seen in a scan)."""
    rc, out, _ = nm('-t', '-f', '802-11-wireless.hidden', 'connection', 'show', 'id', name, timeout=20)
    for line in out.splitlines():
        key, sep, value = line.partition(':')
        if sep and key == '802-11-wireless.hidden':
            return value.strip().lower() in ('yes', 'true', '1')
    return False


def client_profiles():
    """WiFi profiles (other than the fallback access point) known to NetworkManager."""
    rc, out, _ = nm('-t', '-e', 'yes', '-f', 'NAME,TYPE', 'connection', 'show', timeout=20)
    names = []
    for line in out.splitlines():
        f = split_terse(line)
        if len(f) >= 2 and f[1] in ('802-11-wireless', 'wifi') and f[0] not in (AP_PROFILE, PROFILE):
            names.append(f[0])
    return names


def scan_ssids():
    """Set of visible SSIDs, or None if scanning is impossible."""
    rc, out, _ = nm('-t', '-e', 'yes', '-f', 'SSID', 'device', 'wifi', 'list', '--rescan', 'yes', 'ifname', IFACE,
                    timeout=45)
    if rc != 0:
        return None
    return {split_terse(line)[0] for line in out.splitlines() if line}


_AGO = re.compile(r'last seen:\s*(\d+(?:\.\d+)?)\s*(ms|s)\s+ago')
_BOOT = re.compile(r'last seen:\s*(\d+(?:\.\d+)?)s\s*\[boottime\]')


def _uptime():
    try:
        with open('/proc/uptime') as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _iw_unescape(text):
    """SSID as printed by iw: printable characters as they are, the others as \\xNN, the backslash doubled."""
    out = bytearray()
    i = 0
    while i < len(text):
        if text[i] == '\\' and re.fullmatch(r'x[0-9a-fA-F]{2}', text[i + 1:i + 4]):
            out.append(int(text[i + 2:i + 4], 16))
            i += 4
        elif text[i] == '\\' and text[i + 1:i + 2] == '\\':
            out.append(0x5c)
            i += 2
        else:
            out += text[i].encode('utf-8')
            i += 1
    return out.decode('utf-8', errors='replace')


def parse_iw_scan(text, uptime=None):
    """Text of `iw dev wlan0 scan` -> set of the SSIDs heard in the last SEEN_MAX_S seconds.

    iw also lists the networks it heard up to 30 s ago: right after a hotspot is switched off, they must not count.
    Age of an entry: "last seen: 120 ms ago" or "last seen: 1.2s ago" (all versions), or "last seen: 3361.9s [boottime]"
    (compared with the uptime). Without any age the entry is considered fresh."""
    seen = set()
    for block in re.split(r'(?m)^BSS ', text)[1:]:
        ssid, ages = '', []
        for line in block.splitlines():
            s = line.strip()
            if s.startswith('SSID:'):
                ssid = _iw_unescape(s[6:]) if s.startswith('SSID: ') else ''
                continue
            m = _AGO.match(s)
            if m:
                ages.append(float(m.group(1)) / (1000.0 if m.group(2) == 'ms' else 1.0))
                continue
            m = _BOOT.match(s)
            if m and uptime is not None:
                ages.append(max(0.0, uptime - float(m.group(1))))
        if ssid and not ssid.startswith('\x00') and (not ages or min(ages) <= SEEN_MAX_S):
            seen.add(ssid)
    return seen


def iw_scan_ssids():
    """(SSIDs in range right now, '') or (None, reason). Works in access point mode too, where nmcli cannot scan
    (and where its list can show old results)."""
    err = ''
    for attempt in range(2):
        rc, out, err = run(['iw', 'dev', IFACE, 'scan'], 30)
        if rc == 0:
            return parse_iw_scan(out, _uptime()), ''
        if 'busy' not in err.lower() or attempt:
            break
        _sleep(2)                         # NetworkManager is scanning at the same time: once more
    return None, err or 'iw failed'


def visible_ssids():
    """Networks in range right now: a fresh scan by iw (NetworkManager's list may keep a hotspot that has just been
    switched off for minutes), otherwise NetworkManager's scan. None if nothing can scan."""
    ssids, _ = iw_scan_ssids()
    return ssids if ssids is not None else scan_ssids()


def ap_clients():
    """Number of devices connected to the access point, or None if it cannot be known."""
    rc, out, _ = run(['iw', 'dev', IFACE, 'station', 'dump'], 15)
    if rc != 0:
        return None
    return sum(1 for line in out.splitlines() if line.startswith('Station '))


def unblock():
    run(['rfkill', 'unblock', 'wifi'], 10)
    nm('radio', 'wifi', 'on', timeout=15)


def delete_profile(name):
    nm('connection', 'delete', 'id', name, timeout=20)


# ---------------------------------------------------------------- superviseur
class Supervisor:
    def __init__(self, cfg):
        self.target = target_from(cfg)
        self.ap = ap_from(cfg)
        _secrets[:] = [self.ap['psk']] + ([self.target['psk']] if self.target else [])
        self.lost_since = None
        self.connecting_since = None
        self.last_try = -1e9           # last attempt after a loss
        self.next_scan = 0             # access point: next look at the networks in range
        self.next_blind = 0            # access point: next retry without scan (scan impossible, hidden network)
        self.join_block_until = 0      # network visible but not joined: pause (and its next duration)
        self.join_backoff = JOIN_BACKOFF_MIN_S
        self.ap_scan_fails = 0
        self.ap_scan_dead = False      # the driver refuses to scan while the access point is active
        self.warned_no_iw = False
        self.last_status = None
        self.quiet = False             # periodic blind retry from the access point: no repeated messages

    def say(self, status, msg):
        """One message per state change (the log must not fill up every few seconds)."""
        if status != self.last_status:
            log(msg)
            self.last_status = status

    def info(self, msg):
        if not self.quiet:
            log(msg)

    # --- elementary steps
    def settle(self):
        """Let NetworkManager finish its auto-connection (the Pi Zero 2W boots slowly)."""
        deadline = _now() + SETTLE_S
        idle_since = None
        while _now() < deadline:
            state, _ = device_state()
            if state == 'connected':
                return
            if state in ('unavailable', 'missing', 'error'):
                unblock()
                idle_since = None
            elif state == 'disconnected':
                idle_since = idle_since if idle_since is not None else _now()
                if _now() - idle_since >= 20:
                    return                # NetworkManager is no longer trying anything
            else:
                idle_since = None
            _sleep(3)

    def wait_idle(self, limit=25):
        """If NetworkManager is in the middle of connecting, give it time to finish."""
        deadline = _now() + limit
        state, conn = device_state()
        while state == 'connecting' and _now() < deadline:
            _sleep(2)
            state, conn = device_state()
        return state, conn

    def known_in_range(self, ssids, hidden_counts=True):
        """Is one of the networks already known to NetworkManager in range? (None = scan impossible: try anyway)"""
        names = client_profiles()
        if not names:
            return False
        if ssids is None:
            return True
        return any(profile_ssid(n) in ssids or (hidden_counts and profile_hidden(n)) for n in names)

    def try_target(self):
        t = self.target
        self.info('Connecting to the wifi.txt network: ' + t['ssid'])
        delete_profile(PROFILE)
        # 'save no': profile in memory only (never written to disk, neither in /etc/netplan nor elsewhere)
        args = ['connection', 'add', 'save', 'no', 'type', 'wifi', 'ifname', IFACE, 'con-name', PROFILE, 'ssid', t['ssid'],
                'connection.autoconnect', 'yes', 'connection.autoconnect-priority', '10']
        if t['hidden']:
            args += ['802-11-wireless.hidden', 'yes']
        if t['psk']:
            args += ['wifi-sec.key-mgmt', 'wpa-psk', 'wifi-sec.psk', t['psk']]
        rc, _, err = nm(*args)
        if rc != 0:
            self.info('  profile not created: ' + (err or 'unknown error'))
            return False
        rc, _, err = nm('--wait', str(CONNECT_WAIT_S), 'connection', 'up', 'id', PROFILE, 'ifname', IFACE,
                        timeout=CONNECT_WAIT_S + 20)
        state, conn = device_state()
        if rc == 0 and state == 'connected' and conn == PROFILE:
            self.info('  connected')
            return True
        self.info('  failed: ' + (err.splitlines()[0] if err else 'network unreachable or password refused'))
        delete_profile(PROFILE)           # a failed profile must not get in the way of the other networks
        return False

    def connect_any(self):
        """Let NetworkManager choose among the already known networks (golden profile, etc.)."""
        if not client_profiles():
            return False
        delete_profile(AP_PROFILE)        # "device connect" also considers non-auto profiles: we must not fall back to the access point
        nm('--wait', str(CONNECT_WAIT_S), 'device', 'connect', IFACE, timeout=CONNECT_WAIT_S + 20)
        state, conn = device_state()
        return state == 'connected' and conn != AP_PROFILE

    def start_ap(self):
        delete_profile(AP_PROFILE)
        a = self.ap
        rc, _, err = nm('connection', 'add', 'save', 'no', 'type', 'wifi', 'ifname', IFACE, 'con-name', AP_PROFILE, 'ssid', a['ssid'],
                        'connection.autoconnect', 'no',
                        '802-11-wireless.mode', 'ap', '802-11-wireless.band', 'bg', '802-11-wireless.channel', '6',
                        'wifi-sec.key-mgmt', 'wpa-psk', 'wifi-sec.proto', 'rsn', 'wifi-sec.pairwise', 'ccmp',
                        'wifi-sec.group', 'ccmp', 'wifi-sec.psk', a['psk'],
                        'ipv4.method', 'shared', 'ipv4.addresses', AP_ADDRESS, 'ipv6.method', 'ignore')
        if rc == 0:
            rc, _, err = nm('--wait', str(AP_WAIT_S), 'connection', 'up', 'id', AP_PROFILE, 'ifname', IFACE,
                            timeout=AP_WAIT_S + 20)
        self.next_scan = _now() + SCAN_S
        self.next_blind = _now() + AP_RETRY_S
        if rc == 0:
            self.say('ap', 'No network: fallback access point "%s" active (address %s)'
                     % (a['ssid'], AP_ADDRESS.split('/')[0]))
            return True
        self.say('ap-fail', 'Fallback access point impossible: ' + (err.splitlines()[0] if err else 'unknown error'))
        return False

    # --- logic
    def acquire(self):
        """Obtain a connection: wifi.txt network, otherwise a known network, otherwise the access point."""
        state, conn = self.wait_idle()
        if state in ('missing', 'error', 'unmanaged'):
            self.say('nodev', 'Interface %s unavailable (%s)' % (IFACE, state))
            return
        if state == 'unavailable':
            unblock()
            return
        if state == 'connected' and conn and conn != AP_PROFILE:
            if not self.target or profile_ssid(conn) == self.target['ssid']:
                self.say('client:' + conn, 'Connected: %s' % conn)
                return
            self.info('Connected to "%s", wifi.txt asks for "%s"' % (conn, self.target['ssid']))
        ssids = visible_ssids()           # one scan for the whole attempt (None: scan impossible)
        if self.target:
            if self.target['hidden'] or ssids is None or self.target['ssid'] in ssids:
                if self.try_target():
                    self.say('client:' + PROFILE, 'Connected: ' + self.target['ssid'])
                    return
            else:
                self.info('Network "%s" out of range' % self.target['ssid'])
        state, conn = device_state()
        if state == 'connected' and conn and conn != AP_PROFILE:
            self.say('client:' + conn, 'Connected: %s (already known network)' % conn)
            return
        if self.known_in_range(ssids) and self.connect_any():
            state, conn = device_state()
            self.say('client:' + conn, 'Connected: %s (already known network)' % conn)
            return
        self.start_ap()                   # nothing in range: the access point opens at once

    def leave_ap(self, backoff):
        """Close the access point and try the networks. backoff: the network was seen, so a failure
        (password refused, weak signal) must not make the access point flicker every 15 s."""
        delete_profile(AP_PROFILE)
        self.quiet = not backoff
        try:
            self.acquire()
        finally:
            self.quiet = False
        state, conn = device_state()
        if state == 'connected' and conn != AP_PROFILE:
            self.join_backoff, self.join_block_until = JOIN_BACKOFF_MIN_S, 0
        elif backoff:
            log('Network in range but not joined: next attempt in %d s' % self.join_backoff)
            self.join_block_until = _now() + self.join_backoff
            self.join_backoff = min(self.join_backoff * 2, JOIN_BACKOFF_MAX_S)

    def ap_tick(self):
        """Access point active: every SCAN_S, look for the network; if it is back, join it."""
        now = _now()
        if now < self.next_scan:
            return
        self.next_scan = now + SCAN_S
        if now < self.join_block_until:
            return
        if not self.target and not client_profiles():
            return                        # no network to join
        n = ap_clients()
        if n is None:
            if not self.warned_no_iw:
                log('Command "iw" unavailable: the access point will not be left until the Pi is rebooted')
                self.warned_no_iw = True
            return
        if n > 0:
            return                        # someone is using the access point: leave it alone
        if self.ap_scan_dead or (self.target and self.target['hidden']):
            if now >= self.next_blind:    # no scan possible: blind retry
                self.next_blind = now + AP_RETRY_S
                self.leave_ap(backoff=False)
            return
        ssids, err = iw_scan_ssids()
        if ssids is None:
            self.ap_scan_fails += 1
            if 'not supported' in err.lower() or self.ap_scan_fails >= 6:
                self.ap_scan_dead = True
                log('Scan impossible while the access point is active (%s): the network is retried every %d s'
                    % (err.splitlines()[0] if err else 'unknown error', AP_RETRY_S))
            return
        self.ap_scan_fails = 0
        in_range = (self.target and self.target['ssid'] in ssids) or self.known_in_range(ssids, hidden_counts=False)
        if in_range:
            self.leave_ap(backoff=True)

    def tick(self):
        state, conn = device_state()
        now = _now()
        if state == 'connected':
            self.lost_since = self.connecting_since = None
            if conn == AP_PROFILE:
                self.ap_tick()
            else:
                self.say('client:' + conn, 'Connected: %s' % conn)
            return
        if state == 'connecting':
            self.lost_since = None
            if self.connecting_since is None:
                self.connecting_since = now
            if now - self.connecting_since < CONNECTING_MAX_S:
                return                    # connection in progress: left alone
        else:
            self.connecting_since = None
            if self.lost_since is None:
                self.lost_since = now
            if now - self.lost_since < LOST_S:
                return                    # a micro-outage: wait for the next check
        if now - self.last_try < RETRY_MIN_S:
            return                        # an attempt has just failed: no tight loop
        if self.last_status != 'ap-fail':             # the access point keeps failing: said once, not at every attempt
            log('No WiFi for %d s: new attempt' % (now - (self.connecting_since if state == 'connecting' else self.lost_since)))
            self.last_status = None
        self.lost_since = self.connecting_since = None
        self.last_try = now
        self.acquire()

    def start(self):
        log('guitarfx-wifi: %s; fallback access point "%s"' % (
            ('requested network "%s"' % self.target['ssid']) if self.target else 'no network requested in wifi.txt',
            self.ap['ssid']))
        unblock()
        state, conn = device_state()
        if conn == AP_PROFILE:            # service restarted while the access point was active: start from scratch
            log('Leaving the access point (service restart)')
            delete_profile(AP_PROFILE)
        self.settle()
        self.acquire()

    def loop(self):
        try:
            self.start()
        except Exception:
            traceback.print_exc()
        while True:
            _sleep(CHECK_S)
            try:
                self.tick()
            except Exception:             # an error must never stop the monitoring
                traceback.print_exc()
                sys.stdout.flush()
                sys.stderr.flush()


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    rc, _, err = run(['nmcli', '--version'], 10)
    if rc != 0:
        log('nmcli not found (%s): service inactive' % err)
        while True:
            _sleep(3600)
    try:
        Supervisor(read_config()).loop()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
