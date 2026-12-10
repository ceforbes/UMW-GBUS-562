"""Streamlit front end for the 30-day training planner.

Run from the top of the repository:
  .venv/bin/streamlit run capstone/app.py

Tab 1 is the schedule: a month calendar where each day has an AM/PM/Both availability,
minutes for each time slot, and events for each slot. "Make plan" sends it to the
planner (one Claude call, plus at most one retry). Tab 2 lists the planned sessions by
day and time slot; open one to see its session card (from the made-up training library),
the club information it needs, and a feedback form. Feedback marked injured re-plans the
slots after it; feedback notes are matched to the club's feedback guide. Tab 3 answers
questions from the library (RAG), optionally for one day of a plan. Every button that
makes a request writes one line to runs/log.jsonl.
"""

from __future__ import annotations

import calendar
import json
from datetime import date, timedelta
from pathlib import Path

import streamlit as st

import ask
import library
import planner
import scheduler as sch

HERE = Path(__file__).resolve().parent
SAMPLE = sch.DATA / "sample-schedule.json"
EVENT_ABBR = {"Baseball Practice": "BP", "Baseball Game": "BG", "Wrestling Practice": "WP",
              "Wrestling Meet": "WM", "Fitness Clinic": "FC"}
POSITION_LABEL = {"both": "Pitching and catching", "pitching": "Pitching only",
                  "catching": "Catching only"}

st.set_page_config(page_title="30-Day Training Planner", page_icon="🗓️", layout="wide")
ss = st.session_state


# ---------------------------------------------------------------- schedule state

def day_keys(d: str) -> dict:
    return {"av": f"av_{d}", "AM_min": f"min_{d}_AM", "PM_min": f"min_{d}_PM",
            "AM_ev": f"ev_{d}_AM", "PM_ev": f"ev_{d}_PM"}


def period_dates() -> list[str]:
    return [(ss.start + timedelta(days=i)).isoformat() for i in range(sch.PERIOD_DAYS)]


def ensure_defaults():
    ss.setdefault("start", date.fromisoformat(sch.load_json(SAMPLE)["start"]))
    ss.setdefault("position", "both")
    for ev, m in sch.DEFAULT_EVENT_MINUTES.items():
        ss.setdefault(f"evmin_{ev}", m)
    for d in period_dates():
        k = day_keys(d)
        ss.setdefault(k["av"], "None")
        for w in sch.WINDOWS:
            ss.setdefault(k[f"{w}_min"], 0)
            ss.setdefault(k[f"{w}_ev"], [])


def load_schedule(schedule: dict):
    """Put a schedule into the widgets (called before they are drawn)."""
    s = sch.normalize(schedule)
    ss.start = date.fromisoformat(s["start"])
    ss.position = s["position"]
    for ev, m in s["event_minutes"].items():
        ss[f"evmin_{ev}"] = m
    for d, day in s["days"].items():
        k = day_keys(d)
        ss[k["av"]] = day["available"]
        for w in sch.WINDOWS:
            ss[k[f"{w}_min"]] = day[w]["minutes"]
            ss[k[f"{w}_ev"]] = day[w]["events"]


def current_schedule() -> dict:
    days = {}
    for d in period_dates():
        k = day_keys(d)
        days[d] = {"available": ss[k["av"]],
                   **{w: {"minutes": int(ss[k[f"{w}_min"]]), "events": list(ss[k[f"{w}_ev"]])}
                      for w in sch.WINDOWS}}
    return {"start": ss.start.isoformat(), "position": ss.position,
            "event_minutes": {ev: int(ss[f"evmin_{ev}"]) for ev in sch.EVENT_TYPES},
            "days": days}


def on_load_sample():
    load_schedule(sch.load_json(SAMPLE))


def on_clear():
    for d in period_dates():
        k = day_keys(d)
        ss[k["av"]] = "None"
        for w in sch.WINDOWS:
            ss[k[f"{w}_min"]] = 0
            ss[k[f"{w}_ev"]] = []


