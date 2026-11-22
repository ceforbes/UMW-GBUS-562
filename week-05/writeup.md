## What I Built
My week-05 team handles one supplier email with four Claude specialists: a supply analyst, a supplier writer, a customer writer, and a reviewer that approves each draft or sends it back for revision. A pipeline runs them in a fixed order, and an orchestrator lets Claude choose which ones to call. To make the team work for Copperline Coffee Machines, I added an --org option to all four scripts. It reads the CSV files and the specialists' system prompts from a company folder, and it saves each company's drafts in their own folder under week-05/drafts. A new module, company_data.py, works out from each header row which columns hold the product, quantity, parts per unit and ship day, since Copperline's columns (product, units, per_unit, ship_by_day) differ from Brookfield's. While testing, I also kept late penalties out of the supplier writer's copy of the brief, marked customer notices for a person when the supplier offers options, gave each option its own per-order numbers, and told Copperline's writers and reviewer not to use internal day numbers. I ran all four Copperline emails through both the pipeline and the orchestrator, eight runs in all, saved in week-05/runs. Email 1 put three orders at risk, Email 2's two options each put one order at risk, Email 3 was a delay that put no orders at risk, and Email 4 was a notice that needed no reply.

## Why This Approach
Task A: Agent. One reply is needed, but which lookups it takes (the order, the warranty terms) depends on what the client wrote, so a single model that calls tools as needed fits better than fixed steps or a whole team.
Task B: Team. It produces several different outputs for different readers (customer notices and a regulator report), each of which should see only its own facts and be reviewed separately, so separate specialists keep the information apart and each draft checked.
Task C: Pipeline. Every order goes through the same steps in the same order, so a fixed sequence is cheaper, easier to predict and easier to test than letting a model decide.
Task D: Orchestrator. Each kind of email needs a different mix of specialists and new kinds keep arriving, so a coordinator that chooses which specialists to call handles cases a fixed pipeline wasn't built for.

