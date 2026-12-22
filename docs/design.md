# modbus_event_connect — design

**Status:** implemented.

How the library is built, and why — for whoever works on it. How to use it is in the
[README](../README.md).

The goal: a model **declares** its points — where they live, how they are encoded, their
limits, how fresh they must be, what a write disturbs — and the library does everything else
exactly once: encoding, decoding, validation, scheduling, events, availability and quality.
Wavin Sentio and Nilan become data plus a few scan steps.

---

## 1. Requirements

Each one has a real case behind it.

| # | Requirement | The case |
|---|---|---|
| R1 | Points are declared once: address, type, scaling, limits, unit | every device |
| R2 | A model can grow points by model, version or hardware | Nilan: features only some units have |
| R3 | A model can repeat a section of points without writing it out N times | Sentio: 24 rooms, peripherals |
| R4 | An installation can lack parts of its model, found by the scan | Sentio: unconfigured rooms |
| R5 | Points are read at different rates | temperatures every 10 s, fan data every minute, serial numbers once |
| R6 | The consumer can override the rates | an options screen in the application |
| R7 | A write can disturb other points, which must then be re-read soon | Nilan: ventilation step changes fan %, rpm and more |
| R8 | A cheap point can signal that expensive ones changed | an alarm summary bit in front of 77 alarm inputs |
| R9 | Every value says how trustworthy it is | "offline" and "0" are not the same thing |
| R10 | Several devices share one connection | a Modbus gateway with RS-485 devices behind it |
| R11 | A value can be read-only, write-only, or both, and the consumer can tell which | sensors, commands, setpoints |
| R12 | Commands are never merged, settings may be | "step up" pressed three times vs. a target temperature |
| R13 | Nothing is written unless writes are allowed | development against live installations |
| R14 | Everything above is testable without hardware and without waiting | CI |

---

## 2. Layers

A device is described in two layers, each said once, by whoever knows it:

```
  Model        what the unit is, and everything about how it    the device library, one file
               behaves over its one protocol: points,           per model
               sections, scan steps, intervals, read-back,
               register numbering, request sizes, answer time,
               how a write is sent, how a busy or empty answer
               is read again
  ─────────────────────────────────────────────────────────────────────────────────────────
  Connection   where the unit is, what is needed before its     whoever creates the client:
               model is known, and how often a silent one is    the device library's
               asked again: host, unit id, network margin,      create_client, or the host
               `reconnect`, when it counts as offline
```

A model is locked to one protocol: a `ModbusModel` or a `MicroNabtoModel`, both made of the
protocol-free `Model`, which an application never makes itself. It holds every setting its
protocol needs, read top to bottom in one file, with no default but a named protocol fact: a
device library that writes a new model cannot leave a setting to be forgotten, and nothing
outside the model or `create_client` changes how its unit is timed. A device library keeps one
list of its models. The connection depends on the installation, so it is the only thing a host
states.

The library itself is built in layers too:

```
  Core         points, data types, polling, events, availability, quality, consumer API;
               what is protocol-free of it - keys, values, points by their behaviour, the
               scheduler, subscriptions, reachability, the circuit breaker - is event_connect's
  ─────────────────────────────────────────────────────────────────────────────────────────
  Protocol     Modbus, micro_nabto         the models, address spaces, batching, function
                                           codes, mapping device errors to quality
  ─────────────────────────────────────────────────────────────────────────────────────────
  Connection   TCP socket, UDP session     the link: one request at a time, timeouts,
                                           reopening, a gap between frames
```

Only the protocol and connection layers know Modbus. Its four tables are a Modbus concept, not a
library concept: micro_nabto has its own address spaces (datapoint and setpoint objects), and
the core must not treat it as a special case.

A **device** is where a unit is reached: a connection and, for Modbus, a unit id, given every
model of its protocol it may turn out to be and its `reconnect`; a type checker refuses a model
of another protocol. A **client** is one device as the consumer sees it. The client chooses the
model, from the handshake or a selector, and tells the device with `use(model)`; from then on
the device talks to the unit as that model says. Before that, it is as cautious as any of its
models needs: the fewest registers and bits in one read, the longest time to answer, the longest
wait for an acknowledged answer and for a later one, and zeros taken as late as any model takes
them. A model the device was not given is a `ModelError` at `use`, and a model given twice is
one when the device is made. A write needs a chosen model, so it is always judged taken by that
model's `write_taken` and sent again as its `write_retry` says.

### Principles

- **The library never guesses what a device has.** It asks, and records the answer; what the
  answer means is the model's business, said in its scan steps.
- **Nothing derived is ever assigned.** Whether a point is polled is computed from its reasons
  — a subscriber, `set_polling()`, `poll_always`, being a trigger — and its availability.
  Nobody writes the result, so nobody can overwrite anybody.
- **One failing register never costs another.** A request refused because of one address is
  split, so only that address is reported.
- **What the unit has changes only through its scans.** `connect()` runs them all; after that,
  a scan runs again only where what it read has changed, and consumers are told.
- **The host decides when the library reads.** `run()` reads whatever is due until the host
  cancels it, and `poll()` reads what is due when a host with its own loop calls it; the checks
  of what the unit has run within them. Besides `run()`, the only waiting the library does on its
  own finishes what a call started: a pulse's return to idle.

---

## 3. Points

### 3.1 One kind of point

Datapoint and setpoint become one point with an optional read side and an optional write side.
They differed only in that one could be written; the address space now travels with each side.

```python
Point(
    key=Key("room_3_temp_target", float),         # stable string and value type, see 3.8
    read=HoldingRegister(119),                    # optional
    write=HoldingRegister(119),                   # optional; may be a different space
    data_type=DataType.INT16,
    word_order=WordOrder.HIGH_FIRST, byte_order=ByteOrder.BIG,
    scale=0.01, offset=0,
    transform=None,                               # a pair, see 3.5
    valid_raw=range(-0x8000, 0x7FFF),             # all but the 0x7FFF sentinel, see 3.5
    limits=Limits(min=5, max=35, step=0.5),       # engineering units
    unit=Unit.CELSIUS,
    poll_rate=PollRate.MEDIUM,
    deadband=0.05,
    write_kind=WriteKind.STATE,
    labels={"room": 3},
)
```

Rules, checked when the point is constructed:

- at least one of `read` / `write`;
- `write` only into a writable space (holding, coil);
- a point in a bit space (coil, discrete) is one bit wide;
- `limits` only on a writable point; `valid_raw` only on an integer or a `BOOL` register, and
  only with numbers its data type can hold.

The consumer asks `can_read(key)` and `can_write(key)`, and builds from that what it shows:

| can_read | can_write | a consumer shows |
|---|---|---|
| yes | no | a reading |
| no | yes | an action (a command) |
| yes | yes | a setting |

Read and write sides with different spaces is a real pattern — status in input register 100,
command in holding register 200 — so each side names its own space.

### 3.2 Access

The protocol defines what an address is.

| Protocol | Access | Spaces |
|---|---|---|
| Modbus | `InputRegister(a)`, `HoldingRegister(a)`, `DiscreteInput(a)`, `Coil(a)` | 4 tables |
| micro_nabto | `DatapointRegister(a, obj=0)`, `SetpointRegister(a, obj=0)` | datapoint / setpoint objects |

### 3.3 Register numbering

A Modbus request carries an address, 0 to 65535, in one of four tables. Manuals do not all
give that address:

