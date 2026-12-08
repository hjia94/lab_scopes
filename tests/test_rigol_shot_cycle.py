"""Hardware-free tests for the Rigol shot cycle: start_shots / next_shot / leave_running.

Uses the loopback fake scope of tests/test_rigol_deadline.py, with a status that follows
:SINGle as on the DHO804 (a stale STOP, then WAIT, then STOP once the shot is captured).
Covers: no :STOP/:RUN per shot, STOP counted only after a non-STOP status, the settle
check, read settings once (window from SRATe/OFFSet/MDEPth, read back), the window's
time axis, every way a shot is lost (including an unexpected PREamble x axis), a trigger timeout that keeps the connection, and the
read range restored with :RUN at the end.

    pytest tests/test_rigol_shot_cycle.py -v
"""

import time

import numpy as np
import pytest

from lab_scopes.rigol import RigolNoTrigger, RigolScopeError, RigolShotLost
from test_rigol_deadline import connect, fake, stall  # noqa: F401  (fake is a fixture)

N = 10                       # record length (:ACQuire:MDEPth?)
SRATE = 6.25e6
X_INC = 1 / SRATE
X0 = -0.038                  # record origin = OFFSet - N / (2 * SRATe)
OFFSET = X0 + N / (2 * SRATE)
WINDOW = (X0 + 3 * X_INC, X0 + 7 * X_INC)   # samples 3..6 -> STARt 4, STOP 7
FAST = dict(window=WINDOW, settle=0.01, poll_interval=0.01, io_timeout=0.5, arm_timeout=0.3)

CODES = {
    "CHANnel1": np.array([0, 1, 127, 128, 255, 200, 254, 50, 100, 3], dtype=np.uint8),
    "CHANnel2": np.array([9, 8, 0, 10, 20, 255, 128, 129, 130, 131], dtype=np.uint8),
}
YCAL = {"CHANnel1": (0.02, -10.0, 128.0), "CHANnel2": (0.04, 3.0, 128.0)}  # yinc, yorig, yref


def preamble(ch, x_origin=X0):
    yinc, yorig, yref = YCAL[ch]
    return f"0,1,1000,1,{X_INC:.6E},{x_origin:.6E},0,{yinc:.6E},{yorig:g},{yref:g}\n".encode()


def block(data):
    return b"#9%09d" % len(data) + data + b"\n"


def cycle_scope(per_arm=("STOP", "WAIT", "STOP"), data=None, preambles=None, readback=None):
    """A fake whose :TRIGger:STATus? replays ``per_arm`` after each :SINGle (last value repeats).
    ``data``/``preambles``: {channel: callable(state) -> bytes} overrides. Returns (script, state)."""
    state = {"src": "CHANnel1", "start": 1, "stop": N, "seq": ["STOP"], "per_arm": list(per_arm),
             "shot": 0}

    def setter(key, value):
        def run(conn):
            state[key] = value
        return run

    def single(conn):
        state["seq"] = list(state["per_arm"])
        state["shot"] += 1

    def status(conn):
        seq = state["seq"]
        conn.sendall((seq.pop(0) if len(seq) > 1 else seq[0]).encode() + b"\n")

    def send_preamble(conn):
        make = (preambles or {}).get(state["src"])
        conn.sendall(make(state) if make else preamble(state["src"]))

    def send_data(conn):
        make = (data or {}).get(state["src"])
        if make:
            reply = make(state)
            if callable(reply):
                return reply(conn)
            return conn.sendall(reply)
        conn.sendall(block(CODES[state["src"]][state["start"] - 1:state["stop"]].tobytes()))

    script = {
        **{f":WAVeform:STARt {k}": setter("start", k) for k in range(1, N + 1)},
        **{f":WAVeform:STOP {k}": setter("stop", k) for k in range(1, N + 1)},
        ":WAVeform:STARt?": lambda conn: conn.sendall(f"{(readback or {}).get('start', state['start'])}\n".encode()),
        ":WAVeform:STOP?": lambda conn: conn.sendall(f"{state['stop']}\n".encode()),
        ":WAVeform:SOURce CHANnel1": setter("src", "CHANnel1"),
        ":WAVeform:SOURce CHANnel2": setter("src", "CHANnel2"),
        ":SINGle": single,
        ":TRIGger:STATus?": status,
        ":ACQuire:SRATe?": f"{SRATE:.6E}\n".encode(),
        ":TIMebase:MAIN:OFFSet?": f"{OFFSET:.7E}\n".encode(),
        ":ACQuire:MDEPth?": b"1.0000E+01\n",
        ":WAVeform:PREamble?": send_preamble,
        ":WAVeform:DATA?": send_data,
    }
    return script, state


