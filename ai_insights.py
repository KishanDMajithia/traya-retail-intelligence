"""AI-written summary for the Traya weekly performance flash.

analytics.py already calculates the KPIs and the outlet tables. This module
turns those numbers into 3 to 5 short, plain-English bullet points that sit at
the top of the email, using Google Gemini.

Guardrails, so the summary can be trusted:

1. Only summarised numbers are sent to the model (no raw store-day rows).
2. The model is told to use only the numbers it is given.
3. Every number in the model's reply is checked against the numbers that were
   sent. If any number cannot be found, the AI text is rejected.
4. If there is no API key, the call fails, or the check fails, a simple
   rule-based summary is used instead, so the weekly email never breaks.

The API key is read from the GEMINI_API_KEY environment variable and is never
stored in the repository.

Run on its own to preview the summary:

    python ai_insights.py
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

import pandas as pd

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-3.5-flash"  # listed with a free tier on Google's pricing page

SYSTEM_PROMPT = """You are a retail analyst writing the opening summary of a weekly
performance email for sales managers.

Rules:
- Write 3 to 5 bullet points in simple English. Each bullet is under 30 words.
- Start each bullet with "- ".
- Lead with what needs action, then what is going well, then where to grow.
- Use only the numbers and outlet IDs in the data. Copy numbers exactly as given.
  Do not calculate new numbers, round differently, or guess causes.
