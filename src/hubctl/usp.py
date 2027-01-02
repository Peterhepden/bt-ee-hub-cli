"""Encoding and decoding of USP (TR-369) records and messages.

Only the pieces the Smart Hub's own GUI uses are implemented: unencrypted
records without session context; the Get, GetInstances, Set, Add, Delete
and Operate messages; and the Notify messages that report the result of an
asynchronous Operate (OperationComplete).
Everything here is pure (no I/O), so it is easy to unit-test.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from google.protobuf.message import DecodeError

from hubctl._proto import usp_msg_1_0_pb2 as msg_pb
from hubctl._proto import usp_record_1_0_pb2 as record_pb
from hubctl.errors import UnclearAnswer, UspError

USP_VERSION = "1.0"

Msg = msg_pb.Msg


@dataclass(frozen=True)
class ObjectResult:
    """Parameters of one data-model object, e.g. ``Device.Hosts.Host.3.``."""

    path: str
    params: dict[str, str] = field(default_factory=dict)

    def full(self) -> dict[str, str]:
        """Parameters keyed by their full path."""
        return {self.path + name: value for name, value in self.params.items()}


@dataclass(frozen=True)
class Instance:
    """One object instance returned by GetInstances."""

    path: str
    unique_keys: dict[str, str] = field(default_factory=dict)


def new_msg_id() -> str:
    return str(uuid.uuid4())


def build_get(paths: Iterable[str], msg_id: str | None = None) -> Msg:
    msg = msg_pb.Msg()
    msg.header.msg_id = msg_id or new_msg_id()
    msg.header.msg_type = msg_pb.Header.GET
    msg.body.request.get.param_paths.extend(paths)
    return msg


def build_get_instances(
    paths: Iterable[str], first_level_only: bool = False, msg_id: str | None = None
) -> Msg:
    msg = msg_pb.Msg()
    msg.header.msg_id = msg_id or new_msg_id()
    msg.header.msg_type = msg_pb.Header.GET_INSTANCES
    msg.body.request.get_instances.obj_paths.extend(paths)
    msg.body.request.get_instances.first_level_only = first_level_only
    return msg


def _new(msg_type: int, msg_id: str | None) -> Msg:
    msg = msg_pb.Msg()
    msg.header.msg_id = msg_id or new_msg_id()
    msg.header.msg_type = msg_type  # type: ignore[assignment]
    return msg


def build_set(
    updates: Mapping[str, Mapping[str, str]], *, allow_partial: bool = False, msg_id: str | None = None
) -> Msg:
    """``{"Device.NAT.PortMapping.5.": {"Enable": "false"}}`` -> a Set request.

    Every parameter is marked ``required``, so the agent rejects the whole
    object if any one value is refused.
    """
    msg = _new(msg_pb.Header.SET, msg_id)
    req = msg.body.request.set
    req.allow_partial = allow_partial
    for obj_path, params in updates.items():
        obj = req.update_objs.add(obj_path=obj_path)
        for name, value in params.items():
            obj.param_settings.add(param=name, value=value, required=True)
    return msg


def build_add(
    obj_path: str, params: Mapping[str, str], *, allow_partial: bool = False, msg_id: str | None = None
) -> Msg:
    """Create one row in a multi-instance table such as ``Device.NAT.PortMapping.``."""
    msg = _new(msg_pb.Header.ADD, msg_id)
    req = msg.body.request.add
    req.allow_partial = allow_partial
    obj = req.create_objs.add(obj_path=obj_path)
    for name, value in params.items():
        obj.param_settings.add(param=name, value=value, required=True)
    return msg


def build_delete(obj_paths: Iterable[str], *, allow_partial: bool = False, msg_id: str | None = None) -> Msg:
    msg = _new(msg_pb.Header.DELETE, msg_id)
    req = msg.body.request.delete
    req.allow_partial = allow_partial
    req.obj_paths.extend(obj_paths)
    return msg


def build_operate(
    command: str,
    args: Mapping[str, str] | None = None,
    *,
    command_key: str | None = None,
    msg_id: str | None = None,
) -> Msg:
    """Run a data-model command such as ``Device.X_BT-COM_EventLog.Fetch()``."""
    msg = _new(msg_pb.Header.OPERATE, msg_id)
    req = msg.body.request.operate
    req.command = command
    req.command_key = command_key or new_msg_id()
    req.send_resp = True
    req.input_args.update(dict(args or {}))
    return msg


def wrap(msg: Msg, *, to_id: str, from_id: str) -> bytes:
    """Serialise a message into a USP record ready to publish."""
    record = record_pb.Record(version=USP_VERSION, to_id=to_id, from_id=from_id)
    record.no_session_context.payload = msg.SerializeToString()
    return record.SerializeToString()


def unwrap(data: bytes | bytearray) -> tuple[record_pb.Record, Msg]:
    """Parse a USP record and the message inside it. Anything malformed raises UspError."""
    record = record_pb.Record()
    try:
        record.ParseFromString(bytes(data))
    except DecodeError as exc:
        raise UspError(7000, f"not a USP record ({exc})") from exc
    if record.WhichOneof("record_type") != "no_session_context":
        raise UspError(7000, "unsupported record type (only no-session-context records are handled)")
    msg = msg_pb.Msg()
    try:
        msg.ParseFromString(record.no_session_context.payload)
    except DecodeError as exc:
        raise UspError(7000, f"not a USP message ({exc})") from exc
    return record, msg


def type_name(msg: Msg) -> str:
    """``GET``, ``GET_RESP`` ... for log and error messages."""
    try:
        return msg_pb.Header.MsgType.Name(msg.header.msg_type)
    except ValueError:  # a number this version doesn't know
        return f"type {msg.header.msg_type}"


def raise_for_error(msg: Msg) -> None:
    if msg.body.WhichOneof("msg_body") == "error":
        err = msg.body.error
        for detail in err.param_errs:  # the reason for one parameter says more than the top line
            raise UspError(detail.err_code or err.err_code, detail.err_msg or err.err_msg, detail.param_path)
        raise UspError(err.err_code, err.err_msg)


def _answer(msg: Msg, kind: str) -> Any:
    """The ``kind`` part of an answer (``get_resp``, ``set_resp``...). An answer of another
    kind, or an empty one, is an error: read as "nothing to report" it would pass for a
    change that worked."""
    raise_for_error(msg)
    body = msg.body
    if body.WhichOneof("msg_body") != "response" or body.response.WhichOneof("resp_type") != kind:
        wanted = kind.removesuffix("_resp").replace("_", " ")
        raise UnclearAnswer(
            7000, f"the hub's answer ({type_name(msg)}) is not an answer to a {wanted} request"
        )
    return getattr(body.response, kind)


def _group_by_object(flat: dict[str, str]) -> list[ObjectResult]:
    """Group ``{"Device.X.1.Name": "a"}`` style parameters by their object path."""
    grouped: dict[str, dict[str, str]] = {}
    for full_path, value in flat.items():
        obj, _, name = full_path.rpartition(".")
        grouped.setdefault(obj + ".", {})[name] = value
    return [ObjectResult(path, params) for path, params in grouped.items()]


def parse_get_resp(msg: Msg) -> list[ObjectResult]:
    """Return one result per object, whatever way the agent split them.

    Agents may answer a partial path either with one resolved path per object
    or with one resolved path and relative names such as ``1.HostName``. Both
    are normalised by flattening to full paths and grouping again.
    """
    flat: dict[str, str] = {}
    for req in _answer(msg, "get_resp").req_path_results:
        if req.err_code:
            raise UspError(req.err_code, req.err_msg, req.requested_path)
        for res in req.resolved_path_results:
            for name, value in res.result_params.items():
                flat[res.resolved_path + name] = value
    return _group_by_object(flat)


def parse_get_instances_resp(msg: Msg) -> list[Instance]:
    out: list[Instance] = []
    for req in _answer(msg, "get_instances_resp").req_path_results:
        if req.err_code:
            raise UspError(req.err_code, req.err_msg, req.requested_path)
        for inst in req.curr_insts:
            out.append(Instance(inst.instantiated_obj_path, dict(inst.unique_keys)))
    return out


def _param_error(path: str, errs: Iterable[object]) -> None:
    for e in errs:
        param, code, text = e.param, e.err_code, e.err_msg  # type: ignore[attr-defined]
        raise UspError(code, text, path + param)


def parse_set_resp(msg: Msg) -> dict[str, dict[str, str]]:
    """Return ``{affected object path: {param: new value}}``; raise on any failure."""
    updated: dict[str, dict[str, str]] = {}
    for res in _answer(msg, "set_resp").updated_obj_results:
        status = res.oper_status
        if status.WhichOneof("oper_status") == "oper_failure":
            fail = status.oper_failure
            for failed in fail.updated_inst_failures:
                _param_error(failed.affected_path, failed.param_errs)
            raise UspError(fail.err_code, fail.err_msg, res.requested_path)
        for inst in status.oper_success.updated_inst_results:
            _param_error(inst.affected_path, inst.param_errs)
            updated[inst.affected_path] = dict(inst.updated_params)
    return updated


def parse_add_resp(msg: Msg) -> list[str]:
    """Return the paths of the created rows, e.g. ``["Device.NAT.PortMapping.36."]``."""
    created: list[str] = []
    for res in _answer(msg, "add_resp").created_obj_results:
        status = res.oper_status
        if status.WhichOneof("oper_status") == "oper_failure":
            raise UspError(status.oper_failure.err_code, status.oper_failure.err_msg, res.requested_path)
        ok = status.oper_success
        _param_error(ok.instantiated_path, ok.param_errs)
        if not ok.instantiated_path:
            raise UnclearAnswer(7000, "the hub's answer doesn't name the row it made", res.requested_path)
        created.append(ok.instantiated_path)
    return created


def parse_delete_resp(msg: Msg) -> list[str]:
    """Return the deleted object paths; raise if any requested path was not deleted."""
    deleted: list[str] = []
    for res in _answer(msg, "delete_resp").deleted_obj_results:
        status = res.oper_status
        if status.WhichOneof("oper_status") == "oper_failure":
            raise UspError(status.oper_failure.err_code, status.oper_failure.err_msg, res.requested_path)
        ok = status.oper_success
        for un in ok.unaffected_path_errs:
            raise UspError(un.err_code, un.err_msg, un.unaffected_path)
        deleted.extend(ok.affected_paths)
    return deleted


def parse_operate_resp(msg: Msg) -> dict[str, str]:
    """Output arguments of a synchronous command (empty for commands with none)."""
    out: dict[str, str] = {}
    for res in _answer(msg, "operate_resp").operation_results:
        kind = res.WhichOneof("operation_resp")
        if kind == "cmd_failure":
            raise UspError(res.cmd_failure.err_code, res.cmd_failure.err_msg, res.executed_command)
        if kind == "req_output_args":
            out.update(res.req_output_args.output_args)
    return out


@dataclass(frozen=True)
class OperateStarted:
    """The answer to an Operate: either the outputs (a synchronous command) or,
    for an asynchronous one, the ``Device.LocalAgent.Request.{i}`` row that
    tracks it until an OperationComplete notification arrives."""

    outputs: dict[str, str] | None = None
    request_path: str | None = None


def parse_operate_start(msg: Msg) -> OperateStarted:
    for res in _answer(msg, "operate_resp").operation_results:
        kind = res.WhichOneof("operation_resp")
        if kind == "cmd_failure":
            raise UspError(res.cmd_failure.err_code, res.cmd_failure.err_msg, res.executed_command)
        if kind == "req_obj_path":
            return OperateStarted(request_path=res.req_obj_path)
        if kind == "req_output_args":
            return OperateStarted(outputs=dict(res.req_output_args.output_args))
    return OperateStarted(outputs={})


@dataclass(frozen=True)
class OperationComplete:
    """An OperationComplete notification: the end of an asynchronous command."""

    subscription_id: str
    command_key: str
    command: str
    outputs: dict[str, str] = field(default_factory=dict)
    err_code: int = 0
    err_msg: str = ""

    def raise_for_error(self) -> None:
        if self.err_code:
            raise UspError(self.err_code, self.err_msg, self.command)


def is_notify(msg: Msg) -> bool:
    if msg.body.WhichOneof("msg_body") != "request":
        return False
    kind: str | None = msg.body.request.WhichOneof("req_type")
    return kind == "notify"


def parse_operation_complete(msg: Msg) -> OperationComplete | None:
    """The OperationComplete inside a Notify, or None for other notification types."""
    notify = msg.body.request.notify
    if notify.WhichOneof("notification") != "oper_complete":
        return None
    oc = notify.oper_complete
    command = oc.obj_path + oc.command_name
    if oc.WhichOneof("operation_resp") == "cmd_failure":
        return OperationComplete(
            notify.subscription_id,
            oc.command_key,
            command,
            {},
            oc.cmd_failure.err_code,
            oc.cmd_failure.err_msg,
        )
    return OperationComplete(
        notify.subscription_id, oc.command_key, command, dict(oc.req_output_args.output_args)
    )


def build_notify_resp(subscription_id: str, msg_id: str) -> Msg:
    """Acknowledge a Notify that asked for a response (``send_resp``)."""
    msg = _new(msg_pb.Header.NOTIFY_RESP, msg_id)
    msg.body.response.notify_resp.subscription_id = subscription_id
    return msg


def build_oper_complete_notify(
    subscription_id: str,
    command: str,
    command_key: str,
    outputs: Mapping[str, str] | None = None,
    *,
    error: tuple[int, str] | None = None,
    send_resp: bool = False,
) -> Msg:
    """An OperationComplete notification as an agent sends it (used by the test hub)."""
    msg = _new(msg_pb.Header.NOTIFY, None)
    notify = msg.body.request.notify
    notify.subscription_id = subscription_id
    notify.send_resp = send_resp
    obj_path, _, name = command.rpartition(".")
    oc = notify.oper_complete
    oc.obj_path, oc.command_name, oc.command_key = obj_path + ".", name, command_key
    if error:
        oc.cmd_failure.err_code, oc.cmd_failure.err_msg = error
    else:
        oc.req_output_args.output_args.update(dict(outputs or {}))
    return msg
