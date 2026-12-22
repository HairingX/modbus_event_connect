"""Capture: rules checked against what polling reads, the unit mapped at low priority, full reads
when a rule's condition starts, a little later and when it ends, and what is kept of them."""
import asyncio
import json
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timezone
from enum import IntEnum
from typing import Any, cast

import pytest

from event_connect import (
    CircuitBreaker,
    Fixed,
    Key,
    Level,
    ModelError,
    NotConnectedError,
    PollRate,
    RawAddress,
    Retry,
    Snapshot,
    Status,
)
from event_connect.testing import FakeClock
from modbus_event_connect import Point, Section
from modbus_event_connect._capture import _Candidate, _decoded, _plain, _select, _within_deadband
from modbus_event_connect._client import Client
from modbus_event_connect._mapping import raw_points
from modbus_event_connect._data_type import DataType
from modbus_event_connect._device import ReadResult
from modbus_event_connect.capture import (
    FIRST_KEPT,
    FORMAT_VERSION,
    SETTINGS_CHANGED,
    Above,
    All,
    Any as AnyOf,
    Below,
    CaptureFormatError,
    CaptureRule,
    CaptureSettings,
    Changed,
    Condition,
    ConditionKey,
    Equals,
    In,
    Not,
    NotEquals,
)
from modbus_event_connect.micro_nabto import DatapointRegister, MicroNabtoConnection, MicroNabtoDevice, MicroNabtoModel
from modbus_event_connect.modbus import FunctionCode, HoldingRegister, InputRegister, ModbusDevice, ModbusModel
from modbus_event_connect.testing import (
    NO_ANSWER,
    SimulatedMicroNabtoDevice,
    SimulatedModbusDevice,
    SimulatedModbusGateway,
)
from models import (
    HANDSHAKE_NEVER_AGAIN,
    NEVER_AGAIN,
    OFFLINE_AFTER_INTERVALS,
    TIMEOUT_MARGIN,
    micro_nabto_model,
    modbus_model,
)

FAULT = Key("fault_code", int)
TEMP = Key("temperature", float)
PUMP = Key("pump", bool)
SETPOINT = Key("setpoint", float)
PASSWORD = Key("password", int)
FIRMWARE = Key("firmware", int)

FAULT_RULE = CaptureRule("fault", "Fault", NotEquals(FAULT, 0), follow_up_s=30)
UNKNOWN = RawAddress("input", 30)
LIMIT = 40
"""Numbers of each space mapped: 0 to 39."""
EMAIL = "user@example.invalid"


def _points() -> list[Point[Any]]:
    return [
        Point(FAULT, read=InputRegister(10), poll_rate=PollRate.FAST),
        Point(TEMP, read=InputRegister(11), data_type=DataType.INT16, scale=0.1, deadband=0.5,
              poll_rate=PollRate.FAST),
        Point(PUMP, read=InputRegister(12), data_type=DataType.bit(0), poll_rate=PollRate.FAST),
        Point(SETPOINT, read=HoldingRegister(5), write=HoldingRegister(5), scale=0.1, poll_rate=PollRate.SLOW),
        Point(PASSWORD, read=HoldingRegister(7), write=HoldingRegister(7), secret=True, poll_rate=PollRate.SLOW),
    ]


def _model(rules: Sequence[CaptureRule] = (FAULT_RULE,), *, identity: bool = False) -> ModbusModel:
    identity_points = [Point(FIRMWARE, read=HoldingRegister(1), poll_rate=PollRate.STATIC)] if identity else []
    return _with_rules(modbus_model([Section(_points())], identity_points=identity_points), rules)


def _with_rules(model: ModbusModel, rules: Sequence[CaptureRule]) -> ModbusModel:
    return ModbusModel(model.name, model.manufacturer, model.sections, poll_intervals=model.poll_intervals,
                       read_back_after=model.read_back_after, write_retry=model.write_retry,
                       scan_check=model.scan_check, identity_points=model.identity_points,
                       scan_steps=model.scan_steps, capture_rules=rules, numbering=model.numbering,
                       max_registers=8, max_bits=model.max_bits, single_write=model.single_write,
                       bit_write=model.bit_write, busy=model.busy, answers_within=model.answers_within)


def _unit() -> SimulatedModbusDevice:
    """Input registers 10-14 and 30, and holding registers 1, 5 and 7."""
    return SimulatedModbusDevice(input_registers={10: 0, 11: 215, 12: 0, 13: 7, 14: 8, 30: 100},
                                 holding_registers={1: 3, 5: 200, 7: 1234})


async def _connected(model: ModbusModel, unit: SimulatedModbusDevice) -> tuple[Client, FakeClock]:
    clock = FakeClock(autojump=True)
    device = ModbusDevice(SimulatedModbusGateway({1: unit}), unit_id=1, clock=clock, reconnect=NEVER_AGAIN,
                          models=[model], timeout_margin=TIMEOUT_MARGIN)
    client = Client(device, model, offline_after_intervals=OFFLINE_AFTER_INTERVALS, level=Level.DOCUMENTED,
                    clock=clock)
    await client.connect()
    return client, clock


async def _settle(client: Client) -> int:
    """Poll while something is due now; how many passes it took."""
    passes = 0
    while client.seconds_until_next_poll() == 0:
        await client.poll()
        passes += 1
        assert passes < 10_000
    return passes


async def _after(client: Client, clock: FakeClock, seconds: float) -> None:
    clock.advance(seconds)
    await _settle(client)


async def _capturing(model: ModbusModel | None = None, unit: SimulatedModbusDevice | None = None,
                     settings: CaptureSettings | None = None) -> tuple[Client, FakeClock, SimulatedModbusDevice]:
    """A client with capture on, its unit mapped and the baseline read."""
    unit = unit or _unit()
    client, clock = await _connected(model or _model(), unit)
    client.capture.start(settings or CaptureSettings(map_limit=LIMIT))
    await _settle(client)
    return client, clock, unit


def _captures(client: Client, rule: str) -> list[dict[str, Any]]:
    captures = cast(Mapping[str, list[dict[str, Any]]], client.capture.export()["captures"])
    return list(captures.get(rule, []))


def _export(client: Client) -> dict[str, Any]:
    return cast(dict[str, Any], client.capture.export())


def _summary(client: Client) -> dict[str, Any]:
    return cast(dict[str, Any], client.capture.summary()["summary"])


def _rule(client: Client, key: str) -> dict[str, Any]:
    return next(rule for rule in _summary(client)["rules"] if rule["key"] == key)


def _map_requests(unit: SimulatedModbusDevice) -> int:
    """Requests for the holding register 20, which only the map reads."""
    return sum(request.function is FunctionCode.READ_HOLDING_REGISTERS and request.address <= 20
               < request.address + request.count for request in unit.requests)


def _json_size(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())


def _set_cap(client: Client, max_bytes: int) -> None:
    """Set `max_bytes` to below what a setting may be, to reach what only a small cap reaches."""
    object.__setattr__(client.capture.settings, "max_bytes", max_bytes)


def _large_snapshot() -> Snapshot:
    """A full read larger than the smallest cap, as a large map gives, made without reading it."""
    return Snapshot(datetime.now(timezone.utc), {RawAddress("input", n): 12345 for n in range(20_000)}, frozenset())


async def _faults(client: Client, clock: FakeClock, unit: SimulatedModbusDevice, count: int) -> None:
    """`count` captures of the fault rule, each with its reads taken."""
    for value in range(1, count + 1):
        unit.input_registers[10] = value
        await _after(client, clock, 10)
        unit.input_registers[10] = 0
        await _after(client, clock, 30)


def _changes(read: Mapping[str, Any]) -> dict[tuple[str, int], tuple[int | None, int | None, list[Any]]]:
    return {(change["space"], change["number"]): (change["old"], change["new"], change.get("points", []))
            for change in read["changes"]}


# ================================================================================ off


async def test_while_capture_is_off_nothing_of_it_is_read() -> None:
    with_rules, without = _unit(), _unit()
    client, clock = await _connected(_model(), with_rules)
    plain, plain_clock = await _connected(_model(()), without)
    for each, each_clock in ((client, clock), (plain, plain_clock)):
        each.set_polling(FAULT)
        await _after(each, each_clock, 10)
        await _after(each, each_clock, 10)
    assert not client.capture.running
    assert client.capture.due_at() is None
    assert [(r.function, r.address, r.count) for r in with_rules.requests] == \
        [(r.function, r.address, r.count) for r in without.requests]
    assert _export(client)["captures"] == {}


