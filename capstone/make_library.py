"""Writes the made-up session cards in data/library/sessions/ (one Markdown file per
session: P1-P15, C1-C20, F1-F30) from the three program CSVs.

The CSVs only give each session's length (and, for fitness, its focus). The cards add
what a parent or coordinator needs to run the session: goal, space, partner, equipment,
warm-up, main work, cues, easier and harder versions, and what to do if the space or
partner isn't available. Everything is made up for the course; it is not coaching or
medical advice.

The club handbook (data/library/handbook/*.md) is written by hand, not by this script.

Usage (from the top of the repository)
  .venv/bin/python capstone/make_library.py
"""

from __future__ import annotations

from pathlib import Path

import scheduler as sch

OUT = sch.DATA / "library" / "sessions"

# ---------------------------------------------------------------- pitching

PITCHING = [
    {"name": "Foundations", "range": (1, 5),
     "goal": "Build a repeatable delivery without a partner: balance over the back leg, a "
             "straight stride and a clean arm path.",
     "space": "Indoors or outdoors: 20 feet of open wall or a throwing net",
     "partner": "Not needed",
     "equipment": "Glove, 6 baseballs, a hand towel, a throwing net (the fieldhouse has nets)",
     "drills": [
         ("Balance-point holds", "{r} holds of 3 seconds at the top of the leg lift, then "
                                 "step through without throwing"),
         ("Towel drill", "{r} reps snapping a hand towel at a target at chest height (a "
                         "chair back works)"),
         ("Knee-to-knee throws into the net", "{r} throws from one knee at 20 feet, elbow "
                                              "at shoulder height"),
         ("Stride-and-freeze", "{r} strides to a tape line, freezing at foot strike to check "
                               "the front knee and the glove"),
         ("Rocker throws into the net", "{r} throws from the rocker position at 30 feet"),
     ],
     "cues": ["Stay tall over the back leg", "Glove side firm at foot strike",
              "Finish with the chest over the front knee"],
     "easier": "Do the dry versions only (no ball): holds, towel drill and stride-and-freeze.",
     "harder": "Put a tape target on the net and count hits. Harder versions change the "
               "target, never the number of throws.",
     "alt": "No net or wall: throw tennis balls against an outside wall, or do the dry "
            "version. It still counts as this session."},
    {"name": "Building", "range": (6, 10),
     "goal": "Build arm strength and command with a partner: progressive catch, long toss "
             "and the first flat-ground pitches.",
     "space": "Outdoor field with 120 feet of open space; the fieldhouse net lane (60 feet) "
              "is the indoor substitute",
     "partner": "A throwing partner (parent, teammate or coach)",
     "equipment": "Glove, 12 baseballs, cones to mark distances",
     "drills": [
         ("Progressive catch", "{r} throws building from 45 to 90 feet"),
         ("Long toss on a line", "{r} throws out to 120 feet, keeping the ball on a line "
                                 "(field only)"),
         ("Flat-ground pitches", "{r} pitches at 46 feet to a partner in a crouch, "
                                 "fastballs only"),
         ("Pick-off footwork", "{r} step-offs and throws to a partner at first base from "
                               "the set position"),
         ("Fielding comebackers", "{r} ground balls back to the pitcher, each thrown to a "
                                  "partner at first"),
     ],
     "cues": ["Throw on a line, not a rainbow", "Lead with the hip toward the target",
              "Same arm speed at every distance"],
     "easier": "Stop the long toss at 90 feet and halve the flat-ground pitches.",
     "harder": "Call a location (glove side or arm side) before each flat-ground pitch.",
     "alt": "No field (closed, wet or below 40°F): use the fieldhouse net lane, capped at 60 "
            "feet; long toss becomes extra flat-ground throws at 46 feet. No partner: throw "
            "into the net and leave out pick-offs and comebackers."},
    {"name": "Mound", "range": (11, 15),
     "goal": "Take the delivery to the mound: bullpens with a pitch count, command of the "
             "fastball and a first change-up.",
     "space": "A mound: the portable mound in the batting cage, or Field 2 (in season)",
     "partner": "A catcher in full gear",
     "equipment": "Glove, 12 baseballs; the catcher needs full catcher's gear (the club "
                  "lends sets)",
     "drills": [
         ("Bullpen: fastball command", "{p} pitches, alternating glove side and arm side"),
         ("Bullpen: change-up", "{p} pitches, a change-up after every second fastball"),
         ("Simulated batter", "{p} pitches with a teammate standing in (no swinging), "
                              "calling the count out loud"),
         ("Up-downs", "{p} pitches in simulated innings of 10, sitting 2 minutes between"),
     ],
     "cues": ["Same delivery from the stretch and the windup", "Eyes on the target until "
              "release", "Finish in a fielding position"],
     "easier": "Throw the same pitch count from flat ground at 46 feet, at three-quarter "
               "effort.",
     "harder": "Add the simulated batter and track strikes; the pitch count stays the same.",
     "alt": "No mound (cage booked, field closed): throw the same pitch count on flat ground "
            "at 46 feet; it counts as this session. No catcher: do not throw a full-effort "
            "bullpen into a net; do the easier version at half effort instead."},
]

