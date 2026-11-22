"""Supply tools for one manufacturer, served over MCP (Model Context Protocol).

Company folder (--org PATH or a folder name under week-05/; default week-05/brookfield-bikes)
  parts.csv              part ID, description, stock on hand, supplier
  inbound.csv            PO number, part ID, supplier, quantity, days until it arrives
  bill-of-materials.csv  product, part ID, parts per unit of the product
  orders.csv             order ID, customer, product, quantity, ship day, late penalty
  (suppliers.csv, supplier-emails/ and prompts/ are used by the agents, not here.)
  Column names differ between companies; company_data.py works out from each
  header row which column holds which field.

Tools (all read-only; days are counted from today, so today is day 0)
  get_part(part_id)             Stock on hand, scheduled shipments, and the
                                products that use the part.
  get_orders_for_part(part_id)  Open orders that need the part: parts needed
                                (quantity x parts per unit), ship day, late penalty.
  check_coverage(part_id, arrivals)
                                Replaces the part's scheduled shipments with a
                                new list of arrivals, then fills orders complete
                                in ship-day order. Each order is covered, or
                                short by some parts with the first day it can ship.

How coverage works
  Supply on day t = on hand + every arrival with day <= t. Orders are sorted by
  ship day (then order ID) and filled complete, one after another, so parts go
  to earlier orders first and a short order holds up the ones after it. With
  D = the parts needed by this order and every order before it:
    covered      supply on its ship day >= D
    units_short  how many of this order's own parts are missing on its ship day
    ready_day    the first day supply >= D (null if the arrivals never cover it)
    days_late    ready_day - ship_day

The CSV files are re-read on every call, so edits show up without a restart.
The server talks over stdio, never calls Claude, and needs no API key.

Usage (from the top of the repository)
  .venv/bin/python week-05/supply_mcp_server.py
  .venv/bin/python week-05/supply_mcp_server.py --org week-05/copperline-coffee
"""

from __future__ import annotations

import argparse
import logging
import sys

from pydantic import BaseModel, Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from company_data import DataError, Org, resolve_org

MAX_ARRIVALS = 50
MAX_DAY = 3650

# All logging goes to stderr: on a stdio server, stdout carries the protocol.
log = logging.getLogger("supply_mcp_server")


# --------------------------------------------------------------------------
# Reading the company's CSV files
# --------------------------------------------------------------------------

def to_int(value: str, filename: str, column: str, row_id: str) -> int:
    try:
        return int(value.replace(",", ""))
    except ValueError:
        raise DataError(f"{filename}: the {column} for {row_id} is not a whole number "
                        f"({value!r}).") from None


def normalize_part_id(part_id: str) -> str:
    return " ".join(str(part_id).split()).upper()


def find_part(company: Org, part_id: str) -> dict[str, str]:
    wanted = normalize_part_id(part_id)
    parts = company.rows("parts.csv")
    for row in parts:
        if row["part_id"].upper() == wanted:
            return row
    known = ", ".join(row["part_id"] for row in parts) or "none"
    shown = wanted[:40] or "(empty)"
    raise ToolError(f"No part with ID {shown!r}. Known part IDs: {known}.")


# --------------------------------------------------------------------------
# Tool results
# --------------------------------------------------------------------------

class Shipment(BaseModel):
    po_number: str
    supplier: str
    qty: int
    arrives_in_days: int


class ProductUse(BaseModel):
    product: str
    parts_per_unit: int


class PartInfo(BaseModel):
    part_id: str
    description: str
    supplier: str
    on_hand: int
    scheduled_shipments: list[Shipment]
    used_in_products: list[ProductUse]


class OrderNeed(BaseModel):
    order_id: str
    customer: str
    product: str
    quantity: int                # units of the product ordered
    parts_per_unit: int
    units_needed: int            # quantity x parts per unit
    ship_day: int                # days from today
    late_penalty: bool


class OrdersForPart(BaseModel):
    part_id: str
    total_units_needed: int
    orders: list[OrderNeed]      # in ship-day order


class Arrival(BaseModel):
    qty: int = Field(ge=0, description="number of parts that arrive")
    day: int = Field(ge=0, le=MAX_DAY, description="days from today (0 = today)")


