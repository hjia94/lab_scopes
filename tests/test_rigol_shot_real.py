"""Real-hardware checks for RigolDHO800.read_shot (BYTE, full record, connection kept open).

Skipped unless RIGOL_SCOPE_IP is set. One connection per test, no connect loop:

    RIGOL_SCOPE_IP=<address> pytest tests/test_rigol_shot_real.py -v -s

test_read_shot_same_record (no trigger needed)
    :STOP, then on ONE connection: read_channels(fmt='BYTE') as the reference, then
    read_shot RIGOL_SHOT_ROUNDS times (default 3; the first includes the per-connection
    setup). Asserts every read_shot returns the reference's codes and calibration and the
    median shot (setup excluded) is within RIGOL_SHOT_BUDGET_S (default 0.7 s). With
    RIGOL_SHOT_WINDOW="t_start,t_stop" (s) it also reads that window RIGOL_SHOT_ROUNDS times
    and checks it is an exact slice of the full record with a matching time axis. :RUN at the end.

test_live_shots (needs real triggers; skipped unless RIGOL_LIVE_SHOTS is set, e.g. 10)
    On ONE connection, per shot: :RUN, then :TRIGger:STATus? 50 ms apart until it is no
    longer STOP (the re-arm time, to about 75 ms; gives up after
    RIGOL_REARM_MAX_S, default 0.5 s), wait RIGOL_SHOT_PERIOD_S (default 1.0 s) from the
    :RUN, then read_shot (timed; the RIGOL_SHOT_WINDOW window if set). Prints whether
    each record differs from the previous one (a new trigger was captured). The loop is not paced by the plasma, so a shot can land
    while the scope is not armed: a few "NO" records are expected. Asserts every
    read after the first (which includes the setup) is within the budget. :RUN at the end.

After a failure the scope is left running: one new connection, RIGOL_GAP_S (default 3 s)
later, sends :RUN.
"""

import os
import statistics
import time

import pytest

from lab_scopes.rigol import RigolDHO800

SCOPE_IP = os.environ.get("RIGOL_SCOPE_IP", "")
ROUNDS = int(os.environ.get("RIGOL_SHOT_ROUNDS", "3"))
BUDGET_S = float(os.environ.get("RIGOL_SHOT_BUDGET_S", "0.7"))
LIVE_SHOTS = int(os.environ.get("RIGOL_LIVE_SHOTS", "0"))
PERIOD_S = float(os.environ.get("RIGOL_SHOT_PERIOD_S", "1.0"))
GAP_S = float(os.environ.get("RIGOL_GAP_S", "3"))
REARM_MAX_S = float(os.environ.get("RIGOL_REARM_MAX_S", "0.5"))
# "t_start,t_stop" in s, e.g. "-0.008,0.092": also read that window (same-record test) and
# use it in the live loop.
WINDOW = tuple(float(t) for t in os.environ["RIGOL_SHOT_WINDOW"].split(",")) \
    if os.environ.get("RIGOL_SHOT_WINDOW") else None
CHANNELS = ["C1", "C2"]
CAL_KEYS = ("x_increment", "x_origin", "x_reference", "y_increment", "y_origin", "y_reference")

pytestmark = pytest.mark.skipif(not SCOPE_IP, reason="set RIGOL_SCOPE_IP to test a real Rigol scope")


def _leave_running(scope):
    """:RUN on this connection if it is still open, else on one new connection after RIGOL_GAP_S."""
    if scope.connected:
        scope.run()
        scope.close()
        return
    time.sleep(GAP_S)
    with RigolDHO800(SCOPE_IP, verbose=False) as s:
        s.run()


def test_read_shot_same_record():
    scope = RigolDHO800(SCOPE_IP, verbose=False)
    try:
        scope.stop()
        ref = scope.read_channels(CHANNELS, fmt="BYTE")
        times = []
        for i in range(ROUNDS):
            t0 = time.monotonic()
            shot = scope.read_shot(CHANNELS)
            times.append(time.monotonic() - t0)
            print(f"\nSHOT {i + 1}{' (with setup)' if i == 0 else ''}: read C1+C2 {times[-1]:.3f} s")
            for ch in CHANNELS:
                assert shot[ch].raw.tobytes() == ref[ch].raw.tobytes(), f"shot {i + 1} {ch}: codes differ"
                for k in CAL_KEYS:
                    assert shot[ch].metadata[k] == ref[ch].metadata[k], f"shot {i + 1} {ch}: {k} differs"
        if WINDOW is not None:
            win_times = []
            for i in range(ROUNDS):
                t0 = time.monotonic()
                win = scope.read_shot(CHANNELS, window=WINDOW)
                win_times.append(time.monotonic() - t0)
                print(f"\nWINDOW {WINDOW[0]:g}..{WINDOW[1]:g} s SHOT {i + 1}"
                      f"{' (with setup)' if i == 0 else ''}: read C1+C2 {win_times[-1]:.3f} s")
                for ch in CHANNELS:
                    md = win[ch].metadata
                    first = md["window_start"] - 1
                    full = ref[ch]
                    assert win[ch].raw.tobytes() == full.raw[first:first + md["points"]].tobytes(), \
                        f"window {ch}: codes are not a slice of the full record"
                    assert abs(win[ch].time[0] - full.time[first]) < 1e-9, f"window {ch}: time axis not shifted"
                    assert win[ch].time[0] >= WINDOW[0] - md["x_increment"]
            print(f"WINDOW: {md['points']} points from sample {md['window_start']}, "
                  f"t {win[CHANNELS[0]].time[0]:.6f}..{win[CHANNELS[0]].time[-1]:.6f} s; "
                  f"median (setup excluded) {statistics.median(win_times[1:] or win_times):.3f} s")
    finally:
        _leave_running(scope)
    lean = times[1:] or times
    print(f"\n{CHANNELS}: {ref[CHANNELS[0]].points} points each, identical to read_channels BYTE")
    print(f"MEDIAN read_shot (setup excluded): {statistics.median(lean):.3f} s, budget {BUDGET_S:g} s")
    assert statistics.median(lean) <= BUDGET_S


