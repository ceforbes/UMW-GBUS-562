## What I Built
My capstone is a 30-Day Training Planner for young athletes who play more than one sport. A parent or training coordinator fills in a month calendar of free time and events in a Streamlit app. Claude chooses which programs (pitching, catching, fitness) go in each open slot, and code puts the sessions in order and enforces the hard rules: no training in the 24 hours before a game or meet, a 36-hour hold after a session marked "Injured", and a 20% baseball / 80% fitness split. The tool started as a weekly planner that read a family `.ics` calendar and used RAG over public health guidance (version 1, kept in `v1/`). I rebuilt it as a 30-day month calendar with the rules moved into code, then raised the output limit and capped each slot's reason at 15 words after a long schedule cut Claude's answer off. Last, I added a training library (RAG) of made-up session cards and a club handbook. Each session now opens to its card and the club rules it needs, feedback notes are matched to the club's feedback guide, and an Ask tab answers questions about a plan day with cited sources.

## Why This Approach
Techniques: Prompt engineering: a system prompt explains how code fills each slot and asks for structured JSON output, because choosing the mix of programs for 60 slots is a judgment call, but the answer has to be checkable by code. When a check fails, the problems go back to Claude for one retry. RAG: the program files only give each session's length, and the club's rules (cage days, winter field closures, substitutes, what to do with each kind of feedback) live in documents. Retrieval sends Claude only the few chunks a question needs. Session cards are pinned by ID, so P12 is never confused with P13, and superseded documents are filtered out. The answer must cite chunk ids, and code checks them. The scheduling rules themselves are enforced in code, not left to the model.
Human oversight: Draft-only. The tool produces a plan and answers but never books a facility, contacts anyone, or decides that an athlete can train after an injury. A parent or coordinator reads the plan before the athlete follows it. That is the right level because the plan affects a child's training load: hard limits are enforced in code, a pain or injury question gets a fixed "check with a coach, trainer or doctor" reply without calling Claude, and an Ask answer without a valid source is marked for a person.

## Business Case
Who uses it: A training coordinator or a parent who schedules training for multi-sport athletes, using it most days: one plan per athlete at the start of each month, re-plans periodically during the month as schedules change, and questions from parents through the Ask tab.
Problem: Building a 30-day plan by hand takes the coordinator about an hour per athlete (about 25 hours a month), plus time answering questions about where, when and with what equipment. Also, schedules change and being able to adapt training more quickly is helpful. Mistakes are easy to make by hand: a session the day before a game, sessions done out of order, or the baseball share drifting far from 20%.
Model: claude-sonnet-5-5
Prices used: $2.00 per million input tokens and $10.00 per million output tokens (from week-07/prices.csv).
Cost per run: $0.0572, the average of the 41 claude-sonnet-5-5 requests in runs/log.jsonl (172,277 input and 200,258 output tokens in total, about 4,202 input and 4,884 output tokens per request). By type: a plan costs $0.0774, an injury re-plan $0.0385, and an Ask question $0.0103.
Monthly volume: 150
Monthly cost: $8.59 (150 × $0.0572). Most of the 150 requests would be Ask questions, which cost less than the average, so this is an upper estimate.

## Example Run

![The Plan tab: Pitching P1 open to its session card, with the Club info and Feedback tabs](GBUS-562%20Capstone%20Screenshot.png)

Demo video (8 minutes): [GBUS 562 Capstone: 30-Day Training Planner demo](https://youtu.be/3jSVRc9alrQ)

## Reflection
Failed run: 2026-12-06T12:23:31-05:00
What went wrong: The plan request for the "short-slots" test schedule (a catcher with many 15–20 minute slots) failed with "Claude's answer was cut off (max_tokens)". The answer stopped at the 16,000-token output limit. That schedule has close to 60 open slots, and Claude wrote a long reason for each one, so the JSON never finished and no plan was made.
How I fixed it: I raised max_tokens from 16,000 to 64,000, because this scenario needs about 16,000–29,000 output tokens. I also changed the system prompt to cap each slot's reason at 15 words and keep the summary and notes brief, which shortened later answers to about 5,000–16,000 output tokens.
Fixed run: 2026-12-07T19:46:08-05:00