SETUP = [":WAVeform:MODE MAXimum", ":WAVeform:FORMat BYTE", ":ACQuire:SRATe?", ":TIMebase:MAIN:OFFSet?",
         ":ACQuire:MDEPth?", ":WAVeform:STARt 1", ":WAVeform:STOP 7", ":WAVeform:STARt 4",
         ":WAVeform:STARt?", ":WAVeform:STOP?"]
READ = [":WAVeform:SOURce CHANnel1", ":WAVeform:PREamble?", ":WAVeform:DATA?",
        ":WAVeform:SOURce CHANnel2", ":WAVeform:PREamble?", ":WAVeform:DATA?"]
END = [":STOP", ":TRIGger:STATus?", ":ACQuire:MDEPth?", ":WAVeform:STARt 1", ":WAVeform:STOP 10",
       ":WAVeform:STARt?", ":WAVeform:STOP?", ":RUN"]
WAIT = [":TRIGger:STATus?"] * 4  # stale STOP, WAIT, STOP (captured), STOP after the settle


def test_cycle_reads_window_and_rearms_without_stop_or_run(fake):
    script, _ = cycle_scope()
    server = fake(script)
    with connect(server) as scope:
        scope.start_shots(["C1", "C2"], **FAST)
        shots = [scope.next_shot(), scope.next_shot()]
    assert server.closed.wait(1.0)
    assert server.lines() == (["*IDN?", ":SINGle"] + WAIT + SETUP + READ + [":SINGle"]
                              + WAIT + READ + [":SINGle"]
                              # leaving the context ends the cycle: full range back, running
                              + END)
    for shot in shots:
        assert shot.stop_time > 0 and shot.read_s >= 0
        assert list(shot.waves) == ["C1", "C2"]
        for key, ch in (("C1", "CHANnel1"), ("C2", "CHANnel2")):
            wf = shot.waves[key]
            yinc, yorig, yref = YCAL[ch]
            np.testing.assert_array_equal(wf.raw, CODES[ch][3:7])  # 0xFF bytes intact
            np.testing.assert_allclose(wf.voltage, (CODES[ch][3:7] - yorig - yref) * yinc)
            # PREamble x_origin is the full record's: the axis is shifted by STARt - 1 samples.
            np.testing.assert_allclose(wf.time, X0 + (3 + np.arange(4)) * X_INC, rtol=0, atol=1e-12)
            md = wf.metadata
            assert md["points"] == 4 and md["window_start"] == 4 and md["record_points"] == N
            assert md["record_x_origin"] == pytest.approx(X0) and md["x_origin"] == pytest.approx(X0 + 3 * X_INC)


def _block_header_then_stall(state):
    return lambda conn: (conn.sendall(b"#9000000004\x01\x02"), time.sleep(2))


@pytest.mark.parametrize("bad, detail", [
    (lambda state: b"#9000000000\n", "empty TMC block"),                        # 0-byte block
    (lambda state: stall(2.0), "No TMC header"),                                # no reply
    (_block_header_then_stall, "Incomplete binary block"),                      # partial block
    (lambda state: block(bytes(3)), "block declared 3 bytes"),                  # wrong size
    # more bytes than declared (bench 2026-12-07: terminator b'\xaf')
    (lambda state: b"#9000000004" + bytes(5) + b"\n", "declared 4 data bytes, then 2 bytes arrived where one newline belongs"),
], ids=["zero-byte", "no-reply", "partial", "wrong-size", "extra-bytes"])
def test_bad_data_reply_is_a_lost_shot_and_closes(fake, bad, detail):
    script, _ = cycle_scope(data={"CHANnel2": bad})
    server = fake(script)
    scope = connect(server)
    scope.start_shots(["C1", "C2"], **FAST)
    t0 = time.monotonic()
    with pytest.raises(RigolShotLost) as err:
        scope.next_shot()
    assert time.monotonic() - t0 < 1.5  # io_timeout 0.5 s, not the 15 s default
    assert "CHANnel2: :WAVeform:DATA? (window 4 points)" in str(err.value) and detail in str(err.value)
    assert not scope.connected
    assert server.lines()[-1] == ":WAVeform:DATA?"  # no retry, no :SINGle on a broken link


def test_trigger_timeout_keeps_connection_armed(fake):
    script, state = cycle_scope(per_arm=("STOP", "WAIT"))
    server = fake(script)
    with connect(server) as scope:
        scope.start_shots(["C1", "C2"], **FAST)
        with pytest.raises(RigolNoTrigger):
            scope.next_shot(timeout=0.1)
        assert scope.connected
        state["seq"] = ["WAIT", "STOP"]  # the shot arrives
        shot = scope.next_shot(timeout=0.1)
    np.testing.assert_array_equal(shot.waves["C1"].raw, CODES["CHANnel1"][3:7])
    assert server.lines().count(":SINGle") == 2  # start, re-arm after the read: nothing extra


