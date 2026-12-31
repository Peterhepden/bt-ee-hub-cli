from __future__ import annotations

import pytest

from hubctl import usp
from hubctl._proto import usp_msg_1_0_pb2 as msg_pb
from hubctl.errors import UspError


def _roundtrip(msg: usp.Msg) -> usp.Msg:
    _, back = usp.unwrap(usp.wrap(msg, to_id="agent", from_id="controller"))
    return back


def test_build_set_marks_every_param_required() -> None:
    msg = _roundtrip(usp.build_set({"Device.UPnP.Device.": {"Enable": "false"}}, msg_id="m1"))
    assert msg.header.msg_type == msg_pb.Header.SET
    [obj] = msg.body.request.set.update_objs
    assert obj.obj_path == "Device.UPnP.Device."
    assert [(p.param, p.value, p.required) for p in obj.param_settings] == [("Enable", "false", True)]
    assert msg.body.request.set.allow_partial is False


def test_build_add_and_delete() -> None:
    add = _roundtrip(usp.build_add("Device.NAT.PortMapping.", {"ExternalPort": "80"}))
    assert add.body.request.add.create_objs[0].obj_path == "Device.NAT.PortMapping."
    delete = _roundtrip(usp.build_delete(["Device.NAT.PortMapping.4."]))
    assert list(delete.body.request.delete.obj_paths) == ["Device.NAT.PortMapping.4."]


def _resp(kind: str) -> usp.Msg:
    msg = msg_pb.Msg()
    msg.header.msg_id = "m1"
    getattr(msg.body.response, kind).SetInParent()
    return msg


def test_parse_set_resp_success_and_failures() -> None:
    ok = _resp("set_resp")
    res = ok.body.response.set_resp.updated_obj_results.add(requested_path="Device.X.")
    inst = res.oper_status.oper_success.updated_inst_results.add(affected_path="Device.X.")
    inst.updated_params["Enable"] = "0"
    assert usp.parse_set_resp(ok) == {"Device.X.": {"Enable": "0"}}

    bad = _resp("set_resp")
    res = bad.body.response.set_resp.updated_obj_results.add(requested_path="Device.X.")
    fail = res.oper_status.oper_failure
    fail.err_code, fail.err_msg = 7002, "Invalid"
    fail.updated_inst_failures.add(affected_path="Device.X.").param_errs.add(
        param="Enable", err_code=7012, err_msg="Invalid value"
    )
    with pytest.raises(UspError) as exc:
        usp.parse_set_resp(bad)
    assert exc.value.code == 7012
    assert exc.value.path == "Device.X.Enable"


def test_parse_add_resp() -> None:
    ok = _resp("add_resp")
    res = ok.body.response.add_resp.created_obj_results.add(requested_path="Device.T.")
    res.oper_status.oper_success.instantiated_path = "Device.T.7."
    assert usp.parse_add_resp(ok) == ["Device.T.7."]

    bad = _resp("add_resp")
    res = bad.body.response.add_resp.created_obj_results.add(requested_path="Device.T.")
    res.oper_status.oper_failure.err_code = 7026
    with pytest.raises(UspError, match="7026"):
        usp.parse_add_resp(bad)


def test_parse_delete_resp_reports_unaffected_paths() -> None:
    ok = _resp("delete_resp")
    res = ok.body.response.delete_resp.deleted_obj_results.add(requested_path="Device.T.1.")
    res.oper_status.oper_success.affected_paths.append("Device.T.1.")
    assert usp.parse_delete_resp(ok) == ["Device.T.1."]

    partial = _resp("delete_resp")
    res = partial.body.response.delete_resp.deleted_obj_results.add(requested_path="Device.T.*.")
    res.oper_status.oper_success.unaffected_path_errs.add(
        unaffected_path="Device.T.2.", err_code=7015, err_msg="busy"
    )
    with pytest.raises(UspError) as exc:
        usp.parse_delete_resp(partial)
    assert exc.value.path == "Device.T.2."
