# Policy and audit

The policy file is a short text file that says how your hub (an EE Smart Hub Plus or BT Smart Hub 3) should be set up. `hubctl audit` compares the hub with it and lists what is different. The file also holds two lists that the port-forward commands obey: addresses hubctl must never forward to, and risky ports you allow anyway.

## Getting a first policy

```sh
hubctl audit --init
```

This reads the hub and writes `<config>/policy.toml`. `<config>` is hubctl's own folder: `%APPDATA%\hubctl` on Windows, `~/.config/hubctl` on Linux and macOS, or wherever `HUBCTL_CONFIG_DIR` points. [commands.md](commands.md#files) has the full rule.

On the fake hub from the test suite it wrote this file:

```toml
# hubctl policy: what `hubctl audit` checks. Delete a line to skip that check.

upnp = true                 # UPnP must be on (true) / off (false)
wifi_radios = true          # the hub's own Wi-Fi radios must be on / off
wps = false                 # false: no broadcasting network may have WPS on
open_wifi = false           # false: no broadcasting network may be open
pinholes = false            # false: no NAT-PMP/PCP pinholes from LAN devices
firewall_rules = false      # false: no firewall rules besides the hub's own
dns_servers = "192.168.1.254" # what DHCP hands out

[portmap]
deny_hosts = []   # hubctl never forwards to these
allow_ports = []  # risky ports allowed anyway

# The only port forwards allowed (any other enabled forward fails the audit).

[[forward]]
name = "Plex"
proto = "TCP"
port = 32400
to = "192.168.1.10"

# a device opened this one itself (UPnP): delete it unless you want it kept
[[forward]]
name = "port_map_UDP_41641"
proto = "UDP"
port = 41641
to = "192.168.1.99"

# DHCP reservations that must exist.

[[reservation]]
mac = "02:00:00:00:00:01"
ip = "192.168.1.10"
name = "media-server"
```

What goes in:

- The port forwards and the reservations that are switched on. Ones that are switched off are left out.
- Whether UPnP and the Wi-Fi radios are on, and the DNS server the hub hands out.
- `wps`, `open_wifi` and `pinholes` in their strict form, whatever the hub is doing today, so the first audit can fail on these. A pinhole is a port that a device opened for itself with NAT-PMP or PCP.
- `firewall_rules = false`, unless the firewall already has rules that the hub didn't make. Then the line is left out for you to decide.

Anything it couldn't write is printed, and listed in a comment at the top of the file.

The file allows whatever is in it, so `--init` points out the forwards nobody chose on purpose. In this example the second forward was made by a device over UPnP. It is in the file because it is on the hub today, which doesn't mean it should be. `--init` writes a comment above it and prints the same as a line that starts `Look at this one:`. A forward on a port from the risky list gets a comment too, `risky:` and the port.

Read the file before you rely on it. Delete what shouldn't be there, add `deny_hosts`, then run `hubctl audit`.

If there is a policy already, `--init` stops. `--init --force` writes a new one and keeps the old one as `policy.toml.bak`, or `policy.toml.bak2` and so on if that name is taken. Your `deny_hosts` and `allow_ports` are carried over.

To use another file, set `HUBCTL_POLICY` or put `--policy FILE` before the command: `hubctl --policy FILE audit`. The policy holds your real addresses, so keep it out of anything you publish.

## The file

An example that shows every key:

```toml
upnp = false                # UPnP must be off (true: must be on)
wifi_radios = true          # the hub's own Wi-Fi radios must be on (false: off)
wps = false                 # no broadcasting network may have WPS on
open_wifi = false           # no broadcasting network may be open
pinholes = false            # no live NAT-PMP or PCP pinholes
firewall_rules = false      # no firewall rules besides the hub's own and pinholes
dns_servers = "192.168.1.254"   # the DNS server the hub hands out

[portmap]
deny_hosts = ["192.168.1.2"]    # hubctl never forwards to these
allow_ports = [5000]            # risky ports allowed anyway

[[forward]]                 # the only port forwards allowed
name = "Plex"
proto = "TCP"               # TCP or UDP; write two entries for both
port = 32400
to = "192.168.1.10"
# port_end = 32410          # for a range
# internal_port = 443       # if the device's own port is a different one

[[reservation]]             # reservations that must exist
mac = "02:00:00:00:00:01"
ip = "192.168.1.10"
name = "media-server"
```

