"""Capture rules: conditions over a unit's values, and the rules that name them."""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, TypeGuard, runtime_checkable

from event_connect import RawAddress

type ConditionKey = str | RawAddress
"""What a condition reads: a point's key, or a raw register, or bit, no point describes."""

SETTINGS_CHANGED = "settings_changed"
"""The key of the built-in rule that captures a change of any setting: a point that can be read
and written."""

DEFAULT_FOLLOW_UP_S = 120
"""Seconds from the start of a capture until its follow-up read, unless its rule says otherwise."""


@runtime_checkable
class Condition(Protocol):
    """A test over a unit's current values that holds, or does not.

    A capture starts when its rule's condition comes to hold, and ends when it no longer does.
    """

    def keys(self) -> frozenset[ConditionKey]:
        """Every value `holds` reads."""
        ...

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        """Whether the condition holds for `values`, which has a value for each of `keys()`."""
        ...

    def describe(self) -> str:
        """The condition in words, as a person reads it in a capture."""
        ...


@dataclass(frozen=True)
class Equals:
    """Holds while `key` is `value`."""
    key: ConditionKey
    value: object

    def keys(self) -> frozenset[ConditionKey]:
        return frozenset({self.key})

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        return self.key in values and values[self.key] == self.value

    def describe(self) -> str:
        return f"{_named(self.key)} == {_shown(self.value)}"


@dataclass(frozen=True)
class NotEquals:
    """Holds while `key` has a value other than `value`."""
    key: ConditionKey
    value: object

    def keys(self) -> frozenset[ConditionKey]:
        return frozenset({self.key})

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        return self.key in values and values[self.key] != self.value

    def describe(self) -> str:
        return f"{_named(self.key)} != {_shown(self.value)}"


@dataclass(frozen=True)
class In:
    """Holds while `key` is one of `values`.

    Raises:
        ValueError: `values` is empty.
    """
    key: ConditionKey
    values: tuple[object, ...]

    def __init__(self, key: ConditionKey, values: Iterable[object]) -> None:
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "values", tuple(values))
        if not self.values:
            raise ValueError(f"In({_named(key)}) needs at least one value")

    def keys(self) -> frozenset[ConditionKey]:
        return frozenset({self.key})

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        return self.key in values and values[self.key] in self.values

    def describe(self) -> str:
        return f"{_named(self.key)} in ({', '.join(map(_shown, self.values))})"


@dataclass(frozen=True)
class Above:
    """Holds while `key` is a number greater than `threshold`.

    Raises:
        ValueError: `threshold` is not a finite number.
    """
    key: ConditionKey
    threshold: float

    def __post_init__(self) -> None:
        _require_number(self.threshold, "Above")

    def keys(self) -> frozenset[ConditionKey]:
        return frozenset({self.key})

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        value = values.get(self.key)
        return _is_number(value) and value > self.threshold

    def describe(self) -> str:
        return f"{_named(self.key)} > {_shown(self.threshold)}"


@dataclass(frozen=True)
class Below:
    """Holds while `key` is a number less than `threshold`.

    Raises:
        ValueError: `threshold` is not a finite number.
    """
    key: ConditionKey
    threshold: float

    def __post_init__(self) -> None:
        _require_number(self.threshold, "Below")

    def keys(self) -> frozenset[ConditionKey]:
        return frozenset({self.key})

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        value = values.get(self.key)
        return _is_number(value) and value < self.threshold

    def describe(self) -> str:
        return f"{_named(self.key)} < {_shown(self.threshold)}"


@dataclass(frozen=True)
class All:
    """Holds while every one of `conditions` holds.

    Raises:
        ValueError: no conditions.
        TypeError: one is not a `Condition`.
    """
    conditions: tuple[Condition, ...]

    def __init__(self, *conditions: Condition) -> None:
        object.__setattr__(self, "conditions", _checked("All", conditions))

    def keys(self) -> frozenset[ConditionKey]:
        return frozenset[ConditionKey]().union(*(condition.keys() for condition in self.conditions))

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        return all(condition.holds(values) for condition in self.conditions)

    def describe(self) -> str:
        return "(" + " and ".join(condition.describe() for condition in self.conditions) + ")"


@dataclass(frozen=True)
class Any:
    """Holds while at least one of `conditions` holds.

    Raises:
        ValueError: no conditions.
        TypeError: one is not a `Condition`.
    """
    conditions: tuple[Condition, ...]

    def __init__(self, *conditions: Condition) -> None:
        object.__setattr__(self, "conditions", _checked("Any", conditions))

    def keys(self) -> frozenset[ConditionKey]:
        return frozenset[ConditionKey]().union(*(condition.keys() for condition in self.conditions))

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        return any(condition.holds(values) for condition in self.conditions)

    def describe(self) -> str:
        return "(" + " or ".join(condition.describe() for condition in self.conditions) + ")"


