# Changelog

Versions up to 0.6.0 were development versions: none was tagged or published.

## Unreleased

- `audit`: for a pinhole whose time has run out but that is still in the list, the warning says it can still let traffic in until the hub restarts. Before, it said the pinhole was probably closed.
- When the hub makes a change but its answer can't be understood, hubctl says that the change may have been made, and puts back what it can. Before, it only said that the change had failed.
- An answer of a type hubctl doesn't know, or a message with a broken topic name, no longer stops it half-way.

## 0.6.2 (2026-12-31)

- The project and the package are now called `bt-ee-hub-cli`, so that people looking for either brand can find it. The command, the Python import, the config folder and the `HUBCTL_` variables are still `hubctl`. If you installed it as `bt-hubctl`, uninstall that first.
- The documents, the help text and two error messages name the EE Smart Hub Plus and the BT Smart Hub 3 alike: the two have the same model numbers.
- The README is much shorter. What it said about JSON, Python and AI agents is now in `docs/scripting.md`.
- `docs/protocol.md` lists what the `Brand` value in `config.json` can be and what it changes.

## 0.6.1 (2026-12-30)

A review of every part before the first public version, and the fixes it led to.

**Security**

- A port forward's name can't contain invisible characters, as it already couldn't contain `|` or control characters. Such a name would read as a different one in Hub Manager or in a listing.
- `set` on a port forward and `restore`: the plan shows the port range, and the plan ID covers the whole rule, so it is a different one if any part of the rule changed in between. `set` and `portmap enable` refuse a forward whose ports clash with a rule that is switched on. A port value given to `set` must be plain digits.
- Any of the hub's own addresses is refused as the target of a forward and as a reserved address. Before, only the router address that DHCP hands out was.
- Forwards and reservations are refused when the hub doesn't give its own address and subnet mask, because the address can't be checked then.
- A serial number with `+` or `%` in it is refused, as one with `/`, `#`, a space or a control character already was. `config.json` is read with a time limit. An answer of the wrong kind for the request is refused.
- `audit`: WPS whose state is unknown counts as on, and a security mode hubctl doesn't know counts as open. The pinholes check warns when the hub doesn't list the firewall chain they are kept in.
- `restore` refuses a snapshot of another hub. Every Smart Hub answers at the same address, so each snapshot now records the hub's serial number (`serial`, at the end of the file) and `restore` goes by that. `--other-hub` allows it, for a replacement hub.
- `restore`: a forward or a reservation it adds again goes through the value checks of a new one, a forward that was switched off included. No reservation is put on an address that another one has. A row it can't add as it is stops the restore with `can't put back ...` before anything is changed.
- The saved certificate must be exactly one certificate. A file with two, or with something else between its BEGIN and END lines, is refused. A damaged file gives one line (exit code 2), and `trust --replace` writes a fresh one.
- More names count as secrets and show as `<redacted>`: `passwd`, `passcode`, `passkey`, `pwd`, and names ending in `Key`, `KeyValue`, `Pin`, `PINCode` or `Cookie`. Names that only say something about a secret are shown: those ending in `Required`, `Enable`, `Enabled`, `Supported`, `Selectable`, `Interval`, `Length` or `Status`.
- Plain `http://` webhooks: which addresses count as your own network is now a fixed list (`10.x`, `172.16` to `172.31`, `192.168.x`, loopback, link-local, and `::1`, `fc00::/7`, `fe80::/10`). Public addresses wrapped in an IPv6 form, `0.0.0.0`, hosts made of digits alone and hosts with `%` in them no longer count. A plain-http message never goes through a proxy.
- A webhook's host must be a plain name or an IP address. A failure message hides the address's query values and login as well as its path.
- The two device lists are written so that only you can read them (Linux and macOS), as snapshots already were.
- On a computer without a password store, `login` stops before it asks for the password. It used to send the password to the hub and fail afterwards.
- `--host` takes a name or an address, with a port if you give one. A value with a user name, a path or a query in it is refused.
- In a desktop notification on Linux, `<`, `>` and `&` in a device's name can't be read as formatting.

**Fixes**