- Links between promoter engagement and sales are signals, not proof. Say "may" or "likely".
- No greeting, no headings, no sign-off. Plain text only."""


# ---------------------------------------------------------------------------
# 1. Build a small, summarised fact sheet from the analytics result
# ---------------------------------------------------------------------------

def _pct(x):
    return f"{x * 100:.1f}%"


def _pp(cur, prev):
    return f"{(cur - prev) * 100:+.1f} pp"


def _change(cur, prev):
    return "n/a" if not prev else f"{(cur / prev - 1) * 100:+.1f}%"


def _rows(df, limit):
    return [] if df is None or len(df) == 0 else [r for _, r in df.head(limit).iterrows()]


def build_facts(result):
    """Return a small dict of rounded numbers the model is allowed to use."""
    k, p = result["kpis"], result["prev_kpis"]

    facts = {
        "period": result["label"],
        "previous_period": result["prev_label"],
        "network": {
            "conversion": _pct(k["conversion"]),
            "conversion_change": _pp(k["conversion"], p.get("conversion", 0)),
            "relevant_shoppers": f"{k['relevant']:,.0f}",
            "relevant_shoppers_change": _change(k["relevant"], p.get("relevant", 0)),
            "availability": _pct(k["availability"]),
            "availability_change": _pp(k["availability"], p.get("availability", 0)),
            "offtake_per_manday": f"{k['offtake_per_manday']:.1f}",
            "offtake_per_manday_change": _change(k["offtake_per_manday"], p.get("offtake_per_manday", 0)),
        },
        "outlets_needing_action": [
            {
                "outlet": str(r["Outlet ID"]),
                "issue": r["diagnosis"],
                "conversion": _pct(r["conversion"]),
                "peer_conversion": _pct(r["peer_conv"]),
                "conversion_gap": f"{r['conv_gap_pp']:+.1f} pp",
                "interaction_rate": _pct(r["interaction_rate"]),
                "peer_interaction_rate": _pct(r["peer_inter"]),
                "availability": _pct(r["availability"]),
            }
            for r in _rows(result.get("actions"), 5)
        ],
        "strong_outlets": [
            {"outlet": str(r["Outlet ID"]), "conversion": _pct(r["conversion"]),
             "likely_driver": "Mixed" if pd.isna(r.get("signal")) else str(r.get("signal"))}
            for r in _rows(result.get("healthy"), 3)
        ],
        "outlets_to_scale": [
            {"outlet": str(r["Outlet ID"]), "extra_units_possible": f"{r['headroom_units']:.0f}"}
            for r in _rows(result.get("scale"), 3)
        ],
        "stock_risks": [
            {"outlet": str(r["Outlet ID"]), "sku": r["SKU"],
             "availability": _pct(r["availability"]),
             "days_of_cover": f"{r['days_cover']:.1f}",
             "suggested_order_units": f"{r['recommended_order']:.0f}"}
            for r in _rows(result.get("stock"), 3)
        ],
    }
    facts["counts"] = {
        "outlets_needing_action": len(facts["outlets_needing_action"]),
        "outlets_to_scale": len(facts["outlets_to_scale"]),
        "stock_risks": len(facts["stock_risks"]),
    }
    return facts


# ---------------------------------------------------------------------------
# 2. Ask Gemini for the summary
# ---------------------------------------------------------------------------

def _thinking_config(model):
    """Keep thinking low so the reply comes back fast.

    Gemini 3 and newer use thinkingLevel; Gemini 2.5 uses thinkingBudget
    (0 turns thinking off on 2.5 Flash). Set GEMINI_THINKING_LEVEL to an
    empty value to send nothing and use the model's default.
    """
    level = os.getenv("GEMINI_THINKING_LEVEL", "low").strip()
    if not level:
        return None
    if model.startswith("gemini-2.5"):
        return {"thinkingBudget": 0} if "flash" in model else None
    return {"thinkingLevel": level}


def call_gemini(facts, api_key, model=None, timeout=None):
    """Send the fact sheet to Gemini and return the reply text."""
    model = model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
    timeout = timeout or float(os.getenv("GEMINI_TIMEOUT", "90"))
    generation_config = {"temperature": 0.2, "maxOutputTokens": 1024}
    thinking = _thinking_config(model)
    if thinking:
        generation_config["thinkingConfig"] = thinking
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{
            "role": "user",
            "parts": [{"text": "Weekly data (JSON):\n" + json.dumps(facts, indent=2)}],
        }],
        "generationConfig": generation_config,
    }
    request = urllib.request.Request(
        GEMINI_URL.format(model=model),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))

    parts = data["candidates"][0]["content"]["parts"]
    return "\n".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


def describe_http_error(exc, api_key=""):
    """Short, safe description of a Gemini HTTP error: status code and reason.

    Common ones: 400 INVALID_ARGUMENT (bad key or request), 403 PERMISSION_DENIED,
    404 NOT_FOUND (model name), 429 RESOURCE_EXHAUSTED (free-tier limit).
    """
    status, message = "", ""
    try:
        error = json.loads(exc.read().decode("utf-8")).get("error", {})
        status, message = error.get("status", ""), error.get("message", "")
    except Exception:
        pass
    text = f"HTTP {exc.code} {status} {message}".strip()
    if api_key:
        text = text.replace(api_key, "***")
    return text[:200]


def parse_bullets(text):
    """Turn the model's reply into a clean list of bullet strings."""
    bullets = []
    for line in text.splitlines():
        line = line.strip().lstrip("-*•").strip()
        if line:
            bullets.append(line)
    return bullets[:5]


# ---------------------------------------------------------------------------
# 3. Check that every number in the AI text came from the data
# ---------------------------------------------------------------------------

NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text):
    return {float(n.replace(",", "")) for n in NUMBER.findall(text)}


def unsupported_numbers(bullets, facts):
    """Return numbers that appear in the bullets but not in the facts."""
    allowed = _numbers(json.dumps(facts))
    used = _numbers(" ".join(bullets))
    return sorted(used - allowed)


# ---------------------------------------------------------------------------
# 4. Rule-based fallback (no AI needed)
# ---------------------------------------------------------------------------

