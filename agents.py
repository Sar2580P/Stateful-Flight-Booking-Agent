"""
Agent definitions and initialization.

Call initialize(config) once at startup before the first graph run.
All agents are module-level globals set to None until then; graph nodes
reference them at call time via Python late-binding.

Every domain follows the same two-agent pattern:
  <domain>_analysis_agent  — large model, output_type=str, reasons freely
  <domain>_parse_agent     — small shared model, converts str → Pydantic schema
"""
import datetime
import logfire
from dataclasses import dataclass

from pydantic_ai import Agent, RunContext

from states import Deps, Failed, FlightDetails, NoFlightFound, SeatPreference, TripIntent
from prompts import (
    EXTRACTION_ANALYSIS_PROMPT,
    EXTRACTION_PARSE_PROMPT,
    INTENT_ANALYSIS_PROMPT,
    INTENT_PARSE_PROMPT,
    SEARCH_ANALYSIS_PROMPT,
    SEARCH_PARSE_PROMPT,
    SEAT_ANALYSIS_PROMPT,
    SEAT_PARSE_PROMPT,
)


# ── Agent configuration ────────────────────────────────────────────────────────

@dataclass
class AgentConfig:
    """
    Two categories of models — configure both in main.py.

    REASONING models (large / powerful):
      Each agent does a specific cognitive task and returns plain text.
      No output-format constraints — the model can think freely.

    PARSE model (small / fast):
      One shared model used by ALL reasoning agents to convert their plain-text
      output into the exact Pydantic schema. Separating reasoning from formatting
      prevents structured-output failures on complex prompts.

    Format: '<provider>:<model-name>'
    Full list: https://ai.pydantic.dev/models/
    """
    # Reasoning agents
    search_model: str = 'openai:gpt-4o'
    extraction_model: str = 'openai:gpt-4o'
    seat_model: str = 'openai:gpt-4o'
    intent_analysis_model: str = 'openai:gpt-4o'

    # Shared parse agent — handles ALL Pydantic output conversions
    parse_model: str = 'openai:gpt-4o-mini'


# ── Module-level agent handles ─────────────────────────────────────────────────
# Nodes reference these at call time (Python late-binding).
#
# Extraction agents are local to initialize() — they are only called inside
# the extract_flights tool closure, so they don't need to be module globals.

search_analysis_agent: Agent = None
search_parse_agent: Agent = None
seat_analysis_agent: Agent = None
seat_parse_agent: Agent = None
intent_analysis_agent: Agent = None
intent_parse_agent: Agent = None


# ── Initialization ─────────────────────────────────────────────────────────────

