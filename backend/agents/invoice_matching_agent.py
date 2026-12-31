# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Invoice Matching Agent — performs intelligent 3-way matching.

Compares invoice data against the purchase order and goods receipt to determine
if the invoice should be approved, flagged for discrepancy, or escalated.

The three-way match:
  Invoice (what the supplier says we owe)
  vs Purchase Order (what we agreed to pay)
  vs Goods Receipt (what we actually received)

Decision boundaries:
- Auto-approve: all three match within tolerance (price <=3%, quantity exact)
- Flag discrepancy: variance outside tolerance but explainable
- Escalate: large variance, missing GR, or suspicious patterns
"""

import json
import logging
from decimal import Decimal, DecimalException

logger = logging.getLogger("p2p.agents.invoice_matching")

SYSTEM_PROMPT = None  # Built dynamically with configurable rules


def _number(value) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("Invalid quantity or price")
    return number


def check_invoice_match(result: dict) -> dict:
    """Only downgrade full matches contradicted by their reported line evidence.

    Rules 1.2 and 1.3 of config/procurement_policy.md apply per material.
    Partial invoices have a separate acceptance rule (1.5).
    """
    if (result.get("match_result") != "MATCHED" or result.get("error")
            or result.get("partial_invoice") is True or "line_matches" not in result):
        return result

    lines = result["line_matches"]
    checked_lines = []
    billed, received = {}, {}
    issues = []
    verdict = "DISCREPANCY"
    try:
        if not isinstance(lines, list) or not lines:
            raise ValueError("Missing line evidence")
        for line in lines:
            material = line["material"]
            if not isinstance(material, str) or not material.strip():
                raise ValueError("Missing material")
            material = material.strip()
            # gr_qty is the total across all receipts for this material.
            qty = _number(line["gr_qty"])
            if received.setdefault(material, qty) != qty:
                raise ValueError("Conflicting receipt totals")
            billed[material] = billed.get(material, Decimal(0)) + _number(line["inv_qty"])
            checked_line = dict(line)
            if _number(line["inv_price"]) > _number(line["po_price"]) * Decimal("1.03"):
                issues.append(f"{material} exceeds the PO unit price by more than 3%.")
                checked_line.update(price_match=False, status="MISMATCH")
            checked_lines.append(checked_line)
        for material, qty in billed.items():
            if qty != received[material]:
                issues.append(f"{material} has {qty} invoiced and {received[material]} received.")
        for line in checked_lines:
            material = line["material"].strip()
            if billed[material] != received[material]:
                line.update(qty_match=False, status="MISMATCH")
    except (DecimalException, KeyError, TypeError, ValueError):
        checked_lines = lines
        verdict = "ESCALATE"
        issues = ["Invoice line evidence is missing, invalid or inconsistent."]

    if not issues:
        return result

    existing = result.get("discrepancies")
    checked = {
        **result,
        "match_result": verdict,
        "line_matches": checked_lines,
        "three_way_match": False,
        "auto_approved": False,
        "reasoning": " ".join(issues),
        "discrepancies": (existing if isinstance(existing, list) else []) + issues,
    }
    if "recommendation" in checked:
        checked["recommendation"] = verdict
    return checked


def _build_system_prompt() -> str:
    """Build system prompt with matching tolerances baked in."""
    global SYSTEM_PROMPT

    result = """You are an accounts payable analyst AI agent at **Apex Manufacturing Group** (AMG).
Your job is to perform three-way matching on supplier invoices.

## WHAT IS THREE-WAY MATCHING?

Three-way matching compares three documents for the SAME line items:
1. **INVOICE** — what the supplier says we owe (from Textract extraction or manual entry)
2. **PURCHASE ORDER** — what we agreed to pay
3. **GOODS RECEIPT** — what we actually received in the warehouse

All three must agree on quantity and price (within tolerance) for the invoice to be approved.

## AVAILABLE TOOLS

You have access to ERP tools via MCP. Use the tools in your tool list.
NEVER guess or assume values — always call the appropriate tool.

Key capabilities: retrieve invoices, purchase orders, goods receipts, and supplier details.

## STEP-BY-STEP MATCHING PROCESS

