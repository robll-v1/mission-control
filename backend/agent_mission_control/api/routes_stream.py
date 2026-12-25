from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.core.models import Event

HEARTBEAT_INTERVAL_SEC = 15.0
CROSS_PROCESS_POLL_SEC = 1.5


def get_engine() -> MissionEngine:
    from agent_mission_control.api.app import engine
    return engine


def _parse_seq(raw: str | int | None) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw if raw > 0 else 0
    cleaned = str(raw).strip()
    if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
        return 0
    stripped = cleaned.lstrip('0')
    if not stripped or len(stripped) > 18:
        return 0
    return int(stripped)


def _format_sse_event(event: Event) -> str:
    # Include `id: <seq>` so browser EventSource sends `Last-Event-ID: <seq>`
    # automatically on reconnect. Keep the default SSE message event type (no
    # custom `event:` line) so `EventSource.onmessage` continues to receive
    # every event payload cleanly.
    return f'id: {event.seq}\ndata: {json.dumps(event.model_dump())}\n\n'


router = APIRouter(prefix='/api/tasks', tags=['stream'])


@router.get('/{task_id}/stream')
async def stream_task(
    task_id: str,
    request: Request,
    last_event_id: str | None = Header(default=None, alias='Last-Event-ID'),
    since_seq: str | None = Query(default=None),
    last_event_id_query: str | None = Query(default=None, alias='last_event_id'),
    mission: MissionEngine = Depends(get_engine),
):
    task = await asyncio.to_thread(mission.db.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='task not found')

    # Prefer standard Last-Event-ID header (sent automatically on reconnect),
    # falling back to explicit query parameters for initial resume.
    initial_cursor = max(
        _parse_seq(last_event_id),
        _parse_seq(last_event_id_query),
        _parse_seq(since_seq),
    )

    async def event_generator():
        last_sent_seq = initial_cursor
        # Subscribe INSIDE the generator (strictly before reading the DB backlog)
        # so disconnecting before iteration starts never leaks a subscriber, and
        # boundary-window events are still captured and deduplicated by `seq`.
        loop = asyncio.get_running_loop()
        last_keepalive = time.monotonic()
        sub = mission.event_bus.subscribe(task_id, loop=loop)
        try:
            backlog = await asyncio.to_thread(
                mission.db.list_events_after, task_id, after_seq=last_sent_seq
            )
            for ev in backlog:
                if ev.seq <= last_sent_seq:
                    continue
                yield _format_sse_event(ev)
                last_sent_seq = ev.seq
                last_keepalive = time.monotonic()

            while True:
                if await request.is_disconnected():
                    break

                try:
                    timeout = min(CROSS_PROCESS_POLL_SEC, HEARTBEAT_INTERVAL_SEC)
                    kind, event = await asyncio.wait_for(sub.wait_next(), timeout=timeout)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    catchup = await asyncio.to_thread(
                        mission.db.list_events_after, task_id, after_seq=last_sent_seq
                    )
                    sent = False
                    for ev in catchup:
                        if ev.seq <= last_sent_seq:
                            continue
                        yield _format_sse_event(ev)
                        last_sent_seq = ev.seq
                        last_keepalive = time.monotonic()
                        sent = True
                    now = time.monotonic()
                    if not sent and now - last_keepalive >= HEARTBEAT_INTERVAL_SEC:
                        yield ': keepalive\n\n'
                        last_keepalive = now
                    continue

                if kind == 'shutdown':
                    break

                if kind == 'overflow':
                    resync = await asyncio.to_thread(
                        mission.db.list_events_after, task_id, after_seq=last_sent_seq
                    )
                    for ev in resync:
                        if ev.seq <= last_sent_seq:
                            continue
                        yield _format_sse_event(ev)
                        last_sent_seq = ev.seq
                        last_keepalive = time.monotonic()
                    continue

                assert event is not None
                if event.seq <= last_sent_seq:
                    continue

                if event.seq > last_sent_seq + 1:
                    gap_events = await asyncio.to_thread(
                        mission.db.list_events_after, task_id, after_seq=last_sent_seq
                    )
                    for ev in gap_events:
                        if ev.seq <= last_sent_seq:
                            continue
                        yield _format_sse_event(ev)
                        last_sent_seq = ev.seq
                        last_keepalive = time.monotonic()
                    continue

                yield _format_sse_event(event)
                last_sent_seq = event.seq
                last_keepalive = time.monotonic()
        finally:
            mission.event_bus.unsubscribe(sub)

    return StreamingResponse(
        event_generator(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
        },
    )