def test_never_armed_is_a_lost_shot(fake):
    script, _ = cycle_scope(per_arm=("STOP",))
    server = fake(script)
    scope = connect(server)
    scope.start_shots(["C1", "C2"], **FAST)
    with pytest.raises(RigolShotLost, match="still STOP"):
        scope.next_shot()
    assert not scope.connected
    assert not any(line.startswith(":WAVeform") for line in server.lines())


def test_not_stop_after_settle_is_a_lost_shot(fake):
    script, _ = cycle_scope(per_arm=("WAIT", "STOP", "WAIT"))
    server = fake(script)
    scope = connect(server)
    scope.start_shots(["C1", "C2"], **FAST)
    with pytest.raises(RigolShotLost, match="after STOP"):
        scope.next_shot()
    assert not scope.connected
    assert not any(line.startswith(":WAVeform") for line in server.lines())


@pytest.mark.parametrize("field", ["x_increment", "x_origin"])
def test_unexpected_preamble_x_axis_is_a_lost_shot(fake, field):
    # Bench 2026-12-06: once, the PREamble after a capture described the screen trace
    # (x_increment 100 us, not 160 ns). Lost before any data is read.
    def screen(state):
        yinc, yorig, yref = YCAL[state["src"]]
        xinc, xorg = (1e-4, X0) if field == "x_increment" else (X_INC, X0 + 1e-3)
        return f"0,1,1000,1,{xinc:.6E},{xorg:.6E},0,{yinc:.6E},{yorig:g},{yref:g}\n".encode()
    pre = lambda state: preamble(state["src"]) if state["shot"] == 1 else screen(state)  # noqa: E731
    script, _ = cycle_scope(preambles={"CHANnel1": pre})
    server = fake(script)
    scope = connect(server)
    scope.start_shots(["C1", "C2"], **FAST)
    scope.next_shot()
    with pytest.raises(RigolShotLost, match=field):
        scope.next_shot()
    assert not scope.connected
    assert server.lines()[-1] == ":WAVeform:PREamble?"  # no DATA? read against a wrong axis


def test_window_not_applied_raises(fake):
    script, _ = cycle_scope(readback={"start": 1})
    server = fake(script)
    scope = connect(server)
    scope.start_shots(["C1", "C2"], **FAST)
    with pytest.raises(RigolScopeError, match="read window not applied"):
        scope.next_shot()
    assert not scope.connected


def test_leave_running_reports_range_not_restored_and_still_runs(fake):
    script, _ = cycle_scope(readback={"start": 187501})
    server = fake(script)
    scope = connect(server)
    scope._cycle = {"setup": None}  # as after a shot cycle
    with pytest.raises(RigolScopeError, match="read range not restored: STARt/STOP 187501/10"):
        scope.leave_running()
    assert scope.connected
    scope.close()
    assert server.closed.wait(1.0)
    lines = server.lines()
    assert lines.count(":WAVeform:STARt 1") == 2  # written once more after the readback
    assert lines[-1] == ":RUN"


def test_confirmed_arm_takes_stop_on_first_poll(fake):
    # Lockstep with the LeCroy: arm and confirm, then poll only after the trigger, when the
    # Rigol has already stopped. No WAIT is seen by wait_capture, and the shot still counts.
    script, state = cycle_scope(per_arm=("STOP", "WAIT"))
    server = fake(script)
    with connect(server) as scope:
        scope.start_shots(["C1", "C2"], arm=False, **FAST)
        scope.arm(confirm=True)
        state["seq"] = ["STOP"]  # the trigger came and the record is complete
        stop_time, stop_mono = scope.wait_capture(timeout=1.0)
        shot = scope.read_capture()
        assert shot.stop_monotonic == stop_mono and shot.stop_time == stop_time
        assert shot.polls == 1
        lines = server.lines()
    np.testing.assert_array_equal(shot.waves["C2"].raw, CODES["CHANnel2"][3:7])
    i = lines.index(":SINGle")  # start_shots(arm=False) sent none
    assert lines[i:i + 5] == [":SINGle", ":TRIGger:STATus?", ":TRIGger:STATus?",  # STOP (stale), WAIT
                              ":TRIGger:STATus?",                               # STOP: captured
                              ":TRIGger:STATus?"]                               # still STOP after the settle
    assert lines.count(":SINGle") == 1  # read_capture does not re-arm


def test_confirmed_arm_that_never_leaves_stop_is_lost(fake):
    script, _ = cycle_scope(per_arm=("STOP",))
    server = fake(script)
    scope = connect(server)
    scope.start_shots(["C1", "C2"], arm=False, **FAST)
    with pytest.raises(RigolShotLost, match="not armed"):
        scope.arm(confirm=True)
    assert not scope.connected
