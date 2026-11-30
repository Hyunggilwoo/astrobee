"""Ground-link delay: commands wait, telemetry ages, STOP still skips the queue."""
import random
import time

import astrobee_cmd as ac
import point_fly
import pytest
import zones
from link_delay import PRESETS, DelayBuffer, LinkModel
from phone_control import PhoneController, make_session
from tests.test_phone import LOCS, Client, MarkBackend, make_ctrl, start_http

KEEPIN, KEEPOUT = zones.load_zones()
LO, HI = point_fly.jem_box(KEEPIN)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _frac(point):
    u = (point[0] - LO[0]) / (HI[0] - LO[0])
    v = (HI[1] - point[1]) / (HI[1] - LO[1])
    return u, v


def make_delayed(mean, clock, move_time=0.0, heartbeat=30.0):
    inner = ac.MockBackend(move_time_s=move_time)
    backend = MarkBackend(inner)
    parser, session, echoes = make_session(backend, LOCS)
    ctrl = PhoneController(
        session,
        parser,
        backend,
        code="123456",
        heartbeat_s=heartbeat,
        link=LinkModel(mean, 0.0, name="test"),
        clock=clock,
    )
    ctrl.echoes = echoes
    ctrl.inner = inner
    return ctrl


def test_default_link_is_off(monkeypatch):
    monkeypatch.delenv("HCI_LINK_PRESET", raising=False)
    monkeypatch.delenv("HCI_LINK_DELAY_S", raising=False)
    monkeypatch.delenv("HCI_LINK_JITTER_S", raising=False)
    assert LinkModel.from_env().name == "off"
    assert LinkModel.from_env().sample() == 0.0
    monkeypatch.setenv("HCI_LINK_PRESET", "iss-short")
    assert LinkModel.from_env().mean_s == 1.0
    monkeypatch.setenv("HCI_LINK_DELAY_S", "0.4")
    monkeypatch.setenv("HCI_LINK_JITTER_S", "0.05")
    custom = LinkModel.from_env()
    assert custom.name == "custom"
    assert custom.mean_s == 0.4
    assert 0.35 <= custom.sample() <= 0.45


def test_presets_span_one_to_three_seconds_and_jitter_stays_inside():
    assert [
        PRESETS[name][0] for name in ("off", "iss-short", "iss-typical", "iss-long")
    ] == [
        0.0,
        1.0,
        2.0,
        3.0,
    ]
    link = LinkModel(2.0, 0.25, rng=random.Random(1))
    draws = [link.sample() for _ in range(300)]
    assert min(draws) >= 1.75 - 1e-9
    assert max(draws) <= 2.25 + 1e-9
    assert max(draws) > min(draws)
    with pytest.raises(ValueError):
        LinkModel.from_preset("mars")


def test_telemetry_is_held_for_its_own_one_way_delay():
    clock = Clock()
    buf = DelayBuffer(LinkModel(1.0, 0.0, name="test"), clock)
    buf.push("first")
    assert buf.latest() == (None, None)
    clock.now += 0.4
    assert buf.latest() == (None, None)
    clock.now += 0.6
    age, value = buf.latest()
    assert value == "first"
    assert age == pytest.approx(1.0)
    buf.push("second")
    assert buf.latest()[1] == "first"
    clock.now += 1.0
    age, value = buf.latest()
    assert value == "second"
    assert age == pytest.approx(1.0)


def test_a_command_is_not_sent_until_the_uplink_delay_elapses():
    clock = Clock()
    ctrl = make_delayed(1.0, clock)
    try:
        cid = ctrl.claim()["client_id"]
        preview = ctrl.preview(cid, "undock")
        sent = ctrl.confirm(cid, preview["preview_id"])
        assert sent["delayed"] is True
        assert sent["uplink_s"] == 1.0
        time.sleep(0.05)
        assert ctrl.inner.sent == []
        clock.now += 1.0
        ctrl.uplink.poll()
        deadline = time.time() + 1
        while not ctrl.inner.sent and time.time() < deadline:
            time.sleep(0.01)
        assert ctrl.inner.sent[-1].cmd_name == ac.CMD_UNDOCK
        assert all(cmd.cmd_name != "autoReturn" for cmd in ctrl.inner.sent)
    finally:
        ctrl.close()


def test_stop_drops_an_unsent_command_and_the_stop_packet_still_waits():
    clock = Clock()
    ctrl = make_delayed(1.0, clock)
    try:
        cid = ctrl.claim()["client_id"]
        preview = ctrl.preview(cid, "go to rack alpha")
        ctrl.confirm(cid, preview["preview_id"])
        time.sleep(0.05)
        stopped = ctrl.stop(t_tap=time.time() * 1000.0)
        assert stopped["ack"] == "PENDING"
        assert stopped["delayed"] is True
        time.sleep(0.05)
        assert ctrl.backend.stops == []
        assert not any(
            cmd.cmd_name == ac.CMD_SIMPLE_MOVE6DOF for cmd in ctrl.inner.sent
        )
        clock.now += 1.0
        ctrl.uplink.poll()
        assert ctrl.backend.stops[-1].cmd_name == ac.CMD_STOP_ALL_MOTION
        assert not any(
            cmd.cmd_name == ac.CMD_SIMPLE_MOVE6DOF for cmd in ctrl.inner.sent
        )
        assert all(cmd.cmd_name != "autoReturn" for cmd in ctrl.inner.sent)
    finally:
        ctrl.close()


