"""Capture: what a unit's registers did when a rule's condition came to hold, a little later, and
when it ended. Provisional: names and behaviour may change while few models use it.

A model declares its rules in `capture_rules`; a client's `capture` is turned on with `start()`.
"""
from .._capture import (
    FIRST_KEPT,
    FORMAT_VERSION,
    Capture,
    CaptureFormatError,
    CaptureListener,
    CaptureSettings,
)
from .._rules import (
    DEFAULT_FOLLOW_UP_S,
    SETTINGS_CHANGED,
    Above,
    All,
    Any,
    Below,
    CaptureRule,
    Changed,
    Condition,
    ConditionKey,
    Equals,
    In,
    Not,
    NotEquals,
)

__all__ = [
    "DEFAULT_FOLLOW_UP_S",
    "FIRST_KEPT",
    "FORMAT_VERSION",
    "SETTINGS_CHANGED",
    "Above",
    "All",
    "Any",
    "Below",
    "Capture",
    "CaptureFormatError",
    "CaptureListener",
    "CaptureRule",
    "CaptureSettings",
    "Changed",
    "Condition",
    "ConditionKey",
    "Equals",
    "In",
    "Not",
    "NotEquals",
]
