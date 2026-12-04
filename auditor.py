"""Rental Damage Claim Auditor - flags claims for HUMAN review. Never auto-denies."""
import json, math, os, re, time, uuid, hashlib
from pathlib import Path
import httpx

ROOT = Path(__file__).parent
CLAIMS = {c["claim_id"]: c for c in json.loads((ROOT / "data/claims.json").read_text())}
AUDIO_DIR = ROOT / "static/audio"; AUDIO_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR = ROOT / "cache"; CACHE_DIR.mkdir(exist_ok=True)

# ---- Benchmarks (fallback when no Tavily key). All URLs are real public pages. ----
SRC = {
  "nabr": {"title": "Autobody News - NABR Labor Rate Index (Body $86/hr, June 2026 national posted avg)",
           "url": "https://www.autobodynews.com/news/labor-rate-index-national-data-shows-mechanical-labor-rates-rising-faster-than-body-refinish", "as_of": 'June 2026 (published July 2026)', "kind": 'shop-posted national average (NABR LaborRateHero), not insurer-negotiated', "short": 'NABR LaborRateHero, June 2026'},
  "repairsnap_camry": {"title": "RepairSnap - Toyota Camry repair cost guide (OEM bumper cover $300-$600, headlight $350-$700)",
           "url": "https://repairsnap.ai/repair-costs/toyota-camry/", "as_of": 'undated page; verified live 2026-12-03', "kind": 'aggregator of 15 web sources (Camry 2018-2025 guide), ranges not quotes', "short": 'RepairSnap Camry guide, undated, checked 12/3/2026'},
  "carparts_camry": {"title": "CarParts.com - Camry collision parts (bumper cover $100-$250, headlights $100-$250 aftermarket)",
           "url": "https://www.carparts.com/blog/get-back-on-the-road-in-no-time-with-toyota-camry-collision-parts/", "as_of": 'page updated 2024-11-28', "kind": 'AFTERMARKET parts floor, not an OEM price; 2 years old', "short": 'CarParts.com, updated 11/2024'},
  "cre_camry": {"title": "Car Repair Estimator - Camry body & collision prices (ADAS recalibration $150-$400)",
           "url": "https://car-repair-estimator.com/cars/toyota-camry", "as_of": 'undated page; verified live 2026-12-03', "kind": 'ballpark US ranges, "not a quote"', "short": 'Car Repair Estimator, undated'},
  "purco": {"title": "PurCo - Loss of use formula (4 labor hours = 1 day; +2 weekend days per 5; +3 admin days)",
           "url": "https://www.purco.com/resources/lost-of-use", "as_of": 'undated legal explainer', "kind": 'loss-of-use formula (4 labor hrs = 1 day, +2 weekend days per 5, +3 admin days)', "short": 'PurCo formula'},
  "mwl": {"title": "Matthiesen, Wickert & Lehrer - Loss of Use in All 50 States (formula & example)",
           "url": "https://www.mwl-law.com/wp-content/uploads/2019/01/LOSS-OF-USE-CHART.pdf", "as_of": 'last updated 2022-01-13', "kind": 'law-firm 50-state loss-of-use chart, same formula', "short": 'MWL loss-of-use chart, updated 1/13/22'},
  "arn": {"title": "Auto Rental News - Collecting loss-of-use (4 labor hours : 1 day ratio)",
           "url": "https://www.autorentalnews.com/articles/collecting-loss-of-use-without-compromising-customer-service", "as_of": 'published 2003-05-01', "kind": 'trade-press article, 4 labor hrs : 1 day ratio; 23 years old', "short": 'Auto Rental News, 2003'},
}
# high end of a fair OEM range, per part type
PART_BENCH = {
  "bumper_cover": {"high": 600, "range": "$300-$600 OEM", "src": ["repairsnap_camry", "carparts_camry"]},
  "headlight":    {"high": 700, "range": "$350-$700 OEM", "src": ["repairsnap_camry", "carparts_camry"]},
  "adas_cal":     {"high": 600, "range": "$150-$600", "src": ["cre_camry", "repairsnap_camry"]},
  "fender":       {"high": 450, "range": "$150-$450", "src": ["repairsnap_camry"]},
  "pdr":          {"high": 350, "range": "$100-$350", "src": ["cre_camry"]},
}
LABOR_BENCH = 86.0  # national posted body rate, NABR June 2026
RULES_VERSION = os.environ.get("RULES_VERSION", "2")
# v2 fix: a published price range is applied only to the vehicle class it was published for.
BENCH_SCOPE = "Toyota Camry guide ranges - applied to mainstream makes only"
PREMIUM_MAKES = ("alfa romeo","land rover","mercedes-benz","mercedes","acura","audi","bmw","cadillac","genesis","infiniti","jaguar","lexus","lincoln","lucid","maserati","polestar","porsche","rivian","tesla","volvo")
def out_of_scope_make(vehicle):
    v = re.sub(r"^\s*\d{4}\s+", "", (vehicle or "").lower())
    for mk in PREMIUM_MAKES:
        if v.startswith(mk): return mk
    return None

