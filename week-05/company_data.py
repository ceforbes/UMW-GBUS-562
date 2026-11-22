"""A company folder and its CSV files, read without assuming column names (week 5).

A company folder (for example week-05/brookfield-bikes or week-05/copperline-coffee)
holds:
  parts.csv              a part ID, description, stock on hand, supplier
  inbound.csv            a PO number, part ID, supplier, quantity, days until it arrives
  bill-of-materials.csv  a product, part ID, how many of the part one product uses
  orders.csv             an order ID, customer, contact email, product, quantity,
                         ship day (days from today), late penalty (yes/no)
  suppliers.csv          a supplier, contact name, contact email, part ID
  supplier-emails/       sample supplier emails (.eml)
  prompts/               the specialists' system prompts

Companies name their columns differently (Brookfield: model, qty, qty_per_bike,
ship_in_days; Copperline: product, units, per_unit, ship_by_day), so each file's
header row is matched to the fields above:
  1. A header that is exactly the field's name wins.
  2. Otherwise each header is split into words (ship_by_day -> ship, by, day) and
     scored by the words that suggest the field; a word that rules it out (e.g.
     "day" for a quantity) disqualifies it.
  3. The column's values must fit: whole numbers for quantities and days, text
     for names, an @ in emails.
  4. The product column in orders.csv also scores by how many of its values are
     products in bill-of-materials.csv.
Fields are assigned best score first, one column each. A required field with no
column, or two columns tied for it, is an error that shows the header row.
Rows come back keyed by the field names, whatever the file calls them.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent             # week-05/
DEFAULT_ORG = HERE / "brookfield-bikes"

CSV_FILES = ["parts.csv", "inbound.csv", "bill-of-materials.csv", "orders.csv",
             "suppliers.csv"]
PROMPT_NAMES = ["analyst", "supplier-writer", "customer-writer", "reviewer", "orchestrator"]


class DataError(ValueError):
    pass


@dataclass(frozen=True)
class Spec:
    words: dict[str, float]          # word -> weight
    kind: str = "any"                # any | int | text | email
    avoid: frozenset[str] = frozenset()
    required: bool = True
    label: str = ""                  # how the field is described in messages


def spec(words, kind="any", avoid=(), required=True, label=""):
    return Spec(dict(words), kind, frozenset(avoid), required, label)


PART_ID = spec({"part": 3, "id": 2, "component": 2, "number": 1, "no": 1, "sku": 1},
               avoid={"description", "desc", "supplier", "vendor", "hand", "stock",
                      "product", "model", "qty", "quantity", "per"}, label="part ID")
SUPPLIER = spec({"supplier": 3, "vendor": 3, "source": 1},
                kind="text", avoid={"email", "mail", "contact", "id"}, label="supplier")
PRODUCT = spec({"product": 3, "model": 3, "item": 2, "machine": 2, "bike": 2,
                "sku": 1, "name": 1, "finished": 1},
               kind="text", avoid={"part", "component", "customer", "client", "supplier"},
               label="product")
EMAIL = spec({"email": 3, "mail": 2, "contact": 1}, kind="email", label="contact email")

FIELDS: dict[str, dict[str, Spec]] = {
    "parts.csv": {
        "part_id": PART_ID,
        "description": spec({"description": 3, "desc": 3, "name": 2, "title": 1},
                            kind="text", avoid={"supplier", "vendor"}, label="description"),
        "on_hand": spec({"hand": 3, "onhand": 3, "stock": 3, "inventory": 3,
                         "available": 2, "qty": 1, "quantity": 1},
                        kind="int", label="stock on hand"),
        "supplier": SUPPLIER,
    },
    "inbound.csv": {
        "po_number": spec({"po": 3, "purchase": 2, "order": 1, "number": 1, "ref": 1},
                          avoid={"day", "date", "qty", "quantity"}, label="PO number"),
        "part_id": PART_ID,
        "supplier": SUPPLIER,
        "qty": spec({"qty": 3, "quantity": 3, "unit": 2, "count": 2, "amount": 2,
                     "piece": 2}, kind="int", avoid={"day", "date", "po"},
                    label="quantity arriving"),
        "arrives_in_days": spec({"arrive": 3, "arrival": 3, "eta": 3, "day": 2, "due": 2,
                                 "deliver": 2, "delivery": 2, "lead": 1},
                                kind="int", label="days until it arrives"),
    },
    "bill-of-materials.csv": {
        "product": PRODUCT,
        "part_id": PART_ID,
        "per_unit": spec({"per": 3, "each": 2, "usage": 2, "qty": 2, "quantity": 2,
                          "unit": 1, "count": 1, "required": 1, "needed": 1},
                         kind="int", label="parts per unit"),
    },
    "orders.csv": {
        "order_id": spec({"order": 2, "id": 2, "number": 1, "no": 1, "ref": 1},
                         avoid={"customer", "client", "email", "mail", "product", "model",
                                "qty", "quantity", "day", "date"}, label="order ID"),
        "customer": spec({"customer": 3, "client": 3, "account": 2, "buyer": 2,
                          "company": 1, "name": 1},
                         kind="text", avoid={"email", "mail", "id", "phone"},
                         label="customer"),
        "contact_email": spec(EMAIL.words, kind="email", required=False,
                              label="contact email"),
        "product": PRODUCT,
        "qty": spec({"qty": 3, "quantity": 3, "unit": 2, "count": 2, "piece": 2,
                     "amount": 1, "ordered": 1, "volume": 1},
                    kind="int", avoid={"day", "date", "penalty", "per", "id"},
                    label="quantity ordered"),
        "ship_day": spec({"ship": 3, "day": 2, "due": 2, "deliver": 2, "delivery": 2,
                          "date": 1, "by": 1, "promise": 1},
                         kind="int", avoid={"penalty", "late"}, label="ship day"),
        "late_penalty": spec({"penalty": 3, "late": 2, "liquidated": 2, "sla": 1,
                              "fine": 1}, label="late penalty"),
    },
    "suppliers.csv": {
        "supplier": SUPPLIER,
        "contact_name": spec({"contact": 2, "name": 2, "person": 2, "rep": 1},
                             kind="text", avoid={"email", "mail", "phone"},
                             label="contact name"),
        "contact_email": EMAIL,
        "part_id": spec(PART_ID.words, avoid=PART_ID.avoid, required=False,
                        label="part ID"),
    },
}


# --------------------------------------------------------------------------
# Matching a header row to the fields
# --------------------------------------------------------------------------

def words_of(header: str) -> set[str]:
    """'ship_by_day' -> {ship, by, day}; 'qtyPerBike' -> {qty, per, bike}; plurals cut."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", header)
    out = set()
    for w in re.split(r"[^a-z0-9]+", spaced.lower()):
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w:
            out.add(w)
    return out


