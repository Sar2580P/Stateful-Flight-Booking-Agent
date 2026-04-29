"""
Entry point for the Flight Booking Agent.

This is the only file you need to edit to change AI models or server settings.
Run modes:
  python main.py              → starts the web API + frontend
  python main.py --cli        → runs the interactive CLI
  python main.py --logfire    → enable Logfire observability (either mode)
"""
import argparse

from dotenv import load_dotenv
load_dotenv()

# ── Logfire ────────────────────────────────────────────────────────────────────
# Parse --logfire before any other import so logfire is configured once,
# before pydantic-ai agents are created inside initialize().
_parser = argparse.ArgumentParser(description='Flight Booking Agent', add_help=False)
_parser.add_argument('--logfire', action='store_true', help='Enable Logfire observability')
_parser.add_argument('--cli', action='store_true', help='Run in CLI mode instead of web server')
_parser.add_argument('-h', '--help', action='help', default=argparse.SUPPRESS)
_args = _parser.parse_args()

import logfire
logfire.configure(send_to_logfire='if-token-present' if _args.logfire else False)
logfire.instrument_pydantic_ai()

from agents import AgentConfig, initialize

# ── Model configuration ────────────────────────────────────────────────────────
#
# Format: '<provider>:<model-name>'
#
# Provider examples:
#   openai      → openai:gpt-4o, openai:gpt-4o-mini, openai:gpt-4.1
#   anthropic   → anthropic:claude-opus-4-7, anthropic:claude-sonnet-4-6
#   google      → google-vertex:gemini-2.0-flash, google-gla:gemini-1.5-pro
#   groq        → groq:llama-3.3-70b-versatile, groq:mixtral-8x7b-32768
#   mistral     → mistral:mistral-large-latest
#
# Full list: https://ai.pydantic.dev/models/
#
config = AgentConfig(
    # ── Reasoning agents (large/powerful — return plain text) ─────────────────

    # Decides which flight best matches the user's request.
    search_model='groq:openai/gpt-oss-120b',

    # Reads raw flight-listing text and describes every flight found.
    extraction_model='groq:openai/gpt-oss-120b',

    # Understands free-form seat preference text ("window near the front").
    seat_model='groq:openai/gpt-oss-120b',

    # Understands the user's full travel request, resolves dates, infers preferences.
    intent_analysis_model='groq:openai/gpt-oss-120b',

    # ── Shared parse agent (small/fast — Pydantic formatter) ──────────────────
    # Used by ALL reasoning agents above to convert their plain-text output
    # into the exact Pydantic schema (TripIntent, FlightDetails, SeatPreference).
    parse_model='groq:openai/gpt-oss-20b',
)

# ── Server settings ────────────────────────────────────────────────────────────
HOST = '0.0.0.0'
PORT = 8080

# ── Bootstrap ─────────────────────────────────────────────────────────────────
initialize(config)


# ── Dispatch ──────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    if _args.cli:
        import asyncio
        from stateful_agent import main as cli_main
        asyncio.run(cli_main())
    else:
        import uvicorn
        from api import app
        print(f'Starting server → http://localhost:{PORT}')
        uvicorn.run(app, host=HOST, port=PORT)
