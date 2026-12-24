"""Who may read or change a session: its owner, the student who joined, or the exam host."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.tests.test_live_exam import CORRECT, _join, _setup, _st


@pytest.mark.parametrize(("method", "suffix"), [("GET", ""), ("GET", "/report"), ("PATCH", ""), ("DELETE", "")])
def test_a_session_needs_its_own_token(method: str, suffix: str) -> None:
    with TestClient(create_app()) as client:
        made = client.post("/api/sessions", json={"id": "mine", "mode": "selftest"}).json()
        other = client.post("/api/sessions", json={"id": "other", "mode": "selftest"}).json()
        body = {"mode": "x"} if method == "PATCH" else None

        def call(headers: dict[str, str]) -> int:
            status: int = client.request(method, f"/api/sessions/mine{suffix}", headers=headers, json=body).status_code
            return status

        assert call({}) == 403
        assert call({"X-Session-Token": ""}) == 403
        assert call({"X-Session-Token": other["ws_token"]}) == 403
        assert call({"X-Session-Token": made["ws_token"]}) in (200, 204)


def test_sessions_cannot_be_listed() -> None:
    with TestClient(create_app()) as client:
        client.post("/api/sessions", json={"id": "private", "mode": "selftest"})
        assert client.get("/api/sessions").status_code == 405


def test_exam_session_is_readable_only_by_its_student_and_host() -> None:
    with TestClient(create_app()) as client:
        ids, elsewhere = _setup(client), _setup(client)
        rid = ids["room_id"]
        asha, ravi = _join(client, rid), _join(client, rid, "Ravi")
        client.post(f"/api/rooms/{rid}/start", headers=_st(asha), json={"session_id": asha["session_id"]})
        for suffix in ("", "/report"):
            url = f"/api/sessions/{asha['session_id']}{suffix}"
            assert client.get(url).status_code == 403
            assert client.get(url, headers=_st(ravi)).status_code == 403
            assert client.get(url, headers={"X-Host-Token": elsewhere["room_token"]}).status_code == 403
            assert client.get(url, headers=_st(asha)).status_code == 200
            assert client.get(url, headers={"X-Host-Token": ids["room_token"]}).status_code == 200


def test_student_cannot_get_the_answer_key_or_edit_the_record_mid_exam() -> None:
    with TestClient(create_app()) as client:
        ids = _setup(client)
        rid = ids["room_id"]
        s = _join(client, rid)
        sid = s["session_id"]
        ws_token = client.post(f"/api/rooms/{rid}/start", headers=_st(s), json={"session_id": sid}).json()["ws_token"]
        mine = {**_st(s), "X-Session-Token": ws_token}
        with client.websocket_connect(f"/ws/{sid}?token={ws_token}&room_id={rid}") as ws:
            ws.send_json({"type": "flag", "event_type": "tab_switch", "timestamp_s": 1.0})
            ws.receive_json()
        before = client.get(f"/api/sessions/{sid}", headers=mine).json()
        assert before["events"]

        # Setting `end` used to open the review, which holds every correct answer.
        client.patch(f"/api/sessions/{sid}", headers=mine, json={"end": datetime.now(UTC).isoformat()})
        assert client.get(f"/api/papers/{ids['paper_id']}/review", params={"student_token": sid}).status_code == 403
        # The old submit route scored any guess, as often as you asked.
        guess = {"answers": [{"question_id": k, "selected_answer": v} for k, v in CORRECT.items()]}
        assert client.post(f"/api/sessions/{sid}/submit", headers=mine, json=guess).status_code in (404, 405)
        # Deleting used to wipe the proctoring flags.
        client.delete(f"/api/sessions/{sid}", headers=mine)
        assert client.get(f"/api/sessions/{sid}", headers=mine).json() == before


def test_student_cannot_create_their_own_exam_session_to_stretch_the_timer() -> None:
    with TestClient(create_app()) as client:
        ids = _setup(client)
        rid = ids["room_id"]
        s = _join(client, rid)
        later = datetime.now(UTC) + timedelta(days=1)
        made = client.post("/api/sessions", json={"id": s["session_id"], "mode": "exam", "start": later.isoformat()})
        assert made.status_code == 403
        started = client.post(f"/api/rooms/{rid}/start", headers=_st(s), json={"session_id": s["session_id"]}).json()
        assert datetime.fromisoformat(started["deadline"]) < datetime.now(UTC) + timedelta(minutes=31)


def test_report_does_not_contain_other_peoples_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.app.api import sessions

    seen: list[tuple[object, ...]] = []

    def fake_pdf(*args: object, **kwargs: object) -> bytes:
        seen.append((*args[1:], *kwargs.values()))
        return b"%PDF"

    monkeypatch.setattr(sessions, "generate_session_pdf", fake_pdf)
    with TestClient(create_app()) as client:
        token = client.post("/api/sessions", json={"id": "mine", "mode": "selftest"}).json()["ws_token"]
        client.post("/api/sessions", json={"id": "someone-else", "mode": "selftest"})
        assert client.get("/api/sessions/mine/report", headers={"X-Session-Token": token}).status_code == 200
    assert seen == [()]