# ---------------------------------------------------------------- catching

CATCHING = [
    {"name": "Stance and receiving", "range": (1, 5),
     "goal": "A quiet, low stance and soft hands: catch the ball where it is and keep "
             "strikes in the zone.",
     "space": "Indoors: 15 feet in front of a wall",
     "partner": "Not needed (wall and tennis balls)",
     "equipment": "Catcher's mitt, 3 tennis balls; knee savers if you have them",
     "drills": [
         ("Stance holds", "{r} sets of 30 seconds in the primary and secondary stance"),
         ("Wall receiving", "{r} tennis balls off the wall, caught with a quiet glove"),
         ("Bare-hand receiving", "{r} tennis balls off the wall with the throwing hand, to "
                                 "train soft hands"),
         ("Glove presentation", "{r} catches holding the glove still for a 1-second count"),
     ],
     "cues": ["Weight on the insides of the feet", "Elbow outside the knee",
              "Catch the outside of the ball"],
     "easier": "Kneel on one knee for the receiving drills.",
     "harder": "Stand closer to the wall (10 feet) for quicker rebounds.",
     "alt": "No wall: a partner can toss underhand from 15 feet. It still counts as this "
            "session."},
    {"name": "Blocking", "range": (6, 10),
     "goal": "Keep balls in the dirt in front of the plate: drop, angle the body and "
             "recover.",
     "space": "Gym mats in the fieldhouse, or the infield dirt (in season)",
     "partner": "Someone to toss or throw balls into the dirt",
     "equipment": "Full catcher's gear (the club lends sets), 12 soft-core baseballs",
     "drills": [
         ("Dry blocks", "{r} drops to the knees with no ball, glove between the legs"),
         ("Straight-on blocks", "{r} tossed balls in the dirt straight ahead"),
         ("Angle blocks", "{r} balls in the dirt to each side, chest turned to home plate"),
         ("Block and recover", "{r} blocks, then find the ball and come up ready to throw"),
     ],
     "cues": ["Chin down, chest over the ball", "Glove fills the gap between the knees",
              "Recover to the ball, not to the plate"],
     "easier": "Dry blocks only, or tossed balls from 10 feet.",
     "harder": "Partner mixes straight and angle balls without calling them.",
     "alt": "No gear: dry blocks only, on a mat. No partner: dry blocks and block-and-"
            "recover with a ball rolled to yourself."},
    {"name": "Throwing and transfers", "range": (11, 15),
     "goal": "A quick, accurate throw: transfer from glove to hand, footwork, and throws to "
             "the bases.",
     "space": "A field, or the fieldhouse net lane (60 feet) as the indoor substitute",
     "partner": "A fielder at second base, or a net target",
     "equipment": "Catcher's mitt, 12 baseballs; gear optional",
     "drills": [
         ("Transfers", "{r} glove-to-hand transfers with no throw, as fast as clean"),
         ("Footwork to second", "{r} jump-pivot and replace-feet reps"),
         ("Throws to second", "{r} throws to a partner at second base (or a net at 60 "
                              "feet)"),
         ("Throws to third", "{r} step-behind throws to third base"),
     ],
     "cues": ["Find the seams during the transfer", "Feet first, then the arm",
              "Throw through the bag, not to it"],
     "easier": "Throws at 60 feet only, from the knees for the first round.",
     "harder": "A partner times the pop-to-pop for each throw.",
     "alt": "No field: throw into the fieldhouse net lane at 60 feet. No partner: aim at a "
            "taped target on the net."},
    {"name": "Game situations", "range": (16, 20),
     "goal": "Put the skills together: pop-ups, plays at the plate, framing a live bullpen "
             "and calling pitches.",
     "space": "A field (plays at the plate and pop-ups), or the batting cage for live "
              "receiving",
     "partner": "A pitcher or coach throwing",
     "equipment": "Full catcher's gear (the club lends sets), 12 baseballs",
     "drills": [
         ("Pop-ups", "{r} pop-ups, mask off and back to the infield"),
         ("Plays at the plate", "{r} throws from the outfield, tag at the plate (field "
                                "only)"),
         ("Live framing", "{r} pitches from a pitcher, holding strikes on the edges"),
         ("Calling pitches", "{r} signs given to the pitcher, with a reason after each"),
     ],
     "cues": ["Find the ball, then throw the mask the other way", "Give the pitcher a "
              "big, still target", "Talk to the pitcher between pitches"],
     "easier": "Live framing and calling pitches only.",
     "harder": "Add a baserunner for the plays at the plate.",
     "alt": "No field: do live framing and calling pitches in the batting cage; on days "
            "the cage is booked, do the blocking circuit from C6-C10 indoors instead."},
]

