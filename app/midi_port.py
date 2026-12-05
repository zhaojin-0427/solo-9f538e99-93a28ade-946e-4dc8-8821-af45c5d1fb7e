"""In-memory stand-in for a local MIDI output port.

Every message is kept in two places:

* a per-request ``pending`` buffer that HTTP handlers drain into their
  response ("本次发出的 MIDI 消息");
* a bounded cumulative history that can be inspected through
  ``GET /midi/log`` while trying the flow in Swagger UI.

No real MIDI hardware is touched, which is exactly what the rehearsal
simulation needs.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

SUSTAIN_CONTROLLER = 64


@dataclass(frozen=True)
class MidiMessage:
    channel: int
    type: str
    note: int | None = None
    velocity: int | None = None
    program: int | None = None
    controller: int | None = None
    value: int | None = None

    def to_dict(self) -> dict:
        payload: dict[str, object] = {"channel": self.channel, "type": self.type}
        for key in ("note", "velocity", "program", "controller", "value"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload


class SimulatedMidiPort:
    """Records MIDI messages as if they were pushed to a local port."""

    def __init__(self, history_size: int = 512) -> None:
        if history_size < 1:
            raise ValueError("history_size must be positive")
        self._pending: deque[MidiMessage] = deque()
        self._history: deque[MidiMessage] = deque(maxlen=history_size)
        self._sent_total = 0

    # -- MIDI operations -------------------------------------------------
    def note_on(self, channel: int, note: int, velocity: int) -> MidiMessage:
        return self._record(
            MidiMessage(
                channel=channel, type="note_on", note=note, velocity=velocity
            )
        )

    def note_off(self, channel: int, note: int) -> MidiMessage:
        return self._record(MidiMessage(channel=channel, type="note_off", note=note))

    def program_change(self, channel: int, program: int) -> MidiMessage:
        return self._record(
            MidiMessage(channel=channel, type="program_change", program=program)
        )

    def sustain(self, channel: int, down: bool) -> MidiMessage:
        value = 127 if down else 0
        return self._record(
            MidiMessage(
                channel=channel,
                type="control_change",
                controller=SUSTAIN_CONTROLLER,
                value=value,
            )
        )

    # -- inspection ------------------------------------------------------
    def _record(self, message: MidiMessage) -> MidiMessage:
        self._pending.append(message)
        self._history.append(message)
        self._sent_total += 1
        return message

    def drain(self) -> list[MidiMessage]:
        """Return messages sent since the previous drain and clear the buffer."""
        drained = list(self._pending)
        self._pending.clear()
        return drained

    def history(self) -> list[MidiMessage]:
        return list(self._history)

    @property
    def sent_total(self) -> int:
        return self._sent_total

    def clear(self) -> None:
        self._pending.clear()
        self._history.clear()
        self._sent_total = 0