- The Modbus Application Protocol specification (V1.1b3, 4.4) numbers each table's elements
  from 1, element X being address X - 1.
- Modicon's reference numbers (PI-MBUS-300) put the table in the leading digit: 0xxxx coils,
  1xxxx discrete inputs, 3xxxx input registers, 4xxxx holding registers, 40001 being address 0.
  Kepware's Modbus drivers also accept a six-digit form, 400001 to 465536.
- Kepware subtracts one by default, and has a setting, "Zero-Based Addressing", for devices
  where 40001 means address 1: reference numbers and the 0/1 offset vary independently.
- The Wavin Sentio manual gives addresses; verified live, InputRegister 51201 is address 51201.

Getting it wrong shifts every point by one register and still returns plausible numbers. So
the library assumes no convention: `ModbusModel.numbering` is required, as is every setting
of a model. It is a `RegisterNumbering`: per table, ranges of numbers, each saying which
address its first number is. That one form covers all of the above, and a manual that
continues a table in another range. `plain(first_address)` and `modicon(digits, first_address)`
are ready-made numberings. Both ask the same question, which address the first register is,
and neither has a default. The words zero-based and one-based are avoided: Kepware's
"Zero-Based Addressing" means the subtraction of one, the opposite of what the name suggests
for a manual that counts from 0.

It is declared **once per model**, because it is a property of how that vendor
wrote the manual. It is applied by the **protocol layer**, so the connection only ever sees addresses.
It cannot live on the connection: two devices behind one gateway can come from vendors with
different conventions. The model's overlap check compares addresses, not numbers, since two
ranges can map different numbers onto neighbouring addresses.

### 3.4 DataType

The names Modbus tools use (pymodbus among them), not a pair of `value_type` + `divider`
heuristics:

```
UINT16  INT16  UINT32  INT32  UINT64  INT64  FLOAT32  FLOAT64  BCD16  BCD32  BOOL
DOS_DATE  DOS_DATETIME
bit(n)  string(n, encoding)
```

- `FLOAT32` / `FLOAT64` are IEEE 754 — the format of most energy meters and drives. A scaled
  integer is an integer type with a `scale`, never a float.
- `bit(n)` is bit *n* of a 16-bit register; several points may share the address and are read
  with one request.
- Named states (fan modes, blind states) are not a data type: the key's type is an `IntEnum`,
  see 3.8, so every consumer uses the same states without re-implementing a mapping. Devices
  that number the same states differently map their codes onto one shared `IntEnum` with the
  point's `codes`, so a consumer handles each state once, whichever device it came from.
- `DOS_DATE` is the MS-DOS date word (years since 1980 in bits 15-9, month in 8-5, day in 4-0);
  `DOS_DATETIME` is a date word followed by a time word (hours in 15-11, minutes in 10-5,
  seconds halved in 4-0). A read is a `date` or a naive `datetime` in the device's clock; a
  word that names none is `NO_DATA`, and a write refuses what the words cannot hold.
- Word and byte order apply to every multi-register type.

### 3.5 The value pipeline

Reading and writing are one pipeline run in opposite directions, so each step has an inverse:

```
read:   raw registers → decode (data type, orders) → valid_raw? → scale, offset → transform.read  → value
write:  value → limits check → transform.write → inverse scale, offset → encode → raw registers
```

- **Sentinels are explicit.** `valid_raw=range(-0x8000, 0x7FFF)` makes 0x7FFF read as quality
  `NO_DATA` (see 6.1), never a number and never a silent `None`.
- **Limits are in engineering units** — the numbers a user sees — and are checked before
  anything is encoded. They are also the entity's min / max / step.
- **A transform is a pair**, declared as one object with both directions, so a model cannot
  set one and forget the other:

  ```python
  Transform(read=lambda s: s / 60, write=lambda m: m * 60)   # seconds on the device, minutes shown
  Transforms.SECONDS_AS_MINUTES                              # the same, built in
  Transforms.INVERT_BOOL
  ```

  The model walker (4.5) samples the round trip `write(read(x)) == x`, which
  also catches lossy rounding such as `round(value / 60)`.
- **A BOOL or a bit takes a transform too**, applied to its 0 or 1 after the register is
  read as one; it must turn 0 and 1 into 0 and 1. `INVERT_BOOL` is the one a device that says
  0 for on needs, and its key stays a `bool`.

### 3.6 Write kind

- `WriteKind.STATE` — a setting. Repeated writes collapse to the newest value: 21.0, 21.5, 22.0
  ends at 22.0 without walking through the others.
- `WriteKind.COMMAND` — an action. Every write is sent, in order. Optionally a pulse: write, then
  write the idle value after a delay.

### 3.7 Units and other enums

Everything with a fixed vocabulary is an enum: `Unit`, `PollRate`, `WriteKind`, `Quality`,
`DataType`, the orders and the access spaces.

`Unit` follows world standards, not one consumer's:

- Its **value is the symbol** to show, written by the SI's rules (`"°C"`, `"kW·h"`, `"m³/h"`),
  and by UCUM's where the SI has none (`"wk"`, `"mo"`, `"a"`). Every symbol is in Latin-1, so
  even a legacy code page can show it.
- `Unit.X.code` is the **UCUM code**: unambiguous, case-sensitive ASCII (`"Cel"`, `"kW.h"`,
  `"m3/h"`), for exchange with systems that speak UCUM.
- The **member name** (`CELSIUS`) is the identifier, safe wherever a name must be plain.

A consumer with its own vocabulary for units maps to it.

Labels are free: `{"room": 3}`, `{"feature": "cooling"}`. Their meaning belongs to the model.

### 3.8 Keys

A key is a stable string. It ends up in the consumer's storage, typically in ids it builds from
it, so once a device is in use, changing a key string loses what the consumer built on it.

A key also carries the type of its point's value: `Key("room_3_temp_target", float)`. It is a
`str` subclass, so it is stored, compared and hashed as its text, and a type checker knows from
it what `value()` returns and what `write()` accepts: a wrong type is an error before the program
runs, not a surprise at a device. The same pattern types keys elsewhere: Home Assistant's
`HassKey[_T](str)` and aiohttp's `web.AppKey`.

| Key type | Registers | A read gives |
|---|---|---|
| `bool` | `BOOL`, a bit | `True` / `False` |
| `str` | `STRING` | the text |
| `int` | an integer that stays whole after scale, offset and precision | an `int` |
| `float` | any number | a `float` |
| an `IntEnum` | an integer, unscaled | its member, or the member its `codes` name for the number; a number neither names is `NO_DATA` |
| `date` | `DOS_DATE` | the date |
| `datetime` | `DOS_DATETIME` | the date and time, without a time zone |

A point whose registers cannot hold its key's type is refused when it is created. The client
refuses a key whose type differs from the model's point (`TypeError`), and a subscription made
before `connect()` with such a key is logged and never told. The states stay integers: an
`IntEnum` member equals its number, and `DataValue.raw` keeps what the device sent, so a state
no enum names yet can still be told.

- A device library publishes its keys with its model; they are how a consumer names points.
- Repeated points get their key from the template, e.g. `Key(f"room_{n}_temp_air", float)`.
- **Keys a consumer already stores stay as they are:** a device library that takes over from one
  in use gives its points the same key strings, and a test compares the full key set.

---

## 4. Models

### 4.1 Composition

A model is data: sections of points, identity points, scan steps, its timing and everything its
protocol needs to know of its unit, each value with where it comes from on its line.

