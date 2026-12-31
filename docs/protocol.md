# The local protocol of the EE Smart Hub Plus and BT Smart Hub 3: USP over MQTT over WebSocket

This page describes how a program on your home network can read and change the settings of an EE Smart Hub Plus or BT Smart Hub 3 router: the connected devices, port forwarding, Wi-Fi, DHCP and everything else the hub keeps. It is for anyone who wants to write their own client, in Python or any other language, or to check what hubctl sends.

The hub has no HTTP, XML or REST API. Its own web page, which is called Hub Manager and is at `http://192.168.1.254` (`bthomehub.home`), does everything with USP messages. Nothing here needs special access: it is what the web page does in your browser.

USP is the Broadband Forum's User Services Platform, TR-369. The messages are protobuf. They travel over MQTT 3.1.1, and the MQTT connection runs inside a WebSocket. The settings are the standard TR-181 `Device.` data model plus BT's own `X_BT-COM_` parameters.

This page is based on reading Hub Manager's code and on testing. I haven't compared every model, brand and firmware, so details may differ on yours. EE sells the models SH31B and SH32B as the Smart Hub Plus (or Smart Hub 6 Plus), and BT sells the same models as the BT Smart Hub 3. The BT Smart Hub 2 and the older Home Hubs have a different web page that works over HTTP, and this page doesn't apply to them.

