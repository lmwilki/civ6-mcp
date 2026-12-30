"""Replay capture — writes the per-turn entity change log.

One record per captured turn goes to ``replay_{civ}_{seed}_{run}.jsonl`` via
the TelemetryEmitter. See ``civ_mcp.replay`` for the record format and the
reader, and ``civ_mcp.lua.replay`` for the Lua that produces it.

The Lua side holds the previous state and sends deltas. Anything that could
leave the two sides out of step — server start, a failed or truncated call —
makes the next capture a keyframe, so a lost record costs one turn of detail
and never corrupts what follows.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from civ_mcp import lua as lq
from civ_mcp.replay import FIELDS, SCHEMA_VERSION

if TYPE_CHECKING:
    from civ_mcp.connection import GameConnection
    from civ_mcp.telemetry import TelemetryEmitter

log = logging.getLogger(__name__)

_DELTA_TIMEOUT = 8.0
_KEYFRAME_TIMEOUT = 20.0


class ReplayCapture:
    """Captures whole-map entity state (and optionally events) once per turn."""

    def __init__(
        self,
        emitter: TelemetryEmitter,
        enabled: bool = False,
        events: bool = False,
    ) -> None:
        from civ_mcp.telemetry import EVENT_REPLAY

        self._emitter = emitter
        self._event_type = EVENT_REPLAY
        self.enabled = enabled
        self._events = events
        self._needs_key = True
        self.captures = 0

    async def capture(self, conn: GameConnection) -> bool:
        """Snapshot the game and emit one record. Returns True on success.

        Never raises: replay is instrumentation and must not break a turn.
        """
        if not self.enabled:
            return False
        reset = self._needs_key
        # Until this capture is safely written, assume the next must be full.
        self._needs_key = True
        try:
            lines = await conn.execute_write(
                lq.build_replay_snapshot(reset=reset),
                timeout=_KEYFRAME_TIMEOUT if reset else _DELTA_TIMEOUT,
            )
            snap = lq.parse_replay_snapshot(lines)
            if snap is None:
                log.warning("Replay snapshot incomplete; next capture is a keyframe")
                return False
            record = snapshot_to_record(snap)
            if self._events:
                await self._attach_events(conn, record)
            await self._emitter.emit(self._event_type, record)
        except Exception:
            log.warning("Replay capture failed", exc_info=True)
            return False
        self._needs_key = False
        self.captures += 1
        return True

    async def _attach_events(
        self, conn: GameConnection, record: dict[str, Any]
    ) -> None:
        """Drain buffered events into ``record``; install handlers if absent."""
        try:
            drained = lq.parse_replay_events_drain(
                await conn.execute_write(
                    lq.build_replay_events_drain(), timeout=_KEYFRAME_TIMEOUT
                )
            )
            if not drained.installed:
                hooked = lq.parse_replay_events_install(
                    await conn.execute_write(lq.build_replay_events_install())
                )
                log.info("Replay events: hooked %d game events", len(hooked))
                record["events_hooked"] = hooked
                return
            if drained.events:
                record["events"] = drained.events
            if drained.dropped:
                record["events_dropped"] = drained.dropped
            if not drained.complete:
                record["events_truncated"] = True
        except Exception:
            log.warning("Replay event drain failed", exc_info=True)


def snapshot_to_record(snap: lq.ReplaySnapshot) -> dict[str, Any]:
    """Build the JSONL record for one parsed snapshot."""
    record: dict[str, Any] = {
        "v": SCHEMA_VERSION,
        "turn": snap.turn,
        "key": snap.is_key,
        "me": snap.local_player,
        "ts": time.time(),
    }
    if snap.is_key:
        record["grid"] = [snap.grid_w, snap.grid_h]
        record["fields"] = {k: list(v) for k, v in FIELDS.items()}
        record["defs"] = snap.defs
        record["static"] = snap.static
    for kind in FIELDS:
        added = snap.set.get(kind)
        removed = snap.delete.get(kind)
        if added or removed:
            section: dict[str, Any] = {}
            if added:
                section["set"] = added
            if removed:
                section["del"] = removed
            record[kind] = section
    return record