```python
class Room(StrEnum):                     # what one room has — typed, written once
    TYPE = "type"
    TEMP_AIR = "temp_air_current"
    TEMP_TARGET = "temp_air_target"

def room(n: int) -> list[Point]:         # one room; called for every room
    base = room_base(n)
    key = lambda name, kind: Key(f"room_{n}_{name}", kind)
    return [
        Point(key(Room.TYPE, RoomType), read=InputRegister(base + 1), data_type=DataType.UINT16,
              poll_rate=PollRate.STATIC),
        Point(key(Room.TEMP_AIR, float), read=InputRegister(base + 4), data_type=DataType.INT16,
              scale=0.01, valid_raw=range(-0x8000, 0x7FFF), unit=Unit.CELSIUS, deadband=0.05,
              poll_rate=PollRate.MEDIUM),
        Point(key(Room.TEMP_TARGET, float), read=HoldingRegister(base + 19),
              write=HoldingRegister(base + 19), data_type=DataType.INT16, scale=0.01,
              limits=Limits(5, 35, step=0.5), unit=Unit.CELSIUS, poll_rate=PollRate.SLOW),
    ]

SENTIO = ModbusModel(
    "Sentio", "Wavin",
    [
        Section(BASE_POINTS),
        RepeatedSection(room, range(1, 25), label="room"),     # 24 rooms from one definition
        RepeatedSection(peripheral, range(1, 33), label="peripheral"),
    ],
    poll_intervals={PollRate.FAST: 10.0, PollRate.MEDIUM: 30.0, PollRate.SLOW: 60.0,
                    PollRate.RARE: 900.0},                     # guess
    read_back_after=0.5,                  # measured on the owner's CCU-208 with measure_read_back
    write_retry=Retry(Exponential(0.2, factor=2.0, max=None), Attempts(5)),   # manual: busy is repeated
    scan_check=PollRate.RARE,             # guess: rooms are seldom set up
    identity_points=(),
    scan_steps=[probe_rooms, probe_peripherals],
    numbering=plain(first_address=1),     # manual: addresses are given
    max_registers=32, max_bits=256,       # manual
    single_write=SingleWrite.FC06,        # manual
    bit_write=None,                       # it writes no single bit
    busy=Retry(Exponential(0.2, factor=2.0, max=None), Attempts(5)),   # manual: busy is repeated
    answers_within=0.5,                   # manual: "Reply timeout 500 ms"
)

NILAN = MicroNabtoModel(
    "CTS 602", "Nilan",
    # no identity points: the identity arrives with the handshake
    [
        Section(BASE_POINTS),
        Section(COOLING_POINTS, when=lambda id: id["hardware_major"] >= 2),
        Section(HEAT_PUMP_POINTS, when=lambda id: id["device_model"] in HEAT_PUMP_MODELS),
    ],
    poll_intervals={PollRate.FAST: 10.0, PollRate.RARE: 900.0},   # guess
    read_back_after=2.0,                  # guess
    write_retry=Retry(Fixed(0.5), Within(15.0)),   # guess
    scan_check=None,                      # it does not scan
    identity_points=(),
    scan_steps=(),
    max_registers=64,                     # guess
    answer_wait=2.0,                      # guess: a chosen ceiling
    later_answer_wait=5.0,                # guess
    zeros=RereadZeros(within=7.5, wait=Steps(0.5, then=Fixed(1.0)), at_once=True, halves=True),   # guess
    write_taken=frozenset({0}),           # guess
)
```

(Addresses, names and provenance here are illustrative; each device library cites its own.)

`room(n)` is an ordinary function, so a model can loop, branch and compute. `RepeatedSection` calls it
for each number and labels every point with its instance, which is what lets the library:

- remove a whole instance in one call (4.3),
- hand the consumer one device per instance — a device per room,
- validate every instance (4.5).

Models are Python. A loader for a register map in a file (the "Modbus editor" case) can be
added on top later; it would produce the same objects.

### 4.2 The scan

The model is chosen and the installation examined before any value is published:

```
connect()
  1  open the connection
  2  identity             — from the handshake (Nilan) or by reading the identity points
  3  resolve sections     — keep the sections whose `when` matches the identity
  4  scan steps           — the model's own probes, in its order (Sentio: which rooms exist)
  5  first read           — everything the scan steps have not read; MISSING recorded as unavailable
  6  return               — the key list is final; the consumer builds its entities now
```

Steps 2–5 build the model, the availability record and the first values next to the current
ones, and commit them only if **every read was answered**. A read that goes unanswered never
reports a register missing, so a picture built from one would show absent parts of the model -
unconfigured rooms - as present. If a read goes unanswered, `connect()` raises
`CannotConnectError` and closes the connection it opened; the host retries later.

There is no address-level bootstrap: a model is chosen from the handshake or from its
identity points, and every step after that speaks in keys, so the register map is stated once.

**Scans** are declared by the model: its `scan_steps` for the whole unit, run first and in
order, and a repeated section's `scan(scan, n)` for each of its instances. Each gets a `Scan`:
the identity, `read()` — which asks the device for what this scan has not read yet, and
notifies no one until the scan is committed, so scanning cannot cause a storm of events — and
`set_available()`. What the scans read is kept for the scan: a later one gets it without a
request, and the first read (5) skips it. A scan marks what this unit lacks; it never treats an
unanswered read as a missing register, since silence is not an answer. An instance's scan may
mark only its own points, so that it can run again by itself.

**Finding changes.** What each scan read, and what it answered, is its check: read again at the
model's `scan_check` rate, one of its own poll rates, from within `poll()`, the scans spread
evenly over that rate's interval; `refresh()` of that rate checks at once. A model that scans
states its `scan_check`, and one that does not states `None`. A check that
reads the same answers ends there; one that reads another runs that scan again — one instance,
or for the whole unit's steps everything from 2 on, the model chosen afresh — and reads what it
now has. A register a read finds missing makes its instance's check due at once. A check with
an unanswered read changes nothing and waits for the next. `subscribe_points` tells consumers
the keys gained and lost; a lost key's subscribers are told `MISSING`. Because the checks read
only what the scans read, a scan reads only what decides what the unit has.

### 4.3 Availability

Availability is the client's memory of what this unit does not have: a record keyed by point
key, with a reason that is for diagnostics only. Keeping it on the client, not on the points,
means a scan run again replaces its own part of the record and a model is never rebuilt around
it.

It is written at three moments: by scan steps, which catch structural facts cheaply (room 14
does not exist); by the first read, which records every `MISSING` the steps did not ask about;
and by every later read. `OFFLINE` is never recorded — the register exists, and what is behind
it will come back.

`has()`, `points` and `subscribe()` consult it, and none of them does I/O: a consumer calls
`subscribe()` once per entity, and it must stay a local lookup. An unavailable point is not
polled. A scan step's label selector marks a whole instance at once:

```python
scan.set_available(Labels(room=14), False, reason="room not configured")
```

Only the scan writes it: a consumer cannot hide a point the unit has.

### 4.4 Levels and candidates

Every point says how certain it is that it is what the model claims (`Certainty`: verified,
reported, inferred), and a client is given a `Level` that says which of them the unit has:
`VERIFIED` only what has been read on a unit of the model, `DOCUMENTED` also what its
documentation states, `TEST` everything, and *candidates*. A candidate is the model's next guess
at a point, shipped in an ordinary release for testers to confirm; with `replaces` it takes the
place of an existing point, its own key included, at `TEST` only. Below `TEST` it does not exist,
so whoever does not choose `TEST` gets exactly what they had before it was written.

