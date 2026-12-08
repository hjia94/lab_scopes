"""Real-hardware checks for the Rigol shot cycle (start_shots / next_shot / leave_running).

Skipped unless RIGOL_SCOPE_IP is set. Both tests need shots firing (any repetition rate);
both use one connection, except that the live loop reconnects once after a lost shot, as a
caller should. Neither sends :STOP/:RUN per shot or changes trigger settings; the scope is
left running with its full read range restored at the end.

    RIGOL_SCOPE_IP=<address> pytest tests/test_rigol_shot_real.py -v -s

test_same_record
    Arms with :SINGle, reads the next shot's window without re-arming, then reads the same
    stopped record in full with read_channels(fmt='BYTE'). Asserts the window is an exact
    slice of the full record and its time axis matches the full record's.

test_live_loop (skipped unless RIGOL_LIVE_SHOTS is set, e.g. 300)
    RIGOL_LIVE_SHOTS shots in a loop. After a lost shot (RigolShotLost): wait
    RIGOL_RECONNECT_WAIT_S (default 3 s), one reconnect, start again; a second lost shot in
    a row, or a failed reconnect, ends the test. Checks every shot: no codes at 0 or 255
    (clipping), no record identical to the previous one, calibration constant. Shots the scope
    missed are estimated from STOP-to-STOP gaps longer than 1.5x the median gap (not in
    lockstep: there STOP is seen at the poll, not the trigger, and skipped shots are by
    design, so no estimate and no missed check). Asserts lost
    <= RIGOL_MAX_LOST_PCT (default 3, J 2026-12-08) percent and never two in a row, missed <=
    RIGOL_MAX_MISSED_PCT (default 1) percent, no clipping, no duplicates, and that the end
    restores the read range (leave_running reads it back).

Settings (environment):
    RIGOL_SHOT_WINDOW      "t_start,t_stop" in s (default "-0.008,0.092"); "full" = whole record
    RIGOL_SETTLE_S         wait after STOP before reading (default 0.1)
    RIGOL_IO_TIMEOUT_S     limit for each per-shot reply (default 1.0)
    RIGOL_LOCKSTEP         "1": the live loop uses arm(confirm=True) / wait_capture / read_capture
    RIGOL_POLL_S           status poll interval (default 0.05)
    RIGOL_WAIT_DELAY_S     lockstep only: sleep this long between the confirmed arm and the
                           first poll (default 0). Longer than the shot spacing, the trigger
                           lands first and the first poll finds STOP, as in interf_raw
    RIGOL_NO_SHOT_S        give up when no trigger comes for this long (default 60); a guard
                           for "shots are not firing", not a shot-rate setting
"""

import hashlib
import os
import statistics
import time

import numpy as np
import pytest

from lab_scopes.rigol import RigolDHO800, RigolNoTrigger, RigolShotLost

SCOPE_IP = os.environ.get("RIGOL_SCOPE_IP", "")
_win = os.environ.get("RIGOL_SHOT_WINDOW", "-0.008,0.092")
WINDOW = None if _win.strip().lower() == "full" else tuple(float(t) for t in _win.split(","))
SETTLE_S = float(os.environ.get("RIGOL_SETTLE_S", "0.1"))
NO_SHOT_S = float(os.environ.get("RIGOL_NO_SHOT_S", "60"))
LIVE_SHOTS = int(os.environ.get("RIGOL_LIVE_SHOTS", "0"))
RECONNECT_WAIT_S = float(os.environ.get("RIGOL_RECONNECT_WAIT_S", "3"))
MAX_MISSED_PCT = float(os.environ.get("RIGOL_MAX_MISSED_PCT", "1"))
MAX_LOST_PCT = float(os.environ.get("RIGOL_MAX_LOST_PCT", "3"))
IO_TIMEOUT_S = float(os.environ.get("RIGOL_IO_TIMEOUT_S", "1.0"))
LOCKSTEP = os.environ.get("RIGOL_LOCKSTEP", "") not in ("", "0")
POLL_S = float(os.environ.get("RIGOL_POLL_S", "0.05"))
WAIT_DELAY_S = float(os.environ.get("RIGOL_WAIT_DELAY_S", "0"))
CHANNELS = ["C1", "C2"]
YCAL = ("y_increment", "y_origin", "y_reference")

pytestmark = pytest.mark.skipif(not SCOPE_IP, reason="set RIGOL_SCOPE_IP to test a real Rigol scope")


def _open():
    scope = RigolDHO800(SCOPE_IP, verbose=False)
    scope.start_shots(CHANNELS, window=WINDOW, settle=SETTLE_S, io_timeout=IO_TIMEOUT_S, poll_interval=POLL_S,
                      arm=not LOCKSTEP)
    return scope


def _finish(scope, failed):
    """Leave the scope running with its full read range: on this connection if it is healthy,
    otherwise on one new connection after RIGOL_RECONNECT_WAIT_S."""
    if scope.connected:
        scope.leave_running()
        scope.close()
    elif failed:
        time.sleep(RECONNECT_WAIT_S)
        with RigolDHO800(SCOPE_IP, verbose=False) as s:
            s.leave_running()