async def test_the_unit_is_mapped_once_one_request_a_pass_after_the_pass_reads() -> None:
    unit = _unit()
    client, clock = await _connected(_model(), unit)
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    assert _summary(client)["map"]["state"] == "mapping"
    unit.requests.clear()
    clock.advance(10)
    await client.poll()
    first = [(r.function, r.address, r.count) for r in unit.requests]
    assert first[0] == (FunctionCode.READ_INPUT_REGISTERS, 10, 1)        # the rule's point, polled first
    assert first[1] == (FunctionCode.READ_INPUT_REGISTERS, 0, 8)         # then one read of the map
    assert _summary(client)["map"]["state"] == "mapping"
    assert await _settle(client) > 10                                     # one read of it a pass
    summary = _summary(client)
    assert summary["map"]["state"] == "complete"
    assert summary["map"]["addresses"] == 8                              # not holding 7: it is secret
    assert summary["baseline_at"] is not None
    exported = _export(client)
    assert exported["map"]["addresses"] == {"input": [[10, 14], [30, 30]], "holding": [[1, 1], [5, 5]]}
    assert "7" not in exported["baseline"]["values"]["holding"]



async def test_a_secret_point_is_never_mapped_even_where_its_section_leaves_it_out() -> None:
    pin = Point(Key("pin", int), read=HoldingRegister(9), write=HoldingRegister(9), secret=True,
                poll_rate=PollRate.SLOW)
    model = _with_rules(modbus_model([Section(_points()), Section([pin], when=lambda identity: False)]),
                        [FAULT_RULE])
    unit = _unit()
    unit.holding_registers[9] = 4321
    client, clock, unit = await _capturing(model, unit)
    unit.holding_registers[9] = 4322
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    exported = _export(client)
    assert exported["map"]["addresses"]["holding"] == [[1, 1], [5, 5]]
    assert "9" not in exported["baseline"]["values"]["holding"]
    assert "4321" not in json.dumps(exported) and "4322" not in json.dumps(exported)


async def test_the_value_of_a_secret_identity_point_is_never_exported() -> None:
    serial = Point(Key("serial", int), read=HoldingRegister(1), secret=True, poll_rate=PollRate.STATIC)
    model = _with_rules(modbus_model([Section(_points())], identity_points=[serial]), [FAULT_RULE])
    client, clock, unit = await _capturing(model)
    unit.input_registers[10] = 5
    await _after(client, clock, 10)
    exported = _export(client)
    assert exported["map"]["identity"] == {}
    assert exported["captures"]["fault"][0]["identity"] == {}
    assert '"serial"' not in json.dumps(exported)


# ============================================================================ a capture


async def test_a_capture_reads_every_mapped_register_when_its_condition_comes_to_hold() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    unit.input_registers[30] = 101
    await _after(client, clock, 10)
    [capture] = _captures(client, "fault")
    assert capture["open"] and capture["kept"] is None
    assert (capture["rule"], capture["name"], capture["condition"]) == ("fault", "Fault", "fault_code != 0")
    assert capture["start"]["complete"]
    assert _changes(capture["start"]) == {
        ("input", 10): (0, 3, [{"key": "fault_code", "old": 0, "new": 3}]),
        ("input", 30): (100, 101, []),
    }
    assert capture["follow_up"] is None and capture["end"] is None
    rule = _rule(client, "fault")
    assert (rule["count"], rule["open"], rule["active"]) == (1, 1, True)


async def test_a_follow_up_is_read_after_its_seconds_and_an_end_read_when_the_condition_stops() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    unit.input_registers[13] = 70
    await _after(client, clock, 30)
    [capture] = _captures(client, "fault")
    assert _changes(capture["follow_up"]) == {("input", 13): (7, 70, [])}
    assert capture["end"] is None
    unit.input_registers[10] = 0
    await _after(client, clock, 10)
    [capture] = _captures(client, "fault")
    assert not capture["open"] and capture["kept"] == "first" and capture["complete"]
    assert capture["duration_s"] == 40.0 and capture["ended_at"] is not None
    assert _changes(capture["end"]) == {("input", 10): (3, 0, [{"key": "fault_code", "old": 3, "new": 0}]),
                                        ("input", 13): (7, 70, [])}
    rule = _rule(client, "fault")
    assert (rule["count"], rule["ended"], rule["total_s"], rule["longest_s"], rule["open"]) == (1, 1, 40.0, 40.0, 0)
    assert _export(client)["occurrences"]["fault"] == [
        {"started_at": capture["started_at"], "duration_s": 40.0}]


async def test_the_follow_up_is_read_when_the_condition_ended_before_it() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    unit.input_registers[10] = 0
    await _after(client, clock, 10)
    [capture] = _captures(client, "fault")
    assert capture["open"] and capture["end"] is not None and capture["follow_up"] is None
    unit.input_registers[14] = 80
    await _after(client, clock, 20)
    [capture] = _captures(client, "fault")
    assert not capture["open"] and capture["complete"]
    assert _changes(capture["follow_up"]) == {                        # against the start read
        ("input", 10): (3, 0, [{"key": "fault_code", "old": 3, "new": 0}]), ("input", 14): (8, 80, [])}


async def test_a_condition_true_when_capture_starts_starts_no_capture() -> None:
    unit = _unit()
    unit.input_registers[10] = 3
    client, clock, unit = await _capturing(unit=unit)
    await _after(client, clock, 10)
    assert _captures(client, "fault") == []
    unit.input_registers[10] = 0
    await _after(client, clock, 10)
    assert _captures(client, "fault") == [] and _rule(client, "fault")["count"] == 0


async def test_a_measurement_is_kept_only_when_it_moves_at_least_its_deadband() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    unit.input_registers[11] = 218                    # 21.5 to 21.8: less than 0.5
    await _after(client, clock, 10)
    assert ("input", 11) not in _changes(_captures(client, "fault")[0]["start"])
    unit.input_registers[11] = 225                    # 21.8 to 22.5, from the start read
    await _after(client, clock, 30)
    assert _changes(_captures(client, "fault")[0]["follow_up"])[("input", 11)] == (
        218, 225, [{"key": "temperature", "old": 21.8, "new": 22.5}])


async def test_a_flag_is_kept_by_the_bit_point_that_changed_and_an_unknown_bit_by_its_register() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    unit.input_registers[12] = 0b11
    await _after(client, clock, 10)
    assert _changes(_captures(client, "fault")[0]["start"])[("input", 12)] == (
        0, 3, [{"key": "pump", "old": False, "new": True}])
    unit.input_registers[12] = 0b01
    await _after(client, clock, 30)
    assert _changes(_captures(client, "fault")[0]["follow_up"])[("input", 12)] == (3, 1, [])


async def test_a_register_no_point_describes_is_kept_when_it_moves_its_raw_deadband() -> None:
    client, clock, unit = await _capturing(settings=CaptureSettings(map_limit=LIMIT, raw_deadband=5))
    unit.input_registers[10] = 3
    unit.input_registers[30] = 104
    unit.input_registers[13] = 12
    await _after(client, clock, 10)
    assert set(_changes(_captures(client, "fault")[0]["start"])) == {("input", 10), ("input", 13)}


async def test_a_full_read_that_fails_leaves_its_capture_incomplete_and_polling_goes_on() -> None:
    client, clock, unit = await _capturing()
    unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 30)] = NO_ANSWER
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    [capture] = _captures(client, "fault")
    assert not capture["start"]["complete"]
    assert capture["start"]["reason"].startswith("the full read failed")
    unit.input_registers[10] = 5
    await _after(client, clock, 10)
    value = client.value(FAULT)
    assert value is not None and value.value == 5
    del unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 30)]
    unit.input_registers[10] = 0
    unit.input_registers[13] = 70
    await _after(client, clock, 20)
    [capture] = _captures(client, "fault")
    assert not capture["complete"] and capture["follow_up"]["complete"] and capture["end"]["complete"]
    assert _changes(capture["end"]) == {("input", 13): (7, 70, [])}  # against the full read before it