PRISM_URL = os.environ.get("PRISM_BASE", "https://api.prism.blockconvey.com")

def _now_ms(): return int(time.time() * 1000)

class Tracer:
    def __init__(self, claim_id, mode):
        self.trace_id = f"audit-{claim_id}-{uuid.uuid4().hex[:8]}"
        self.claim_id, self.mode, self.spans, self.t0 = claim_id, mode, [], _now_ms()
    def span(self, name, span_type, inp, out, t_start, status="ok", model=None, extra=None):
        s = {"span_id": uuid.uuid4().hex[:16], "name": name, "span_type": span_type,
             "start_time": t_start, "end_time": _now_ms(), "duration_ms": _now_ms() - t_start,
             "input_text": inp if isinstance(inp, str) else json.dumps(inp)[:4000],
             "output_text": out if isinstance(out, str) else json.dumps(out)[:4000], "status": status}
        if model: s["model"] = model
        if extra: s["metadata"] = extra
        self.spans.append(s); return s

# ---------- 1. Extraction ----------
EXTRACT_PROMPT = ("Extract this rental-car damage claim packet into JSON with keys: vehicle, pickup_inspection[{area,note}], "
  "return_inspection[{area,note}], estimate{labor_rate, line_items[{desc,area,part_key,part_price,labor_hours}]}, "
  "loss_of_use{days_claimed,daily_rate}. part_key one of bumper_cover, headlight, adas_cal, fender, pdr, refinish, materials, repair, polish, wiper_motor, other. Return only JSON.\n\n")

