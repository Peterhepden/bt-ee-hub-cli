# Commands

hubctl is a command-line tool for the EE Smart Hub Plus and BT Smart Hub 3 routers. This page lists every command and every option. `hubctl COMMAND --help` prints the same in the terminal, and `python -m hubctl` runs the same program as `hubctl`.

If you are new to hubctl, start with the [README](../README.md). For scripts, see [scripting.md](scripting.md), and [JSON output](#json-output) and [Exit codes](#exit-codes) near the end of this page.

The Level column in the tables says what a command needs:

- admin: the hub's admin password, the one the hub's own web page, Hub Manager, asks for. `hubctl login` stores it once. Most commands need it.
- open: no password. The hub answers at its open level, which shows part of its settings. [security.md](security.md#what-the-hub-shows-without-a-password) lists which part.
- no hub: the command only reads or writes files on your computer.

A command that connects to the hub also needs the hub's certificate saved first. The certificate is how the hub proves which device it is, and hubctl only talks to a hub that shows the one you saved. `hubctl trust` and `hubctl login` save it. hubctl's messages call this pinning.

The samples on these pages were made with the fake hub from the test suite, so the model is `Smart Hub TEST` and every address is an example.

## Options for every command

These go before the command. `hubctl --json devices` works. `hubctl devices --json` is an error.

| Option | What it does |
|---|---|
| `--host ADDRESS` | The hub's address or name. Default `192.168.1.254`. `HUBCTL_HOST` sets it too. A port can follow, as in `192.168.1.254:8443`. An IPv6 address works with or without its square brackets (with a port it needs them) |
| `--json` | Print JSON instead of tables and text. See [JSON output](#json-output) |
| `--open` | Use the open level even if a password is stored. The password is then not sent |
| `--timeout SECONDS` | How long to wait for an answer from the hub: 1 to 600, default 30 |
| `--policy FILE` | Use this policy file instead of `<config>/policy.toml`. `HUBCTL_POLICY` sets it too. [audit.md](audit.md) says what a policy is, and [Files](#files) where `<config>` is |
| `--version` | Print the version |
| `--help` | Print the help. It works after any command too |

The certificate and the password are saved under the address as you typed it, so `192.168.1.254` and `bthomehub.home` count as two hubs.

## Certificate and login

| Command | What it does | Needs |
|---|---|---|
| `hubctl trust` | Show the fingerprint of the hub's certificate, a SHA-256 hash that identifies it. If none is saved yet, ask, then save it | no password |
| `hubctl login` | Ask for the admin password, check it with the hub and keep it in the system's password store | the password |
| `hubctl logout` | Forget the stored password. The saved certificate stays | no hub |

`trust` has two options:

- `--yes`, `-y`: save without asking, for scripts.
- `--replace`: save the certificate the hub shows now in place of the saved one, after a firmware update or a new hub. It asks first unless you add `-y`.

When a certificate is saved already, `trust` says whether the hub still shows the same one. If it doesn't, `trust` prints both fingerprints and stops with exit code 2. `hubctl --json trust` prints `host`, `fingerprint` and `pinned` when the certificate is saved and matches, and nothing on standard output when it doesn't.

If the saved file is damaged, every command that connects says so in one line (exit code 2), and `hubctl trust --replace` writes a fresh one. The file may have notes around the certificate, but it must hold exactly one certificate.

`login` saves the certificate first if none is saved, after showing the fingerprint and asking. The password is typed without being shown. A password the hub refuses is not stored (exit code 3).

When standard input is not a terminal, `login` reads the password as one line from it and says so: `Hub admin password (not hidden, standard input is not a terminal):`. That is for a script that already holds the password. With nothing to read it stops with exit code 5. `set PATH -` reads a secret value the same way.

On a computer with no password store, `login` says so before it asks for anything, and the commands that work without a login still work.

So from nothing, `hubctl login` and then `hubctl devices` is enough to see what is on your network.

## Looking

None of these changes a setting. `ping` is the one that writes anything to the hub: a temporary notification subscription, which it removes again.

| Command | What it shows | Level |
|---|---|---|
| `hubctl status` | Model and firmware. With a login also the uptime and the hub's IP interfaces | open / admin |
| `hubctl wan` | The broadband connection: up or down, for how long, addresses, DNS servers, packet size, and the speed of each Ethernet port | admin |
| `hubctl devices [SEARCH]` | Connected devices: name, IP address, MAC address (the hardware address), type, which port or Wi-Fi network, and whether the device is new | admin |
| `hubctl wifi` | Wi-Fi networks: number, name, whether each is on, band, channel, width, number of clients. Never passwords | admin |
| `hubctl dhcp list` | The address range, lease time and DNS server the hub hands out, and the fixed-address reservations | admin |
| `hubctl portmap list` | Port forwarding rules, then the pinholes of the next row | admin |
| `hubctl pinholes` | Pinholes: ports that devices opened for themselves with NAT-PMP or PCP, with when each lease ends. Hub Manager doesn't show these | admin |
| `hubctl upnp` | Whether UPnP is on (the setting that lets devices open ports for themselves), how many forwards devices opened with it, and how many pinholes are live | admin |
| `hubctl firewall` | Every rule in the hub's firewall, which Hub Manager doesn't show | admin |
| `hubctl log` | The hub's event log, newest first | admin |
| `hubctl ping HOST` | Ping from the hub itself, to tell a broadband fault from one inside the house | admin |

`status`: without a login the uptime line shows `-`. The hub doesn't give its uptime at the open level.

`wifi`: the On column says `yes` when a network is broadcasting, which takes three switches: the network's own, its access point's and its radio's. It says `no` when one of them is off, and `-` when the hub didn't say enough to tell, which happens when the hub stops listing its access points for a while. A note under the table names a network that is switched on while its access point or its radio is off. With `--json` each network has `enabled` (its own switch), `access_point_enabled`, `radio_enabled` and `broadcasting`, each `true`, `false` or `null`.

`wan`: the exit code is 1 if the broadband is down.

`devices`:

- `SEARCH` keeps the devices with that text in their name, IP, MAC or type.
- `--all` adds devices that aren't connected now, with an Active column.
- `--new` shows only devices that aren't in the known-devices list. It needs the list to exist: run `hubctl known baseline` first.
- A MAC marked `*` is a private address the device made up, as phones and laptops do. It says nothing about the maker and may change.
- The Type column is left out in a window narrower than 100 columns.

`portmap list`: with `--json` it prints only the rules. `hubctl --json pinholes` has the pinholes.

`pinholes`, `portmap list` and `upnp`: pinholes are kept in a part of the firewall that the hub sometimes doesn't list for a while. Then they can't be seen, which is not the same as there being none. `pinholes` stops with exit code 1 and says to try again in a minute, `portmap list` adds a note under its table, and `upnp` says so in place of the count.

`upnp`: with `--json` it lists the UPnP rules and the live pinholes. `pinholes` is `null` when they can't be seen.

`firewall`: `--extra` keeps only the rules that are neither the hub's own nor pinholes. A rule that matches everything except an address or a port shows `not` in front of it. If the hub lists no rules at all, not even its own, it says `The hub lists no firewall rules.`, which means it isn't showing them just now.

`log`:

- `-n N`, `--limit N`: how many entries, 1 to 1000. Default 30.
- `--severity LEVEL`: the least severe level to show, one of `Emergency`, `Alert`, `Critical`, `Error`, `Warning`, `Notice`, `Info`, `Debug`. Default `Info`.
- `--type TYPE`: keep one type. hubctl asks the hub which types it has. Mine has `Network`, `WAN`, `DSL`, `WiFi` and `LAN`. Default: all.
- `--oldest-first`: turn the order round.
- Levels and types can be typed in capitals or not.

`ping`:

- `-c N`, `--count N`: number of pings, 1 to 100. Default 4.
- `-s BYTES`, `--size BYTES`: size of each, 1 to 65535. Default 64.
- `--timeout-ms MS`: how long to wait for each, 100 to 60000. Default 5000.
- `-6`, `--ipv6`: ping over IPv6.
- `HOST` is a name or an IP address. Anything else, such as a value starting with `-`, is refused before hubctl connects.
- The exit code is 1 if no reply came back.

## Changing

The commands in this section are the only ones that change a setting on the hub. Each needs the admin login, and each is a dry run: it prints a plan and a plan ID and changes nothing. To make the change, repeat the same command with `--apply --plan ID`.

| Command | What it does |
|---|---|
| `hubctl portmap add NAME` | Add a port forward |
| `hubctl portmap edit N` | Change a rule's name, ports or device without deleting the rule |
| `hubctl portmap delete N...` | Delete rules |
| `hubctl portmap enable N...` | Switch rules on, with the same checks as adding them |
| `hubctl portmap disable N...` | Switch rules off without deleting them |
| `hubctl upnp on`, `hubctl upnp off` | Switch UPnP on or off |
| `hubctl wifi enable N...`, `hubctl wifi disable N...` | Switch Wi-Fi networks on or off |
| `hubctl wifi guest on`, `hubctl wifi guest off` | Switch the guest network, on both bands |
| `hubctl dhcp reserve DEVICE` | Always give a device the same address |
| `hubctl dhcp unreserve N...` | Remove reservations |
| `hubctl reboot` | Restart the hub. Internet and Wi-Fi drop for about three minutes |
| `hubctl restore SNAPSHOT` | Put port forwards, reservations, UPnP and the Wi-Fi switches back as a snapshot had them |
| `hubctl set PATH VALUE` | Change one raw parameter |

`N` is the number in the `#` column of the matching list: `hubctl portmap list`, `hubctl wifi` or `hubctl dhcp list`.

A dry run, and then the same command applied:

```console
$ hubctl upnp off
Plan 7f158ec9 (1 change):
  SET    Device.UPnP.Device.  (turn UPnP off)
           Enable: true -> false
Dry run: nothing was changed. To make exactly this change, re-run with --apply --plan 7f158ec9.

$ hubctl upnp off --apply --plan 7f158ec9
Plan 7f158ec9 (1 change):
  SET    Device.UPnP.Device.  (turn UPnP off)
           Enable: true -> false
Saved a snapshot of the hub first: ...\backups\192.168.1.254-20261230-150947-before-change.json
Done and verified: set Device.UPnP.Device.
```

The folder of the snapshot is cut to `...` here. [security.md](security.md#changes) says what the plan ID is for, what is checked before and after a change, and what isn't covered.

| Option | What it does |
|---|---|
| `--apply` | Make the change. It needs `--plan` |
| `--plan ID` | The plan ID the dry run printed. If hubctl now works out a different plan, nothing is changed |

`portmap add NAME -p PORT --to ADDRESS[:PORT]`:

- `NAME`: the name Hub Manager shows. It can't be empty, and it can't contain `|`, control characters or invisible ones.
- `-p PORT`, `--port PORT`: the outside port, or a range such as `8100-8110`.
- `--to ADDRESS[:PORT]`: the device on your network, with its own port if that is a different one: `192.168.1.10:32400`.
- `--proto`: `TCP`, `UDP` or `BOTH`. Default `TCP`. `BOTH` makes two rules, one for TCP and one for UDP, as Hub Manager does.
- `--disabled`: create the rule switched off.

`portmap edit N`: give at least one of `--name NAME`, `-p PORT` and `--to ADDRESS[:PORT]`. A rule that a device made over UPnP can't be edited, because the device would only make it again.

`portmap delete`: give rule numbers, `--stale-upnp`, or both. `--stale-upnp` adds every UPnP rule that points at a device that isn't connected.

`wifi enable` and `wifi disable`: the hub has two switches for each Wi-Fi network, the network's own and its access point's, and the network only broadcasts when both are on. hubctl looks at both and sets each one that isn't as asked yet.

`dhcp reserve`:

- `DEVICE` is a name, IP or MAC from `hubctl devices`. The device keeps the address it has now.
- `--ip ADDRESS` reserves another address for it.
- `--mac MAC --ip ADDRESS` gives both by hand, for a device the hub doesn't list. Giving `DEVICE` and `--mac` together is an error.
- If a name fits more than one device, hubctl lists them and changes nothing. Give the MAC address of yours instead.

`reboot`: `--wait` waits until the hub has gone away and answers again, for up to ten minutes. A restart's plan ID is the same every time, because nothing on the hub goes into it.

`restore`:

- `SNAPSHOT` is a file path, or a file name from `hubctl backups`.
- `--only portmap,dhcp,upnp,wifi` picks which parts to put back. Default: every part the snapshot holds.
- A snapshot taken from another address is refused.
- A snapshot of another hub is refused too (exit code 5). Every Smart Hub answers at the same address, so hubctl goes by the serial number in the snapshot. `--other-hub` allows it, for moving your settings to a replacement hub. A snapshot from before 0.6.1 that holds no serial number is restored with a note that says so.
- The plan removes what the snapshot didn't have, adds what is missing and sets what differs. Read it before you apply it. A snapshot taken at a moment when the hub was showing a table as empty would plan the removal of every row in it.
- A forward or a reservation that has to be added again goes through the same checks as a new one. A row hubctl couldn't add as it is (a forward without a name, say) is refused with `can't put back ...` and nothing is changed.

`set`:

- On its own it only changes everyday switches: a Wi-Fi network's name and on/off, an access point's on/off, name broadcast, client isolation and WPS, a radio's on/off, channel, auto channel, width and power, UPnP, a port forward or a reservation on/off, and the LEDs.
- `--allow-sensitive` allows anything else, such as DNS, the firewall, passwords or remote management.
- Give `-` as the value to be asked for it, so a password stays out of your command history.
- If the hub already has exactly that value, it says `Nothing to change` and prints no plan.

`portmap add`, `portmap edit`, `portmap enable`, `restore` and `set` take `--allow-risky`, for a forward that exposes a service hubctl would otherwise refuse (SSH, Remote Desktop, file sharing and the like). The checks every forward goes through are in [security.md](security.md#port-forwards), and the list of risky ports is in [audit.md](audit.md#the-two-lists-the-commands-obey).

## Snapshots

A snapshot is every setting the hub has (its whole data model) in one JSON file. That is thousands of settings, and reading them takes several seconds.

| Command | What it does | Level |
|---|---|---|
| `hubctl dump` | Save a snapshot in the backup folder | admin |
| `hubctl backups` | List the snapshots in the backup folder, newest first | no hub |
| `hubctl diff OLD [NEW]` | What changed between two snapshots, or between one snapshot and the hub now | admin without `NEW`, else no hub |

`dump`:

- `-o FILE`, `--output FILE`: write it somewhere else. `-o -` prints it. A folder in place of a file name is an error.
- `--path Device.WiFi.`: save one part of the tree.
- `--include-secrets`: keep Wi-Fi and other passwords. Without it they are replaced by `<redacted>`.
- The file says a few things about itself: `host`, `taken`, `model`, `firmware` and `redacted` at the start, and `root` (the part of the tree it holds) and `serial` at the very end. `restore` uses the serial number to tell your hub from another one.

`diff`:

- `OLD` and `NEW` are file paths, or file names from `hubctl backups`.
- It prints `+` for a setting that was added, `-` for one that went and `~` for one that changed, then a count.
- `--all` includes counters and clocks, which change all the time.
- `--show-secrets` shows passwords from snapshots that include them.
- When one or both sides have their passwords removed, a note says that those aren't compared.

hubctl also saves a snapshot itself before every change. `hubctl backups` shows those as `before-change` and yours as `dump`. hubctl keeps the newest 50 of its own (`HUBCTL_BACKUP_KEEP`) and never deletes yours.

## Checking and watching

| Command | What it does | Level |
|---|---|---|
| `hubctl audit` | Check the hub against your policy file. See [audit.md](audit.md) | admin |
| `hubctl audit --init` | Write a first policy file from the hub as it is now | admin |
| `hubctl watch` | Report changes as they happen, until you press Ctrl+C. See [watch.md](watch.md) | admin |
| `hubctl notify-test` | Send one test notification | no hub |
| `hubctl known` | List the devices you've marked as known. `hubctl known list` is the same | no hub |
| `hubctl known baseline` | Mark every device the hub knows now as known, connected or not | admin |
| `hubctl known add MAC` | Mark one device as known. `--name NAME` gives it a name to remember it by | no hub |
| `hubctl known forget MAC` | Take one device off the list, so it is reported as new again | no hub |

`audit`: the exit code is 1 if a check failed. Warnings don't count. `--init --force` overwrites a policy that exists and keeps the old one as `policy.toml.bak`.

`known add` needs a list to add to: without one it changes nothing and says to run `hubctl known baseline` first (exit code 5). `known baseline` refuses while the hub lists no devices at all (exit code 5).

`watch` takes `--interval SECONDS`, `--count N`, `--max-failures N`, `--no-new-devices`, `--webhook URL`, `--toast` and `--notify-on KINDS`. They are described in [watch.md](watch.md#options).

`notify-test` takes the same `--webhook URL` and `--toast` as `watch`, and needs at least one of them. `HUBCTL_WEBHOOK` counts as `--webhook`. The exit code is 1 if a notification couldn't be sent.

A MAC address can be typed with colons, dashes or neither, in capitals or not, and with the leading zeros left out (`2:0:0:0:0:77`).

## The raw data model

The hub keeps its settings in a tree of named parameters (the TR-181 data model), such as `Device.WiFi.SSID.1.SSID`. The commands above cover the common ones. These reach the rest.

| Command | What it does | Level |
|---|---|---|
| `hubctl ls [PATH]` | Browse the tree one level at a time, starting at `Device.` | open / admin |
| `hubctl get PATH...` | Read parameters | open / admin |
| `hubctl instances PATH...` | List the rows of a table, such as `Device.Hosts.Host.` | open / admin |
| `hubctl set PATH VALUE` | See [Changing](#changing) | admin |

`get`: a path ending in `.` reads everything below it, and `*` stands for any row: `hubctl get 'Device.WiFi.SSID.*.SSID'`. Passwords are shown as `<redacted>` unless you add `--show-secrets`.

`ls`: it takes one path without `*`. For a path with `*` use `get`.

`instances`: `--first-level` leaves out the tables inside the rows.

Without a login the three read commands show what the hub gives at its open level. Where the hub hides something they print nothing, and a note on the error stream (stderr) says that the open level hides most of the tree.

## JSON output

`hubctl --json COMMAND` is for scripts. For example, `hubctl --json devices` prints the connected devices as a JSON list.

- Every command in [Looking](#looking), and `known`, `backups`, `diff`, `audit`, `ls`, `get`, `instances`, `trust` and `notify-test`, print one JSON document.
- A command that changes something prints its plan: `applied`, `plan_id` and `changes`. After `--apply` it also has `backup` (the path of the snapshot), `paths` and `read_back`.
- `watch` prints one JSON object per line, with `kind`, `text`, `time` and `mac`.
- `dump -o -` prints the snapshot, which is JSON anyway.
- Commands that only confirm something have no JSON form and print their usual line of text on the error stream (stderr): `login`, `logout`, `dump` to a file, `audit --init`, `known baseline`, `known add` and `known forget`.

Errors, warnings, notes and questions are text on the error stream, with or without `--json`. With `--json`, standard output (stdout) holds JSON or nothing. When a command fails there is no JSON error object: go by the exit code, and the line on the error stream says why.

The JSON is plain ASCII. Other characters, such as an emoji in a device name, are written as `\u` escapes.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | It worked. A dry run and "nothing to change" count as working |
| `1` | An error: the hub answered with an error or didn't answer, a file is missing or can't be read, or you answered no to a question. Also `wan` when the broadband is down, `ping` with no reply, `audit` with a failed check, `notify-test` when a notification failed, `watch` when it gave up on the hub, and `devices --new` when there is no known-devices list |
| `2` | A certificate problem: none saved yet, or the hub shows a different one. Also a command line hubctl can't read: an unknown command or option, a missing argument, a number out of range, a wrong `--severity`, `--type` or `--notify-on`, `ls` with `*`, `notify-test` with nowhere to send to, or a webhook address that isn't allowed |
| `3` | The hub refused the admin password |
| `4` | The command needs the admin login, and no password is stored or `--open` was given |
| `5` | A change was refused before anything was sent to the hub: it is invalid, it clashes with a rule, the policy forbids it, or `--apply` came without the right `--plan`. The message starts with "Not changed:". Also `known add` and `known baseline` when they refuse, and a password that was to be read from standard input and wasn't there |
| `130` | Stopped with Ctrl+C. `watch` ends with 0 instead, and Ctrl+C at a question or while a change is being made ends with 1 |

## Environment variables

| Variable | What it sets |
|---|---|
| `HUBCTL_HOST` | The hub's address, like `--host` |
| `HUBCTL_POLICY` | The policy file, like `--policy` |
| `HUBCTL_WEBHOOK` | The webhook address for `watch` and `notify-test`, like `--webhook`. Several addresses are separated by spaces. This keeps the address out of your command history |
| `HUBCTL_CONFIG_DIR` | The folder hubctl keeps its files in |
| `HUBCTL_BACKUP_DIR` | The folder for snapshots, instead of `<config>/backups` |
| `HUBCTL_BACKUP_KEEP` | How many of its own before-change snapshots hubctl keeps. Default 50 |

There is no variable for the admin password. hubctl reads it from the system's password store, and `login` is the only command that puts it there.

## Files

`<config>` is the folder hubctl keeps its files in:

- `HUBCTL_CONFIG_DIR`, if that is set
- otherwise `%APPDATA%\hubctl` on Windows
- otherwise `$XDG_CONFIG_HOME/hubctl`, if that is set to a full path
- otherwise `~/.config/hubctl`, on Linux and macOS

| File | What it is |
|---|---|
| `<config>/certs/<hub address>.pem` | The hub's certificate, as saved by `trust` or `login` |
| `<config>/policy.toml` | Your policy, for `audit` and for the port-forward checks |
| `<config>/policy.toml.bak` | The policy that `audit --init --force` replaced |
| `<config>/known-devices.json` | The devices you've marked as known |
| `<config>/seen-devices.json` | The new devices `watch` has already reported, so it reports each one once |
| `<config>/.known-devices.json.lock`, `<config>/.seen-devices.json.lock` | Empty files that keep two hubctl commands from changing a list at the same moment |
| `<config>/backups/` | Snapshots: one before every change, and the ones you make with `dump`. Named `<hub address>-<date>-<time>-before-change.json` or `...-dump.json` |

The admin password is not in a file. It is in the system's password store under the service `hubctl` and the account `admin@<hub address>`.

On Linux and macOS the snapshots and the two device lists are written so that only your user can read them. On Windows the folder's permissions apply.

To remove everything: run `hubctl logout`, uninstall hubctl, and delete the `<config>` folder. If `HUBCTL_BACKUP_DIR` moved the snapshots, delete that folder too.