async def test_a_capture_before_the_map_is_done_is_kept_incomplete() -> None:
    unit = _unit()
    client, clock = await _connected(_model(), unit)
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    await client.poll()
    unit.input_registers[10] = 3
    clock.advance(10)
    await client.poll()
    [capture] = _captures(client, "fault")
    assert capture["start"]["reason"] == "the unit has no map yet: it is being mapped"
    await _settle(client)
    unit.input_registers[13] = 70
    await _after(client, clock, 30)
    [capture] = _captures(client, "fault")
    assert _changes(capture["follow_up"]) == {("input", 13): (7, 70, [])}   # against the baseline


async def test_a_value_that_is_not_good_leaves_the_rule_as_it_was() -> None:
    model = _model([CaptureRule("hot", "Hot", Above(TEMP, 30.0))])
    client, clock, unit = await _capturing(model)
    unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 11)] = NO_ANSWER
    await _after(client, clock, 10)
    del unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 11)]
    unit.input_registers[11] = 400
    await _after(client, clock, 10)
    assert _rule(client, "hot")["count"] == 1


async def test_a_rule_reads_a_register_no_point_describes_at_the_fastest_rate() -> None:
    model = _model([CaptureRule("raw", "Raw", Equals(UNKNOWN, 0), follow_up_s=5)])
    client, clock, unit = await _capturing(model)
    unit.input_registers[30] = 0
    unit.requests.clear()
    await _after(client, clock, 10)
    assert (FunctionCode.READ_INPUT_REGISTERS, 30, 1) in [(r.function, r.address, r.count) for r in unit.requests]
    assert _rule(client, "raw")["count"] == 1
    unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 30)] = NO_ANSWER
    unit.input_registers[30] = 5
    await _after(client, clock, 10)
    assert _rule(client, "raw")["ended"] == 0                         # not answered: unknown
    del unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 30)]
    await _after(client, clock, 10)
    assert _rule(client, "raw")["ended"] == 1


async def test_a_rule_whose_condition_raises_is_logged_once_and_skipped(caplog: pytest.LogCaptureFixture) -> None:
    class Broken:
        def keys(self) -> frozenset[ConditionKey]:
            return frozenset({FAULT})

        def holds(self, values: Mapping[ConditionKey, object]) -> bool:
            raise RuntimeError("broken")

        def describe(self) -> str:
            return "broken"

    client, clock, unit = await _capturing(_model([CaptureRule("broken", "Broken", Broken()), FAULT_RULE]))
    unit.input_registers[10] = 3
    with caplog.at_level(logging.ERROR):
        await _after(client, clock, 10)
        await _after(client, clock, 10)
    assert [r.message for r in caplog.records].count(
        "The capture rule 'broken' could not be checked; it is skipped while it fails") == 1
    assert _rule(client, "fault")["count"] == 1


# ============================================================================ Changed


async def test_changed_captures_each_change_with_a_follow_up_and_no_end() -> None:
    model = _model([CaptureRule("code", "Code", Changed(FAULT), follow_up_s=5)])
    client, clock, unit = await _capturing(model)
    unit.input_registers[10] = 4
    await _after(client, clock, 10)
    [capture] = _captures(client, "code")
    assert capture["changed"] == [{"key": "fault_code", "old": 0, "new": 4}]
    assert capture["value"] == "fault_code=4" and capture["open"]
    await _after(client, clock, 5)
    [capture] = _captures(client, "code")
    assert not capture["open"] and capture["complete"] and capture["end"] is None
    assert capture["ended_at"] is None and capture["duration_s"] is None
    assert _rule(client, "code")["ended"] == 0


async def test_changed_keeps_the_latest_of_each_value_apart() -> None:
    model = _model([CaptureRule("code", "Code", Changed(FAULT), follow_up_s=1)])
    client, clock, unit = await _capturing(model, settings=CaptureSettings(map_limit=LIMIT, captures_per_rule=11))
    for value in [*range(1, FIRST_KEPT + 1), 0, 20, 0, 20]:
        unit.input_registers[10] = value
        await _after(client, clock, 10)
    await _after(client, clock, 1)
    kept = _captures(client, "code")
    assert [c["value"] for c in kept if c["kept"] == "latest"] == ["fault_code=0", "fault_code=20"]
    assert _rule(client, "code")["dropped"] == 2


async def test_the_built_in_rule_captures_a_change_of_a_setting() -> None:
    client, _, _ = await _capturing()
    assert await client.write(SETPOINT, 21.0)
    await _settle(client)
    [capture] = _captures(client, SETTINGS_CHANGED)
    assert capture["changed"] == [{"key": "setpoint", "old": 20.0, "new": 21.0}]
    assert capture["condition"] == "changed(setpoint)"
    assert [rule.key for rule in client.capture.rules] == ["fault", SETTINGS_CHANGED]


async def test_a_unit_without_settings_has_no_built_in_rule() -> None:
    model = modbus_model([Section([Point(FAULT, read=InputRegister(10), poll_rate=PollRate.FAST)])])
    client, _ = await _connected(model, _unit())
    assert client.capture.rules == ()


async def test_only_the_rules_enabled_are_checked_and_polled() -> None:
    client, clock, unit = await _capturing(
        settings=CaptureSettings(map_limit=LIMIT, enabled_rules=frozenset({SETTINGS_CHANGED, "gone"})))
    unit.requests.clear()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    assert unit.requests == [] and _captures(client, "fault") == []
    assert [rule["key"] for rule in _summary(client)["rules"]] == [SETTINGS_CHANGED]


async def test_a_baseline_read_that_fails_is_tried_again_and_a_capture_meanwhile_has_nothing_to_compare_with() -> None:
    unit = _unit()
    client, clock = await _connected(_model(), unit)
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    while _summary(client)["map"]["state"] != "complete":
        await client.poll()
    unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 30)] = NO_ANSWER
    await _settle(client)
    assert _summary(client)["baseline_at"] is None
    assert client.capture.due_at() == clock.monotonic() + 60
    del unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 30)]
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    assert _captures(client, "fault")[0]["start"]["reason"] == "no full read before it to compare with"
    assert _summary(client)["baseline_at"] is not None


# ============================================================================== limits


async def test_each_rule_keeps_its_first_captures_and_its_latest_and_counts_every_one() -> None:
    client, clock, unit = await _capturing(settings=CaptureSettings(map_limit=LIMIT, captures_per_rule=12))
    for _ in range(15):
        unit.input_registers[10] = 3
        await _after(client, clock, 10)
        unit.input_registers[10] = 0
        await _after(client, clock, 30)
    kept = _captures(client, "fault")
    assert [c["kept"] for c in kept] == ["first"] * FIRST_KEPT + ["latest"] * 2
    rule = _rule(client, "fault")
    assert (rule["count"], rule["ended"], rule["kept"], rule["dropped"]) == (15, 15, 12, 3)
    assert len(_export(client)["occurrences"]["fault"]) == 15
    starts = [c["started_at"] for c in kept]
    assert starts == sorted(starts)


async def test_fewer_captures_per_rule_drop_the_oldest_of_the_latest_at_once() -> None:
    client, clock, unit = await _capturing(settings=CaptureSettings(map_limit=LIMIT, captures_per_rule=15))
    for _ in range(14):
        unit.input_registers[10] = 3
        await _after(client, clock, 10)
        unit.input_registers[10] = 0
        await _after(client, clock, 30)
    client.capture.start(CaptureSettings(map_limit=LIMIT, captures_per_rule=12))
    assert [c["kept"] for c in _captures(client, "fault")].count("latest") == 2
    assert _rule(client, "fault")["dropped"] == 2


async def test_the_export_never_grows_past_its_cap_and_keeps_the_first_captures_and_the_counters() -> None:
    model = _model([CaptureRule("code", "Code", Changed(FAULT), follow_up_s=1),
                    CaptureRule("hot", "Hot", Above(TEMP, 30.0), follow_up_s=1)])
    unit = _unit()
    for number in range(100, 140):
        unit.input_registers[number] = number         # registers that change at every capture
    settings = CaptureSettings(map_limit=200, max_bytes=100_000, captures_per_rule=200)
    client, clock, unit = await _capturing(model, unit, settings)
    for value in range(1, 400):
        unit.input_registers[10] = value
        for number in range(100, 140):
            unit.input_registers[number] = value + number
        await _after(client, clock, 10)
    unit.input_registers[11] = 400
    await _after(client, clock, 10)
    exported = _export(client)
    assert len(json.dumps(exported, separators=(",", ":"), ensure_ascii=False).encode()) <= 100_000
    kept = exported["captures"]["code"]
    assert [c["kept"] for c in kept][:FIRST_KEPT] == ["first"] * FIRST_KEPT
    assert len(kept) < 100
    assert _rule(client, "code")["count"] == 399 and _rule(client, "hot")["count"] == 1
    assert len(exported["captures"]["hot"]) == 1