def test_same_record():
    scope = _open()
    failed = True
    try:
        try:
            shot = scope.next_shot(timeout=NO_SHOT_S, rearm=False)
        except RigolNoTrigger:
            pytest.fail(f"no trigger for {NO_SHOT_S:g} s: are shots firing?")
        full = scope.read_channels(CHANNELS, fmt="BYTE")  # the same stopped record, whole
        for ch in CHANNELS:
            wf, md = shot.waves[ch], shot.waves[ch].metadata
            first = md["window_start"] - 1
            assert wf.raw.tobytes() == full[ch].raw[first:first + md["points"]].tobytes(), f"{ch}: not a slice"
            assert abs(wf.time[0] - full[ch].time[first]) < md["x_increment"] / 2, f"{ch}: time axis"
            for k in YCAL:
                assert md[k] == full[ch].metadata[k], f"{ch}: {k} differs"
        wf = shot.waves[CHANNELS[0]]
        print(f"\nwindow {wf.metadata['points']} points from sample {wf.metadata['window_start']} of "
              f"{wf.metadata['record_points']}, t {wf.time[0] * 1e3:.3f}..{wf.time[-1] * 1e3:.3f} ms; "
              f"read C1+C2 {shot.read_s:.3f} s; identical to the full BYTE record")
        failed = False
    finally:
        _finish(scope, failed)


@pytest.mark.skipif(LIVE_SHOTS <= 0, reason="set RIGOL_LIVE_SHOTS (e.g. 300) with shots firing")
def test_live_loop():
    scope = _open()
    stops, reads, lost = [], [], []
    reconnects = clipped = duplicates = cal_changes = 0
    previous = cal0 = None
    lost_in_a_row = False
    first_poll = 0
    failed = True
    try:
        while len(stops) < LIVE_SHOTS:
            try:
                if LOCKSTEP:  # as interf_raw will: confirmed arm, wait, read; no re-arm inside
                    scope.arm(confirm=True)
                    time.sleep(WAIT_DELAY_S)  # > the shot spacing: the trigger lands before polling
                    scope.wait_capture(timeout=NO_SHOT_S)
                    shot = scope.read_capture()
                else:
                    shot = scope.next_shot(timeout=NO_SHOT_S)
            except RigolNoTrigger:
                pytest.fail(f"no trigger for {NO_SHOT_S:g} s: are shots firing?")
            except RigolShotLost as exc:
                lost.append(str(exc))
                print(f"\nLOST after {len(stops)} shots: {exc}")
                if lost_in_a_row:
                    raise
                lost_in_a_row = True
                time.sleep(RECONNECT_WAIT_S)
                scope = _open()  # one reconnect; if it fails, the test ends
                reconnects += 1
                continue
            lost_in_a_row = False
            first_poll += shot.polls == 1
            stops.append(shot.stop_monotonic)
            reads.append(shot.read_s)
            digest = hashlib.sha1(b"".join(shot.waves[ch].raw.tobytes() for ch in CHANNELS)).digest()
            same = digest == previous
            duplicates += same
            previous = digest
            n_clip = sum(int(np.count_nonzero((shot.waves[ch].raw == 0) | (shot.waves[ch].raw == 255)))
                         for ch in CHANNELS)
            clipped += n_clip > 0
            cal = tuple(shot.waves[ch].metadata[k] for ch in CHANNELS for k in YCAL)
            cal0 = cal0 or cal
            cal_changes += cal != cal0
            print(f"\nSHOT {len(stops)}: read C1+C2 {shot.read_s:.3f} s, {shot.polls} status polls"
                  + (f", {n_clip} clipped samples" if n_clip else "")
                  + (", SAME RECORD AS PREVIOUS" if same else "")
                  + (", CALIBRATION CHANGED" if cal != cal0 else ""))
        failed = False
    finally:
        _finish(scope, failed)
    gaps = np.diff(stops)
    median_gap = float(np.median(gaps)) if gaps.size else 0.0
    if LOCKSTEP:  # STOP times are poll times here and shots between cycles are skipped on purpose
        missed = 0
        missed_note = f"missed not estimated in lockstep (poll-to-poll median {median_gap:.3f} s)"
    else:
        missed = int(sum(round(g / median_gap) - 1 for g in gaps if g > 1.5 * median_gap)) if median_gap else 0
        missed_note = f"~{missed} missed (STOP gap > 1.5 x median {median_gap:.3f} s)"
    print(f"\n{len(stops)} shots read, {len(lost)} lost, {reconnects} reconnects, {missed_note}")
    print(f"read C1+C2 median {statistics.median(reads):.3f} s, max {max(reads):.3f} s; "
          f"{clipped} shots with clipping, {duplicates} duplicate records, {cal_changes} calibration changes; "
          f"{first_poll} shots found STOP on the first poll")
    assert len(lost) <= MAX_LOST_PCT / 100 * LIVE_SHOTS, lost
    assert missed <= MAX_MISSED_PCT / 100 * LIVE_SHOTS
    assert clipped == 0 and duplicates == 0 and cal_changes == 0
