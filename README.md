# bt-ee-hub-cli: command-line tool for EE and BT Smart Hub routers

See and control your EE Smart Hub Plus (also called the Smart Hub 6 Plus) or BT Smart Hub 3 from the command line. It shows the connected devices, port forwards, Wi-Fi networks, DHCP reservations, firewall and event log. It can also change port forwards, reservations, UPnP and which Wi-Fi networks are on, and nothing changes until you confirm it.

The command you type is `hubctl`. It is also a Python library, and every listing can be printed as JSON for scripts and AI agents.

```console
$ hubctl devices
                         3 connected devices
┏━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━┓
┃ Name         ┃ IP           ┃ MAC                 ┃ On      ┃ New ┃
┡━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━┩
│ media-server │ 192.168.1.10 │ 00:00:5e:00:53:10   │ port 1  │     │
│ laptop       │ 192.168.1.20 │ 00:00:5e:00:53:20   │ Wi-Fi 1 │     │
│ phone        │ 192.168.1.31 │ 02:00:00:00:00:31 * │ Wi-Fi 1 │ NEW │
└──────────────┴──────────────┴─────────────────────┴─────────┴─────┘
```

`*` marks a private (made-up) MAC address, and `NEW` a device that is not on your list of known ones. The names and addresses on this page are examples.

hubctl is unofficial: it is not affiliated with or endorsed by BT or EE.

## Will it work with my hub?

