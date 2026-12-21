"""Capture: when a rule's condition comes to hold, every mapped register of the unit is read, and
what changed is kept, with a read a little later and one when the condition ends."""
from __future__ import annotations

import heapq
import json
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import Enum
from typing import Any, cast

from event_connect import (
    CannotConnectError,
    Clock,
    DataValue,
    NotConnectedError,
    Quality,
    RawAddress,
    Snapshot,
    difference,
)

from ._conversion import decode
from ._device import Outcome, ReadResult
from ._mapping import Mapper, raw_points
from ._model import ResolvedModel, declared_points
from ._point import Access, Point
from ._rules import SETTINGS_CHANGED, CaptureRule, Changed, Condition, ConditionKey

_LOGGER = logging.getLogger(__name__)

FORMAT_VERSION = 1
"""The version of the data `export()` gives; raised whenever what it holds changes meaning."""

FIRST_KEPT = 10
"""Captures of each rule kept from the first on, however many come after them."""

_RETRY_AFTER = 60.0  # guess
"""Seconds before a mapping request, or the first full read after a map, that failed is tried
again."""

_MAP_TRIES = 3
"""Times in a row a mapping request may fail before the map waits `_MAP_BACK_OFF`."""

_MAP_BACK_OFF = 1800.0  # guess
"""Seconds a map waits after `_MAP_TRIES` failed requests in a row before it is tried again,
unless the unit is connected again or scanned again sooner."""

_READ_SHARE = 20
"""A read keeps the changes, the lowest address first, that fit in this share of `max_bytes`."""

_SLACK = 64
"""Bytes an export allows for the counts in its summary that leaving things out changes."""

_SEPARATORS = (",", ":")
"""The size cap counts JSON written without spaces."""

type CaptureListener = Callable[[], None]
"""Called after what `export()` gives has changed."""

type _Plain = dict[str, object]


class CaptureFormatError(ValueError):
    """Data to load is not of a format this version reads: malformed, or of a newer version."""


@dataclass(frozen=True, kw_only=True)
class CaptureSettings:
    """How much capture keeps, and what it maps.

    Raises:
        ValueError: a value outside its range.
    """
    captures_per_rule: int = 50
    """Captures kept of each rule: the first `FIRST_KEPT` and the latest after them; 10 to 200.
    A rule of `Changed` keeps the latest of each value apart."""
    max_bytes: int = 10_000_000
    """The most `export()` gives, as JSON without spaces in UTF-8; at least 100,000."""
    enabled_rules: frozenset[str] | None = None
    """The keys of the rules to capture by; None for every rule. A key no rule has is ignored."""
    map_limit: int = 0x10000
    """How many numbers of each address space are mapped from its lowest, at least: the whole
    space by default."""
    raw_deadband: int = 0
    """A change of a register no point describes is kept when it is at least this many raw
    counts; 0 keeps every change."""

    def __post_init__(self) -> None:
        if self.enabled_rules is not None:
            object.__setattr__(self, "enabled_rules", frozenset(self.enabled_rules))
        if not 10 <= self.captures_per_rule <= 200:
            raise ValueError(f"captures_per_rule is 10 to 200, got {self.captures_per_rule}")
        if self.max_bytes < 100_000:
            raise ValueError(f"max_bytes is at least 100000, got {self.max_bytes}")
        if self.map_limit < 1:
            raise ValueError(f"map_limit is at least 1, got {self.map_limit}")
        if not 0 <= self.raw_deadband <= 0xFFFF:
            raise ValueError(f"raw_deadband is 0 to 65535, got {self.raw_deadband}")

    def as_plain(self) -> _Plain:
        """The settings as plain data."""
        return {"captures_per_rule": self.captures_per_rule, "max_bytes": self.max_bytes,
                "enabled_rules": None if self.enabled_rules is None else sorted(self.enabled_rules),
                "map_limit": self.map_limit, "raw_deadband": self.raw_deadband}


@dataclass(frozen=True)
class _Map:
    """The registers of a unit that answered when it was mapped."""
    model: str
    identity: _Plain
    limit: int
    mapped_at: str
    addresses: frozenset[RawAddress]

    @property
    def made_for(self) -> tuple[str, _Plain, int]:
        """The model, identity and limit it was made for."""
        return (self.model, self.identity, self.limit)

    def as_plain(self) -> _Plain:
        runs: dict[str, list[list[int]]] = {}
        for address in sorted(self.addresses):
            spans = runs.setdefault(address.space, [])
            if spans and spans[-1][1] == address.number - 1:
                spans[-1][1] = address.number
            else:
                spans.append([address.number, address.number])
        return {"model": self.model, "identity": dict(self.identity), "limit": self.limit,
                "mapped_at": self.mapped_at, "addresses": runs}


@dataclass
class _Kept:
    """A finished capture as it is kept."""
    number: int
    """Its place among every capture taken, the oldest lowest."""
    record: _Plain
    size: int
    """Bytes of `record` as JSON."""
    bucket: str
    """What it is kept apart by within its rule: the value a `Changed` saw; empty for any other."""