@pytest.mark.skipif(LIVE_SHOTS <= 0, reason="set RIGOL_LIVE_SHOTS (e.g. 10) with shots firing")
def test_live_shots():
    scope = RigolDHO800(SCOPE_IP, verbose=False)
    reads, rearms, new_records = [], [], 0
    previous = None
    try:
        for i in range(LIVE_SHOTS):
            t0 = time.monotonic()
            scope.run()  # a write with no reply: the re-arm is timed by the status polls below
            statuses = []
            while not statuses or statuses[-1] == "STOP":
                if time.monotonic() - t0 > REARM_MAX_S:
                    break
                if statuses:
                    time.sleep(0.05)  # gentle: at most ~7 queries per :RUN
                statuses.append(scope.trigger_status())
            t_rearm = time.monotonic() - t0
            armed = statuses[-1] != "STOP"
            if armed:
                rearms.append(t_rearm)
            time.sleep(max(0.0, PERIOD_S - (time.monotonic() - t0)))
            t1 = time.monotonic()
            shot = scope.read_shot(CHANNELS, window=WINDOW)
            reads.append(time.monotonic() - t1)
            codes = b"".join(shot[ch].raw.tobytes() for ch in CHANNELS)
            new = previous is None or codes != previous
            new_records += new
            previous = codes
            rearm_text = (f"re-armed {t_rearm * 1000:.0f} ms after :RUN ({statuses[-1]}, "
                          f"{len(statuses)} status queries)" if armed
                          else f"still STOP {t_rearm * 1000:.0f} ms after :RUN ({len(statuses)} status queries)")
            print(f"\nSHOT {i + 1}: {rearm_text}, read C1+C2 {reads[-1]:.3f} s, "
                  f"new record {'yes' if new else 'NO'}")
    finally:
        _leave_running(scope)
    rearm_text = (f"re-arm median {statistics.median(rearms) * 1000:.0f} ms, max {max(rearms) * 1000:.0f} ms "
                  f"({len(rearms)} of {LIVE_SHOTS} re-armed within {REARM_MAX_S:g} s)" if rearms
                  else f"never re-armed within {REARM_MAX_S:g} s")
    print(f"\n{rearm_text}; read median {statistics.median(reads):.3f} s; "
          f"{new_records} of {LIVE_SHOTS} records new")
    assert max(reads[1:] or reads) <= BUDGET_S  # the first read includes the setup


REPORT_QUERIES = (
    ":ACQuire:TYPE?", ":ACQuire:MDEPth?", ":ACQuire:SRATe?",
    ":TIMebase:MAIN:SCALe?", ":TIMebase:MAIN:OFFSet?", ":TIMebase:DELay:ENABle?",
    ":TRIGger:SWEep?", ":TRIGger:HOLDoff?",
    ":DISPlay:TYPE?", ":DISPlay:GRADing:TIME?", ":MEASure:STATistic:DISPlay?",
    *(f":CHANnel{n}:DISPlay?" for n in range(1, 5)),
    *(f":MATH{n}:DISPlay?" for n in range(1, 5)),
)


@pytest.mark.skipif(not os.environ.get("RIGOL_REPORT"), reason="set RIGOL_REPORT=1 to print the scope's settings")
def test_report_settings():
    """Read-only: settings that could slow the re-arm after :RUN, plus one screenshot.

    One connection; queries only (nothing is set, no :STOP or :RUN). Stops at the first query
    that gets no reply within 3 s. The screenshot goes to RIGOL_SCREENSHOT (default
    rigol_screen.png in the current directory).
    """
    path = os.environ.get("RIGOL_SCREENSHOT", "rigol_screen.png")
    with RigolDHO800(SCOPE_IP, verbose=False) as scope:
        print(f"\n*IDN? {scope.idn}")
        for q in REPORT_QUERIES:
            print(f"{q} {scope._query(q, timeout=3)}")
        scope.screen_png(path)
        print(f"screenshot saved to {path}")
