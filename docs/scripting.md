# Scripts, Python and AI agents

How to use hubctl from a script, from Python, or from an AI agent. Every command and option is in [commands.md](commands.md).

## JSON

Put `--json` before the command. `hubctl devices --json` is a usage error. `hubctl --json devices` prints a list with one object for each device:

```json
{
  "index": 1,
  "name": "media-server",
  "ip_address": "192.168.1.10",
  "mac_address": "00:00:5e:00:53:10",
  "active": true,
  "address_source": null,
  "interface": "Device.Ethernet.Interface.1.",
  "user_name": null,
  "device_type": "Computer",
  "label": "media-server",
  "private_mac": false,
  "new": false
}
```

`label` is the name to show: the one you gave the device in Hub Manager if there is one, else the name the device gave itself. `private_mac` says that the MAC address is one the device made up. `new` says that the device is not on your list of known devices. While there is no list it is `false` for every device.

When a command fails there is no JSON error object. Standard output stays empty, the reason is one line of text on the error stream (stderr), and the exit code says what kind of failure it was.

Every command that shows the hub's settings or state prints JSON this way, and `watch` prints one JSON object per line. A command that changes something prints its plan as JSON, with `plan_id` and `applied`. `dump`, `known baseline` and `audit --init` write a file and print a line of text.

The exit codes are listed in [commands.md](commands.md#exit-codes).

## Rules for scripts and AI agents

- Read with `--json` and go by the exit code.
- To change something, run the command without `--apply`, which is a dry run. Show the plan to the person, and repeat the command with `--apply --plan` and the ID once they agree. No setting changes without those two options.
- `hubctl trust` and `hubctl login` ask a question, so a person runs them once, in a terminal. The password cannot be passed as an option or in an environment variable.

## Python

To use hubctl as a library in a project of your own, add it with `uv add git+https://github.com/Peterhepden/bt-ee-hub-cli` or `pip install git+https://github.com/Peterhepden/bt-ee-hub-cli`.

This example uses the certificate that `hubctl trust` saved and the password that `hubctl login` stored. It prints the firmware version, the name of a Wi-Fi network as the hub returns it, and a line for each connected device:

```python
from hubctl import credentials, model, open_hub, trust

HOST = "192.168.1.254"
certificate = trust.load_pinned(HOST)  # saved by `hubctl trust`
if certificate is None:
    raise SystemExit("Run `hubctl trust` first.")
password = credentials.get_password(HOST)  # stored by `hubctl login`, or None

with open_hub(HOST, trust.pinned_context(certificate), password=password) as hub:
    print(model.device_info(hub).software_version)
    print(hub.get("Device.WiFi.SSID.1.SSID"))  # any TR-181 path
    for device in model.hosts(hub):  # needs the admin password
        if device.active:
            print(device.label, device.ip_address, device.mac_address)
```

`open_hub` returns a client that is already connected, and the `with` block closes it. `hubctl.model` has more functions like `device_info` and `hosts`: `port_mappings`, `wifi_networks`, `pinholes`, `firewall_rules`, `wan`, `dhcp_pool`, `event_log` and `ping`. The Python interface may change before version 1.0.

## Another language

[protocol.md](protocol.md) describes the exchange step by step: where the serial number comes from, the MQTT topics, the login for each level, the messages, and the hub's quirks.
