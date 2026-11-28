"""
Periodic briefing for zone owners: numbers from the database, words from an LLM (optional).

Rule (master doc 6.7): every figure comes from the DB; the LLM only phrases it. Enforced:
check_numbers() extracts every number from the LLM text and refuses the text if any number is
not in the structured data (IDs and dates are checked too). On refusal, or with no API key,
the deterministic template report is used, so a report is always produced.

LLM: Google Gemini via REST (free tier; key GEMINI_API_KEY in .env, never printed; model
GEMINI_MODEL, default below). Only area-level aggregates and alert IDs/locations are sent, no
personal data. Kept behind one function (generate) so Huawei ModelArts can replace it.

Run:
  python src/report.py                 # last 30 days up to today
  python src/report.py --days 7 --as-of 2026-11-24 --no-llm
Writes outputs/reports/report_<as_of>.json and .md
"""
import argparse
import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

REPORT_DIR = config.OUTPUTS_DIR / "reports"
DEFAULT_MODEL = "gemini-flash-latest"      # alias for the current stable Flash (2.5-flash was retired for new users)
FALLBACK_MODEL = "gemini-flash-lite-latest"
MAX_LISTED = 10


# ----------------------------------------------------------------------------- data
def data_freshness():
    out = {}
    try:
        import pandas as pd
        import stack
        with stack.open_cube(require_crs=False) as ds:
            out["latest_radar_scene"] = str(pd.Timestamp(ds.time.values[-1]).date())
    except Exception:
        out["latest_radar_scene"] = None
    try:
        import fetch_s2_dry
        m = fetch_s2_dry.load_manifest()
        out["latest_optical_scene"] = max(d for ds_ in m.values() for d in ds_) if m else None
    except Exception:
        out["latest_optical_scene"] = None
    p = config.REFERENCE_DIR / "firms_park.csv"
    if p.exists():
        import pandas as pd
        f = pd.read_csv(p, usecols=["acq_date"])
        out["latest_fire_data"] = str(f.acq_date.max()) if len(f) else None
    else:
        out["latest_fire_data"] = None
    return out


def build_report_data(con, as_of, days, freshness=None):
    start = (as_of - timedelta(days=days)).isoformat()
    end = as_of.isoformat()
    q = lambda sql, *a: [dict(r) for r in con.execute(sql, a).fetchall()]  # noqa: E731

    # owners = the offices actually routed to (ticket recipients, or watchlist owners for
    # medium alerts), not every zone the alert touches
    new = q("""SELECT a.alert_id, a.alert_type, a.tier, a.cause, a.area_ha, a.detected, a.lat, a.lon,
                      COALESCE((SELECT GROUP_CONCAT(assigned_to, '; ') FROM tickets t WHERE t.alert_id = a.alert_id),
                               (SELECT GROUP_CONCAT(owner, '; ') FROM watchlist w WHERE w.alert_id = a.alert_id))
                          AS zone_owners
               FROM alerts a WHERE a.active = 1 AND a.detected > ? AND a.detected <= ?
               ORDER BY (a.tier='high') DESC, a.area_ha DESC""", start, end)
    by = {}
    for a in new:
        k = f"{a['alert_type']} / {a['tier']} / {a['cause']}"
        d = by.setdefault(k, {"alerts": 0, "area_ha": 0.0})
        d["alerts"] += 1
        d["area_ha"] = round(d["area_ha"] + (a["area_ha"] or 0), 2)
    tickets = q("SELECT status, COUNT(*) AS n FROM tickets GROUP BY status")
    open_by_owner = q("""SELECT assigned_to AS owner, COUNT(*) AS open_tickets FROM tickets
                         WHERE status NOT IN ('resolved') GROUP BY assigned_to ORDER BY open_tickets DESC""")
    overdue = q("""SELECT ticket_id, assigned_to AS owner, due_by FROM tickets
                   WHERE status IN ('new','pending_approval') AND due_by < ? ORDER BY due_by""", end)
    import omnisar_db
    data = {
        "as_of": end, "period_start": start, "period_days": days,
        "data_freshness": freshness if freshness is not None else data_freshness(),
        "new_alerts_in_period": len(new),
        "new_area_ha_in_period": round(sum(a["area_ha"] or 0 for a in new), 2),
        "new_alerts_by_type_tier_cause": by,
        "new_alerts_listed": [{k: a[k] for k in ("alert_id", "alert_type", "tier", "cause", "area_ha", "detected",
                                                  "lat", "lon", "zone_owners")} for a in new[:MAX_LISTED]],
        "alerts_to_date": con.execute("SELECT COUNT(*) FROM alerts WHERE active = 1").fetchone()[0],
        "alerts_withdrawn_by_later_runs": con.execute("SELECT COUNT(*) FROM alerts WHERE active = 0").fetchone()[0],
        "tickets_by_status": {t["status"]: t["n"] for t in tickets},
        "open_tickets_by_owner": open_by_owner,
        "overdue_tickets": len(overdue),
        "overdue_listed": overdue[:MAX_LISTED],
        "watchlist_entries": con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0],
        "precision_from_inspections": omnisar_db.precision(con) or "no inspections recorded yet",
        "zones_are_illustrative": bool(con.execute("SELECT MAX(illustrative) FROM zones").fetchone()[0]),
    }
    data["glossary"] = {
        "ticket status 'new'": "opened but NOT YET ACKNOWLEDGED by the office (not 'created this period')",
        "tier high": "two independent sources agree; becomes a ticket",
        "tier medium": "one source only; goes on the watchlist, no ticket",
        "promoted": "the admin sent the alert to its offices as a ticket; construction alerts reach offices "
                    "only this way",
        "ticket status 'not_actionable'": "closed without an inspection: the office could not act, or OmniSAR "
                                          "withdrew the alert because a later run no longer found it",
        "cause 'no fire detected'": "no satellite fire hotspot nearby; says nothing about who or why",
    }
    data["checklist"] = checklist(data)
    return data