def is_int(value: str) -> bool:
    return re.fullmatch(r"[+-]?\d+", value.replace(",", "")) is not None


def fits(kind: str, values: list[str]) -> bool:
    values = [v for v in values if v]
    if not values or kind == "any":
        return True
    if kind == "int":
        return all(is_int(v) for v in values)
    if kind == "text":
        return not all(is_int(v) for v in values)
    if kind == "email":
        return all("@" in v for v in values)
    return True


def score(field: str, s: Spec, header: str) -> float:
    norm = re.sub(r"[^a-z0-9]+", "_", header.lower()).strip("_")
    if norm == field:
        return 100.0
    words = words_of(header)
    if words & s.avoid:
        return 0.0
    return float(sum(s.words.get(w, 0) for w in words))


def match_columns(filename: str, header: list[str], rows: list[dict[str, str]],
                  products: set[str] | None = None) -> dict[str, str]:
    """Return {field: header} for one file, or raise DataError."""
    specs = FIELDS[filename]
    candidates = []                                    # (score, field, header)
    for field, s in specs.items():
        for h in header:
            points = score(field, s, h)
            values = [r.get(h, "") for r in rows]
            if field == "product" and products and filename == "orders.csv":
                filled = [v for v in values if v]
                if filled:
                    points += 10 * sum(v.lower() in products for v in filled) / len(filled)
            if points > 0 and fits(s.kind, values):
                candidates.append((points, field, h))
    candidates.sort(key=lambda c: -c[0])

    mapping: dict[str, str] = {}
    used: set[str] = set()
    for points, field, h in candidates:
        if field in mapping or h in used:
            continue
        rivals = [c for c in candidates if c[1] == field and c[2] not in used
                  and c[2] != h and c[0] == points]
        if rivals:
            raise DataError(
                f"{filename}: can't tell which column holds the {specs[field].label}: "
                + " or ".join(repr(x) for x in [h] + [c[2] for c in rivals])
                + f". Header row: {', '.join(header)}")
        mapping[field] = h
        used.add(h)

    missing = [specs[f].label for f, s in specs.items() if s.required and f not in mapping]
    if missing:
        raise DataError(f"{filename}: found no column for the {', '.join(missing)}. "
                        f"Header row: {', '.join(header)}")
    return mapping


