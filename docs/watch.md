# Watching for changes

`hubctl watch` reads a small part of the hub (an EE Smart Hub Plus or BT Smart Hub 3) every 30 seconds and prints what changed since the last read. It runs until you press Ctrl+C. It needs `hubctl login`, and it changes nothing on the hub.

```console
$ hubctl known baseline
2 added, 2 known in total (...\known-devices.json)

$ hubctl watch
Watching 192.168.1.254 every 30 s. Ctrl+C to stop.
2026-12-30T15:22:46+00:00  Device joined: unnamed (192.168.1.57, aa:bb:cc:dd:ee:ff, private address)
2026-12-30T15:22:46+00:00  New device on the network: unnamed (192.168.1.57, aa:bb:cc:dd:ee:ff, private address)
2026-12-30T15:23:16+00:00  A device opened a port itself: NAT-PMP UDP 51820 -> 192.168.1.10
2026-12-30T15:23:46+00:00  WAN Up -> Down
2026-12-30T15:24:16+00:00  WAN Down -> Up
2026-12-30T15:24:16+00:00  WAN address 203.0.113.7 -> 203.0.113.9
```

This run is from the fake hub in the test suite. `hubctl known baseline` marked every device the hub knew as known, so that only later ones count as new. [New devices](#new-devices) has more on that. Then a phone joined, a device opened a port for itself, and the broadband dropped and came back with a new address.

The folder in the first answer is cut to `...`. The times are in UTC.

The hub can't push most of these changes itself. Its own notifications only cover starting up, restarts and firmware updates, so hubctl polls.

## What it reports

| Kind | When | Notifies by default |
|---|---|---|
| `device-new` | A device connects that isn't in your known-devices list | yes |
| `device-joined` | A device connects | no |
| `device-left` | A device disconnects | no |
| `device-moved` | A connected device gets a different IP address | no |
| `wan-down` | The broadband goes down | yes |
| `wan-up` | The broadband comes back | yes |
| `wan-ip` | Your public IP address changes | yes |
| `portmap-added` | A port forward appears, whoever made it | yes |
| `portmap-removed` | A port forward goes | yes |
| `portmap-changed` | A port forward is switched on or off, renamed, or gets another protocol, other ports, another source or another device | yes |
| `pinhole-added` | A device opens a port for itself with NAT-PMP or PCP | yes |
| `pinhole-removed` | A pinhole is closed or expires | no |
| `upnp` | UPnP is switched on or off | yes |

Every kind is printed in the terminal. The last column is about [notifications](#notifications).

A device that isn't on your list gets two lines when it connects, as in the sample: `Device joined`, then `New device on the network`.

## Options

| Option | What it does |
|---|---|
| `--interval SECONDS` | Time between reads. Default 30, at least 5, at most 86400 (a day) |
| `--count N` | Stop after N reads (at least 1) |
| `--max-failures N` | Give up after N failed attempts in a row to reach the hub. Default 10 |
| `--no-new-devices` | Don't report new devices, and don't touch the known-devices files |
| `--webhook URL` | Send notifications to this address. Can be given more than once. `HUBCTL_WEBHOOK` sets it too |
| `--toast` | Show notifications on this computer's desktop |
| `--notify-on KINDS` | Which kinds notify: `default`, `all`, or a comma list such as `device-new,wan-down` |

Event lines go to standard output. The `Watching ...` line, lost connections and failed notifications go to the error stream. If you aren't logged in, `watch` says so before it prints anything else.

With `hubctl --json watch`, each event is one line of JSON:

```json
{"kind": "device-new", "text": "New device on the network: unnamed (192.168.1.57, aa:bb:cc:dd:ee:ff, private address)", "time": "2026-12-30T16:20:04+00:00", "mac": "aa:bb:cc:dd:ee:ff"}
```

`mac` is the address to give to `hubctl known add`. It is `null` for every kind but `device-new`.

## Tables that read empty for a moment

Now and then the hub answers with an empty table (no devices, no port forwards) for a moment, although nothing changed. `watch` doesn't take that for a change:

- A table that had rows and reads empty is read a second time at once. If it is still empty, its rows only count as gone when the next read finds it empty too. So the last device leaving, or the last forward being removed, is reported one read late.
- If a table is empty when `watch` starts, it waits 3 seconds and reads once more, so that what it finds later is not reported as new. A hub with no port forwards or no pinholes gets this wait at every start.
- With `--count`, a table that reads empty at the last read is read once more after 3 seconds, and reported if it is still empty.
- Pinholes are kept in a part of the firewall that the hub sometimes doesn't list. While it isn't listed, `watch` keeps what it knew, and reports what changed once the list is back.

## When the hub stops answering

`watch` waits and tries again. The first wait is as long as the interval, and each one after that is twice as long, up to ten minutes. This is the fake hub again, after it was made to stop answering:

```text
Lost the hub (no answer to GET within 30 s); retrying in 30 s
Lost the hub (no answer to GET within 30 s); retrying in 60 s
Lost the hub (no answer to GET within 30 s); retrying in 120 s
```

The part in brackets is the error from that attempt, so it reads differently when the hub can't be reached at all.

Each reconnect sends the admin password again, so `watch` doesn't go on for ever. After `--max-failures` failed attempts in a row it gives up with exit code 1. If the hub refuses the password, it stops at once with exit code 3.

## New devices

hubctl keeps a list of the devices you know, by MAC address, in `<config>/known-devices.json`. `<config>` is hubctl's own folder, and [commands.md](commands.md#files) says where it is.

- `hubctl known baseline` marks every device the hub knows now as known. If you skip this, the first `hubctl watch` does it for you and reports no new devices that time. `known baseline` refuses while the hub lists no devices at all, which it does for a moment now and then.
- After that, `watch` reports any other MAC address as `device-new`, once. When it has somewhere to send an alert about new devices, once means once an alert has gone out: if none did, the next run of `watch` reports the device again.
- The device stays marked NEW in `hubctl devices` until you accept it with `hubctl known add MAC`, or `hubctl known add MAC --name "Sam's phone"`.
- `hubctl known forget MAC` takes a device off the list.
- `hubctl devices --new` lists the devices that aren't on it.

`hubctl known add` needs a list to add to. Without one it changes nothing and tells you to run `hubctl known baseline` first. A list with one device in it would make every other device count as new.

A MAC address can be written in any of the usual ways: `aa:bb:cc:dd:ee:ff`, `AA-BB-CC-DD-EE-FF`, `aabb-ccdd-eeff`, or `a:b:c:d:e:f` with the leading zeros left out, as macOS prints them.

After the run at the top of this page, in a window 80 columns wide:

```console
$ hubctl devices --new
                        1 new device
┏━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━┓
┃ Name ┃ IP           ┃ MAC                 ┃ On      ┃ New ┃
┡━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━┩
│ -    │ 192.168.1.57 │ aa:bb:cc:dd:ee:ff * │ Wi-Fi 1 │ NEW │
└──────┴──────────────┴─────────────────────┴─────────┴─────┘

$ hubctl known add aa:bb:cc:dd:ee:ff --name "Sam's phone"
Known: aa:bb:cc:dd:ee:ff Sam's phone
```

Apart from that first baseline, `watch` never adds a device to the list for you. What it has already reported goes in a separate file, `<config>/seen-devices.json`.

Two empty files appear next to the lists, `.known-devices.json.lock` and `.seen-devices.json.lock`. hubctl uses them so that two commands never change a list at the same moment. If a second command can't get its turn within 5 seconds, it says `another hubctl is changing known-devices.json: try again in a moment`.

Phones and laptops often use a made-up MAC address for each network, and some change it now and then. Such a device shows up as new again when it does. `hubctl devices` marks these addresses with `*`.

## Notifications

All the events from one read are sent as one message: new devices first, then the other urgent ones, then the rest.

A notification that fails is reported on the error stream and doesn't stop the watch:

- What a service didn't take is sent again after the next read, in one message with whatever is new by then. The same failure is printed once, not at every read, and `Notification working again` is printed when the service takes the message after all.
- If the server itself refuses the message (an answer such as 404 or 403, which mostly means the address is wrong), it gets three tries. Then those lines are given up, so that one message the server will never take can't hold up the ones after it. Answers that are about the moment (500 and above, 408, 429) and a server that can't be reached are tried again for as long as `watch` runs.
- At most 200 lines are kept for a service that isn't taking them. Older ones are dropped, and the message ends with `... and N more`.
- Discord takes 2,000 characters and ntfy 4,096 bytes in one message. A longer message is cut at a line, ends with `... and N more`, and the lines that didn't fit follow after the next read.
- When `watch` stops, it tries once more. If a new device's alert never went out, it says so, and the next run reports that device again.

Try your settings first:

```sh
hubctl notify-test --webhook https://ntfy.sh/your-topic
hubctl notify-test --toast
```

`notify-test` sends one message that says it is only a test, then prints how many places it reached. With a test server on the same computer it printed `Sent to 1 of 1: webhook 127.0.0.1`. Its exit code is 1 if one of them failed. `hubctl --json notify-test ...` prints the same as JSON: `sent`, `of`, `to` (the names) and `failed` (one line of text for each failure).

### Webhooks

A webhook is a web address that takes messages for a service such as ntfy, Discord or Slack. hubctl picks the format from the address:

| Address | What is sent |
|---|---|
| `discord.com/api/webhooks/...`, or with a version as in `/api/v10/webhooks/...` | A Discord message. Mentions and link previews are off, and formatting is escaped |
| `hooks.slack.com/...` | A Slack message, with `<`, `>` and `&` escaped |
| A host name with `ntfy` as one of its parts, such as `ntfy.sh` or `ntfy.example.org` | The text, with `Title`, `Priority` and `Tags` headers |
| Anything else | JSON with `title`, `message`, `urgent`, `hub` and `events` |

`discordapp.com` and names ending in `.discord.com` count as Discord too.

If the address doesn't show which service it is, say so in front of it. A ntfy server of your own at `http://192.168.1.10:8080/alerts` is written `ntfy+http://192.168.1.10:8080/alerts`. `discord+`, `slack+` and `json+` work the same way.

This is the JSON that `hubctl notify-test` posted to a test server on the same computer. It is sent as one line, and is laid out here to make it easier to read:

```json
{
  "title": "Router: device new",
  "message": "hubctl notify-test: this is only a test",
  "urgent": true,
  "hub": "192.168.1.254",
  "events": [
    {
      "kind": "device-new",
      "text": "hubctl notify-test: this is only a test",
      "time": "2026-12-30T15:21:31+00:00",
      "mac": null
    }
  ]
}
```

With more than one event the title is a count, such as `Router: 2 changes`, and `message` has one line per event. `urgent` is true for a new device, the broadband going down, a new port forward, a new pinhole and a UPnP switch. On ntfy it sets the priority to high.

Rules for the address:

- It must be `https://`. Plain `http://` is only accepted for an address on your own network: an IP address in `10.x.x.x`, `172.16` to `172.31`, `192.168.x.x`, `127.x.x.x` or `169.254.x.x` (in IPv6 `::1`, `fc00::/7` and `fe80::/10`), a name without a dot, or a name ending in `.local`, `.lan`, `.home.arpa` or `.internal`. Anything else is refused before the watch starts (exit code 2). A Tailscale address (`100.x.x.x`) doesn't count, so use `https://` there.
- The host must be a name made of letters, digits, dots and hyphens, or an IP address.
- A plain `http://` message never goes through a proxy, whatever the environment says. An `https://` one uses the system's proxy settings.
- Redirects are refused, so the message can't be sent on to somewhere else.
- A `user:password@` in the address is sent as a login header.
- The server gets 10 seconds for each step (connecting, and each part of its answer), so a slow one can hold a read up for longer than that.
- hubctl never prints the address, because it usually contains a secret token. Messages and errors name the host only, as in `webhook 127.0.0.1` above. Setting `HUBCTL_WEBHOOK` instead of typing `--webhook` also keeps the address out of your command history. Several addresses in it are separated by spaces.

What you send leaves your network. The messages carry device names, LAN addresses and MAC addresses, and a `wan-ip` message carries your public IP address. They go to whichever service the webhook belongs to.

### Desktop notifications

`--toast` uses what the system has: a toast on Windows, a notification on macOS, or `notify-send` on Linux (package `libnotify-bin`).

Windows shows only the first few lines of a long message, so with many changes at once a webhook tells you more. On Linux `<` and `>` in a device's name are shown as `‹` and `›`, because some desktops would read them as formatting. I have only run the Windows one. If the program that shows the notification doesn't finish within 30 seconds, that counts as a failure and is tried again like any other.

## Running it all the time

`watch` is an ordinary program that runs until it is stopped. To keep it running, start it from whatever your system uses for that: Task Scheduler on Windows, a systemd service on Linux. Its exit code is 0 after Ctrl+C or `--count`, 1 if it gave up on the hub and 3 if the hub refused the password.
