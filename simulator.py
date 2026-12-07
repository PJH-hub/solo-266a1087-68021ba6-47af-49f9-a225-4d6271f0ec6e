"""Deterministic packet-queue simulation for a rate-limited uplink.

The model is intentionally small and explainable:

* one FIFO egress queue served by one link at a fixed packet rate;
* two sample flows share the link - one ECN-capable ("new" device) and
  one not ECN-capable ("legacy" device);
* the same packet send plan (rate + packet count) is used for the
  tail-drop run and the ECN run;
* a packet that is *marked and delivered* generates an echo at the receiver;
  the echo reaches the sender after ``echo_delay`` and halves that flow's
  send rate.  A sender accepts at most one rate reduction per echo delay.

All times are seconds internally.  Public JSON uses milliseconds.
"""

from __future__ import annotations

import heapq
import random
from collections import deque
from dataclasses import dataclass, field
from typing import Any

# Event ordering for equal timestamps: a departure frees buffer space before
# a send/arrival observes it; feedback arriving at the same instant as a
# send is applied before that send picks its next interval.
_PRIO_DEPART = 0
_PRIO_FEEDBACK = 1
_PRIO_SEND = 2

_NEVER = float("-inf")
_MIN_RATE = 1.0  # packets per second floor for echo-driven halving
_MAX_DURATION = 86_400.0  # simulated seconds; safety guard only
_MAX_EVENTS = 2_000_000

# Built-in network knobs shown on the page before any edit.
NETWORK = {
    "name": "限速上行出口",
    "egress_rate_pps": 1000.0,
    "buffer_packets": 20,
    "threshold_packets": 6,
    "echo_delay_ms": 25.0,
}


class ValidationError(ValueError):
    """Raised for user supplied simulation parameters."""


@dataclass
class FlowConfig:
    flow_id: str
    name: str
    ecn_capable: bool
    initial_rate_pps: float
    packet_count: int
    # Small phase offset so two identical send plans do not collide on the
    # exact same event timestamps (which would bias FIFO ordering).  The
    # "new" flow leads by a fraction of a packet time so both devices meet
    # congestion under the same plan, not just the flow that happens to be
    # scheduled first.
    start_offset_ms: float = 0.0
    # Deterministic per-packet interval jitter (+/- this fraction).  Without
    # it two equal-rate periodic flows stay perfectly phase-locked and one
    # flow would forever arrive just before the other, seeing a different
    # queue depth.  Jitter is generated from a fixed seed, so both policies
    # (and repeated runs) use the exact same send plan.
    jitter: float = 0.12
    seed: int = 1


@dataclass
class Config:
    egress_rate_pps: float
    buffer_packets: int
    threshold_packets: int
    echo_delay_ms: float
    flows: list[FlowConfig]


def default_config() -> Config:
    """Built-in sample scenario: new-device flow + legacy flow."""
    return Config(
        egress_rate_pps=NETWORK["egress_rate_pps"],
        buffer_packets=NETWORK["buffer_packets"],
        threshold_packets=NETWORK["threshold_packets"],
        echo_delay_ms=NETWORK["echo_delay_ms"],
        flows=[
            FlowConfig(
                flow_id="new",
                name="新设备（支持 ECN）",
                ecn_capable=True,
                initial_rate_pps=650.0,
                packet_count=80,
                start_offset_ms=0.0,
            ),
            FlowConfig(
                flow_id="legacy",
                name="旧设备（不支持 ECN）",
                ecn_capable=False,
                initial_rate_pps=650.0,
                packet_count=80,
                start_offset_ms=0.0,
            ),
        ],
    )


def _number(payload: dict[str, Any], key: str, default: float, label: str) -> float:
    raw = payload.get(key, default)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValidationError(f"{label}必须是数字") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise ValidationError(f"{label}必须是有限数字")
    return value


