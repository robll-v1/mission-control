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
DB_RESYNC_BATCH_SIZE = 256
MAX_STREAMS_PER_TASK = 32
MAX_STREAMS_TOTAL = 128
_MAX_TASK_ID_LEN = 256
_MAX_SEQ_HEADER_LEN = 64


def get_engine() -> MissionEngine:
    from agent_mission_control.api.app import engine
    return engine


def _is_valid_task_id(task_id: str) -> bool:
    if not isinstance(task_id, str) or not task_id or len(task_id) > _MAX_TASK_ID_LEN:
        return False
    if task_id in ('.', '..') or '/' in task_id or '\\' in task_id or '\x00' in task_id:
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in task_id)


def _parse_seq(raw: str | int | None) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw if raw > 0 else 0
    raw_str = str(raw)
    if len(raw_str) > _MAX_SEQ_HEADER_LEN:
        return 0
    cleaned = raw_str.strip()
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
    if not _is_valid_task_id(task_id):
        raise HTTPException(status_code=400, detail='invalid task_id')

    task = await asyncio.to_thread(mission.db.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='task not found')

    if (
        mission.event_bus.subscriber_count(task_id) >= MAX_STREAMS_PER_TASK
        or mission.event_bus.subscriber_count() >= MAX_STREAMS_TOTAL
    ):
        raise HTTPException(status_code=429, detail='too many active event streams')

    # Prefer standard Last-Event-ID header (sent automatically on reconnect),
    # falling back to explicit query parameters for initial resume.
    initial_cursor = max(
        _parse_seq(last_event_id),
        _parse_seq(last_event_id_query),
        _parse_seq(since_seq),
    )

    async def _fetch_batch(after_seq: int) -> list[Event]:
        return await asyncio.to_thread(
            mission.db.list_events_after,
            task_id,
            after_seq=after_seq,
            limit=DB_RESYNC_BATCH_SIZE,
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
            # Drain backlog in bounded chunks so large event histories stay O(batch_size)
            # in memory and client disconnects abort promptly.
            while True:
                if await request.is_disconnected():
                    return
                backlog = await _fetch_batch(last_sent_seq)
                if not backlog:
                    break
                progressed = False
                for ev in backlog:
                    if ev.seq <= last_sent_seq:
                        continue
                    yield _format_sse_event(ev)
                    last_sent_seq = ev.seq
                    last_keepalive = time.monotonic()
                    progressed = True
                if len(backlog) < DB_RESYNC_BATCH_SIZE or not progressed:
                    break

            while True:
                if await request.is_disconnected():
                    break

                try:
                    timeout = min(CROSS_PROCESS_POLL_SEC, HEARTBEAT_INTERVAL_SEC)
                    kind, event = await asyncio.wait_for(sub.wait_next(), timeout=timeout)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    sent = False
                    while True:
                        if await request.is_disconnected():
                            return
                        catchup = await _fetch_batch(last_sent_seq)
                        if not catchup:
                            break
                        progressed = False
                        for ev in catchup:
                            if ev.seq <= last_sent_seq:
                                continue
                            yield _format_sse_event(ev)
                            last_sent_seq = ev.seq
                            last_keepalive = time.monotonic()
                            sent = True
                            progressed = True
                        if len(catchup) < DB_RESYNC_BATCH_SIZE or not progressed:
                            break
                    now = time.monotonic()
                    if not sent and now - last_keepalive >= HEARTBEAT_INTERVAL_SEC:
                        yield ': keepalive\n\n'
                        last_keepalive = now
                    continue

                if kind == 'shutdown':
                    break

                if kind == 'overflow':
                    while True:
                        if await request.is_disconnected():
                            return
                        resync = await _fetch_batch(last_sent_seq)
                        if not resync:
                            break
                        progressed = False
                        for ev in resync:
                            if ev.seq <= last_sent_seq:
                                continue
                            yield _format_sse_event(ev)
                            last_sent_seq = ev.seq
                            last_keepalive = time.monotonic()
                            progressed = True
                        if len(resync) < DB_RESYNC_BATCH_SIZE or not progressed:
                            break
                    continue

                assert event is not None
                if event.seq <= last_sent_seq:
                    continue

                if event.seq > last_sent_seq + 1:
                    while True:
                        if await request.is_disconnected():
                            return
                        gap_events = await _fetch_batch(last_sent_seq)
                        if not gap_events:
                            break
                        progressed = False
                        for ev in gap_events:
                            if ev.seq <= last_sent_seq:
                                continue
                            yield _format_sse_event(ev)
                            last_sent_seq = ev.seq
                            last_keepalive = time.monotonic()
                            progressed = True
                        if len(gap_events) < DB_RESYNC_BATCH_SIZE or not progressed:
                            break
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
