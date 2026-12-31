"""The fake hub without MQTT in between: the same answers, in microseconds instead of a tenth of a second.

For tests of what is planned, checked and printed. The transport itself is
tested against a real broker (test_integration, test_ping and test_cli).
"""

from __future__ import annotations

from hubctl import usp
from hubctl.transport import AccessLevel
from tests.fake_hub import FakeAgent


class DirectHub:
    def __init__(self, agent: FakeAgent, level: AccessLevel = AccessLevel.ADMIN) -> None:
        self.agent = agent
        self.level = level
        self.closed = 0

    def _ask(self, msg: usp.Msg) -> usp.Msg:
        return self.agent.answer(msg, self.level.value)

    def get(self, *paths: str) -> list[usp.ObjectResult]:
        return usp.parse_get_resp(self._ask(usp.build_get(paths)))

    def get_instances(self, *paths: str, first_level_only: bool = False) -> list[usp.Instance]:
        return usp.parse_get_instances_resp(self._ask(usp.build_get_instances(paths, first_level_only)))

    def set(self, updates: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        return usp.parse_set_resp(self._ask(usp.build_set(updates)))

    def add(self, table: str, params: dict[str, str]) -> str:
        return usp.parse_add_resp(self._ask(usp.build_add(table, params)))[0]

    def delete(self, *obj_paths: str) -> list[str]:
        return usp.parse_delete_resp(self._ask(usp.build_delete(obj_paths)))

    def operate(self, command: str, args: dict[str, str] | None = None) -> dict[str, str]:
        return usp.parse_operate_resp(self._ask(usp.build_operate(command, args)))

    def close(self) -> None:
        self.closed += 1
