# lab_scopes

**Reusable oscilloscope drivers and offline readers for lab data.**

Native, dependency-light drivers for LeCroy and Rigol oscilloscopes, plus
offline readers for LeCroy `.trc` and HDF5 files. No VISA runtime required —
the drivers speak the instruments' wire protocols directly over TCP.

| Instrument | Class | Transport |
| --- | --- | --- |
| LeCroy (WaveRunner / HDO / etc.) | `LeCroyScope` | native VICP / TCP |
| Rigol DHO800 / DHO900 | `RigolDHO800` | plain TCP / SCPI |

---

## Install

Requires **Python 3.11+** (developed and tested on 3.14). The only hard
dependency is `numpy`.

<!-- Not yet published to PyPI; restore once released.
```bash
pip install lab-scopes
```
-->

```bash
pip install "git+https://github.com/hjia94/lab_scopes.git"
```

Optional extras:

```bash
pip install "lab-scopes[hdf5] @ git+https://github.com/hjia94/lab_scopes.git"   # HDF5 file readers (h5py)
pip install "lab-scopes[plot] @ git+https://github.com/hjia94/lab_scopes.git"   # matplotlib helpers
pip install "lab-scopes[dev] @ git+https://github.com/hjia94/lab_scopes.git"    # pytest + h5py for the test suite
```

---

## Quick start

### LeCroy

```python
from lab_scopes.lecroy import LeCroyScope

with LeCroyScope("<scope address>") as scope:
    for trace in scope.displayed_traces():
        data, wavedesc = scope.acquire(trace)   # scaled volts + raw WAVEDESC
        time = scope.time_array(trace)
        print(trace, len(data))
```

### Rigol DHO800 / DHO900

Two ways to read: a **shot cycle** on one kept-open connection, for a scope that
an external trigger fires once per shot, or a **one-off read** of the whole
record.

#### Shot cycle (since 0.5.0)

```python
from lab_scopes.rigol import RigolDHO800, RigolNoTrigger, RigolShotLost

with RigolDHO800("<scope address>", timeout=1.0) as scope:
    scope.start_shots(["C1", "C2"], window=(-0.008, 0.092))  # arms with :SINGle
    while running:
        shot = scope.next_shot(timeout=60)    # wait for STOP, settle, read, re-arm
        ref, pla = shot.waves["C1"], shot.waves["C2"]  # Waveform: uint8 codes, volts, time
# leaving the block calls leave_running(): full read range restored, scope in RUN
```

- **One `:SINGle` per shot.** No `:STOP`/`:RUN` per shot. The scope stops by
  itself after its trigger, and the sweep setting is left as it is.
- **A time window, in BYTE.** `window=(t_start, t_stop)` is in seconds from the
  trigger (`None` reads the whole record). On the first shot the driver sets
  `:WAVeform:MODE MAXimum`, `FORMat BYTE` and `STARt`/`STOP`, while the scope is
  stopped, from `:ACQuire:SRATe?`, `:TIMebase:MAIN:OFFSet?` and
  `:ACQuire:MDEPth?`, and reads them back. `Waveform.raw` holds uint8 codes, and
  `metadata['x_origin']` is the first sample of the window.
- **Settle before reading.** The read starts `settle` (0.1 s) after STOP is
  seen. On the bench, reading at once failed about 1 read in 10.
- **No repetition rate.** Nothing depends on the shot rate. `timeout` is only
  how long to wait for a trigger.
- **Lockstep with another scope.** Call `arm(confirm=True)` right before arming
  the scope whose trigger-out fires this one. After that scope's capture, call
  `wait_capture(timeout)` and then `read_capture()`. After a confirmed arm, STOP
  on the first poll counts as the capture. `start_shots(..., arm=False)` leaves
  the first arm to you.
- **`RigolShot`** has `waves`, `read_s` and `polls`. `stop_time` and
  `stop_monotonic` are when a poll saw STOP, not when the scope triggered. Never
  use them as the capture time or to pair shots.

Errors, for `next_shot` and its three steps:

- `RigolShotLost`: the shot could not be read cleanly. That covers a 0-byte,
  partial, wrong-size or missing block, no reply, never armed, not STOP after
  the settle, or a `:WAVeform:PREamble?` that doesn't match the setup. The
  connection is closed.