async def test_when_the_first_captures_alone_pass_the_cap_the_newest_of_them_go_last() -> None:
    unit = _unit()
    for number in range(100, 600):
        unit.input_registers[number] = number
    model = _model([CaptureRule("code", "Code", Changed(FAULT), follow_up_s=1)])
    settings = CaptureSettings(map_limit=600, max_bytes=100_000)
    client, clock, unit = await _capturing(model, unit, settings)
    for value in range(1, 13):
        unit.input_registers[10] = value
        for number in range(100, 600):
            unit.input_registers[number] = (value * 7 + number) & 0xFFFF
        await _after(client, clock, 10)
    await _after(client, clock, 1)
    exported = _export(client)
    assert _json_size(exported) <= 100_000
    kept = exported["captures"]["code"]
    assert all(read["truncated"] for capture in kept for read in (capture["start"], capture["follow_up"]))
    assert [c["changed"][0]["new"] for c in kept] == list(range(1, len(kept) + 1))
    assert {c["kept"] for c in kept} == {"first"} and len(kept) < FIRST_KEPT
    assert exported["summary"]["omitted"][0] == "baseline"
    assert exported["occurrences"]["code"] == []
    rule = _rule(client, "code")                     # dropped: the captures alone pass the cap
    assert (rule["count"], rule["kept"], rule["dropped"], rule["occurrences_dropped"]) == (12, len(kept),
                                                                                           12 - len(kept), 12)


async def test_a_baseline_too_large_is_left_out_and_every_capture_stays() -> None:
    client, clock, unit = await _capturing(settings=CaptureSettings(map_limit=LIMIT, max_bytes=100_000))
    await _faults(client, clock, unit, 12)
    client.capture._latest = _large_snapshot()
    exported = _export(client)
    assert _json_size(exported) <= 100_000
    assert exported["summary"]["omitted"] == ["baseline"]
    assert exported["summary"]["left_out"] == {"captures": 0, "occurrences": 0}
    assert exported["baseline"] is None and exported["map"] is not None
    assert [c["kept"] for c in exported["captures"]["fault"]] == ["first"] * FIRST_KEPT + ["latest"] * 2
    assert len(exported["occurrences"]["fault"]) == 12
    rule = _rule(client, "fault")
    assert (rule["kept"], rule["dropped"], rule["occurrences_dropped"]) == (12, 0, 0)


async def test_a_baseline_and_a_map_too_large_are_both_left_out_before_any_capture() -> None:
    client, clock, unit = await _capturing(settings=CaptureSettings(map_limit=LIMIT, max_bytes=100_000))
    await _faults(client, clock, unit, 12)
    capture = client.capture
    assert capture._map is not None
    capture._latest = _large_snapshot()
    capture._map = replace(capture._map, addresses=frozenset(RawAddress("input", n) for n in range(0, 40_000, 2)))
    exported = _export(client)
    assert _json_size(exported) <= 100_000
    assert exported["summary"]["omitted"] == ["baseline", "map"]
    assert exported["baseline"] is None and exported["map"] is None
    assert len(exported["captures"]["fault"]) == 12 and len(exported["occurrences"]["fault"]) == 12


async def test_what_is_left_out_of_an_export_is_only_left_out_the_oldest_latest_capture_first() -> None:
    client, clock, unit = await _capturing()
    await _faults(client, clock, unit, 12)
    _set_cap(client, 99_999)                          # as many digits in the summary as the cap below
    full = _export(client)
    assert full["summary"]["omitted"] == [] and full["summary"]["left_out"] == {"captures": 0, "occurrences": 0}
    oldest_latest = full["captures"]["fault"][FIRST_KEPT]
    assert oldest_latest["kept"] == "latest"
    _set_cap(client, _json_size(full) - 1)
    exported = _export(client)
    assert exported["captures"]["fault"] == [c for c in full["captures"]["fault"] if c is not oldest_latest]
    assert exported["summary"]["omitted"] == []
    assert exported["summary"]["left_out"] == {"captures": 1, "occurrences": 0}
    rule = next(rule for rule in exported["summary"]["rules"] if rule["key"] == "fault")
    assert (rule["kept"], rule["dropped"]) == (11, 1)
    assert (_rule(client, "fault")["kept"], _rule(client, "fault")["dropped"]) == (12, 0)
    _set_cap(client, 99_999)
    assert _export(client) == full


async def test_what_an_export_may_leave_out_comes_in_its_order() -> None:
    client, clock, unit = await _capturing()
    await _faults(client, clock, unit, 12)
    unit.input_registers[10] = 5
    await _after(client, clock, 10)                   # a capture still taking its reads
    capture = client.capture
    data = capture._data["fault"]
    order = [(candidate.kind, candidate.ref) for candidate in capture._candidates(capture._parts())]
    assert order == [("capture", 11), ("capture", 12),
                     *(("occurrence", id(occurrence)) for occurrence in data.occurrences),
                     ("baseline", 0), ("map", 0), ("capture", 13),
                     *(("capture", number) for number in range(10, 0, -1))]


def test_what_is_left_out_is_what_the_rest_leaves_no_room_for_the_last_kept_first() -> None:
    sizes = [5, 5, 100, 5]
    candidates = [_Candidate("capture", "rule", number, size) for number, size in enumerate(sizes)]
    assert _select(candidates, 50) == ([candidates[2]], False)
    assert _select(candidates, 8) == ([candidates[1], candidates[0]], False)
    assert _select(candidates, 113) == ([*reversed(candidates)], True)


async def test_an_open_capture_of_many_changes_keeps_the_export_within_its_cap() -> None:
    unit = _unit()
    for number in range(100, 3100):
        unit.input_registers[number] = 1
    client, clock, unit = await _capturing(unit=unit, settings=CaptureSettings(map_limit=3100, max_bytes=100_000))
    for number in range(100, 3100):
        unit.input_registers[number] = 2
    unit.input_registers[10] = 5                       # the fault starts and holds: the capture stays open
    await _after(client, clock, 10)
    exported = _export(client)
    assert _json_size(exported) <= 100_000
    [capture] = exported["captures"]["fault"]
    start = capture["start"]
    assert capture["open"] and start["complete"] and start["truncated"]
    assert len(start["changes"]) + start["left_out"] == 3001
    numbers = [change["number"] for change in start["changes"]]
    assert numbers[0] == 10 and numbers == sorted(numbers)
    assert _json_size(start["changes"]) <= 100_000 // 20