The rule which points a level uses is protocol-free and lives in event_connect
(`candidates_in_place`, `points_at`), so every client applies the same one. The client is given
the level when it is made, and nothing defaults it: the device library's `create_client` chooses
the default its users get.

Candidates and the certainty of a point are weighed apart, because they mean different things:

- **A candidate and the point it replaces never exist together.** Resolving puts the level's
  candidates in place before anything else: below `TEST` no candidate is in the resolved model,
  and at `TEST` no point a candidate replaces is used. A candidate of the same key as the point it
  replaces could not coexist with it anyway, and two readings of one register as different
  things are alternatives, not neighbours. Every check of a resolved model - duplicate keys,
  overlaps, selectors - is made on what that level has, so a candidate is checked at `TEST`, and
  `assert_models_valid` resolves every level.
- **A point the level leaves out is still part of the model**, for its certainty, or at `TEST`
  as a candidate of another key replaces it. It stays in the resolved model, recorded in
  `left_out` with the reason, because the model itself may need it:
  a scan may read it to find out what the unit has, and a refresh or a check may name it. The
  client treats it as a point the unit does not have - not in `points`, never polled, refused by
  `subscribe()` and `write()`, a refresh naming it reads nothing - but does not count it among
  `unavailable_reasons`, which say what the unit lacks, not what the consumer chose.

At construction, a model refuses a candidate whose `replaces` names no other point of its
sections, one that replaces its own key with another type (a consumer stores the key with its
type), two candidates replacing one point (the alternatives would have to be weighed against each
other, which no level does), a refresh that names by key a point a candidate of another key
replaces (it would read nothing at `TEST`; labels select whichever of the two the level has), and
an identity point that is a candidate: identity points decide what the unit is, and are read at
every level. A scan step is code the model cannot inspect, so a point a candidate of another key
replaces stays readable by scans at `TEST`, as one left out for its certainty does. `Model.keys_at(level)` is every key a unit may have at a level, which
`subscribe()` checks before the scan; at `TEST` it keeps a replaced key, as the candidate's
section may not apply to the unit.

`diagnostics()` names the level, the certainty of each point the unit has, and each candidate
it uses with the key it replaces, so a report from a tester says what was tried.

### 4.5 Validation and the model walker

Point rules are checked at construction (3.1). So are the rules of a model that hold whatever
the identity, when the model is made, as `ModelError` naming every problem: a name or a
manufacturer that is empty, timing its scheduler refuses, `poll_intervals` that miss a rate its
readable points or its scan check use - over every section and every instance, whatever the
identity - or hold one nothing uses, a `scan_check` missing where the model scans or given
where it does not, candidates that replace nothing they may (4.4), and the protocol's own: for
Modbus, counts it cannot have, an answer time that is not a positive number, and a `bit_write`
missing where a point writes one bit of a holding register or given where none does. Model
rules that depend on the identity are checked when the model is resolved at the client's level,
at every `connect()`: duplicate keys (which would otherwise silently overwrite one another),
overlapping multi-register points, selectors that select nothing, and what the protocol cannot
carry. These are certain and cheap.

The **model walker**, `testing.assert_models_valid`, is what a device repository calls from
one test, with its one list of models:

```python
def test_every_model_variant_is_valid():
    assert_models_valid(MODELS, identities=IDENTITIES)
```

It resolves every model at every level, and fails for a model given twice. Besides the rules above, it samples every transform: `write(read(x))` must give `x` back for
negative, fractional and large values. A sample is a test, not a proof, so it runs in the
device repository's tests and not at every connect. Test support lives in `testing`, never in
the modules that run in production.

Because sections declare their conditions, the walker can resolve every variant — every
combination of identity values the model distinguishes — and validate each one. Instantiating
a model with a single default identity would test one variant and let a mistake in the cooling
section through.

---

### 4.6 Mapping a unit

What a register means is found on a unit by its owner: they change one thing at a time on the
unit's own panel, and the registers are read as raw words before and after, so that what changed
can be told from what did not. Which registers are read follows from the model, so no model
states them: for each address space its points read or write, and each space its protocol has on
every unit (`Model.mapped_spaces`: over micro_nabto both, as every gateway numbers its datapoints
and setpoints from 0, so a model with no points maps a controller no model knows), every number its numbering gives
an address, from the space's lowest number for as many numbers as the caller states, or up to the
highest number a point reads or writes where that is higher. No number in between is skipped, as
a register no one knows can be anywhere; for micro_nabto these are the gateway's own numbers, from
0, never a manual's Modbus numbers.

`Client.map_areas(limit=...)` and `Client.read_mapped(found)` are the only things that read them,
so a unit nobody maps is read exactly as before. Each runs as a polling pass of its own, through
the device's requests, paced and tried again when busy as every read is, and never writes. A
request answered busy after its tries, left unanswered, or answered so that it cannot be read
stops it with `CannotConnectError`: a mapping is worth less than the unit's own work, and the
owner decides when to try again. Over Modbus a 0x04 answer stops it too, which is a limit for
mapping a Modbus unit.

A device refuses a whole request for one register it does not have, and halves a refused request
until each refusal is pinned to one register: two requests for each absent register in a run of
them. So `map_areas` reads in requests as large as the model reads, and after a request that held
an absent register from one register at a time, doubling while each answers: a run of absent
registers costs one request each, and a run of present ones a few. With a limit of 300 the first
read of a unit whose registers are sparse costs several hundred requests, a few seconds on a
quick gateway and a few minutes on a slow one; `read_mapped` then reads only the registers found,
in a few requests.

Registers answered with only zeros where they held values open an episode of zeros on the
micro_nabto device: it answers `BUSY` with a `retry_after`. A mapping waits that long and
reads them again, until values come or the device takes the zeros at its model's
`RereadZeros.within`. So zeros the owner's change brought are taken, and the zeros of a gateway
that holds nothing yet at the start of a session are recorded only if they last that long: 7.5 s
for a Nilan gateway, whose session start was once seen answering zeros for about 10 s. As the
client's polls keep a session going, a mapping rarely meets a new one.

What a read found is an `event_connect.Snapshot`, and `difference()` gives what changed between
two; both are protocol-free.

### 4.7 Capture

**Provisional.** The rule API and the captured data may change without a deprecation period
until capture has served at least two models.

Capture answers what a unit did when something happened - a fault, a flag, a setting changed -
over days or weeks, including in registers no model describes yet. It is a tool for debugging
and bug reports, not for daily use, and it is not tied to the log level. A client's `capture` is
off until the consumer starts it, and while off nothing of it runs: no map, no condition
checked, no read, no point polled for it; a unit is read exactly as without it.

**Rules.** A rule is a condition over the unit's current values, with a stable key, a name and
a follow-up in whole seconds (120 by default). A capture starts when the condition comes to hold
and ends when it no longer does, so start, follow-up and end follow from any condition. Conditions
are small composable objects: `Equals`, `NotEquals`, `In`, `Above`, `Below`, joined by `All`,
`Any` and `Not`; a key is a point's key or a `RawAddress`, a register no point describes. A
`Condition` is a protocol - `keys()`, `holds(values)`, `describe()` - so a model can write its own
and a new kind is a new class, never a breaking change; `keys()` says what to read, and
`describe()` labels each capture. `Changed(*keys)` is the one condition with no end: any change
of what it watches starts a capture with a start and a follow-up read. It keeps the last value it
saw, so it is a rule's whole condition, never part of another. A model declares its rules as
data, in `capture_rules`; the library adds `"settings_changed"`, a `Changed` over every point the
unit has that can be read and written and is not secret. The model refuses, when it is made,
rules that share a key or take the built-in one, and a rule that reads a key no readable point
has, a secret point, or a raw register outside its mapped spaces or numbering. The consumer may
enable a set of rule keys; a key no rule has is ignored, so a list stored by a consumer survives a
model that drops a rule, and a new rule is on unless a list leaves it out.