- `RigolNoTrigger`: `timeout` ran out with the scope armed. The connection stays
  open and armed.
- `RigolScopeError`: the read settings could not be set. The connection is
  closed.

To reconnect, open one new `RigolDHO800` a few seconds later and call
`start_shots` again. **Never reconnect in a loop.** Rapid connect/close cycles
can jam port 5555 until the scope is power-cycled. The constructor detects a
jam and raises `ScopeProtocolError`.

Bench (DHO804, fw 00.01.05, 1M-point record at 6.25 MSa/s, window -8..92 ms =
625,000 points): C1+C2 read in a median of 0.34 s, max 0.43 s. Over 8 hours of
lockstep operation, 5,863 shots were read with no lost shot and one connection.
Earlier runs lost 2 shots in 602 (a block with extra bytes), each recovered by
one reconnect.

#### One-off read of the whole record

`read_channels` reads the **full acquisition record**, not just the on-screen
window. It batches `:WAVeform:DATA?` transfers around the firmware's
per-transfer cap and applies the calibration formula from the programming
guide.

```python
from lab_scopes.rigol import RigolDHO800

scope = RigolDHO800("<scope address>")
scope.single()                       # arm a single capture
scope.wait_until_stopped()           # block until acquisition completes
waves = scope.read_channels(scope.displayed_channels())  # {ch: Waveform}
for ch, wf in waves.items():         # Waveform: raw samples + calibration
    print(ch, wf.points)             # voltage samples vs time
scope.screen_png("capture.png")      # save a screenshot
scope.close()
```

Key methods: `run` / `stop` / `single`, `set_sweep`, `trigger_status`,
`wait_until_stopped`, `displayed_channels`, `memory_depth`, `sample_rate`,
`vertical_scale` / `vertical_offset`, `timebase_scale` / `timebase_offset`,
`read_channels` / `read_channel`, and `screen_png`.

`read_channels(channels)` reads several channels of one stopped acquisition and
sends the once-per-shot queries (stop check, memory depth, timebase) only once.
`read_channel(ch)` does the same for one channel. WORD (the default) returns
little-endian uint16 values. On the DHO804 they sit around `YREFerence` 32768
(about 15,600..50,500), not 0..4095. `fmt='BYTE'` returns uint8 codes.
`Waveform.voltage` applies the scope's calibration.

**Time limits and errors.** Every wait has its own ceiling (15 s per text query,
a byte-scaled ceiling per waveform chunk). Pass a `Deadline` to cap a whole
operation:

```python
from lab_scopes.transports import Deadline

with RigolDHO800(ip, timeout=1.0, deadline=Deadline(2.5)) as scope:  # connect + reads
    scope.stop()
    wf = scope.read_channel(1)
```

`scope.deadline` can be replaced between operations. A settle delay or retry
backoff is never shortened to fit; the operation fails instead.

Failures raise `lab_scopes.errors` types: `ScopeTimeoutError`,
`ScopeConnectionError`, `ScopeProtocolError`, and `RigolScopeError` for
device-state problems. All are `ScopeError`, a `RuntimeError`. After a
transport failure the connection is closed, and later calls raise
`ScopeConnectionError`. This is because port 5555 has no device clear, so a late
reply would otherwise answer the next query. Open a new `RigolDHO800` to
reconnect.

### Offline file readers

```python
from lab_scopes.io.lecroy_files import read_trc_data_simplified

volts, time, gain, offset = read_trc_data_simplified("capture.trc")
```

---

## What's new in 0.5.1

- **Rigol lockstep steps.** `next_shot` is split into `arm(confirm=True)`,
  `wait_capture(timeout)` and `read_capture()`, so a caller can arm the Rigol
  right before another scope and poll it only after that scope's capture.
  `next_shot` still runs all three. `start_shots(..., arm=False)` leaves the
  first arm to the caller. `RigolShot.polls` counts the status polls.

## What's new in 0.5.0

- **Rigol shot cycle.** `start_shots` / `next_shot` / `leave_running` read one
  time window per shot in BYTE on a kept-open connection, with one `:SINGle`
  per shot and no `:STOP`/`:RUN`. Lost shots raise `RigolShotLost`, and a
  trigger timeout raises `RigolNoTrigger`. See the shot cycle under Quick start.
