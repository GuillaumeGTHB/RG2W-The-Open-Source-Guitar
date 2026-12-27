# WiFi

The Pi Zero 2 W only has 2.4 GHz WiFi. A small service (`guitarfx-wifi`, file
`src/usr/local/bin/guitarfx-wifi.py`) handles the connection so that the guitar is **always reachable**: on your
network if possible, otherwise on its own access point.

## At a glance

| Where the guitar is | WiFi to join | Password | Address to open |
|---|---|---|---|
| on your own network (the one set in `wifi.txt`) | your network | your own | `http://rg2w.local`, or the IP address shown at the top of the page |
| no known network: it creates its own WiFi | `RG2W` | `rg2w-guitar` (default), or the `AP_PASSWORD` line of `wifi.txt` if there is one | **`http://rg2w/`**, or `http://192.168.4.1` |

When your network disappears, the guitar opens `RG2W` by itself; it looks for your network every 15 seconds and joins it again
as soon as it is back (not while a device is connected to `RG2W`, so that your session is not cut). Type the final `/` of
`http://rg2w/`: with just `rg2w`, a browser may start a search instead of opening the page. `tools/deploy.py --first-install`
sets a random `AP_PASSWORD` and shows it once; the default `rg2w-guitar` is public.

## The `wifi.txt` file

Location: `/boot/firmware/wifi.txt` (the boot partition can be read from a PC: put the SD card in the reader).
Commented template: [`examples/wifi.txt.example`](../examples/wifi.txt.example). `tools/deploy.py --first-install` creates it
if it does not exist (empty network, random access point password).

```
SSID=MyNetwork
PASSWORD=MyPassword
#HIDDEN=1
#AP_SSID=RG2W
#AP_PASSWORD=a-password-of-your-own
```

| Key | Purpose |
|---|---|
| `SSID` | network to join (32 bytes at most). Empty = no network requested |
| `PASSWORD` | 8 to 63 characters, or 64 hexadecimal digits; empty = open network |
| `HIDDEN` | `1`, `yes`, `true`, `oui` or `on` if the network does not broadcast its name |
| `AP_SSID` | name of the fallback access point (default `RG2W`) |
| `AP_PASSWORD` | password of the fallback access point, 8 to 63 characters (default: `rg2w-guitar`, **known to everyone**, see below) |

Parsing rules: a line starting with `#` is a comment; **a comment must be on its own line** (everything after the `=`
is part of the value); the file may come from Notepad (BOM, Windows line endings); keys are case-insensitive. An
invalid setting (SSID too long, password shorter than 8 characters) is ignored and reported in the log.

## What the service does

At startup:

1. it lets NetworkManager finish its own automatic connection (up to 45 s: the Pi Zero 2 W boots slowly);
2. if `wifi.txt` asks for a network and it is in range, it connects to it (profile `rg2w-wifi`);
3. otherwise it keeps or resumes a network **already known** to the system (for example the one entered in Raspberry Pi
   Imager);
4. otherwise it creates the **fallback access point**: WPA2 network `RG2W`, guitar address `192.168.4.1`.
   Connect a phone to this network, open `http://rg2w/` (or `http://192.168.4.1`), tab *Settings → Network*.
   Type the final `/`: with just `rg2w`, a browser may start a search instead of opening the page. The name comes from
   `src/etc/NetworkManager/dnsmasq-shared.d/rg2w.conf`, read by the `dnsmasq` that NetworkManager starts for the access
   point; the address itself works the same.

It then checks the connection every 5 s:

- **network lost** (for example the phone's hotspot is switched off) → the access point opens within a few tens of
  seconds: a 5 s check that filters a micro-outage, a quick scan, then the access point itself. Nothing is tried on a
  network that is not in range, so there is no long wait;
- **access point active with no client at all** → the Pi looks for your network every 15 s, without leaving the access
  point (`iw dev wlan0 scan`). As soon as the network is in range, it leaves the access point and joins it. This works the
  other way round as often as you like (hotspot off → `RG2W`, hotspot on → your network);
- **network in range but refused** (wrong password, signal too weak) → the access point comes back, and the next attempt
  waits 60 s, then 2 min, 4 min, up to 10 min, so that `RG2W` does not flicker. The reason is in the log;
- **access point in use by a device** → never shut down, and no scan while a device is on it (a scan briefly interrupts
  the access point). `iw` is needed to know whether there are clients; without `iw`, the access point is only left at the
  next boot;
- **scan impossible while the access point is active** (some WiFi drivers refuse) or **hidden network** (`HIDDEN=1`, it
  cannot be heard) → the network is retried blindly every 2 minutes instead, and the access point is briefly interrupted
  each time.

The profiles created by the service (`rg2w-wifi`, `rg2w-ap`) are **never written to disk** (`nmcli … save no`): they
disappear at shutdown and are recreated at startup. The service never writes a password to the log.

## Changing network

- **From the page**: *Settings → Network → Edit network*, then *Save*. The page then asks "Apply now ?": if you accept,
  the WiFi service is restarted immediately (the page loses its connection while the Pi changes network; its new address
  is shown at the top of the page). If you decline, the change is applied at the next boot.
  The current password is never sent back to the page; leaving the field empty keeps the password in place (only if the
  network name does not change).
- **By hand**: edit `wifi.txt` (SSID/PASSWORD), then `sudo systemctl restart guitarfx-wifi`.

The *Network* drawer, step by step with screenshots: [`03-web-page.md`](03-web-page.md#714-network).

<img src="images/web/st-14-network.png" width="330" alt="The Network drawer of the Settings tab"> <img src="images/web/st-18-wifi-save.png" width="330" alt="The Save button of the Network drawer">

> Saving from the page writes to `/boot/firmware/wifi.txt` with the rights of the `rg2w` user. If the page answers with a
> permission error, the boot partition is mounted read-only for that user on your system: edit the file over SSH
> (`sudo nano`). I have not verified this point on a fresh installation.

## The fallback access point and its password

Without a valid `AP_PASSWORD` in `wifi.txt`, the access point uses the default password `rg2w-guitar`, which is written in
the code and therefore **public**. Anyone within range can then join the access point (while it is active) and reach the
guitar's page. Choose your own: `deploy.py --first-install` generates a random one when it creates `wifi.txt`; if you
already have a `wifi.txt`, add the line `AP_PASSWORD=…`.

The access point is on channel 6, WPA2 (CCMP); NetworkManager hands out addresses to the clients (connection sharing
`ipv4.method shared`, which uses `dnsmasq`, present on my guitar).

## No WiFi power saving

`src/etc/NetworkManager/conf.d/99-rg2w-wifi-powersave.conf` disables the WiFi chip's power saving
(`wifi.powersave = 2`), which causes dropouts and latency on the page. Check after a full boot:
`iw dev wlan0 get power_save` must answer `off`.

## Troubleshooting

```bash
journalctl -u guitarfx-wifi -n 50 --no-pager     # what the service decided
nmcli device status                              # state of wlan0
nmcli connection show --active
iw dev wlan0 station dump                        # connected devices (in access point mode)
```

| Symptom | Lead |
|---|---|
| The Pi does not show up on the network | wait 30 s, then look for the `RG2W` network; check the WiFi regulatory country (Raspberry Pi Imager or `raspi-config`) |
| Stuck on the access point although the network is back | normal as long as a device is connected to the access point; otherwise wait 15 to 30 s (2 to 3 minutes for a hidden network, or after a refused password) |
| "Password required" when saving from the page | you changed the network name without entering its password |
| Password refused | the log says so; the service goes back to the known network or to the access point |

See also [`../extras/nm-overlay/README.md`](../extras/nm-overlay/README.md) to protect a fallback profile.
