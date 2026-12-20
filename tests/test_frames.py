import numpy as np
import pytest

from screend.frames import FrameStore, Watchdog


def test_store_copies_and_reports_fps():
    st = FrameStore(4, 2)
    assert st.latest() is None
    data = bytearray(range(16))
    for i in range(61):
        st.put(data, now_mono=100 + i / 60)
    frame, _ = st.latest()
    data[0] = 99  # the store holds its own copy
    assert frame[0, 0] == 0 and frame.shape == (2, 8)
    assert st.fps(now_mono=101.0) == pytest.approx(60, rel=0.01)
    assert st.fps(now_mono=110.0) == 0.0
    assert st.age_ms(now_mono=101.5) == pytest.approx(500, abs=1)


def test_store_rejects_wrong_size():
    with pytest.raises(ValueError):
        FrameStore(4, 2).put(bytes(10))


def test_latest_is_a_private_copy():
    st = FrameStore(2, 1)
    st.put(bytes([1, 2, 3, 4]))
    a, _ = st.latest()
    a[0, 0] = 77
    b, _ = st.latest()
    assert b[0, 0] == 1


def run(wd, frames, until, step=0.1, start=0.0):
    """Feed frame times; tick every `step`; return [(t, state, action)] for ticks with an action or a state change."""
    out, last_state = [], None
    t, fi = start, 0
    while t <= until + 1e-9:
        while fi < len(frames) and frames[fi] <= t:
            wd.frame(frames[fi])
            fi += 1
        act = wd.tick(t)
        if act or wd.state != last_state:
            out.append((round(t, 1), wd.state, act))
            last_state = wd.state
        if act == "restart":
            wd.reset(t)
        t = round(t + step, 6)
    return out


def test_live_then_no_signal_then_backoff():
    wd = Watchdog(no_signal_s=0.5, restart_after_s=3, backoff_max_s=10)
    wd.reset(0.0)
    frames = [i / 60 for i in range(60)]  # one second of frames, then nothing
    ev = run(wd, frames, until=30)
    assert ev[0] == (0.0, "live", None)
    assert ev[1] == (1.5, "no_signal", None)                    # 0.5 s after the last frame
    restarts = [t for t, _, a in ev if a == "restart"]
    assert restarts == [4.0, 10.0, 20.0, 30.0]                  # gaps 3, 6, 10 (capped), 10


def test_frames_after_restart_reset_the_backoff():
    wd = Watchdog(no_signal_s=0.5, restart_after_s=3, backoff_max_s=60)
    wd.reset(0.0)
    assert run(wd, [], until=3.0)[-1] == (3.0, "no_signal", "restart")
    wd.reset(3.0)
    assert wd.next_gap() == 6
    wd.frame(3.2)
    assert wd.next_gap() == 3
    assert wd.tick(3.3) is None and wd.state == "live"


def test_starting_until_no_signal_threshold():
    wd = Watchdog(no_signal_s=0.5, restart_after_s=3)
    wd.reset(10.0)
    wd.tick(10.2)
    assert wd.state == "starting"
    wd.tick(10.6)
    assert wd.state == "no_signal"


@pytest.mark.parametrize("seconds", [0.2, 0.45])
def test_short_gaps_stay_live(seconds):
    wd = Watchdog(no_signal_s=0.5)
    wd.reset(0.0)
    wd.frame(1.0)
    assert wd.tick(1.0 + seconds) is None and wd.state == "live"
