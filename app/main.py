"""FastAPI application for the single-keyboard rehearsal interface.

Endpoints (all visible and tryable at ``/docs``):

* ``POST /key/down``     -- MIDI note-on on the currently active channel
* ``POST /key/up``       -- MIDI note-off, always on the channel that got the note-on
* ``POST /pedal/down``   -- sustain CC64 = 127
* ``POST /pedal/up``     -- sustain CC64 = 0 and note-offs for all deferred notes
* ``POST /program``      -- request a patch change (``auto`` borrows a spare
                            channel, ``wait`` queues until the active channel is idle)
* ``GET  /state``        -- current/pending program, channel occupancy, held/sustained notes
* ``GET  /midi/log``     -- everything sent to the simulated MIDI port
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from .engine import ConflictError, KeyboardEngine


class NoteDownRequest(BaseModel):
    note: int = Field(..., ge=0, le=127, description="MIDI note number")
    velocity: int = Field(100, ge=1, le=127, description="MIDI velocity")


class NoteUpRequest(BaseModel):
    note: int = Field(..., ge=0, le=127, description="MIDI note number")


class ProgramRequest(BaseModel):
    program: int = Field(..., ge=0, le=127, description="MIDI program number")
    strategy: Literal["auto", "wait"] = Field(
        "auto",
        description=(
            "auto: borrow an idle spare channel so new notes use the new patch "
            "immediately; wait: queue the change until the active channel is idle "
            "(new notes keep using the current patch in the meantime)"
        ),
    )


def engine_from(request: Request) -> KeyboardEngine:
    return request.app.state.engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.engine = KeyboardEngine.from_env()
    yield


app = FastAPI(
    title="Single-keyboard rehearsal MIDI bridge",
    description=(
        "Simulated local MIDI port for one keyboard: key down/up, sustain pedal, "
        "and program changes that wait for the old notes to finish or borrow an "
        "idle spare channel. Every response lists the current and pending "
        "programs, channel occupancy, and the MIDI messages emitted by that call."
    ),
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", summary="Liveness plus a compact state summary")
def health(request: Request) -> dict:
    engine = engine_from(request)
    return {
        "status": "ok",
        "active_channel": engine.active_channel,
        "current_program": engine.current_program,
        "pending_program": engine.pending_program,
    }


@app.get("/state", summary="Full current state (programs, channels, notes)")
def get_state(request: Request) -> dict:
    return engine_from(request).state()


@app.get("/midi/log", summary="Recent messages sent to the simulated MIDI port")
def get_midi_log(
    request: Request,
    limit: int = Query(50, ge=0, le=512, description="0 returns no messages"),
) -> dict:
    return engine_from(request).midi_log(limit=limit)


@app.post("/key/down", summary="Press a key (note-on on the active channel)")
def key_down(body: NoteDownRequest, request: Request) -> dict:
    try:
        return engine_from(request).key_down(body.note, body.velocity)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/key/up", summary="Release a key (note-off on its original channel)")
def key_up(body: NoteUpRequest, request: Request) -> dict:
    try:
        return engine_from(request).key_up(body.note)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/pedal/down", summary="Press the sustain pedal")
def pedal_down(request: Request) -> dict:
    return engine_from(request).pedal_down()


@app.post("/pedal/up", summary="Release the pedal and every deferred note")
def pedal_up(request: Request) -> dict:
    return engine_from(request).pedal_up()


@app.post("/program", summary="Request a program (patch) change")
def program_change(body: ProgramRequest, request: Request) -> dict:
    try:
        return engine_from(request).request_program(body.program, body.strategy)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/reset", summary="Reset the simulation (handy while trying /docs)")
def reset(request: Request) -> dict:
    return engine_from(request).reset()