| Hub | Models | Does hubctl work? |
|---|---|---|
| EE Smart Hub Plus (Smart Hub 6 Plus) | SH31B, SH32B | Made for this one |
| BT Smart Hub 3 | SH31B, SH32B | Made for this one too: it has the same model numbers |
| EE Smart Hub Pro | SH40J (Wi-Fi 7) | Different hardware. Not tested, and I make no claim |
| BT Smart Hub 2, Smart Hub 1, Home Hub | | No. They have an older HTTP/XML web page. See [Other projects](https://github.com/Peterhepden/bt-ee-hub-cli#other-projects) |

I have not tried every model, brand and firmware. If something does not work on yours, please [open an issue](https://github.com/Peterhepden/bt-ee-hub-cli/issues). `hubctl status` prints your model and firmware, and it needs no password.

## Install

You need Python 3.11 or newer, Git, and [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/). Run it on a computer on the hub's own network.

```sh
uv tool install git+https://github.com/Peterhepden/bt-ee-hub-cli
# or
pipx install git+https://github.com/Peterhepden/bt-ee-hub-cli
```

To update, use `uv tool upgrade bt-ee-hub-cli` or `pipx upgrade bt-ee-hub-cli`. It is not on PyPI yet, and the package called `hubctl` there is a different project.

The tests run on Windows and Linux. macOS should work but is not tested.

## First run

```sh
hubctl login      # sets it up: asks you to accept the hub's certificate, then for the admin password
hubctl devices    # what is connected now
```

- Do it at home on your own network, and answer `y` when it shows the certificate. hubctl then talks to nothing that shows a different one.
- The admin password is the one the hub's web page (Hub Manager) asks for. It is on the card that came with the hub, unless you changed it. Nothing shows while you type it, and it is kept in your system's password store.
- hubctl looks for the hub at `192.168.1.254`. For another address, use `hubctl --host ADDRESS ...` or set `HUBCTL_HOST`.

Once you have looked through `hubctl devices --all` and know what everything is, `hubctl known baseline` marks all of it as known. Anything that turns up later shows as `NEW`.

## Changing something

A command that changes a setting first prints a plan and an ID, and changes nothing. To make the change, run it again with `--apply --plan` and that ID. Lines are left out where `...` stands.

```console
$ hubctl portmap add minecraft -p 25565 --to 192.168.1.20
Plan cd962bf2 (1 change):
  ADD    Device.NAT.PortMapping.  (minecraft: TCP 25565 -> 192.168.1.20:25565)
           Enable = true
           ...
Dry run: nothing was changed. To make exactly this change, re-run with --apply --plan cd962bf2.

$ hubctl portmap add minecraft -p 25565 --to 192.168.1.20 --apply --plan cd962bf2
Plan cd962bf2 (1 change):
...
Saved a snapshot of the hub first: /home/you/.config/hubctl/backups/192.168.1.254-20261230-101500-before-change.json
Done and verified: add Device.NAT.PortMapping.5.
```

hubctl saves a snapshot of the hub's settings before each change and reads the change back after it. It refuses to open ports that are attacked all the time, such as remote desktop, unless you add `--allow-risky`.

## Commands

| What | Commands |
|---|---|
| Model, firmware, uptime, addresses | `status` |
| Connected devices | `devices`, `devices --all`, `devices --new` |
| The devices you know | `known`, `known baseline`, `known add`, `known forget` |
| Port forwards | `portmap list`, `portmap add`, `portmap edit`, `portmap delete`, `portmap enable`, `portmap disable` |
| UPnP, and ports that devices opened themselves | `upnp`, `pinholes` |
| Firewall rules | `firewall` |
| Wi-Fi networks | `wifi`, `wifi enable`, `wifi disable`, `wifi guest` |
| DHCP range and reservations | `dhcp list`, `dhcp reserve`, `dhcp unreserve` |
| Broadband connection, event log | `wan`, `log` |
| Ping from the hub, restart it | `ping`, `reboot` |
| Raw values of the data model | `get`, `ls`, `instances`, `set` |
| Snapshots | `dump`, `backups`, `diff`, `restore` |
| Checking and alerts | `audit`, `watch`, `notify-test` |
| Certificate and password | `trust`, `login`, `logout` |

`hubctl COMMAND --help` lists the options. Options for every command, such as `--json` and `--host`, go before it: `hubctl --json devices`. Everything is described in [docs/commands.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/docs/commands.md).

## Checking and watching

`hubctl audit` compares the hub with a short policy file that says how it should be set up. `hubctl audit --init` writes the first one for you. The exit code is 1 when a check fails, so a scheduled task can run it. See [docs/audit.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/docs/audit.md).

`hubctl watch` prints what changes as it happens: devices joining and leaving, new devices, the broadband going down, new port forwards. It can send alerts to ntfy, Discord, Slack or any JSON webhook, and to your desktop. See [docs/watch.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/docs/watch.md).

## Scripts, Python and AI agents

- Put `--json` before the command, as in `hubctl --json devices`, and go by the exit code.
- To change something, run the command without `--apply` and show the plan to the person whose hub it is. Repeat it with `--apply --plan` and the ID once they agree.
- A person runs `hubctl login` once, in a terminal.

[docs/scripting.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/docs/scripting.md) has the JSON fields and a Python example. To write your own client in any language, [docs/protocol.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/docs/protocol.md) describes how the hub is spoken to: USP (TR-369) messages over MQTT, inside a WebSocket. This hub has no HTTP or REST API.

## Security in short

- The admin password is kept in the system's password store, never in a file or a log.
- hubctl only talks to a hub that shows the certificate you saved. The certificate seems to be the same on every hub with the same firmware, so it can't prove that the hub is yours.
- Passwords are left out of what hubctl prints unless you ask for them. A snapshot still holds your public IP address, the hub's serial number and your devices' names, so don't post one.
- There is no telemetry and no update check. hubctl connects to the hub, and to a webhook if you give it one.

The rest, with the limits, is in [docs/security.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/docs/security.md). To report a security problem, see [SECURITY.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/SECURITY.md).

## Other projects

- [ee-smarthub](https://pypi.org/project/ee-smarthub/) ([source](https://github.com/conor-mccann/ee-smarthub-client)) is a Python library that reads the list of connected devices from EE's hubs over the same protocol, with a Home Assistant integration, [ha-ee-smarthub](https://github.com/conor-mccann/ha-ee-smarthub), built on it. It was there before hubctl. If the device list inside Home Assistant is what you want, it is the better fit. hubctl has no Home Assistant integration of its own.
- [ee-router-api](https://github.com/Trogious/ee-router-api) switches the guest Wi-Fi of an EE hub.
- For the BT Smart Hub 2, Smart Hub 1 and Home Hub, which have the older HTTP/XML web page: [homehub-cli](https://github.com/jamesnetherton/homehub-cli), [btsmarthub_devicelist](https://github.com/jxwolstenholme/btsmarthub_devicelist) and [bt-smarthub-exporter](https://github.com/jamesorlakin/bt-smarthub-exporter).

## Development and licence

To work on it, see [CONTRIBUTING.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/CONTRIBUTING.md). What changed in each version is in [CHANGELOG.md](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/CHANGELOG.md).

MIT licence, see [LICENSE](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/LICENSE). The two generated protobuf modules come from the Broadband Forum's USP `.proto` files, which are BSD-3-Clause ([proto/LICENSE-BBF](https://github.com/Peterhepden/bt-ee-hub-cli/blob/main/proto/LICENSE-BBF)). Use hubctl on hubs you own or look after.