Every key is optional, and a check whose key is missing is skipped. A key hubctl doesn't know is an error that names the keys it does know, so a typo can't switch a check off without you noticing.

| Key | What it means |
|---|---|
| `upnp` | `true`: UPnP must be on. `false`: it must be off |
| `wifi_radios` | `true`: every Wi-Fi radio of the hub must be on. `false`: off |
| `wps` | `false`: no broadcasting network may have WPS on |
| `open_wifi` | `false`: no broadcasting network may be open |
| `pinholes` | `false`: no device may have a live pinhole |
| `firewall_rules` | `false`: no firewall rules besides the hub's own. Pinholes are firewall rules too, and they have their own check |
| `dns_servers` | The DNS servers the hub must hand out, in the hub's order: `"192.168.1.254"`, or several as `"a,b"` or `["a", "b"]` |
| `deny_hosts` in `[portmap]` | A list of addresses hubctl never forwards to |
| `allow_ports` in `[portmap]` | A list of risky ports you allow anyway |
| `[[forward]]` | One allowed port forward: `proto`, `port` and `to`, and if needed `port_end`, `internal_port` and `name` |
| `[[reservation]]` | One reservation that must exist: `mac` and `ip`, and if you like `name` |

`wps`, `open_wifi`, `pinholes` and `firewall_rules` only check anything when they are `false`.

`forward = []`, written above `[portmap]`, means no forwards are allowed at all. `reservation = []` means none are expected. Leaving `[[forward]]` out altogether means forwards aren't checked, apart from `deny_hosts`.

`proto` is `TCP` or `UDP`, in capitals or not. A forward for both is two rules on the hub, so it is two entries here. `name` is a label for the messages and isn't compared with anything.

## Running the audit

`hubctl audit` prints a table with one row for each result: OK, WARN or FAIL. This is the file above against the fake hub, in a window 80 columns wide:

```console
$ hubctl audit
                             Audit of 192.168.1.254
┏━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Check          ┃ Result ┃ Detail                                             ┃
┡━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ upnp           │ FAIL   │ UPnP is on (policy: off)                           │
│ forwards       │ FAIL   │ forward not in the policy: #4 port_map_UDP_41641:  │
│                │        │ UDP 41641 -> 192.168.1.99:41641 (UPnP)             │
│ pinholes       │ FAIL   │ open pinhole a LAN device made itself: NAT-PMP UDP │
│                │        │ 41641 -> 192.168.1.10 (NAT-PMP 41641 udp)          │
│ pinholes       │ WARN   │ stale pinhole still listed (lease ended            │
│                │        │ 2026-06-01T09:00:00Z): PCP TCP 51413 ->            │
│                │        │ 192.168.1.20 (PCP MAP 0123abcd). It can still let  │
│                │        │ traffic in until the hub restarts                  │
│ firewall_rules │ OK     │ only the hub's own 0 firewall rule(s)              │
│ wifi_radios    │ OK     │ all 1 radio(s) on                                  │
│ open_wifi      │ OK     │ no open network broadcasting (1 broadcasting)      │
│ wps            │ OK     │ no broadcasting network has WPS on (on for 1       │
│                │        │ network(s) that are off)                           │
│ dns_servers    │ OK     │ DHCP hands out DNS 192.168.1.254                   │
│ reservations   │ OK     │ 1 reservation(s) as expected                       │
└────────────────┴────────┴────────────────────────────────────────────────────┘
3 failed, 1 warning(s), 6 ok
```

The exit code is 1 if anything failed. Warnings don't count, so the audit can run from a scheduled task and only complain when something is wrong.

