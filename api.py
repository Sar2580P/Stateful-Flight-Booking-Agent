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


# ── SSE helpers ────────────────────────────────────────────────────────────────

def sse_json(data: dict) -> str:
    """Format a dict as an SSE data line."""
    return f"data: {json.dumps(data)}\n\n"


# In-memory session store: session_id → BookingState
sse_sessions: dict[str, BookingState] = {}


@app.get('/api/booking/stream')
async def booking_stream(user_text: str = ""):
    """Stream the booking graph as JSON events over SSE."""
    session_id = str(uuid.uuid4())
    state = BookingState(
        event_queue=asyncio.Queue(),
        input_ready=asyncio.Event(),
    )
    sse_sessions[session_id] = state

    async def event_generator():
        # 1. Send session_id so browser knows where to POST responses
        yield sse_json({'type': 'session', 'session_id': session_id})

        # 2. Run the graph in a background task
        from stateful_agent import ParseIntent
        graph_task = asyncio.create_task(
            booking_graph.run(ParseIntent(user_text), state=state)
        )

        # 3. Drain the event queue and yield SSE events until done
        try:
            done_received = False
            while not done_received:
                try:
                    event = await asyncio.wait_for(
                        state.event_queue.get(), timeout=5.0
                    )
                    yield sse_json(event)
                    if event.get('type') == 'done':
                        done_received = True
                        break
                except asyncio.TimeoutError:
                    # Send heartbeat event to keep connection alive
                    yield sse_json({'type': 'heartbeat'})

            # After graph finishes, drain any remaining queued events (including 'done')
            while True:
                try:
                    event = state.event_queue.get_nowait()
                    yield sse_json(event)
                    if event.get('type') == 'done':
                        break
                except asyncio.QueueEmpty:
                    break

            # If no errors occurred, graph completed successfully
            if graph_task.done() and not done_received:
                exc = graph_task.exception()
                if exc:
                    yield sse_json({'type': 'error', 'message': str(exc)})
        except asyncio.CancelledError:
            yield sse_json({'type': 'error', 'message': 'Connection cancelled'})
        except Exception as e:
            yield sse_json({'type': 'error', 'message': str(e)})
        finally:
            sse_sessions.pop(session_id, None)
            if not graph_task.done():
                graph_task.cancel()

    return StreamingResponse(
        event_generator(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


class RespondSSERequest(PydanticBaseModel):
    answer: str


@app.post('/api/booking/{session_id}/respond')
async def sse_respond(session_id: str, req: RespondSSERequest):
    """Browser sends user input back here; wakes the waiting graph node."""
    state = sse_sessions.get(session_id)
    if state is None:
        raise HTTPException(status_code=404, detail='Session not found.')
    state.pending_input = req.answer
    state.input_ready.set()
    return {'ok': True}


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