def llm_extract(raw):
    if os.environ.get("ANTHROPIC_API_KEY"):
        model = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")
        r = httpx.post("https://api.anthropic.com/v1/messages", timeout=40, headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model, "max_tokens": 2000, "temperature": 0, "messages": [{"role": "user", "content": EXTRACT_PROMPT + raw}]})
        r.raise_for_status(); txt = r.json()["content"][0]["text"]
    elif os.environ.get("OPENAI_API_KEY"):
        model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
        r = httpx.post("https://api.openai.com/v1/chat/completions", timeout=40, headers={
            "Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
            json={"model": model, "temperature": 0, "seed": 7, "response_format": {"type": "json_object"},
                  "messages": [{"role": "user", "content": EXTRACT_PROMPT + raw}]})
        r.raise_for_status(); txt = r.json()["choices"][0]["message"]["content"]
    else:
        raise RuntimeError("no LLM key")
    m = re.search(r"\{.*\}", txt, re.S)
    return json.loads(m.group(0)), model

def extract(claim, tr):
    t = _now_ms()
    try:
        ck = CACHE_DIR / f"extract_{hashlib.sha256(claim['raw_packet'].encode()).hexdigest()[:16]}.json"
        if ck.exists():  # same packet -> same extraction, so same flags/score even in live mode
            c = json.loads(ck.read_text()); data, model = c["data"], c["model"]
            tr.span("llm_extract", "llm", claim["raw_packet"], data, t, model=model + " (pinned: cached by packet hash)")
            return data, "live LLM (pinned by packet hash)"
        data, model = llm_extract(claim["raw_packet"])
        ck.write_text(json.dumps({"data": data, "model": model}))
        tr.span("llm_extract", "llm", claim["raw_packet"], data, t, model=model)
        return data, "live LLM"
    except Exception as e:
        data = {k: claim[k] for k in ("vehicle", "pickup_inspection", "return_inspection", "estimate", "loss_of_use")}
        tr.span("llm_extract", "llm", claim["raw_packet"], data, t, model="fixture-parser (fallback)",
                extra={"fallback_reason": str(e)[:120]})
        return data, "fallback: structured fixture"

# ---------- 3. Benchmarks (Tavily) ----------
def tavily(query):
    r = httpx.post("https://api.tavily.com/search", timeout=20, json={
        "api_key": os.environ["TAVILY_API_KEY"], "query": query, "max_results": 3, "search_depth": "basic"})
    r.raise_for_status()
    return [{"title": x.get("title"), "url": x.get("url"), "snippet": (x.get("content") or "")[:240], "as_of": "live Tavily result, retrieved " + time.strftime("%Y-%m-%d"), "kind": "live web search (unvetted)"} for x in r.json().get("results", [])]

def benchmark_sources(topic, query, fallback_keys, tr, state):
    t = _now_ms()
    if os.environ.get("TAVILY_API_KEY") and not state.get("tavily_failed"):
        try:
            res = tavily(query)
            tr.span(f"tavily_search:{topic}", "tool", query, res, t, extra={"tool": "tavily"})
            state["tavily_mode"] = "live Tavily"
            # always keep the curated benchmark too so the number is traceable
            return res[:2] + [SRC[k] for k in fallback_keys[:1]]
        except Exception as e:
            state["tavily_failed"] = True; state["tavily_err"] = str(e)[:100]
    res = [SRC[k] for k in fallback_keys]
    tr.span(f"benchmark_lookup:{topic}", "tool", query, res, t, extra={"tool": "cached benchmark sources (Tavily fallback)"})
    state.setdefault("tavily_mode", "fallback: cached benchmark URLs")
    return res

# ---------- 2. Rules ----------
def norm(a): return re.sub(r"[^a-z ]", "", (a or "").lower()).strip()

def rule_preexisting(d, tr, st):
    t = _now_ms(); flags = []
    pick = {norm(p["area"]): p["note"] for p in d.get("pickup_inspection", [])}
    for li in d["estimate"]["line_items"]:
        a = norm(li["area"])
        if a in pick and a != "general":
            cost = li.get("part_price", 0) + li.get("labor_hours", 0) * d["estimate"]["labor_rate"]
            flags.append({"rule": "pre_existing_damage", "severity": 25, "item": li["desc"], "amount": round(cost, 2),
                "evidence": f'Pickup inspection already noted "{pick[a]}" on the {li["area"]}; estimate bills "{li["desc"]}" (${cost:,.0f}).'})
    tr.span("rule:pre_existing_damage", "rule", {"pickup_areas": list(pick)}, flags or "no match", t)
    for f in flags: f["sources"] = [{"title": "Packet: pickup inspection vs. repair estimate", "url": None}]
    return flags

def rule_padding(d, tr, st):
    t = _now_ms(); flags = []; est = d["estimate"]; seen = {}
    dmg_areas = {norm(x["area"]) for x in d.get("return_inspection", [])}
    for li in est["line_items"]:
        a, pk = norm(li["area"]), li.get("part_key")
        key = (a, pk)
        is_dup = pk not in ("refinish", "materials", "repair", "polish") and key in seen
        if is_dup:
            amt = li.get("part_price", 0) + li.get("labor_hours", 0) * est["labor_rate"]
            flags.append({"rule": "duplicate_line_item", "severity": 20, "item": li["desc"], "amount": round(amt, 2),
                "evidence": f'"{li["desc"]}" duplicates "{seen[key]}" - same part, same area billed twice (${amt:,.0f}).', "bench_key": pk})
        seen.setdefault(key, li["desc"])
        if a != "general" and a not in dmg_areas:
            amt = li.get("part_price", 0) + li.get("labor_hours", 0) * est["labor_rate"]
            flags.append({"rule": "unrelated_item", "severity": 15, "item": li["desc"], "amount": round(amt, 2),
                "evidence": f'"{li["desc"]}" is on the {li["area"]}, but the return inspection only shows damage to: {", ".join(sorted(dmg_areas))}.'})
        b = PART_BENCH.get(pk)
        oos = out_of_scope_make(d.get("vehicle")) if RULES_VERSION != "1" else None
        if b and not is_dup and oos and li.get("part_price", 0) > 1.5 * b["high"]:
            st.setdefault("not_checked", []).append({"item": li["desc"], "part_price": li["part_price"],
                "reason": f'No published price range for this vehicle class ({oos.title()}). The {b["range"]} range is a Toyota Camry guide, so it is not applied. No sourced benchmark, no flag.'})
        elif b and not is_dup and li.get("part_price", 0) > 1.5 * b["high"]:
            flags.append({"rule": "price_above_benchmark", "severity": 15, "item": li["desc"], "amount": li["part_price"] - b["high"],
                "evidence": f'{li["desc"]} priced ${li["part_price"]:,.0f} vs. benchmark {b["range"]} ({li["part_price"]/b["high"]:.1f}x the high end) [{SRC[b["src"][0]]["short"]}].', "bench_key": pk})
    if est["labor_rate"] > 1.35 * LABOR_BENCH:
        hrs = sum(li.get("labor_hours", 0) for li in est["line_items"])
        flags.append({"rule": "labor_rate_above_benchmark", "severity": 10, "item": "Body labor rate",
            "amount": round((est["labor_rate"] - LABOR_BENCH) * hrs, 2),
            "evidence": f'Labor billed at ${est["labor_rate"]}/hr vs. ${LABOR_BENCH:.0f}/hr national posted body rate; {hrs:.1f} hrs = ${(est["labor_rate"]-LABOR_BENCH)*hrs:,.0f} over [{SRC["nabr"]["short"]}].', "bench_key": "labor"})
    tr.span("rule:padding", "rule", {"line_items": len(est["line_items"]), "labor_rate": est["labor_rate"]}, flags or "no match", t)
    if st.get("not_checked"): tr.span("rule:benchmark_scope", "rule", {"vehicle": d.get("vehicle"), "benchmark": BENCH_SCOPE}, st["not_checked"], t)
    veh = d.get("vehicle", "vehicle")
    for f in flags:
        bk = f.get("bench_key")
        if bk == "labor":
            f["sources"] = benchmark_sources("labor_rate", "average auto body shop labor rate per hour 2026", ["nabr"], tr, st)
        elif bk in PART_BENCH:
            f["sources"] = benchmark_sources(bk, f"{veh} {f['item']} replacement part price OEM", PART_BENCH[bk]["src"], tr, st)
        else:
            f["sources"] = [{"title": "Packet: return inspection vs. repair estimate", "url": None}]
    return flags

def rule_loss_of_use(d, tr, st):
    t = _now_ms(); flags = []
    hrs = sum(li.get("labor_hours", 0) for li in d["estimate"]["line_items"])
    repair_days = hrs / 4.0
    allowed = math.ceil(repair_days + 2 * repair_days / 5 + 3)
    lou = d["loss_of_use"]; claimed = lou["days_claimed"]
    calc = {"labor_hours": hrs, "repair_days": round(repair_days, 2), "allowed_days": allowed, "claimed_days": claimed}
    if claimed > allowed * 1.25:
        excess = claimed - allowed
        flags.append({"rule": "loss_of_use_exceeds_repair_time", "severity": min(65, 20 + int(excess * 2)), "item": "Loss of use",
            "amount": excess * lou["daily_rate"],
            "evidence": f'Length of rental vs documented repair cycle time: {claimed} days claimed, but {hrs:g} labor hrs supports ~{allowed} days (hrs/4 + weekends + 3 admin). {excess} excess days x ${lou["daily_rate"]} = ${excess*lou["daily_rate"]:,.0f} [{SRC["purco"]["short"]}; {SRC["mwl"]["short"]}].'})
    tr.span("rule:loss_of_use", "rule", calc, flags or "within formula", t)
    for f in flags:
        f["sources"] = benchmark_sources("loss_of_use", "loss of use formula labor hours divided by 4 repair days rental", ["purco", "mwl", "arn"], tr, st)
    return flags

# ---------- 5. Voice ----------
def tts(text, claim_id):
    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key: return None
    voice = os.environ.get("ELEVENLABS_VOICE_ID") or "JBFqnCBsd6RMkjVDRZzb"
    h = hashlib.md5(text.encode()).hexdigest()[:8]
    out = AUDIO_DIR / f"{claim_id}-{h}.mp3"
    if out.exists(): return f"/static/audio/{out.name}"
    r = httpx.post(f"https://api.elevenlabs.io/v1/text-to-speech/{voice}", timeout=40,
        headers={"xi-api-key": key, "Content-Type": "application/json"},
        json={"text": text, "model_id": "eleven_turbo_v2_5"})
    r.raise_for_status(); out.write_bytes(r.content)
    return f"/static/audio/{out.name}"

# ---------- PRISM ----------
def prism_payload(tr, claim, result):
    return {
      "trace": {"trace_id": tr.trace_id, "project_id": os.environ.get("PRISM_PROJECT_ID", "<PRISM_PROJECT_ID>"),
        "model": result["extract_model"], "agent_id": "rental-claim-auditor", "agent_name": "Rental Damage Claim Auditor",
        "session_id": f"{'before-fix' if RULES_VERSION == '1' else 'after-fix'}-{claim['claim_id']}",
        "input_messages": [{"role": "user", "content": claim["raw_packet"]}],
        "output_message": result["summary"], "latency_ms": _now_ms() - tr.t0,
        "metadata": {"claim_id": claim["claim_id"], "rules_version": "v" + RULES_VERSION, "run": "before fix" if RULES_VERSION == "1" else "after fix", "risk_score": result["risk_score"], "flags": len(result["flags"]),
                     "decision": "REFER_TO_HUMAN" if result["flags"] else "STANDARD_PROCESSING", "mode": tr.mode,
                     "deterministic": True, "input_sha256": result["determinism"]["input_sha256"], "result_sha256": result["determinism"]["result_sha256"]}},
      "spans": {"trace_id": tr.trace_id, "project_id": os.environ.get("PRISM_PROJECT_ID", "<PRISM_PROJECT_ID>"),
        "session_id": f"{'before-fix' if RULES_VERSION == '1' else 'after-fix'}-{claim['claim_id']}",
        "spans": [{k: (time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(v/1000)) + 'Z' if k in ('start_time','end_time') else v)
                   for k, v in s.items() if k != "metadata"} for s in tr.spans]}}

