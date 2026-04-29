import asyncio
import datetime
import json
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel as PydanticBaseModel

from pydantic_graph import End

from data import FLIGHTS_WEB_PAGE
from states import BookingState, Deps
from stateful_agent import (
    ConfirmFlight,
    SearchFlight,
    SelectSeat,
    booking_graph,
)

app = FastAPI(title='Flight Booking API')


# ── Milestone 1: Bare SSE test endpoint ───────────────────────────────────────

def sse_json(data: dict) -> str:
    """Format a dict as an SSE data line."""
    return f"data: {json.dumps(data)}\n\n"


@app.get('/api/booking/stream')
async def booking_stream_test(user_text: str = ""):
    """Temporary SSE test endpoint — streams hardcoded events to prove the pipe works."""
    async def event_generator():
        yield sse_json({'type': 'session', 'session_id': 'test-123'})
        await asyncio.sleep(1)
        yield sse_json({'type': 'loading', 'message': 'Analyzing your request...'})
        await asyncio.sleep(1)
        yield sse_json({
            'type': 'asking',
            'node': 'NeedClarification',
            'prompt': f'You said: "{user_text}". Where do you want to fly?',
        })
        await asyncio.sleep(2)
        yield sse_json({
            'type': 'confirm_params',
            'params': {
                'origin': 'SFO',
                'destination': 'ANC',
                'date': '2025-01-10',
                'class': 'economy',
            },
        })
        await asyncio.sleep(1)
        yield sse_json({
            'type': 'confirm_flight',
            'flight': {
                'number': 'SFO-AK123',
                'price': 350,
                'origin': 'SFO',
                'destination': 'ANC',
                'date': '2025-01-10',
            },
        })
        await asyncio.sleep(1)
        yield sse_json({'type': 'done', 'result': 'Purchased SFO-AK123 — seat 14A'})

    return StreamingResponse(
        event_generator(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )

# In-memory session store: session_id → {state, waiting_for}
sessions: dict[str, dict] = {}


class StartRequest(PydanticBaseModel):
    origin: str = 'SFO'
    destination: str = 'ANC'
    date: str = '2025-01-10'


class RespondRequest(PydanticBaseModel):
    answer: str


async def run_until_input(start_node, state: BookingState) -> dict:
    """Step through the graph until the next user-input node or End."""
    async with booking_graph.iter(start_node, state=state) as run:
        while True:
            node = await run.next()
            if isinstance(node, End):
                return {'type': 'done', 'message': node.data}
            elif isinstance(node, ConfirmFlight):
                assert state.selected_flight is not None
                return {
                    'type': 'confirm_flight',
                    'flight': state.selected_flight.model_dump(mode='json'),
                }
            elif isinstance(node, SelectSeat):
                return {
                    'type': 'select_seat',
                    'error': state.last_error,
                }


@app.post('/booking/start')
async def start_booking(req: StartRequest):
    try:
        date = datetime.date.fromisoformat(req.date)
    except ValueError:
        raise HTTPException(status_code=400, detail='Invalid date. Use YYYY-MM-DD.')

    deps = Deps(
        web_page_text=FLIGHTS_WEB_PAGE,
        req_origin=req.origin.upper(),
        req_destination=req.destination.upper(),
        req_date=date,
    )
    state = BookingState(deps=deps)
    step = await run_until_input(SearchFlight(), state)

    session_id = str(uuid.uuid4())
    if step['type'] != 'done':
        sessions[session_id] = {'state': state, 'waiting_for': step['type']}

    return {'session_id': session_id, 'step': step}


@app.post('/booking/{session_id}/respond')
async def respond(session_id: str, req: RespondRequest):
    session = sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail='Session not found.')

    state: BookingState = session['state']
    waiting_for: str = session['waiting_for']
    state.pending_input = req.answer

    if waiting_for == 'confirm_flight':
        resume_node = ConfirmFlight()
    elif waiting_for == 'select_seat':
        resume_node = SelectSeat()
    else:
        raise HTTPException(status_code=400, detail='Unexpected session state.')

    step = await run_until_input(resume_node, state)

    if step['type'] == 'done':
        sessions.pop(session_id, None)
    else:
        sessions[session_id] = {'state': state, 'waiting_for': step['type']}

    return {'step': step}


# Serve the frontend — must be last so API routes take priority
app.mount('/', StaticFiles(directory='static', html=True), name='static')