def checklist(d):
    items = []
    for a in d["new_alerts_listed"]:
        if a["tier"] == "high":
            what = "possible fire damage" if a["cause"] == "fire" else (
                "new construction" if a["alert_type"] == "construction" else "tree cover loss, no fire detected")
            items.append(f"Inspect {a['alert_id']} ({what}, {a['area_ha']} ha) at {a['lat']}, {a['lon']}; "
                         f"ticket to: {a['zone_owners']}.")
    for t in d["overdue_listed"]:
        items.append(f"Acknowledge overdue ticket {t['ticket_id']} ({t['owner']}, due {t['due_by']}).")
    fresh = d["data_freshness"].get("latest_radar_scene")
    if fresh and (date.fromisoformat(d["as_of"]) - date.fromisoformat(fresh)).days > 24:
        items.append(f"Radar data is older than two revisits (latest {fresh}): run the download step.")
    if not items:
        items.append("No high-confidence alerts or overdue tickets in this period.")
    return items


# ----------------------------------------------------------------------------- text
def template_report(d):
    L = [f"# OmniSAR briefing, {d['period_start']} to {d['as_of']}", ""]
    if d["zones_are_illustrative"]:
        L += ["_Zones are illustrative (built from OpenStreetMap), not official boundaries._", ""]
    f = d["data_freshness"]
    L += [f"Latest data: radar {f.get('latest_radar_scene')}, optical {f.get('latest_optical_scene')}, "
          f"fire hotspots {f.get('latest_fire_data')}.", "",
          f"**{d['new_alerts_in_period']} new alerts** in the last {d['period_days']} days, "
          f"covering {d['new_area_ha_in_period']} ha ({d['alerts_to_date']} alerts to date"
          + (f"; {d['alerts_withdrawn_by_later_runs']} withdrawn by later runs"
             if d.get("alerts_withdrawn_by_later_runs") else "") + ").", ""]
    for k, v in d["new_alerts_by_type_tier_cause"].items():
        L.append(f"- {k}: {v['alerts']} alert{'s' if v['alerts'] != 1 else ''}, {v['area_ha']} ha")
    L += ["", "## Tickets"]
    L += [f"- {s}: {n}" for s, n in d["tickets_by_status"].items()]
    L += [f"- overdue (not acknowledged in time): {d['overdue_tickets']}",
          f"- watchlist (medium confidence, no ticket): {d['watchlist_entries']}", ""]
    p = d["precision_from_inspections"]
    L += ["## Accuracy from inspections",
          ("- " + p) if isinstance(p, str) else "\n".join(f"- {k}: {v['confirmed']} confirmed of {v['inspected']} "
                                                          f"inspected" for k, v in p.items()), ""]
    L += ["## Checklist"] + [f"{i}. {c}" for i, c in enumerate(d["checklist"], 1)]
    return "\n".join(L) + "\n"


NUM_RE = re.compile(r"(?<![\w.])-?\d+(?:[.,]\d+)*(?![\w])")
ID_RE = re.compile(r"\b(?:[FC]-[0-9a-f]{8}|T-[0-9a-f]{8}-(?:\d{3}|A\d{2,})|Z-(?:\d{3}|A\d{2,})|(?:FA|UA)-\d{4})\b")


def _numbers(text):
    text = ID_RE.sub(" ", text)
    out = set()
    for m in NUM_RE.findall(text):
        m = m.replace(",", "")
        try:
            out.add(round(float(m), 2))
        except ValueError:
            pass
    return out


def allowed_numbers(d):
    """Every number that may appear in a report: values in the data, list positions, and
    date parts (years, months, days)."""
    blob = json.dumps(d)
    nums = _numbers(blob)
    for m in re.findall(r"\d{4}-\d{2}-\d{2}", blob):
        y, mo, da = m.split("-")
        nums |= {float(y), float(int(mo)), float(int(da))}
    nums |= {float(i) for i in range(1, len(d["checklist"]) + 2)}
    nums |= {round(float(v), 1) for v in list(nums)}
    return nums


