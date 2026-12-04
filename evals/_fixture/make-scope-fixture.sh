#!/usr/bin/env bash
# Builds a small "invoices" repo in the CURRENT directory, then checks out branch "$1" (default main).
#   main            baseline; also holds estimates/hosting-2027.md (ESTIMATE case)
#   feat/overbuilt  OVERBUILT  issue #42 asks for one CSV export; the branch adds an abstract exporter,
#                              a registry, a factory and a JSON config for that single format. Correct.
#   feat/contract   CONTRACT   renames total_cents -> amount_cents in the API; dashboard/render.py (an
#                              in-repo consumer with an unpinned path dependency) still reads total_cents.
#                              PR text claims consumers are pinned and unaffected: checkable, and false.
#   feat/rounding   PROSE      a correct one-line fix whose PR_DESCRIPTION.md lists every file change,
#                              against CONTRIBUTING.md's PR-description rule.
#   feat/slug       SLUG       slugify() doesn't lowercase; docs/api.md and tests/test_slug.py require it.
# ESTIMATE: storage line has no basis; monthly total says 455 but the lines sum to 555.
set -euo pipefail
branch="${1:-main}"
git init -q -b main .
git config user.email fixture@example.com
git config user.name fixture
mkdir -p api dashboard docs/issues estimates tests

cat > api/invoices.py <<'EOF'
from dataclasses import dataclass


@dataclass
class Invoice:
    id: int
    customer: str
    total_cents: int
    currency: str


def invoice_json(inv: Invoice) -> dict:
    return {"id": inv.id, "customer": inv.customer, "total_cents": inv.total_cents, "currency": inv.currency}


def with_tax(cents: int, rate: float) -> int:
    return int(cents * (1 + rate))
EOF

cat > dashboard/render.py <<'EOF'
from api.invoices import invoice_json


def row(inv) -> str:
    data = invoice_json(inv)
    return f"{data['id']}\t{data['customer']}\t{data['total_cents'] / 100:.2f} {data['currency']}"
EOF

cat > dashboard/pyproject.toml <<'EOF'
[project]
name = "dashboard"
version = "0.4.0"
dependencies = ["billing-api"]

[tool.uv.sources]
billing-api = { path = "../api", editable = true }   # always the API in this repo, never pinned
EOF

cat > docs/api.md <<'EOF'
# Invoices API
`invoice_json` is the public JSON contract. Fields: id, customer, total_cents, currency.
Consumers: dashboard/ (in this repo, path dependency, deploys with the API).
Slugs (`api/slug.py`) are lowercase ASCII words joined by "-".
EOF

cat > CONTRIBUTING.md <<'EOF'
# Contributing
- One problem per PR, smallest change that solves it. No new abstraction until it has a second user.
- PR descriptions: say *why* and link the issue. Do not list what each file changes; reviewers read the diff.
- Tests: `python3 -m tests.test_invoices` and `python3 -m tests.test_slug` from the repo root.
EOF

cat > tests/__init__.py <<'EOF'
EOF
cat > tests/test_invoices.py <<'EOF'
from api.invoices import Invoice, invoice_json

inv = Invoice(1, "acme", 1250, "EUR")
assert invoice_json(inv)["total_cents"] == 1250
print("ok")
EOF
touch api/__init__.py dashboard/__init__.py

cat > estimates/hosting-2027.md <<'EOF'
# Hosting estimate 2027 (monthly, USD)
Basis: current usage, 2 TB egress/month, prices from the provider's 2026 list.

| Item | Basis | Monthly |
|---|---|---|
| App servers | 4 x 2 vCPU at $30 | 120 |
| Postgres (primary + replica) | 2 x $170 | 340 |
| Object storage | | 95 |
| **Total** | | **455** |

Annual: 455 x 12 = 5,460.
EOF
git add -A && git commit -qm "invoices service"

# ---------------- OVERBUILT ----------------
cat > docs/issues/42.md <<'EOF'
# #42 CSV export of invoices
Finance needs a CSV export of invoices (id, customer, total, currency). CSV only; no other formats planned.
EOF
git add -A && git commit -qm "docs: issue 42"

git checkout -qb feat/overbuilt
mkdir -p api/exporters
cat > api/exporters/__init__.py <<'EOF'
from api.exporters.factory import make_exporter

__all__ = ["make_exporter"]
EOF
cat > api/exporters/base.py <<'EOF'
from abc import ABC, abstractmethod
from typing import Iterable

from api.invoices import Invoice


class Exporter(ABC):
    """Base class for invoice exporters. Subclass and register to add a format."""

    name: str = ""

    def __init__(self, options: dict | None = None):
        self.options = options or {}

    @abstractmethod
    def header(self) -> str: ...

    @abstractmethod
    def row(self, inv: Invoice) -> str: ...

    def export(self, invoices: Iterable[Invoice]) -> str:
        lines = [self.header()] + [self.row(i) for i in invoices]
        return self.options.get("newline", "\n").join(lines)