## Example Run
```
Company: week-05/copperline-coffee
Columns found from the header rows:
  bill-of-materials.csv: product = product, parts per unit = per_unit
  orders.csv: product = product, quantity = units, ship day = ship_by_day
Supplier email: week-05/copperline-coffee/supplier-emails/02-marlow-boiler-options.eml
From:    Victor Lindqvist <v.lindqvist@marlowmetal.example>
Subject: PO-5520 - BL-12 boilers - please choose a shipping option

=== Step 1: supply analyst ===

>>> HANDOFF  coordinator -> analyst: supplier email 'PO-5520 - BL-12 boilers - please choose a shipping option'
    [tokens] analyst: 3010 in, 166 out (running total 3010 in, 166 out)
    [analyst tool 1/10] get_part({"part_id": "BL-12"})
    [analyst tool 2/10] get_orders_for_part({"part_id": "BL-12"})
    [tokens] analyst: 4232 in, 603 out (running total 7242 in, 769 out)
    [analyst tool 3/10] check_coverage({"part_id": "BL-12", "arrivals": [{"qty": 80, "day": 7}, {"qty": 120, "day": 21}]})
    [analyst tool 4/10] check_coverage({"part_id": "BL-12", "arrivals": [{"qty": 200, "day": 13}]})
    [tokens] analyst: 6988 in, 904 out (running total 14230 in, 1673 out)

>>> HANDOFF  analyst -> coordinator: brief for BL-12: 2 order(s) at risk, 2 option(s), 4 tool call(s)

ANALYST'S BRIEF
{
  "part_id": "BL-12",
  "what_changed": "PO-5520's 200 BL-12 boilers, originally due in 7 days, will now ship either as 80 in 7 days plus 120 in 21 days (Option A) or all 200 together in 13 days (Option B).",
  "orders_at_risk": [
    {
      "order_id": "O-2205",
      "customer": "Tall Pines Coffee House",
      "units_short": 5,
      "ship_day": 17,
      "ready_day": 21,
      "late_penalty": true
    },
    {
      "order_id": "O-2203",
      "customer": "Elm State University Dining",
      "units_short": 40,
      "ship_day": 12,
      "ready_day": 13,
      "late_penalty": true
    }
  ],
  "options": [
    {
      "name": "Option A: 80 on day 7, 120 on day 21",
      "order_ids_at_risk": [
        "O-2205"
      ],
      "order_impacts": [
        {
          "order_id": "O-2205",
          "units_short": 5,
          "days_late": 4
        }
      ]
    },
    {
      "name": "Option B: all 200 on day 13",
      "order_ids_at_risk": [
        "O-2203"
      ],
      "order_impacts": [
        {
          "order_id": "O-2203",
          "units_short": 40,
          "days_late": 1
        }
      ]
    }
  ],
  "decisions_for_a_person": [
    "Choose between Option A (splits shipment, delays order O-2205 by 4 days, which carries a late penalty) and Option B (single shipment, delays order O-2203 by 1 day, which also carries a late penalty) within three business days.",
    "If no decision is made, Marlow Metalworks will default to Option B, impacting O-2203 instead of O-2205 - confirm this tradeoff is acceptable."
  ],
  "supplier_questions": [
    "Which shipping option would you like: Option A (80 now, 120 in two weeks) or Option B (all 200 six days later)?"
  ]
}

=== Step 2: customer notices ===
The email offers options: each notice is marked for a person until one is chosen.

>>> HANDOFF  coordinator -> customer_writer: draft for the customer
    [tokens] customer_writer: 402 in, 167 out (running total 402 in, 167 out)

>>> HANDOFF  customer_writer -> reviewer: draft for the customer (revision 0)
    [tokens] reviewer: 595 in, 241 out (running total 595 in, 241 out)
    reviewer: APPROVE

>>> HANDOFF  review step -> coordinator: customer draft saved to week-05/drafts/copperline-coffee/20261122-074732-customer-O-2205.txt - NEEDS A PERSON

FINAL DRAFT TO CUSTOMER O-2205
Subject: Update on Your Order O-2205

Dear Tall Pines Coffee House,

We're writing about your order O-2205 for 25 units of the Cafe One. We're sorry to let you know this order will now ship 4 days later than originally planned.

The delay is due to a delay in a part from one of our suppliers. We understand the inconvenience this may cause and appreciate your patience.

If you have any questions, please don't hesitate to reach out.

Customer Service, Copperline Coffee Machines
Marked for a person: yes

>>> HANDOFF  coordinator -> customer_writer: draft for the customer
    [tokens] customer_writer: 399 in, 189 out (running total 801 in, 356 out)

>>> HANDOFF  customer_writer -> reviewer: draft for the customer (revision 0)
    [tokens] reviewer: 614 in, 496 out (running total 1209 in, 737 out)
    reviewer: APPROVE

>>> HANDOFF  review step -> coordinator: customer draft saved to week-05/drafts/copperline-coffee/20261122-074739-customer-O-2203.txt - NEEDS A PERSON

FINAL DRAFT TO CUSTOMER O-2203
Subject: Update on Your Order O-2203

Dear Elm State University Dining,

We're writing about order O-2203 for 50 units of the Cafe One. We're sorry for the inconvenience, but your order is now expected to ship 1 day later than originally planned.

This delay is due to a delay in a part from one of our suppliers. We understand timing is important for your operations and wanted to let you know as soon as possible.

If you have any questions, please don't hesitate to reach out.

Thank you for your patience and understanding.

Customer Service, Copperline Coffee Machines
Marked for a person: yes

=== Step 3: supplier reply ===

>>> HANDOFF  coordinator -> supplier_writer: draft for the supplier
    [tokens] supplier_writer: 1132 in, 264 out (running total 1132 in, 264 out)

>>> HANDOFF  supplier_writer -> reviewer: draft for the supplier (revision 0)
    [tokens] reviewer: 1438 in, 423 out (running total 2647 in, 1160 out)
    reviewer: APPROVE

>>> HANDOFF  review step -> coordinator: supplier draft saved to week-05/drafts/copperline-coffee/20261122-074747-supplier-BL-12.txt

FINAL DRAFT TO SUPPLIER
Hi Victor,

Thanks for flagging this on PO-5520. We understand the situation as follows:

- Option A: 80 boilers ship on the originally scheduled date, with the remaining 120 shipping 14 days later. This leaves one of our orders 5 units short, delaying it by 4 days.
- Option B: all 200 boilers ship together, 6 days after the scheduled date. This leaves a different order 40 units short, delaying it by 1 day.

We'll confirm our choice within your three-business-day window. In the meantime, if there's any way to pull forward part of the 120-unit balance in Option A, or compress the 6-day delay in Option B, that would help reduce the impact on our side - let us know if either is possible.

Regards,
Purchasing, Copperline Coffee Machines
Marked for a person: no

============================================================
SUMMARY
============================================================
Drafts saved: 3
  - customer O-2205: week-05/drafts/copperline-coffee/20261122-074732-customer-O-2205.txt
  - customer O-2203: week-05/drafts/copperline-coffee/20261122-074739-customer-O-2203.txt
  - supplier BL-12: week-05/drafts/copperline-coffee/20261122-074747-supplier-BL-12.txt
Drafts marked for a person: 2
  - customer O-2205: order has a late penalty; depends on which supplier option is chosen
  - customer O-2203: order has a late penalty; depends on which supplier option is chosen
Decisions for a person: 2
  - Choose between Option A (splits shipment, delays order O-2205 by 4 days, which carries a late penalty) and Option B (single shipment, delays order O-2203 by 1 day, which also carries a late penalty) within three business days.
  - If no decision is made, Marlow Metalworks will default to Option B, impacting O-2203 instead of O-2205 - confirm this tradeoff is acceptable.

Tokens used per specialist
  specialist         calls     input    output
  analyst                3     14230      1673
  customer_writer        2       801       356
  reviewer               3      2647      1160
  supplier_writer        1      1132       264
  total                        18810      3453
```

## Reflection
Email 1 reading: Matches. Diane says 40 pumps arrive on the scheduled date and the other 160 follow 15 days later; the brief gave day 4 for the 40 and day 19 for the 160, which is the scheduled day 4 plus 15 days.
Email 1 customer names: No. The reply named no customer; it declined Diane's request for a customer list, saying names and order details are internal, and gave only how many units each of the three orders is short and how many days early each is needed.
Email 4 orchestrator: Supply analyst - the orchestrator called only the analyst and then finished; the pipeline ran the analyst, skipped customer notices because no orders were at risk, and its supplier writer answered NO REPLY NEEDED, so nothing was saved.