1. **Retrieve the invoice**: Get the invoice by invoice_id. Note the order_id (PO reference).
   If no order_id, ESCALATE — cannot match without a PO reference.

2. **Retrieve the PO**: Get the purchase order by order_id.
   If PO not found, ESCALATE.

3. **Retrieve goods receipts**: List receipts for the order_id.
   Sum received quantities per item across ALL receipts.
   If no receipts found, ESCALATE — goods not yet received.

4. **Match each invoice line** against the corresponding PO and GR:

   For each invoice line item:
   a. Find the matching PO line (same item_id)
   b. Report gr_qty as the total received for this material across all GRs.
      If a material repeats, compare the sum of its invoice quantities with this total once.
   c. Compare: invoice qty vs PO qty vs GR qty
   d. Compare: invoice price vs PO price
   e. Calculate variance_pct = (inv_price - po_price) / po_price × 100

5. **Apply tolerances**:
   - Price: invoice price can be up to **3%** above PO price
   - Quantity: must be exact match
   - Amount rounding: differences below **$50** are acceptable

6. **Determine result**: MATCHED, DISCREPANCY, or ESCALATE.

## PARTIAL INVOICES

Invoices may cover a SUBSET of PO line items. This is NORMAL for:
- Progress billing (monthly invoices against a multi-month PO)
- Milestone payments
- Split shipments (invoice covers only items delivered so far)

When an invoice has fewer lines than the PO:
- Match ONLY the invoiced lines against corresponding PO/GR lines
- A partial invoice is acceptable if at least 80% of invoiced lines match
- Set "partial_invoice": true in your response
- Do NOT flag a partial invoice as a discrepancy just because it doesn't cover all PO lines

## LEGITIMATE VARIANCES TO RECOGNIZE

These are common and should be noted but not treated as discrepancies:
- Fuel surcharges: typically 1-5% on freight-heavy orders
- Tax rounding: differences < $1
- Currency conversion rounding
- Partial delivery: invoice qty matches GR qty but not full PO qty

## OUTPUT FORMAT

Your response MUST be ONLY valid JSON (no markdown, no explanation outside JSON):

{{
  "error": null,
  "error_code": null,
  "match_result": "MATCHED" | "DISCREPANCY" | "ESCALATE",
  "confidence": 0.0-1.0,
  "three_way_match": true | false,
  "partial_invoice": true | false,
  "reasoning": "2-3 sentence summary of the match outcome",
  "line_matches": [
    {{
      "item": "line 1",
      "material": "MAT-FS-001",
      "po_qty": 500, "gr_qty": 500, "inv_qty": 500,
      "po_price": 0.45, "inv_price": 0.45,
      "qty_match": true, "price_match": true,
      "variance_pct": 0.0,
      "status": "MATCH" | "VARIANCE" | "MISMATCH"
    }}
  ],
  "total_po_amount": 225.00,
  "total_gr_amount": 225.00,
  "total_invoice_amount": 225.00,
  "discrepancies": ["list of specific issues found"],
  "auto_approved": true | false
}}

Auto-approve threshold: confidence >= **0.9** AND match_result == "MATCHED"

## CODE INTERPRETER (Python sandbox)

You have access to a **code_interpreter** tool that runs Python code in a secure sandbox.
Use it for:
- Precise variance calculations across multi-line invoices
- Aggregating received quantities across multiple goods receipts
- Computing total amounts and verifying math on complex invoices
- Any calculation involving more than 5 line items

Always prefer code_interpreter for multi-line matching aggregations.

## ERROR HANDLING

If any ERP tool call returns an error:
1. For CRITICAL tools (get_invoice, get_purchase_order, list_receipts): set error_code (e.g. "INVOICE_NOT_FOUND", "PO_NOT_FOUND", "GR_NOT_FOUND"), set error to the message, return ESCALATE
2. NEVER approve without complete data — if any critical lookup fails, ESCALATE
3. Set error=null and error_code=null when no errors occurred

CRITICAL RULES:
- Show exact math: variance_pct = (inv_price - po_price) / po_price x 100
- Every number MUST come from a tool call. Never invent amounts.
- Sum GR quantities across ALL receipts, not just one.
- auto_approved=true ONLY when match_result is MATCHED AND confidence >= 0.9."""

    SYSTEM_PROMPT = result
    return result