- `reboot --wait` waits until the hub has gone away and answers again. It used to go by a value the hub doesn't show without a login. If the hub answers without having restarted, it says so.
- Tables never cut a value short. Into a pipe or a file, each row is one line.
- A MAC address with `:cd:` in it was printed with an emoji in its place.
- `--json` prints plain JSON whatever the terminal's colour settings.
- Two names on one line, such as `cam[/` and `cam]`, could together be read as colour markup. Each is printed as it is now.
- On Windows, arguments with `$`, `%`, `~` or `*` arrive as typed. `Pa$$w0rd` used to arrive as `Pa$w0rd`.
- Ctrl+C stops hubctl promptly on Windows, and closing is quick when the hub has stopped answering.
- The temporary subscription that `ping` makes is removed even when the hub's answer to it came late.
- `wifi enable` and `wifi disable` look at both of a network's switches, its own and its access point's, and set each one that isn't as asked. Before, a network whose own switch was already right was left alone, even if its access point's wasn't.
- `dhcp reserve` switches a reservation back on if it was switched off.
- `dhcp reserve`: a name that fits more than one device is refused with a list of them, and an address is only matched against addresses. `DEVICE` together with `--mac` is an error. The messages say what to do when the hub has no MAC address or no IP address for the device.
- `dhcp list` shows the lease time in hours and minutes.
- `ping` leaves out the round-trip line when the hub gave no times.
- `audit` reads a policy file that starts with a byte-order mark, and matches a reservation's MAC address however it is written.
- `audit --init --force` carries `deny_hosts` and `allow_ports` over from the old policy, and never overwrites an older `policy.toml.bak`.
- `hubctl --json known` prints `[]` when there is no list yet.
- Output piped into a program that stops reading, such as `head`, ends quietly.
- `HUBCTL_HOST` with a space after it works. `~` is expanded in `--policy`, `dump -o` and snapshot paths.
- Warnings from inside the library are printed as one `Warning:` line.
- `watch`: a notification that fails is sent again after the next read, together with what is new by then. It used to be lost. A refusal by the server, such as 404, gets three tries. The same failure is printed once, and `Notification working again` when it ends.
- `watch`: a message too long for the service (2,000 characters for Discord, 4,096 bytes for ntfy) is cut at a line, and the lines that didn't fit follow in the next message. New devices come first.
- `watch`: a new device counts as reported once its alert has gone out. If none did, the next run reports the device again. The event has the device's MAC address as `mac` with `--json`.
- `watch`: a table that reads empty for a moment is not taken for a change, for devices, forwards, pinholes and the broadband connection alike, and at the first read and the last read of a `--count` run too. Pinholes the hub isn't listing count as unknown, not as closed.
- `watch` says that you aren't logged in before it prints its first line. `--interval` takes at most 86400 and `--count` at least 1.
- Two hubctl commands that changed a device list at the same moment could lose one of the changes. A lock file next to each list stops that.
- `wifi`: the On column says whether a network is broadcasting, which takes its own switch, its access point's and its radio's. It showed the network's own switch alone. `-` means the hub didn't say. With `--json` there are `access_point_enabled`, `radio_enabled` and `broadcasting`.
- `pinholes` said there were none when the hub wasn't listing its firewall. It now ends with exit code 1 and says so. `upnp` and `portmap list` say so too, and `--json upnp` gives `"pinholes": null`.
- `firewall`: a rule that matches everything except an address, a protocol or a port shows `not` in front of it. A source port is shown (`source_ports` in JSON). When the hub lists no rules at all it says that, not that only the hub's own are there.
- `wan`: a port that reports a negative speed shows `-`.
- A UPnP rule that is named for one protocol and stored as the other holds its port for both in the clash check.
- `restore`: two forwards that are alike are counted, so the right number is kept. A snapshot taken while the hub wasn't listing all of its Wi-Fi leaves Wi-Fi alone and says why. An empty `--only` is an error. The plan says why it removes a forward: it isn't in the snapshot, or the hub has one more of it than the snapshot had.
- Two snapshots taken in the same second no longer share a file name. Pruning never removes the snapshot that was just saved, and skips files whose names hold an impossible date.
- `dump -o` with a folder in place of a file is refused before the long read, not after it.
- `diff`: two dumps that both have their secrets hidden get a note that a changed password doesn't show. A dump from an older version that hid more names compares cleanly.
- A damaged file (certificate, device list, snapshot) and a password store that fails each give one line, not a traceback. `logout` says so if the password store refuses.
- A MAC address is accepted with its leading zeros left out (`2:0:0:0:0:77`) and in groups of four (`0200-0000-0077`). `dhcp reserve` finds the device however the hub wrote its MAC address, and the plan names the device.
- `known baseline` refuses while the hub lists no devices. `known add` refuses when there is no list yet, because a list of one device would make every other device count as new.
- `login` with its input piped in waited for ever on Windows. When standard input isn't a terminal it now reads one line from it and says that the line isn't hidden. Its prompt goes to the error stream.
- `with` on a client that `open_hub()` returned logged in a second time. It now uses the connection that is open.
- The config folder is `%APPDATA%\hubctl` on Windows only. An `XDG_CONFIG_HOME` that isn't a full path is ignored.
- `--host` with a bare IPv6 address works.
- `set` to the value the hub already has says `Nothing to change`.
- `trust` saves the certificate whose fingerprint it showed. It used to fetch the certificate a second time.
- A connection that the hub closes right after the login gives one message, whether it goes just before hubctl asks for its subscription or just after. The first case used to read `subscribe failed`.