# ---------------------------------------------------------------- fitness

FITNESS_PHASES = [("Base", (1, 10)), ("Build", (11, 20)), ("Peak", (21, 30))]

FITNESS = {
    "Strength": {
        "Base": {"space": "Home or gym: 6 x 6 feet of floor",
                 "equipment": "None (bodyweight); a mat",
                 "moves": ["Bodyweight squats x 12", "Push-ups x 8 (knees allowed)",
                           "Glute bridges x 12", "Front plank 30 s", "Reverse lunges x 8 a "
                           "side", "Bird-dogs x 8 a side"]},
        "Build": {"space": "Club weight room (age rule applies) or home with dumbbells and "
                           "bands",
                  "equipment": "Light dumbbells, a resistance band, a mat",
                  "moves": ["Goblet squats x 10", "Band rows x 12", "Dumbbell Romanian "
                            "deadlifts x 10", "Side plank 25 s a side", "Split squats x 8 a "
                            "side", "Band pull-aparts x 15"]},
        "Peak": {"space": "Club weight room (age rule applies) or home with dumbbells, bands "
                          "and a medicine ball",
                 "equipment": "Dumbbells, a resistance band, a 4-6 lb medicine ball, a box "
                              "or step",
                 "moves": ["Dumbbell step-ups x 8 a side", "Single-leg Romanian deadlifts x "
                           "8 a side", "Medicine ball chest pass x 10", "Push-up to side "
                           "plank x 6", "Pallof press x 10 a side", "Rotational medicine "
                           "ball throws x 8 a side"]},
        "goal": "Build strength the sports need: legs, hips, upper back and trunk.",
        "cues": ["Slow down on the way down", "Knees track over the toes",
                 "Stop a set when the form breaks"],
        "easier": "One round fewer, and the bodyweight version of each move.",
        "harder": "A slower lowering phase (3 seconds) instead of more weight.",
        "alt": "No weight room or dumbbells: do the Base moves (bodyweight) for the same "
               "minutes. It still counts as this session.",
    },
    "Endurance": {
        "Base": {"space": "Track or an outdoor route; fieldhouse bike or treadmill in bad "
                          "weather",
                 "equipment": "Running shoes, water",
                 "moves": ["Easy continuous run or bike at talking pace"]},
        "Build": {"space": "Track or an outdoor route; fieldhouse bike or treadmill in bad "
                           "weather",
                  "equipment": "Running shoes, water, a watch",
                  "moves": ["Intervals: 2 minutes hard, 2 minutes easy"]},
        "Peak": {"space": "Track (preferred), or the fieldhouse bike or treadmill",
                 "equipment": "Running shoes, water, a watch",
                 "moves": ["Tempo: steady, comfortably hard, in 5-minute blocks with 1 "
                           "minute easy between"]},
        "goal": "Build the aerobic base that helps recovery between drills, innings and "
                "matches.",
        "cues": ["Breathe through the nose on easy parts", "Relaxed shoulders",
                 "Even pace: finish as strong as you started"],
        "easier": "Swap running for the bike, same minutes, easier effort.",
        "harder": "Add 1 minute to each hard part; the total minutes stay the same.",
        "alt": "Bad weather or no track: the fieldhouse bike or treadmill for the same "
               "minutes and effort. It still counts as this session.",
    },
    "Work Capacity": {
        "Base": {"space": "Gym floor or a hallway: 10 x 20 feet",
                 "equipment": "A jump rope",
                 "moves": ["Jumping jacks", "Jump rope", "Bear crawl", "Mountain climbers"]},
        "Build": {"space": "Gym floor: 10 x 20 feet",
                  "equipment": "A jump rope, a 6-8 lb medicine ball, 2 cones",
                  "moves": ["Shuttle runs", "Medicine ball slams", "Skater hops",
                            "Jump rope", "Bear crawl"]},
        "Peak": {"space": "Gym floor: 10 x 20 feet",
                 "equipment": "A jump rope, a 6-8 lb medicine ball, 2 cones",
                 "moves": ["Broad jumps", "Shuttle runs", "Medicine ball slams",
                           "Lateral shuffles", "Burpees"]},
        "goal": "Keep working with good form when tired: short, mixed circuits.",
        "cues": ["Quality first: slow down before the form breaks", "Land softly",
                 "Use the rest fully"],
        "easier": "30 seconds on, 30 seconds off, and one round fewer.",
        "harder": "45 seconds on, 15 seconds off.",
        "alt": "No gym floor: a driveway or hallway works; leave out the medicine ball and "
               "shuttle runs and use jump rope instead. It still counts as this session.",
    },
}