class OrderCoverage(BaseModel):
    order_id: str
    customer: str
    product: str
    units_needed: int
    ship_day: int
    late_penalty: bool
    status: str                  # "covered" or "short"
    units_short: int             # this order's parts missing on its ship day (0 if covered)
    ready_day: int | None        # first day it can ship; null if the arrivals never cover it
    days_late: int | None        # ready_day - ship_day (0 if covered, null if never covered)


class CoverageResult(BaseModel):
    part_id: str
    on_hand: int
    arrivals: list[Arrival]                  # the new schedule, sorted by day
    replaced_shipments: list[Shipment]       # the scheduled shipments it replaces
    total_supply: int
    total_units_needed: int
    orders_short: int
    orders: list[OrderCoverage]              # in ship-day order


# --------------------------------------------------------------------------
# The logic behind the tools
# --------------------------------------------------------------------------

def part_info(company: Org, part_id: str) -> PartInfo:
    part = find_part(company, part_id)
    pid = part["part_id"]
    shipments = [
        Shipment(po_number=row["po_number"], supplier=row["supplier"],
                 qty=to_int(row["qty"], "inbound.csv", "qty", row["po_number"]),
                 arrives_in_days=to_int(row["arrives_in_days"], "inbound.csv",
                                        "arrives_in_days", row["po_number"]))
        for row in company.rows("inbound.csv") if row["part_id"].upper() == pid.upper()
    ]
    shipments.sort(key=lambda s: (s.arrives_in_days, s.po_number))
    uses = [
        ProductUse(product=row["product"],
                   parts_per_unit=to_int(row["per_unit"], "bill-of-materials.csv",
                                         "parts per unit", row["product"]))
        for row in company.rows("bill-of-materials.csv")
        if row["part_id"].upper() == pid.upper()
    ]
    return PartInfo(part_id=pid, description=part["description"], supplier=part["supplier"],
                    on_hand=to_int(part["on_hand"], "parts.csv", "on_hand", pid),
                    scheduled_shipments=shipments, used_in_products=uses)


def orders_needing(company: Org, info: PartInfo) -> list[OrderNeed]:
    per_unit: dict[str, int] = {}
    for use in info.used_in_products:
        key = use.product.lower()
        per_unit[key] = per_unit.get(key, 0) + use.parts_per_unit
    needs = []
    for row in company.rows("orders.csv"):
        n = per_unit.get(row["product"].lower())
        if not n:
            continue
        quantity = to_int(row["qty"], "orders.csv", "quantity", row["order_id"])
        needs.append(OrderNeed(
            order_id=row["order_id"], customer=row["customer"], product=row["product"],
            quantity=quantity, parts_per_unit=n, units_needed=quantity * n,
            ship_day=to_int(row["ship_day"], "orders.csv", "ship day", row["order_id"]),
            late_penalty=row["late_penalty"].lower() in {"yes", "y", "true", "1"},
        ))
    needs.sort(key=lambda o: (o.ship_day, o.order_id))
    return needs


def coverage(info: PartInfo, orders: list[OrderNeed], arrivals: list[Arrival]) -> CoverageResult:
    arrivals = sorted(arrivals, key=lambda a: a.day)

    def supply_by(day: int) -> int:
        return info.on_hand + sum(a.qty for a in arrivals if a.day <= day)

    # Days on which supply can change: today and each arrival day.
    supply_days = sorted({0, *(a.day for a in arrivals)})

    results = []
    needed_so_far = 0                  # parts for this order and every order before it
    for order in orders:
        before = needed_so_far
        needed_so_far += order.units_needed
        on_ship_day = supply_by(order.ship_day)
        if on_ship_day >= needed_so_far:
            results.append(OrderCoverage(
                **order.model_dump(include={"order_id", "customer", "product", "units_needed",
                                            "ship_day", "late_penalty"}),
                status="covered", units_short=0, ready_day=order.ship_day, days_late=0))
            continue
        # Parts left for this order once the earlier orders are filled.
        available = min(order.units_needed, max(0, on_ship_day - before))
        ready = next((d for d in supply_days if supply_by(d) >= needed_so_far), None)
        if ready is not None:
            ready = max(ready, order.ship_day)
        results.append(OrderCoverage(
            **order.model_dump(include={"order_id", "customer", "product", "units_needed",
                                        "ship_day", "late_penalty"}),
            status="short", units_short=order.units_needed - available,
            ready_day=ready, days_late=None if ready is None else ready - order.ship_day))

    return CoverageResult(
        part_id=info.part_id, on_hand=info.on_hand, arrivals=arrivals,
        replaced_shipments=info.scheduled_shipments,
        total_supply=supply_by(MAX_DAY), total_units_needed=needed_so_far,
        orders_short=sum(r.status == "short" for r in results), orders=results)