def send_prism(payload):
    key, proj = os.environ.get("PRISM_KEY"), os.environ.get("PRISM_PROJECT_ID")
    if not (key and proj): return "not sent (set PRISM_KEY + PRISM_PROJECT_ID)"
    h = {"X-PRISMtrace-Key": key, "Content-Type": "application/json"}
    try:
        r = httpx.post(f"{PRISM_URL}/api/traces", json=payload["trace"], headers=h, timeout=15)
        r2 = httpx.post(f"{PRISM_URL}/api/spans/ingest", json=payload["spans"], headers=h, timeout=15)
        return f"sent: trace {r.status_code}, spans {r2.status_code}"
    except Exception as e:
        return f"send failed: {str(e)[:80]}"

def _sha(o): return hashlib.sha256(json.dumps(o, sort_keys=True, default=str).encode()).hexdigest()

def provenance_block(result):
    seen, out = set(), []
    for f in result["flags"]:
        for s in f.get("sources", []):
            if s.get("url") and s["url"] not in seen:
                seen.add(s["url"]); out.append({"title": s["title"], "url": s["url"], "as_of": s.get("as_of", "n/a"), "kind": s.get("kind", "n/a")})
    return {"claim_data": "ANONYMIZED REAL FLEET CLAIMS: estimate lines, labor hours, rental days, daily rates and loss-of-use amounts come from real Rothschild Rentals claim files. Names, VINs, plates, claim/policy numbers, addresses and phones were replaced with fakes; carriers shown as Carrier A-D.",
            "benchmarks": ("Hard-coded thresholds in auditor.py (fair OEM range high end x1.5; NABR body rate x1.35; loss-of-use formula x1.25). " +
                           ("Cited pages are real; the Camry price ranges are applied to every vehicle in the demo set (Corolla, Voyager, XC90, Malibu). Not validated against adjuster outcomes." if RULES_VERSION == "1" else
                            "Cited pages are real. The part price ranges come from Toyota Camry guides; rules v2 applies them to mainstream makes only and does not price-check other makes. Checked against the real outcome on four claims; that is a test set, not a measured error rate.")),
            "sources_used": out}

