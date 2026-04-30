"""
Graph nodes and booking_graph definition.

Full flow:
  ParseIntent ↔ NeedClarification     — clarification loop until intent is complete
      ↓
  ConfirmSearchParams                  — user confirms (or corrects) parsed params
      ↓ confirmed          ↓ correction → ParseIntent (history preserved)
  SearchFlight                         — runs search agent, two-agent extraction
      ↓                    → End("No flight found")
  ConfirmFlight ←──────────────────────┐
      ↓ buy                            │ search again
  SelectSeat ↔ EvaluateSeat            │  — two-agent seat pipeline
      ↓                                │
  PurchaseTicket ──────────────────────┘  (round-trip: would add a second cycle here)
      ↓
  End("Purchased ...")
"""
from dataclasses import dataclass

import logfire
from pydantic_ai import RunUsage
from pydantic_graph import BaseNode, End, Graph, GraphRunContext

from agents import (
    intent_analysis_agent,
    intent_parse_agent,
    search_analysis_agent,
    search_parse_agent,
    seat_analysis_agent,
    seat_parse_agent,
)
from data import FLIGHTS_WEB_PAGE, USAGE_LIMITS
from states import (
    BookingState,
    Deps,
    FlightDetails,
    NoFlightFound,
    SeatPreference,
    TripIntent,
)


# ── SSE bridge helpers ─────────────────────────────────────────────────────────

async def _emit_event(state: BookingState, event: dict) -> None:
    """Push an event to the SSE stream (no-op in CLI mode)."""
    if state.event_queue is not None:
        await state.event_queue.put(event)


async def _emit_and_wait(state: BookingState, event: dict) -> str:
    """Push an event to the SSE stream and wait for the user's response.

    In CLI mode (event_queue is None), falls back to reading pending_input
    which was set by the CLI caller before resuming the graph.
    """
    if state.event_queue is not None:
        await state.event_queue.put(event)
        state.input_ready.clear()
        await state.input_ready.wait()
    answer = state.pending_input or ''
    state.pending_input = None
    return answer


# ── Intent nodes ───────────────────────────────────────────────────────────────

@dataclass
class ParseIntent(BaseNode[BookingState]):
    """
    Entry node. Two-agent intent pipeline:
      1. intent_analysis_agent (large, str)     — reasons over free-form text
      2. intent_parse_agent   (small, TripIntent) — formats to exact schema

    Loops via NeedClarification until origin, destination, and date are present.
    """
    user_text: str

    async def run(self, ctx: GraphRunContext[BookingState]) -> 'ConfirmSearchParams | NeedClarification':
        await _emit_event(ctx.state, {'type': 'loading', 'message': 'Analyzing your request...'})
        analysis = await intent_analysis_agent.run(
            self.user_text,
            message_history=ctx.state.intent_messages or None,
            usage=ctx.state.usage,
            usage_limits=USAGE_LIMITS,
        )
        ctx.state.intent_messages = analysis.all_messages()

        parsed = await intent_parse_agent.run(
            analysis.output,
            usage=ctx.state.usage,
            usage_limits=USAGE_LIMITS,
        )
        intent = parsed.output

        # Merge with previous intent: new values override, None values fall back to previous
        if ctx.state.trip_intent is not None:
            updates = {k: v for k, v in ctx.state.trip_intent.model_dump().items()
                      if getattr(intent, k) is None}
            intent = intent.model_copy(update=updates)

        missing = intent.missing_required_fields()
        if missing:
            return NeedClarification(
                question=f"To search for flights I still need: {', and '.join(missing)}."
            )

        ctx.state.trip_intent = intent
        return ConfirmSearchParams()


@dataclass
class NeedClarification(BaseNode[BookingState]):
    """
    Pause node. Presents the question to the user and loops back into ParseIntent
    with the answer. Intent message history is preserved across turns so the
    analysis agent has full conversation context.
    """
    question: str

    async def run(self, ctx: GraphRunContext[BookingState]) -> ParseIntent:
        answer = await _emit_and_wait(ctx.state, {
            'type': 'asking',
            'node': 'NeedClarification',
            'prompt': self.question,
        })
        return ParseIntent(answer)