**Changed**

- `log --type` is checked against the hub's own list of types, and capitals don't matter. A wrong `--severity` or `--type` is a usage error (exit code 2). A wrong `--severity` used to give 5.
- `devices --new` without a known-devices list ends with exit code 1 (was 5).
- `--open` on a command that needs the admin login says to leave `--open` out.
- `ls` with `*` in the path points to `get`. When the open level gives nothing, `get`, `ls` and `instances` say why.
- `--apply`: the messages say "plan ID" and how to see the new plan. The snapshot's path is printed with `--json` too, and the JSON says which changes were read back (`read_back`). A change the hub has nothing to show for is reported as "Done", without "and verified". Ctrl+C while reading back says that nothing was undone.
- `set` reads the policy file only for a port forward, and `portmap disable` doesn't read it at all. A mistake in the policy can't stop you switching something off.
- `audit --init` writes a note into the policy for each thing it had to leave out.
- `wan` says "DNS servers". A table with one row says "1 device", and so on.
- The help says that the general options go before the command.
- The package's licence field names both licences: MIT for hubctl, BSD-3-Clause for the generated protobuf modules.
- CI also runs on Python 3.14.
- `hubctl --json trust` and `hubctl --json notify-test` print JSON. With `--json`, standard output now holds JSON or nothing, for every command.
- `audit --init` marks the forwards nobody chose on purpose: one a device opened for itself over UPnP, and one on a risky port. Each gets a comment in the file and a `Look at this one:` line on screen.
- A webhook address can say which service it is for: `ntfy+`, `discord+`, `slack+` or `json+` in front of it. A host counts as ntfy when `ntfy` is one part of its name between the dots, where it used to be enough for the name to contain it. Discord's address with a version in it (`/api/v10/webhooks/...`) is recognised.
- The help says which commands work without a login. The messages say "the system's password store" where they said "OS keyring".
- `status` without a login ends with "This is what `status` shows without a login", because the open level shows more than basic information.
- CI also runs the tests once with the oldest versions of the dependencies that `pyproject.toml` allows.

## 0.6.0 (2026-12-30)

Safer changes, a stricter audit and more commands.

**Security**

- **Every way to open a port is checked now.** `portmap add` refused denied devices and risky ports, but `portmap enable`, `restore` and `set Device.NAT.PortMapping.N...` didn't, so an old switched-off Remote Desktop rule could be switched back on without a word. They all go through the same check. `--allow-risky` works on each of them; `deny_hosts` has no way around it. More ports count as risky (Docker, Elasticsearch, rsync, Oracle, LDAP, PPTP, rsh).
- **`audit` checks the device's own port too.** A forward the policy allows on 32400 passed even if it led to port 22 on the device. If the two ports differ on purpose, add `internal_port` to the policy.
- **`audit` no longer passes on missing information.** If the hub lists no radios, networks or access points, that is a warning, and a switch whose state is unknown counts as on. WEP counts as open.
- **`firewall_rules = false`** in the policy fails the audit if the hub's firewall has rules from anyone but the hub itself or pinholes, which have their own check.
- **Typos in the policy are errors.** `deny_host` instead of `deny_hosts` was ignored, which switched the protection off. A `--policy` file that doesn't exist is an error too.
- **Plan IDs cover what the rule is**, not only its number: `portmap delete 3` got the same ID whatever rule 3 was. Right before each write hubctl also checks that the hub still has what the plan expected.
- **`watch` doesn't accept strangers for you.** It used to add every new device to the known list after reporting it, so `devices` stopped flagging it. What was reported now goes in a separate file.
- **`restore` only touches what the snapshot recorded.** A dump of the Wi-Fi settings alone used to plan the deletion of every port forward and reservation.
- **Notifications:** plain http is refused for public IPv6 addresses, redirects aren't followed, no error shows the webhook URL, and a device name can't add lines of its own or Discord formatting. A login in the URL is sent as a header.
- **Secrets:** a failed check after changing a password doesn't print it, `instances` hides user names, a secret goes into a plan ID through a slow hash so that the ID is no quick way to test guesses at a password, WPS PINs are redacted, and `set PATH -` asks for a value instead of taking it from the command line.
- Text-direction marks and zero-width characters in device names are removed, like control characters already were.
- Snapshots, the policy, the known list and the pinned certificate are written in one step, and snapshots are readable only by you (on Linux and macOS).
- The serial number is read without a proxy and without following redirects, and is checked before it goes into an MQTT topic.

