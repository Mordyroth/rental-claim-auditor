import json, os
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import auditor

ROOT = Path(__file__).parent
app = FastAPI(title="Rental Damage Claim Auditor")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

@app.get("/api/claims")
def claims():
    return [{"claim_id": c["claim_id"], "title": c["title"], "vehicle": c["vehicle"], "raw_packet": c["raw_packet"]} for c in auditor.CLAIMS.values()]

@app.get("/api/audit/{cid}")
def audit(cid: str, live: int = 0):
    if cid not in auditor.CLAIMS: raise HTTPException(404)
    cache = ROOT / "cache" / f"{cid}.json"
    if live:
        try:
            return auditor.audit(cid, mode="live")
        except Exception as e:
            r = json.loads(cache.read_text()); r["run_mode"] = f"cached (live run failed: {str(e)[:80]})"; return r
    return json.loads(cache.read_text())

@app.get("/healthz")
def healthz(): return {"ok": True}

@app.get("/", response_class=HTMLResponse)
def index(): return (ROOT / "static" / "index.html").read_text()