@dataclass
class ConfirmSearchParams(BaseNode[BookingState]):
    """
    Pause node. Shows the parsed search parameters to the user for confirmation
    before the (potentially expensive) flight search runs.

    - 'yes' / empty → proceed to SearchFlight
    - anything else → treat as a correction and loop back into ParseIntent,
      keeping intent_messages so the analysis agent understands the context.
    """
    async def run(self, ctx: GraphRunContext[BookingState]) -> 'SearchFlight | ParseIntent':
        assert ctx.state.trip_intent is not None
        i = ctx.state.trip_intent
        answer = await _emit_and_wait(ctx.state, {
            'type': 'confirm_params',
            'params': {
                'origin': i.origin,
                'destination': i.destination,
                'date': i.departure_date,
                'class': i.class_preference,
                'budget_max': i.budget_max,
                'seat_hint': i.seat_preference_hint,
            },
        })
        answer = answer.strip().lower()

        if answer in ('yes', 'y', ''):
            import datetime
            i = ctx.state.trip_intent
            ctx.state.deps = Deps(
                web_page_text=FLIGHTS_WEB_PAGE,
                req_origin=i.origin,                                        # type: ignore[arg-type]
                req_destination=i.destination,                              # type: ignore[arg-type]
                req_date=datetime.date.fromisoformat(i.departure_date),     # type: ignore[arg-type]
                flexibility_days=i.flexibility_days,
            )
            return SearchFlight()

        # User is correcting — clear the stale parsed intent but preserve
        # intent_messages so the analysis agent knows the full history.
        ctx.state.trip_intent = None
        ctx.state.deps = None
        return ParseIntent(answer)


# ── Search nodes ───────────────────────────────────────────────────────────────

_SEARCH_MAX_RETRIES = 4


@dataclass
class SearchFlight(BaseNode[BookingState]):
    """
    Two-agent search pipeline with explicit validation + retry loop:

      1. search_analysis_agent (large, str)
           — calls the extract_flights tool, reasons about the results,
             returns a plain-text description of the best match.
      2. search_parse_agent (small, FlightDetails | NoFlightFound)
           — converts the description to the exact Pydantic schema.
      3. _validate_flight checks origin / destination / date constraints.
           — on failure, the error is fed back to the analysis agent as a
             new conversation turn so it can course-correct.

    The retry loop is explicit here rather than hidden in an @output_validator
    decorator, making it easy to trace and debug.
    """
    @staticmethod
    def _build_search_prompt(ctx: GraphRunContext[BookingState]) -> str:
        deps = ctx.state.deps
        intent = ctx.state.trip_intent
        constraints = []
        if intent:
            if intent.class_preference:
                constraints.append(f'cabin class: {intent.class_preference}')
            if intent.flexibility_days:
                constraints.append(f'date flexibility: ±{intent.flexibility_days} days')
            if intent.direct_only:
                constraints.append('direct flights only')
            if intent.budget_max:
                constraints.append(f'max budget: ${intent.budget_max}')
            if intent.airline_preference:
                constraints.append(f'preferred airline: {intent.airline_preference}')
        prompt = f'Find me a flight from {deps.req_origin} to {deps.req_destination} on {deps.req_date}.'
        if constraints:
            prompt += '\nPreferences: ' + '; '.join(constraints) + '.'
        return prompt

    async def run(self, ctx: GraphRunContext[BookingState]) -> 'ConfirmFlight | End[str]':
        await _emit_event(ctx.state, {'type': 'loading', 'message': 'Searching for flights...'})
        assert ctx.state.deps is not None
        deps = ctx.state.deps

        message_history = (
            ctx.state.search_retry_messages if ctx.state.searching_again else None
        )
        user_message = self._build_search_prompt(ctx)

        for _ in range(_SEARCH_MAX_RETRIES):
            # Step 1: analysis agent reasons and calls extract_flights
            analysis = await search_analysis_agent.run(
                user_message,
                message_history=message_history,
                deps=deps,
                usage=ctx.state.usage,
                usage_limits=USAGE_LIMITS,
            )
            message_history = analysis.all_messages()

            # Step 2: parse agent formats the description
            parsed = await search_parse_agent.run(
                analysis.output,
                usage=ctx.state.usage,
                usage_limits=USAGE_LIMITS,
            )
            parsed_output=parsed.output

            if isinstance(parsed_output, NoFlightFound):
                reason = parsed_output.reason or 'No suitable flight was found for your request.'
                await _emit_event(ctx.state, {'type': 'done', 'result': reason})
                return End(reason)
            assert isinstance(parsed_output, FlightDetails), 'Invalid scenario, must be instance of FlightDetails datamodel'

            errors = parsed_output.constraint_errors(deps)
            if not errors:
                ctx.state.selected_flight = parsed_output
                ctx.state.search_messages = message_history
                ctx.state.search_retry_messages = analysis.all_messages()
                return ConfirmFlight()

            # Feed the validation error back as the next conversation turn
            user_message = (
                f"That flight doesn't satisfy the constraints: {'; '.join(errors)}. "
                f"Please find a different flight."
            )

        msg = 'Could not find a matching flight after several attempts. Try adjusting your dates, route, or budget.'
        await _emit_event(ctx.state, {'type': 'done', 'result': msg})
        return End(msg)