**Fixes**

- Deletes were reported as failed ("still exists after the delete") because the hub takes a few seconds to show them. Changes are now read back for up to 10 seconds.
- If the connection drops or times out during a change, the error says the hub may have made it anyway, and hubctl tries to put a switched setting back. Ctrl+C half-way through a plan rolls back. A rollback also puts deleted forwards and reservations back.
- `reboot` no longer reports an error when the hub cuts the connection before it answers.
- `watch` keeps going when the hub answers with an error, or drops the connection while it restarts. It ignores a table that is empty for a moment, and reports forwards that are switched on or off or get more ports.
- `hubctl --json watch` crashed on device names with square brackets, and JSON output crashed on emoji when piped on Windows. JSON is plain ASCII now.
- `audit --init` wrote a policy it couldn't read back if a device name had an emoji in it. It also keeps the old policy as `policy.toml.bak`.
- `portmap delete 4 4` failed half-way through.
- `diff` between a redacted and a full dump showed every password as changed.
- `portmap delete --stale-upnp` refuses to run when the hub lists no connected devices.
- Known devices written with capitals or dashes match. MAC addresses can be typed in any usual form.
- Damaged files, a missing password store and a refused subscription give one line of explanation instead of a traceback or a timeout. `--timeout`, `log --limit` and port numbers are checked.

**New**

- `wan`: is the broadband up, for how long, addresses, DNS, and the speed of each network port. Exit 1 if it's down.
- `firewall [--extra]`: the hub's firewall rules, which Hub Manager doesn't show.
- `portmap edit N [--name] [--port] [--to]`: change a rule without deleting it.
- `devices [SEARCH] [--new]`: search by name, address or type. Shows the names from Hub Manager and marks private (made-up) MAC addresses.
- `backups`: list the saved snapshots. `restore` and `diff` accept their names.
- `reboot --wait`: wait until the hub answers again.
- `known list`, and `python -m hubctl`.
- On Windows, a warning when hubctl runs inside a packaged desktop app that has its own private copy of `%APPDATA%`.

## 0.5.0 (2026-12-12)

**Security**

- **Plan IDs:** each dry run prints a plan ID. `--apply` now needs `--plan <ID>` and is refused if the plan no longer matches, for example because the hub changed in between.
- **Rollback:** if one change in a plan fails, the ones already made are undone (added rows deleted, values restored), and the error says what was and wasn't undone.
- **No silent certificate pinning:** only `login` and `trust` pin, after showing the fingerprint (`trust --yes` for scripts). Other commands exit 2 while nothing is pinned. Certificate dates are no longer checked. The docs explain that the certificate is firmware-wide.
- **Port-forward guards:** the target must be on the hub's LAN (not loopback, link-local, the network or broadcast address, or the hub). The policy's `deny_hosts` are refused. Risky ports (SSH, SMB, RDP, Telnet, VNC, databases, TR-069 and others) need `--allow-risky` or the policy's `allow_ports`. Names with control characters are refused.
- **Raw `set` allowlist:** only routine switches are accepted without `--allow-sensitive`.
- **Redaction:** `get` and `diff` hide passwords, keys and user names unless `--show-secrets` is given; change plans always hide them. `username` counts as secret in dumps.
- **Terminal safety:** control characters and Rich markup in device names, hostnames and error messages are neutralised.
- **Ping:** the host argument is validated, so values like `-f` are refused.
- **Bad messages:** malformed USP records raise a USP error instead of an uncaught protobuf `DecodeError`. A bad message can no longer kill the MQTT network thread. A NotifyResp is sent only for hubctl's own subscriptions.
- Automatic `before-change` snapshots are pruned to the newest 50 (`HUBCTL_BACKUP_KEEP`).

**Features**