A rule is checked once a polling pass, after its reads, against the values with quality `GOOD`;
while any value a condition reads is not good, what held before stands, so a lost answer neither
starts nor ends a capture. The first check after capture starts only sets what holds: a
condition true from the start has no "before". The points the enabled rules read are polled
while capture is on, at their own rates, and the raw registers they read at the model's fastest
rate: a rule over a value nobody reads would otherwise never be checked.

**The map.** A capture reads every register the unit has, so the unit is mapped once when
capture starts: `Mapper` (4.6), from the lowest number of each mapped space for `map_limit`
numbers, the whole space by default. It runs one read a polling pass, after the pass's own
reads and those of capture, so polling goes on and the map may take minutes on a slow gateway.
A read that fails is sent again a minute later; after three failures in a row the map waits 30
minutes, a guess, and goes on where it stopped, so that a gateway down for a while does not
leave capture without a map for weeks; it goes on at once when the unit is connected again
after it counted as gone, or is scanned again, and every capture meanwhile says why it has no
full read. A unit that keeps failing while it answers polling is asked three times each 30
minutes, not more. The map keeps the model, the identity and the limit it was made for; another
of any, as after a firmware update that changes the identity, maps the unit again. After the
map, a full read is taken at once: the baseline. Registers any secret point of the model covers
are never in the map, whether or not the unit's sections include that point, and the value of a
secret identity point is in no capture and in no map.

**A capture.** When a rule starts, every mapped register is read in one polling pass, before
any read of the map; several captures due in one pass share the read. The follow-up is read
`follow_up_s` after the start, from the same plan the host's clock drives (`seconds_until_next_poll()`),
even when the condition has ended before it; the end read follows when the condition no longer
holds. Each read keeps the registers that changed, old and new raw words, with every point that
covers the register and what it reads, by its key: the start read against the full read before
it, the follow-up and the end read against the start read, or the full read before them where
the start read failed. So each capture stands alone, and any can be dropped. A measured value -
a point that cannot be written, with a deadband - that moved less than its deadband is left out;
a setting, a flag or a code never is. A register no point describes is left out when it moved
less than the setting `raw_deadband`, which is 0 by default: no default suits a register whose
meaning is unknown, and a flag moves by 1. A full read that fails or goes unanswered leaves its
capture incomplete with the reason; polling goes on. A read keeps its changes, the lowest
address first, up to a twentieth of `max_bytes`, and says with `truncated` and `left_out` how
many it did not keep, so that no read, not even of a capture still taking its reads, can fill
the cap alone.

**What is kept.** Of each rule, the first 10 captures always, and the latest up to
`captures_per_rule` (10 to 200, 50 by default); a rule of `Changed` keeps the latest of each value
apart, so one flapping value cannot crowd out the rest. Every occurrence is counted, with when it
started and how long it lasted, and so are the captures dropped. The data has a hard cap,
`max_bytes` (10 MB by default), on its size as JSON without spaces, which `export()` never
passes. Where all of it does not fit, an export leaves things out of itself, not out of what is
held, in this order: the oldest of the latest captures, the oldest occurrences, the baseline,
the map, the newest of the captures still taking their reads, then the newest of the first
captures. Each is kept, the last of that order first, while it fits beside what was kept before
it, so something is left out only where what comes later leaves no room for it: the first
captures stay whenever leaving the baseline and the map out is enough. The summary's `omitted`
names the parts left out and `left_out` counts the captures and occurrences; each rule's
counters stay, counting what is left out as dropped. Should even the summary pass the cap, the
export is `format_version` and a summary of `running` and `omitted: ["everything"]` alone. An
export that fits is measured once; one that does not is measured again after it leaves things
out, which is usually enough, and leaves more out each time it is not.
What is held is dropped for good only where its captures and occurrences alone pass the cap,
which leaving the baseline and the map out could not help: the oldest of the latest captures,
the oldest occurrences, then the newest of the first captures, so the memory held stays near
the cap.

**The data.** The library has no file access: `export()` hands the consumer a new copy, plain
data JSON holds, which it may write while polling goes on changing what is held; `subscribe()`
tells it when there is something to save. The top-level keys are `format_version`, `summary` -
the settings, the map's state, each rule's counters - `occurrences` and `captures` by rule key,
`map` and `baseline`; `summary()` gives the first two alone, so a reader can ask for the small
part first. `load()` takes an export, while capture is off: of an unknown or newer format, or
malformed, it raises `CaptureFormatError` and changes nothing. The map is kept, the baseline is
not: after a restart the first full read is the new "before", and a change made while the
consumer was down has none. A capture still taking its reads when it was exported is loaded as
cut short. `clear()` forgets the captures, counters and occurrences; while capture is off, the
map and the baseline too.

**Limits.** A change shorter than the poll interval of what a rule reads is missed. On a slow
gateway the map takes long; a capture still reads only the mapped registers.

## 5. Freshness and scheduling

### 5.1 The idea

Poll rates, write effects, triggers, reconnect and "refresh now" are one mechanism: **every
point has a time at which it becomes due for reading.**

| Cause | Effect on the due time |
|---|---|
| the point's poll rate | due when its value is older than the poll rate's interval |
| a write that disturbs it | due at write + `after`, whatever its poll rate |
| a failed read | due at its next regular read, or when the protocol asks for it sooner |
| the device answers after a silence | what failed meanwhile due now |
| a trigger | due now |
| reconnect | everything due now |
| `refresh(...)` from the consumer | the selected points due now |

This is how OPC UA works — the client states a sampling interval per monitored item and the
server schedules — and how SCADA drivers such as Kepware and Ignition treat scan rates per tag.

### 5.2 Poll rates

```python
class PollRate(Enum):
    FAST
    MEDIUM
    SLOW
    RARE
    STATIC    # read at the scan and when triggered, never on a timer
```

A fixed vocabulary, so every device's points are read the same way, and every point that can be
read names its rate; none has a default.

- The **model** states the interval of each rate its readable points and its scan check use,
  and of no other: it knows the device, and a rate it does not use has nothing to say. It is
  checked when the model is made.
- Nothing else changes them: not a consumer, not a client. How often a unit copes with being
  asked is a fact of the unit - Sentio answers 0x06 while it persists changes, and hammering it
  makes that worse - so it lives with the unit's other facts, in its model.

### 5.3 Who wants a point read

A point takes part in scheduling when something wants it: a subscriber, an explicit
`set_polling()`, or the model declaring it `poll_always`. A subscription with `poll=False`
delivers changes without causing reads on its own, which is what a "show everything"
editor needs.

Availability stays a veto over all of it.

### 5.4 The consumer's side

```python
await client.poll()                          # read whatever is due; costs nothing if nothing is
client.seconds_until_next_poll()             # how long until something is due, for sleeping
await client.refresh(PollRate.RARE)          # a "refresh now" button
await client.refresh(Labels(room=3))         # one room
await client.refresh(["a", "b"], after=2.0)  # later, e.g. from a plugin hook
```