# ---------------------------------------------------------------- writing

def split_minutes(m: int) -> tuple[int, int, int]:
    warm = 3 if m <= 10 else 4 if m <= 15 else 5
    cool = 2 if m <= 20 else 5
    return warm, m - warm - cool, cool


def phase_for(phases: list[dict], n: int) -> dict:
    return next(p for p in phases if p["range"][0] <= n <= p["range"][1])


def skill_card(prog: str, s: dict, phases: list[dict], total: int) -> str:
    p = phase_for(phases, s["number"])
    warm, main, cool = split_minutes(s["minutes"])
    k = max(2, min(3, main // 4))                     # drills that fit the main block
    start = (s["number"] - p["range"][0]) % len(p["drills"])
    drills = [p["drills"][(start + i) % len(p["drills"])] for i in range(k)]
    reps = max(4, main * 2 // k)                      # about 2 reps a minute per drill
    pitches = {10: 15, 15: 25, 20: 35}.get(s["minutes"], 25)
    mins = [main // k + (1 if i < main % k else 0) for i in range(k)]
    lines = [f"- **{name}** ({mm} min): " + text.format(r=reps, p=max(5, pitches // k))
             for (name, text), mm in zip(drills, mins)]
    prefix = sch.PROGRAM_PREFIX[prog]
    label = sch.PROGRAM_LABEL[prog]
    lo, hi = p["range"]
    warmup = ("Arm circles, band pull-aparts and easy catch at 30 feet" if prog == "pitching"
              else "Hip openers, ankle rolls and 10 squats in the catcher's stance")
    return f"""# {s['id']} · {label} session {s['number']} · {s['minutes']} minutes

Program: {label} ({prefix}1-{prefix}{total}) · Phase: {p['name']} ({prefix}{lo}-{prefix}{hi})
Counts toward: baseball-specific training
Length: {s['minutes']} minutes
Space: {p['space']}
Partner: {p['partner']}
Equipment: {p['equipment']}

## Goal
{p['goal']}

## Warm-up ({warm} min)
{warmup}.

## Main work ({main} min)
{chr(10).join(lines)}

## Cool-down ({cool} min)
Easy walking and light stretching for the shoulders and hips.

## Coaching cues
{chr(10).join(f'- {c}' for c in p['cues'])}

## Easier version
{p['easier']}

## Harder version
{p['harder']}

## If the space or partner isn't available
{p['alt']}
"""


def fitness_card(s: dict) -> str:
    focus = s["focus"]
    phase, (lo, hi) = next((n, r) for n, r in FITNESS_PHASES if r[0] <= s["number"] <= r[1])
    f = FITNESS[focus]
    ph = f[phase]
    warm, main, cool = split_minutes(s["minutes"])
    if focus == "Strength":
        rounds = max(2, main // 8)
        moves = ph["moves"][(s["number"] % 2):][:4]
        work = (f"{rounds} rounds, resting 60 seconds between rounds:\n"
                + "\n".join(f"- {m}" for m in moves))
    elif focus == "Endurance":
        work = f"- {ph['moves'][0]}, {main} minutes in total."
    else:
        rounds = max(2, main // 5)                    # 4 one-minute moves + 1 minute rest
        moves = ph["moves"][:4]
        work = (f"{rounds} rounds of 40 seconds on, 20 seconds off for each move, resting "
                f"1 minute between rounds:\n"
                + "\n".join(f"- {m}" for m in moves))
    return f"""# F{s['number']} · Fitness session {s['number']} · {focus} · {s['minutes']} minutes

Program: Fitness (F1-F30) · Phase: {phase} (F{lo}-F{hi}) · Focus: {focus}
Counts toward: fitness training
Length: {s['minutes']} minutes
Space: {ph['space']}
Partner: Not needed
Equipment: {ph['equipment']}

## Goal
{f['goal']}

## Warm-up ({warm} min)
Easy jog or jumping jacks, then leg swings, arm circles and 5 bodyweight squats.

## Main work ({main} min)
{work}

## Cool-down ({cool} min)
Easy walking, then stretch the hips, hamstrings and calves.

## Coaching cues
{chr(10).join(f'- {c}' for c in f['cues'])}

## Easier version
{f['easier']}

## Harder version
{f['harder']}

## If the space or partner isn't available
{f['alt']}
"""


def main():
    programs = sch.load_programs()
    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.glob("*.md"):
        old.unlink()
    n = 0
    for prog, seq in programs.items():
        for s in seq:
            if prog == "fitness":
                text = fitness_card(s)
            else:
                text = skill_card(prog, s, PITCHING if prog == "pitching" else CATCHING,
                                  len(seq))
            (OUT / f"{s['id']}.md").write_text(text)
            n += 1
    print(f"Wrote {n} session cards to {OUT}")


if __name__ == "__main__":
    main()
