"""Phone/web controller in front of the existing crew-assist session.

Motion is parsed, shown back to the operator, and queued only after Confirm.
stopAllMotion skips that read-back and the queue. If the primary backend
cannot publish the stop (the ROS 2 relay is down), a ROS 1 fallback publishes
the same command.
"""
from __future__ import annotations

import logging
import secrets
import socket
import threading
import time
from typing import Dict, Optional

import astrobee_cmd as ac
import bridge_codec as codec
import hci_config
from intent_parser import Intent, IntentParser, ParseError
from link_delay import DelayBuffer, LinkModel, Uplink
from sequencer import Sequencer
from session import CrewSession

log = logging.getLogger("crew_assist.phone")

DEFAULT_HEARTBEAT_S = hci_config.HEARTBEAT_S


def describe(intent: Intent) -> str:
    if intent.action == "undock":
        return "undock from the berth"
    if intent.action == "return_to_dock":
        return "fly to the dock approach, then dock (not autoReturn)"
    if intent.action == "go_to":
        name = (intent.target or "somewhere").replace("_", " ")
        return "fly to %s" % name
    if intent.action == "photograph":
        name = (intent.target or "somewhere").replace("_", " ")
        return "fly to %s and save one nav-camera picture" % name
    if intent.action == "stop":
        return "stop all motion now"
    if intent.action == "fly_path":
        pos = intent.waypoints[-1]["pos"]
        count = len(intent.waypoints)
        return "fly to %.2f, %.2f, %.2f along %d waypoint%s" % (
            pos[0],
            pos[1],
            pos[2],
            count,
            "" if count == 1 else "s",
        )
    return intent.action


def readback(heard: str, intent: Intent) -> str:
    return "Heard %s. About to %s." % (heard.strip(), describe(intent))


def _preview_payload(preview_id: str, heard: str, intent: Intent) -> dict:
    return {
        "preview_id": preview_id,
        "heard": heard,
        "about": describe(intent),
        "readback": readback(heard, intent),
        "action": intent.action,
        "target": intent.target,
    }


class FallbackBackend(ac.Backend):
    """Motion uses `primary`. stopAllMotion uses ROS 1 when primary cannot send."""

    def __init__(self, primary: ac.Backend, fallback: Optional[ac.Backend] = None):
        self.primary = primary
        self.fallback = fallback
        self.abort_event = None
        self.abort_grace_s = 10.0
        self.last_stop_via = None
        self.stop_published_at = None

    def _share_abort(self) -> None:
        for backend in (self.primary, self.fallback):
            if backend is None:
                continue
            backend.abort_event = self.abort_event
            backend.abort_grace_s = self.abort_grace_s

    def execute(self, cmd: ac.Command, timeout_s: float) -> ac.AckResult:
        self._share_abort()
        if cmd.cmd_name != ac.CMD_STOP_ALL_MOTION:
            return self.primary.execute(cmd, timeout_s)
        published = time.time()
        primary_result = None
        try:
            ready = getattr(self.primary, "ready", lambda: True)()
            if ready:
                primary_result = self.primary.execute(cmd, timeout_s)
        except Exception as exc:
            log.warning("primary stop failed: %s", exc)
            primary_result = ac.AckResult(
                cmd.cmd_id, ac.EXEC_FAILED, "not sent: %s" % exc
            )
        sent = primary_result is not None and "not sent" not in (
            primary_result.message or ""
        )
        if sent and primary_result.completed != ac.TIMEOUT:
            self.last_stop_via = "primary"
            self.stop_published_at = published
            return primary_result
        if self.fallback is None:
            self.last_stop_via = "primary"
            self.stop_published_at = published
            return primary_result or ac.AckResult(
                cmd.cmd_id, ac.EXEC_FAILED, "not sent: no stop path"
            )
        fallback_at = time.time()
        result = self.fallback.execute(cmd, timeout_s)
        self.last_stop_via = "ros1"
        self.stop_published_at = fallback_at
        return result

    def grab_image(self, topic: str, out_path: str, timeout_s: float) -> bool:
        return self.primary.grab_image(topic, out_path, timeout_s)

    def current_pose(self):
        return self.primary.current_pose()


