# Rental Claim Auditor (Agents of Risk, Dec 3 2026)

Payment-accuracy / claims-leakage agent for **carriers**. Before payment it checks a rental-car
damage + loss-of-use claim for: length of rental vs documented repair cycle time, pre-existing
damage (noted at pickup, billed on the estimate), and padded estimate lines (above benchmark,
duplicate, unrelated to the reported damage). Output: 0-100 risk score + SIU-ready evidence packet
with a citation per flag. **Never auto-deny** - always "Refer to human adjuster review." Grounded with a trace.
Claims are four anonymized real Rothschild Rentals claims: real estimate lines, labor hours, rental days and loss-of-use math, with names, VINs, plates, claim numbers and carriers replaced. The synthetic originals are in data_synthetic_backup/.

## Phone demo (works now, no server needed)
Cursor Page: https://cursor.com/canvas/store-4cf38d0b-955c-4bb4-b875-c4a8621f1c2c/1994e295-70ce-4575-bf2c-b615c7c84297
(cached results for all 4 claims, flags, sources, PRISM trace steps, ElevenLabs audio links in Mordy's Google Drive.)

## Full app (FastAPI) on the box
```
cd /workspace/claim-auditor && nohup ./run.sh > server.log 2>&1 &     # http://localhost:8787
venv/bin/python auditor.py                                             # re-precompute cache/ + audio
```
Public URL: cloudflared quick tunnel **does not work from this box** (outbound port 7844 / QUIC+HTTP2 to
the Cloudflare edge is blocked; tunnel registers a URL but returns 530). On a laptop at the venue:
`cloudflared tunnel --url http://localhost:8787` works normally.

## Live vs fallback (as of 5:20 PM ET)
| Part | Status |
|---|---|
| ElevenLabs TTS | **LIVE** (Mordy's key, voice from el_agent.env); mp3s in static/audio/ |
| LLM extraction | **FALLBACK** - box Anthropic key returns 401. Uses structured fixtures. Set `ANTHROPIC_API_KEY` (+ `USE_LLM=1`) or `OPENAI_API_KEY` in `.env` to go live |
| Tavily benchmarks | **FALLBACK** - no key on box. Cached real benchmark URLs (RepairSnap, CarParts, NABR/Autobody News, PurCo, MWL, Auto Rental News). Set `TAVILY_API_KEY` to go live |
| PRISM traces | **FORMAT ONLY** - PRISM-shaped JSON (POST /api/traces + /api/spans/ingest) in prism_traces/ and on the page. Set `PRISM_KEY` + `PRISM_PROJECT_ID` to send |
| Rules + scoring | LIVE (deterministic) |

## Plug in keys at the venue (one line, then restart run.sh)
```
printf 'PRISM_KEY=pt-sk-...\nPRISM_PROJECT_ID=<uuid>\nTAVILY_API_KEY=tvly-...\n' > /workspace/claim-auditor/.env
```
PRISM auth header is `X-PRISMtrace-Key` (docs: https://blockconvey.com/docs). Then press "Live run" in the UI.

## Files
- `data/claims.json` anonymized real packets (DEMO-001 headlamps over benchmark, 002 rental days vs repair hours, 003 rental billed after a total loss, 004 clean)
- `auditor.py` pipeline (extract -> 3 rules -> benchmark search -> score/decision -> TTS -> PRISM)
- `app.py`, `static/index.html` mobile UI (cached Audit + Live run buttons)
- `cache/*.json` precomputed results, `prism_traces/*.prism.json`, `PITCH.md`