`hubctl --json audit` prints `ok`, the path of the `policy`, and the `findings`, each with `check`, `status` (`ok`, `warn` or `fail`) and `text`.

The policy is read before hubctl connects. If there is no policy file, the audit stops with exit code 1 and tells you to run `hubctl audit --init`.

## What fails and what warns

| Check | Fails when | Warns when |
|---|---|---|
| `upnp` | UPnP isn't as the policy says | |
| `forwards` | A forward that is switched on isn't in the policy, or points at a `deny_hosts` address | A forward the policy lists is missing or off |
| `pinholes` | A device has a live pinhole | The hub still lists a pinhole whose lease has ended. Or the hub isn't listing the firewall chain that pinholes are kept in |
| `firewall_rules` | A rule that is switched on was made by something other than the hub itself or a pinhole | The hub isn't listing its firewall rules |
| `wifi_radios` | A radio isn't as the policy says | The hub isn't listing its radios |
| `open_wifi` | A broadcasting network has no password, uses WEP, or uses a security mode that hubctl doesn't recognise as one that needs a password | |
| `wps` | WPS is on for a broadcasting network, or the hub doesn't say that it is off | |
| `wifi` | | The hub isn't listing its networks or its access points, so `open_wifi` and `wps` were skipped |
| `dns_servers` | The hub hands out other DNS servers | |
| `reservations` | A reservation is missing, has another address or is switched off | The hub has a reservation the policy doesn't list |

A forward matches a `[[forward]]` entry when the protocol, the outside port (or range) and the device are the same. If the entry has no `internal_port`, the device's own port must be the same as the outside one. That way an allowed web port can't turn out to lead to the device's SSH.

Where the hub doesn't say whether something is on, hubctl takes it to be on. That goes for a forward, a rule, a radio, a network and its access point. A network counts as broadcasting unless the hub says that its radio, the network or its access point is off.

Only the WPA security modes count as needing a password. Anything else fails `open_wifi`, including a mode that encrypts but lets anyone join.

Now and then the hub reports its table of Wi-Fi access points as empty for a few minutes. The audit then warns that it couldn't check, and doesn't report a pass. It does the same if the list of radios or of networks comes back empty.

## The two lists the commands obey

`[portmap]` is read by every command that can make a port forward live: `portmap add`, `portmap edit`, `portmap enable`, `restore`, and `set` on a port forward. If the policy file can't be read, these commands stop with an error. Commands that can't open anything, such as `portmap disable`, don't read it.

- `deny_hosts`: hubctl refuses to forward to these addresses. There is no option that overrides it. Edit the policy if you change your mind.
- `allow_ports`: ports from hubctl's risky list that you allow anyway. Without this, such a forward needs `--allow-risky` every time.

The risky list is ports for remote administration, file sharing, databases and cameras, which are attacked all the time: FTP (21), SSH (22), Telnet (23), SMTP (25), DNS (53), TFTP (69), RPC (111, 135), NetBIOS and SMB (137 to 139, 445), SNMP (161), LDAP (389), rexec, rlogin and rsh (512 to 514), RTSP (554), rsync (873), SQL Server (1433), Oracle (1521), PPTP (1723), UPnP (1900, 5000), NFS (2049), Docker (2375, 2376), MySQL (3306), Remote Desktop (3389), mDNS (5353), PostgreSQL (5432), Android adb (5555), VNC (5900, 5901), WinRM (5985, 5986), Redis (6379), TR-069 (7547), Hikvision (8000), MikroTik (8291), printers (9100), Elasticsearch (9200), memcached (11211), MongoDB (27017) and Dahua (37777). Web ports such as 80, 443 and 8080 are not on it.

A forward is checked on both sides, and a range is checked port by port. Forwarding outside port 8022 to a device's port 22 is refused in the same way as 22 to 22:

```console
$ hubctl portmap add ssh -p 8022 --to 192.168.1.10:22
Not changed: refusing to open 22 (SSH) to the internet: these services are attacked constantly. Use a VPN instead, or add --allow-risky if you really mean it
```