@dataclass(frozen=True)
class Not:
    """Holds while `condition` does not.

    Raises:
        TypeError: `condition` is not a `Condition`.
    """
    condition: Condition

    def __post_init__(self) -> None:
        _checked("Not", (self.condition,))

    def keys(self) -> frozenset[ConditionKey]:
        return self.condition.keys()

    def holds(self, values: Mapping[ConditionKey, object]) -> bool:
        return not self.condition.holds(values)

    def describe(self) -> str:
        return f"not {self.condition.describe()}"


@dataclass(frozen=True)
class Changed:
    """Any change of a value of `watched`: a capture with a start and a follow-up, and no end.

    It holds no state of its own, so it is a rule's whole condition, never part of another.

    Raises:
        ValueError: no keys, or a key given twice.
    """
    watched: tuple[ConditionKey, ...]

    def __init__(self, *keys: ConditionKey) -> None:
        object.__setattr__(self, "watched", tuple(keys))
        if not self.watched:
            raise ValueError("Changed needs at least one key")
        if len(set(self.watched)) != len(self.watched):
            raise ValueError(f"Changed names a key twice: {', '.join(map(_named, self.watched))}")

    def keys(self) -> frozenset[ConditionKey]:
        """Every value whose change it captures."""
        return frozenset(self.watched)

    def describe(self) -> str:
        """The keys it watches, as a person reads them in a capture."""
        return f"changed({', '.join(map(_named, self.watched))})"


@dataclass(frozen=True)
class CaptureRule:
    """When a capture is taken: while `condition` holds, or at each change `Changed` names.

    `key` is stable: it names the rule wherever captures and the choice of rules are stored.
    `follow_up_s` is the whole seconds from the start of a capture until its follow-up read.

    Raises:
        ValueError: an empty or padded key, an empty name, or a follow-up below 1 second.
        TypeError: a condition that is neither a `Condition` nor `Changed`, or a follow-up that
            is not a whole number.
    """
    key: str
    name: str
    condition: Condition | Changed
    follow_up_s: int = DEFAULT_FOLLOW_UP_S

    def __post_init__(self) -> None:
        if not self.key or self.key != self.key.strip():
            raise ValueError(f"a capture rule's key must be text without spaces around it, got {self.key!r}")
        if not self.name:
            raise ValueError(f"the capture rule {self.key!r} needs a name")
        _check_rule_types(self.key, self.condition, self.follow_up_s)

    def keys(self) -> frozenset[ConditionKey]:
        """Every value the rule reads."""
        return self.condition.keys()


def _check_rule_types(key: str, condition: object, follow_up: object) -> None:
    """Refuse what a type checker would, for a rule made without one."""
    if not isinstance(condition, (Condition, Changed)):
        raise TypeError(f"the capture rule {key!r} has a {type(condition).__name__} as its condition; it needs "
                        f"a Condition or Changed")
    if isinstance(follow_up, bool) or not isinstance(follow_up, int):
        raise TypeError(f"the capture rule {key!r}: follow_up_s is whole seconds, got {follow_up!r}")
    if follow_up < 1:
        raise ValueError(f"the capture rule {key!r}: follow_up_s is at least 1, got {follow_up}")


def _checked(kind: str, conditions: tuple[object, ...]) -> tuple[Condition, ...]:
    if not conditions:
        raise ValueError(f"{kind} needs at least one condition")
    found: list[Condition] = []
    for condition in conditions:
        if isinstance(condition, Changed):
            raise TypeError(f"{kind} cannot hold Changed: a change has no end, so it is a rule's whole condition")
        if not isinstance(condition, Condition):
            raise TypeError(f"{kind} holds a {type(condition).__name__}, which is not a Condition")
        found.append(condition)
    return tuple(found)


def _is_number(value: object) -> TypeGuard[int | float]:
    """Whether `value` is a number; a bool is not one."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _require_number(value: object, kind: str) -> None:
    if not _is_number(value) or not math.isfinite(value):
        raise ValueError(f"{kind} needs a finite number, got {value!r}")


def _named(key: ConditionKey) -> str:
    return str(key)


def _shown(value: object) -> str:
    if isinstance(value, Enum):
        return f"{type(value).__name__}.{value.name}"
    if isinstance(value, str):
        return repr(value)
    return str(value)