The library still owns no timer. It owns a **plan**; the host owns the **clock** and calls
`poll()` from its own tick. One call reads everything that is due, whichever poll rate it
came from, so a fast point and a slow neighbour at the next address share one request.

`poll()` does not overlap itself: a call arriving while one is running waits for it to finish,
then makes a pass of its own only if something is still due, such as what a `refresh()` or a
write's read-back asked for meanwhile. Calls that overlap with nothing new to read make one pass.

Order within a pass: points due because of a write or a trigger first, then the most overdue.

### 5.5 Write effects

```python
Point(Key("ventilation_step", int), read=HoldingRegister(1003), write=HoldingRegister(1003),
      limits=Limits(0, 4, step=1),
      on_write=Refresh(["fan_inlet_pct", "fan_outlet_pct", "fan_inlet_rpm", "fan_outlet_rpm"],
                       until_stable=30.0))
```

One re-read after the write is not enough. A fan ramps over tens of seconds, so a single read at
two seconds catches a value halfway, and nothing more happens until its next scheduled read.
Hence two times:

```
t = 0      write step 3
t = 2 s    read the step back (the device may clamp) and the affected points
t = 4 s    again — still changing, so keep following
t = 6 s …  every `after` while the values change
           stop when two reads in a row are equal, or when `until_stable` has passed
           → the points return to their own poll rate
```

- A written point is always re-read, whether or not it lists itself, after its model's
  `read_back_after`, whatever its `on_write` says. The answer to a write
  says the request arrived, not what the device now holds: Modbus answers 0x06 with an echo
  of the request, and a micro_nabto write's answer only says whether the device took it (13.4).
- `on_write` accepts keys or a label selector.
- Without `until_stable`, the affected points are read once after `after`.
- `after` defaults to `read_back_after`, which the model states. How long a device takes to
  show a write is known to no one but its model's author, so a model cannot be made without it; `testing.measure_read_back` measures it on a real device, writing to a
  point the author chooses.

### 5.6 Triggers

A cheap point that changes when expensive ones do:

```python
Point(Key("alarm_summary", bool), read=DiscreteInput(1), data_type=DataType.BOOL,
      poll_rate=PollRate.FAST, on_change=Refresh(Labels(kind="alarm")))
```

The 77 alarm inputs can then sit in `STATIC` and cost nothing until the summary moves. The same
fits a change counter, a "configuration changed" timestamp, or an alarm count.

`on_change` takes the same `Refresh` as a write effect, plus `when`: any change, rising or
falling. Its `after` defaults to 0 — a trigger reads at once.

Anything the declarative form cannot say, a plugin does in code: it subscribes to the point and
calls `refresh(...)`. The declarative form compiles to those same calls, so there is one
mechanism, not two.

### 5.7 Time

Two clocks, for two jobs, both from one injectable `Clock`:

| | Python | Used for |
|---|---|---|
| **monotonic** | `time.monotonic()` — seconds as `float`, never moves backwards | due times, `after`, `until_stable`, intervals, how long a breaker stays open |
| **wall** | `datetime.now(timezone.utc)` | `DataValue.timestamp` — a moment a person or a database reads |

Scheduling must not run on the wall clock. It can jump: a Raspberry Pi without a real-time
clock boots at a stale time and jumps forward when NTP syncs, and an administrator can set it
by hand. On the wall clock, that jump makes every point overdue at once, or none due for hours.
The monotonic clock is immune, and it never leaves the library.

```python
class Clock(Protocol):
    def monotonic(self) -> float: ...
    def now(self) -> datetime: ...

client = Client(device, SENTIO, offline_after_intervals=3, clock=FakeClock())   # tests: advance time by hand
clock.advance(seconds=2)                                # moves both clocks together
```

Without a `clock` argument the client uses the system clocks.

---

## 6. Values and events

### 6.1 Every value carries its quality

```python
@dataclass(frozen=True)
class DataValue[T]:
    value: T | None                # of the key's type, see 3.8
    quality: Quality
    timestamp: datetime            # when the device answered; timezone-aware UTC
    raw: tuple[int, ...] = ()      # what the device answered, before decoding
```

`timestamp` is a `datetime` in UTC, Python's own type for a moment in time. Scheduling does not
use it: see 5.7. `raw` is kept for `NO_DATA` too, so a sentinel or a state no enum names yet is
still there to see and to report.

This is OPC UA's DataValue, and it applies to every read, a scan step's included.

| Quality | Cause | A consumer shows |
|---|---|---|
| `GOOD` | the device answered with a valid value | the value |
| `NO_DATA` | the device answered with a number outside the point's `valid_raw`, or no state names | unknown |
| `OFFLINE` | 0x04: the device answered, but what is behind the register does not respond | unavailable |
| `STALE` | the last attempt failed (timeout, other error); the previous value is kept | unavailable after its own tolerance, see 6.3 |
| `MISSING` | 0x02: this unit does not have the register | nothing: it builds nothing for it |

### 6.2 Change events

Subscribers are told when the value **or the quality** changes. A point going offline is an
event even if its last value was the same.

`deadband` suppresses changes smaller than itself, so a temperature flickering between 21.49 and
21.50 does not produce an event every tick. Quality changes always pass.

The callback receives the old and the new `DataValue`.

### 6.3 In a consumer

- One task per device runs `run()`, which polls whenever something is due and is woken when a
  subscription, a refresh or a write makes something due sooner; a consumer with a loop of its
  own calls `poll()`, sleeping for `seconds_until_next_poll()`.
- What the consumer shows subscribes, and updates from the callback, so it changes only when
  its own value does.
- What to build from `can_read` / `can_write`; unit, limits, step and device from the point.
- One lost packet does not flap a value: a `STALE` value is the last good one, read again within
  seconds, and the device counts as unreachable only after `offline_after_intervals` of its
  model's fastest interval. A consumer that wants one value shown as unavailable sooner has its consecutive failure
  count, the one the schedule keeps.
- **Whether the device is reachable** is `Status.CONNECTED`, and it is decided by answers, never
  by the socket: a TCP socket stays open for minutes after a cable is pulled. It turns False only
  once nothing has been answered for `offline_after_intervals` - stated by whoever creates the
  client - of its model's fastest interval, counted from the first unanswered pass or write, so
  one lost packet does not make the device unavailable; the first answer makes it True again and
  makes every value due. Each change is logged once, not on every failed read.
- **After `disconnect()`** `Status.CONNECTED` is False, and `poll`, `refresh` and `write` raise
  `NotConnectedError` until `connect()`: nothing reopens the link behind the consumer's back.
  `points`, `model` and `seconds_until_next_poll` raise it until the first `connect()`, `value()`
  is None for a key with no value, and `subscribe()` raises `KeyError` for a key none of the
  client's models has - every key of every section and instance counts, whatever the identity.
  These are the shared rules of event_connect's `DeviceClient`, which the client is.

---

## 7. Writes

```python
await client.write(ROOM_3_TEMP_TARGET, 21.5)          # Key("room_3_temp_target", float)
```

1. Refused at once in read-only mode (7.4).
2. Validated against `limits`, in engineering units.
3. Run backwards through the pipeline (3.5).
4. Sent with the function code for the space and the device's write policy.
5. Its effects scheduled (5.5).

**Write policy**, per model, which states each choice:

| Write | Sent with |
|---|---|
| one holding register | `SingleWrite.FC06`: `0x06`; `SingleWrite.FC16`: `0x10`, for devices that only implement 0x10 |
| several holding registers | `0x10` |
| one coil | `0x05` |
| one bit inside a holding register | `BitWrite.MASK`: `0x16` Mask Write, atomic on the device; `BitWrite.READ_MODIFY_WRITE`: read, change, write, serialised per register, for devices without 0x16; `None` for a model with no such point |

**Coalescing** applies to `WriteKind.STATE` only (3.6). Writes to one device are sent in order.
A write the device answers `BUSY` is sent again, before later writes, as the chosen model's
`write_retry` says: a `Retry`, required, that counts the sendings and the time since the first;
`NO_RETRY` sends it once. A setting overtaken by a newer one meanwhile is not sent again: the newer one goes
instead, and both callers get its outcome.

**While a point is written** it is not read, and what a read begun before the write answered
for it is dropped: it may be the value from before. Once the device takes a setting, the point
holds the value written, as the device will read it, until the read-back.

**Sequences:** some devices need unlock → write → save. `client.write_sequence([Write(key, value),
...])` sends an ordered list as one operation and stops at the first refusal; each `Write` is
typed by its key.

### 7.4 Read-only mode

```python
client = Client(device, SENTIO, offline_after_intervals=3, read_only=True)
```

Every write raises `ReadOnlyError` before anything reaches the connection. It is the rule we
already follow for the live Sentio and Nilan installations, made into a feature: live tests use
it instead of monkeypatching write methods, and a user who only wants monitoring can turn it on.

---

## 8. Topology

The Modbus unit id is a field of every request, not a property of the connection. pymodbus
already takes it per call; only our transport pins it at construction.

```python
gateway = ModbusTcpConnection(host, port, connect_timeout=3.0, frame_gap=0.0)   # one link; the host owns and closes it
lamps   = ModbusDevice(gateway, 1, reconnect=BREAKER, models=lamp.MODELS, timeout_margin=2.5)
fan     = ModbusDevice(gateway, 2, reconnect=BREAKER, models=fan.MODELS, timeout_margin=2.5)
blinds  = ModbusDevice(gateway, 3, reconnect=BREAKER, models=blind.MODELS, timeout_margin=2.5)
```

- The **connection** sends one request at a time, keeps an optional gap between frames (RS-485
  gateways need it), and opens the link again when a request finds it closed.
- Every request returns its **status with its response**, never through a "last call"
  property: on a shared connection that would describe whichever request finished last.
- Reachability, `OFFLINE` and failure counts belong to each device. A device behind a gateway
  can stop answering while the others go on.
- **Gateway exception codes:** 0x0B is the gateway reporting that the device behind it did not
  answer. For that device it is no answer at all, the same as a timeout on a direct link, and it
  counts towards opening its breaker: the gateway waited out its own bus timeout before saying
  so. 0x0A (no path to the device) is a configuration error.
- **A circuit breaker per device:** a device that keeps timing out is not asked for a while, so
  its timeouts do not starve every other device on the bus. On a shared RS-485 bus this is what
  keeps one dead fan from freezing the lights. Its `reconnect`, a `CircuitBreaker`, opens once
  `after` requests in a row went unanswered, and its `retry` says when it lets a probe through;
  an answer closes it. Whoever creates the device states it, as how soon to ask depends on how
  the device is reached. Busy retries are a `Retry` the model states. The client adds no retry
  of its own: one on top of the device's breaker would only ask again while it is open, and each
  refusal would keep it open longer.
- **How long a request waits** is the unit's time to answer, the model's `answers_within`, and
  the device's `timeout_margin` for the network and whatever relays it, which whoever creates
  the device states. It is given to the connection with each request, as units behind one
  gateway answer within different times. Before the model is chosen, the longest any of the
  device's models takes is waited. The connection's own `connect_timeout` is only how long the
  link is waited for to open; pymodbus waits as long for both, so the connection keeps both
  waits itself.

Every device behind a gateway shares its bus, and each request occupies it for all of them. On
a slow serial bus this is where poll rates (5.2) stop being an optimisation and become necessary.

