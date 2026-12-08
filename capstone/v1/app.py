"""Streamlit front end for the multi-sport training planner.

Run from the top of the repository:
  .venv/bin/streamlit run capstone/v1/app.py

Only two buttons make requests (and write a line to runs/log.jsonl):
"Generate plan" (one Claude call, plus at most one retry) and "Save feedback"
(no Claude call). Everything else just reads files.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import streamlit as st

import coach
import rules

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
UPLOADS = OUT / "uploads"

st.set_page_config(page_title="Multi-Sport Training Planner", page_icon="🏅", layout="wide")


@st.cache_data
def load_library():
    return rules.load_library(coach.DEFAULTS["library"])


lib = load_library()
athlete = rules.load_json(coach.DEFAULTS["athlete"])

# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("Athlete")
    st.write(f"**{athlete['name']}**, age {athlete['age']}")
    for s in athlete["sports"]:
        st.write(f"- {s['sport'].title()}: {s['season']}")
    sleep = athlete["baseline"]["sleep"]
    st.caption(f"Bedtime {sleep['bedtime']}, wake {sleep['wake']}. "
               f"Programs: {', '.join(p['program_id'] for p in athlete['programs'])}")
    st.divider()
    st.header("Settings")
    model = st.text_input("Claude model", coach.DEFAULT_MODEL)
    uploaded = st.file_uploader("Calendar (.ics)", type=["ics"],
                                help="Leave empty to use the made-up sample calendar.")
    if uploaded:
        UPLOADS.mkdir(parents=True, exist_ok=True)
        cal_path = UPLOADS / Path(uploaded.name).name
        cal_path.write_bytes(uploaded.getvalue())
        st.caption(f"Using uploaded calendar: {cal_path.name}")
    else:
        cal_path = coach.DEFAULTS["calendar"]
        st.caption("Using the sample calendar (Nov 30 – Dec 27, 2026).")

st.title("🏅 Multi-Sport Training Planner")
st.caption("Plans added training around school, team practices and games. Every session is checked "
           "by safety rules in code before it goes on the calendar. Made-up data; not medical advice.")

plan_tab, check_tab, hist_tab, src_tab = st.tabs(
    ["Plan a week", "Session checklist", "Feedback history", "Guidance sources"])


def saved_plans() -> list[Path]:
    return sorted(OUT.glob("plan-*.json"))


def show_plan(saved: dict):
    week, plan = saved["week"], saved["plan"]
    st.subheader(f"Week of {week['week_start']}")
    st.write(plan["week_summary"])
    by_date = {a["date"]: a for a in plan["assignments"]}
    notes = {}
    for n in plan["daily_notes"]:
        notes.setdefault(n["date"], []).append(n)
    for d in week["days"]:
        a = by_date.get(d["date"])
        with st.container(border=True):
            c1, c2 = st.columns([1, 4])
            c1.markdown(f"**{d['weekday'][:3]}**  \n{d['date']}")
            if a:
                s = saved["sessions"][a["session_id"]]
                c2.markdown(f"**{d['slot']['start']} · {s['title']}** ({s['session_id']}, "
                            f"{s['minutes']} min, {s['intensity']})  \n{a['reason']}")
            elif d.get("rest_day"):
                c2.markdown("**Rest day**")
            else:
                c2.markdown(f"No added session: {d['no_slot_reason'] or 'slot left open'}")
            if d["events"]:
                c2.caption("Calendar: " + "; ".join(d["events"]))
            for n in notes.get(d["date"], []):
                c2.info(f"{n['note']}  \n*Source: {n['source']}*")
    parent = week["warnings"] + plan["notes_for_parent"]
    if parent:
        st.warning("**For the parent**\n\n" + "\n".join(f"- {p}" for p in parent))
    if saved["dropped"]:
        st.error("**Dropped by the rule check (not on the calendar)**\n\n" +
                 "\n".join(f"- {e}" for e in saved["dropped"]))
    ics = Path(saved["ics"])
    if not ics.is_absolute():
        ics = HERE / ics
    if ics.exists():
        st.download_button("Download calendar file (.ics)", ics.read_bytes(), file_name=ics.name,
                           mime="text/calendar")
    with st.expander("Guidance excerpts the planner used"):
        for c in saved["excerpts"]:
            st.markdown(f"**{c['file']} › {c['section']}** (similarity {c['similarity']})")
            st.text(c["text"])


# ---------------------------------------------------------------- plan tab
with plan_tab:
    today = date.today()
    default = date(2026, 11, 30) if today < date(2026, 11, 30) else today - timedelta(days=today.weekday())
    week_start = st.date_input("Week starting (Monday)", default)
    if week_start.weekday() != 0:
        st.error("Please pick a Monday.")
    existing = OUT / f"plan-{week_start.isoformat()}.json"
    go = st.button("Generate plan", type="primary", disabled=week_start.weekday() != 0)
    if go:
        with st.spinner("Checking the calendar, finding guidance and asking Claude..."):
            try:
                r = coach.plan_week(week_start, model=model.strip(), calendar=cal_path, source="app")
                u = r["usage"]
                st.success(f"Plan ready: {len(u['models'])} Claude call(s), {u['input_tokens']} input + "
                           f"{u['output_tokens']} output tokens, {u['seconds']:.1f} s.")
            except Exception as e:
                st.error(f"Could not make a plan: {e}")
    if existing.exists():
        show_plan(json.loads(existing.read_text()))
    elif not go:
        st.info("No plan saved for this week yet. Click **Generate plan**.")

# ---------------------------------------------------------------- checklist tab
with check_tab:
    plans = saved_plans()
    if not plans:
        st.info("Generate a plan first.")
    else:
        pick = st.selectbox("Plan", plans[::-1], format_func=lambda p: p.stem.replace("plan-", "Week of "))
        saved = json.loads(pick.read_text())
        items = saved["plan"]["assignments"]
        if not items:
            st.info("This plan has no sessions.")
        else:
            labels = {f"{a['date']} · {saved['sessions'][a['session_id']]['title']} ({a['session_id']})": a
                      for a in items}
            choice = st.selectbox("Session", list(labels))
            a = labels[choice]
            s = saved["sessions"][a["session_id"]]
            st.markdown(f"**{lib['program_names'][s['program_id']]} – {s['day_label']}** · "
                        f"{s['minutes']} min · {s['intensity']} intensity")
            st.caption(a["reason"])
            done = []
            with st.form(f"fb-{a['date']}-{a['session_id']}"):
                for i in s["items"]:
                    if st.checkbox(f"[{i['section']}] {i['name']} — {i['prescription']}",
                                   help=i["how_to"], key=f"{a['date']}-{a['session_id']}-{i['sequence']}"):
                        done.append(i["sequence"])
                status = st.radio("How much got done?", ["completed", "partial", "skipped"], horizontal=True)
                rpe = st.slider("Effort (1 = very easy, 10 = hardest ever)", 1, 10, 5)
                note = st.text_area("Notes (how it felt, any pain or soreness, sleep, mood)")
                if st.form_submit_button("Save feedback", type="primary"):
                    try:
                        msg = coach.record_feedback(a["session_id"], a["date"], status,
                                                    None if status == "skipped" else rpe, note,
                                                    done, source="app")
                        (st.warning if "PAIN" in msg else st.success)(msg)
                    except Exception as e:
                        st.error(str(e))

# ---------------------------------------------------------------- history tab
with hist_tab:
    fb = rules.load_feedback(coach.DEFAULTS["feedback"])
    if not fb:
        st.info("No feedback yet.")
    else:
        st.dataframe([{"date": f["date"], "session": f["session_id"],
                       "title": lib["by_id"].get(f["session_id"], {}).get("title", "?"),
                       "status": f["status"], "effort": f.get("rpe"),
                       "items done": f"{len(f.get('items_done') or [])}/{f.get('items_total', '?')}",
                       "note": f.get("note", "")} for f in reversed(fb)],
                     use_container_width=True, hide_index=True)

# ---------------------------------------------------------------- sources tab
with src_tab:
    st.write("The planner searches these public documents (RAG) and cites them in its tips.")
    for f in sorted((HERE / "data" / "guidance").glob("*.md")):
        text = f.read_text()
        title = text.splitlines()[0].lstrip("# ")
        with st.expander(f"{title}  ({f.name})"):
            st.markdown(text)