hubctl is a command-line tool and Python library built on what is written here. To call it from a script instead of writing a client, see [commands.md](commands.md#json-output) for its JSON output and exit codes. Its code can be read alongside this page: [transport.py](../src/hubctl/transport.py) is the MQTT session, [usp.py](../src/hubctl/usp.py) builds and reads the messages, and [model.py](../src/hubctl/model.py) knows what the parameters mean.

## The short version

1. Open `https://<hub>/config.json` and take `SerialNumber` from it. The hub's certificate is from BT's own private authority, so the usual check fails. See [TLS](#tls).
2. Open a WebSocket to `wss://<hub>/ws` and speak MQTT 3.1.1 over it. Log in as `default` / `default` to read what the hub shows anyone, or as `admin` with the hub's admin password for everything.
3. Subscribe to `/<serial>/usp/<level>/reply-to/<id>`, where `<level>` is `open` or `admin` and `<id>` is a random UUID you pick.
4. Publish each request, a USP record in protobuf, to `/<serial>/usp/<level>/request/reply-to=<your reply topic with every "/" written as %2F>`.
5. The answer arrives on your reply topic. Match it to the request by `msg_id`.

The rest of this page fills in each step, then lists what I learned about the hub's data model.

## Big picture

```text
 browser / hubctl                      Smart Hub
 ┌──────────────────┐   wss://<hub>/ws   ┌────────────────────────────┐
 │ USP controller   │ ── MQTT 3.1.1 ───► │ MQTT broker                │
 │ (usp-gui-open /  │ ◄───────────────── │   │                        │
 │  usp-gui-admin)  │                    │ USP agent (TR-369)         │
 └──────────────────┘                    │   └─ TR-181 Device.* model │
                                         └────────────────────────────┘
```

- In USP's words the hub is the agent, and the program that asks it is the controller.
- `http://<hub>/` only redirects to HTTPS. `https://<hub>/` serves Hub Manager, a React single-page app. Its own code calls it "Hub Client".
- Every read and write the app makes is a USP message carried over MQTT.

## Finding the serial number

`GET https://<hub>/config.json` returns:

```json
{ "SerialNumber": "<string>", "Brand": "<string>" }
```

`SerialNumber` goes into every MQTT topic and into the agent's endpoint ID exactly as it stands. It is a model prefix followed by `:999999:9999999999`, with digits where the nines are. That is the serial number printed on the hub's label, with a colon where the label has a `+`.

`Brand` picks the look of Hub Manager. Its code knows five values: `Consumer` and `EE` give EE's look, `Consumer-BT` gives BT's, `Enterprise` gives BT Business's and `Plusnet` gives Plusnet's. A few pages depend on it too: the Phone page is for EE and BT, and the Static IP page is for BT Business. hubctl doesn't use it.

hubctl refuses a serial number that contains `/`, `#`, `+`, `%`, a space or a control character, or that is longer than 64 characters. Any of those would change the meaning of a topic. It also reads `config.json` without a proxy, without following redirects, and stops after 1 MB or 10 seconds (sooner if `--timeout` is shorter).

## TLS

The hub's certificate is issued by BT's own private authority (the issuer's name is "BT Hub Intermediate CA-firmware") for the name `bthomehub.home`. A normal certificate check can't pass.

Hub Manager's MQTT options include `rejectUnauthorized: false`. In a browser that option does nothing: the browser itself decides whether to accept the certificate.

hubctl saves the certificate the first time, after showing its fingerprint and asking, and accepts only that one from then on (certificate pinning). The code is in [trust.py](../src/hubctl/trust.py). [security.md](security.md#the-certificate) says what this check proves and what it can't.

## MQTT session

| Setting | Value |
|---|---|
| URL | `wss://<hub>:443/ws` |
| Protocol | MQTT 3.1.1 |
| Client ID | `gui-<uuid>` |
| Login, open level | `default` / `default`. It is public: it is in Hub Manager's code |
| Login, admin level | `admin` / the hub's admin password, which is printed on the hub's card unless it was changed |
| QoS | 1 for publishes and subscriptions |
| Keep-alive | hubctl uses 30 seconds |

A wrong admin password is refused in the MQTT CONNACK. Hub Manager counts failed logins, and repeated wrong passwords can lock you out of it. I haven't tested whether that count is kept by the hub itself or only by the web page, or how many it takes. Either way, a client should never retry a refused login by itself.

## Topics

| Purpose | Topic |
|---|---|
| You subscribe here for answers | `/<serial>/usp/<level>/reply-to/<id>` |
| You publish requests here | `/<serial>/usp/<level>/request/reply-to=<reply topic>` |
| The hub publishes notifications here | `/<serial>/usp/<level>/response` |

`<level>` is `open` or `admin`, and `<id>` is a random UUID the client picks. In the request topic, every `/` of the reply topic is written as `%2F`. With the serial number of the test suite's fake hub, hubctl builds these:

```text
/TEST:000000:0000000000/usp/admin/reply-to/3f2b0c9e-5a41-4d6e-9b7a-1c2d3e4f5a6b
/TEST:000000:0000000000/usp/admin/request/reply-to=%2FTEST:000000:0000000000%2Fusp%2Fadmin%2Freply-to%2F3f2b0c9e-5a41-4d6e-9b7a-1c2d3e4f5a6b
/TEST:000000:0000000000/usp/admin/response
```

The reply topic is part of the request topic because MQTT 3.1.1 has no field for it. This is how USP's MQTT binding does it for MQTT 3.1.1 (requirement R-MQTT.24 of [TR-369](https://usp.technology/specification/index.html)).

The notification topic is shared by every client at that level, Hub Manager included. You only need it for commands that answer later. See [Commands that answer later](#commands-that-answer-later-ping).

## USP records and messages

Every MQTT payload is one USP record, and the record carries one USP message. Both are protobuf. The two `.proto` files are in this repository under [proto/](../proto/), as the Broadband Forum publishes them.

The record:

- `version` is `"1.0"`.
- `to_id` is `os::012345-<serial>`. `from_id` is `usp-gui-open` or `usp-gui-admin`, to match the level.
- The payload is not encrypted and there is no session context: the message sits in `no_session_context.payload`.

This is a Get as hubctl builds it, printed in protobuf's text form. The `msg_id` is set to `1` here to keep the example short. First the record, then the message inside its payload:

```text
version: "1.0"
to_id: "os::012345-TEST:000000:0000000000"
from_id: "usp-gui-admin"
no_session_context {
  payload: "\n\005\n\0011\020\001\022\037\n\035\n\033\n\031Device.UPnP.Device.Enable"
}
```

```text
header {
  msg_id: "1"
  msg_type: GET
}
body {
  request {
    get {
      param_paths: "Device.UPnP.Device.Enable"
    }
  }
}
```

And the answer, here from the fake hub in the test suite:

```text
header {
  msg_id: "1"
  msg_type: GET_RESP
}
body {
  response {
    get_resp {
      req_path_results {
        requested_path: "Device.UPnP.Device.Enable"
        resolved_path_results {
          resolved_path: "Device.UPnP.Device."
          result_params {
            key: "Enable"
            value: "1"
          }
        }
      }
    }
  }
}
```

The messages Hub Manager uses, and what hubctl puts in each:

| Message | What it does | Fields hubctl sets |
|---|---|---|
| Get | Read parameters | `param_paths`: full names, a path ending in `.` for everything below it, or `*` in place of a row number |
| GetInstances | List the rows of a table | `obj_paths`, `first_level_only` |
| Set | Change parameters | `update_objs`, each with `obj_path` and `param_settings` (`param`, `value`, `required: true`). `allow_partial` is false |
| Add | Make a row in a table | `create_objs`, each with the table's `obj_path` and `param_settings`. The answer names the new row in `instantiated_path` |
| Delete | Remove rows | `obj_paths`. `allow_partial` is false |
| Operate | Run a command such as `Device.Reboot()` | `command`, `command_key`, `send_resp: true`, `input_args` |
| Notify | Sent by the hub: the result of a command that answers later | See below |

Good to know:

- Requests and answers are matched by `header.msg_id`. hubctl uses a fresh UUID for each.
- Every value is text, numbers and booleans included.
- Booleans read back as `1` or `0` whatever form was sent. When hubctl compares values it takes `1` and `true` to be the same, and `0` and `false`.
- A USP agent may answer a path ending in `.` with one result per object, or with one result and names such as `1.HostName`. hubctl reads both forms.
- Set, Add and Delete behave as TR-369 describes at the admin level. With `required: true` on every parameter, TR-369 has the agent reject the whole object if one value is refused.

## What each level can see and do

| Level | Login | What it can do |
|---|---|---|
| open | `default` / `default` | Read part of the data model. Writes are refused with USP error 7006 |
| admin | `admin` / the admin password | Read the whole model, change it and run commands |

The open level shows more than the hub's model and firmware. Anyone who can reach the hub on your network can read these without a password:

- the model and the firmware version
- every Wi-Fi network's name (SSID), whether it is on, its security mode and whether WPS is on
- the radios, their bands and channels
- the hub's own interface names and addresses, including the public IPv4 and IPv6 addresses
- the DHCP pools' router, DNS servers and lease time
- the Ethernet ports' speeds and byte counters
- the state of the LEDs
- the status of the phone line (Digital Voice)
- the list of USP subscriptions
- the names of the hub's software modules

It does not show the connected devices, the port forwards, the firewall, the event log, any password, or how long the hub has been up.

A path that the open level may not read answers with success and no values. There is no error. `Device.DeviceInfo.UpTime` is one. So an empty answer at the open level doesn't tell you whether the thing is missing or hidden.

This is how the hub behaves, whatever client is used. It is worth knowing if you have guests on your Wi-Fi.

## Errors

Errors come back as ordinary USP errors, either in place of the answer or inside it, next to the path they are about. hubctl reads both. The ones I met:

| Code | TR-369 name | When |
|---|---|---|
| 7006 | Permission denied | A write at the open level |
| 7022 | Command failure | A command the firmware refuses even to the admin login. The message was "No permission to perform operation" |
| 7026 | Invalid path | A path the model doesn't have. The message was "Path is invalid" |

hubctl uses code 7000 itself when it can't use an answer: one of the wrong kind for the request, or an answer to an Add that doesn't name the one row it made. Those errors come from hubctl and the hub didn't send them. A payload that can't be read as a USP record is ignored, so that request ends as a timeout.

## Empty tables and missing rows

What I saw:

- A table that exists but has no rows answers with success and nothing in it. That goes for a Get of the table (`Device.Firewall.Chain.2.Rule.`), a Get with a wildcard (`Device.Firewall.Chain.2.Rule.*.Enable`), a GetInstances, and even a Get of one row that isn't there (`Device.Firewall.Chain.2.Rule.1.`).
- A table name that doesn't exist anywhere in the model answers with error 7026.

What I saw earlier in December, with the Wi-Fi access points:

- Now and then, for minutes at a time, the hub reports `Device.WiFi.AccessPoint.` as an empty table. There is no error, GetInstances returns nothing and wildcards return nothing. Explicit paths such as `Device.WiFi.AccessPoint.1.Enable` failed with 7026 and the message "Invalid instance numbers". The SSIDs and radios are still there, and the table comes back by itself. Don't plan Wi-Fi changes while it is missing.

The two don't agree about a row that isn't there: nothing in one case, error 7026 in the other. I don't know the rule, so treat both as "not there".

A deleted row can still be read back for a few seconds, although the Delete answered with success. Keep looking for a while before you call the delete failed. hubctl looks for up to 10 seconds.

## What the parameters mean

These are the parts of the data model hubctl uses. `{i}` stands for a row number.

Devices:

- `Device.Hosts.Host.{i}.`: `HostName`, `IPAddress`, `PhysAddress` (the MAC address), `Active`, `Layer1Interface` (the Ethernet port or Wi-Fi network it is on).
- `X_BT-COM_UserHostName` is the name Hub Manager shows, which is the MAC address if there is no better one. `X_BT-COM_DeviceType` is the hub's guess at what the device is.

Port forwards:

- `Device.NAT.PortMapping.{i}.`: `Enable`, `Description`, `Protocol`, `ExternalPort`, `ExternalPortEndRange`, `InternalPort`, `InternalClient`, `Interface`, `Origin`.
- Forwards made in Hub Manager have `Origin = Controller` and `Description = UserInterface|<ms timestamp>|<name>`. Ones made by a device over UPnP have `Origin = UPnP` and never run out (`LeaseDuration = 0`). Some of those report `Protocol = TCP` although their description says UDP.
- To add one the way Hub Manager does, hubctl sends `Enable`, `Description`, `Protocol`, `ExternalPort`, `ExternalPortEndRange`, `InternalPort`, `InternalClient`, `Interface` (the path of the `wan` IP interface), `AllInterfaces = false`, `RemoteHost` (empty) and `LeaseDuration = 0`. A forward for both TCP and UDP is two rows.
- `Device.UPnP.Device.Enable` switches UPnP.

Pinholes (ports that devices opened with NAT-PMP or PCP):

- They are not in `Device.NAT.PortMapping.`. They are in the firewall chain whose `Creator` is `PortMapping` (such as `Device.Firewall.Chain.2.`), one `Rule.{i}.` each.
- Each has `Description` (`NAT-PMP <port> <proto>` or `PCP MAP <nonce> ...`), `Protocol` (6 is TCP, 17 is UDP, -1 or 255 is any), `DestIP`, `DestPort`, `DestPortRangeMax`, `Enable` and `ExpiryDate`.
- Expired rules can stay listed, still with `Enable = 1`, for hours. Compare `ExpiryDate` with `Device.Time.CurrentLocalTime`, which carries the local offset from UTC (`+01:00` in summer).
- I once saw pinholes stay listed after UPnP was switched off. NAT-PMP itself seems to follow the UPnP switch, but I haven't tested that properly.
- The hub keeps this chain when it is empty.

The firewall:

- The rules are in `Device.Firewall.Chain.{i}.Rule.{j}.`. The hub's own are in the chain with `Creator = Defaults`.
- `Order` gives the order the rules apply in. `-1` means "any" for `DestPort` and `IPVersion`.
- I found no `Device.Firewall.Enable` and no firewall level parameter.

Broadband:

- The `Device.IP.Interface.{i}.` whose `Name` is `wan` has the public addresses and the `IPv6Prefix.` table.
- `Device.PPP.Interface.1.` has `ConnectionStatus`, `LastChange` (seconds), `LastConnectionError` (which keeps its old value while connected), `CurrentMRUSize` and `IPCP.DNSServers`.
- `Device.Ethernet.Interface.{i}.CurrentBitRate` is the speed of each port in Mbit/s, and 0 if nothing is plugged in. `eth0` is the broadband side.

Wi-Fi:

- A network only broadcasts when both `Device.WiFi.SSID.{i}.Enable` and the `Enable` of the matching `Device.WiFi.AccessPoint.{j}.` are on. The access point points at its network with `SSIDReference`.
- The guest networks are the SSIDs whose `Name` is `guest_2G` and `guest_5G`. `Name` is the hub's internal name. The name people see is `SSID`.
- Passphrases come back in clear text to the admin login, in `Device.WiFi.AccessPoint.{i}.Security.X_BT-COM_KeyPassphrase` and `X_BT-COM_SAEPassphrase`.
- An open network has `Security.ModeEnabled = None`. WPS is `WPS.Enable`. Some unused access points are enabled but open, which only matters if their SSID and radio are on.

DHCP:

- `Device.DHCPv4.Server.Pool.1.`: `Enable`, `MinAddress`, `MaxAddress`, `SubnetMask`, `IPRouters`, `DNSServers`, `LeaseTime`.
- Reservations are `Device.DHCPv4.Server.Pool.1.StaticAddress.{i}.` with `Chaddr` (the MAC address), `Yiaddr` (the IP address) and `Enable`.

Commands (USP Operate):

- `Device.Reboot()` restarts the hub. `Device.FactoryReset()` is there too.
- `Device.X_BT-COM_EventLog.Fetch()` reads the event log. Inputs: `Severity`, `Type`, `Limit`, `Offset` and `Order` (`Ascending` or `Descending`). Outputs: `Log.{i}.Timestamp`, `Log.{i}.Severity`, `Log.{i}.Type` and `Log.{i}.Message`.
- The log's types are in `Device.X_BT-COM_EventLog.SupportedEventTypes`. For example `Network,WAN,DSL,WiFi,LAN`. `Type` has to match one of them letter for letter, and an empty `Type` means all.
- `Device.IP.Diagnostics.IPPing()` answers later. See the next section.
- `GetSupportedDM` is restricted for the web page's role and only lists the firmware commands.

Other things:

- `Get Device.` returns the whole tree, about 5,000 parameters, in about 12 seconds.
- The hub's own `Device.LocalAgent.Subscription.` rows only cover starting up, restarts and firmware events. For anything else a client has to poll.
- Mini Hubs are under `Device.ProxiedDevice.`.

## Commands that answer later (ping)

`Device.IP.Diagnostics.IPPing()` answers the Operate at once with `req_obj_path` set to a `Device.LocalAgent.Request.{i}` row, and reports its result later in a Notify message of the kind OperationComplete. Hub Manager and hubctl do it like this:

1. Subscribe to `/<serial>/usp/<level>/response`. The result arrives on that topic. Your reply topic doesn't get it. Every client at that level shares the topic.
2. Add a row to `Device.LocalAgent.Subscription.` with `ID` (any unique string; hubctl uses `hubctl-` and 16 random hex digits), `Enable = true`, `NotifType = OperationComplete`, `ReferenceList = Device.IP.Diagnostics.IPPing()` and `Persistent = false`.
3. Send the Operate with a fresh `command_key` and `send_resp: true`.
4. Wait for the OperationComplete whose `command_key` is yours, and ignore the others. If the Notify has `send_resp` set, answer it with a NotifyResp that carries the same `msg_id` and the `subscription_id`. Only do that for your own subscription.
5. Delete the subscription row, also when the command failed or timed out.

For a ping, hubctl waits as long as the pings can take (the number of pings times the timeout) plus 30 seconds. That is 50 seconds with its defaults. If the answer to its Add never came, it looks the row up by its `ID` afterwards and deletes it.

A Notify as hubctl reads it. This one was built by the test suite:

```text
header {
  msg_id: "589564dc-3462-417f-a0c0-9b998497d5d2"
  msg_type: NOTIFY
}
body {
  request {
    notify {
      subscription_id: "hubctl-0123456789abcdef"
      send_resp: true
      oper_complete {
        obj_path: "Device.IP.Diagnostics."
        command_name: "IPPing()"
        command_key: "k2"
        req_output_args {
          output_args {
            key: "Status"
            value: "Complete"
          }
          output_args {
            key: "SuccessCount"
            value: "4"
          }
        }
      }
    }
  }
}
```

IPPing inputs: `Host`, `ProtocolVersion` (`IPv4` or `IPv6`), `NumberOfRepetitions`, `DataBlockSize` and `Timeout` (milliseconds).

IPPing outputs: `Status` (`Complete`, `Error_CannotResolveHostName` and others), `SuccessCount`, `FailureCount`, `MinimumResponseTime`, `AverageResponseTime` and `MaximumResponseTime` (milliseconds), the same three with `Detailed` on the end (microseconds), and `IPAddressUsed` (the hub's source address, which is empty for IPv4).

These are refused with USP error 7022, even for the admin login: `Device.IP.Diagnostics.TraceRoute()`, `Device.IP.Diagnostics.DownloadDiagnostics()`, `Device.IP.Diagnostics.ServerSelectionDiagnostics()` and `Device.DNS.Diagnostics.NSLookupDiagnostics()`.

Another command that Hub Manager uses in the same way is `Device.WiFi.Radio.{i}.X_BT-COM_Rescan()`.

## Paths Hub Manager reads

`Device.DeviceInfo.`, `Device.IP.Interface.`, `Device.Hosts.Host.`, `Device.NAT.PortMapping.`, `Device.WiFi.SSID.`, `Device.WiFi.AccessPoint.`, `Device.WiFi.Radio.`, `Device.Firewall.`, `Device.DHCPv4.Server.Pool.` and `Device.ProxiedDevice.`.