def parse_config(payload: dict[str, Any] | None) -> Config:
    """Validate an operator payload; the two sample flows stay built in."""
    base = default_config()
    if not payload:
        return base

    egress = _number(payload, "egress_rate_pps", base.egress_rate_pps, "出口速率")
    buffer_p = _number(payload, "buffer_packets", base.buffer_packets, "缓冲上限")
    threshold = _number(payload, "threshold_packets", base.threshold_packets, "拥塞门限")
    echo_ms = _number(payload, "echo_delay_ms", base.echo_delay_ms, "回显时延")

    if not (0.01 <= egress <= 1_000_000):
        raise ValidationError("出口速率需在 0.01–1000000 包/秒之间")
    if not (1 <= buffer_p <= 100_000) or buffer_p != int(buffer_p):
        raise ValidationError("缓冲上限需为 1–100000 的整数包")
    if not (1 <= threshold <= 100_000) or threshold != int(threshold):
        raise ValidationError("拥塞门限需为 1–100000 的整数包")
    if threshold > buffer_p:
        raise ValidationError("拥塞门限不能超过缓冲上限")
    if not (0 <= echo_ms <= 10_000):
        raise ValidationError("回显时延需在 0–10000 毫秒之间")

    return Config(
        egress_rate_pps=egress,
        buffer_packets=int(buffer_p),
        threshold_packets=int(threshold),
        echo_delay_ms=echo_ms,
        flows=base.flows,
    )


@dataclass
class _Packet:
    uid: int
    seq: int
    flow_index: int
    marked: bool = False


@dataclass
class _Flow:
    index: int
    cfg: FlowConfig
    rate: float
    next_send_time: float = 0.0
    send_generation: int = 0
    last_send_time: float = 0.0
    last_reduction_time: float = _NEVER
    sent: int = 0
    delivered: int = 0
    marked_delivered: int = 0
    dropped_full: int = 0
    dropped_threshold: int = 0
    echo_generated: int = 0
    echoes_valid: int = 0
    echoes_ignored: int = 0
    rate_reductions: list[dict[str, Any]] = field(default_factory=list)

    def next_interval(self) -> float:
        """Interval before send ``sent + 1``, with deterministic jitter.

        The jitter is keyed by (seed, flow id, packet number), not by a
        sequential RNG, so the same send plan is reproduced in both runs
        regardless of when a rate change happens.
        """
        n = self.sent + 1
        cfg = self.cfg
        rng = random.Random(f"{cfg.seed}:{cfg.flow_id}:{n}")
        factor = 1.0 + cfg.jitter * (rng.random() * 2.0 - 1.0)
        return (1.0 / self.rate) * factor