class Ros1RelayStop(ac.Backend):
    """Publish one command by talking to the Noetic relay's TCP port.

    Used when the ROS 2 DDS relay is dead but the ROS 1 relay is still up.
    Only stopAllMotion is sent through this path.
    """

    def __init__(self, host: Optional[str] = None, port: Optional[int] = None):
        self.host = hci_config.bridge_host() if host is None else host
        self.port = hci_config.bridge_port() if port is None else port
        self.abort_event = None
        self.abort_grace_s = 10.0

    def execute(self, cmd: ac.Command, timeout_s: float) -> ac.AckResult:
        if cmd.cmd_name != ac.CMD_STOP_ALL_MOTION:
            return ac.AckResult(
                cmd.cmd_id, ac.EXEC_FAILED, "not sent: relay stop is stop-only"
            )
        frame = codec.encode_frame(
            {
                "op": "forward",
                "topic": codec.TOPIC_COMMAND,
                "t_send": time.time(),
                "msg": codec.command_to_dict(cmd),
            }
        )
        try:
            sock = socket.create_connection(
                (self.host, self.port), timeout=min(2.0, timeout_s)
            )
            try:
                sock.sendall(frame)
            finally:
                sock.close()
        except OSError as exc:
            return ac.AckResult(
                cmd.cmd_id, ac.EXEC_FAILED, "not sent: ros1 relay %s" % exc
            )
        return ac.AckResult(cmd.cmd_id, ac.OK, "published on ROS 1 relay")

    def grab_image(self, topic: str, out_path: str, timeout_s: float) -> bool:
        return False

    def current_pose(self):
        return None