@dataclass
class ConfirmFlight(BaseNode[BookingState]):
    """
    Pause node. User chooses to buy the presented flight or keep searching.
    pending_input: 'buy' → SelectSeat | anything else → SearchFlight
    """
    async def run(self, ctx: GraphRunContext[BookingState]) -> 'SearchFlight | SelectSeat':
        assert ctx.state.selected_flight is not None
        f = ctx.state.selected_flight
        answer = await _emit_and_wait(ctx.state, {
            'type': 'confirm_flight',
            'flight': {
                'number': f.flight_number,
                'price': f.price,
                'origin': f.origin,
                'destination': f.destination,
                'date': f.departure_date,
            },
        })
        if answer == 'buy':
            ctx.state.searching_again = False
            return SelectSeat()
        ctx.state.searching_again = True
        return SearchFlight()


# ── Seat nodes ─────────────────────────────────────────────────────────────────

@dataclass
class SelectSeat(BaseNode[BookingState]):
    """
    Pause node. Receives the user's raw seat input and passes it to EvaluateSeat.
    The seat preference hint from TripIntent is surfaced in EvaluateSeat so the
    user doesn't need to repeat it.
    """
    async def run(self, ctx: GraphRunContext[BookingState]) -> 'EvaluateSeat':
        answer = await _emit_and_wait(ctx.state, {
            'type': 'asking',
            'node': 'SelectSeat',
            'prompt': 'What seat would you like? (e.g., 14A)',
            'error': ctx.state.last_error,
        })
        return EvaluateSeat(answer)


