"""Extraction schemas: the structured shape each document type must produce.

A schema is a list of typed fields with aliases (labels as they appear in
real documents). The same definitions drive the Gemini structured-output
prompt/response schema and the validation rules, so they can never drift
apart. Users may also supply custom fields per request; those are merged
into (or replace) a built-in schema via :func:`resolve_schema`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field as dc_field

FIELD_TYPES = ("string", "number", "date", "currency")
_FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    type: str  # "string" | "number" | "date" | "currency"
    required: bool = False
    aliases: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    unit: str | None = None  # e.g. "bps", "%", "x" for multiplier-aware fields
    description: str = ""


@dataclass(frozen=True)
class ExtractionSchema:
    id: str
    title: str
    description: str
    fields: tuple[Field, ...] = dc_field(default_factory=tuple)

    def field(self, name: str) -> Field | None:
        return next((f for f in self.fields if f.name == name), None)

    @property
    def signature(self) -> str:
        """Stable cache signature covering id + field definitions."""
        parts = ",".join(f"{f.name}:{f.type}:{int(f.required)}" for f in self.fields)
        return f"{self.id}[{parts}]"

    def response_schema(self) -> dict:
        """Gemini structured-output schema (OpenAPI subset).

        ``value`` is always a string (raw, as written in the document,
        e.g. "4.5x" / "450 bps") so the deterministic normalization layer
        — not the model — owns numeric conversion. Null when absent.
        """
        entry = {
            "type": "OBJECT",
            "properties": {
                "value": {"type": "STRING", "nullable": True},
                "confidence": {"type": "NUMBER"},
                "source_snippet": {"type": "STRING", "nullable": True},
            },
            "required": ["value", "confidence", "source_snippet"],
        }
        return {
            "type": "OBJECT",
            "properties": {f.name: entry for f in self.fields},
            "required": [f.name for f in self.fields],
        }

    def to_public_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "fields": [
                {
                    "name": f.name,
                    "label": f.label,
                    "type": f.type,
                    "required": f.required,
                    "unit": f.unit,
                    "description": f.description,
                }
                for f in self.fields
            ],
        }


SCHEMAS: dict[str, ExtractionSchema] = {
    s.id: s
    for s in (
        ExtractionSchema(
            id="private_markets_holding",
            title="Private Markets Holding Statement",
            description=(
                "Holding-level datapoints from a private-markets statement: "
                "principal, spread, interest rate and multiplier-aware values."
            ),
            fields=(
                Field("fund_name", "Fund Name", "string", True, ("Fund", "Vehicle")),
                Field("borrower", "Borrower", "string", True, ("Company", "Issuer", "Obligor")),
                Field("instrument", "Instrument", "string", False, ("Facility Type", "Loan Type")),
                Field("currency", "Currency", "currency", True, ("Ccy",)),
                Field("principal_amount", "Principal Amount", "number", True,
                      ("Principal", "Outstanding Principal", "Par Amount"), minimum=0),
                Field("spread_bps", "Spread", "number", True,
                      ("Spread (bps)", "Margin"), minimum=0, maximum=5000, unit="bps",
                      description="Credit spread over the reference rate, in basis points."),
                Field("interest_rate_pct", "Interest Rate", "number", True,
                      ("All-in Rate", "Coupon", "Rate"), minimum=0, maximum=100, unit="%",
                      description="All-in interest rate as a percentage."),
                Field("leverage_multiple", "Leverage Multiple", "number", False,
                      ("Leverage", "Debt / EBITDA", "Multiple"), minimum=0, maximum=30, unit="x",
                      description="Multiplier-aware field: '4.5x' normalizes to 4.5."),
                Field("valuation_date", "Valuation Date", "date", True, ("As of", "Statement Date")),
                Field("maturity_date", "Maturity Date", "date", False, ("Maturity",)),
            ),
        ),
        ExtractionSchema(
            id="invoice",
            title="Invoice",
            description="Vendor invoice with line totals that must reconcile: total = subtotal + tax.",
            fields=(
                Field("invoice_number", "Invoice Number", "string", True, ("Invoice No", "Invoice #")),
                Field("vendor", "Vendor", "string", True, ("Seller", "From", "Supplier")),
                Field("currency", "Currency", "currency", True, ("Ccy",)),
                Field("invoice_date", "Invoice Date", "date", True, ("Date", "Issued")),
                Field("due_date", "Due Date", "date", False, ("Payment Due",)),
                Field("subtotal", "Subtotal", "number", True, ("Sub Total", "Net Amount"), minimum=0),
                Field("tax_amount", "Tax", "number", True, ("Tax Amount", "GST", "VAT"), minimum=0),
                Field("total_amount", "Total", "number", True,
                      ("Total Amount", "Amount Due", "Grand Total"), minimum=0),
            ),
        ),
        ExtractionSchema(
            id="loan_term_sheet",
            title="Loan Term Sheet",
            description="Key commercial terms from a loan term sheet.",
            fields=(
                Field("borrower", "Borrower", "string", True, ("Company",)),
                Field("lender", "Lender", "string", True, ("Arranger", "Bank")),
                Field("currency", "Currency", "currency", True, ("Ccy",)),
                Field("facility_amount", "Facility Amount", "number", True,
                      ("Facility", "Loan Amount", "Commitment"), minimum=0),
                Field("spread_bps", "Spread", "number", False,
                      ("Spread (bps)", "Margin"), minimum=0, maximum=5000, unit="bps"),
                Field("interest_rate_pct", "Interest Rate", "number", True,
                      ("All-in Rate", "Rate"), minimum=0, maximum=100, unit="%"),
                Field("tenor_months", "Tenor (months)", "number", False,
                      ("Tenor", "Term (months)"), minimum=1, maximum=600, unit="months"),
                Field("leverage_multiple", "Leverage Multiple", "number", False,
                      ("Leverage", "Multiple"), minimum=0, maximum=30, unit="x"),
                Field("maturity_date", "Maturity Date", "date", False, ("Maturity",)),
            ),
        ),
    )
}


def get_schema(schema_id: str) -> ExtractionSchema | None:
    return SCHEMAS.get(schema_id)


class SchemaError(ValueError):
    """Raised for an unknown schema_id or invalid custom field definition."""


def _custom_field(spec: dict) -> Field:
    if not isinstance(spec, dict):
        raise SchemaError("Each custom field must be an object.")
    name = str(spec.get("name") or "").strip().lower()
    if not _FIELD_NAME_RE.match(name):
        raise SchemaError(
            f"Invalid custom field name {name!r}: use lowercase letters, "
            "digits and underscores, starting with a letter."
        )
    ftype = str(spec.get("type") or "string").strip().lower()
    if ftype not in FIELD_TYPES:
        raise SchemaError(
            f"Invalid type {ftype!r} for field '{name}'. "
            f"Allowed: {', '.join(FIELD_TYPES)}."
        )
    label = str(spec.get("label") or name.replace("_", " ").title()).strip()
    aliases = spec.get("aliases") or ()
    if isinstance(aliases, str):
        aliases = (aliases,)
    return Field(
        name=name,
        label=label,
        type=ftype,
        required=bool(spec.get("required", False)),
        aliases=tuple(str(a) for a in aliases),
        minimum=spec.get("minimum"),
        maximum=spec.get("maximum"),
        unit=spec.get("unit"),
        description=str(spec.get("description") or ""),
    )


def resolve_schema(
    schema_id: str | None,
    custom_fields: list[dict] | None = None,
) -> ExtractionSchema:
    """Resolve a built-in schema, optionally extended with custom fields.

    - ``schema_id`` only            -> the built-in schema.
    - ``custom_fields`` only (or ``schema_id="custom"``) -> ad-hoc schema.
    - both                          -> built-in fields plus custom fields;
                                       a custom field with an existing name
                                       overrides the built-in definition.
    """
    custom = [_custom_field(spec) for spec in (custom_fields or [])]
    if len(custom) > 50:
        raise SchemaError("At most 50 custom fields per request.")

    if not schema_id or schema_id == "custom":
        if not custom:
            raise SchemaError(
                "Provide schema_id (see GET /schemas) or custom_fields."
            )
        return ExtractionSchema(
            id="custom",
            title="Custom Schema",
            description="User-defined extraction fields.",
            fields=tuple(custom),
        )

    base = SCHEMAS.get(schema_id)
    if base is None:
        raise SchemaError(
            f"Unknown schema_id '{schema_id}'. Available: {sorted(SCHEMAS)} "
            "or 'custom' with custom_fields."
        )
    if not custom:
        return base
    merged = {f.name: f for f in base.fields}
    for f in custom:
        merged[f.name] = f
    return ExtractionSchema(
        id=base.id,
        title=base.title,
        description=base.description,
        fields=tuple(merged.values()),
    )