- **Rigol time limits without signals.** An optional `Deadline` bounds a whole
  Rigol operation (connect, queries, waveform reads, settle delays), on
  Windows and Linux. Commands sent and replies decoded are unchanged.
- **Faster Rigol multi-channel reads.** `read_channels(['C1', 'C2'])` reads
  several channels of one shot with the shared queries sent once, calibration
  from one `:WAVeform:PREamble?` per channel, and no 50 ms settle delays after
  `:WAVeform:SOURce/MODE/FORMat`. The socket uses `TCP_NODELAY`, so a command
  that follows another is not held for the scope's delayed ACK
  (`RigolDHO800.tcp_nodelay = False` turns it off). Returned data and metadata
  are unchanged. Bench (DHO804, C1+C2, 1M points WORD, before `TCP_NODELAY`):
  1.80 s per shot down to 1.31 s.
- **Rigol error handling.** Timeouts, lost connections and malformed replies
  raise distinct `ScopeError` types instead of being retried silently or
  returned as partial data. A timed-out query no longer returns its default
  value, and a failed connection is closed rather than reused.
- **Rigol resync on connect.** The DHO804 delivers a reply that was cut off on
  one connection at the start of the next, so a new `RigolDHO800` discards
  pending bytes and everything before its own `*IDN?` reply. Without this, later
  replies could be one behind and still parse as valid numbers.

## What's new in 0.4.2

- **Faster LeCroy connect.** `LeCroyScope(..., n_channels=4)` skips channel-count
  detection, which could cost a full socket timeout. The VICP socket now sets
  `TCP_NODELAY`, which removes ~200 ms stalls on back-to-back writes.

## What's new in 0.4.1

- **Trigger timestamps fixed.** `wavedesc_trigger_timestamp()` now reads the
  scope's WAVEDESC clock fields as LA local time (`SCOPE_TIMEZONE`, override
  with `tz=`) instead of UTC, so it returns a true epoch. Earlier releases were
  7 h (PDT) / 8 h (PST) early; differences between scopes were unaffected.

## What's new in 0.4.0

- **Sequence / segment acquisition is back.** LeCroy multi-segment captures
  are supported via `acquire_sequence_data()` and per-segment trigger
  timestamps via `get_sequence_trigger_times()`.
- **Rigol full-memory WORD acquisition.** DHO800/DHO900 reads the complete
  deep-memory record in WORD format with the scope's calibration, not just the
  screen window.
- **Master/slave synchronized acquisition** for triggering multiple LeCroy
  scopes on the same shot (`arm_master_single`, `wait_for_stop_then_complete`).
- **8-channel LeCroy support** — C1–C8 are all captured (earlier releases
  silently dropped C5–C8 on 8-channel scopes).

<details>
<summary>Earlier releases</summary>

- **0.3.x** — 8-channel LeCroy support, master/slave arming primitives, and a
  fix for silently dropped C5–C8 channels.
- **0.2.0** — faster LeCroy waveform acquisition (optimized VICP path),
  hardened SCPI/VBS response handling, and the first real-hardware test suite.

</details>

---

## Imports

Modern package layout:

```python
from lab_scopes.lecroy import LeCroyScope, LeCroyWavedesc
from lab_scopes.rigol import RigolDHO800, RigolScope
from lab_scopes.io.lecroy_files import read_trc_data_simplified
```

Legacy flat-module shims are still shipped for gradual migration:

```python
from LeCroy_Scope import LeCroy_Scope
from LeCroy_Scope_Header import LeCroy_Scope_Header
from read_scope_data import read_trc_data_simplified
from rigol_scope import RigolScope
from rigol_dho800 import RigolDHO800
```

---

## Tests

The test files import the installed `lab_scopes` package, so you do **not**
need to clone the repo to run the hardware suites — install the package plus
`pytest`, then download the test file you want:

```bash
pip install "git+https://github.com/hjia94/lab_scopes.git" pytest
```

### LeCroy hardware suite

[tests/test_lecroy_scope_real.py](tests/test_lecroy_scope_real.py) exercises
~20 areas of the `LeCroyScope` driver against a live instrument: connection and
`*IDN?`, channel-count detection, channel/trace validation, displayed-channel
discovery, `max_samples`, vertical scale, averaging, raw and scaled acquisition
with a single-fetch raw↔scaled cross-check, header parsing, `time_array`,
sequence mode (auto-skipped if not active), and status messages. The
master/slave arming and sweep-counter completion primitives are covered offline
by [tests/test_lecroy_arm_sync.py](tests/test_lecroy_arm_sync.py) (no hardware
required).

