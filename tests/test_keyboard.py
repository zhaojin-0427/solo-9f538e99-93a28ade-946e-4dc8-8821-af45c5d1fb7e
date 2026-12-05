"""Test suite for the single-keyboard MIDI bridge.

Run with ``python3 -m pytest -q`` (see README for the exact command).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.engine import ConflictError, KeyboardEngine
from app.main import app


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as test_client:
        # Replace the lifespan-created engine so tests start from a known state.
        app.state.engine = KeyboardEngine(channels=[0, 1], initial_program=0)
        yield test_client


def msg(channel: int, kind: str, **extra) -> dict:
    return {"channel": channel, "type": kind, **extra}


# --- basic routing -------------------------------------------------------

def test_index_redirects_to_docs(client: TestClient):
    response = client.get("/", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert response.headers["location"] == "/docs"
    assert client.get("/docs").status_code == 200


def test_health_and_state(client: TestClient):
    body = client.get("/health").json()
    assert body == {
        "status": "ok",
        "active_channel": 0,
        "current_program": 0,
        "pending_program": None,
    }
    state = client.get("/state").json()
    assert state["active_channel"] == 0
    assert state["channels"][0]["role"] == "active"
    assert state["channels"][1]["role"] == "spare"


def test_key_down_then_key_up_same_channel(client: TestClient):
    down = client.post("/key/down", json={"note": 60, "velocity": 100}).json()
    assert down["messages"] == [msg(0, "note_on", note=60, velocity=100)]
    up = client.post("/key/up", json={"note": 60}).json()
    assert up["messages"] == [msg(0, "note_off", note=60)]
    assert client.get("/state").json()["occupied_channels"] == []


def test_duplicate_key_down_conflicts(client: TestClient):
    client.post("/key/down", json={"note": 60})
    assert client.post("/key/down", json={"note": 60}).status_code == 409


def test_key_up_without_key_down_conflicts(client: TestClient):
    assert client.post("/key/up", json={"note": 60}).status_code == 409


# --- sustain pedal -------------------------------------------------------

def test_pedal_down_and_up_emit_cc64(client: TestClient):
    body = client.post("/pedal/down").json()
    assert body["messages"] == [
        msg(0, "control_change", controller=64, value=127)
    ]
    body = client.post("/pedal/up").json()
    assert body["messages"] == [msg(0, "control_change", controller=64, value=0)]


def test_key_up_under_pedal_defers_note_off(client: TestClient):
    client.post("/key/down", json={"note": 60})
    client.post("/pedal/down")
    body = client.post("/key/up", json={"note": 60}).json()
    assert body["messages"] == []
    assert body["status"] == "sustain_held"
    assert body["channels"][0]["sustained_notes"] == [60]


def test_pedal_up_releases_deferred_notes_only(client: TestClient):
    client.post("/key/down", json={"note": 60})
    client.post("/key/down", json={"note": 64})
    client.post("/pedal/down")
    client.post("/key/up", json={"note": 60})  # deferred
    body = client.post("/pedal/up").json()
    assert body["messages"] == [
        msg(0, "control_change", controller=64, value=0),
        msg(0, "note_off", note=60),
    ]
    # 64 is still physically held
    assert body["channels"][0]["held_notes"] == [64]
    up = client.post("/key/up", json={"note": 64}).json()
    assert up["messages"] == [msg(0, "note_off", note=64)]


# --- program changes ------------------------------------------------------

def test_program_change_when_idle_applies_immediately(client: TestClient):
    body = client.post("/program", json={"program": 9}).json()
    assert body["status"] == "applied_on_active"
    assert body["current_program"] == 9
    assert body["pending_program"] is None
    assert body["messages"] == [msg(0, "program_change", program=9)]


def test_program_change_waits_until_held_note_released(client: TestClient):
    client.post("/key/down", json={"note": 60})
    body = client.post("/program", json={"program": 9, "strategy": "wait"}).json()
    assert body["status"] == "queued_waiting"
    assert body["current_program"] == 0
    assert body["pending_program"] == 9
    client.post("/key/up", json={"note": 60})
    state = client.get("/state").json()
    assert state["current_program"] == 9
    assert state["pending_program"] is None


def test_program_change_waits_through_sustain(client: TestClient):
    client.post("/key/down", json={"note": 60})
    client.post("/pedal/down")
    client.post("/key/up", json={"note": 60})
    body = client.post("/program", json={"program": 9, "strategy": "wait"}).json()
    assert body["pending_program"] == 9
    assert body["current_program"] == 0
    client.post("/pedal/up")
    assert client.get("/state").json()["current_program"] == 9


def test_pedal_up_after_switch_releases_pre_switch_notes(client: TestClient):
    # The core rehearsal scenario: hold pedal, play a note, switch patches on
    # a spare channel, then lift the pedal -- the pre-switch note must end on
    # its original channel while the still-held notes keep sounding.
    client.post("/key/down", json={"note": 60})       # ch0
    client.post("/pedal/down")
    client.post("/key/up", json={"note": 60})         # deferred on ch0
    body = client.post("/program", json={"program": 9, "strategy": "auto"}).json()
    assert body["status"] == "applied_on_spare"
    assert body["active_channel"] == 1
    assert body["current_program"] == 9
    assert body["channels"][1]["pedal_down"] is True
    assert body["messages"] == [
        msg(1, "program_change", program=9),
        msg(1, "control_change", controller=64, value=127),
    ]

    client.post("/key/down", json={"note": 61})       # ch1, new patch
    client.post("/key/down", json={"note": 62})
    client.post("/key/up", json={"note": 62})         # deferred on ch1
    body = client.post("/pedal/up").json()
    assert msg(0, "control_change", controller=64, value=0) in body["messages"]
    assert msg(1, "control_change", controller=64, value=0) in body["messages"]
    assert msg(0, "note_off", note=60) in body["messages"]
    assert msg(1, "note_off", note=62) in body["messages"]
    # 61 was still held at pedal-up and must not have been released
    assert not any(
        m["type"] == "note_off" and m["note"] == 61 for m in body["messages"]
    )
    assert body["channels"][1]["held_notes"] == [61]
    # releasing the held key now goes to the channel that received note-on
    up = client.post("/key/up", json={"note": 61}).json()
    assert up["messages"] == [msg(1, "note_off", note=61)]


def test_spare_is_reused_after_previous_channel_finishes(client: TestClient):
    client.post("/key/down", json={"note": 60})
    client.post("/pedal/down")
    client.post("/key/up", json={"note": 60})
    client.post("/program", json={"program": 9})          # -> ch1
    client.post("/pedal/up")                             # ch0 clears
    client.post("/key/down", json={"note": 61})          # ch1 held
    body = client.post("/program", json={"program": 4}).json()
    assert body["status"] == "applied_on_spare"
    assert body["active_channel"] == 0                   # reused the now-idle ch0
    assert body["messages"][0] == msg(0, "program_change", program=4)


def test_new_notes_keep_current_patch_while_waiting(client: TestClient):
    client.post("/key/down", json={"note": 60})
    body = client.post("/program", json={"program": 9, "strategy": "wait"}).json()
    assert body["pending_program"] == 9
    down = client.post("/key/down", json={"note": 61}).json()
    assert down["current_program"] == 0
    assert down["messages"] == [msg(0, "note_on", note=61, velocity=100)]
    client.post("/key/up", json={"note": 61})
    client.post("/key/up", json={"note": 60})
    state = client.get("/state").json()
    assert state["current_program"] == 9
    assert state["pending_program"] is None


def test_single_channel_needs_to_wait(client: TestClient):
    app.state.engine = KeyboardEngine(channels=[0], initial_program=0)
    client.post("/key/down", json={"note": 60})
    body = client.post("/program", json={"program": 9}).json()
    assert body["status"] == "queued_waiting"
    assert body["current_program"] == 0
    client.post("/key/up", json={"note": 60})
    assert client.get("/state").json()["current_program"] == 9


def test_same_program_is_a_noop_and_queued_change_cancels(client: TestClient):
    body = client.post("/program", json={"program": 0}).json()
    assert body["status"] == "already_current"
    assert body["messages"] == []

    client.post("/key/down", json={"note": 60})
    client.post("/program", json={"program": 9, "strategy": "wait"})
    body = client.post("/program", json={"program": 0, "strategy": "wait"}).json()
    assert body["status"] == "pending_cancelled"
    assert body["pending_program"] is None


def test_midi_log_reflects_sent_messages(client: TestClient):
    client.post("/key/down", json={"note": 60})
    client.post("/pedal/down")
    log = client.get("/midi/log").json()
    assert log["sent_total"] == 2
    assert log["messages"] == [
        msg(0, "note_on", note=60, velocity=100),
        msg(0, "control_change", controller=64, value=127),
    ]


def test_engine_rejects_invalid_configuration():
    with pytest.raises(ValueError):
        KeyboardEngine(channels=[])
    with pytest.raises(ValueError):
        KeyboardEngine(channels=[0, 0])
    with pytest.raises(ValueError):
        KeyboardEngine(channels=[16])


def test_engine_key_up_without_hold_raises():
    engine = KeyboardEngine(channels=[0, 1])
    with pytest.raises(ConflictError):
        engine.key_up(60)
