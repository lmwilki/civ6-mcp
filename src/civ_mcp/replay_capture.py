"""Replay capture — writes the per-turn entity change log.

One record per captured turn goes to ``replay_{civ}_{seed}_{run}.jsonl`` via
the TelemetryEmitter. See ``civ_mcp.replay`` for the record format and the
reader, and ``civ_mcp.lua.replay`` for the Lua that produces it.

The Lua side holds the previous state and sends deltas. Anything that could
leave the two sides out of step — server start, a game load, a failed,
damaged or repeated call, a record the local file did not take — makes the
next capture a keyframe, so a lost record costs one turn of detail and never
corrupts what follows. Buffered events are only discarded in the game once
the record carrying them has been written.
"""

from __future__ import annotations

import logging
import time
import uuid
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
        self._due = True
        self.captures = 0
        # Request ids let the snapshot Lua recognise a command sent twice.
        self._session = uuid.uuid4().hex[:8]
        self._requests = 0
        # Last event drain that reached the replay file: (epoch, seq).
        self._events_ack: tuple[str, int] = ("", 0)

    @property
    def due(self) -> bool:
        """True when a capture is owed outside the per-turn one.

        Set at start and by ``mark_reloaded``; cleared by a successful
        capture. ``get_game_overview`` captures when this is set.
        """
        return self.enabled and self._due

    def mark_reloaded(self) -> None:
        """Note that a save was (or may have been) loaded, or the game restarted.

        The next ``get_game_overview`` then captures the loaded state as a
        keyframe and reinstalls the event handlers, instead of waiting for
        the next turn to advance. Safe to call when nothing was loaded: the
        cost is one extra keyframe.
        """
        self._needs_key = True
        self._due = True

    async def capture(self, conn: GameConnection) -> bool:
        """Snapshot the game and emit one record. Returns True on success.

        Never raises: replay is instrumentation and must not break a turn.
        """
        if not self.enabled:
            return False
        reset = self._needs_key
        # Until this capture is safely written, assume the next must be full.
        self._needs_key = True
        self._requests += 1
        try:
            lines = await conn.execute_write(
                lq.build_replay_snapshot(
                    reset=reset, request_id=f"{self._session}n{self._requests}"
                ),
                timeout=_KEYFRAME_TIMEOUT if reset else _DELTA_TIMEOUT,
            )
            snap = lq.parse_replay_snapshot(lines)
            if snap is None:
                log.warning("Replay snapshot incomplete; next capture is a keyframe")
                return False
            record = snapshot_to_record(snap)
            ack = None
            if self._events:
                ack = await self._attach_events(conn, record)
            # The emitter swallows sink errors; False means the local file
            # did not take the record (other emitters return None).
            if await self._emitter.emit(self._event_type, record) is False:
                log.warning("Replay record not written; next capture is a keyframe")
                return False
        except Exception:
            log.warning("Replay capture failed", exc_info=True)
            return False
        if ack is not None:
            self._events_ack = ack
        self._needs_key = False
        self._due = False
        self.captures += 1
        return True

    async def _attach_events(
        self, conn: GameConnection, record: dict[str, Any]
    ) -> tuple[str, int] | None:
        """Add buffered events to ``record``; install handlers if absent.

        Returns the acknowledgement to keep once the record is written, or
        None when there is nothing to acknowledge. The game discards events
        only on the next drain that carries that acknowledgement, so a lost
        response or an unwritten record sends them again.
        """
        try:
            epoch, seq = self._events_ack
            drained = lq.parse_replay_events_drain(
                await conn.execute_write(
                    lq.build_replay_events_drain(ack=seq, epoch=epoch),
                    timeout=_KEYFRAME_TIMEOUT,
                )
            )
            if not drained.complete:
                # Nothing is lost: with no acknowledgement the same events
                # come back with the next record.
                log.warning("Replay event drain incomplete; will be sent again")
                record["events_truncated"] = True
                return None
            if not drained.installed:
                hooked = lq.parse_replay_events_install(
                    await conn.execute_write(lq.build_replay_events_install())
                )
                log.info("Replay events: hooked %d game events", len(hooked))
                record["events_hooked"] = hooked
                return None
            if drained.events:
                record["events"] = drained.events
            if drained.dropped:
                record["events_dropped"] = drained.dropped
            return (drained.epoch, drained.seq)
        except Exception:
            log.warning("Replay event drain failed", exc_info=True)
            # Half-attached events would arrive twice.
            record.pop("events", None)
            record.pop("events_dropped", None)
            return None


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