async def test_an_export_never_passes_its_cap_and_leaves_things_out_in_order() -> None:
    client, clock, unit = await _capturing()
    await _faults(client, clock, unit, 12)
    unit.input_registers[10] = 5
    await _after(client, clock, 10)                   # a capture still taking its reads
    full = _export(client)
    assert not full["captures"]["fault"][0]["start"]["truncated"]
    size = _json_size(full)
    fallback = {"format_version": FORMAT_VERSION, "summary": {"running": True, "omitted": ["everything"], "rules": []},
                "occurrences": {}, "captures": {}, "map": None, "baseline": None}
    for cap in range(size, _json_size(fallback) - 1, -max(1, size // 300)):
        _set_cap(client, cap)
        exported = _export(client)
        assert _json_size(exported) <= cap
        if exported == fallback:
            continue
        firsts = [c["started_at"] for c in exported["captures"]["fault"] if c["kept"] == "first"]
        assert firsts == [c["started_at"] for c in full["captures"]["fault"][:len(firsts)]]
        if len(firsts) < FIRST_KEPT:                  # the first go only where nothing else made room
            assert "latest" not in [c["kept"] for c in exported["captures"]["fault"]]
    _set_cap(client, 10)
    assert _export(client) == fallback
    client.capture.stop()
    client.capture.load(fallback)
    assert _summary(client)["rules"] == []


# ========================================================================= export, load


async def test_an_export_is_plain_json_that_capturing_on_leaves_as_it_was() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    exported = _export(client)
    assert set(exported) == {"format_version", "summary", "occurrences", "captures", "map", "baseline"}
    assert exported["format_version"] == FORMAT_VERSION
    assert json.loads(json.dumps(exported)) == exported
    summary = client.capture.summary()
    assert set(summary) == {"format_version", "summary"}
    assert summary["summary"] == {key: value for key, value in exported["summary"].items()
                                  if key not in ("omitted", "left_out")}
    as_given = json.dumps(exported)
    unit.input_registers[10] = 0
    unit.input_registers[13] = 70
    await _after(client, clock, 30)
    await _after(client, clock, 10)
    assert json.dumps(exported) == as_given
    exported["captures"]["fault"][0]["name"] = "changed by the caller"
    assert _captures(client, "fault")[0]["name"] == "Fault"


async def test_what_was_exported_is_loaded_after_a_restart_with_the_map_and_without_mapping_again() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    unit.input_registers[10] = 0
    await _after(client, clock, 30)
    unit.input_registers[10] = 4
    await _after(client, clock, 10)                   # a second capture, still taking its reads
    saved = json.loads(json.dumps(client.capture.export()))

    restarted, restarted_clock = await _connected(_model(), unit)
    restarted.capture.load(saved)
    assert not restarted.capture.running
    unit.requests.clear()
    restarted.capture.start(CaptureSettings(map_limit=LIMIT))
    assert _summary(restarted)["map"]["state"] == "complete"
    assert await _settle(restarted) == 1             # the new baseline; no mapping
    first, cut_short = _captures(restarted, "fault")
    assert first == _captures(client, "fault")[0]
    assert (cut_short["open"], cut_short["complete"], cut_short["kept"]) == (False, False, "first")
    assert cut_short["reason"] == "cut short: it was still taking its reads when it was saved"
    rule = _rule(restarted, "fault")
    assert (rule["count"], rule["ended"], rule["total_s"]) == (2, 1, 30.0)
    assert len(_export(restarted)["occurrences"]["fault"]) == 2
    unit.input_registers[10] = 0
    await _after(restarted, restarted_clock, 10)
    unit.input_registers[10] = 5
    await _after(restarted, restarted_clock, 10)
    assert len(_captures(restarted, "fault")) == 3


async def test_a_loaded_capture_of_a_rule_kept_among_the_latest_stays_there() -> None:
    client, clock, unit = await _capturing(settings=CaptureSettings(map_limit=LIMIT, captures_per_rule=200))
    for _ in range(FIRST_KEPT + 1):
        unit.input_registers[10] = 3
        await _after(client, clock, 10)
        unit.input_registers[10] = 0
        await _after(client, clock, 30)
    saved = client.capture.export()
    other, _ = await _connected(_model(), _unit())
    other.capture.load(saved)
    assert [c["kept"] for c in _captures(other, "fault")] == ["first"] * FIRST_KEPT + ["latest"]


@pytest.mark.parametrize("data", [
    {},
    {"format_version": "1"},
    {"format_version": True},
    {"format_version": 0},
    {"format_version": 1},
    {"format_version": 1, "summary": {"rules": [{"key": 1}]}, "occurrences": {}, "captures": {}, "map": None},
    {"format_version": 1, "summary": {"rules": "none"}, "occurrences": {}, "captures": {}, "map": None},
    {"format_version": 1, "summary": [], "occurrences": {}, "captures": {}, "map": None},
    {"format_version": 1, "summary": {"rules": []}, "occurrences": {}, "captures": {"x": [{"rule": "y"}]},
     "map": None},
    {"format_version": 1, "summary": {"rules": []}, "occurrences": {}, "captures": {"x": [{"rule": "x",
                                                                                         "started_at": "t"}]},
     "map": None},
    {"format_version": 1, "summary": {"rules": []}, "occurrences": {}, "captures": {},
     "map": {"model": "Bare", "identity": {}, "limit": "40", "mapped_at": "t", "addresses": {}}},
])
async def test_data_that_is_not_an_export_is_refused_and_nothing_is_changed(data: Mapping[str, object]) -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    client.capture.stop()
    before = client.capture.export()
    with pytest.raises(CaptureFormatError):
        client.capture.load(data)
    assert client.capture.export() == before


async def test_an_export_of_a_newer_format_is_refused() -> None:
    client, _ = await _connected(_model(), _unit())
    with pytest.raises(CaptureFormatError, match="format 2"):
        client.capture.load({**client.capture.export(), "format_version": FORMAT_VERSION + 1})


async def test_data_is_loaded_only_while_capture_is_off() -> None:
    client, _, _ = await _capturing()
    with pytest.raises(RuntimeError):
        client.capture.load(client.capture.export())


async def test_a_map_of_another_identity_is_made_again() -> None:
    unit = _unit()
    model = _model(identity=True)
    client, _, _ = await _capturing(model, unit)
    saved = client.capture.export()
    unit.holding_registers[1] = 4
    other, _ = await _connected(model, unit)
    other.capture.load(saved)
    other.capture.start(CaptureSettings(map_limit=LIMIT))
    assert _summary(other)["map"]["state"] == "mapping"
    other.capture.stop()
    other.capture.load(saved)
    other.capture.start(CaptureSettings(map_limit=LIMIT + 1))
    assert _summary(other)["map"]["state"] == "mapping"


# ==================================================================== remap, clear, stop


async def test_the_unit_is_mapped_again_when_its_identity_changes_on_a_new_connection() -> None:
    unit = _unit()
    client, _, _ = await _capturing(_model(identity=True), unit)
    await client.disconnect()
    await client.connect()
    assert _summary(client)["map"]["state"] == "complete"
    await client.disconnect()
    unit.holding_registers[1] = 4
    await client.connect()
    summary = _summary(client)
    assert summary["map"]["state"] == "mapping" and summary["baseline_at"] is None
    await _settle(client)
    assert _export(client)["map"]["identity"] == {"firmware": 4}


async def test_remap_maps_the_unit_again_and_while_off_only_forgets_the_map() -> None:
    client, _, _ = await _capturing()
    client.capture.remap()
    assert _summary(client)["map"]["state"] == "mapping"
    await _settle(client)
    assert _summary(client)["map"]["state"] == "complete"
    client.capture.stop()
    client.capture.remap()
    assert _summary(client)["map"]["state"] == "none"
    assert _export(client)["map"] is None


async def test_a_map_that_keeps_failing_waits_captures_say_why_and_a_new_scan_goes_on_with_it(
        caplog: pytest.LogCaptureFixture) -> None:
    unit = _unit()
    client, clock = await _connected(_model(), unit)
    unit.faults[(FunctionCode.READ_HOLDING_REGISTERS, 20)] = NO_ANSWER
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await _settle(client)
            clock.advance(60)
    summary = _summary(client)
    assert summary["map"]["state"] == "failed" and "no answer" in summary["map"]["error"]
    assert "Mapping Bare for capture failed 3 times in a row" in caplog.text
    assert "it goes on in 30 minutes, or when the unit is connected or scanned again" in caplog.text
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    reason = _captures(client, "fault")[0]["start"]["reason"]
    assert reason.startswith("the unit has no map: mapping it failed, and goes on later")
    unit.requests.clear()
    await client.disconnect()
    await client.connect()                            # still failing: tried again at once
    await _settle(client)
    assert _map_requests(unit) == 1 and _summary(client)["map"]["state"] == "failed"
    del unit.faults[(FunctionCode.READ_HOLDING_REGISTERS, 20)]
    await client.disconnect()
    await client.connect()
    await _settle(client)
    assert _summary(client)["map"]["state"] == "complete" and _summary(client)["map"]["error"] is None


async def test_a_map_that_failed_goes_on_after_a_long_wait_while_the_unit_stays_connected() -> None:
    unit = _unit()
    client, clock = await _connected(_model(), unit)
    unit.faults[(FunctionCode.READ_HOLDING_REGISTERS, 20)] = NO_ANSWER
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    for _ in range(3):
        await _settle(client)
        clock.advance(60)
    assert _summary(client)["map"]["state"] == "failed"
    del unit.faults[(FunctionCode.READ_HOLDING_REGISTERS, 20)]
    unit.requests.clear()
    await _after(client, clock, 1600)
    assert _map_requests(unit) == 0 and _summary(client)["map"]["state"] == "failed"
    await _after(client, clock, 200)
    assert _summary(client)["map"]["state"] == "complete"


async def test_a_map_that_failed_goes_on_when_the_unit_is_reached_again() -> None:
    unit = _unit()
    gateway = SimulatedModbusGateway({1: unit})
    clock = FakeClock(autojump=True)
    model = _model()
    device = ModbusDevice(gateway, unit_id=1, clock=clock, models=[model], timeout_margin=TIMEOUT_MARGIN,
                          reconnect=CircuitBreaker(after=3, retry=Retry(Fixed(30.0), None)))
    client = Client(device, model, offline_after_intervals=OFFLINE_AFTER_INTERVALS, level=Level.DOCUMENTED,
                    clock=clock)
    await client.connect()
    unit.faults[(FunctionCode.READ_HOLDING_REGISTERS, 20)] = NO_ANSWER
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    for _ in range(3):
        await _settle(client)
        clock.advance(60)
    assert _summary(client)["map"]["state"] == "failed"
    del unit.faults[(FunctionCode.READ_HOLDING_REGISTERS, 20)]
    gateway.link_down = True                          # a router restarting
    for _ in range(OFFLINE_AFTER_INTERVALS + 1):
        await _after(client, clock, 10)
    assert client.status(Status.CONNECTED).value is False
    gateway.link_down = False
    await _after(client, clock, 30)
    assert client.status(Status.CONNECTED).value is True
    await _after(client, clock, 10)
    assert _summary(client)["map"]["state"] == "complete"


async def test_a_map_request_that_fails_once_is_sent_again_later() -> None:
    unit = _unit()
    client, clock = await _connected(_model(), unit)
    unit.faults[(FunctionCode.READ_HOLDING_REGISTERS, 20)] = NO_ANSWER
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    await _settle(client)
    del unit.faults[(FunctionCode.READ_HOLDING_REGISTERS, 20)]
    assert client.seconds_until_next_poll() == 10
    await _after(client, clock, 60)
    assert _summary(client)["map"]["state"] == "complete"


async def test_clear_forgets_what_was_captured_and_while_off_the_map_too() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    client.capture.clear()
    exported = _export(client)
    assert exported["captures"] == {"fault": [], SETTINGS_CHANGED: []}
    assert exported["occurrences"] == {"fault": [], SETTINGS_CHANGED: []}
    assert [rule["count"] for rule in exported["summary"]["rules"]] == [0, 0]
    assert exported["map"] is not None
    unit.input_registers[10] = 0
    await _after(client, clock, 30)
    assert _captures(client, "fault") == []           # the open capture went with it
    client.capture.stop()
    client.capture.clear()
    assert _export(client)["map"] is None and _export(client)["baseline"] is None


async def test_stop_keeps_a_capture_taking_its_reads_as_cut_short_and_stops_polling_for_rules() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    client.capture.stop()
    client.capture.stop()
    assert not client.capture.running and client.capture.due_at() is None
    [capture] = _captures(client, "fault")
    assert not capture["open"] and not capture["complete"]
    assert capture["reason"] == "capture was turned off before its reads were taken"
    unit.requests.clear()
    await _after(client, clock, 60)
    assert unit.requests == []
    assert _summary(client)["running"] is False


async def test_capture_starts_only_on_a_scanned_unit() -> None:
    model = _model()
    unit = _unit()
    device = ModbusDevice(SimulatedModbusGateway({1: unit}), unit_id=1, clock=FakeClock(), reconnect=NEVER_AGAIN,
                          models=[model], timeout_margin=TIMEOUT_MARGIN)
    client = Client(device, model, offline_after_intervals=OFFLINE_AFTER_INTERVALS, level=Level.DOCUMENTED)
    with pytest.raises(NotConnectedError):
        client.capture.start()
    with pytest.raises(NotConnectedError):
        client.capture.rules
    assert not client.capture.running


async def test_a_listener_is_told_of_each_change_and_one_that_raises_is_logged(
        caplog: pytest.LogCaptureFixture) -> None:
    unit = _unit()
    client, clock = await _connected(_model(), unit)
    told: list[int] = []

    def broken() -> None:
        raise RuntimeError("broken")

    unsubscribe = client.capture.subscribe(lambda: told.append(1))
    client.capture.subscribe(broken)
    with caplog.at_level(logging.ERROR):
        client.capture.start(CaptureSettings(map_limit=LIMIT))
    assert told == [1] and "A capture listener failed" in caplog.text
    await _settle(client)
    count = len(told)
    await _after(client, clock, 10)
    assert len(told) == count                        # nothing changed
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    assert len(told) == count + 1
    unsubscribe()
    unsubscribe()
    client.capture.clear()
    assert len(told) == count + 1


async def test_a_setting_the_unit_no_longer_has_is_no_longer_watched() -> None:
    client, clock, unit = await _capturing()
    del unit.holding_registers[5]
    await _after(client, clock, 60)
    assert not client.has(SETPOINT)
    assert [rule.key for rule in client.capture.rules] == ["fault"]
    assert _rule(client, SETTINGS_CHANGED)["active"] is False


async def test_rules_no_longer_enabled_are_no_longer_checked() -> None:
    model = _model([FAULT_RULE, CaptureRule("code", "Code", Changed(FAULT))])
    client, clock, unit = await _capturing(model)
    client.capture.start(CaptureSettings(map_limit=LIMIT, enabled_rules=frozenset({SETTINGS_CHANGED})))
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    await _after(client, clock, 10)
    assert _rule(client, "fault")["count"] == 0 and _rule(client, "code")["count"] == 0
    unit.input_registers[10] = 0
    await _after(client, clock, 10)
    assert _rule(client, "code")["count"] == 1 and _rule(client, "fault")["count"] == 0


# ============================================================================== rules


class Mode(IntEnum):
    OFF = 0
    HEAT = 1


@pytest.mark.parametrize(("condition", "values", "holds", "described"), [
    (Equals(FAULT, 0), {FAULT: 0}, True, "fault_code == 0"),
    (Equals(UNKNOWN, 0), {UNKNOWN: 1}, False, "input 30 == 0"),
    (Equals(FAULT, 0), {}, False, "fault_code == 0"),
    (NotEquals(FAULT, 0), {FAULT: 2}, True, "fault_code != 0"),
    (NotEquals(FAULT, 0), {}, False, "fault_code != 0"),
    (In(Key("mode", Mode), [Mode.HEAT, Mode.OFF]), {"mode": Mode.OFF}, True, "mode in (Mode.HEAT, Mode.OFF)"),
    (In(Key("name", str), ["a"]), {"name": "b"}, False, "name in ('a')"),
    (Above(TEMP, 30), {TEMP: 30.5}, True, "temperature > 30"),
    (Above(TEMP, 30), {TEMP: True}, False, "temperature > 30"),
    (Below(TEMP, 5.5), {TEMP: 5}, True, "temperature < 5.5"),
    (Below(TEMP, 5.5), {TEMP: "cold"}, False, "temperature < 5.5"),
    (All(Equals(FAULT, 0), Equals(PUMP, True)), {FAULT: 0, PUMP: True}, True, "(fault_code == 0 and pump == True)"),
    (All(Equals(FAULT, 0), Equals(PUMP, True)), {FAULT: 0, PUMP: False}, False, "(fault_code == 0 and pump == True)"),
    (AnyOf(Equals(FAULT, 1), Equals(FAULT, 2)), {FAULT: 2}, True, "(fault_code == 1 or fault_code == 2)"),
    (AnyOf(Equals(FAULT, 1), Equals(FAULT, 2)), {FAULT: 3}, False, "(fault_code == 1 or fault_code == 2)"),
    (Not(Equals(FAULT, 0)), {FAULT: 0}, False, "not fault_code == 0"),
])
def test_a_condition_holds_and_reads_as_it_says(condition: Condition, values: Mapping[ConditionKey, object],
                                                 holds: bool, described: str) -> None:
    assert condition.holds(values) is holds
    assert condition.describe() == described


def test_a_condition_names_every_value_it_reads() -> None:
    condition = All(Equals(FAULT, 0), AnyOf(Above(TEMP, 1), Not(Below(UNKNOWN, 2))), In(PUMP, [True]),
                    NotEquals(SETPOINT, 1))
    assert condition.keys() == {FAULT, TEMP, UNKNOWN, PUMP, SETPOINT}
    assert Changed(FAULT, UNKNOWN).keys() == {FAULT, UNKNOWN}
    assert Changed(FAULT, UNKNOWN).describe() == "changed(fault_code, input 30)"
    assert CaptureRule("r", "R", Changed(FAULT)).keys() == {FAULT}


def test_a_condition_refuses_what_it_cannot_test() -> None:
    with pytest.raises(ValueError):
        In(FAULT, [])
    for threshold in (math.nan, math.inf, True, "1"):
        with pytest.raises(ValueError):
            Above(TEMP, cast(float, threshold))
        with pytest.raises(ValueError):
            Below(TEMP, cast(float, threshold))
    for kind in (All, AnyOf):
        with pytest.raises(ValueError):
            kind()
        with pytest.raises(TypeError, match="Changed"):
            kind(cast(Condition, Changed(FAULT)))
        with pytest.raises(TypeError, match="not a Condition"):
            kind(cast(Condition, "fault_code"))
    with pytest.raises(TypeError):
        Not(cast(Condition, 1))
    with pytest.raises(ValueError):
        Changed()
    with pytest.raises(ValueError, match="twice"):
        Changed(FAULT, FAULT)


@pytest.mark.parametrize(("make", "error"), [
    (lambda: CaptureRule("", "Name", Equals(FAULT, 0)), ValueError),
    (lambda: CaptureRule(" key", "Name", Equals(FAULT, 0)), ValueError),
    (lambda: CaptureRule("key", "", Equals(FAULT, 0)), ValueError),
    (lambda: CaptureRule("key", "Name", cast(Condition, "fault")), TypeError),
    (lambda: CaptureRule("key", "Name", Equals(FAULT, 0), follow_up_s=0), ValueError),
    (lambda: CaptureRule("key", "Name", Equals(FAULT, 0), follow_up_s=cast(int, 1.5)), TypeError),
    (lambda: CaptureRule("key", "Name", Equals(FAULT, 0), follow_up_s=cast(int, True)), TypeError),
])
def test_a_rule_refuses_what_it_cannot_be(make: Callable[[], CaptureRule], error: type[Exception]) -> None:
    with pytest.raises(error):
        make()


def test_a_rule_follows_up_after_two_minutes_unless_it_says_otherwise() -> None:
    assert CaptureRule("key", "Name", Equals(FAULT, 0)).follow_up_s == 120


def test_a_model_refuses_rules_it_cannot_give_their_values() -> None:
    rules = [
        CaptureRule(SETTINGS_CHANGED, "Mine", Equals(FAULT, 0)),
        CaptureRule("twice", "Twice", Equals(FAULT, 0)),
        CaptureRule("twice", "Twice", Equals(FAULT, 0)),
        CaptureRule("unknown", "Unknown", Equals(Key("nothing", int), 0)),
        CaptureRule("secret", "Secret", Equals(PASSWORD, 0)),
        CaptureRule("secret_raw", "Secret", Equals(RawAddress("holding", 7), 0)),
        CaptureRule("space", "Space", Equals(RawAddress("coil", 1), 0)),
        CaptureRule("number", "Number", Equals(RawAddress("input", 70_000), 0)),
        CaptureRule("write_only", "Write only", Equals(Key("command", int), 0)),
    ]
    command = Point(Key("command", int), write=HoldingRegister(9))
    with pytest.raises(ModelError) as raised:
        _with_rules(modbus_model([Section([*_points(), command])]), rules)
    assert str(raised.value).splitlines()[1:] == [
        "  - capture rule 'settings_changed': the key is the built-in rule's",
        "  - capture rule 'twice' is given twice",
        "  - capture rule 'unknown' reads 'nothing', which no readable point of the model has",
        "  - capture rule 'secret' reads 'password', which is secret",
        "  - capture rule 'secret_raw' reads holding 7, where a secret point is",
        "  - capture rule 'space' reads coil 1, a space the model does not map",
        "  - capture rule 'number' reads input 70000, a number its space has no address for",
        "  - capture rule 'write_only' reads 'command', which no readable point of the model has",
    ]


def test_a_model_captures_by_no_rule_of_its_own_unless_it_declares_some() -> None:
    assert modbus_model().capture_rules == ()
    assert _model([FAULT_RULE]).capture_rules == (FAULT_RULE,)


def test_a_subclass_of_a_model_may_add_a_field_without_a_default() -> None:
    @dataclass(frozen=True)
    class Labelled(ModbusModel):
        label: str

    base = modbus_model([Section(_points())])
    labelled = Labelled(base.name, base.manufacturer, base.sections, "label", poll_intervals=base.poll_intervals,
                        read_back_after=base.read_back_after, write_retry=base.write_retry,
                        scan_check=base.scan_check, identity_points=base.identity_points, scan_steps=base.scan_steps,
                        numbering=base.numbering, max_registers=base.max_registers, max_bits=base.max_bits,
                        single_write=base.single_write, bit_write=base.bit_write, busy=base.busy,
                        answers_within=base.answers_within, capture_rules=[FAULT_RULE])
    assert (labelled.label, labelled.capture_rules) == ("label", (FAULT_RULE,))


@pytest.mark.parametrize("settings", [
    {"captures_per_rule": 9}, {"captures_per_rule": 201}, {"max_bytes": 99_999}, {"map_limit": 0},
    {"raw_deadband": -1}, {"raw_deadband": 0x10000},
])
def test_settings_refuse_what_is_out_of_range(settings: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        CaptureSettings(**cast(dict[str, Any], settings))


def test_settings_default_to_fifty_captures_a_rule_ten_megabytes_and_every_rule() -> None:
    settings = CaptureSettings(enabled_rules=cast(frozenset[str], {"a"}))
    assert settings.enabled_rules == frozenset({"a"})
    assert CaptureSettings().as_plain() == {"captures_per_rule": 50, "max_bytes": 10_000_000, "enabled_rules": None,
                                            "map_limit": 0x10000, "raw_deadband": 0}


async def test_a_capture_whose_rule_is_turned_off_is_kept_as_cut_short() -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    await _after(client, clock, 10)
    client.capture.start(CaptureSettings(map_limit=LIMIT, enabled_rules=frozenset({SETTINGS_CHANGED})))
    [capture] = _captures(client, "fault")
    assert not capture["open"] and capture["reason"] == "its rule was turned off before its reads were taken"
    assert client.capture.due_at() is not None and _rule(client, "fault")["open"] == 0


async def test_changed_waits_for_a_value_it_can_go_by() -> None:
    model = _model([CaptureRule("code", "Code", Changed(FAULT, UNKNOWN), follow_up_s=1)])
    client, clock, unit = await _capturing(model)
    unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 10)] = NO_ANSWER
    unit.input_registers[30] = 7
    await _after(client, clock, 10)
    assert _captures(client, "code")[0]["changed"] == [{"key": "input 30", "old": 100, "new": 7}]


async def test_one_capture_per_rule_is_kept_with_ten_and_the_latest_go_at_once() -> None:
    client, clock, unit = await _capturing(settings=CaptureSettings(map_limit=LIMIT, captures_per_rule=12))
    for _ in range(12):
        unit.input_registers[10] = 3
        await _after(client, clock, 10)
        unit.input_registers[10] = 0
        await _after(client, clock, 30)
    client.capture.start(CaptureSettings(map_limit=LIMIT, captures_per_rule=10))
    assert [c["kept"] for c in _captures(client, "fault")] == ["first"] * FIRST_KEPT


def test_a_value_is_kept_as_json_holds_it() -> None:
    assert [_plain(value) for value in (Mode.HEAT, math.nan, -math.inf, 1.5, date(2026, 1, 2),
                                        datetime(2026, 1, 2, 3, 4), time(5, 6), "text", None)] == [
        "HEAT", "nan", "-inf", 1.5, "2026-01-02", "2026-01-02T03:04:00", "05:06:00", "text", None]


def test_a_point_reads_nothing_from_a_snapshot_that_lacks_one_of_its_registers() -> None:
    point = Point(Key("energy", int), read=InputRegister(20), data_type=DataType.UINT32, poll_rate=PollRate.FAST)
    taken = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert _decoded(point, Snapshot(taken, {RawAddress("input", 20): 1}, ())) is None
    assert _decoded(point, Snapshot(taken, {RawAddress("input", 20): 1, RawAddress("input", 21): 2}, ())) == 65538


def test_only_a_measurement_moving_less_than_its_deadband_is_within_it() -> None:
    measured = Point(TEMP, read=InputRegister(11), deadband=0.5, poll_rate=PollRate.FAST)
    setting = Point(TEMP, read=HoldingRegister(11), write=HoldingRegister(11), deadband=0.5, poll_rate=PollRate.FAST)
    assert _within_deadband(measured, 21.0, 21.4)
    assert not _within_deadband(measured, 21.0, 21.5)
    assert not _within_deadband(measured, None, 21.0)
    assert not _within_deadband(measured, True, 1)
    assert not _within_deadband(setting, 21.0, 21.4)


def test_raw_points_refuse_a_space_the_model_does_not_map() -> None:
    with pytest.raises(ValueError, match="maps no space 'coil'"):
        raw_points(_model(), [RawAddress("coil", 1)])


async def test_a_loaded_counter_that_is_not_a_number_is_refused() -> None:
    client, _, _ = await _capturing()
    client.capture.stop()
    data = _export(client)
    data["summary"]["rules"][0]["total_s"] = "1"
    with pytest.raises(CaptureFormatError, match="expected a number"):
        client.capture.load(data)


async def test_a_micro_nabto_unit_is_captured_in_both_its_spaces() -> None:
    code = Key("code", int)
    base = micro_nabto_model([Section([Point(code, read=DatapointRegister(3), poll_rate=PollRate.FAST)])])
    model = MicroNabtoModel(base.name, base.manufacturer, base.sections, poll_intervals=base.poll_intervals,
                            read_back_after=base.read_back_after, write_retry=base.write_retry,
                            scan_check=base.scan_check, identity_points=base.identity_points,
                            scan_steps=base.scan_steps, max_registers=base.max_registers,
                            answer_wait=base.answer_wait, later_answer_wait=base.later_answer_wait,
                            zeros=base.zeros, write_taken=base.write_taken,
                            capture_rules=[CaptureRule("code", "Code", NotEquals(code, 0))])
    async with SimulatedMicroNabtoDevice(emails=frozenset({EMAIL}), datapoint_registers={(0, 3): 0, (0, 9): 4},
                                         setpoint_registers={(0, 5): 59}) as simulated:
        host, port = simulated.address
        device = MicroNabtoDevice(MicroNabtoConnection(EMAIL, host=host, port=port, timeout=0.05, retries=1,
                                                       answer_wait=0.5, reconnect=HANDSHAKE_NEVER_AGAIN,
                                                       session_idle=12.0, rediscovery_timeout=0.1,
                                                       rediscovery_resend=0.5),
                                  models=[model], owns_connection=True)
        client = Client(device, model, offline_after_intervals=OFFLINE_AFTER_INTERVALS, level=Level.DOCUMENTED,
                        read_only=True)
        await client.connect()
        client.capture.start(CaptureSettings(map_limit=12))
        await _settle(client)
        simulated.datapoint_registers[(0, 3)] = 2
        simulated.setpoint_registers[(0, 5)] = 60
        await client.refresh([code])
        [capture] = _captures(client, "code")
        await client.disconnect()
    assert _export(client)["map"]["addresses"] == {"datapoint": [[3, 3], [9, 9]], "setpoint": [[5, 5]]}
    assert _changes(capture["start"]) == {("datapoint", 3): (0, 2, [{"key": "code", "old": 0, "new": 2}]),
                                          ("setpoint", 5): (59, 60, [])}


# ===================================================== what the consumer does during a read


def _during_next_read(client: Client, monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]) -> None:
    """Make `action` happen while capture's next read of raw registers is under way."""
    device = client._device
    original = device.read

    async def read(points: Sequence[Point[Any]]) -> Mapping[str, ReadResult]:
        if all(re.fullmatch(r"(input|holding)_\d+", point.key) for point in points):
            monkeypatch.setattr(device, "read", original)
            action()
        return await original(points)
    monkeypatch.setattr(device, "read", read)


