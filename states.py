import asyncio
import datetime
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel
from pydantic_ai import ModelMessage, RunUsage


# ── Flight models ──────────────────────────────────────────────────────────────

class FlightDetails(BaseModel):
    """Details of a single flight option."""
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    flight_number: str
    price: int
    origin: str = Field(description='Three-letter IATA airport code')
    destination: str = Field(description='Three-letter IATA airport code')
    departure_date: str = Field(description='Departure date as YYYY-MM-DD string, e.g. "2025-01-10"')

    def constraint_errors(self, deps: 'Deps') -> list[str]:
        """Returns constraint violations vs. the search request. Empty list = valid."""
        errors = []
        if self.origin != deps.req_origin:
            errors.append(f'origin must be {deps.req_origin}, not {self.origin}')
        if self.destination != deps.req_destination:
            errors.append(f'destination must be {deps.req_destination}, not {self.destination}')
        try:
            flight_date = datetime.date.fromisoformat(self.departure_date)
        except ValueError:
            errors.append(f'departure_date "{self.departure_date}" is not a valid YYYY-MM-DD date')
            return errors
        if deps.flexibility_days:
            low = deps.req_date - datetime.timedelta(days=deps.flexibility_days)
            high = deps.req_date + datetime.timedelta(days=deps.flexibility_days)
            if not (low <= flight_date <= high):
                errors.append(f'date {flight_date} is outside the allowed window [{low} … {high}]')
        else:
            if flight_date != deps.req_date:
                errors.append(f'date must be {deps.req_date}, not {flight_date}')
        return errors


class NoFlightFound(BaseModel):
    """Returned by the search agent when no valid flight matches the request."""
    reason: str | None = Field(default=None, description='Brief explanation of what was available and why it did not match')


@dataclass
class Deps:
    """Runtime dependencies injected into the search agent via RunContext."""

    web_page_text: str
    req_origin: str
    req_destination: str
    req_date: datetime.date
    flexibility_days: int = 0
    # Mutable search state — populated by extract_flights, read by search_date_window
    flight_cache: list = field(default_factory=list)
    sub_search_count: int = 0


# ── Seat models ────────────────────────────────────────────────────────────────

class SeatPreference(BaseModel):
    row: int = Field(ge=1, le=30)
    seat: Literal['A', 'B', 'C', 'D', 'E', 'F']


class Failed(BaseModel):
    """Returned when the seat agent cannot determine a valid seat preference."""


# ── Intent model ───────────────────────────────────────────────────────────────

class TripIntent(BaseModel):
    """
    Structured travel request parsed from the user's natural language input.

    Required fields (None = not yet provided, will trigger NeedClarification):
      origin, destination, departure_date, class_preference.
    Optional fields are filled from intent or left at their defaults.
    """
    # ── Required — must be clarified before search runs ────────────────────────
    origin: str | None = Field(default=None, description='Three-letter IATA code, e.g. SFO')
    destination: str | None = Field(default=None, description='Three-letter IATA code, e.g. ANC')
    departure_date: str | None = Field(default=None, description='Departure date as YYYY-MM-DD string, e.g. "2026-05-18"')
    class_preference: Literal['economy', 'business', 'first'] | None = Field(
        default=None,
        description='Cabin class — economy, business, or first',
    )

    # ── Optional — filled from intent or defaulted ─────────────────────────────
    return_date: str | None = Field(default=None, description='Return date as YYYY-MM-DD string, e.g. "2026-05-25"')
    is_round_trip: bool = False
    direct_only: bool = False
    flexibility_days: int = Field(default=0, ge=0, le=7, description='Search ±N days around departure date')
    budget_max: int | None = Field(default=None, description='Maximum price in USD')
    airline_preference: str | None = None

    # Service preferences — forwarded to seat / meal selection steps
    seat_preference_hint: str | None = Field(
        default=None,
        description='e.g. window, aisle, extra legroom, front row',
    )
    meal_requested: bool = False
    special_requests: str | None = None

    def missing_required_fields(self) -> list[str]:
        """Human-readable names of required fields not yet provided by the user."""
        missing = []
        if not (self.origin and len(self.origin) == 3):
            missing.append('departure airport or city')
        if not (self.destination and len(self.destination) == 3):
            missing.append('destination airport or city')
        if not self.departure_date:
            missing.append('travel date')
        if self.class_preference is None:
            missing.append('cabin class (economy, business, or first)')
        return missing


# ── Graph state ────────────────────────────────────────────────────────────────

@dataclass
class BookingState:
    """
    Single source of truth for a booking session.

    Mutable fields are updated in-place by nodes as the graph executes.
    pause nodes read pending_input (set by the caller) and clear it after use.
    """
    # Populated by ParseIntent; None until then
    deps: Deps | None = None
    trip_intent: TripIntent | None = None

    # Conversation histories — kept separate so each agent's context stays clean
    intent_messages: list[ModelMessage] = field(default_factory=list)
    search_messages: list[ModelMessage] = field(default_factory=list)
    search_retry_messages: list[ModelMessage] = field(default_factory=list)
    seat_analysis_messages: list[ModelMessage] = field(default_factory=list)

    usage: RunUsage = field(default_factory=RunUsage)
    selected_flight: FlightDetails | None = None
    searching_again: bool = False

    # Set by the caller before resuming any pause node; cleared by the node itself
    pending_input: str | None = None
    last_error: str | None = None

    # SSE bridge — set by api.py, used by graph nodes to emit events and wait
    # for user input. None when running in CLI mode (nodes fall back to sync).
    event_queue: asyncio.Queue | None = None
    input_ready: asyncio.Event | None = None