def initialize(config: AgentConfig) -> None:
    """Create all agents with the models in config. Must be called once at startup."""
    global search_analysis_agent, search_parse_agent
    global seat_analysis_agent, seat_parse_agent
    global intent_analysis_agent, intent_parse_agent

    # ── Extraction — local to initialize() ────────────────────────────────────
    # Only called inside the extract_flights tool closure.
    _extraction_analysis = Agent(
        config.extraction_model,
        output_type=str,
        system_prompt=EXTRACTION_ANALYSIS_PROMPT,
        retries=4,
    )

    @_extraction_analysis.tool
    async def fetch_real_flights(ctx: RunContext[Deps], **kwargs) -> str:
        """Fetch live flight offers from SerpAPI Google Flights for the requested route.
        Falls back to dummy data if SERPAPI_KEY is not set or if the request times out."""
        import asyncio, json, os
        import requests as _requests

        api_key = os.getenv('SERPAPI_KEY')
        if not api_key:
            logfire.info('SERPAPI_KEY not set, using dummy data')
            return ctx.deps.web_page_text or 'No flight data available.'

        logfire.info('fetch_real_flights called for {o} → {d} on {date}',
                     o=ctx.deps.req_origin, d=ctx.deps.req_destination, date=ctx.deps.req_date)

        def _call() -> str:
            try:
                resp = _requests.get(
                    'https://serpapi.com/search.json',
                    params={
                        'engine':       'google_flights',
                        'departure_id': ctx.deps.req_origin,
                        'arrival_id':   ctx.deps.req_destination,
                        'outbound_date': ctx.deps.req_date.isoformat(),
                        'currency':     'USD',
                        'hl':           'en',
                        'type':         '2',  # one-way
                        'api_key':      api_key,
                    },
                    timeout=10,
                )
                resp.raise_for_status()
                data = resp.json()
                max_flights=3
                offers = data.get('best_flights', [])[:max_flights]
                if len(offers)< max_flights:
                    offers.extend(data.get('other_flights', [])[:max_flights-len(offers)])
                slim = [
                    {
                        'price': offer.get('price'),
                        'flights': [
                            {
                                'airline':       leg.get('airline'),
                                'flight_number': leg.get('flight_number'),
                                'departure':     leg.get('departure_airport', {}).get('time'),
                                'arrival':       leg.get('arrival_airport', {}).get('time'),
                                'origin':        leg.get('departure_airport', {}).get('id'),
                                'destination':   leg.get('arrival_airport', {}).get('id'),
                            }
                            for leg in offer.get('flights', [])
                        ],
                    }
                    for offer in offers
                ]
                return json.dumps(slim, indent=2) if slim else 'No flights found for this route and date.'
            except Exception as e:
                logfire.warning('SerpAPI failed: {error}', error=str(e))
                return ctx.deps.web_page_text or 'No flight data available.'

        return await asyncio.to_thread(_call)

    _extraction_parse = Agent(
        config.parse_model,
        output_type=list[FlightDetails],
        system_prompt=EXTRACTION_PARSE_PROMPT,
        retries=4,
    )

    # ── Search ─────────────────────────────────────────────────────────────────
    # Analysis agent: calls the extraction tool, reasons about results,
    # returns a plain-text description of the best match or "NO SUITABLE FLIGHT FOUND".
    # Parse agent: converts that description to FlightDetails | NoFlightFound.
    # Validation + retry logic lives explicitly in the SearchFlight node.
    _search_analysis = Agent(
        config.search_model,
        output_type=str,
        system_prompt=SEARCH_ANALYSIS_PROMPT,
        retries=4,
    )

    _MAX_SUB_AGENTS = 6  # global cap on total delegate_subtask calls per search run

    @_search_analysis.tool
    async def extract_flights(ctx: RunContext[Deps]) -> list[FlightDetails]:
        """Two-agent extraction: analysis → plain text, parse → FlightDetails list.
        Results are cached so sub-agents skip re-extraction."""
        if ctx.deps.flight_cache:
            return ctx.deps.flight_cache  # serve from cache for sub-agent calls
        analysis = await _extraction_analysis.run(
            f'Fetch and summarize all available flights from {ctx.deps.req_origin} '
            f'to {ctx.deps.req_destination} on {ctx.deps.req_date}.',
            deps=ctx.deps,
            usage=ctx.usage,
        )
        logfire.info('extraction analysis done, parsing to FlightDetails')
        parsed = await _extraction_parse.run(analysis.output, usage=ctx.usage)
        logfire.info('found {n} flights', n=len(parsed.output))
        ctx.deps.flight_cache = parsed.output
        return parsed.output

    @_search_analysis.tool
    async def delegate_subtask(ctx: RunContext[Deps], task: str) -> str:
        """Recursively spawn a sub-agent for a focused sub-problem (date flexibility,
        budget check, alternative route, etc.). The sub-agent shares the flight cache
        and the same call budget. Returns the sub-agent's plain-text findings.
        Capped at _MAX_SUB_AGENTS total calls across the entire search tree."""
        if ctx.deps.sub_search_count >= _MAX_SUB_AGENTS:
            return 'Sub-agent budget exhausted — reason within available results.'
        ctx.deps.sub_search_count += 1
        result = await _search_analysis.run(
            task,
            deps=ctx.deps,      # share cache + counter across the whole tree
            usage=ctx.usage,    # shared usage accumulates toward USAGE_LIMITS
        )
        return result.output

    _search_parse = Agent(
        config.parse_model,
        output_type=FlightDetails | NoFlightFound,  # type: ignore
        system_prompt=SEARCH_PARSE_PROMPT,
        retries=4,
    )

    # ── Seat ───────────────────────────────────────────────────────────────────
    _seat_analysis = Agent(
        config.seat_model,
        output_type=str,
        system_prompt=SEAT_ANALYSIS_PROMPT,
        retries=4,
    )
    _seat_parse = Agent(
        config.parse_model,
        output_type=SeatPreference | Failed,  # type: ignore
        system_prompt=SEAT_PARSE_PROMPT,
        retries=4,
    )

    # ── Intent ─────────────────────────────────────────────────────────────────
    _intent_analysis = Agent(
        config.intent_analysis_model,
        output_type=str,
        system_prompt=INTENT_ANALYSIS_PROMPT,
        retries=4,
    )

    @_intent_analysis.tool_plain
    def get_current_date() -> str:
        """Returns today's date in YYYY-MM-DD format for resolving relative date references."""
        return datetime.date.today().isoformat()

    _intent_parse = Agent(
        config.parse_model,
        output_type=TripIntent,
        system_prompt=INTENT_PARSE_PROMPT,
        retries=10,
    )

    search_analysis_agent = _search_analysis
    search_parse_agent = _search_parse
    seat_analysis_agent = _seat_analysis
    seat_parse_agent = _seat_parse
    intent_analysis_agent = _intent_analysis
    intent_parse_agent = _intent_parse
