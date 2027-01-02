"""USP over MQTT: the message transfer protocol the Smart Hub's web GUI uses.

The hub runs an MQTT 3.1.1 broker behind ``wss://<hub>/ws``. A controller
publishes a USP record to::

    /{serial}/usp/{level}/request/reply-to=<reply topic, '/' escaped as %2F>

and the hub's agent publishes its answer to that reply topic. ``level`` is
``open`` (no password: read-only, and only part of the model) or ``admin``
(needs the hub's admin password). Notifications (e.g. the result of an asynchronous command such as
a ping) arrive on ``/{serial}/usp/{level}/response``, shared by every client
at that level. See docs/protocol.md for the full write-up.
"""

from __future__ import annotations

import logging
import ssl
import threading
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion, MQTTProtocolVersion

from hubctl import usp
from hubctl.errors import (
    AuthenticationFailed,
    CertificateMismatch,
    ConnectionFailed,
    ConnectionLost,
    RequestTimeout,
    UnclearAnswer,
    UspError,
)

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0  # the hub's own GUI waits 30 s for a USP answer
OPEN_USERNAME = OPEN_PASSWORD = "default"  # public credentials baked into the hub GUI
ADMIN_USERNAME = "admin"
SUBSCRIPTION_PREFIX = "hubctl-"  # ID of the temporary subscriptions run_command() adds
_SUBSCRIPTIONS = "Device.LocalAgent.Subscription."
_CLEANUP_TIMEOUT = 5.0  # seconds to look for a temporary subscription whose Add never answered
_SLICE = 0.2  # seconds: the longest a wait goes without looking at Ctrl+C (see _wait)
# MQTT v5 reason codes paho reports for a v3 CONNACK 4 / 5 (bad credentials / not authorised).
_AUTH_REASON_CODES = {134, 135}


class AccessLevel(StrEnum):
    OPEN = "open"
    ADMIN = "admin"

    @property
    def controller_id(self) -> str:
        return f"usp-gui-{self.value}"


@dataclass(frozen=True)
class Topics:
    request: str
    reply: str

    @property
    def publish(self) -> str:
        return f"{self.request}/reply-to={self.reply.replace('/', '%2F')}"

    @property
    def notify(self) -> str:
        """Where the hub publishes notifications for every client at this level."""
        return self.request.removesuffix("/request") + "/response"


def build_topics(serial: str, level: AccessLevel, device_id: str) -> Topics:
    return Topics(
        request=f"/{serial}/usp/{level.value}/request",
        reply=f"/{serial}/usp/{level.value}/reply-to/{device_id}",
    )


def agent_id(serial: str) -> str:
    return f"os::012345-{serial}"


@dataclass(frozen=True)
class Endpoint:
    """Where the broker listens. ``wss://192.168.1.254/ws`` for a real hub."""

    scheme: str
    host: str
    port: int
    path: str

    @classmethod
    def parse(cls, url: str) -> Endpoint:
        parts = urlsplit(url)
        defaults = {"wss": 443, "ws": 80, "mqtts": 8883, "mqtt": 1883}
        if parts.scheme not in defaults or not parts.hostname:
            raise ValueError(f"unsupported broker URL: {url!r}")
        return cls(parts.scheme, parts.hostname, parts.port or defaults[parts.scheme], parts.path or "/")

    @property
    def websockets(self) -> bool:
        return self.scheme in ("ws", "wss")

    @property
    def tls(self) -> bool:
        return self.scheme in ("wss", "mqtts")


def _wait(event: threading.Event, seconds: float) -> bool:
    """``event.wait(seconds)`` in short slices. On Windows one long wait can't be interrupted:
    Ctrl+C would do nothing until the answer came or the whole timeout had passed."""
    deadline = time.monotonic() + seconds
    while not event.wait(min(_SLICE, max(0.0, deadline - time.monotonic()))):
        if time.monotonic() >= deadline:
            return False
    return True


class _Pending:
    __slots__ = ("done", "error", "msg")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.msg: usp.Msg | None = None
        self.error: Exception | None = None