def rule_based_summary(facts):
    n = facts["network"]
    bullets = [
        f"Conversion was {n['conversion']} ({n['conversion_change']}) and offtake per manday "
        f"was {n['offtake_per_manday']} ({n['offtake_per_manday_change']})."
    ]
    actions = facts["outlets_needing_action"]
    if actions:
        top = actions[0]
        bullets.append(
            f"{len(actions)} outlets need action, led by {top['outlet']} "
            f"({top['issue'].lower()}, conversion {top['conversion']} vs peer {top['peer_conversion']})."
        )
    if facts["stock_risks"]:
        s = facts["stock_risks"][0]
        bullets.append(f"{s['outlet']} is short on {s['sku']} (availability {s['availability']}).")
    if facts["outlets_to_scale"]:
        s = facts["outlets_to_scale"][0]
        bullets.append(f"{s['outlet']} has the most room to grow: about {s['extra_units_possible']} more units.")
    return bullets


# ---------------------------------------------------------------------------
# 5. Main entry point used by app.py
# ---------------------------------------------------------------------------

RETRY_CODES = {429, 500, 503}      # busy or rate-limited: worth trying again
STOP_CODES = {400, 401, 403}       # bad key or request: other models will fail too
FALLBACK_MODEL = "gemini-3.1-flash-lite"


def _models_to_try():
    main = os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
    backup = os.getenv("GEMINI_FALLBACK_MODEL", FALLBACK_MODEL)
    return [main] if not backup or backup == main else [main, backup]


def ask_gemini(facts, api_key):
    """Try each model a few times. Return (reply_text, model) or raise the last error.

    Busy (503) and rate-limit (429) errors are retried after a short wait
    (2 s, then 4 s). If a model still fails, the backup model is tried.
    """
    tries = int(os.getenv("GEMINI_RETRIES", "3"))
    last_error = None
    for model in _models_to_try():
        for attempt in range(1, tries + 1):
            print(f"Calling Gemini ({model}), try {attempt} of {tries}...", flush=True)
            started = time.monotonic()
            try:
                text = call_gemini(facts, api_key, model)
                print(f"Gemini ({model}) answered in {time.monotonic() - started:.1f} s", flush=True)
                return text, model
            except urllib.error.HTTPError as exc:
                if not hasattr(exc, "summary"):   # the error body can only be read once
                    exc.summary = describe_http_error(exc, api_key)
                last_error = exc
                print(f"  {exc.summary}", flush=True)
                if exc.code in STOP_CODES:
                    raise
                if exc.code not in RETRY_CODES:
                    break                      # e.g. 404: this model name won't work, try the backup
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = exc
                print(f"  {type(exc).__name__} after {time.monotonic() - started:.0f} s", flush=True)
                break                          # don't wait 90 s again on the same model
            if attempt < tries:
                time.sleep(2 ** attempt)
    raise last_error


def generate_summary(result):
    """Return {'bullets', 'source': 'gemini' | 'rule-based', 'model', 'note'}."""
    facts = build_facts(result)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()

    def fallback(note):
        return {"bullets": rule_based_summary(facts), "source": "rule-based", "model": None, "note": note}

    if not api_key:
        return fallback("GEMINI_API_KEY not set")

    try:
        text, model = ask_gemini(facts, api_key)
        bullets = parse_bullets(text)
    except urllib.error.HTTPError as exc:
        return fallback(f"Gemini call failed: {getattr(exc, 'summary', exc.code)}")
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError) as exc:
        return fallback(f"Gemini call failed: {type(exc).__name__}")

    bad = unsupported_numbers(bullets, facts)
    if not bullets or bad:
        return fallback(f"AI text from {model} rejected, unsupported numbers: {bad}" if bad
                        else f"{model} returned no text")

    return {"bullets": bullets, "source": "gemini", "model": model,
            "note": f"{model}; all numbers checked against the data"}


if __name__ == "__main__":
    from analytics import analyze

    path = os.getenv("LOCAL_DATA_PATH", "data/traya_input.xlsx")
    sheet = os.getenv("TRAYA_SHEET_NAME", "Traya Hair Care")
    try:
        data = pd.read_excel(path, sheet_name=sheet, header=4)
    except ImportError:
        raise SystemExit("Missing package. Run: pip install -r requirements.txt")
    summary = generate_summary(analyze(data))
    print(f"Source: {summary['source']} ({summary['note']})\n")
    for b in summary["bullets"]:
        print(f"- {b}")