def on_upload():
    f = ss.get("upload")
    if f is not None:
        try:
            load_schedule(json.loads(f.getvalue()))
            ss.flash = ("success", f"Loaded schedule from {f.name}.")
        except Exception as e:
            ss.flash = ("error", f"Could not read {f.name}: {e}")


ensure_defaults()


# ---------------------------------------------------------------- sidebar

with st.sidebar:
    st.header("Settings")
    st.date_input("First day of the 30 days", key="start")
    ensure_defaults()              # widgets for any new dates
    end = ss.start + timedelta(days=sch.PERIOD_DAYS - 1)
    st.caption(f"{ss.start:%b %-d, %Y} – {end:%b %-d, %Y}")
    st.radio("Baseball-specific training", list(sch.POSITIONS), key="position",
             format_func=POSITION_LABEL.get)
    st.subheader("Event length (minutes)")
    st.caption("Practices and clinics count toward the 20/80 split. Games and meets don't.")
    for ev in sch.EVENT_TYPES:
        st.number_input(ev, min_value=0, max_value=600, step=15, key=f"evmin_{ev}")
    st.divider()
    model = st.text_input("Claude model", planner.DEFAULT_MODEL)
    st.divider()
    st.subheader("Save or load a schedule")
    st.button("Load the made-up sample schedule", on_click=on_load_sample,
              width="stretch")
    st.button("Clear the calendar", on_click=on_clear, width="stretch")
    st.download_button("Download schedule (.json)", json.dumps(current_schedule(), indent=1),
                       file_name=f"schedule-{ss.start}.json", mime="application/json",
                       width="stretch")
    st.file_uploader("Load a schedule (.json)", type=["json"], key="upload",
                     on_change=on_upload)

st.title("🗓️ 30-Day Training Planner")
st.caption("Fits pitching, catching and fitness sessions into the free time on your schedule: "
           "20% baseball-specific, 80% fitness, sessions in order, no training in the 24 hours "
           "before a game or meet or for 36 hours after an injury. Made-up training programs; "
           "not medical advice.")

if "flash" in ss:
    kind, msg = ss.pop("flash")
    getattr(st, kind)(msg)

schedule_tab, plan_tab, ask_tab = st.tabs(["1 · Schedule", "2 · Plan", "3 · Ask"])


# ---------------------------------------------------------------- schedule tab

def cell_label(d: date) -> str:
    k = day_keys(d.isoformat())
    parts = [f"**{d.day}**"]
    av = ss[k["av"]]
    for w in sch.WINDOWS:
        bits = []
        if av in (w, "Both"):
            bits.append(f"{ss[k[f'{w}_min']]}′")
        bits += [EVENT_ABBR[e] for e in ss[k[f"{w}_ev"]]]
        if bits:
            parts.append(f"{w} {' '.join(bits)}")
    return " · ".join(parts)


def day_editor(d: date):
    k = day_keys(d.isoformat())
    st.markdown(f"**{d:%A, %B %-d}**")
    st.selectbox("Available for training", sch.AVAILABILITY, key=k["av"])
    for w in sch.WINDOWS:
        open_ = ss[k["av"]] in (w, "Both")
        st.number_input(f"{w} minutes available", min_value=0, max_value=600, step=5,
                        key=k[f"{w}_min"], disabled=not open_)
        if open_ and not ss[k[f"{w}_min"]]:
            st.caption(f"⚠️ Enter the {w} minutes, or no training goes in this slot.")
        st.multiselect(f"{w} events", sch.EVENT_TYPES, key=k[f"{w}_ev"])