# --------------------------------------------------------------------------
# The MCP server
# --------------------------------------------------------------------------

def create_server(company: Org) -> MCPServer:
    server = MCPServer(
        name=f"{company.name}-supply",
        instructions=("Supply tools for a manufacturer. Days are counted from today "
                      "(today is day 0). get_part gives a part's stock, scheduled "
                      "shipments and the products that use it; get_orders_for_part gives "
                      "the open orders that need it; check_coverage tests a new arrival "
                      "schedule for a part against those orders. Report coverage only "
                      "from check_coverage; don't work it out yourself."),
    )
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                idempotentHint=True, openWorldHint=False)

    def guarded(fn):
        """Turn a data-file problem into a tool error the model can read."""
        try:
            return fn()
        except DataError as exc:
            raise ToolError(f"The company's data files have a problem: {exc}") from None

    @server.tool(annotations=read_only)
    def get_part(part_id: str) -> PartInfo:
        """Get a part's stock on hand, its scheduled shipments, and the products that use it.

        part_id is the part's ID as the supplier email gives it. Each scheduled
        shipment has its purchase order number, supplier, quantity, and the day
        it arrives, in days from today. Each product lists how many of the part
        one unit of the product uses (parts_per_unit).
        """
        return guarded(lambda: part_info(company, part_id))

    @server.tool(annotations=read_only)
    def get_orders_for_part(part_id: str) -> OrdersForPart:
        """Get the open customer orders that need a part, in ship-day order.

        For each order: order ID, customer, product, quantity ordered, parts
        per unit, units_needed (quantity x parts per unit, i.e. parts),
        ship_day (days from today), and whether the order carries a late penalty.
        """
        def run():
            info = part_info(company, part_id)
            orders = orders_needing(company, info)
            return OrdersForPart(part_id=info.part_id,
                                 total_units_needed=sum(o.units_needed for o in orders),
                                 orders=orders)
        return guarded(run)

    @server.tool(annotations=read_only)
    def check_coverage(part_id: str, arrivals: list[Arrival]) -> CoverageResult:
        """Check whether a new arrival schedule for a part covers its open orders.

        arrivals is the complete new list of shipments of the part, each with a
        qty and a day (days from today, 0 = today). It REPLACES all of the
        part's scheduled shipments, so include every arrival you expect, not
        just the changed one. Pass an empty list if nothing more will arrive.
        Stock on hand counts as available today.

        Orders are filled complete in ship-day order, so a short order holds up
        the ones after it. For each order the result gives status "covered", or
        "short" with units_short (its parts missing on its ship day), ready_day
        (the first day it can ship; null if these arrivals never cover it), and
        days_late. To compare options, call this once per option.
        """
        if len(arrivals) > MAX_ARRIVALS:
            raise ToolError(f"Too many arrivals ({len(arrivals)}); pass at most {MAX_ARRIVALS}.")

        def run():
            info = part_info(company, part_id)
            return coverage(info, orders_needing(company, info), arrivals)
        return guarded(run)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(
        description="MCP server with a manufacturer's supply tools "
                    "(get_part, get_orders_for_part, check_coverage).")
    parser.add_argument("--org", "--company", dest="org", metavar="PATH",
                        help="company folder holding the CSV files, as a path or a folder "
                             "name under week-05/ (default: week-05/brookfield-bikes)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")

    try:
        company = resolve_org(args.org)          # also checks every header row
    except DataError as exc:
        parser.error(str(exc))

    log.info("Serving supply tools for %s", company.path)
    create_server(company).run("stdio")


if __name__ == "__main__":
    main()