async def test_turning_capture_off_during_a_full_read_keeps_its_capture_as_cut_short(monkeypatch: pytest.MonkeyPatch) -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    _during_next_read(client, monkeypatch, client.capture.stop)
    await _after(client, clock, 10)
    [capture] = _captures(client, "fault")
    assert capture["start"] is None and capture["reason"] == "capture was turned off before its reads were taken"


async def test_clearing_during_a_full_read_keeps_nothing_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    client, clock, unit = await _capturing()
    unit.input_registers[10] = 3
    _during_next_read(client, monkeypatch, client.capture.clear)
    await _after(client, clock, 10)
    assert _captures(client, "fault") == [] and client.capture.running


async def test_mapping_again_during_a_read_of_the_map_begins_it_afresh(monkeypatch: pytest.MonkeyPatch) -> None:
    unit = _unit()
    client, _ = await _connected(_model(), unit)
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    await client.poll()
    _during_next_read(client, monkeypatch, client.capture.remap)
    await client.poll()
    await _settle(client)
    assert _summary(client)["map"]["state"] == "complete"


async def test_turning_capture_off_during_a_read_of_the_map_that_fails_leaves_it_off(monkeypatch: pytest.MonkeyPatch) -> None:
    unit = _unit()
    client, _ = await _connected(_model(), unit)
    unit.faults[(FunctionCode.READ_INPUT_REGISTERS, 0)] = NO_ANSWER
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    _during_next_read(client, monkeypatch, client.capture.stop)
    await client.poll()
    summary = _summary(client)
    assert not client.capture.running and summary["map"] == {"state": "none", "addresses": 0, "mapped_at": None,
                                                             "error": None}