def test_stop_with_the_link_off_publishes_immediately():
    ctrl = make_ctrl(move_time=1.5)
    try:
        cid = ctrl.claim()["client_id"]
        preview = ctrl.preview(cid, "undock")
        ctrl.confirm(cid, preview["preview_id"])
        deadline = time.time() + 1
        while not ctrl.inner.moving.is_set() and time.time() < deadline:
            time.sleep(0.01)
        started = time.time()
        body = ctrl.stop()
        assert body["delayed"] is False
        assert body["server_to_publish_ms"] < 50
        assert time.time() - started < 0.3
        assert ctrl.backend.stops[-1].cmd_name == ac.CMD_STOP_ALL_MOTION
    finally:
        ctrl.close()


def test_dead_man_ignores_the_ground_delay_and_still_stops_quickly():
    ctrl = make_ctrl(move_time=6.0, heartbeat=0.45)
    try:
        cid = ctrl.claim()["client_id"]
        preview = ctrl.preview(cid, "undock")
        ctrl.confirm(cid, preview["preview_id"])
        deadline = time.time() + 1
        while not ctrl.inner.moving.is_set() and time.time() < deadline:
            time.sleep(0.01)
        ctrl.set_preset("iss-long")
        assert ctrl.link.mean_s == 3.0
        until = time.time() + 3.2
        while time.time() < until:
            ctrl.status(cid)
            assert ctrl.dead_man_count == 0
            time.sleep(0.15)
        quiet = time.time()
        deadline = time.time() + 2
        while ctrl.dead_man_count == 0 and time.time() < deadline:
            time.sleep(0.02)
        assert ctrl.dead_man_count == 1
        assert time.time() - quiet < 1.2
        assert ctrl.backend.stops[-1].cmd_name == ac.CMD_STOP_ALL_MOTION
    finally:
        ctrl.close()


def test_point_and_fly_uses_delayed_telemetry_and_rechecks_before_release():
    clock = Clock()
    ctrl = make_delayed(0.5, clock)
    try:
        cid = ctrl.claim()["client_id"]
        ctrl.inner.docked = False
        ctrl.inner.pos = [11.25, -6.59, 4.8]
        with pytest.raises(ValueError, match="telemetry"):
            u, v = _frac((11.3, -7.5, 4.85))
            ctrl.preview_point(cid, {"source": "map", "u": u, "v": v})
        ctrl.status(cid)
        clock.now += 0.5
        seen = ctrl.status(cid)
        assert seen["telemetry_age_s"] == pytest.approx(0.5)
        assert abs(seen["pose"]["position"][1] + 6.59) < 0.01
        u, v = _frac((11.3, -7.5, 4.85))
        preview = ctrl.preview_point(cid, {"source": "map", "u": u, "v": v})
        ctrl.inner.pos = [0.0, 0.0, 0.0]
        ctrl.confirm(cid, preview["preview_id"])
        clock.now += 0.5
        ctrl.uplink.poll()
        time.sleep(0.05)
        assert ctrl.link_error and "not flown" in ctrl.link_error
        assert not any(
            cmd.cmd_name == ac.CMD_SIMPLE_MOVE6DOF for cmd in ctrl.inner.sent
        )
    finally:
        ctrl.close()


def test_a_delayed_tap_still_flies_when_the_fresh_pose_is_safe():
    clock = Clock()
    ctrl = make_delayed(0.4, clock)
    try:
        cid = ctrl.claim()["client_id"]
        ctrl.inner.docked = False
        ctrl.inner.pos = [11.25, -6.59, 4.8]
        ctrl.status(cid)
        clock.now += 0.4
        ctrl.status(cid)
        u, v = _frac((11.3, -4.2, 4.85))
        preview = ctrl.preview_point(cid, {"source": "map", "u": u, "v": v})
        bad_u, bad_v = _frac((10.01, -5.53, 4.85))
        with pytest.raises(ValueError, match="keep-out"):
            ctrl.preview_point(cid, {"source": "map", "u": bad_u, "v": bad_v})
        ctrl.confirm(cid, preview["preview_id"])
        assert not any(
            cmd.cmd_name == ac.CMD_SIMPLE_MOVE6DOF for cmd in ctrl.inner.sent
        )
        clock.now += 0.4
        ctrl.uplink.poll()
        deadline = time.time() + 2
        while (
            not any(cmd.cmd_name == ac.CMD_SIMPLE_MOVE6DOF for cmd in ctrl.inner.sent)
            and time.time() < deadline
        ):
            time.sleep(0.01)
        assert any(cmd.cmd_name == ac.CMD_SIMPLE_MOVE6DOF for cmd in ctrl.inner.sent)
        assert ctrl.link_error is None
    finally:
        ctrl.close()


def test_unknown_preset_does_not_change_the_link():
    ctrl = make_ctrl()
    server = start_http(ctrl)
    try:
        client = Client(server, ctrl.code)
        _status, paired = client.request(
            "POST", "/api/pair", {"code": ctrl.code}, auth=False
        )
        client.client_id = paired["client_id"]
        status, body = client.request("POST", "/api/link", {"preset": "iss-typical"})
        assert status == 200, body
        assert body["mean_s"] == 2.0
        status, body = client.request("POST", "/api/link", {"preset": "mars"})
        assert status == 400
        assert "unknown" in body["error"]
        assert ctrl.link.mean_s == 2.0
        assert ctrl.link.name == "iss-typical"
    finally:
        server.shutdown()
        ctrl.close()
