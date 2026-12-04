"""Hardware-free tests for RigolDHO800.read_shot: the per-shot BYTE read on a connection kept open.

Uses the loopback fake scope of tests/test_rigol_deadline.py. Covers: read settings sent once
per connection, only the lean commands per shot, calibration from each channel's PREamble,
a DATA? block that is not the record length fails, and any failure closes the connection
without a retry.

    pytest tests/test_rigol_read_shot.py -v
"""

import numpy as np
import pytest

from lab_scopes.errors import ScopeConnectionError, ScopeTimeoutError
from lab_scopes.rigol import RigolDHO800, RigolScopeError
from test_rigol_deadline import connect, fake  # noqa: F401  (fake is a fixture)

N = 10  # record length (:ACQuire:MDEPth?)
# BYTE codes, including 0xFF (IAC to telnetlib) and 0x00.
CODES = {
    "CHANnel1": np.array([0, 1, 127, 128, 255, 200, 255, 50, 100, 254], dtype=np.uint8),
    "CHANnel2": np.array([255, 255, 0, 10, 20, 30, 128, 129, 130, 131], dtype=np.uint8),
}
# PREamble: format,type,points,count,xinc,xorig,xref,yinc,yorig,yref. points (1000) is not
# the record length, as on the real scope.
PRE = {
    "CHANnel1": "0,1,1000,1,1.600000E-07,-3.800000E-02,0,2.000000E-02,-10,128",
    "CHANnel2": "0,1,1000,1,1.600000E-07,-3.800000E-02,0,4.000000E-02,3,128",
}

SETUP_LINES = [":WAVeform:MODE MAXimum", ":WAVeform:FORMat BYTE", ":ACQuire:MDEPth?",
               ":WAVeform:STARt 1", f":WAVeform:STOP {N}"]


def shot_lines(channels=("CHANnel1", "CHANnel2")):
    lines = []
    for ch in channels:
        lines += [f":WAVeform:SOURce {ch}", ":WAVeform:PREamble?", ":WAVeform:DATA?"]
    return lines


def block(data):
    return b"#9%09d" % len(data) + data + b"\n"


def byte_scope(status=b"STOP\n", data=None, preambles=None):
    """Replies that follow :WAVeform:SOURce. ``data``/``preambles`` override per channel;
    a preamble value may be a list, one entry per call."""
    state = {"src": "CHANnel1", "pre_calls": {}}
    data = {**{ch: c.tobytes() for ch, c in CODES.items()}, **(data or {})}
    preambles = {**PRE, **(preambles or {})}

    def select(src):
        def run(conn):
            state["src"] = src
        return run

    def send_preamble(conn):
        src = state["src"]
        pre = preambles[src]
        if isinstance(pre, list):
            i = state["pre_calls"].get(src, 0)
            state["pre_calls"][src] = i + 1
            pre = pre[min(i, len(pre) - 1)]
        conn.sendall((pre + "\n").encode())

    return {
        ":TRIGger:STATus?": status,
        ":ACQuire:MDEPth?": b"1.0000E+01\n",
        ":WAVeform:SOURce CHANnel1": select("CHANnel1"),
        ":WAVeform:SOURce CHANnel2": select("CHANnel2"),
        ":WAVeform:PREamble?": send_preamble,
        ":WAVeform:DATA?": lambda conn: conn.sendall(block(data[state["src"]])),
    }


def expected_volts(ch):
    f = [float(x) for x in PRE[ch].split(",")]
    yinc, yorig, yref = f[7], f[8], f[9]
    return (CODES[ch].astype(np.float64) - yorig - yref) * yinc


def test_setup_once_per_connection_then_lean_shots(fake):
    server = fake(byte_scope())
    with connect(server) as scope:
        first = scope.read_shot(["C1", "C2"])
        second = scope.read_shot(["C1", "C2"])
    assert server.lines() == (["*IDN?", ":STOP", ":TRIGger:STATus?"] + SETUP_LINES + shot_lines()
                              + [":STOP", ":TRIGger:STATus?"] + shot_lines())
    for waves in (first, second):
        assert list(waves) == ["C1", "C2"]
        for key, ch in (("C1", "CHANnel1"), ("C2", "CHANnel2")):
            wf = waves[key]
            assert wf.raw.dtype == np.uint8
            np.testing.assert_array_equal(wf.raw, CODES[ch])  # 0xFF bytes intact
            np.testing.assert_allclose(wf.voltage, expected_volts(ch))  # its own PREamble
            np.testing.assert_allclose(wf.time, -0.038 + np.arange(N) * 1.6e-7)
            assert wf.metadata["points"] == N and wf.metadata["format"] == 0


@pytest.mark.parametrize("n_bytes", [N - 1, N + 1])
def test_data_block_not_record_length_fails_and_closes(fake, n_bytes):
    server = fake(byte_scope(data={"CHANnel2": bytes(n_bytes)}))
    scope = connect(server)
    with pytest.raises(RigolScopeError, match=f"returned {n_bytes} bytes, the record is {N}"):
        scope.read_shot(["C1", "C2"])
    assert not scope.connected
    assert server.closed.wait(1.0)
    # Nothing sent after the bad block: no retry, no :RUN, no reconnect.
    assert server.lines()[-1] == ":WAVeform:DATA?"
    with pytest.raises(ScopeConnectionError):
        scope.read_shot(["C1", "C2"])


def test_changed_x_increment_fails_and_closes(fake):
    changed = PRE["CHANnel1"].replace("1.600000E-07", "3.200000E-07")
    server = fake(byte_scope(preambles={"CHANnel1": [PRE["CHANnel1"], changed]}))
    scope = connect(server)
    scope.read_shot(["C1", "C2"])
    with pytest.raises(RigolScopeError, match="x_increment changed"):
        scope.read_shot(["C1", "C2"])
    assert not scope.connected
    assert server.lines()[-1] == ":WAVeform:PREamble?"  # no DATA? for a stale record length


def test_not_stopped_fails_and_closes(fake, monkeypatch):
    monkeypatch.setattr(RigolDHO800, "SHOT_STOP_TIMEOUT_S", 0.1)
    server = fake(byte_scope(status=b"RUN\n"))
    scope = connect(server)
    with pytest.raises(ScopeTimeoutError):
        scope.read_shot(["C1", "C2"])
    assert not scope.connected
    assert not any(line.startswith(":WAVeform") for line in server.lines())
