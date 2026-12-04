#!/usr/bin/env bash
# Starts the app on :8787. Loads keys from env files if present (values never printed).
cd "$(dirname "$0")"
set -a
for f in /workspace/voice-calling/.secrets/elevenlabs.env /workspace/voice-calling/.secrets/el_agent.env ./.env; do [ -f "$f" ] && . "$f"; done
set +a
# The box Anthropic key is currently invalid (401); keep it off unless a working key is placed in ./.env
[ -n "$USE_LLM" ] || unset ANTHROPIC_API_KEY
exec venv/bin/uvicorn app:app --host 0.0.0.0 --port 8787