**micro_nabto** is one device per UDP session, with no gateway to share. Where each fact below
comes from is stated: uNabto's reference implementation
([github.com/nabto/unabto](https://github.com/nabto/unabto)), or a measurement on one Nilan
CTS 402 — which other devices may not share.

- **The session ends silently when unused.** uNabto sets the timeout to 7/2 × the keep-alive
  interval the client states in its connect request, 5 s when none is stated, as here: 17.5 s.
  The CTS 402 was measured ending it between 15 and 20 s. A session unused for the connection's
  `session_idle` is established anew before the next request, so a slow poll rate never costs an
  unanswered read.
- UDP loses datagrams. An unanswered request is sent again, `retries` times, each waited for
  `timeout`; then the session is established anew, at an address found by the device id if it
  has changed - searched for `rediscovery_timeout`, asked again every `rediscovery_resend` -
  before the device counts as unreachable. None of these is known before the model is, so
  whoever creates the connection states them all, with `answer_wait` for a request that brings
  none of its own, such as the handshake; `discover` too states how long it searches and how
  often it asks again.
- **Every answer is checked** against uNabto's checksum (a 16-bit sum) and padding (to an
  even length); a damaged one counts as lost. Ahead of every answer the CTS 402 sends uNabto's
  NOTIFY_MICRO_ACK, "the Micro has received the request, but the answer isn't ready yet"; after
  it the request is not sent again, and its answer is waited for up to the model's
  `answer_wait`, never shorter than the connection's timeout.
  A Nilan CTS 602's gateway answered 21,000 reads within 245 ms, so a model can wait far less.
- **Each register is asked for once.** Points that share a register share it in the request,
  and each gets its value from the one answer.
- **One unknown address refuses a whole read** on the CTS 402, answered with a count of 0.
  A refused read is halved until the refusal is pinned down, as Modbus 0x02 is; any count
  that does not match is treated the same way, so a device that answers differently is not
  misread.
- **A setpoint write waits for its answer**, which starts with a status. Which statuses mean
  the device took the write is its model's `write_taken`, with no default, as devices differ:
  a CTS 402 answered 0 to writes it took, and a Genvex Optima 270 answered 0x01 to every write,
  each of which it took. A CTS 402 answered 0x63 and 0x85 to writes it did not take - they are
  not uNabto's codes, which it sends as exceptions - and took the same write on a later try; so
  a write answered with a status its model does not name is `BUSY`, naming the status, and the
  client may send it again.
- **The handshake has a breaker too:** the connection's `reconnect` opens once `after`
  handshakes in a row failed, and requests fail at once until its `retry` lets a handshake
  through.

---

## 9. Diagnostics

Per device, and from the client as `diagnostics()`: requests, failures by kind, average and
longest latency, the consecutive failure count, and the breaker in its own words - whether it is
`open`, for how long more (`open_for`, infinite once it gave up), its `openings` since the last
answer, whether it `gave_up`, and the requests `refused_while_open`; for micro_nabto these are
the breaker over handshakes. For micro_nabto also: resends,
acknowledgements, the wait for a later answer in use and how it went; how often the device went
silent and the longest silence; handshakes it refused, by status; and of answers of only zeros,
the time allowed, how many readings again were sent, how each episode ended (values at once,
values after waiting, values in halves, zeros taken), how many are open, the longest until
values, the largest request answered with values and the smallest answered with zeros. Per point:
last quality and when it was last good. The client adds its level, the certainty of each point
the unit has and each candidate it uses (4.4), and the writes it sent: the latest five per key,
each with the value asked for, what was sent, how many times, how it ended with the device's
answer, and the first answered read of the key after it. A tester's report then shows whether a
write reached the unit and held, without the tester describing it. Of a point marked `secret`,
such as a password, only when it was sent, how often and how it ended are kept: never the value,
what was sent or what was read after it, so a report can be shared as it is. This is what a bug
report needs — without a host address in it.

micro_nabto logs each read's answer at debug: how old the session is, why it was established and
how long after the answer before it, which of its requests this was, the sequence number, how many
times the request was sent, whether the device acknowledged it first, how long the answer took,
and the answer in hex with the header's flags. A ping's answer carries the email, so only answers
to reads are logged.

Whatever explains an outcome is logged as a warning, once a time it happens, so that Home
Assistant's log tells it without debug and a unit without the fault never logs it:
- **A request left unanswered**, with the session it was in, which of its requests it was, how
  many times it was sent and how long after the last answer; then nothing more until the device
  answers again, which is logged with how long it was silent and how many requests went
  unanswered. The connection keeps this record itself, at once and with what only the protocol
  knows, while the client's reachability says only whether the device counts as answering, and
  only after `offline_after_intervals` of its model's fastest interval.
- **A handshake refused** for anything but the email, with uNabto's status: 0x8009 is a device
  with no session free, as one is while old sessions have yet to time out. It is tried again
  when the connection's `reconnect` says. Only 0x8004 is a refused email, `AuthenticationError`.
- **An answer of only zeros** to a read of more than one register, where those registers held
  values: the registers by count and address, the points, the requests of the read it belongs
  to, the five requests before it with what each answered, the library's version, and the
  exchange. Then the outcome, below.

The cause of such zeros is not known for sure. A Nilan CTS 602's gateway answered the first reads
of a new session with zeros, at once and again 18 ms later, and with values 10 s later; it answers
within milliseconds, so from what it holds, not from the controller, and the zeros are taken to
mean it holds nothing yet. Too many registers in one request, or one address, would give zeros
too; the warnings carry what tells them apart. The answer is not taken at once:
- **To a read sent again**, the request is kept open for a later answer, up to
  `later_answer_wait`: a gateway that got both sendings may answer both, and the zeros need not be
  the answer that holds the values. A later answer to it with values is taken, and the warning
  says so and how long it was waited for. The wait is the model's `later_answer_wait`, given to
  the connection with each read.
- **Otherwise**, the registers are read again at once, which a single bad answer does not
  survive. If they are zeros again, the points answer `BUSY` with `retry_after`: the client keeps
  their last values, as `STALE`, and reads them again half a second after the zeros, then once a
  second, as the model's `RereadZeros` says. Nothing waits: other points, writes and refreshes go on, and any reading of those
  registers in between counts, without moving the time. The first values end it, and the warning
  says how long after the zeros they came and what each reading before them answered, so the
  device's time is known to within a second.
- **At the rule's `within`** after the zeros - for a Nilan, 7.5 s, short of the 10 s between two
  fast polls - the registers are read in two halves. Values from the halves are taken, and the
  warning says the request was too many registers for the device; its model then sets
  `max_registers`, which holds however many points it gains. Zeros from the halves are taken as
  what the unit reads. A model whose unit answers zeros only where they are takes them at
  once with `TAKE_ZEROS`.

---

## 10. Testing

- **Simulators** are the standard doubles: `SimulatedModbusDevice`, a register image that refuses
  requests the way real units do, several of them behind a `SimulatedModbusGateway`; and
  `SimulatedMicroNabtoDevice` on a localhost UDP port, answering byte for byte as a real device.
- **An injectable clock** (5.7), so scheduling, `after`, `until_stable` and the breakers are tested
  without waiting.
- **The model walker** (4.5) in every device repository.
- **The key migration test** (3.8) for Sentio and Nilan.
- **Live tests** stay read-only, opt-in, and use read-only mode.

---

## 11. Subtleties the protocols must survive

A library that gets these wrong is worse than none.

| Subtlety | How it is handled |
|---|---|
| `0x02`: the register is absent | `MISSING`, recorded as unavailable and not polled again; its instance's scan is checked at once |
| `0x01`: the function is unsupported | `UNSUPPORTED`, recorded like a missing register |
| `0x04`: what is behind the register is not answering | `OFFLINE`; the point stays polled |
| `0x06`: busy | a read is tried again as the model's `busy` says, then `BUSY`; a write is `BUSY` at once, and the client sends it again as the model's `write_retry` says |
| `0x0B`: the gateway's device did not answer | `NO_ANSWER`, counted towards opening the device's breaker |
| No answer at all | `NO_ANSWER`; the value goes `STALE`; reachability follows answers, never the socket |
| One bad address refuses a whole request | the request is halved until the refusal is pinned down: a few absent addresses among many cost few requests, though a request where every address is absent costs about twice as many as reading each alone |
| A micro_nabto read answered with only zeros where values were | a later answer to a read sent again is taken if it holds values; otherwise read again at once, then the last values kept as STALE and the registers read again as `RereadZeros` says, without holding anything up, until values come or, at the rule's `within`, two halves are read and their answer taken; logged as warnings |
| Devices accept different request sizes | `max_registers` / `max_bits` per model |
| Four address spaces | one access class each; never batched together |
| Word order and byte order | per point |
| Sixteen flags in one register | `DataType.bit(n)`; points sharing an address are read once |
| A value meaning "no reading" | a number outside `valid_raw` gives `NO_DATA`, distinct from `MISSING` |
| Read and write at different addresses | a read side and a write side |
| Manuals number registers in their own ways | `RegisterNumbering`, once per model |
| A reply arriving after its timeout | the link is dropped, so it never answers the next request |
| One silent device behind a gateway | a breaker per device; the others are not slowed |
| A slot index is not an identity (peripherals reorder) | the model's: a serial number is the identity |

---

## 12. Out of scope

- **A device's vocabulary.** A room, a peripheral, a heating circuit belong to the model; the
  library offers labels to select by.
- **Capability tables.** Which peripheral has humidity, which unit has a heat pump — model
  knowledge, changing on a different clock than the library.
- **Timers.** No polling loop and no background thread; the checks of what the unit has run
  within `poll()`, and so does capture (4.7).
- **Entity shape.** Which value becomes a sensor, a climate entity or a diagnostic is the
  integration's call.

---

## 13. Decisions and open questions

**Decided**

1. **`until_stable` is opt-in.** A write effect without it reads its points once after
   `after`; re-reading until stable is declared per effect.
2. **Time** (5.7): `DataValue.timestamp` is a UTC `datetime`; scheduling uses the monotonic
   clock; both come from one injectable `Clock`.
3. **micro_nabto access covers Nilan and Genvex.** Every point of their controllers is one
   register at object 0, signed or not, with a scale and an offset; a setting adds a write address
   and its limits. `DatapointRegister(a)` / `SetpointRegister(a)`, with the object defaulting to 0
   and the length following from the data type, covers all of it.

   A controller's model is chosen from four handshake values - device model, device number, slave
   device number, slave device model - without reading a register; a CTS 402 reports 1140 /
   72270 / 1. A `ModelSelector` over the handshake identity expresses that choice.
4. **A micro_nabto write is confirmed** by its answer's status (8), not only by the read-back.

**Open**

5. **Deadband default:** none (every change reported), or a default per unit?
   Proposed: none; a model sets it on the points whose device is noisy.