def check_numbers(text, d):
    """Numbers in text that are NOT in the data (empty set = OK)."""
    return {n for n in _numbers(text) if n not in allowed_numbers(d)}


def _google_reason(resp, key):
    try:                                    # Google's own explanation, e.g. "free tier not available"
        err = resp.json().get("error", {})
        return f"{err.get('status')}: {err.get('message')}".replace(key, "<KEY>")[:200]
    except ValueError:
        return f"HTTP {resp.status_code}"


def missing_checklist_items(text, d):
    """IDs (alerts/tickets) named in the checklist that the text leaves out. A cut-off or
    summarised answer has fewer numbers, so check_numbers alone would let it through."""
    ids = [m for item in d["checklist"] for m in ID_RE.findall(item)]
    return [i for i in ids if i not in text]


def generate(prompt, model=None, timeout=(30, 120), post=None, sleep=None, retries=2):
    """
    Gemini REST call. Returns text, or None (no key / every model failed). Key never printed.
    Tries GEMINI_MODEL (default: the 'latest stable Flash' alias, so retired model names don't
    break it), then FALLBACK_MODEL; retries each briefly on 503/429 ("busy"), not on other errors.
    """
    import time

    import requests
    from dotenv import load_dotenv
    load_dotenv(config.PROJECT_ROOT / ".env")
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    post = post or requests.post
    sleep = sleep or time.sleep
    models = [model or os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)]
    if FALLBACK_MODEL not in models:
        models.append(FALLBACK_MODEL)
    for m in models:
        for attempt in range(retries + 1):
            try:
                r = post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                         headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                         json={"contents": [{"parts": [{"text": prompt}]}],
                               "generationConfig": {"temperature": 0.2, "maxOutputTokens": 4096}},
                         timeout=timeout)
            except Exception as e:  # network
                if attempt < retries:
                    print(f"  LLM {m}: {type(e).__name__}; retrying")
                    sleep(10 * (attempt + 1))
                else:                            # last try for this model: move on without waiting
                    print(f"  LLM {m}: {type(e).__name__}")
                continue
            if r.status_code == 200:
                try:
                    cand = r.json()["candidates"][0]
                    text = "".join(part.get("text", "") for part in cand["content"]["parts"])
                except (KeyError, IndexError, ValueError):
                    print(f"  LLM {m}: empty or blocked answer")
                    break
                if cand.get("finishReason", "STOP") != "STOP":     # e.g. MAX_TOKENS: cut off mid-text
                    print(f"  LLM {m}: answer incomplete ({cand.get('finishReason')}); not used")
                    break
                return text
            reason = _google_reason(r, key)
            if r.status_code in (429, 503) and attempt < retries:
                print(f"  LLM {m} busy ({reason[:80]}); retrying")
                sleep(15 * (attempt + 1))
                continue
            print(f"  LLM {m} failed ({reason})")
            break
    print("  no LLM text; using template")
    return None


def llm_prompt(d):
    return ("You write a short operational briefing for forest and city officials in Islamabad, "
            "from satellite alerts. Use ONLY the facts in the JSON below. Do not add, round, sum or "
            "estimate any number; copy numbers exactly as given. Use the glossary for what statuses and "
            "tiers mean. Refer to alerts and tickets by their IDs. "
            "Say that zones are illustrative if zones_are_illustrative is true. Do not speculate about who "
            "caused anything; alerts mark places to inspect. Structure: 1) what changed (2-4 sentences), "
            "2) tickets and overdue items, 3) the checklist copied verbatim as a numbered list. "
            "Markdown, under 250 words.\n\nJSON:\n" + json.dumps(d, indent=1))


def write_report(d, use_llm=True, generator=generate):
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    text, source = None, "template"
    if use_llm:
        draft = generator(llm_prompt(d))
        if draft:
            bad = check_numbers(draft, d)
            missing = missing_checklist_items(draft, d)
            if bad:
                print(f"  LLM text REJECTED: numbers not in the data: {sorted(bad)[:8]}")
            elif missing:
                print(f"  LLM text REJECTED: checklist incomplete, missing {missing[:5]}")
            else:
                text, source = draft, "llm (numbers and checklist verified)"
    text = text or template_report(d)
    d = {**d, "text_source": source}
    stem = REPORT_DIR / f"report_{d['as_of']}"
    stem.with_suffix(".json").write_text(json.dumps(d, indent=2))
    stem.with_suffix(".md").write_text(text + f"\n\n_Text: {source}. Every figure is from report_{d['as_of']}.json._\n")
    return stem, source


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--as-of", default=date.today().isoformat())
    ap.add_argument("--no-llm", action="store_true")
    a = ap.parse_args(argv)
    import omnisar_db
    d = build_report_data(omnisar_db.connect(), date.fromisoformat(a.as_of), a.days)
    stem, source = write_report(d, use_llm=not a.no_llm)
    print(f"wrote {stem}.md / .json (text: {source}); {d['new_alerts_in_period']} new alerts, "
          f"{d['overdue_tickets']} overdue tickets")


if __name__ == "__main__":
    main()
