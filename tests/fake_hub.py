"""A fake Smart Hub for tests: an in-process MQTT broker plus a USP agent.

The agent answers Get, GetInstances, Set, Add, Delete and Operate against a flat
``{path: value}`` data model. Like the real hub it answers the public "open"
level with success and no values for what that level may not see, refuses
writes there, stores booleans as "1"/"0" whatever was sent, and reads its own
admin password back as empty whatever it is.

It is stricter than the real hub about the open level. Without a login the
real one shows a good deal more than its model and firmware: the Wi-Fi network
names and radio settings, its own interface addresses, the basics of the DHCP
pool, LED and phone-line status (535 values on the hub this was written
against). The fake one shows the two values the tests need (``OPEN_VISIBLE``).

A flat model can't tell a table with no rows from a table that doesn't exist,
so the agent also knows its tables by shape (``Device.Firewall.Chain.{i}.Rule.``):
every table ``DATA`` has a row of, whatever data it is made with, and any a
test adds to ``tables``. An empty one is answered as the real hub answers it:

* Get on the table (``Device.NAT.PortMapping.``), on rows by wildcard
  (``Device.NAT.PortMapping.*.Enable``) or on a row that isn't there
  (``Device.NAT.PortMapping.7.``): success, with nothing in it;
* GetInstances: success, no instances;
* Add: makes row 1.

Anything else that matches nothing is still error 7026: one parameter of a row
that isn't there (``Device.NAT.PortMapping.7.Enable``, as docs/protocol.md
records), a name that no row of the table has
(``Device.NAT.PortMapping.*.NoSuchName``), and any path in no known table.
"""

from __future__ import annotations

import asyncio
import re
import socket
import threading
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import unquote

import paho.mqtt.client as mqtt
from amqtt.broker import Broker
from paho.mqtt.enums import CallbackAPIVersion, MQTTProtocolVersion

from hubctl import usp
from hubctl._proto import usp_msg_1_0_pb2 as msg_pb
from hubctl.transport import agent_id

SERIAL = "TEST:000000:0000000000"
OPEN_VISIBLE = ("Device.DeviceInfo.ModelName", "Device.DeviceInfo.SoftwareVersion")
#: Kept, and never shown: a Get answers with an empty value (as TR-181 says of passwords).
HIDDEN = ("Device.UserInterface.X_BT-COM_GUIPassword",)
INVALID_PATH = 7026
PERMISSION_DENIED = 7006

