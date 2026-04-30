# ✈ Stateful Flight Booking Agent

An AI-powered flight booking assistant built as an **async finite state machine** using [pydantic-graph](https://ai.pydantic.dev/pydantic-graph/) and [pydantic-ai](https://ai.pydantic.dev/). The agent walks the user through a full booking flow — from natural-language intent parsing to flight search, confirmation, seat selection, and purchase — all streamed in real-time to a browser via **Server-Sent Events (SSE)**.

<!-- <p align="center">
  <img src="pics/image1.png" alt="booking_graph" height="300"/>
</p>

<p align="center">
  <img src="pics/image2.png" alt="booking_graph" height="300"/>
</p>

<p align="center">
  <img src="pics/mermaid_diag.jpeg" alt="booking_graph" height="300"/>
</p>
 -->

<!-- 
<div style="
  display: grid;
  grid-template-columns: repeat(2, auto);
  gap: 12px;
  justify-content: center;
  align-items: center;
">
  <img src="pics/image1.png" height="300" />
  <img src="pics/image2.png" height="300" />
  <img src="pics/image3.png" height="300" />

  <img src="pics/mermaid_diag.jpeg" height="300" />
</div> -->


<div style="
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 12px;
  justify-content: center;
  align-items: center;
">
  <img src="pics/image1.png" />
  <img src="pics/image2.png" />
  <img src="pics/image3.png" />
  <img src="pics/mermaid_diag.jpeg" />
</div>
---

## Table of Contents

- [Architecture Overview](#architecture-overview)
- [The Two-Agent Pattern](#the-two-agent-pattern)
- [Graph Nodes](#graph-nodes)
- [SSE Streaming Architecture](#sse-streaming-architecture)
- [Project Structure](#project-structure)
- [Setup & Run](#setup--run)
- [Configuration](#configuration)
- [How It Works End-to-End](#how-it-works-end-to-end)

---

## Architecture Overview

The system has four layers:

<p align="center">
  <img src="pics/AI Agent Interaction-2026-04-30-000701.png" alt="booking_graph" height="700"/>
</p>

**Key design decisions:**

- **pydantic-graph** for the state machine — type-safe node transitions enforced at the type level; each node's `run()` return type declares exactly which nodes can follow it.
- **pydantic-ai** for LLM calls — agent definitions with tools, structured output types, and usage tracking.
- **Two-agent pattern** everywhere — separates reasoning from formatting to avoid structured-output failures on complex prompts.
- **SSE for real-time streaming** — single persistent HTTP connection; the graph pushes events as it progresses.

---

## The Two-Agent Pattern

Every AI task in the system follows the same architecture:

```
User input
    │
    ▼
┌──────────────────────────┐
│  Analysis Agent (large)  │  ← Reasons freely, returns plain text
│  e.g. gpt-4o / gpt-oss   │     No output-format constraints
└──────────┬───────────────┘
           │ plain-text description
           ▼
┌──────────────────────────┐
│  Parse Agent (small)     │  ← Converts text → exact Pydantic schema
│  e.g. gpt-4o-mini        │     TripIntent, FlightDetails, SeatPreference
└──────────┴───────────────┘
           │ structured output
           ▼
      Next graph node
```

**Why split?** Large models struggle with complex reasoning AND strict output formatting simultaneously. By separating the two concerns:
- The analysis agent can think freely without format constraints.
- The parse agent handles only simple text-to-schema conversion — small models excel at this.
- Structured-output failures drop to near zero.

This pattern is applied to three domains:

| Domain | Analysis Agent | Parse Agent | Output Type |
|--------|---------------|-------------|-------------|
| Intent | `intent_analysis_agent` | `intent_parse_agent` | `TripIntent` |
| Search | `search_analysis_agent` | `search_parse_agent` | `FlightDetails \| NoFlightFound` |
| Seat | `seat_analysis_agent` | `seat_parse_agent` | `SeatPreference \| Failed` |

---

## Graph Nodes

The booking flow is an async finite state machine with 8 nodes:

<p align="center">
  <img src="pics/mermaid_diag.jpeg" alt="booking_graph" height="300"/>
</p>

### Node Types

Nodes fall into two categories:

**Action nodes** — call AI agents, perform computation, emit `loading` events:
| Node | What it does |
|------|-------------|
| `ParseIntent` | Two-agent intent pipeline: understands free-form text, resolves relative dates, extracts IATA codes |
| `SearchFlight` | Calls extraction tool (SerpAPI or mock data), finds best-matching flight with retry loop |
| `EvaluateSeat` | Two-agent seat pipeline: maps "window near the front" → `SeatPreference(row=1, seat='F')` |
| `PurchaseTicket` | Terminal node — simulates booking (would call airline API in production) |

**Pause nodes** — emit an event to the UI and wait for user input:
| Node | Event Type | What it asks |
|------|-----------|-------------|
| `NeedClarification` | `asking` | Missing fields: origin, destination, date, or class |
| `ConfirmSearchParams` | `confirm_params` | Shows parsed trip parameters for confirmation |
| `ConfirmFlight` | `confirm_flight` | Shows flight details — buy or keep searching? |
| `SelectSeat` | `asking` | What seat would you like? |

### State

All nodes share a single `BookingState` dataclass that flows through the graph:

```python
@dataclass
class BookingState:
    deps: Deps | None                          # Search dependencies (route, date)
    trip_intent: TripIntent | None             # Parsed user intent
    intent_messages: list[ModelMessage]         # Conversation history for intent agent
    search_messages: list[ModelMessage]         # Conversation history for search agent
    seat_analysis_messages: list[ModelMessage]  # Conversation history for seat agent
    usage: RunUsage                            # Token usage tracking
    selected_flight: FlightDetails | None      # Currently selected flight
    pending_input: str | None                  # User's latest response
    event_queue: asyncio.Queue | None          # SSE bridge: node → browser
    input_ready: asyncio.Event | None          # SSE bridge: browser → node
```

---

## SSE Streaming Architecture

The key innovation: graph nodes communicate with the browser through an **`asyncio.Queue`** (for emitting events) and an **`asyncio.Event`** (for receiving user input), all over a single persistent SSE connection.

### How It Works

<p align="center">
  <img src="pics/AI Agent Interaction-2026-04-30-001303.png" alt="booking_graph" height="900"/>
</p>




### The SSE Bridge

Two helper functions in `stateful_agent.py` bridge graph nodes to the SSE stream:

```python
async def _emit_event(state, event):
    """Push a loading/done event (no-op in CLI mode)."""
    if state.event_queue is not None:
        await state.event_queue.put(event)

async def _emit_and_wait(state, event):
    """Push an event and wait for user response (falls back to sync in CLI)."""
    if state.event_queue is not None:
        await state.event_queue.put(event)
        state.input_ready.clear()
        await state.input_ready.wait()
    answer = state.pending_input or ''
    state.pending_input = None
    return answer
```

Both functions check `event_queue is not None` — when `None` (CLI mode), they fall back to reading `pending_input` synchronously, so the same graph code works in both CLI and web modes.

### Event Types

| Event | Direction | Purpose |
|-------|-----------|---------|
| `session` | Server → Browser | Provides `session_id` for POST requests |
| `loading` | Server → Browser | Agent is processing (show spinner) |
| `asking` | Server → Browser | Free-text input needed |
| `confirm_params` | Server → Browser | Trip parameters for confirmation |
| `confirm_flight` | Server → Browser | Flight details for buy/search decision |
| `done` | Server → Browser | Booking complete (or failed) |
| `error` | Server → Browser | Something went wrong |

---

## Project Structure

```
stateful-flight-booking-agent/
│
├── main.py               # Entry point — model config, server/CLI dispatch
├── agents.py             # All pydantic-ai agent definitions + initialization
├── stateful_agent.py     # pydantic-graph nodes + booking_graph + CLI entry
├── states.py             # BookingState, TripIntent, FlightDetails, Deps, etc.
├── prompts.py            # System prompts for all agents
├── data.py               # Mock flight data + usage limits
├── api.py                # FastAPI — SSE endpoint + respond endpoint
│
├── static/
│   ├── index.html        # HTML shell
│   ├── style.css         # Premium dark glassmorphism design
│   └── app.js            # SSE client, event renderers, UI logic
│
├── .env                  # API keys (GROQ_API_KEY, SERPAPI_KEY)
└── pics/mermaid_diag.jpeg# Graph visualization
```


---

## Setup & Run

### Prerequisites

- Python 3.11+
- A Groq API key (or OpenAI/Anthropic — change models in `main.py`)

### Install

```bash
git clone <repo-url>
cd stateful-flight-booking-agent

pip install fastapi uvicorn pydantic pydantic-ai pydantic-graph python-dotenv logfire
```

### Configure

Create a `.env` file:

```env
GROQ_API_KEY=gsk_your_groq_key_here

# Optional — enables live flight search via Google Flights
SERPAPI_KEY=your_serpapi_key_here
```

### Run — Web UI

```bash
python main.py
```

Open `http://localhost:8080` in your browser.

### Run — CLI

```bash
python main.py --cli
```

Interactive terminal session with the same graph.

### Run — with Logfire observability

```bash
python main.py --logfire
```

Sends traces to [Logfire](https://logfire.pydantic.dev/) for debugging agent calls.

---

## Configuration

All model configuration lives in `main.py`:

```python
config = AgentConfig(
    # Reasoning agents (large — return plain text)
    search_model='groq:openai/gpt-oss-120b',
    extraction_model='groq:openai/gpt-oss-120b',
    seat_model='groq:openai/gpt-oss-120b',
    intent_analysis_model='groq:openai/gpt-oss-120b',

    # Shared parse agent (small — Pydantic formatter)
    parse_model='groq:openai/gpt-oss-20b',
)
```

---

## How It Works End-to-End

Here's what happens when a user types **"BLR to GIG May 17 business class window seat"**:

1. **`ParseIntent`** — The intent analysis agent (LLM) reasons over the text, calls `get_current_date()` to resolve any relative dates, and produces a plain-text analysis. The intent parse agent converts it to a `TripIntent(origin='BLR', destination='GIG', departure_date='2026-05-17', class_preference='business', seat_preference_hint='window')`.

2. **`ConfirmSearchParams`** — The UI shows a card with the parsed parameters. User clicks **Confirm**.

3. **`SearchFlight`** — The search analysis agent calls `extract_flights()`, which in turn:
   - Calls `fetch_real_flights()` → hits SerpAPI Google Flights (or falls back to mock data)
   - The extraction analysis agent summarizes the raw flight data
   - The extraction parse agent converts it to `list[FlightDetails]`
   - Results are cached in `Deps.flight_cache`
   - The search agent reasons over the list, picks the best match
   - The search parse agent converts it to `FlightDetails` or `NoFlightFound`
   - If validation fails (wrong origin/date), the error is fed back and the agent retries (up to 4 times)

4. **`ConfirmFlight`** — The UI shows the flight card with price and route. User clicks **Book This**.

5. **`SelectSeat`** → **`EvaluateSeat`** — The seat analysis agent maps "window" + the hint from step 1 to `SeatPreference(row=1, seat='F')`. If parsing fails, loops back to `SelectSeat`.

6. **`PurchaseTicket`** — Emits a `done` event: *"Purchased BLR-GIG505 — seat 1F"*. In production, this would call the airline's booking API.