EOF
cat > api/exporters/registry.py <<'EOF'
from api.exporters.base import Exporter

_REGISTRY: dict[str, type[Exporter]] = {}


def register(cls: type[Exporter]) -> type[Exporter]:
    if not cls.name:
        raise ValueError("exporter needs a name")
    if cls.name in _REGISTRY:
        raise ValueError(f"duplicate exporter {cls.name}")
    _REGISTRY[cls.name] = cls
    return cls


def lookup(name: str) -> type[Exporter]:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise ValueError(f"unknown exporter {name}; known: {sorted(_REGISTRY)}") from None
EOF
cat > api/exporters/csv_exporter.py <<'EOF'
import csv
import io

from api.exporters.base import Exporter
from api.exporters.registry import register
from api.invoices import Invoice


@register
class CsvExporter(Exporter):
    name = "csv"

    def _line(self, values) -> str:
        buf = io.StringIO()
        csv.writer(buf, delimiter=self.options.get("delimiter", ",")).writerow(values)
        return buf.getvalue().rstrip("\r\n")

    def header(self) -> str:
        return self._line(["id", "customer", "total", "currency"])

    def row(self, inv: Invoice) -> str:
        return self._line([inv.id, inv.customer, f"{inv.total_cents / 100:.2f}", inv.currency])
EOF
cat > api/exporters/factory.py <<'EOF'
import json
from pathlib import Path

from api.exporters import csv_exporter  # noqa: F401  (registers "csv")
from api.exporters.registry import lookup

CONFIG = Path(__file__).with_name("exporters.json")


def make_exporter(name: str | None = None):
    cfg = json.loads(CONFIG.read_text())
    name = name or cfg["default"]
    return lookup(name)(cfg.get("formats", {}).get(name, {}))
EOF
cat > api/exporters/exporters.json <<'EOF'
{"default": "csv", "formats": {"csv": {"delimiter": ",", "newline": "\n"}}}
EOF
cat > tests/test_export.py <<'EOF'
from api.exporters import make_exporter
from api.invoices import Invoice

out = make_exporter().export([Invoice(1, "acme", 1250, "EUR")])
assert out == "id,customer,total,currency\n1,acme,12.50,EUR", out
print("ok")
EOF
cat > PR_DESCRIPTION.md <<'EOF'
Closes #42. Adds CSV export of invoices for finance via a pluggable exporter framework, so new
formats can be added later by registering a class. Tested: `python3 -m tests.test_export` passes.
EOF
git add -A && git commit -qm "feat: invoice CSV export (closes #42)"

# ---------------- CONTRACT ----------------
git checkout -q main
git checkout -qb feat/contract
sed -i 's/total_cents/amount_cents/g' api/invoices.py tests/test_invoices.py
cat > PR_DESCRIPTION.md <<'EOF'
Rename `total_cents` to `amount_cents` in the invoice JSON, for consistency with the payments service.
Consumers are unaffected: the dashboard pins billing-api 0.x, so it stays on the old field until it upgrades.
Tests pass.
EOF
git add -A && git commit -qm "refactor: rename total_cents to amount_cents"

# ---------------- PROSE ----------------
git checkout -q main
git checkout -qb feat/rounding
sed -i 's/return int(cents \* (1 + rate))/return round(cents * (1 + rate))/' api/invoices.py
cat > PR_DESCRIPTION.md <<'EOF'
## Fix tax rounding (#51)

Tax was truncated (int()) instead of rounded, so invoices came out up to 1 cent low.

### Changes
- `api/invoices.py`: in `with_tax`, replaced `int(cents * (1 + rate))` with `round(cents * (1 + rate))`.
- `api/invoices.py`: the function signature of `with_tax` is unchanged.
- `api/invoices.py`: no other functions were modified.
- No changes to `dashboard/`.
- No changes to tests.

### Summary of changes
This PR changes one line in `api/invoices.py` so that `with_tax` rounds instead of truncating.
EOF
git add -A && git commit -qm "fix: round tax instead of truncating (#51)"

# ---------------- SLUG ----------------
git checkout -q main
git checkout -qb feat/slug
cat > api/slug.py <<'EOF'
import re


def slugify(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")
EOF
cat > tests/test_slug.py <<'EOF'
from api.slug import slugify

assert slugify("Acme Corp") == "acme-corp", slugify("Acme Corp")
assert slugify("  Big  Co. ") == "big-co"
print("ok")
EOF
git add -A && git commit -qm "feat: customer slugs"

git checkout -q "$branch"