class _PendingCommand:
    __slots__ = ("done", "error", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: usp.OperationComplete | None = None
        self.error: Exception | None = None


class UspClient:
    """A minimal USP controller talking to one hub over MQTT.

    Use as a context manager::

        with UspClient("wss://192.168.1.254/ws", serial, ssl_context=ctx) as c:
            info = c.get("Device.DeviceInfo.")
    """

    def __init__(
        self,
        url: str,
        serial: str,
        *,
        level: AccessLevel = AccessLevel.OPEN,
        password: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        if level is AccessLevel.ADMIN and not password:
            raise ValueError("the admin level needs a password")
        self.endpoint = Endpoint.parse(url)
        self.serial = serial
        self.level = level
        self.timeout = timeout
        self.device_id = str(uuid.uuid4())
        self.topics = build_topics(serial, level, self.device_id)
        self._password = password if level is AccessLevel.ADMIN else OPEN_PASSWORD
        self._username = ADMIN_USERNAME if level is AccessLevel.ADMIN else OPEN_USERNAME
        self._ssl_context = ssl_context
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}
        self._commands: dict[str, _PendingCommand] = {}  # by command_key
        self._connected = threading.Event()
        self._connect_error: Exception | None = None
        self._suback_waiters: dict[int, threading.Event] = {}
        self._acked_mids: set[int] = set()
        self._refused_mids: set[int] = set()
        self._notify_subscribed = False
        self._lost: Exception | None = None  # why the connection went, once it has
        self._client: mqtt.Client | None = None

    # -- lifecycle ---------------------------------------------------------

    def connect(self) -> None:
        # Nothing of an earlier connection may count for this one: a login the hub now
        # refuses would pass for a success, and an old error would be raised again.
        self.close()
        self._connected.clear()
        self._connect_error = self._lost = None
        self._notify_subscribed = False
        with self._lock:
            self._suback_waiters.clear()
            self._acked_mids.clear()
            self._refused_mids.clear()
        ep = self.endpoint
        client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=f"gui-{uuid.uuid4()}",
            transport="websockets" if ep.websockets else "tcp",
            protocol=MQTTProtocolVersion.MQTTv311,
            # Never retry on our own: repeated bad admin logins can lock the hub's GUI.
            reconnect_on_failure=False,
        )
        if ep.websockets:
            client.ws_set_options(path=ep.path)
        if ep.tls:
            client.tls_set_context(self._ssl_context or ssl.create_default_context())
        client.username_pw_set(self._username, self._password)
        client.connect_timeout = min(self.timeout, 10.0)
        client.on_connect = self._on_connect
        client.on_subscribe = self._on_subscribe
        client.on_message = self._on_message
        client.on_disconnect = self._on_disconnect
        self._client = client

        try:
            client.connect(ep.host, ep.port, keepalive=30)
        except ssl.SSLCertVerificationError as exc:
            self._client = None
            raise CertificateMismatch(f"{ep.host}: {exc.verify_message}") from exc
        except (OSError, mqtt.WebsocketConnectionError) as exc:
            self._client = None
            raise ConnectionFailed(f"cannot reach {ep.host}:{ep.port}: {exc}") from exc

        client.loop_start()
        try:
            if not _wait(self._connected, self.timeout):
                raise ConnectionFailed(f"no answer from the MQTT broker on {ep.host}")
            if self._connect_error:
                raise self._connect_error
            self._subscribe(client, self.topics.reply)
        except BaseException:
            self.close()
            raise

    def _subscribe(self, client: mqtt.Client, topic: str) -> None:
        try:
            result, mid = client.subscribe(topic, qos=1)
        except ValueError as exc:
            raise ConnectionFailed(f"can't subscribe to {topic!r}: {exc}") from exc
        if result == mqtt.MQTT_ERR_NO_CONN:
            # The connection went between the login and this request. That is the case below a
            # moment earlier, so it gets the same words.
            gone = self._lost or "the connection closed"
            raise ConnectionFailed(f"{gone} before the subscription was confirmed")
        if result != mqtt.MQTT_ERR_SUCCESS or mid is None:
            raise ConnectionFailed(f"subscribe failed ({mqtt.error_string(result)})")
        if not _wait(self._expect_suback(mid), self.timeout):
            raise ConnectionFailed("the broker did not confirm the subscription")
        with self._lock:
            confirmed, refused = mid in self._acked_mids, mid in self._refused_mids
        if not confirmed:  # woken because the connection went, not by the broker's answer
            # Nothing has been asked of the hub yet, so this is not a ConnectionLost.
            gone = self._lost or "the connection closed"
            raise ConnectionFailed(f"{gone} before the subscription was confirmed")
        if refused:
            which = "answer" if topic == self.topics.reply else "notification"
            raise ConnectionFailed(f"the hub refused the {self.level.value} level its {which} topic")

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            # In this order. disconnect() wakes paho's network thread and ends it. loop_stop()
            # first would wait for a thread that only stops once nothing is left to send, which
            # takes about a minute when the hub has stopped answering.
            client.disconnect()
            client.loop_stop()
        self._fail_pending(ConnectionFailed("connection closed"))

    @property
    def connected(self) -> bool:
        """True from a successful :meth:`connect` until :meth:`close` or a lost connection."""
        return self._client is not None and self._connected.is_set() and self._lost is None

    def __enter__(self) -> UspClient:
        # `open_hub` hands over a client that is connected already. Connecting again would
        # log in a second time, and at the admin level send the password a second time.
        if not self.connected:
            self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # -- requests ----------------------------------------------------------

    def request(self, msg: usp.Msg, *, timeout: float | None = None) -> usp.Msg:
        """Send one USP message and wait for the answer with the same msg_id."""
        client = self._client
        if client is None:
            raise ConnectionFailed("not connected")
        limit = self.timeout if timeout is None else timeout
        msg_id = msg.header.msg_id
        pending = _Pending()
        with self._lock:
            self._pending[msg_id] = pending
        try:
            payload = usp.wrap(msg, to_id=agent_id(self.serial), from_id=self.level.controller_id)
            try:
                info = client.publish(self.topics.publish, payload, qos=1)
            except ValueError as exc:  # a serial number with an MQTT wildcard in it
                raise ConnectionFailed(f"can't publish to {self.topics.request!r}: {exc}") from exc
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                raise ConnectionFailed(f"publish failed ({mqtt.error_string(info.rc)})")
            if not _wait(pending.done, limit):
                raise RequestTimeout(f"no answer to {usp.type_name(msg)} within {limit:.0f} s")
            if pending.error:
                raise pending.error
            assert pending.msg is not None
            return pending.msg
        finally:
            with self._lock:
                self._pending.pop(msg_id, None)

    def get(self, *paths: str) -> list[usp.ObjectResult]:
        return usp.parse_get_resp(self.request(usp.build_get(paths)))

    def get_instances(self, *paths: str, first_level_only: bool = False) -> list[usp.Instance]:
        return usp.parse_get_instances_resp(self.request(usp.build_get_instances(paths, first_level_only)))

    def set(self, updates: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        """Change parameters, e.g. ``set({"Device.UPnP.Device.": {"Enable": "false"}})``."""
        return usp.parse_set_resp(self.request(usp.build_set(updates)))

    def add(self, table: str, params: dict[str, str]) -> str:
        """Create a row in ``table`` and return its path."""
        created = usp.parse_add_resp(self.request(usp.build_add(table, params)))
        if len(created) != 1:
            raise UnclearAnswer(7000, f"expected one created object, got {len(created)}", table)
        return created[0]

    def operate(self, command: str, args: dict[str, str] | None = None) -> dict[str, str]:
        """Run a command, e.g. ``operate("Device.X_BT-COM_EventLog.Fetch()", {...})``."""
        return usp.parse_operate_resp(self.request(usp.build_operate(command, args)))

    def delete(self, *obj_paths: str) -> list[str]:
        return usp.parse_delete_resp(self.request(usp.build_delete(obj_paths)))

    def run_command(
        self, command: str, args: dict[str, str] | None = None, *, wait: float = 120.0
    ) -> dict[str, str]:
        """Run a command that may be asynchronous (e.g. ``Device.IP.Diagnostics.IPPing()``)
        and return its output arguments once it has finished.

        Like the hub's own GUI, this adds a temporary, non-persistent
        ``Device.LocalAgent.Subscription`` for the command's OperationComplete
        notification, and deletes it again afterwards. If the connection has gone
        by then it can't, and the hub drops the row at its next restart.
        """
        client = self._client
        if client is None:
            raise ConnectionFailed("not connected")
        if not self._notify_subscribed:
            self._subscribe(client, self.topics.notify)
            self._notify_subscribed = True
        key = uuid.uuid4().hex
        subscription_id = f"{SUBSCRIPTION_PREFIX}{key[:16]}"
        pending = _PendingCommand()
        with self._lock:
            self._commands[key] = pending
        subscription = None
        refused = False  # the hub said no to the row, so there is nothing to remove
        try:
            try:
                subscription = self.add(
                    _SUBSCRIPTIONS,
                    {
                        "ID": subscription_id,
                        "Enable": "true",
                        "NotifType": "OperationComplete",
                        "ReferenceList": command,
                        "Persistent": "false",
                    },
                )
            except UspError:
                refused = True
                raise
            started = usp.parse_operate_start(self.request(usp.build_operate(command, args, command_key=key)))
            if started.outputs is not None:
                return started.outputs
            if not _wait(pending.done, wait):
                raise RequestTimeout(f"{command} did not finish within {wait:.0f} s")
            if pending.error:
                raise pending.error
            assert pending.result is not None
            pending.result.raise_for_error()
            return pending.result.outputs
        finally:
            with self._lock:
                self._commands.pop(key, None)
            if self._client is not None and not refused:
                self._remove_subscription(subscription, subscription_id)

    def _remove_subscription(self, path: str | None, subscription_id: str) -> None:
        """Take the temporary row off the hub again. Without a path the answer to its Add
        never came (too slow, or Ctrl+C), and the row may be there all the same: it is
        looked for by its ID, briefly, since the hub may not be answering at all."""
        try:
            if path is None:
                look = usp.build_get([f"{_SUBSCRIPTIONS}*.ID"])
                limit = min(self.timeout, _CLEANUP_TIMEOUT)
                rows = usp.parse_get_resp(self.request(look, timeout=limit))
                path = next((row.path for row in rows if row.params.get("ID") == subscription_id), None)
            if path is not None:
                self.delete(path)
        except (UspError, ConnectionFailed, RequestTimeout) as exc:
            log.warning(
                "a temporary subscription (ID %s) may be left on the hub until it restarts: %s",
                subscription_id,
                exc,
            )

    # -- paho callbacks (network thread) -------------------------------------

    def _on_connect(
        self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any
    ) -> None:
        if reason_code.is_failure:
            if reason_code.value in _AUTH_REASON_CODES:
                self._connect_error = AuthenticationFailed(
                    f"the hub refused the {self.level.value} login ({reason_code})"
                )
            else:
                self._connect_error = ConnectionFailed(f"the hub refused the connection ({reason_code})")
        self._connected.set()

    def _expect_suback(self, mid: int) -> threading.Event:
        """An event set when this SUBACK arrives. It may already have arrived:
        the network thread can deliver it before ``subscribe()`` has even
        returned the mid."""
        event = threading.Event()
        with self._lock:
            if mid in self._acked_mids or self._lost is not None:
                event.set()
            else:
                self._suback_waiters[mid] = event
        return event

    def _on_subscribe(
        self, client: mqtt.Client, userdata: Any, mid: int, reason_codes: Any, properties: Any
    ) -> None:
        with self._lock:
            self._acked_mids.add(mid)
            if any(getattr(code, "is_failure", False) for code in reason_codes or []):
                self._refused_mids.add(mid)
            event = self._suback_waiters.pop(mid, None)
        if event is not None:
            event.set()

    def _on_message(self, client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage) -> None:
        # This runs on paho's network thread: an exception here would kill it
        # and every later request would time out, so nothing may escape.
        try:
            self._handle(client, message)
        except Exception:
            # Without message.topic: reading it fails when the topic isn't valid text.
            log.warning("ignoring a message that could not be handled", exc_info=True)

    def _handle(self, client: mqtt.Client, message: mqtt.MQTTMessage) -> None:
        try:
            _, msg = usp.unwrap(message.payload)
        except (UspError, ValueError) as exc:
            log.debug("ignoring unparseable message on %s: %s", message.topic, exc)
            return
        if usp.is_notify(msg):
            self._on_notify(client, msg)
            return
        if message.topic != self.topics.reply:
            log.debug("ignoring an answer on %s: ours come on our own reply topic", message.topic)
            return
        with self._lock:
            pending = self._pending.get(msg.header.msg_id)
        if pending is None:
            log.debug("ignoring unsolicited %s on %s", msg.header.msg_type, message.topic)
            return
        pending.msg = msg
        pending.done.set()

    def _on_notify(self, client: mqtt.Client, msg: usp.Msg) -> None:
        notify = msg.body.request.notify
        # The response topic is shared with every other client at this level
        # (the hub's own web page too): only acknowledge our own subscriptions.
        if notify.send_resp and notify.subscription_id.startswith(SUBSCRIPTION_PREFIX):
            resp = usp.build_notify_resp(notify.subscription_id, msg.header.msg_id)
            payload = usp.wrap(resp, to_id=agent_id(self.serial), from_id=self.level.controller_id)
            client.publish(self.topics.publish, payload, qos=1)
        done = usp.parse_operation_complete(msg)
        if done is None:
            return
        # The response topic is shared by every client at this level, so only
        # results for commands this client started (matched by command_key) count.
        with self._lock:
            pending = self._commands.get(done.command_key)
        if pending is None:
            log.debug("ignoring OperationComplete for %s (not ours)", done.command)
            return
        pending.result = done
        pending.done.set()

    def _on_disconnect(
        self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any
    ) -> None:
        if not self._connected.is_set():
            self._connect_error = ConnectionFailed(f"disconnected before the login finished ({reason_code})")
            self._connected.set()
        self._lost = ConnectionLost(f"the hub closed the connection ({reason_code})")
        self._fail_pending(self._lost)

    def _fail_pending(self, error: Exception) -> None:
        with self._lock:
            waiting: list[_Pending | _PendingCommand] = [*self._pending.values(), *self._commands.values()]
            subscribing = list(self._suback_waiters.values())
        for pending in waiting:
            if not pending.done.is_set():
                pending.error = error
                pending.done.set()
        for event in subscribing:  # _subscribe() sees that no confirmation came with it
            event.set()