with schedule_tab:
    st.markdown("Click a day to set when it's free, how many minutes, and any events. "
                "**Both** means AM and PM are free. Events: BP Baseball Practice · BG Baseball "
                "Game · WP Wrestling Practice · WM Wrestling Meet · FC Fitness Clinic. "
                "′ = minutes free.")
    in_range = {date.fromisoformat(d) for d in period_dates()}
    months = sorted({(d.year, d.month) for d in in_range})
    cal = calendar.Calendar(firstweekday=6)   # weeks start on Sunday
    for y, m in months:
        st.subheader(f"{calendar.month_name[m]} {y}")
        head = st.columns(7)
        for i, name in enumerate(["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]):
            head[i].markdown(f"<div style='text-align:center;color:gray'>{name}</div>",
                             unsafe_allow_html=True)
        for week in cal.monthdatescalendar(y, m):
            if not any(d in in_range and d.month == m for d in week):
                continue
            cols = st.columns(7)
            for col, d in zip(cols, week):
                with col:
                    if d.month == m and d in in_range:
                        with st.popover(cell_label(d), width="stretch"):
                            day_editor(d)
                    elif d.month == m:
                        st.markdown(f"<div style='text-align:center;color:#bbb;padding:.5rem'>"
                                    f"{d.day}</div>", unsafe_allow_html=True)

    st.divider()
    sched = current_schedule()
    ctx = sch.prepare(sched, sch.load_programs())
    st.write(f"**{len(ctx['open'])} open time slots, {ctx['open_minutes']} minutes** after "
             f"removing {sum(1 for s in ctx['slots'] if s['available'] and s['key'] in ctx['blocks'])} "
             "free slot(s) blocked by a game or meet.")
    exists = planner.plan_path(sched).exists()
    if exists:
        st.caption("A plan for this start date already exists. Making a new one replaces it, "
                   "including any feedback saved on it.")
    if st.button("Make plan", type="primary"):
        with st.spinner("Claude is choosing sessions for each open slot…"):
            try:
                r = planner.plan_request(sched, model)
                ss.plan_path = r["path"]
                ss.flash = ("success", "Plan ready: open the **2 · Plan** tab.")
            except Exception as e:
                ss.flash = ("error", f"Planning failed: {e}")
        st.rerun()


# ---------------------------------------------------------------- plan tab

@st.cache_data(show_spinner=False)
def card_body(session_id: str) -> str | None:
    """The session card's sections (the header lines are shown separately)."""
    c = library.card(session_id)
    if not c:
        return None
    body = c["text"].split("\n## ", 1)[1] if "\n## " in c["text"] else ""
    return "#### " + body.replace("\n## ", "\n#### ")


@st.cache_data(show_spinner=False)
def card_fields(session_id: str) -> dict:
    c = library.card(session_id)
    return c["fields"] if c else {}


@st.cache_data(show_spinner=False)
def related(session_id: str) -> list[dict]:
    return library.related_to_card(session_id)


@st.cache_data(show_spinner=False)
def chunk_text(chunk_id: str) -> str:
    c = library.chunk(chunk_id)
    return c["text"].split("\n", 1)[1] if c else "(no longer in the library)"


def show_session(row: dict, x: dict, plan_file: Path):
    fb = x.get("feedback") or {}
    mark = " — 🩹 injured" if fb.get("injured") else (" — ✅ feedback saved" if fb else "")
    with st.expander(f"{row['window']} · {sch.session_label(x)}{mark}"):
        session_tab, club_tab, fb_tab = st.tabs(["Session", "Club info", "Feedback"])
        with session_tab:
            f = card_fields(x["id"])
            c1, c2 = st.columns(2)
            c1.markdown(f"**Program:** {sch.PROGRAM_LABEL[x['program']]}  \n"
                        f"**Session:** {x['id']} (number {x['number']})  \n"
                        f"**Focus:** {x['focus'] or sch.PROGRAM_LABEL[x['program']]}  \n"
                        f"**Length:** {x['minutes']} min")
            c2.markdown(f"**When:** {sch.pretty_slot(row['key'])} ({row['minutes']} min free)  \n"
                        f"**Events in this slot:** {', '.join(row['events']) or 'none'}  \n"
                        f"**In this slot:** {', '.join(s['id'] for s in row['sessions'])}")
            if row.get("reason"):
                st.caption(f"Why: {row['reason']}")
            if row.get("skipped"):
                st.caption(f"Skipped to fit this slot: {', '.join(row['skipped'])}")
            if f:
                st.markdown(f"**Space:** {f.get('space', '–')}  \n"
                            f"**Partner:** {f.get('partner', '–')}  \n"
                            f"**Equipment:** {f.get('equipment', '–')}")
            body = card_body(x["id"])
            if body:
                st.markdown(body)
                st.caption(f"Session card: data/library/sessions/{x['id']}.md (made up)")
        with club_tab:
            st.caption("Handbook sections about the space and equipment this session needs, "
                       "found by searching the made-up club handbook.")
            for c in related(x["id"]):
                st.markdown(f"**{c['title'].split(': ', 1)[-1]} › {c['section']}**")
                st.markdown(c["text"].split("\n", 1)[1])
        with fb_tab:
            with st.form(f"fb_{row['key']}_{x['id']}"):
                injured = st.checkbox("Injured", value=bool(fb.get("injured")))
                notes = st.text_area("Notes", value=fb.get("notes", ""),
                                     placeholder="e.g. too easy · no catcher today · "
                                                 "gym closed, used the hallway")
                if st.form_submit_button("Save feedback"):
                    with st.spinner("Saving" + (" and re-planning the next days…" if injured
                                                else "…")):
                        try:
                            r = planner.feedback_request(plan_file, row["key"], x["id"],
                                                         injured, notes, model)
                            msg = (f"{r['text'].splitlines()[0]}" if injured else r["text"])
                            ss.flash = ("error" if injured else "success", msg)
                        except Exception as e:
                            ss.flash = ("error", f"Could not save feedback: {e}")
                    st.rerun()
            for g in fb.get("guidance") or []:
                st.info(f"**Club guidance › {g['section']}**\n\n{chunk_text(g['id'])}")


with plan_tab:
    plans = sorted(planner.OUT.glob("plan-*.json"), key=lambda p: p.stat().st_mtime,
                   reverse=True)
    if not plans:
        st.info("No plan yet. Fill in the schedule and click **Make plan**.")
    else:
        names = [p.name for p in plans]
        default = Path(ss.get("plan_path", plans[0])).name
        pick = st.selectbox("Plan", names, index=names.index(default) if default in names else 0)
        plan_file = planner.OUT / pick
        plan = json.loads(plan_file.read_text())
        sp = plan["split"]

        start = date.fromisoformat(plan["schedule"]["start"])
        st.subheader(f"{start:%b %-d} – {start + timedelta(days=sch.PERIOD_DAYS - 1):%b %-d, %Y}")
        n_sessions = sum(len(s["sessions"]) for s in plan["slots"])
        m = st.columns(5)
        m[0].metric("Baseball-specific", f"{sp['baseball_share']:.0%}", help="Target 20% ± 5")
        m[1].metric("Fitness", f"{1 - sp['baseball_share']:.0%}" if sp["total_minutes"] else "–")
        m[2].metric("Training minutes", f"{sp['total_minutes']:g}",
                    help="Planned sessions plus practices and clinics")
        m[3].metric("Sessions planned", n_sessions)
        m[4].metric("Sessions skipped", len(plan.get("skipped", [])),
                    help="Too long for the time available, so the program moved on")
        st.caption(f"Pitching/catching sessions {sp['session_baseball_minutes']} min + half of "
                   f"baseball practice {sp['event_baseball_minutes']:g} min = "
                   f"{sp['baseball_minutes']:g} min baseball-specific. Model: {plan['model']}.")
        if plan.get("summary"):
            st.write(plan["summary"])
        for w in plan.get("warnings", []):
            st.warning(w)
        for n in plan.get("notes", []):
            (st.error if n == sch.INJURY_NOTE else st.info)(n)

        def on_load_plan(s=plan["schedule"]):
            load_schedule(s)
            ss.flash = ("success", "This plan's schedule is in tab 1.")

        st.button("Load this plan's schedule into the calendar", on_click=on_load_plan)

        st.markdown("### Sessions by day")
        st.caption("Open a session to see it and leave feedback.")
        by_date: dict[str, list[dict]] = {}
        for s in plan["slots"]:
            by_date.setdefault(s["date"], []).append(s)
        for d, rows in by_date.items():
            shown = [s for s in rows if s["sessions"] or (s.get("blocked") and
                     (s["available"] or s["blocked"] == sch.INJURY_NOTE))]
            if not shown:
                continue
            events = [f"{s['window']} {e}" for s in rows for e in s["events"]]
            st.markdown(f"**{date.fromisoformat(d):%a %b %-d}**"
                        + (f" <span style='color:gray'>· {', '.join(events)}</span>" if events else ""),
                        unsafe_allow_html=True)
            for s in shown:
                if s["sessions"]:
                    for x in s["sessions"]:
                        show_session(s, x, plan_file)
                elif s["blocked"] == sch.INJURY_NOTE:
                    st.error(f"{s['window']} · {s['blocked']}")
                else:
                    st.caption(f"{s['window']} · {s['blocked']}")


# ---------------------------------------------------------------- ask tab

EXAMPLES = ["What do we need to bring for this day, and where can we do it?",
            "It's January. Where can we do the mound sessions?",
            "No catcher is available today. What should my pitcher do?",
            "Can my 13-year-old use the weight room on his own?"]

with ask_tab:
    st.markdown("Ask about sessions, facilities, equipment, bad weather or feedback. Answers "
                "come only from the made-up club library (65 session cards and the club "
                "handbook), with the documents used listed under the answer.")
    plans_a = sorted(planner.OUT.glob("plan-*.json"), key=lambda p: p.stat().st_mtime,
                     reverse=True)
    c1, c2 = st.columns(2)
    plan_pick = c1.selectbox("Plan (optional)", ["No plan"] + [p.name for p in plans_a],
                             index=1 if plans_a else 0, key="ask_plan")
    plan_file_a = planner.OUT / plan_pick if plan_pick != "No plan" else None
    day_pick = None
    if plan_file_a:
        plan_a = json.loads(plan_file_a.read_text())
        by_day = {}
        for s in plan_a["slots"]:
            by_day.setdefault(s["date"], []).extend(x["id"] for x in s["sessions"])
        days = ask.plan_days(plan_a)
        label = {d: f"{date.fromisoformat(d):%a %b %-d}"
                    + (f" · {', '.join(by_day[d])}" if by_day.get(d) else " · events only")
                 for d in days}
        day_pick = c2.selectbox("Day (optional)", [None] + days, key="ask_day",
                                format_func=lambda d: "Any day (or name one in the question)"
                                if d is None else label[d])
    question = st.text_area("Question", key="ask_q", placeholder=EXAMPLES[0])
    st.caption("Try: " + " · ".join(f"“{q}”" for q in EXAMPLES[1:]))
    if st.button("Ask", type="primary"):
        if not question.strip():
            st.warning("Type a question first.")
        else:
            with st.spinner("Searching the library and asking Claude…"):
                try:
                    ss.ask_result = ask.ask_request(question, plan_file_a, day_pick, model)
                except Exception as e:
                    ss.ask_result = None
                    st.error(f"Could not answer: {e}")

    r = ss.get("ask_result")
    if r:
        st.divider()
        if r["day"]:
            st.caption(f"Plan day: {date.fromisoformat(r['day']):%A, %B %-d, %Y}")
        (st.warning if r["needs_person"] else st.success)(r["answer"])
        if r["needs_person"]:
            st.caption("Marked for a person: check with the training coordinator or coach.")
        for p in r["problems"]:
            st.caption(f"Check: {p}")
        by_id = {c["id"]: c for c in r["chunks"]}
        if r["sources"]:
            st.markdown("**Sources used**")
            for sid in r["sources"]:
                c = by_id[sid]
                with st.expander(f"{sid} · {c['title'].split(': ', 1)[-1]} › {c['section']}"):
                    st.markdown(c["text"].split("\n", 1)[1])
        if r["chunks"]:
            with st.expander(f"All {len(r['chunks'])} chunks retrieved, and why"):
                for c in r["chunks"]:
                    used = "✅" if c["id"] in r["sources"] else "▫️"
                    st.markdown(f"{used} `{c['id']}` — {r['why'][c['id']]}")
        u = r["usage"]
        st.caption(f"{len(u['models'])} Claude call(s) · {u['input_tokens']} input + "
                   f"{u['output_tokens']} output tokens · {u['seconds']:.1f} s")