class Simulation:
    """Run one queue policy (``tail_drop`` or ``ecn``) over the send plan."""

    def __init__(self, cfg: Config, mode: str):
        if mode not in ("tail_drop", "ecn"):
            raise ValueError(f"unknown mode: {mode}")
        self.cfg = cfg
        self.mode = mode
        self.service_time = 1.0 / cfg.egress_rate_pps
        self.echo_delay = cfg.echo_delay_ms / 1000.0

        self.flows = [
            _Flow(index=i, cfg=fc, rate=fc.initial_rate_pps)
            for i, fc in enumerate(cfg.flows)
        ]

        self._heap: list[tuple[float, int, int, str, Any]] = []
        self._order = 0
        self._next_uid = 0

        self.queue: deque[_Packet] = deque()
        self.link_free_at = 0.0
        self.now = 0.0
        # uid -> per-flow sequence number for echo reporting.
        self.packet_seqs: dict[int, int] = {}

        self.queue_series: list[list[float]] = [[0.0, 0.0]]
        # Congestion episodes: contiguous stretches where the queue is at or
        # above the threshold.  Hysteresis avoids splitting on every packet.
        self.episodes: list[dict[str, Any]] = []
        self._open_episode: dict[str, Any] | None = None
        self._hold = max(5.0 * self.service_time, 0.001)

        self.first_threshold_time: float | None = None
        self.first_full_time: float | None = None
        self.first_ecn_decision_time: float | None = None
        self.first_ecn_decision_kind: str | None = None
        self.peak_queue = 0
        self.rate_floor_hit = False
        self.truncated = False
        self.end_time = 0.0

    # ------------------------------------------------------------------ utils
    def _push(self, time: float, prio: int, kind: str, payload: Any) -> None:
        self._order += 1
        heapq.heappush(self._heap, (time, prio, self._order, kind, payload))

    def _record_queue(self, time: float) -> None:
        if self.queue_series and self.queue_series[-1][0] == time:
            self.queue_series[-1][1] = float(len(self.queue))
        else:
            self.queue_series.append([time, float(len(self.queue))])

    def _open_congestion(self, time: float) -> None:
        if self._open_episode is None:
            episode = {
                "index": len(self.episodes) + 1,
                "start": time,
                "end": None,
                "peak_queue": len(self.queue),
                "marks": 0,
                "threshold_drops": 0,
                "full_drops": 0,
                "_below_since": None,
            }
            self.episodes.append(episode)
            self._open_episode = episode

    def _mark_congestion(self, time: float) -> None:
        """Record that the threshold was reached at ``time``.

        Used for every policy decision and for queue growth past the
        threshold, so decisions and episodes always line up.
        """
        if self.first_threshold_time is None:
            self.first_threshold_time = time
        self._open_congestion(time)
        if self._open_episode is not None:
            self._open_episode["peak_queue"] = max(
                self._open_episode["peak_queue"], len(self.queue)
            )
            self._open_episode["_below_since"] = None

    def _observe_episode(self, time: float) -> None:
        """Update episode state after the queue length changed at ``time``."""
        length = len(self.queue)
        if length >= self.cfg.threshold_packets:
            self._mark_congestion(time)
        elif self._open_episode is not None:
            if self._open_episode["_below_since"] is None:
                self._open_episode["_below_since"] = time
            if time - self._open_episode["_below_since"] >= self._hold:
                self._open_episode["end"] = self._open_episode["_below_since"]
                self._open_episode = None

    def _account(self, key: str, amount: int = 1) -> None:
        if self._open_episode is not None:
            self._open_episode[key] += amount

    def _note_ecn_decision(self, time: float, kind: str) -> None:
        if self.first_ecn_decision_time is None:
            self.first_ecn_decision_time = time
            self.first_ecn_decision_kind = kind

    # --------------------------------------------------------------- arrivals
    def _on_send(self, event_time: float, payload: tuple[int, int]) -> None:
        flow_index, generation = payload
        flow = self.flows[flow_index]
        if generation != flow.send_generation or flow.sent >= flow.cfg.packet_count:
            return
        self.now = event_time
        flow.sent += 1
        flow.last_send_time = event_time
        packet = _Packet(uid=self._next_uid, seq=flow.sent, flow_index=flow_index)
        self._next_uid += 1

        queue_len = len(self.queue)
        threshold = self.cfg.threshold_packets
        # Occupancy after admitting this packet.  An arrival that makes the
        # queue reach the threshold is already treated as congestion, so the
        # queue never needs to sit above the threshold for a decision to occur.
        admitted = queue_len + 1
        if queue_len >= self.cfg.buffer_packets:
            # Both policies drop the newly arriving packet when the buffer is
            # full; an ECN mark cannot help a packet that cannot be queued.
            flow.dropped_full += 1
            self._account("full_drops")
            self._record_queue(event_time)
        elif self.mode == "ecn" and admitted >= threshold:
            # Congestion threshold reached: mark ECN-capable packets, drop
            # packets from senders that cannot be marked.
            self._mark_congestion(event_time)
            if flow.cfg.ecn_capable:
                packet.marked = True
                self._account("marks")
                self._note_ecn_decision(event_time, "mark")
                self._enqueue(packet, event_time)
            else:
                flow.dropped_threshold += 1
                self._account("threshold_drops")
                self._note_ecn_decision(event_time, "drop")
                self._record_queue(event_time)
                self._observe_episode(event_time)
        else:
            self._enqueue(packet, event_time)

        if flow.sent < flow.cfg.packet_count:
            flow.next_send_time = event_time + flow.next_interval()
            flow.send_generation += 1
            self._push(
                flow.next_send_time,
                _PRIO_SEND,
                "send",
                (flow_index, flow.send_generation),
            )

    def _enqueue(self, packet: _Packet, event_time: float) -> None:
        self.queue.append(packet)
        self.packet_seqs[packet.uid] = packet.seq
        departure = max(event_time, self.link_free_at) + self.service_time
        self.link_free_at = departure
        self._push(
            departure,
            _PRIO_DEPART,
            "depart",
            (packet.uid, packet.flow_index, packet.marked),
        )
        self._record_queue(event_time)
        if len(self.queue) >= self.cfg.buffer_packets and self.first_full_time is None:
            self.first_full_time = event_time
        self.peak_queue = max(self.peak_queue, len(self.queue))
        self._observe_episode(event_time)

    # -------------------------------------------------------------- departures
    def _on_depart(self, event_time: float, payload: tuple[int, int, bool]) -> None:
        uid, flow_index, marked = payload
        # The head of a FIFO queue always departs next; a stale event for a
        # packet that is no longer at the head cannot exist for a consistent
        # link schedule, but guard anyway.
        if not self.queue or self.queue[0].uid != uid:
            return
        self.now = event_time
        self.queue.popleft()
        flow = self.flows[flow_index]
        flow.delivered += 1
        packet_seq = self.packet_seqs.pop(uid, 0)
        self._record_queue(event_time)
        if marked:
            # Only marked packets that actually get delivered produce an echo.
            # The echo carries the packet's sequence number for the UI.
            flow.marked_delivered += 1
            flow.echo_generated += 1
            self._push(
                event_time + self.echo_delay,
                _PRIO_FEEDBACK,
                "feedback",
                (flow_index, uid, packet_seq, event_time),
            )
        self._observe_episode(event_time)

    # ---------------------------------------------------------------- feedback
    def _on_feedback(self, event_time: float, payload: tuple[int, int, int, float]) -> None:
        flow_index, uid, packet_seq, delivered_at = payload
        flow = self.flows[flow_index]
        self.now = event_time
        if event_time - flow.last_reduction_time < self.echo_delay - 1e-12:
            # At most one reduction per echo delay, per flow: echo bursts that
            # arrive within the same window are ignored for rate control.
            flow.echoes_ignored += 1
            return
        old_rate = flow.rate
        # One reduction per echo delay, at least _MIN_RATE packets per second.
        # A halving race to zero is not a meaningful result, so the floor is
        # reported to the page as a guard.
        if old_rate <= _MIN_RATE + 1e-12:
            # Already at the floor; this echo cannot reduce the rate further.
            flow.echoes_ignored += 1
            return
        halved = old_rate / 2.0
        new_rate = max(halved, _MIN_RATE)
        flow.rate = new_rate
        flow.last_reduction_time = event_time
        flow.echoes_valid += 1
        if halved < _MIN_RATE:
            self.rate_floor_hit = True
        flow.rate_reductions.append(
            {
                "time_ms": event_time * 1000.0,
                "seq": packet_seq,
                "delivered_at_ms": delivered_at * 1000.0,
                "old_rate_pps": old_rate,
                "new_rate_pps": new_rate,
            }
        )
        # A pending send must respect the new (longer) interval.
        if flow.sent < flow.cfg.packet_count:
            desired = flow.last_send_time + flow.next_interval()
            if desired > flow.next_send_time + 1e-12:
                flow.next_send_time = desired
                flow.send_generation += 1
                self._push(
                    flow.next_send_time,
                    _PRIO_SEND,
                    "send",
                    (flow_index, flow.send_generation),
                )

    # --------------------------------------------------------------------- run
    def run(self) -> dict[str, Any]:
        for flow in self.flows:
            flow.next_send_time = flow.cfg.start_offset_ms / 1000.0
            self._push(
                flow.next_send_time,
                _PRIO_SEND,
                "send",
                (flow.index, flow.send_generation),
            )

        processed = 0
        while self._heap:
            event_time, _prio, _order, kind, payload = heapq.heappop(self._heap)
            if event_time > _MAX_DURATION:
                self.truncated = True
                break
            processed += 1
            if processed > _MAX_EVENTS:
                self.truncated = True
                break
            self.end_time = max(self.end_time, event_time)
            if kind == "send":
                self._on_send(event_time, payload)
            elif kind == "depart":
                self._on_depart(event_time, payload)
            elif kind == "feedback":
                self._on_feedback(event_time, payload)

        if self._open_episode is not None:
            self._open_episode["end"] = self.end_time
            self._open_episode = None

        return self._result()

    # ------------------------------------------------------------------ result
    def _result(self) -> dict[str, Any]:
        cfg = self.cfg
        flows_out = []
        for flow in self.flows:
            enqueued = flow.sent - flow.dropped_full - flow.dropped_threshold
            flows_out.append(
                {
                    "id": flow.cfg.flow_id,
                    "name": flow.cfg.name,
                    "ecn_capable": flow.cfg.ecn_capable,
                    "initial_rate_pps": flow.cfg.initial_rate_pps,
                    "packet_count": flow.cfg.packet_count,
                    "sent": flow.sent,
                    "enqueued": enqueued,
                    "delivered": flow.delivered,
                    "marked_delivered": flow.marked_delivered,
                    "dropped_full": flow.dropped_full,
                    "dropped_threshold": flow.dropped_threshold,
                    "echo_generated": flow.echo_generated,
                    "echoes_valid": flow.echoes_valid,
                    "echoes_ignored": flow.echoes_ignored,
                    "final_rate_pps": round(flow.rate, 3),
                    "rate_reductions": [
                        {
                            "time_ms": round(item["time_ms"], 3),
                            "seq": item["seq"],
                            "delivered_at_ms": round(item["delivered_at_ms"], 3),
                            "old_rate_pps": round(item["old_rate_pps"], 3),
                            "new_rate_pps": round(item["new_rate_pps"], 3),
                        }
                        for item in flow.rate_reductions
                    ],
                }
            )

        episodes = [
            {
                "index": ep["index"],
                "start_ms": round(ep["start"] * 1000.0, 3),
                "end_ms": None if ep["end"] is None else round(ep["end"] * 1000.0, 3),
                "peak_queue": ep["peak_queue"],
                "marks": ep["marks"],
                "threshold_drops": ep["threshold_drops"],
                "full_drops": ep["full_drops"],
            }
            for ep in self.episodes
        ]

        queue_series = [[round(t * 1000.0, 3), q] for t, q in self.queue_series]
        rate_series = {}
        for flow in self.flows:
            points = [[0.0, round(flow.cfg.initial_rate_pps, 3)]]
            for red in flow.rate_reductions:
                points.append([round(red["time_ms"], 3), round(red["new_rate_pps"], 3)])
            rate_series[flow.cfg.flow_id] = points

        totals = {
            "sent": sum(f["sent"] for f in flows_out),
            "delivered": sum(f["delivered"] for f in flows_out),
            "dropped_full": sum(f["dropped_full"] for f in flows_out),
            "dropped_threshold": sum(f["dropped_threshold"] for f in flows_out),
            "marked_delivered": sum(f["marked_delivered"] for f in flows_out),
            "echo_generated": sum(f["echo_generated"] for f in flows_out),
            "echoes_valid": sum(f["echoes_valid"] for f in flows_out),
            "echoes_ignored": sum(f["echoes_ignored"] for f in flows_out),
        }

        queue_empty = len(self.queue) == 0
        accounting_ok = queue_empty and all(
            f["sent"] == f["delivered"] + f["dropped_full"] + f["dropped_threshold"]
            for f in flows_out
        )

        return {
            "mode": self.mode,
            "mode_label": "尾丢（tail drop）" if self.mode == "tail_drop" else "ECN",
            "config": {
                "egress_rate_pps": cfg.egress_rate_pps,
                "buffer_packets": cfg.buffer_packets,
                "threshold_packets": cfg.threshold_packets,
                "echo_delay_ms": cfg.echo_delay_ms,
            },
            "duration_ms": round(self.end_time * 1000.0, 3),
            "truncated": self.truncated,
            "rate_floor_hit": self.rate_floor_hit,
            "first_threshold_ms": _ms(self.first_threshold_time),
            "first_full_ms": _ms(self.first_full_time),
            "first_ecn_decision_ms": _ms(self.first_ecn_decision_time),
            "first_ecn_decision_kind": self.first_ecn_decision_kind,
            "peak_queue": self.peak_queue,
            "episodes": episodes,
            "queue_series": queue_series,
            "rate_series": rate_series,
            "flows": flows_out,
            "totals": totals,
            "invariants": {
                "accounting_ok": accounting_ok,
                "queue_empty_at_end": queue_empty,
                "marked_only_on_capable": all(
                    f["ecn_capable"] or f["marked_delivered"] == 0 for f in flows_out
                ),
                "echoes_only_from_marked": all(
                    f["echo_generated"] == f["marked_delivered"] for f in flows_out
                ),
                "rate_reductions_spaced": all(
                    all(
                        b["time_ms"] - a["time_ms"] >= cfg.echo_delay_ms - 1e-6
                        for a, b in zip(f["rate_reductions"], f["rate_reductions"][1:])
                    )
                    for f in flows_out
                ),
            },
        }


def _ms(value: float | None) -> float | None:
    return None if value is None else round(value * 1000.0, 3)


def simulate(cfg: Config) -> dict[str, Any]:
    """Run both policies with the identical send plan."""
    return {
        "tail_drop": Simulation(cfg, "tail_drop").run(),
        "ecn": Simulation(cfg, "ecn").run(),
    }