async def test_a_rule_turned_off_or_capture_turned_off_during_a_read_of_its_registers_takes_nothing_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model([CaptureRule("raw", "Raw", Equals(UNKNOWN, 0))])
    client, clock, unit = await _capturing(model)
    unit.input_registers[30] = 0
    _during_next_read(client, monkeypatch, lambda: client.capture.start(
        CaptureSettings(map_limit=LIMIT, enabled_rules=frozenset({SETTINGS_CHANGED}))))
    await _after(client, clock, 10)
    assert _rule(client, "raw")["count"] == 0
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    await _settle(client)
    _during_next_read(client, monkeypatch, client.capture.stop)
    await _after(client, clock, 10)
    assert _rule(client, "raw")["count"] == 0


async def test_run_takes_the_follow_up_when_it_is_due_by_the_plan_it_sleeps_by() -> None:
    unit = _unit()
    model = _model([CaptureRule("fault", "Fault", NotEquals(FAULT, 0), follow_up_s=5)])
    clock = FakeClock()
    device = ModbusDevice(SimulatedModbusGateway({1: unit}), unit_id=1, clock=clock, reconnect=NEVER_AGAIN,
                          models=[model], timeout_margin=TIMEOUT_MARGIN)
    client = Client(device, model, offline_after_intervals=OFFLINE_AFTER_INTERVALS, level=Level.DOCUMENTED,
                    clock=clock)
    await client.connect()
    client.capture.start(CaptureSettings(map_limit=LIMIT))
    running = asyncio.create_task(client.run())
    for _ in range(1000):
        await asyncio.sleep(0)
        if _summary(client)["baseline_at"] is not None and clock.sleeps and clock.sleeps[-1]:
            break
    assert set(clock.sleeps[:-1]) == {0.0} and clock.sleeps[-1] == 10.0  # mapped without waiting
    assert clock.monotonic() == 1000.0
    unit.input_registers[10] = 3
    clock.advance(10)
    for _ in range(50):
        await asyncio.sleep(0)
    assert clock.sleeps[-1] == 5.0                                         # the follow-up is next
    unit.input_registers[13] = 70
    clock.advance(5)
    for _ in range(50):
        await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    [capture] = _captures(client, "fault")
    assert _changes(capture["follow_up"]) == {("input", 13): (7, 70, [])}