@dataclass
class EvaluateSeat(BaseNode[BookingState]):
    """
    Two-agent seat pipeline:
      1. seat_analysis_agent (large, str)              — understands the request
      2. seat_parse_agent   (small, SeatPreference)    — formats to exact schema

    The analysis agent carries message history for multi-turn clarification;
    the parse agent is stateless. If parsing fails, loops back to SelectSeat.
    """
    user_input: str

    async def run(self, ctx: GraphRunContext[BookingState]) -> 'PurchaseTicket | SelectSeat':
        await _emit_event(ctx.state, {'type': 'loading', 'message': 'Evaluating seat preference...'})
        # Surface the seat hint from intent so the analysis agent has full context.
        context = self.user_input
        hint = ctx.state.trip_intent and ctx.state.trip_intent.seat_preference_hint
        if hint:
            context = f"User's earlier stated preference: {hint}. User's input: {self.user_input}"

        analysis = await seat_analysis_agent.run(
            context,
            message_history=ctx.state.seat_analysis_messages or None,
            usage=ctx.state.usage,
            usage_limits=USAGE_LIMITS,
        )
        ctx.state.seat_analysis_messages = analysis.all_messages()

        parsed = await seat_parse_agent.run(
            analysis.output,
            usage=ctx.state.usage,
            usage_limits=USAGE_LIMITS,
        )

        if isinstance(parsed.output, SeatPreference):
            ctx.state.last_error = None
            return PurchaseTicket(parsed.output)

        ctx.state.last_error = 'Could not understand seat preference. Please try again.'
        return SelectSeat()


# ── Purchase node ──────────────────────────────────────────────────────────────

@dataclass
class PurchaseTicket(BaseNode[BookingState, None, str]):
    """
    Terminal action node. In production this would call the airline API.
    For round-trip bookings a second SearchFlight cycle would start here.
    """
    seat: SeatPreference

    async def run(self, ctx: GraphRunContext[BookingState]) -> End[str]:
        assert ctx.state.selected_flight is not None
        flight = ctx.state.selected_flight
        await _emit_event(ctx.state, {'type': 'loading', 'message': 'Processing your booking...'})
        print(f'Purchasing {flight!r} seat={self.seat!r}')
        result = f'Purchased {flight.flight_number} — seat {self.seat.row}{self.seat.seat}'
        await _emit_event(ctx.state, {'type': 'done', 'result': result})
        return End(result)


# ── Graph ──────────────────────────────────────────────────────────────────────

booking_graph = Graph(
    nodes=(
        ParseIntent,
        NeedClarification,
        ConfirmSearchParams,
        SearchFlight,
        ConfirmFlight,
        SelectSeat,
        EvaluateSeat,
        PurchaseTicket,
    ),
    state_type=BookingState,
)


# ── CLI entry point ────────────────────────────────────────────────────────────

async def main():
    from rich.prompt import Prompt

    user_text = Prompt.ask('Where do you want to fly?')
    state = BookingState()

    async with booking_graph.iter(ParseIntent(user_text), state=state) as run:
        while True:
            node = await run.next()
            if isinstance(node, End):
                print('Done:', node.data)
                break
            elif isinstance(node, NeedClarification):
                answer = Prompt.ask(node.question)
                state.pending_input = answer
            elif isinstance(node, ConfirmSearchParams):
                assert state.trip_intent is not None
                i = state.trip_intent
                print(
                    f'\nSearch parameters:\n'
                    f'  Route : {i.origin} → {i.destination}\n'
                    f'  Date  : {i.departure_date}\n'
                    f'  Class : {i.class_preference}'
                    + (f'\n  Budget: up to ${i.budget_max}' if i.budget_max else '')
                    + (f'\n  Seat  : {i.seat_preference_hint}' if i.seat_preference_hint else '')
                )
                answer = Prompt.ask('Confirm? (yes/correct it)', default='yes')
                state.pending_input = answer
            elif isinstance(node, ConfirmFlight):
                assert state.selected_flight is not None
                print(f'\nFlight found: {state.selected_flight}')
                answer = Prompt.ask(
                    'Buy this flight or keep searching? (buy/*search)',
                    choices=['buy', 'search', ''],
                    show_choices=False,
                )
                state.pending_input = answer
            elif isinstance(node, SelectSeat):
                if state.last_error:
                    print(state.last_error)
                answer = Prompt.ask('What seat would you like?')
                state.pending_input = answer


if __name__=="__main__":
    booking_graph.mermaid_save(
        'mermaid_diag.jpeg',
        start_node=ParseIntent,
        background_color="white", 
        theme="forest"
    )