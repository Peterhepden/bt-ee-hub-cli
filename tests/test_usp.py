from __future__ import annotations

from typing import Any

import pytest

from hubctl import usp
from hubctl._proto import usp_msg_1_0_pb2 as msg_pb
from hubctl._proto import usp_record_1_0_pb2 as record_pb
from hubctl.errors import UnclearAnswer, UspError


def test_get_round_trips_through_a_record() -> None:
    msg = usp.build_get(["Device.DeviceInfo.", "Device.Hosts.Host.*.HostName"], msg_id="m1")
    data = usp.wrap(msg, to_id="os::012345-X", from_id="usp-gui-open")

    record, decoded = usp.unwrap(data)

    assert record.version == "1.0"
    assert (record.to_id, record.from_id) == ("os::012345-X", "usp-gui-open")
    assert decoded.header.msg_id == "m1"
    assert decoded.header.msg_type == msg_pb.Header.GET
    assert list(decoded.body.request.get.param_paths) == [
        "Device.DeviceInfo.",
        "Device.Hosts.Host.*.HostName",
    ]


def test_get_instances_request() -> None:
    msg = usp.build_get_instances(["Device.Hosts.Host."], first_level_only=True)
    assert msg.header.msg_type == msg_pb.Header.GET_INSTANCES
    assert msg.body.request.get_instances.first_level_only is True
    assert len(msg.header.msg_id) == 36


def _get_resp(*results: tuple[str, dict[str, str]], requested: str = "Device.Hosts.Host.") -> usp.Msg:
    msg = msg_pb.Msg()
    msg.header.msg_type = msg_pb.Header.GET_RESP
    rp = msg.body.response.get_resp.req_path_results.add(requested_path=requested)
    for path, params in results:
        rp.resolved_path_results.add(resolved_path=path).result_params.update(params)
    return msg


def test_parse_get_resp_one_resolved_path_per_object() -> None:
    msg = _get_resp(
        ("Device.Hosts.Host.1.", {"HostName": "a"}),
        ("Device.Hosts.Host.2.", {"HostName": "b"}),
    )
    results = usp.parse_get_resp(msg)
    assert {r.path: r.params for r in results} == {
        "Device.Hosts.Host.1.": {"HostName": "a"},
        "Device.Hosts.Host.2.": {"HostName": "b"},
    }


def test_parse_get_resp_relative_names_are_regrouped() -> None:
    msg = _get_resp(("Device.Hosts.Host.", {"1.HostName": "a", "2.HostName": "b", "2.Active": "true"}))
    results = {r.path: r.params for r in usp.parse_get_resp(msg)}
    assert results == {
        "Device.Hosts.Host.1.": {"HostName": "a"},
        "Device.Hosts.Host.2.": {"HostName": "b", "Active": "true"},
    }


def test_object_result_full_paths() -> None:
    assert usp.ObjectResult("Device.X.", {"A": "1"}).full() == {"Device.X.A": "1"}


def test_per_path_error_raises() -> None:
    msg = _get_resp()
    rp = msg.body.response.get_resp.req_path_results[0]
    rp.err_code, rp.err_msg = 7026, "Invalid path"
    with pytest.raises(UspError) as exc:
        usp.parse_get_resp(msg)
    assert exc.value.code == 7026
    assert exc.value.path == "Device.Hosts.Host."


def test_error_body_raises() -> None:
    msg = msg_pb.Msg()
    msg.body.error.err_code = 7002
    msg.body.error.err_msg = "Request denied"
    with pytest.raises(UspError, match="7002"):
        usp.parse_get_resp(msg)


def test_the_reason_for_one_parameter_is_shown() -> None:
    msg = msg_pb.Msg()
    msg.body.error.err_code = 7004
    msg.body.error.err_msg = "Invalid arguments"
    msg.body.error.param_errs.add(
        param_path="Device.NAT.PortMapping.3.ExternalPort", err_code=7012, err_msg="Invalid value"
    )
    with pytest.raises(UspError) as exc:
        usp.parse_set_resp(msg)
    assert (exc.value.code, exc.value.path) == (7012, "Device.NAT.PortMapping.3.ExternalPort")
    assert "Invalid value" in str(exc.value)


def _answers() -> list[usp.Msg]:
    """Answers that say nothing about the request: empty, and of every other kind."""
    empty, header_only, get, set_, echo = (msg_pb.Msg() for _ in range(5))
    header_only.header.msg_type = msg_pb.Header.ERROR
    get.body.response.get_resp.SetInParent()
    set_.body.response.set_resp.SetInParent()
    echo.body.request.set.SetInParent()
    return [empty, header_only, get, set_, echo]


@pytest.mark.parametrize(
    ("parse", "own"),
    [
        (usp.parse_get_resp, 2),
        (usp.parse_get_instances_resp, None),
        (usp.parse_set_resp, 3),
        (usp.parse_add_resp, None),
        (usp.parse_delete_resp, None),
        (usp.parse_operate_resp, None),
        (usp.parse_operate_start, None),
    ],
)
def test_an_answer_of_the_wrong_kind_is_an_error(parse: Any, own: int | None) -> None:
    """Read as "nothing to report", a Set, Delete or Operate would pass for one that worked."""
    for number, answer in enumerate(_answers()):
        if number == own:
            parse(answer)
        else:
            with pytest.raises(UspError, match="is not an answer to"):
                parse(answer)


def test_a_message_type_it_does_not_know_is_an_error_too() -> None:
    """Not a ValueError, which nothing that undoes a half-made change would catch."""
    msg = msg_pb.Msg()
    msg.header.msg_type = 99  # type: ignore[assignment]
    with pytest.raises(UnclearAnswer, match=r"\(type 99\) is not an answer to a set request"):
        usp.parse_set_resp(msg)


def test_an_add_that_names_no_row_is_an_error() -> None:
    msg = msg_pb.Msg()
    msg.body.response.add_resp.created_obj_results.add(requested_path="Device.NAT.PortMapping.")
    with pytest.raises(UspError, match="doesn't name the row"):
        usp.parse_add_resp(msg)


def test_get_instances_resp() -> None:
    msg = msg_pb.Msg()
    rp = msg.body.response.get_instances_resp.req_path_results.add(requested_path="Device.Hosts.Host.")
    rp.curr_insts.add(instantiated_obj_path="Device.Hosts.Host.1.").unique_keys.update({"PhysAddress": "x"})
    assert usp.parse_get_instances_resp(msg) == [usp.Instance("Device.Hosts.Host.1.", {"PhysAddress": "x"})]


def test_session_context_records_are_rejected() -> None:
    record = record_pb.Record(version="1.0")
    record.session_context.session_id = 1
    with pytest.raises(UspError, match="unsupported record type"):
        usp.unwrap(record.SerializeToString())
