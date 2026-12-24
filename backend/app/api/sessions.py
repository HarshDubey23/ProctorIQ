from __future__ import annotations

import hmac
import secrets
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse

from backend.core.room_store import InMemoryRoomStore
from backend.core.session_scoring import apply_server_integrity_score
from backend.core.session_store import InMemorySessionStore, SessionStore
from backend.models.session import (
    Session,
    SessionCreate,
    SessionUpdate,
)
from backend.report.pdf import generate_session_pdf

router = APIRouter(prefix="/sessions", tags=["sessions"])


def _get_store(request: Request) -> SessionStore:
    return cast(SessionStore, request.app.state.session_store)


def _get_room_store(request: Request) -> InMemoryRoomStore:
    return cast(InMemoryRoomStore, request.app.state.room_store)


def _same(expected: str | None, given: str | None) -> bool:
    return bool(expected and given and hmac.compare_digest(expected.encode(), given.encode()))


async def _readable_session(
    session_id: str,
    x_session_token: str | None = Header(default=None),
    x_student_token: str | None = Header(default=None),
    x_host_token: str | None = Header(default=None),
    store: InMemorySessionStore = Depends(_get_store),
    room_store: InMemoryRoomStore = Depends(_get_room_store),
) -> Session:
    """The session, for whoever created it, the student taking it or that exam's host."""
    session = await store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    allowed = _same(await store.get_ws_token(session_id), x_session_token)
    room = await room_store.get_room_for_session(session_id)
    if room is not None:
        allowed = (
            allowed
            or _same(room.active_sessions[session_id].student_token, x_student_token)
            or _same(room.host_token, x_host_token)
        )
    if not allowed:
        raise HTTPException(status_code=403, detail="Not your session")
    return session


async def _editable_session(
    session: Session = Depends(_readable_session),
    room_store: InMemoryRoomStore = Depends(_get_room_store),
) -> Session:
    """Exam attempts change only through /api/rooms, so a student cannot rewrite theirs."""
    if await room_store.get_room_for_session(session.id) is not None:
        raise HTTPException(status_code=403, detail="Exam sessions cannot be edited")
    return session


@router.post("", status_code=201)
async def create_session(
    body: SessionCreate,
    store: InMemorySessionStore = Depends(_get_store),
    room_store: InMemoryRoomStore = Depends(_get_room_store),
) -> dict[str, Any]:
    session_id = body.id if body.id else uuid4().hex
    start = body.start if body.start is not None else datetime.now(UTC)
    existing = await store.get_session(session_id)
    if existing is not None:
        raise HTTPException(status_code=409, detail="Session already exists")
    # A student who made their own exam session could pick its start time, and so its deadline.
    if await room_store.get_room_for_session(session_id) is not None:
        raise HTTPException(status_code=403, detail="Exam sessions start from the exam room")
    session = Session(
        id=session_id,
        start=start,
        end=body.end,
        mode=body.mode,
        benchmark=body.benchmark,
    )
    created = await store.create_session(session)
    ws_token = secrets.token_urlsafe(24)
    await store.set_ws_token(session_id, ws_token)
    payload = created.model_dump(mode="json")
    payload["ws_token"] = ws_token
    return payload


@router.get("/{session_id}")
async def get_session(session: Session = Depends(_readable_session)) -> Session:
    return session


@router.patch("/{session_id}")
async def update_session(
    body: SessionUpdate,
    existing: Session = Depends(_editable_session),
    store: InMemorySessionStore = Depends(_get_store),
) -> Session:
    merged = existing.model_copy(deep=True)
    if body.end is not None:
        merged.end = body.end
    if body.mode is not None:
        merged.mode = body.mode
    return await store.update_session(merged)


@router.delete("/{session_id}", status_code=204)
async def delete_session(
    existing: Session = Depends(_editable_session),
    store: InMemorySessionStore = Depends(_get_store),
) -> None:
    blank = Session(
        id=existing.id,
        start=existing.start,
        end=datetime.now(UTC),
        mode=existing.mode,
    )
    await store.update_session(blank)


@router.get("/{session_id}/report")
async def get_session_report(
    session: Session = Depends(_readable_session),
    store: InMemorySessionStore = Depends(_get_store),
) -> StreamingResponse:
    # Always compute integrity fields server-side from the authoritative event log.
    apply_server_integrity_score(session)

    # Persist the computed scores back to the store so GET /api/sessions/{id}
    # reflects the same values as the downloaded report.
    await store.update_session(session)

    pdf_bytes = generate_session_pdf(session)
    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="proctoriq-{session.id[:8]}.pdf"'
        },
    )