# --------------------------------------------------------------------------
# A company folder
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Org:
    path: Path                                       # absolute

    @property
    def name(self) -> str:
        return self.path.name

    def _raw(self, filename: str) -> tuple[list[str], list[dict[str, str]]]:
        path = self.path / filename
        try:
            with path.open(newline="", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                header = [(h or "").strip() for h in reader.fieldnames or []]
                rows = [{(k or "").strip(): (v or "").strip() for k, v in row.items()
                         if k is not None}
                        for row in reader if any((v or "").strip() for v in row.values()
                                                 if isinstance(v, str))]
        except OSError as exc:
            raise DataError(f"cannot read {path}: {exc.strerror}") from exc
        return header, rows

    def _products(self) -> set[str]:
        header, rows = self._raw("bill-of-materials.csv")
        col = match_columns("bill-of-materials.csv", header, rows)["product"]
        return {r[col].lower() for r in rows if r.get(col)}

    def columns(self, filename: str) -> dict[str, str]:
        """{field: the file's own column name}."""
        header, rows = self._raw(filename)
        products = self._products() if filename == "orders.csv" else None
        return match_columns(filename, header, rows, products)

    def rows(self, filename: str) -> list[dict[str, str]]:
        """The file's rows, keyed by field name (fields with no column are '')."""
        header, rows = self._raw(filename)
        products = self._products() if filename == "orders.csv" else None
        mapping = match_columns(filename, header, rows, products)
        return [{field: row.get(mapping.get(field, ""), "") for field in FIELDS[filename]}
                for row in rows]

    def column_report(self) -> str:
        """The columns found for the fields that differ most between companies."""
        bom = self.columns("bill-of-materials.csv")
        orders = self.columns("orders.csv")
        return (f"  bill-of-materials.csv: product = {bom['product']}, "
                f"parts per unit = {bom['per_unit']}\n"
                f"  orders.csv: product = {orders['product']}, quantity = {orders['qty']}, "
                f"ship day = {orders['ship_day']}")


def resolve_org(value: str | None) -> Org:
    """A company folder from a path, or a folder name under week-05/; default Brookfield."""
    if not value:
        path = DEFAULT_ORG
    else:
        path = Path(value).expanduser()
        if not path.is_dir() and (HERE / value).is_dir():
            path = HERE / value
        path = path.resolve()
    if not path.is_dir():
        raise DataError(f"company folder not found: {value}")
    missing = [n for n in CSV_FILES if not (path / n).is_file()]
    missing += [f"prompts/{n}.txt" for n in PROMPT_NAMES
                if not (path / "prompts" / f"{n}.txt").is_file()]
    if missing:
        raise DataError(f"{path} is missing: {', '.join(missing)}")
    org = Org(path)
    for filename in CSV_FILES:                       # fail early on a header we can't read
        org.columns(filename)
    return org