@dataclass
class _RuleData:
    """What is kept of one rule: its counters, occurrences and captures."""
    key: str
    name: str
    condition: str
    follow_up_s: int
    count: int = 0
    ended: int = 0
    total_s: float = 0.0
    longest_s: float | None = None
    first_at: str | None = None
    last_at: str | None = None
    dropped: int = 0
    """Captures taken but no longer kept."""
    occurrences_dropped: int = 0
    occurrence_bytes: int = 0
    """Bytes of `occurrences` as JSON."""
    first: list[_Kept] = field(default_factory=list[_Kept])
    latest: dict[str, deque[_Kept]] = field(default_factory=dict[str, deque[_Kept]])
    occurrences: deque[_Plain] = field(default_factory=deque[_Plain])

    def kept(self) -> list[_Kept]:
        """Every capture kept, the oldest first."""
        return sorted([*self.first, *(kept for window in self.latest.values() for kept in window)],
                      key=lambda kept: kept.number)

    def summary(self, active: bool, open_captures: int) -> _Plain:
        return {"key": self.key, "name": self.name, "condition": self.condition, "follow_up_s": self.follow_up_s,
                "active": active, "count": self.count, "ended": self.ended, "total_s": round(self.total_s, 3),
                "longest_s": self.longest_s, "first_at": self.first_at, "last_at": self.last_at,
                "kept": len(self.kept()), "dropped": self.dropped, "open": open_captures,
                "occurrences_dropped": self.occurrences_dropped}


@dataclass
class _Open:
    """A capture still taking its reads."""
    rule: CaptureRule
    number: int
    started: float
    """Monotonic seconds."""
    started_at: str
    identity: _Plain
    occurrence: _Plain
    changed: list[_Plain] | None
    """What a `Changed` saw change; None for any other rule."""
    bucket: str
    follow_up_due: float | None
    """Monotonic seconds; None once the follow-up is read."""
    awaiting_end: bool
    """Whether its condition still holds."""
    start_pending: bool = True
    end_pending: bool = False
    start_snapshot: Snapshot | None = None
    ended_at: str | None = None
    duration_s: float | None = None
    start: _Plain | None = None
    follow_up: _Plain | None = None
    end: _Plain | None = None

    @property
    def finished(self) -> bool:
        return self.follow_up_due is None and not self.awaiting_end and not self.end_pending

    def as_plain(self, *, still_open: bool, reason: str | None = None) -> _Plain:
        """The capture as plain data; `reason` says why it was cut short."""
        reads = [read for read in (self.start, self.follow_up, self.end) if read is not None]
        expected = 2 if isinstance(self.rule.condition, Changed) else 3
        complete = reason is None and len(reads) == expected and all(read["complete"] for read in reads)
        return {"rule": self.rule.key, "name": self.rule.name, "condition": self.rule.condition.describe(),
                "kept": None, "open": still_open, "value": self.bucket or None,
                "changed": self.changed, "started_at": self.started_at, "ended_at": self.ended_at,
                "duration_s": self.duration_s, "identity": self.identity, "complete": complete, "reason": reason,
                "start": self.start, "follow_up": self.follow_up, "end": self.end}


@dataclass(frozen=True)
class _Candidate:
    """Something an export may leave out."""
    kind: str
    """"capture", "occurrence", "baseline" or "map"."""
    rule: str
    """The key of the rule it is of; empty for the baseline and the map."""
    ref: int
    """A capture's number; the `id` of an occurrence; 0 for the baseline and the map."""
    size: int
    """About the bytes leaving it out saves."""


@dataclass
class _Parts:
    """What one export is made of, made once for it."""
    summary: _Plain
    open: dict[int, _Plain]
    """Each capture still taking its reads, by its number."""
    baseline: _Plain | None
    map: _Plain | None
    sizes: dict[tuple[str, int], int] = field(default_factory=dict[tuple[str, int], int])

    def size(self, key: tuple[str, int], plain: _Plain) -> int:
        """Bytes of `plain` as JSON, and of the comma before it, worked out once."""
        found = self.sizes.get(key)
        if found is None:
            found = self.sizes[key] = _size(plain) + 1
        return found


def _select(candidates: Sequence[_Candidate], need: int) -> tuple[list[_Candidate], bool]:
    """What of `candidates`, given in the order they are left out, to leave out to save `need`
    bytes: each is kept, the last first, while what is kept still leaves `need` saved; and whether
    that is all of them."""
    room = sum(candidate.size for candidate in candidates) - need
    out: list[_Candidate] = []
    for candidate in reversed(candidates):
        if candidate.size <= room:
            room -= candidate.size
        else:
            out.append(candidate)
    return out, len(out) == len(candidates)


Read = Callable[[Sequence[Point[Any]]], Awaitable[Mapping[str, ReadResult]]]
"""Reads points through the device, as the client does."""


