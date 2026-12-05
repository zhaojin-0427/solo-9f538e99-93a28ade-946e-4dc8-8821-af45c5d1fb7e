"""Single-keyboard channel/program state machine.

Rules implemented here (matching the rehearsal scenario):

* a note-off is always sent back on the channel that received the note-on;
* while the sustain pedal is down, releasing a key keeps the note sounding
  ("deferred"); releasing the pedal sends note-offs for every deferred note,
  including notes that were deferred before a program switch, while notes
  that are still physically held keep sounding;
* a program (patch) may only be changed on a channel once every held and
  deferred note on that channel is released;
* if the active channel is busy, an idle spare channel may be borrowed, so
  that new notes immediately use the new program; if the switch is asked to
  wait (or no spare channel is free), it stays queued and new notes keep
  using the current program until a channel becomes free.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from threading import RLock
from typing import Iterable, Literal, Sequence

from .midi_port import MidiMessage, SimulatedMidiPort

Strategy = Literal["auto", "wait"]


class ConflictError(Exception):
    """Raised when an action contradicts the current keyboard state."""


@dataclass
class _Channel:
    number: int
    program: int
    pedal_down: bool = False


@dataclass(frozen=True)
class _Voice:
    note: int
    channel: int


class KeyboardEngine:
    """Thread-safe, single-keyboard MIDI routing simulation.

    ``channels`` is the pool of MIDI channels. The first channel starts as the
    active channel; all new notes are played on the active channel. The others
    start as spares that may be borrowed for a program switch.
    """

    def __init__(
        self,
        channels: Sequence[int] | None = None,
        initial_program: int = 0,
        port: SimulatedMidiPort | None = None,
    ) -> None:
        channel_numbers = list(channels) if channels is not None else [0, 1]
        if not channel_numbers:
            raise ValueError("at least one MIDI channel is required")
        if len(set(channel_numbers)) != len(channel_numbers):
            raise ValueError("MIDI channels must be unique")
        if any(not 0 <= channel <= 15 for channel in channel_numbers):
            raise ValueError("MIDI channels must be between 0 and 15")
        if not 0 <= initial_program <= 127:
            raise ValueError("initial program must be between 0 and 127")

        self._channel_numbers = channel_numbers
        self._channels = {
            number: _Channel(number=number, program=initial_program)
            for number in channel_numbers
        }
        self._initial_channel = channel_numbers[0]
        self._initial_program = initial_program
        self._active = self._initial_channel

        self._held: dict[int, int] = {}  # note -> originating channel
        self._sustained: list[_Voice] = []  # deferred voices, any channel
        self._pedal_down = False
        self._pedal_channels: set[int] = set()  # channels that got CC64 down

        self._pending_program: int | None = None
        self._pending_strategy: Strategy = "auto"

        self._port = port if port is not None else SimulatedMidiPort()
        self._lock = RLock()

    # -- construction helpers ---------------------------------------------
    @classmethod
    def from_env(cls) -> "KeyboardEngine":
        raw_channels = os.getenv("MIDI_CHANNELS", "0,1")
        parts = [part.strip() for part in raw_channels.split(",") if part.strip()]
        try:
            numbers = [int(part) for part in parts]
        except ValueError as exc:
            raise ValueError(
                f"MIDI_CHANNELS must be comma-separated integers, got {raw_channels!r}"
            ) from exc
        try:
            program = int(os.getenv("INITIAL_PROGRAM", "0"))
        except ValueError as exc:
            raise ValueError("INITIAL_PROGRAM must be an integer") from exc
        return cls(channels=numbers, initial_program=program)

    @property
    def port(self) -> SimulatedMidiPort:
        return self._port

    @property
    def active_channel(self) -> int:
        with self._lock:
            return self._active

    @property
    def current_program(self) -> int:
        with self._lock:
            return self._channels[self._active].program

    @property
    def pending_program(self) -> int | None:
        with self._lock:
            return self._pending_program

    # -- public actions -----------------------------------------------------
    def key_down(self, note: int, velocity: int = 100) -> dict:
        with self._lock:
            if note in self._held:
                raise ConflictError(
                    f"note {note} is already held on channel {self._held[note]}"
                )
            channel = self._active
            # Pressing a still-sustained note again is a retrigger: the old
            # deferred voice on this channel is absorbed by the new note-on.
            self._drop_sustained(note, channel)
            self._held[note] = channel
            self._port.note_on(channel, note, velocity)
            self._settle()
            return self._action("key_down", "note_on", self._port.drain())

    def key_up(self, note: int) -> dict:
        with self._lock:
            channel = self._held.get(note)
            if channel is None:
                if any(voice.note == note for voice in self._sustained):
                    raise ConflictError(
                        f"note {note} is already released and sustained, not held"
                    )
                raise ConflictError(f"note {note} is not held")
            del self._held[note]

            if self._pedal_down:
                if not self._has_sustained(note, channel):
                    self._sustained.append(_Voice(note=note, channel=channel))
                status = "sustain_held"
            else:
                self._drop_sustained(note, channel)
                self._port.note_off(channel, note)
                status = "note_off"

            self._settle()
            return self._action("key_up", status, self._port.drain())

    def pedal_down(self) -> dict:
        with self._lock:
            if self._pedal_down:
                return self._action("pedal_down", "already_down", self._port.drain())
            self._pedal_down = True
            self._send_sustain(self._active, True)
            self._settle()
            return self._action("pedal_down", "pedal_down", self._port.drain())

    def pedal_up(self) -> dict:
        with self._lock:
            if not self._pedal_down:
                return self._action("pedal_up", "already_up", self._port.drain())

            # Pedal-up is broadcast to every channel that was told pedal-down,
            # including the previous channel after a program switch.
            for channel in sorted(self._pedal_channels):
                self._send_sustain(channel, False)
            self._pedal_channels.clear()

            # Release every deferred note, whichever channel it belongs to.
            # Notes still physically held are intentionally left untouched.
            for voice in self._sustained:
                self._port.note_off(voice.channel, voice.note)
            self._sustained.clear()
            self._pedal_down = False

            self._settle()
            return self._action("pedal_up", "pedal_up", self._port.drain())

    def request_program(self, program: int, strategy: Strategy = "auto") -> dict:
        with self._lock:
            if not 0 <= program <= 127:
                raise ConflictError("program must be between 0 and 127")
            if strategy not in ("auto", "wait"):
                raise ConflictError("strategy must be 'auto' or 'wait'")

            current = self._channels[self._active].program

            if self._pending_program is not None:
                if program == current:
                    # Asking for the current patch cancels the queued switch.
                    self._pending_program = None
                    return self._action(
                        "program_change", "pending_cancelled", self._port.drain()
                    )
                self._pending_program = program
                self._pending_strategy = strategy
                status = self._settle()
                return self._action("program_change", status, self._port.drain())

            if program == current:
                return self._action(
                    "program_change", "already_current", self._port.drain()
                )

            self._pending_program = program
            self._pending_strategy = strategy
            status = self._settle()
            return self._action("program_change", status, self._port.drain())

    # -- observation ---------------------------------------------------------
    def state(self) -> dict:
        with self._lock:
            return self._action("state", "ok", [])

    def midi_log(self, limit: int | None = None) -> dict:
        with self._lock:
            messages = self._port.history()
            if limit is not None:
                messages = messages[-limit:] if limit > 0 else []
            return {
                "sent_total": self._port.sent_total,
                "returned": len(messages),
                "messages": [message.to_dict() for message in messages],
            }

    def reset(self) -> dict:
        with self._lock:
            self._held.clear()
            self._sustained.clear()
            self._pedal_channels.clear()
            self._pedal_down = False
            self._pending_program = None
            self._pending_strategy = "auto"
            self._active = self._initial_channel
            for channel in self._channels.values():
                channel.program = self._initial_program
                channel.pedal_down = False
            self._port.clear()
            return self._action("reset", "reset", [])

    # -- internals -----------------------------------------------------------
    def _settle(self) -> str:
        """Apply the queued program at the earliest moment allowed by the rules."""
        if self._pending_program is None:
            return "no_change"

        if self._channel_is_idle(self._active):
            self._commit_program(self._active, self._pending_program)
            self._pending_program = None
            return "applied_on_active"

        if self._pending_strategy == "auto":
            spare = self._find_idle_spare()
            if spare is not None:
                self._activate_with_program(spare, self._pending_program)
                self._pending_program = None
                return "applied_on_spare"

        return "queued_waiting"

    def _commit_program(self, channel: int, program: int) -> None:
        # Explicit invariant: never change a patch on a channel that still has
        # held or deferred notes.
        if not self._channel_is_idle(channel):
            raise AssertionError(f"channel {channel} is not idle")
        self._port.program_change(channel, program)
        self._channels[channel].program = program

    def _activate_with_program(self, channel: int, program: int) -> None:
        self._commit_program(channel, program)
        self._active = channel
        # If the pedal is held, mirror its state on the new channel so the
        # notes played there are also sustained from the player's point of view.
        if self._pedal_down and channel not in self._pedal_channels:
            self._send_sustain(channel, True)

    def _find_idle_spare(self) -> int | None:
        for number in self._channel_numbers:
            if number != self._active and self._channel_is_idle(number):
                return number
        return None

    def _channel_is_idle(self, channel: int) -> bool:
        return not self._held_on(channel) and not self._sustained_on(channel)

    def _held_on(self, channel: int) -> list[int]:
        return sorted(
            note for note, note_channel in self._held.items() if note_channel == channel
        )

    def _sustained_on(self, channel: int) -> list[int]:
        return sorted(voice.note for voice in self._sustained if voice.channel == channel)

    def _has_sustained(self, note: int, channel: int) -> bool:
        return any(
            voice.note == note and voice.channel == channel for voice in self._sustained
        )

    def _drop_sustained(self, note: int, channel: int) -> None:
        self._sustained = [
            voice
            for voice in self._sustained
            if not (voice.note == note and voice.channel == channel)
        ]

    def _send_sustain(self, channel: int, down: bool) -> None:
        self._port.sustain(channel, down)
        self._channels[channel].pedal_down = down
        if down:
            self._pedal_channels.add(channel)

    def _action(self, event: str, status: str, messages: Iterable[MidiMessage]) -> dict:
        channel_views = []
        occupied_channels = []
        for number in self._channel_numbers:
            held_notes = self._held_on(number)
            sustained_notes = self._sustained_on(number)
            occupied = bool(held_notes or sustained_notes)
            if occupied:
                occupied_channels.append(number)
            if number == self._active:
                role = "active"
            elif occupied:
                role = "finishing"
            else:
                role = "spare"
            channel_views.append(
                {
                    "channel": number,
                    "program": self._channels[number].program,
                    "role": role,
                    "held_notes": held_notes,
                    "sustained_notes": sustained_notes,
                    "pedal_down": self._channels[number].pedal_down,
                }
            )

        return {
            "event": event,
            "status": status,
            "active_channel": self._active,
            "current_program": self._channels[self._active].program,
            "pending_program": self._pending_program,
            "pending_strategy": (
                self._pending_strategy if self._pending_program is not None else None
            ),
            "pedal_down": self._pedal_down,
            "occupied_channels": occupied_channels,
            "channels": channel_views,
            "messages": [message.to_dict() for message in messages],
        }