DATA: dict[str, str] = {
    "Device.LocalAgent.Subscription.1.ID": "boot",
    "Device.LocalAgent.Subscription.1.Enable": "1",
    "Device.LocalAgent.Subscription.1.NotifType": "Event",
    "Device.LocalAgent.Subscription.1.ReferenceList": "Device.Boot!",
    "Device.LocalAgent.Subscription.1.Persistent": "1",
    "Device.DeviceInfo.ModelName": "Smart Hub TEST",
    "Device.DeviceInfo.Manufacturer": "Example",
    "Device.DeviceInfo.SoftwareVersion": "r0.0.0-TEST",
    "Device.DeviceInfo.UpTime": "93784",
    "Device.DeviceInfo.SerialNumber": "0000000000",
    "Device.IP.Interface.1.Name": "br-lan",
    "Device.IP.Interface.1.Status": "Up",
    "Device.IP.Interface.1.Enable": "true",
    "Device.IP.Interface.1.IPv4Address.1.IPAddress": "192.168.1.254",
    "Device.IP.Interface.3.Name": "wan",
    "Device.IP.Interface.3.Status": "Up",
    "Device.IP.Interface.3.Enable": "true",
    "Device.IP.Interface.3.IPv4Address.1.IPAddress": "203.0.113.7",
    "Device.Hosts.Host.2.HostName": "laptop",
    "Device.Hosts.Host.2.IPAddress": "192.168.1.20",
    "Device.Hosts.Host.2.PhysAddress": "02:00:00:00:00:02",
    "Device.Hosts.Host.2.Active": "false",
    "Device.Hosts.Host.2.Layer1Interface": "Device.WiFi.SSID.1.",
    "Device.Hosts.Host.1.HostName": "media-server",
    "Device.Hosts.Host.1.IPAddress": "192.168.1.10",
    "Device.Hosts.Host.1.PhysAddress": "02:00:00:00:00:01",
    "Device.Hosts.Host.1.Active": "true",
    "Device.Hosts.Host.1.Layer1Interface": "Device.Ethernet.Interface.1.",
    "Device.Hosts.Host.1.IPv4Address.1.IPAddress": "192.168.1.10",
    "Device.NAT.PortMapping.1.Enable": "true",
    "Device.NAT.PortMapping.1.Status": "Enabled",
    "Device.NAT.PortMapping.1.Description": "UserInterface|1700000000000|Plex",
    "Device.NAT.PortMapping.1.Origin": "Controller",
    "Device.NAT.PortMapping.1.Protocol": "TCP",
    "Device.NAT.PortMapping.1.ExternalPort": "32400",
    "Device.NAT.PortMapping.1.ExternalPortEndRange": "0",
    "Device.NAT.PortMapping.1.InternalPort": "32400",
    "Device.NAT.PortMapping.1.InternalClient": "192.168.1.10",
    "Device.NAT.PortMapping.1.Interface": "Device.IP.Interface.3",
    "Device.NAT.PortMapping.4.Enable": "1",
    "Device.NAT.PortMapping.4.Description": "port_map_UDP_41641",
    "Device.NAT.PortMapping.4.Origin": "UPnP",
    "Device.NAT.PortMapping.4.Protocol": "UDP",
    "Device.NAT.PortMapping.4.ExternalPort": "41641",
    "Device.NAT.PortMapping.4.ExternalPortEndRange": "0",
    "Device.NAT.PortMapping.4.InternalPort": "41641",
    "Device.NAT.PortMapping.4.InternalClient": "192.168.1.99",
    "Device.UPnP.Device.Enable": "1",
    "Device.WiFi.Radio.1.OperatingFrequencyBand": "2.4GHz",
    "Device.WiFi.Radio.1.Channel": "11",
    "Device.WiFi.Radio.1.CurrentOperatingChannelBandwidth": "20MHz",
    "Device.WiFi.Radio.1.OperatingStandards": "g,n,ax",
    "Device.WiFi.SSID.1.Name": "main_2G",
    "Device.WiFi.SSID.1.SSID": "TEST-NET",
    "Device.WiFi.SSID.1.Enable": "1",
    "Device.WiFi.SSID.1.Status": "Up",
    "Device.WiFi.SSID.1.LowerLayers": "Device.WiFi.Radio.1",
    "Device.WiFi.SSID.1.Stats.BytesSent": "12345",
    "Device.WiFi.AccessPoint.1.SSIDReference": "Device.WiFi.SSID.1",
    "Device.WiFi.AccessPoint.1.AssociatedDeviceNumberOfEntries": "3",
    "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase": "correct horse battery staple",
    "Device.WiFi.AccessPoint.1.Enable": "1",
    "Device.WiFi.SSID.2.Name": "guest_2G",
    "Device.WiFi.SSID.2.SSID": "TEST-NET-Guest",
    "Device.WiFi.SSID.2.Enable": "0",
    "Device.WiFi.SSID.2.Status": "Down",
    "Device.WiFi.SSID.2.LowerLayers": "Device.WiFi.Radio.1",
    "Device.WiFi.AccessPoint.2.SSIDReference": "Device.WiFi.SSID.2",
    "Device.WiFi.AccessPoint.2.AssociatedDeviceNumberOfEntries": "0",
    "Device.WiFi.AccessPoint.2.Enable": "0",
    "Device.DHCPv4.Server.Pool.1.Enable": "1",
    "Device.DHCPv4.Server.Pool.1.MinAddress": "192.168.1.64",
    "Device.DHCPv4.Server.Pool.1.MaxAddress": "192.168.1.253",
    "Device.DHCPv4.Server.Pool.1.SubnetMask": "255.255.255.0",
    "Device.DHCPv4.Server.Pool.1.IPRouters": "192.168.1.254",
    "Device.DHCPv4.Server.Pool.1.DNSServers": "192.168.1.254",
    "Device.DHCPv4.Server.Pool.1.LeaseTime": "86400",
    "Device.X_BT-COM_EventLog.SupportedEventTypes": "Network,WAN,DSL,WiFi,LAN",
    "Device.DHCPv4.Server.Pool.1.StaticAddress.1.Enable": "1",
    "Device.DHCPv4.Server.Pool.1.StaticAddress.1.Chaddr": "02:00:00:00:00:01",
    "Device.DHCPv4.Server.Pool.1.StaticAddress.1.Yiaddr": "192.168.1.10",
    "Device.Time.CurrentLocalTime": "2026-06-01T12:00:00+01:00",
    "Device.Firewall.Chain.1.Creator": "Defaults",
    "Device.Firewall.Chain.1.Enable": "1",
    "Device.Firewall.Chain.2.Creator": "PortMapping",
    "Device.Firewall.Chain.2.Enable": "1",
    # a live NAT-PMP pinhole (lease ends after the hub's clock) and a stale one
    "Device.Firewall.Chain.2.Rule.1.Description": "NAT-PMP 41641 udp",
    "Device.Firewall.Chain.2.Rule.1.DestIP": "192.168.1.10",
    "Device.Firewall.Chain.2.Rule.1.DestPort": "41641",
    "Device.Firewall.Chain.2.Rule.1.Protocol": "17",
    "Device.Firewall.Chain.2.Rule.1.Enable": "1",
    "Device.Firewall.Chain.2.Rule.1.ExpiryDate": "2026-06-01T12:30:00Z",
    "Device.Firewall.Chain.2.Rule.2.Description": "PCP MAP 0123abcd",
    "Device.Firewall.Chain.2.Rule.2.DestIP": "192.168.1.20",
    "Device.Firewall.Chain.2.Rule.2.DestPort": "51413",
    "Device.Firewall.Chain.2.Rule.2.Protocol": "6",
    "Device.Firewall.Chain.2.Rule.2.Enable": "1",
    "Device.Firewall.Chain.2.Rule.2.ExpiryDate": "2026-06-01T09:00:00Z",
    "Device.WiFi.AccessPoint.1.Security.ModeEnabled": "WPA2-Personal",
    "Device.WiFi.AccessPoint.1.WPS.Enable": "0",
    "Device.WiFi.AccessPoint.2.Security.ModeEnabled": "None",  # the guest network is open...
    "Device.WiFi.AccessPoint.2.WPS.Enable": "1",  # ...and has WPS on, but it's switched off
    "Device.WiFi.Radio.1.Enable": "1",
}