class Capture:
    """Capture of one client's unit: off until `start()`, and nothing of it runs while off.

    While on, the unit is mapped once, at low priority: one read of the map a polling pass, after
    the pass's own reads. Each rule is checked against the values polling reads; when its condition
    comes to hold, every mapped register is read at once, and again `follow_up_s` later and when
    the condition no longer holds, and what changed is kept. The API is provisional.
    """

    def __init__(self, *, clock: Clock, resolved: Callable[[], ResolvedModel | None],
                 values: Mapping[str, DataValue[Any]], available: Callable[[str], bool], read: Read,
                 poll: Callable[[frozenset[str]], None], wake: Callable[[], None]) -> None:
        """Args:
            resolved: the unit's model as last scanned; None before the first scan.
            values: the client's current value of each key, as it changes.
            available: whether the unit has a key.
            read: reads points through the device, without publishing what it reads.
            poll: asks that the keys given be polled, in place of those asked for before.
            wake: tells the host that something may be due sooner than it planned for.
        """
        self._clock = clock
        self._resolved = resolved
        self._values = values
        self._available = available
        self._read = read
        self._poll = poll
        self._wake = wake
        self._settings = CaptureSettings()
        self._running = False
        self._listeners: list[CaptureListener] = []
        self._data: dict[str, _RuleData] = {}
        self._map: _Map | None = None
        self._latest: Snapshot | None = None
        """The latest full read of every mapped register."""
        self._number = 0
        # What runs while on; nothing of it is exported.
        self._active: dict[str, CaptureRule] = {}
        self._states: dict[str, bool] = {}
        self._last: dict[str, dict[ConditionKey, object]] = {}
        self._open: list[_Open] = []
        self._open_by_rule: dict[str, _Open] = {}
        self._mapper: Mapper | None = None
        self._mapping_for: tuple[str, _Plain, int] | None = None
        """The model, identity and limit the map under way, or that failed last, is for."""
        self._map_due = 0.0
        self._map_failures = 0
        self._map_error: str | None = None
        self._baseline_due: float | None = None
        self._raw: dict[RawAddress, Point[Any]] = {}
        self._raw_values: dict[RawAddress, int] = {}
        self._raw_due = 0.0
        self._index: dict[RawAddress, list[Point[Any]]] = {}
        self._secret: frozenset[RawAddress] = frozenset()
        self._failing: set[str] = set()
        self._evaluate_due = False
        self._changed = False
        self._epoch = 0
        """Counts what makes a read under way worth nothing: turning off, clearing, mapping again
        and loading."""

    # ============================================================================ the API

    @property
    def running(self) -> bool:
        """Whether capture is on."""
        return self._running

    @property
    def settings(self) -> CaptureSettings:
        """The settings `start()` was given last; the defaults before."""
        return self._settings

    @property
    def rules(self) -> tuple[CaptureRule, ...]:
        """Every rule the unit can be captured by: its model's, then the built-in rule for its
        settings where it has any, whether enabled or not.

        Raises:
            NotConnectedError: the device has not been scanned.
        """
        resolved = self._require_model()
        settings = [point.key for point in resolved.points.values()
                    if point.readable and point.writable and not point.secret and self._available(point.key)]
        built_in = (CaptureRule(SETTINGS_CHANGED, "Settings changed", Changed(*settings)),) if settings else ()
        return (*resolved.model.capture_rules, *built_in)

    def start(self, settings: CaptureSettings | None = None) -> None:
        """Turn capture on with `settings`, or the defaults; called again while on, apply new
        settings. The unit is mapped unless the map kept is of this model, identity and limit.

        Raises:
            NotConnectedError: the device has not been scanned.
        """
        self._require_model()
        self._settings = settings or CaptureSettings()
        self._running = True
        self.unit_changed()
        self._trim()
        self._changed = True
        self._notify()
        self._wake()

    def stop(self) -> None:
        """Turn capture off at once: a map under way is given up, a capture still taking its reads
        is kept as cut short, and nothing is read or checked for it any more. What was captured
        stays until `clear()`."""
        if not self._running:
            return
        self._running = False
        self._epoch += 1
        for capture in list(self._open):
            self._store(capture, reason="capture was turned off before its reads were taken")
        self._open.clear()
        self._open_by_rule.clear()
        self._mapper, self._mapping_for = None, None
        self._baseline_due = None
        self._active, self._states, self._last = {}, {}, {}
        self._raw, self._raw_values = {}, {}
        self._evaluate_due = False
        self._poll(frozenset())
        self._changed = True
        self._notify()

    def remap(self) -> None:
        """Map the unit again from the start, and take a new full read after it; while off, only
        forget the map, so that the next `start()` maps it."""
        self._epoch += 1
        self._map = None
        self._latest = None
        self._mapper, self._mapping_for, self._map_error = None, None, None
        if self._running:
            self._begin_map()
        self._changed = True
        self._notify()

    def clear(self) -> None:
        """Forget every capture, counter and occurrence, and the captures still taking their
        reads; while off, the map and the latest full read too."""
        self._epoch += 1
        self._data = {}
        for rule in self._active.values():
            self._rule_data(rule)
        self._open.clear()
        self._open_by_rule.clear()
        if not self._running:
            self._map = None
            self._latest = None
        self._changed = True
        self._notify()

    def subscribe(self, listener: CaptureListener) -> Callable[[], None]:
        """Call `listener` after what `export()` gives has changed, as a cue to save it. Returns
        the unsubscriber."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)
        return unsubscribe

    def summary(self) -> _Plain:
        """What `export()` gives under `format_version` and `summary` alone: the settings, the
        map's state, and each rule's counters; small whatever has been captured."""
        return {"format_version": FORMAT_VERSION, "summary": self._summary()}

    def export(self) -> _Plain:
        """Everything captured, as plain data that JSON can hold and that nothing here changes once
        it is given, no larger than `max_bytes` as JSON without spaces: `format_version`,
        `summary`, `occurrences` of each rule, `captures` of each rule, the `map` and the
        `baseline`, the latest full read.

        To fit, what is held is left out of it, not dropped, in this order: the oldest captures
        kept after each rule's first, the oldest occurrences, the baseline, the map, the newest of
        the captures still taking their reads, and the newest of each rule's first captures. Each
        is given while it fits, the last of that order first, so that something is left out only
        where what comes after it in that order does not leave room for it. The summary's `omitted` names the parts left out, and its
        `left_out` counts the captures and occurrences left out; each rule's counters count what
        is left out as dropped. Should even the summary not fit, only `format_version` and a
        summary of `running`, `omitted: ["everything"]` and no rules are given.
        """
        self._trim()
        cap = self._settings.max_bytes
        parts = self._parts()
        exported = self._exported(parts, ())
        size = _size(exported)
        need = size - cap
        candidates = list(self._candidates(parts)) if size > cap else []
        while size > cap:
            out, everything = _select(candidates, need)
            exported = self._exported(parts, out)
            size = _size(exported)
            if size > cap and everything:
                return {"format_version": FORMAT_VERSION,
                        "summary": {"running": self._running, "omitted": ["everything"], "rules": []},
                        "occurrences": {}, "captures": {}, "map": None, "baseline": None}
            need += size - cap + _SLACK
        return exported

    def load(self, data: Mapping[str, object]) -> None:
        """Take what an `export()` gave, in place of what is held, as after a restart: captures
        still taking their reads then are kept as cut short; the map is kept, and the baseline
        is not, as the unit may have changed since.

        Raises:
            RuntimeError: capture is on.
            CaptureFormatError: `data` is not an export, or one of a newer format.
        """
        if self._running:
            raise RuntimeError("captures are loaded only while capture is off")
        try:
            loaded, captured, found_map = _parse(data)
        except CaptureFormatError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            raise CaptureFormatError(f"the data is not a capture export: {err!r}") from err
        rules = {rule.key: rule for rule in loaded}
        for record in captured:
            if record["rule"] not in rules:
                raise CaptureFormatError(f"a capture of the rule {record['rule']!r}, which the summary lacks")
        self._epoch += 1
        self._data, self._map, self._latest = rules, found_map, None
        for record in sorted(captured, key=lambda record: str(record["started_at"])):
            if record.get("open"):
                record = {**record, "open": False, "complete": False,
                          "reason": "cut short: it was still taking its reads when it was saved"}
            self._number += 1
            self._place(rules[str(record["rule"])], record, self._number, str(record.get("value") or ""),
                        kept=record.get("kept"))

    # ======================================================================= for the client

    def value_stored(self) -> None:
        """Note that a value has changed, so that the rules are checked at the next pass."""
        if self._running:
            self._evaluate_due = True

    def due_at(self) -> float | None:
        """The monotonic time capture has something to do at; None while off or with nothing to do."""
        if not self._running:
            return None
        found: list[float] = []
        if self._evaluate_due:
            found.append(-math.inf)
        if self._raw:
            found.append(self._raw_due)
        found.extend(capture.follow_up_due for capture in self._open if capture.follow_up_due is not None)
        if self._mapper is not None:
            found.append(self._map_due)
        if self._baseline_due is not None:
            found.append(self._baseline_due)
        return min(found) if found else None

    def unit_changed(self, *, scanned: bool = False) -> None:
        """Take in what the unit now is: its rules, the points they read, and the registers its
        points cover; a map of another model, identity or limit is made again. `scanned` says the
        unit was scanned, which a map that failed goes on at once."""
        resolved = self._resolved()
        if not self._running or resolved is None:
            return
        model = resolved.model
        index: dict[RawAddress, list[Point[Any]]] = {}
        for point in resolved.points.values():
            if point.read is not None and not point.secret:
                for address in _covered(point, point.read):
                    index.setdefault(address, []).append(point)
        # Every point the model declares, whatever the identity: a secret register stays secret on
        # a unit whose sections leave its point out.
        secret = {address for point in declared_points(model) if point.secret
                  for side in (point.read, point.write) if side is not None for address in _covered(point, side)}
        self._index, self._secret = index, frozenset(secret)
        enabled = self._settings.enabled_rules
        self._active = {rule.key: rule for rule in self.rules if enabled is None or rule.key in enabled}
        for rule in self._active.values():
            self._rule_data(rule)
        for key in [key for key in self._open_by_rule if key not in self._active]:
            capture = self._open_by_rule.pop(key)
            self._open.remove(capture)
            self._store(capture, reason="its rule was turned off before its reads were taken")
        for key in [key for key in self._states if key not in self._active]:
            del self._states[key]
        for key in [key for key in self._last if key not in self._active]:
            del self._last[key]
        keys = {key for rule in self._active.values() for key in rule.keys()}
        self._raw = raw_points(model, sorted(key for key in keys if isinstance(key, RawAddress)))
        self._raw_values = {address: word for address, word in self._raw_values.items() if address in self._raw}
        self._poll(frozenset(key for key in keys if isinstance(key, str)))
        self._evaluate_due = True
        wanted = (model.name, _plain_identity(resolved), self._settings.map_limit)
        current = self._map
        if current is not None and current.made_for == wanted:
            if self._latest is None and self._baseline_due is None:
                self._baseline_due = self._clock.monotonic()
        elif self._mapping_for == wanted:
            if scanned:
                self.reconnected()
        else:
            if current is not None:
                _LOGGER.info("%s is mapped again for capture: its model, identity or the map's limit changed",
                             model.name)
            self._map, self._latest = None, None
            self._begin_map()
        self._wake()

    def reconnected(self) -> None:
        """Note that the unit is connected again, after it counted as gone: a map that failed goes
        on at once."""
        if self._running and self._mapper is not None and self._map_error is not None:
            self._map_due, self._map_failures = self._clock.monotonic(), 0
            self._wake()

    async def work(self) -> None:
        """Do what is due, after a polling pass's own reads: read the registers the rules name,
        check the rules, take the full reads that are due, and one read of the map."""
        if not self._running:
            return
        now = self._clock.monotonic()
        if self._raw and self._raw_due <= now:
            await self._read_rule_registers()
            if not self._running:
                return
        if self._evaluate_due:
            self._evaluate_due = False
            self._evaluate()
        now = self._clock.monotonic()
        pending = [capture for capture in self._open if capture.start_pending or capture.end_pending
                   or (capture.follow_up_due is not None and capture.follow_up_due <= now)]
        baseline = self._baseline_due is not None and self._baseline_due <= now
        if pending or baseline:
            await self._full_read(pending)
        if self._running and self._mapper is not None and self._map_due <= self._clock.monotonic():
            await self._map_step()
        self._notify()

    # ============================================================================== rules

    def _evaluate(self) -> None:
        for rule in self._active.values():
            try:
                if isinstance(rule.condition, Changed):
                    self._check_changes(rule, rule.condition)
                else:
                    self._check_condition(rule, rule.condition)
            except Exception:
                if rule.key not in self._failing:
                    self._failing.add(rule.key)
                    _LOGGER.exception("The capture rule %r could not be checked; it is skipped while it fails",
                                      rule.key)
            else:
                self._failing.discard(rule.key)

    def _known(self, key: ConditionKey) -> tuple[bool, object]:
        """Whether `key` has a value the rules may go by, and the value: a point's when it is good,
        a raw register's when it was read."""
        if isinstance(key, RawAddress):
            return (key in self._raw_values, self._raw_values.get(key))
        data = self._values.get(key)
        if data is None or data.quality is not Quality.GOOD or not self._available(key):
            return (False, None)
        return (True, data.value)

    def _check_condition(self, rule: CaptureRule, condition: Condition) -> None:
        values: dict[ConditionKey, object] = {}
        for key in condition.keys():
            known, value = self._known(key)
            if not known:
                return                                   # unknown: what held before stands
            values[key] = value
        holds = bool(condition.holds(values))
        before = self._states.get(rule.key)
        self._states[rule.key] = holds
        if before is None or before == holds:
            return
        if holds:
            self._begin(rule, None)
            return
        capture = self._open_by_rule.pop(rule.key, None)
        if capture is not None:
            self._finish(capture)

    def _check_changes(self, rule: CaptureRule, condition: Changed) -> None:
        last = self._last.setdefault(rule.key, {})
        changed: list[_Plain] = []
        for key in condition.watched:
            known, value = self._known(key)
            if not known:
                continue
            if key in last and last[key] != value:
                changed.append({"key": str(key), "old": _plain(last[key]), "new": _plain(value)})
            last[key] = value
        if changed:
            self._begin(rule, changed)

    def _begin(self, rule: CaptureRule, changed: list[_Plain] | None) -> None:
        resolved = self._require_model()
        now = self._clock.monotonic()
        started_at = self._clock.now().isoformat()
        data = self._rule_data(rule)
        data.count += 1
        data.first_at = data.first_at or started_at
        data.last_at = started_at
        occurrence: _Plain = {"started_at": started_at, "duration_s": None}
        data.occurrences.append(occurrence)
        data.occurrence_bytes += _size(occurrence)
        self._number += 1
        bucket = ", ".join(f"{entry['key']}={entry['new']}" for entry in changed) if changed is not None else ""
        capture = _Open(rule=rule, number=self._number, started=now, started_at=started_at,
                        identity=_plain_identity(resolved), occurrence=occurrence, changed=changed, bucket=bucket,
                        follow_up_due=now + rule.follow_up_s, awaiting_end=changed is None)
        self._open.append(capture)
        if changed is None:
            self._open_by_rule[rule.key] = capture
        self._changed = True

    def _finish(self, capture: _Open) -> None:
        """Note that the condition of `capture` no longer holds."""
        duration = round(self._clock.monotonic() - capture.started, 3)
        capture.awaiting_end, capture.end_pending = False, True
        capture.ended_at, capture.duration_s = self._clock.now().isoformat(), duration
        data = self._rule_data(capture.rule)
        before = _size(capture.occurrence)
        capture.occurrence["duration_s"] = duration
        if any(occurrence is capture.occurrence for occurrence in data.occurrences):
            data.occurrence_bytes += _size(capture.occurrence) - before
        data.ended += 1
        data.total_s += duration
        data.longest_s = duration if data.longest_s is None else max(data.longest_s, duration)
        self._changed = True

    def _rule_data(self, rule: CaptureRule) -> _RuleData:
        data = self._data.get(rule.key)
        if data is None:
            data = self._data[rule.key] = _RuleData(rule.key, rule.name, rule.condition.describe(), rule.follow_up_s)
        else:
            data.name, data.condition, data.follow_up_s = rule.name, rule.condition.describe(), rule.follow_up_s
        return data

    # ============================================================================== reads

    async def _read_rule_registers(self) -> None:
        """Read the registers the rules name; one not answered has no value until it is."""
        interval = self._require_model().model.timing.fastest_interval
        self._raw_due = self._clock.monotonic() + (interval if interval is not None else math.inf)
        asked = dict(self._raw)
        answers = await self._read(list(asked.values()))
        for address, point in asked.items():
            if address not in self._raw:
                continue                                 # no rule reads it any more
            answer = answers[point.key]
            if answer.outcome is Outcome.OK:
                if self._raw_values.get(address) != answer.registers[0]:
                    self._evaluate_due = True
                self._raw_values[address] = answer.registers[0]
            elif self._raw_values.pop(address, None) is not None:
                self._evaluate_due = True

    async def _full_read(self, pending: Sequence[_Open]) -> None:
        """Read every mapped register once, for each read of `pending` that is due and for the
        baseline, and keep what changed."""
        snapshot: Snapshot | None = None
        reason: str | None = None
        current = self._map
        if current is None:
            reason = ("the unit has no map yet: it is being mapped" if self._map_error is None
                      else f"the unit has no map: mapping it failed, and goes on later: {self._map_error}")
        else:
            epoch = self._epoch
            mapper = Mapper(self._require_model().model, self._read, self._clock.sleep)
            try:
                await mapper.reread(sorted(current.addresses))
            except CannotConnectError as err:
                reason = f"the full read failed: {err}"
            else:
                snapshot = Snapshot(self._clock.now(), mapper.words, mapper.missing)
            if epoch != self._epoch:
                return                                   # what it was read for is gone
        now = self._clock.monotonic()
        before = self._latest
        for capture in pending:
            if capture.start_pending:
                capture.start_pending = False
                capture.start = self._read_plain(snapshot, reason, before)
                capture.start_snapshot = snapshot
            if capture.follow_up_due is not None and capture.follow_up_due <= now:
                capture.follow_up_due = None
                capture.follow_up = self._read_plain(snapshot, reason, capture.start_snapshot or before)
            if capture.end_pending:
                capture.end_pending = False
                capture.end = self._read_plain(snapshot, reason, capture.start_snapshot or before)
            self._changed = True
        if snapshot is not None:
            self._latest = snapshot
            self._baseline_due = None
            self._changed = True
        elif self._baseline_due is not None and self._baseline_due <= now:
            self._baseline_due = now + _RETRY_AFTER
        for capture in [capture for capture in pending if capture.finished]:
            self._open.remove(capture)
            self._store(capture)

    def _read_plain(self, snapshot: Snapshot | None, reason: str | None, before: Snapshot | None) -> _Plain:
        """A read as it is kept: what changed since `before`, the lowest address first, as much
        as fits in a `_READ_SHARE`th of `max_bytes`; `truncated` and `left_out` say what did
        not."""
        if snapshot is None:
            return {"at": self._clock.now().isoformat(), "complete": False, "reason": reason, "changes": [],
                    "truncated": False, "left_out": 0}
        if before is None:
            return {"at": snapshot.taken_at.isoformat(), "complete": False,
                    "reason": "no full read before it to compare with", "changes": [], "truncated": False,
                    "left_out": 0}
        changes = self._changes(before, snapshot)
        room = self._settings.max_bytes // _READ_SHARE
        kept = 0
        for change in changes:
            room -= _size(change) + 1
            if room < 0:
                break
            kept += 1
        return {"at": snapshot.taken_at.isoformat(), "complete": True, "reason": None,
                "changes": changes[:kept], "truncated": kept < len(changes), "left_out": len(changes) - kept}

    def _changes(self, before: Snapshot, after: Snapshot) -> list[_Plain]:
        """Each register that changed, with the points that cover it and what they read; one
        whose every point is a measurement that moved less than its deadband is left out, and so
        is one no point covers that moved less than `raw_deadband`."""
        found: list[_Plain] = []
        for change in difference(before, after):
            entry: _Plain = {"space": change.address.space, "number": change.address.number,
                             "old": change.before, "new": change.after}
            covering = [(point, _decoded(point, before), _decoded(point, after))
                        for point in self._index.get(change.address, [])]
            if covering:
                if all(_within_deadband(point, old, new) for point, old, new in covering):
                    continue
                points = [{"key": str(point.key), "old": _plain(old), "new": _plain(new)}
                          for point, old, new in covering if old != new and not _within_deadband(point, old, new)]
                if points:
                    entry["points"] = points
            elif change.before is not None and change.after is not None \
                    and abs(change.after - change.before) < self._settings.raw_deadband:
                continue
            found.append(entry)
        return found

    # ================================================================================ map

    def _begin_map(self) -> None:
        resolved = self._require_model()
        mapper = Mapper(resolved.model, self._read, self._clock.sleep)
        mapper.begin(self._settings.map_limit)
        self._mapper, self._map_due, self._map_failures, self._map_error = mapper, 0.0, 0, None
        self._mapping_for = (resolved.model.name, _plain_identity(resolved), self._settings.map_limit)
        self._baseline_due = None
        self._wake()

    async def _map_step(self) -> None:
        mapper = self._mapper
        assert mapper is not None
        resolved = self._require_model()
        try:
            await mapper.step()
        except CannotConnectError as err:
            if self._mapper is not mapper:
                return
            self._map_failures += 1
            if self._map_failures < _MAP_TRIES:
                self._map_due = self._clock.monotonic() + _RETRY_AFTER
                return
            (_LOGGER.debug if self._map_error is not None else _LOGGER.warning)(
                "Mapping %s for capture failed %d times in a row: %s; it goes on in %d minutes, or when the "
                "unit is connected or scanned again", resolved.model.name, _MAP_TRIES, err, _MAP_BACK_OFF // 60)
            self._map_failures, self._map_error = 0, str(err)
            self._map_due = self._clock.monotonic() + _MAP_BACK_OFF
            self._changed = True
            return
        if self._mapper is not mapper:
            return                                       # begun again meanwhile
        self._map_failures = 0
        if self._map_error is not None:
            self._map_error, self._changed = None, True
        if not mapper.done:
            return
        addresses = frozenset(address for address in mapper.words if address not in self._secret)
        self._map = _Map(resolved.model.name, _plain_identity(resolved), self._settings.map_limit,
                         self._clock.now().isoformat(), addresses)
        self._mapper, self._mapping_for = None, None
        self._baseline_due = self._clock.monotonic()
        self._changed = True
        _LOGGER.info("%s is mapped for capture: %d registers answered", resolved.model.name, len(addresses))

    # ============================================================================ keeping

    def _store(self, capture: _Open, reason: str | None = None) -> None:
        """Keep `capture`, whose reads are over, or cut short for `reason`."""
        self._place(self._rule_data(capture.rule), capture.as_plain(still_open=False, reason=reason),
                    capture.number, capture.bucket, kept=None)
        self._trim()
        self._changed = True

    def _place(self, data: _RuleData, record: _Plain, number: int, bucket: str, *, kept: object) -> None:
        """Keep `record` among the first of its rule where `kept` says it was, or, said nothing,
        while there is room; else among the latest of its bucket."""
        first = kept == "first" if kept in ("first", "latest") else len(data.first) < FIRST_KEPT
        record["kept"] = "first" if first else "latest"
        item = _Kept(number, record, _size(record), bucket)
        if first:
            data.first.append(item)
        else:
            data.latest.setdefault(bucket, deque[_Kept]()).append(item)

    def _trim(self) -> None:
        """Drop what is kept beyond `captures_per_rule`, and the captures and occurrences that
        alone pass `max_bytes`, which leaving the baseline and the map out of an export cannot
        make fit."""
        limit = self._settings.captures_per_rule - FIRST_KEPT
        for data in self._data.values():
            for bucket, window in list(data.latest.items()):
                while len(window) > limit:
                    window.popleft()
                    data.dropped += 1
                if not window:
                    del data.latest[bucket]
        held = sum(item.size for data in self._data.values() for item in data.kept()) \
            + sum(data.occurrence_bytes for data in self._data.values())
        excess = held - self._settings.max_bytes
        if excess > 0:
            self._shed(excess)

    def _shed(self, excess: int) -> None:
        """Drop captures and occurrences of at least `excess` bytes: the oldest captures kept
        after each rule's first, the oldest occurrences, then the newest of the first captures."""
        dropped = 0
        for data, item in sorted(((data, item) for data in self._data.values()
                                  for window in data.latest.values() for item in window),
                                 key=lambda pair: pair[1].number):
            if dropped >= excess:
                return
            window = data.latest[item.bucket]
            window.remove(item)
            if not window:
                del data.latest[item.bucket]
            data.dropped += 1
            dropped += item.size + 1
        while dropped < excess:
            oldest = min((data for data in self._data.values() if data.occurrences),
                         key=lambda data: str(data.occurrences[0]["started_at"]), default=None)
            if oldest is None:
                break
            size = _size(oldest.occurrences.popleft())
            oldest.occurrence_bytes -= size
            oldest.occurrences_dropped += 1
            dropped += size + 1
        for data, item in sorted(((data, item) for data in self._data.values() for item in data.first),
                                 key=lambda pair: -pair[1].number):
            if dropped >= excess:
                return
            data.first.remove(item)
            data.dropped += 1
            dropped += item.size + 1

    # ============================================================================= output

    def _summary(self) -> _Plain:
        open_by_rule: dict[str, int] = {}
        for capture in self._open:
            open_by_rule[capture.rule.key] = open_by_rule.get(capture.rule.key, 0) + 1
        current = self._map
        if current is not None:
            state = "complete"
        elif self._map_error is not None:
            state = "failed"
        elif self._mapper is not None:
            state = "mapping"
        else:
            state = "none"
        return {
            "running": self._running,
            "settings": self._settings.as_plain(),
            "map": {"state": state, "addresses": len(current.addresses) if current is not None else 0,
                    "mapped_at": current.mapped_at if current is not None else None, "error": self._map_error},
            "baseline_at": self._latest.taken_at.isoformat() if self._latest is not None else None,
            "rules": [data.summary(key in self._active, open_by_rule.get(key, 0)) for key, data in self._data.items()],
        }

    def _parts(self) -> _Parts:
        return _Parts(
            summary=self._summary(),
            open={capture.number: capture.as_plain(still_open=True) for capture in self._open},
            baseline=self._latest.as_plain() if self._latest is not None else None,
            map=self._map.as_plain() if self._map is not None else None)

    def _candidates(self, parts: _Parts) -> Iterator[_Candidate]:
        """What an export may leave out, in the order it is left out, each with about the bytes
        leaving it out saves."""
        def captures(found: Iterable[tuple[str, _Kept]]) -> Iterator[_Candidate]:
            for key, item in found:
                yield _Candidate("capture", key, item.number, item.size + 1)

        yield from captures(sorted(((data.key, item) for data in self._data.values()
                                    for window in data.latest.values() for item in window),
                                   key=lambda pair: pair[1].number))
        merged = heapq.merge(*([(str(occurrence["started_at"]), data.key, occurrence)
                                for occurrence in data.occurrences] for data in self._data.values()),
                             key=lambda entry: entry[0])
        for _, key, occurrence in merged:
            yield _Candidate("occurrence", key, id(occurrence), parts.size(("occurrence", id(occurrence)), occurrence))
        for part, plain in (("baseline", parts.baseline), ("map", parts.map)):
            if plain is not None:
                yield _Candidate(part, "", 0, parts.size((part, 0), plain) - len("null") - 1)
        for capture in sorted(self._open, key=lambda capture: -capture.number):
            yield _Candidate("capture", capture.rule.key, capture.number,
                             parts.size(("capture", capture.number), parts.open[capture.number]))
        yield from captures(sorted(((data.key, item) for data in self._data.values() for item in data.first),
                                   key=lambda pair: -pair[1].number))

    def _exported(self, parts: _Parts, out: Collection[_Candidate]) -> _Plain:
        """The export of `parts`, less `out`."""
        left = {(candidate.kind, candidate.ref) for candidate in out}
        omitted = [part for part in ("baseline", "map") if (part, 0) in left]
        captures: dict[str, list[_Plain]] = {}
        occurrences: dict[str, list[_Plain]] = {}
        counted: dict[str, tuple[int, int, int]] = {}
        for key, data in self._data.items():
            kept = [dict(item.record) for item in data.kept() if ("capture", item.number) not in left]
            still_open = [parts.open[capture.number] for capture in self._open
                          if capture.rule.key == key and ("capture", capture.number) not in left]
            captures[key] = [*kept, *(dict(record) for record in still_open)]
            occurrences[key] = [dict(occurrence) for occurrence in data.occurrences
                                if ("occurrence", id(occurrence)) not in left]
            counted[key] = (len(data.kept()) - len(kept), sum(capture.rule.key == key for capture in self._open)
                            - len(still_open), len(data.occurrences) - len(occurrences[key]))
        rules: list[_Plain] = []
        for entry in cast(list[_Plain], parts.summary["rules"]):
            kept_out, open_out, occurrences_out = counted.get(str(entry["key"]), (0, 0, 0))
            rules.append({**entry, "kept": cast(int, entry["kept"]) - kept_out,
                          "open": cast(int, entry["open"]) - open_out,
                          "dropped": cast(int, entry["dropped"]) + kept_out + open_out,
                          "occurrences_dropped": cast(int, entry["occurrences_dropped"]) + occurrences_out})
        left_out = {"captures": sum(kept + still for kept, still, _ in counted.values()),
                    "occurrences": sum(found for _, _, found in counted.values())}
        return {
            "format_version": FORMAT_VERSION,
            "summary": {**parts.summary, "rules": rules, "omitted": omitted, "left_out": left_out},
            "occurrences": occurrences,
            "captures": captures,
            "map": None if "map" in omitted else parts.map,
            "baseline": None if "baseline" in omitted else parts.baseline,
        }

    def _notify(self) -> None:
        if not self._changed:
            return
        self._changed = False
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("A capture listener failed")

    def _require_model(self) -> ResolvedModel:
        resolved = self._resolved()
        if resolved is None:
            raise NotConnectedError("the device has not been scanned; call connect() first")
        return resolved


# ============================================================================== helpers


def _plain(value: object) -> object:
    """`value` as JSON holds it: a state by its name, a time in ISO 8601, a number that is not
    finite as text."""
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return value


def _plain_identity(resolved: ResolvedModel) -> _Plain:
    """The unit's identity, less the values of secret identity points."""
    secret = {point.key for point in resolved.model.identity_points if point.secret}
    return {key: _plain(value) for key, value in resolved.identity.items() if key not in secret}


def _covered(point: Point[Any], side: Access) -> list[RawAddress]:
    """The registers, or bits, one side of `point` spans."""
    span = 1 if side.bits else point.registers
    return [RawAddress(side.space, side.address + i) for i in range(span)]


def _size(value: object) -> int:
    return len(json.dumps(value, separators=_SEPARATORS, ensure_ascii=False).encode())


def _decoded(point: Point[Any], snapshot: Snapshot) -> object:
    """What `point` reads from the words of `snapshot`; None where it has none to read."""
    read = point.read
    assert read is not None
    span = 1 if read.bits else point.registers
    words = [snapshot.values.get(RawAddress(read.space, read.address + i)) for i in range(span)]
    registers = [word for word in words if word is not None]
    if len(registers) != span:
        return None
    value, quality = decode(point, registers)
    return value if quality is Quality.GOOD else None


def _within_deadband(point: Point[Any], old: object, new: object) -> bool:
    """Whether a change of the measurement `point` from `old` to `new` is less than its deadband."""
    deadband = point.deadband
    if point.writable or deadband is None:
        return False
    if isinstance(old, bool) or isinstance(new, bool) or not isinstance(old, (int, float)) \
            or not isinstance(new, (int, float)):
        return False
    return abs(new - old) < deadband


# =============================================================================== loading


def _parse(data: Mapping[str, object]) -> tuple[list[_RuleData], list[_Plain], _Map | None]:
    """The rules' counters and occurrences, every capture, and the map of an export."""
    version = data.get("format_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise CaptureFormatError(f"the data has no format version: {version!r}")
    if version > FORMAT_VERSION:
        raise CaptureFormatError(f"the data is of format {version}; this version reads up to {FORMAT_VERSION}")
    if version < 1:
        raise CaptureFormatError(f"the data is of format {version}, which never existed")
    summary = _mapping(data["summary"])
    occurrences = _mapping(data["occurrences"])
    rules: list[_RuleData] = []
    for entry in _sequence(summary["rules"]):
        rule = _mapping(entry)
        key = _text(rule["key"])
        found = _RuleData(key, _text(rule["name"]), _text(rule["condition"]), _whole(rule["follow_up_s"]),
                          count=_whole(rule["count"]), ended=_whole(rule["ended"]), total_s=_number(rule["total_s"]),
                          longest_s=_optional_number(rule["longest_s"]), first_at=_optional_text(rule["first_at"]),
                          last_at=_optional_text(rule["last_at"]), dropped=_whole(rule["dropped"]),
                          occurrences_dropped=_whole(rule["occurrences_dropped"]))
        for item in _sequence(occurrences.get(key, [])):
            plain = _mapping(item)
            occurrence: _Plain = {"started_at": _text(plain["started_at"]),
                                  "duration_s": _optional_number(plain["duration_s"])}
            found.occurrences.append(occurrence)
            found.occurrence_bytes += _size(occurrence)
        rules.append(found)
    captured: list[_Plain] = []
    for key, records in _mapping(data["captures"]).items():
        for record in _sequence(records):
            plain = dict(_mapping(record))
            if _text(plain["rule"]) != key:
                raise CaptureFormatError(f"a capture of the rule {plain['rule']!r} is kept under {key!r}")
            _text(plain["started_at"])
            captured.append(plain)
    raw_map = data["map"]
    found_map = None if raw_map is None else _parse_map(_mapping(raw_map))
    return rules, captured, found_map


def _parse_map(plain: Mapping[str, object]) -> _Map:
    addresses: set[RawAddress] = set()
    for space, spans in _mapping(plain["addresses"]).items():
        for span in _sequence(spans):
            first, last = (_whole(number) for number in _sequence(span))
            addresses.update(RawAddress(space, number) for number in range(first, last + 1))
    return _Map(_text(plain["model"]), dict(_mapping(plain["identity"])), _whole(plain["limit"]),
                _text(plain["mapped_at"]), frozenset(addresses))


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise CaptureFormatError(f"expected an object, got {type(value).__name__}")
    return {_text(key): item for key, item in cast(Mapping[object, object], value).items()}


def _sequence(value: object) -> Iterable[object]:
    if not isinstance(value, list):
        raise CaptureFormatError(f"expected a list, got {type(value).__name__}")
    return list(cast(list[object], value))


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise CaptureFormatError(f"expected text, got {value!r}")
    return value


def _optional_text(value: object) -> str | None:
    return None if value is None else _text(value)


def _whole(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CaptureFormatError(f"expected a whole number, got {value!r}")
    return value


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CaptureFormatError(f"expected a number, got {value!r}")
    return float(value)


def _optional_number(value: object) -> float | None:
    return None if value is None else _number(value)