def determinism_block(claim, result):
    """Hash of everything that decides the outcome (no timestamps, ids, or benchmark-source text)."""
    core = {"risk_score": result["risk_score"], "level": result["level"], "amount_in_question": result["amount_in_question"],
            "flags": [[f["rule"], f["item"], f["amount"], f["severity"], f["evidence"]] for f in result["flags"]]}
    if result.get("not_checked"): core["not_checked"] = [[n["item"], n["part_price"], n["reason"]] for n in result["not_checked"]]
    return {"deterministic": True,
            "input_sha256": hashlib.sha256(claim["raw_packet"].encode()).hexdigest()[:16],
            "result_sha256": _sha(core)[:16],
            "note": "Same claim packet in -> same flags and risk score out. Rules and scoring are plain Python: no LLM, no randomness, no clock. "
                    "Trace IDs and timestamps change per run; the result hash does not."}

# ---------- Orchestrate ----------
def audit(claim_id, mode="live", with_audio=True):
    claim = CLAIMS[claim_id]; tr = Tracer(claim_id, mode); st = {}
    d, extract_mode = extract(claim, tr)
    flags = rule_preexisting(d, tr, st) + rule_padding(d, tr, st) + rule_loss_of_use(d, tr, st)
    t = _now_ms()
    score = min(100, sum(f["severity"] for f in flags) + (5 if flags else 0))
    level = "HIGH" if score >= 60 else "MEDIUM" if score >= 25 else "LOW"
    est = d["estimate"]; est_total = sum(li.get("part_price", 0) + li.get("labor_hours", 0) * est["labor_rate"] for li in est["line_items"])
    lou_total = d["loss_of_use"]["days_claimed"] * d["loss_of_use"]["daily_rate"]
    at_issue = min(sum(f.get("amount", 0) for f in flags), est_total + lou_total)
    if flags:
        names = {"pre_existing_damage": "pre-existing damage", "duplicate_line_item": "duplicate line item", "unrelated_item": "unrelated repair item",
                 "price_above_benchmark": "parts priced above benchmark", "labor_rate_above_benchmark": "labor rate above benchmark",
                 "loss_of_use_exceeds_repair_time": "loss-of-use days exceed repair time"}
        top = "; ".join(sorted({names.get(f["rule"], f["rule"]) for f in flags}))
        summary = (f"Claim {claim_id}, {d['vehicle'].split('(')[0].strip()}. Risk score {score} of 100, {level}. "
                   f"{len(flags)} flag{'s' if len(flags)!=1 else ''}: {top}. About ${at_issue:,.0f} of the ${est_total+lou_total:,.0f} claimed is in question. "
                   "Each flag cites its evidence and sources. Nothing was denied. Refer to human adjuster review.")
    else:
        summary = (f"Claim {claim_id}, {d['vehicle'].split('(')[0].strip()}. Risk score {score} of 100, LOW. No flags; amounts are within benchmarks "
                   "and loss-of-use days match repair time. Recommend standard processing, with human adjuster sign-off.")
    nc = st.get("not_checked", [])
    if nc and not flags:
        summary = (f"Claim {claim_id}, {d['vehicle'].split('(')[0].strip()}. Risk score {score} of 100, LOW. No flags. "
                   f"{len(nc)} part line{'s' if len(nc)!=1 else ''} not price-checked: there is no published price range for this vehicle class, so nothing is flagged. "
                   "Recommend standard processing, with human adjuster sign-off.")
    tr.span("decision", "decision", {"flags": len(flags), "score": score},
            {"risk_score": score, "level": level, "action": "REFER_TO_HUMAN_ADJUSTER" if flags else "STANDARD_PROCESSING_HUMAN_SIGNOFF",
             "auto_deny": False}, t)
    audio, audio_mode = None, "fallback: browser speech"
    if with_audio:
        t = _now_ms()
        try:
            audio = tts(summary, claim_id); audio_mode = "live ElevenLabs" if audio else audio_mode
            tr.span("elevenlabs_tts", "tool", summary, audio or "no key", t)
        except Exception as e:
            tr.span("elevenlabs_tts", "tool", summary, str(e)[:120], t, status="error")
    result = {"claim_id": claim_id, "title": claim["title"], "vehicle": d["vehicle"], "risk_score": score, "level": level,
              "flags": flags, "amount_in_question": round(at_issue, 2), "estimate_total": round(est_total, 2),
              "loss_of_use_total": lou_total, "summary": summary, "action": "Refer to human adjuster review." if flags else "Standard processing - human sign-off.",
              "audio_url": audio, "modes": {"extraction": extract_mode, "benchmarks": st.get("tavily_mode", "n/a (no benchmark lookups needed)"),
              "voice": audio_mode}, "extract_model": tr.spans[0].get("model", "n/a"), "run_mode": mode,
              "generated_at": time.strftime("%Y-%m-%d %H:%M:%S %Z")}
    result["not_checked"] = st.get("not_checked", []); result["rules_version"] = "v" + RULES_VERSION
    result["determinism"] = determinism_block(claim, result)
    result["provenance"] = provenance_block(result)
    payload = prism_payload(tr, claim, result)
    result["prism"] = {"status": send_prism(payload), "payload": payload}
    return result

def precompute():
    for cid in CLAIMS:
        r = audit(cid, mode="cached")
        (CACHE_DIR / f"{cid}.json").write_text(json.dumps(r, indent=1))
        print(cid, r["risk_score"], r["level"], len(r["flags"]), r["modes"])

if __name__ == "__main__":
    precompute()