The suite has two mutually exclusive modes selected by the `MUTATING` flag:

- `MUTATING = False` (default) runs the read-only and acquisition tests plus
  the end-of-session report.
- `MUTATING = True` runs **only** state-mutating tests: trigger-mode cycling,
  `*CAL?` self-calibration (~15 s), and the vertical-scale and averaging-count
  round-trips.

1. Download the test file into any working directory, along with
   [tests/conftest.py](tests/conftest.py) (same directory) — it registers the
   `mutating` marker and implements `MUTATING = True` filtering. Without it,
   `MUTATING = True` runs *all* tests instead of only the state-mutating ones.

2. Edit the constants at the top of `test_lecroy_scope_real.py`:

   ```python
   SCOPE_IP  = "<scope address>"  # leave None to keep every test skipped
   MUTATING  = False            # True runs ONLY the state-mutating tests
   SHOW_PLOT = False            # True plots displayed traces at end of run
   ```

   With `SHOW_PLOT = True` (and `MUTATING = False`), the run ends with a
   matplotlib figure — one subplot per displayed trace, axis units auto-scaled.

3. Run with `-s` so the end-of-session report prints live:

   ```bash
   pytest test_lecroy_scope_real.py -v -s
   ```

   The report lists per-trace metadata (samples, dt, sampling rate, vertical
   gain/offset, V/div, coupling, record type, timebase, sweeps_per_acq,
   segments), warm transfer timings (bytes / seconds / MB/s), a PASS/SKIP line
   for every test with a one-line fact, and any non-fatal warnings.

Trace selection is automatic: the suite uses the first available result of
`displayed_traces()` / `displayed_channels()`, and per-trace tests skip
individually if nothing is on screen.

### Rigol hardware tests

Each is skipped unless `RIGOL_SCOPE_IP` is set, and each module docstring
lists its settings. Run one file at a time, with `-v -s`. None of them loops
connections.

- [tests/test_rigol_shot_real.py](tests/test_rigol_shot_real.py) needs shots
  firing, at any rate. `test_same_record` checks that the window read matches
  the same record read in full. `test_live_loop` (with `RIGOL_LIVE_SHOTS=300`,
  for example) reads shots in a loop and reconnects once after a lost shot.
  It asserts limits on lost shots (`RIGOL_MAX_LOST_PCT`, default 3) and checks
  for clipping and duplicates. `RIGOL_LOCKSTEP=1` uses the lockstep steps.
- [tests/test_rigol_timing_real.py](tests/test_rigol_timing_real.py) times reads
  of one stopped record. It needs no trigger.
- [tests/test_rigol_scope_real.py](tests/test_rigol_scope_real.py) runs
  full-record WORD reads at each memory depth.

### Offline suite (no hardware)

Most of the suite needs no instrument. From a clone:

```bash
pip install -e ".[dev]"
pytest -v
```

The offline tests cover:

- `test_lecroy_scope_acquire.py` — synthetic acquire path (raw↔scaled).
- `test_lecroy_channel_detect.py` — 4-vs-8 channel detection and its
  connection-drop / unavailable-query robustness.
- `test_lecroy_arm_sync.py` — master/slave arming and sweep-counter completion.
- `test_lecroy_header.py`, `test_lecroy_trc_reader.py`,
  `test_lecroy_hdf5_reader.py` — WAVEDESC parsing and the `.trc` / HDF5 readers.
- `test_lecroy_vicp_framing.py` — VICP frame handling.
- `test_rigol_chunked_read.py` — batched Rigol waveform reads.
- `test_rigol_deadline.py` — Rigol deadlines and error handling against a
  loopback fake scope, including the exact command bytes sent.
- `test_rigol_shot_cycle.py` — the Rigol shot cycle against a fake scope: lost
  shots of every kind, trigger timeout, lockstep first poll, and
  `leave_running` restoring the read range.
- `test_legacy_imports.py`, `test_rigol_imports.py`,
  `test_imports_no_pyvisa.py` — legacy shims, Rigol exports, and that the
  package imports without `pyvisa` installed.

---

## License

MIT — see [LICENSE](LICENSE).