class PhoneController:
    def __init__(
        self,
        session: CrewSession,
        parser: IntentParser,
        backend: ac.Backend,
        code: Optional[str] = None,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        link: Optional[LinkModel] = None,
        clock=None,
    ):
        self.session = session
        self.parser = parser
        self.backend = backend
        self.code = code or "%06d" % secrets.randbelow(1000000)
        self.heartbeat_s = heartbeat_s
        self.clock = clock or time.monotonic
        self.link = link or LinkModel.from_env()
        self._poses = DelayBuffer(self.link, self.clock)
        self._cameras = DelayBuffer(self.link, self.clock)
        self.uplink = Uplink(self.link, self._deliver, self.clock)
        self.link_error = None
        self._lock = threading.Lock()
        self.clients: Dict[str, dict] = {}
        self.controller_id: Optional[str] = None
        self.last_beat = 0.0
        self.previews: Dict[str, Intent] = {}
        self.last_dead_man_s: Optional[float] = None
        self.dead_man_count = 0
        self._closed = threading.Event()
        self._watch = threading.Thread(
            target=self._watchdog, name="phone-deadman", daemon=True
        )
        self._watch.start()

    def close(self) -> None:
        self._closed.set()
        self.uplink.cancel_all()
        self._watch.join(1.0)
        self.session.close()

    def set_preset(self, name: str) -> dict:
        """Switch the ground-link preset. Unknown names leave the link unchanged."""
        model = LinkModel.from_preset(name)
        self.link = model
        self.uplink.link = model
        self._poses.link = model
        self._cameras.link = model
        return self.link.public()

    def observe_camera(self, png: bytes) -> None:
        self._cameras.push(png)

    @property
    def camera_png(self):
        _age, png = self._cameras.latest()
        return png

    def check_code(self, code: str) -> bool:
        if not code or len(code) != len(self.code):
            return False
        return secrets.compare_digest(code, self.code)

    def claim(self, client_id: Optional[str] = None) -> dict:
        with self._lock:
            now = time.time()
            if self.controller_id and self.controller_id != client_id:
                alive = now - self.last_beat <= self.heartbeat_s
                if alive:
                    raise PermissionError("another controller is active")
            cid = client_id or secrets.token_hex(8)
            self.clients[cid] = {"since": now}
            self.controller_id = cid
            self.last_beat = now
            return {"client_id": cid, "role": "controller"}

    def release(self, client_id: str) -> None:
        with self._lock:
            if self.controller_id == client_id:
                self.controller_id = None

    def beat(self, client_id: str) -> None:
        with self._lock:
            if client_id and client_id == self.controller_id:
                self.last_beat = time.time()

    def role_of(self, client_id: str) -> str:
        with self._lock:
            if client_id and client_id == self.controller_id:
                return "controller"
            return "viewer"

    def preview(self, client_id: str, text: str) -> dict:
        if self.role_of(client_id) != "controller":
            raise PermissionError("view only")
        try:
            intent = self.parser.parse(text)
        except ParseError as exc:
            raise ValueError(str(exc)) from exc
        if intent.action == "stop":
            raise ValueError("stop is immediate; use the STOP button")
        preview_id = secrets.token_hex(8)
        with self._lock:
            self.previews[preview_id] = intent
        return _preview_payload(preview_id, text.strip(), intent)

    def preview_point(self, client_id: str, spec: dict) -> dict:
        if self.role_of(client_id) != "controller":
            raise PermissionError("view only")
        import point_fly

        try:
            plan = point_fly.build_plan(spec, self._planning_pose())
        except point_fly.PlanError as exc:
            raise ValueError(str(exc)) from exc
        intent = Intent(
            "fly_path",
            None,
            text=spec.get("source") or "tap",
            waypoints=plan["waypoints"],
        )
        preview_id = secrets.token_hex(8)
        with self._lock:
            self.previews[preview_id] = intent
        payload = _preview_payload(preview_id, "a tap on the %s" % intent.text, intent)
        payload["target_xyz"] = plan["target"]
        payload["path"] = plan["path"]
        payload["length_m"] = plan["length_m"]
        payload["clamped"] = plan["clamped"]
        return payload

    def confirm(self, client_id: str, preview_id: str) -> dict:
        if self.role_of(client_id) != "controller":
            raise PermissionError("view only")
        with self._lock:
            intent = self.previews.pop(preview_id, None)
        if intent is None:
            raise KeyError("preview expired")
        if self.uplink.has_stop():
            raise ValueError("STOP is on the link; wait for it")
        about = describe(intent)
        item = self.uplink.schedule("command", intent, about)
        return {
            "ok": True,
            "action": intent.action,
            "target": intent.target,
            "about": about,
            "uplink_s": item["delay_s"],
            "delayed": item["delay_s"] > 0,
        }

    def cancel_preview(self, client_id: str, preview_id: str) -> None:
        if self.role_of(client_id) != "controller":
            raise PermissionError("view only")
        with self._lock:
            self.previews.pop(preview_id, None)

    def stop(
        self,
        t_tap: Optional[float] = None,
        why: str = "phone stop",
        immediate: bool = False,
    ) -> dict:
        """STOP bypasses the command queue.

        The phone button still waits out the one-way link, because that packet
        has to cross the ground route. The dead-man publishes immediately: the
        phone is already gone, and the watchdog sits next to the sim.
        """
        entered = time.time()
        self.uplink.cancel_commands()
        if immediate or not self.link.enabled:
            self.uplink.cancel_all()
            result = self.session.stop(why)
            return self._stop_report(result, entered, t_tap)
        self.session.drop_queued()
        item = self.uplink.schedule("stop", why, "STOP")
        if item["delivered"]:
            result = getattr(self, "_last_stop_result", None)
            return self._stop_report(result, entered, t_tap)
        return {
            "ok": True,
            "ack": "PENDING",
            "message": "stop is on the link",
            "via": getattr(self.backend, "last_stop_via", "primary"),
            "delayed": True,
            "uplink_s": item["delay_s"],
            "server_to_publish_ms": None,
        }

    def status(self, client_id: str) -> dict:
        self.beat(client_id)
        self.uplink.poll()
        self._poses.push(self.backend.current_pose())
        age, pose = self._poses.latest()
        last = self.session.results[-1] if self.session.results else None
        lines = []
        return {
            "role": self.role_of(client_id),
            "busy": self.session.busy,
            "pose": None
            if pose is None
            else {"position": list(pose[0]), "quaternion": list(pose[1])},
            "last": None if last is None else last.summary(),
            "last_ok": None if last is None else bool(last.ok),
            "activity": None
            if self.session.activity is None
            else dict(self.session.activity),
            "lines": lines,
            "dead_man_s": self.last_dead_man_s,
            "dead_man_count": self.dead_man_count,
            "link": self.link.public(),
            "telemetry_age_s": None if age is None else age,
            "uplink": self.uplink.snapshot(),
            "link_error": self.link_error,
        }

    def note_lines(self, lines) -> None:
        """Optional echo buffer supplied by the HTTP layer."""
        self._lines = lines

    def _watchdog(self) -> None:
        # Poll the uplink here so a packet is released even when the page is
        # not asking for status. The heartbeat below is the LAN poll, not the
        # ground-link delay: HCI_HEARTBEAT_S stays 2s when the preset is 1–3s.
        while not self._closed.wait(0.05):
            self.uplink.poll()
            with self._lock:
                cid = self.controller_id
                beat = self.last_beat
            if not cid:
                continue
            gap = time.time() - beat
            if gap <= self.heartbeat_s:
                continue
            with self._lock:
                if self.controller_id != cid:
                    continue
                self.controller_id = None
            if self.session.busy or self.uplink.snapshot() is not None:
                self.last_dead_man_s = gap
                self.dead_man_count += 1
                log.warning("dead-man after %.2fs", gap)
                self.stop(why="dead-man", immediate=True)

    def _planning_pose(self):
        """Pose the operator is looking at. A delayed link must not plan on a newer one."""
        if not self.link.enabled:
            return self.backend.current_pose()
        _age, pose = self._poses.latest()
        if pose is None:
            raise ValueError("telemetry is not ready")
        return pose

    def _deliver(self, item: dict) -> None:
        if item["kind"] == "stop":
            self._last_stop_result = self.session.stop(str(item["payload"]))
            return
        intent = item["payload"]
        if intent.action == "fly_path" and not self._path_still_safe(intent):
            self.link_error = "that tap is no longer safe; it was not flown"
            self.session.echo("  rejected on release: %s" % self.link_error)
            return
        self.link_error = None
        self.session.enqueue(intent)

    def _path_still_safe(self, intent: Intent) -> bool:
        """Re-check a tap against the fresh pose before it is allowed to fly."""
        pose = self.backend.current_pose()
        if pose is None or not intent.waypoints:
            return False
        import zones

        keepin, keepout = zones.load_zones()
        start = [float(v) for v in pose[0]]
        if not zones.body_clear(start, keepin, keepout):
            return False
        goal = intent.waypoints[-1]["pos"]
        return zones.plan_path(start, goal, keepin, keepout) is not None

    def _stop_report(self, result, entered: float, t_tap: Optional[float]) -> dict:
        published = getattr(self.backend, "stop_published_at", None) or entered
        out = {
            "ok": True,
            "ack": result.name,
            "message": result.message,
            "via": getattr(self.backend, "last_stop_via", "primary"),
            "delayed": False,
            "uplink_s": 0.0,
            "server_to_publish_ms": (published - entered) * 1000.0,
        }
        if t_tap is not None:
            out["tap_to_publish_ms"] = published * 1000.0 - float(t_tap)
        return out


def make_session(backend: ac.Backend, locations: dict, image_dir: str = "images"):
    parser = IntentParser(locations)
    commander = ac.AstrobeeCommander(backend)
    sequencer = Sequencer(commander, locations, image_dir=image_dir)
    echoes = []

    def echo(msg: str) -> None:
        echoes.append(msg)
        print(msg, flush=True)

    session = CrewSession(parser, sequencer, commander, confirm=None, echo=echo)
    return parser, session, echoes