EVENT_LOG = [  # (timestamp, severity, type, message), oldest first
    ("2026-01-01T10:00:00Z", "Info", "WAN", "Broadband connected"),
    ("2026-01-01T10:05:00Z", "Warning", "WiFi", "Radar detected, changing channel"),
    ("2026-01-01T10:06:00Z", "Debug", "LAN", "Debug noise"),
    ("2026-01-01T10:10:00Z", "Error", "WAN", "Broadband disconnected"),
]
SEVERITY_ORDER = ["Emergency", "Alert", "Critical", "Error", "Warning", "Notice", "Info", "Debug"]


def _stored(value: str) -> str:
    """The real hub reads booleans back as 1/0."""
    return {"true": "1", "false": "0"}.get(value.lower(), value)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _path_regex(path: str) -> re.Pattern[str]:
    """``Device.WiFi.SSID.*.SSID`` -> regex; a trailing '.' matches everything below."""
    body = re.escape(path).replace(r"\*", r"\d+")
    return re.compile(f"^{body}" if path.endswith(".") else f"^{body}$")


def level_is_open(visible: dict[str, str], everything: dict[str, str]) -> bool:
    return visible is not everything


def _shape(path: str) -> str:
    """A path with its row numbers and wildcards left open: ``Device.Hosts.Host.{i}.Active``."""
    return re.sub(r"(?<=\.)(?:\d+|\*)(?=\.)", "{i}", path)


def tables_of(paths: Iterable[str]) -> set[str]:
    """The tables these paths are rows of, by shape: ``Device.Firewall.Chain.{i}.Rule.``."""
    found: set[str] = set()
    for path in paths:
        shape = _shape(path)
        found.update(shape[: row.start()] for row in re.finditer(r"\{i\}\.", shape))
    return found