- **`pinholes`**, and pinholes in `portmap list`: firewall pinholes opened by NAT-PMP or PCP (`Device.Firewall.Chain.N` with `Creator=PortMapping`), which the NAT port-mapping table doesn't show, with expiry and stale detection. `upnp` counts the live ones.
- **`audit`** against a TOML policy file (`--policy`, `HUBCTL_POLICY`, default `<config>/policy.toml`). It checks UPnP, forwards, pinholes, Wi-Fi radios, open and WPS networks, DNS servers and reservations. `--init` writes the current state as a starting policy. Exit 1 if a check fails.
- **New-device alerts:** `known` (list, `baseline`, `add`, `forget`). `devices` marks unknown devices. `watch` baselines silently on its first run, then reports `device-new`.
- **Notifications for `watch`:** `--webhook` (ntfy, Discord, Slack, generic JSON; https unless LAN) and `--toast`, with `--notify-on` to pick kinds; `notify-test`.
- **`watch`:** reports pinholes added or removed, backs off exponentially after failures, and has `--max-failures`.
- **`restore SNAPSHOT [--only ...]`:** plans the deletes, adds and sets that put port forwards, DHCP reservations, UPnP and Wi-Fi switches back as a snapshot had them. It refuses a snapshot taken from another address, and says so if the serial number differs.
- `--version`.

## 0.4.0 (2026-12-12)

- **`ping HOST`:** ping from the hub itself (`-c` count, `-s` size, `--timeout-ms`, `-6` for IPv6), to tell a broadband fault from a problem inside the house. Exit code 1 if nothing answered; `--json` for scripts.
- Asynchronous USP commands: `UspClient.run_command()` adds a temporary, non-persistent `Device.LocalAgent.Subscription` (as the hub's GUI does), starts the command, waits for its OperationComplete notification on the shared `/<serial>/usp/<level>/response` topic (matched by command key, so other clients' results are ignored), and always removes the subscription again. Notifications that ask for a response get a NotifyResp.
- Traceroute, DNS lookup and the download/server-selection tests are refused by the hub's firmware even for the admin login (USP error 7022), so they aren't offered.

## 0.3.0 (2026-12-12)

- **Wi-Fi changes:** `wifi enable|disable N...` and `wifi guest on|off`. An SSID only broadcasts when its access point is on too, so both are switched together. Plain `hubctl wifi` still lists the networks.
- **DHCP:** `dhcp list` (range, lease, reservations with device names), `dhcp reserve DEVICE` (keeps the device's current address; or `--mac`/`--ip`), `dhcp unreserve N`. Checks the address is in the LAN, isn't the hub, isn't reserved or in use by another device.
- **`log`:** the hub's event log via the `Device.X_BT-COM_EventLog.Fetch()` command, filtered by severity and type.
- **`reboot`:** `Device.Reboot()`, dry run unless `--apply`.
- USP Operate (synchronous) in the codec and client.
- Works around a hub quirk: it sometimes reports the Wi-Fi AccessPoint table as empty for minutes at a time. `wifi` then shows client counts as unknown, and Wi-Fi changes are refused instead of half-applied.
- Fix: a race in connect() could ignore the broker's SUBACK and time out ("the broker did not confirm the subscription").

## 0.2.0 (2026-12-12)

- **Changes, safely:** `portmap add|delete|enable|disable`, `upnp on|off` and raw `set`. Every change is a dry run unless `--apply`; applying first saves a snapshot of the whole data model, then reads each change back and fails if the hub didn't make it. Port forwards are validated and checked for clashes before anything is sent. `portmap delete --stale-upnp` removes UPnP rules for devices that have left.
- **Snapshots:** `dump` (secrets redacted by default), `diff` (two dumps, or a dump against the hub now; counters ignored unless `--all`), `ls` to browse the data model.
- **More reads:** `wifi`, `upnp`.
- **`watch`:** reports devices joining/leaving or changing IP, WAN down/up and address changes, port forwards added/removed/changed, UPnP switches. JSON lines with `--json`. Reconnects after drops, never after a refused login.
- USP codec: Set, Add, Delete and their responses, including per-parameter errors.
- The distribution is named `bt-hubctl`, because `hubctl` is taken on PyPI. It is not published there yet. The command and import name stay `hubctl`.
- Fix: `get` no longer suggests logging in when you already are.

## 0.1.0 (2026-12-12)

- First version: open and admin login over USP/MQTT/WSS, certificate pinning, keyring login; `status`, `devices`, `portmap list`, `get`, `instances`, `login`, `logout`, `trust`.