class FakeAgent:
    def __init__(
        self, url_host: str | None = None, port: int = 0, data: dict[str, str] | None = None
    ) -> None:
        """Without a broker to connect to, only :meth:`answer` works (see tests/direct.py)."""
        self.data = dict(DATA if data is None else data)
        #: The tables this hub has, with or without rows. A test may add one that starts empty.
        self.tables = tables_of(DATA) | tables_of(self.data)
        self.silent = False
        self.requests: list[tuple[str, str]] = []  # (level, from_id)
        self.commands: list[tuple[str, dict[str, str]]] = []  # Operate calls
        self.async_silent = False  # never send OperationComplete (to test timeouts)
        self._notifications: list[tuple[str, usp.Msg]] = []  # sent after the current answer
        self._level = "admin"
        if url_host is None:
            return
        self._client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=f"agent-{uuid.uuid4()}",
            protocol=MQTTProtocolVersion.MQTTv311,
        )
        self._client.on_message = self._on_message
        self._ready = threading.Event()
        self._client.on_subscribe = lambda *a: self._ready.set()
        self._client.connect(url_host, port)
        self._client.loop_start()
        self._client.subscribe(f"/{SERIAL}/usp/+/request/#", qos=1)
        if not self._ready.wait(10):
            raise RuntimeError("fake agent could not subscribe")

    def stop(self) -> None:
        self._client.disconnect()
        self._client.loop_stop()

    def _visible(self, level: str) -> dict[str, str]:
        if level == "admin":
            return self.data
        return {k: v for k, v in self.data.items() if k.startswith(OPEN_VISIBLE)}

    def _may_be_empty(self, path: str) -> bool:
        """True for a known table, rows of one by wildcard, or a row (and what is below it) that
        isn't there: the real hub answers those with success and nothing. Not for one parameter
        of a row that isn't there, nor for a name no row of the table has."""
        shape = _shape(path)
        if shape in self.tables:
            return True
        inside = [table for table in self.tables if shape.startswith(table + "{i}.")]
        if not inside or not (path.endswith(".") or "*" in path):
            return False
        row = max(inside, key=len) + "{i}."
        names = [known for known in map(_shape, (*DATA, *self.data)) if known.startswith(row)]
        if not names:
            return True  # a table a test added: what its rows hold is not known
        return any(known.startswith(shape) if path.endswith(".") else known == shape for known in names)

    def _on_message(self, client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage) -> None:
        topic = message.topic
        level = topic.split("/")[3]
        reply_to = unquote(topic.split("/reply-to=", 1)[1])
        record, msg = usp.unwrap(message.payload)
        self.requests.append((level, record.from_id))
        if self.silent:
            return
        self._level = level
        resp = self._answer(msg, self._visible(level))
        client.publish(reply_to, usp.wrap(resp, to_id=record.from_id, from_id=agent_id(SERIAL)), qos=1)
        pending, self._notifications = self._notifications, []
        for topic, note in pending:
            client.publish(topic, usp.wrap(note, to_id=record.from_id, from_id=agent_id(SERIAL)), qos=1)

    def answer(self, msg: usp.Msg, level: str = "admin") -> usp.Msg:
        """The answer to one request, with no broker involved."""
        self._level = level
        return self._answer(msg, self._visible(level))

    def _answer(self, msg: usp.Msg, visible: dict[str, str]) -> usp.Msg:
        resp = msg_pb.Msg()
        resp.header.msg_id = msg.header.msg_id
        kind = msg.body.request.WhichOneof("req_type")
        if kind == "get":
            resp.header.msg_type = msg_pb.Header.GET_RESP
            for path in msg.body.request.get.param_paths:
                rp = resp.body.response.get_resp.req_path_results.add(requested_path=path)
                rx = _path_regex(path)
                if not any(rx.match(k) for k in self.data):
                    if not self._may_be_empty(path):
                        rp.err_code, rp.err_msg = INVALID_PATH, "Invalid path"
                    continue
                by_object: dict[str, dict[str, str]] = {}
                for key, value in visible.items():
                    if rx.match(key):
                        obj, _, name = key.rpartition(".")
                        by_object.setdefault(obj + ".", {})[name] = "" if key in HIDDEN else value
                for obj, params in by_object.items():
                    res = rp.resolved_path_results.add(resolved_path=obj)
                    res.result_params.update(params)
        elif kind in ("set", "add", "delete", "operate") and level_is_open(visible, self.data):
            resp.header.msg_type = msg_pb.Header.ERROR
            resp.body.error.err_code = PERMISSION_DENIED
            resp.body.error.err_msg = "Permission denied"
        elif kind == "set":
            resp.header.msg_type = msg_pb.Header.SET_RESP
            self._set(msg, resp)
        elif kind == "add":
            resp.header.msg_type = msg_pb.Header.ADD_RESP
            self._add(msg, resp)
        elif kind == "delete":
            resp.header.msg_type = msg_pb.Header.DELETE_RESP
            self._delete(msg, resp)
        elif kind == "operate":
            resp.header.msg_type = msg_pb.Header.OPERATE_RESP
            self._operate(msg, resp)
        elif kind == "get_instances":
            resp.header.msg_type = msg_pb.Header.GET_INSTANCES_RESP
            gi = msg.body.request.get_instances
            for path in gi.obj_paths:
                irp = resp.body.response.get_instances_resp.req_path_results.add(requested_path=path)
                depth = r"\d+\." if gi.first_level_only else r"(?:[^.]+\.)*?\d+\."
                rx = re.compile(f"^{re.escape(path)}{depth}")
                objs = sorted({m.group(0) for k in visible if (m := rx.match(k))})
                for obj in objs:
                    irp.curr_insts.add(instantiated_obj_path=obj)
        else:
            resp.header.msg_type = msg_pb.Header.ERROR
            resp.body.error.err_code = 7001  # TR-369: message not supported
            resp.body.error.err_msg = f"unsupported request {kind}"
        return resp

    def _set(self, msg: usp.Msg, resp: usp.Msg) -> None:
        for obj in msg.body.request.set.update_objs:
            res = resp.body.response.set_resp.updated_obj_results.add(requested_path=obj.obj_path)
            unknown = [p.param for p in obj.param_settings if obj.obj_path + p.param not in self.data]
            if unknown:
                fail = res.oper_status.oper_failure
                fail.err_code, fail.err_msg = INVALID_PATH, f"Unknown parameter {unknown[0]}"
                continue
            inst = res.oper_status.oper_success.updated_inst_results.add(affected_path=obj.obj_path)
            for p in obj.param_settings:
                self.data[obj.obj_path + p.param] = _stored(p.value)
                inst.updated_params[p.param] = _stored(p.value)

    def _add(self, msg: usp.Msg, resp: usp.Msg) -> None:
        for obj in msg.body.request.add.create_objs:
            res = resp.body.response.add_resp.created_obj_results.add(requested_path=obj.obj_path)
            rx = re.compile(rf"^{re.escape(obj.obj_path)}(\d+)\.")
            rows = {int(m.group(1)) for k in self.data if (m := rx.match(k))}
            if _shape(obj.obj_path) not in self.tables:
                fail = res.oper_status.oper_failure
                fail.err_code, fail.err_msg = INVALID_PATH, "Not a multi-instance object"
                continue
            path = f"{obj.obj_path}{max(rows, default=0) + 1}."
            for p in obj.param_settings:
                self.data[path + p.param] = _stored(p.value)
            res.oper_status.oper_success.instantiated_path = path

    def _operate(self, msg: usp.Msg, resp: usp.Msg) -> None:
        op = msg.body.request.operate
        args = dict(op.input_args)
        self.commands.append((op.command, args))
        res = resp.body.response.operate_resp.operation_results.add(executed_command=op.command)
        if op.command == "Device.IP.Diagnostics.IPPing()":
            res.req_obj_path = "Device.LocalAgent.Request.1"
            self._finish_async(op.command, op.command_key, self._ping(args))
        elif op.command == "Device.Reboot()":
            res.req_output_args.SetInParent()
        elif op.command == "Device.X_BT-COM_EventLog.Fetch()":
            if args.get("Severity", "Debug") not in SEVERITY_ORDER:
                res.cmd_failure.err_code, res.cmd_failure.err_msg = 7004, "Invalid arguments"
                return
            worst = SEVERITY_ORDER.index(args.get("Severity", "Debug"))
            rows = [e for e in EVENT_LOG if SEVERITY_ORDER.index(e[1]) <= worst]
            rows = [e for e in rows if args.get("Type") in ("", None, e[2])]
            if args.get("Order") == "Descending":
                rows.reverse()
            start = int(args.get("Offset", "0"))
            limit = int(args.get("Limit", "20"))
            rows = rows[start:] if limit < 0 else rows[start : start + limit]
            out = res.req_output_args.output_args
            for i, (ts, sev, typ, text) in enumerate(rows, 1):
                out.update(
                    {
                        f"Log.{i}.Timestamp": ts,
                        f"Log.{i}.Severity": sev,
                        f"Log.{i}.Type": typ,
                        f"Log.{i}.Message": text,
                    }
                )
        else:
            res.cmd_failure.err_code = 7022
            res.cmd_failure.err_msg = "Unsupported command"

    @staticmethod
    def _ping(args: dict[str, str]) -> dict[str, str] | tuple[int, str]:
        host = args.get("Host", "")
        if host == "crash.invalid":
            return (7003, "Internal error")
        if host.endswith(".invalid"):
            return {"Status": "Error_CannotResolveHostName", "SuccessCount": "0", "FailureCount": "0"}
        n = int(args.get("NumberOfRepetitions", "1"))
        ok = 0 if host == "192.0.2.1" else n  # TEST-NET-1: nothing answers
        return {
            "Status": "Complete",
            "IPAddressUsed": "",
            "SuccessCount": str(ok),
            "FailureCount": str(n - ok),
            "MinimumResponseTime": "11",
            "MinimumResponseTimeDetailed": "11484",
            "AverageResponseTime": "13",
            "AverageResponseTimeDetailed": "13706",
            "MaximumResponseTime": "15",
            "MaximumResponseTimeDetailed": "15734",
        }

    def _finish_async(self, command: str, key: str, result: dict[str, str] | tuple[int, str]) -> None:
        """Queue OperationComplete for every enabled subscription to ``command``,
        like the real hub: nothing is sent unless a controller subscribed."""
        if self.async_silent:
            return
        topic = f"/{SERIAL}/usp/{self._level}/response"
        # Someone else's command finishing on the shared topic must be ignored.
        stray = usp.build_oper_complete_notify("other", command, "someone-elses-key", {"Status": "Complete"})
        self._notifications.append((topic, stray))
        rx = re.compile(r"^(Device\.LocalAgent\.Subscription\.\d+\.)ReferenceList$")
        for key_path, value in list(self.data.items()):
            m = rx.match(key_path)
            if not m or value != command:
                continue
            row = m.group(1)
            if self.data.get(row + "NotifType") != "OperationComplete" or self.data.get(
                row + "Enable"
            ) not in ("1", "true"):
                continue
            error = result if isinstance(result, tuple) else None
            outputs = result if isinstance(result, dict) else None
            note = usp.build_oper_complete_notify(
                self.data.get(row + "ID", ""), command, key, outputs, error=error, send_resp=True
            )
            self._notifications.append((topic, note))

    def _delete(self, msg: usp.Msg, resp: usp.Msg) -> None:
        for path in msg.body.request.delete.obj_paths:
            res = resp.body.response.delete_resp.deleted_obj_results.add(requested_path=path)
            gone = [k for k in self.data if k.startswith(path)]
            if not gone:
                fail = res.oper_status.oper_failure
                fail.err_code, fail.err_msg = INVALID_PATH, "Object does not exist"
                continue
            for k in gone:
                del self.data[k]
            res.oper_status.oper_success.affected_paths.append(path)


class FakeBroker:
    """amqtt broker on its own event loop thread (TCP and WebSocket listeners)."""

    def __init__(self) -> None:
        self.tcp_port = free_port()
        self.ws_port = free_port()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._broker: Broker | None = None

    def start(self) -> None:
        self._thread.start()
        config = {
            "listeners": {
                "default": {"type": "tcp", "bind": f"127.0.0.1:{self.tcp_port}"},
                "ws": {"type": "ws", "bind": f"127.0.0.1:{self.ws_port}"},
            },
            "plugins": {"amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True}},
        }

        async def _start() -> Broker:
            broker = Broker(config)
            await broker.start()
            return broker

        self._broker = asyncio.run_coroutine_threadsafe(_start(), self._loop).result(15)

    def stop(self) -> None:
        if self._broker is not None:
            asyncio.run_coroutine_threadsafe(self._broker.shutdown(), self._loop).result(15)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)


@contextmanager
def running_hub() -> Iterator[tuple[FakeBroker, FakeAgent]]:
    broker = FakeBroker()
    broker.start()
    agent = FakeAgent("127.0.0.1", broker.tcp_port)
    try:
        yield broker, agent
    finally:
        agent.stop()
        broker.stop()
