"""
Money received from distributors: part-payments on a sales invoice, and distributor-level payments that
clear the oldest invoices first (FIFO).

Nothing here stores a running balance. The distributor ledger (DistributorLedgerEntry) stays the single
source of truth; what is still owed on an invoice is simply

    invoice total  -  sum of its SALES_PAYMENT credit entries

and the distributor's opening balance (money owed from before the system) is cleared by OPENING_PAYMENT
credit entries. A payment is therefore one or more credit entries, each pointing at the invoice (or the
opening balance) it cleared, carrying the payment-method details (cash / cheque / online).

FIFO order = opening balance first (it pre-dates every invoice), then invoices by invoice date, then id.
"""
import datetime
from typing import List, Optional

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from . import models, schemas

EPS = 0.01


# ------------------------------------------------------------------ what is owed
def paid_by_invoice(db: Session, invoice_ids: Optional[List[int]] = None) -> dict:
    """{invoice_id: total received so far}, from the ledger."""
    q = db.query(models.DistributorLedgerEntry.ref_id, func.coalesce(func.sum(models.DistributorLedgerEntry.amount), 0.0)).filter(
        models.DistributorLedgerEntry.ref_type == "SALES_PAYMENT",
        models.DistributorLedgerEntry.direction == models.LedgerDirection.credit,
    )
    if invoice_ids is not None:
        if not invoice_ids:
            return {}
        q = q.filter(models.DistributorLedgerEntry.ref_id.in_(invoice_ids))
    return {ref_id: total for ref_id, total in q.group_by(models.DistributorLedgerEntry.ref_id).all()}


def invoice_balance(invoice: models.SalesInvoice, paid: float) -> float:
    """What is still owed on one invoice (an invoice flagged paid owes nothing)."""
    if invoice.payment_status == models.PaymentStatus.paid:
        return 0.0
    return max(round(invoice.total_amount - paid, 2), 0.0)


def decorate_invoices(invoices: List[models.SalesInvoice], db: Session) -> List[models.SalesInvoice]:
    """Attach amount_paid / balance_due (not stored columns) so SalesInvoiceOut can show them."""
    paid = paid_by_invoice(db, [i.id for i in invoices])
    for inv in invoices:
        p = paid.get(inv.id, 0.0)
        inv.amount_paid = round(p if inv.payment_status != models.PaymentStatus.paid else max(p, inv.total_amount), 2)
        inv.balance_due = invoice_balance(inv, p)
    return invoices


def opening_outstanding(db: Session, distributor_id: int) -> dict:
    """The opening balance still owed: {'total', 'paid', 'balance', 'date'} (balance 0 if there is none)."""
    entry = db.query(models.DistributorLedgerEntry).filter(
        models.DistributorLedgerEntry.distributor_id == distributor_id,
        models.DistributorLedgerEntry.ref_type == "OPENING_BALANCE",
    ).first()
    total = entry.amount if entry else 0.0
    paid = db.query(func.coalesce(func.sum(models.DistributorLedgerEntry.amount), 0.0)).filter(
        models.DistributorLedgerEntry.distributor_id == distributor_id,
        models.DistributorLedgerEntry.ref_type == "OPENING_PAYMENT",
        models.DistributorLedgerEntry.direction == models.LedgerDirection.credit,
    ).scalar() or 0.0
    return {"total": total, "paid": paid, "balance": max(round(total - paid, 2), 0.0),
            "date": entry.entry_date if entry else None}


def open_items(db: Session, distributor_id: int) -> List[dict]:
    """Everything this distributor still owes, oldest first (the FIFO queue)."""
    items = []
    opening = opening_outstanding(db, distributor_id)
    if opening["balance"] > EPS:
        items.append({"kind": "opening", "id": distributor_id, "number": "Opening balance", "date": opening["date"],
                      "total": opening["total"], "paid": opening["paid"], "balance": opening["balance"]})
    invoices = db.query(models.SalesInvoice).filter(models.SalesInvoice.distributor_id == distributor_id).order_by(
        models.SalesInvoice.invoice_date, models.SalesInvoice.id).all()
    paid = paid_by_invoice(db, [i.id for i in invoices])
    for inv in invoices:
        bal = invoice_balance(inv, paid.get(inv.id, 0.0))
        if bal > EPS:
            items.append({"kind": "invoice", "id": inv.id, "number": inv.invoice_number, "date": inv.invoice_date,
                          "total": inv.total_amount, "paid": paid.get(inv.id, 0.0), "balance": bal})
    return items


# ------------------------------------------------------------------ validation
def validate_receipt_split(split: schemas.PaymentSplitLine):
    """Rules for money coming IN: cash needs nothing; a cheque needs its number and the bank it is drawn on;
    an online transfer needs who sent it, the sender's bank and the bank of ours that received it."""
    if split.amount is None or split.amount <= 0:
        raise HTTPException(status_code=400, detail="Payment amounts must be above zero.")
    if split.payment_method == models.PaymentMethod.cheque:
        if not (split.cheque_number or "").strip() or not (split.cheque_bank or "").strip():
            raise HTTPException(status_code=400, detail="A cheque payment needs the cheque number and the bank it is drawn on.")
    elif split.payment_method == models.PaymentMethod.online:
        if not (split.other_party_name or "").strip() or not (split.other_party_bank or "").strip():
            raise HTTPException(status_code=400, detail="An online transfer needs the sender's name and the sender's bank.")
        if not (split.our_bank or "").strip():
            raise HTTPException(status_code=400, detail="An online transfer needs the bank that received the money (our bank).")


def _validate_splits(splits: List[schemas.PaymentSplitLine]) -> float:
    if not splits:
        raise HTTPException(status_code=400, detail="Enter the payment amount.")
    for sp in splits:
        validate_receipt_split(sp)
    return round(sum(sp.amount for sp in splits), 2)


# ------------------------------------------------------------------ posting
def _post_credit(db, distributor_id, ref_type, ref_id, amount, date, notes, split):
    db.add(models.DistributorLedgerEntry(
        distributor_id=distributor_id, direction=models.LedgerDirection.credit, amount=round(amount, 2),
        ref_type=ref_type, ref_id=ref_id, entry_date=date, notes=notes,
        payment_method=split.payment_method, cheque_number=(split.cheque_number or None),
        cheque_bank=(split.cheque_bank or None), our_bank=(split.our_bank or None),
        other_party_name=(split.other_party_name or None), other_party_bank=(split.other_party_bank or None),
    ))


def sync_invoice_status(db: Session, invoice: models.SalesInvoice):
    """paid when nothing is owed any more, otherwise unpaid (a part-paid invoice stays 'unpaid' with amount_paid > 0)."""
    db.flush()
    paid = paid_by_invoice(db, [invoice.id]).get(invoice.id, 0.0)
    invoice.payment_status = (models.PaymentStatus.paid if invoice.total_amount - paid <= EPS
                              else models.PaymentStatus.unpaid)


def receive_for_invoice(db: Session, invoice: models.SalesInvoice, splits, payment_date, notes):
    """A part-payment (or the final payment) against ONE invoice. Any amount up to what is still owed."""
    total = _validate_splits(splits)
    paid = paid_by_invoice(db, [invoice.id]).get(invoice.id, 0.0)
    owed = invoice_balance(invoice, paid)
    if owed <= EPS:
        raise HTTPException(status_code=400, detail=f"Nothing is owed on {invoice.invoice_number}.")
    if total > owed + EPS:
        raise HTTPException(status_code=400,
                            detail=f"This payment (Rs. {total:,.2f}) is more than the balance due on {invoice.invoice_number} (Rs. {owed:,.2f}).")
    date = payment_date or datetime.datetime.utcnow()
    for i, sp in enumerate(splits, start=1):
        note = notes or f"Payment received for {invoice.invoice_number}"
        if len(splits) > 1:
            note += f" (split {i}/{len(splits)})"
        _post_credit(db, invoice.distributor_id, "SALES_PAYMENT", invoice.id, sp.amount, date, note, sp)
    sync_invoice_status(db, invoice)


def receive_fifo(db: Session, distributor: models.Distributor, splits, payment_date, notes) -> dict:
    """
    A payment from a distributor that is not tied to one invoice. The money clears the OLDEST open items first:
    the opening balance, then invoices in date order. Each cleared (or part-cleared) item gets its own credit entry
    carrying this payment's cash/cheque/online details. Cannot exceed what the distributor owes.
    """
    total = _validate_splits(splits)
    queue = open_items(db, distributor.id)
    owed = round(sum(i["balance"] for i in queue), 2)
    if not queue:
        raise HTTPException(status_code=400, detail=f"{distributor.name} owes nothing on any open invoice.")
    if total > owed + EPS:
        raise HTTPException(status_code=400,
                            detail=f"This payment (Rs. {total:,.2f}) is more than {distributor.name} owes (Rs. {owed:,.2f}).")

    date = payment_date or datetime.datetime.utcnow()
    receipt = "RCPT-" + datetime.datetime.utcnow().strftime("%y%m%d-%H%M%S")
    remaining = {(i["kind"], i["id"]): i["balance"] for i in queue}
    touched = {}   # (kind, id) -> amount applied in this payment
    for sp in splits:
        left = round(sp.amount, 2)
        for item in queue:
            if left <= EPS:
                break
            key = (item["kind"], item["id"])
            room = remaining[key]
            if room <= EPS:
                continue
            chunk = round(min(left, room), 2)
            left = round(left - chunk, 2)
            remaining[key] = round(room - chunk, 2)
            touched[key] = round(touched.get(key, 0.0) + chunk, 2)
            label = "opening balance" if item["kind"] == "opening" else item["number"]
            note = f"{notes or 'Payment received'} — {receipt}, applied to {label} (oldest first)"
            if item["kind"] == "opening":
                _post_credit(db, distributor.id, "OPENING_PAYMENT", distributor.id, chunk, date, note, sp)
            else:
                _post_credit(db, distributor.id, "SALES_PAYMENT", item["id"], chunk, date, note, sp)
        if left > EPS:   # cannot happen after the check above; guards rounding drift
            raise HTTPException(status_code=400, detail="The payment could not be fully applied — please try again.")

    db.flush()
    applied = []
    for item in queue:
        key = (item["kind"], item["id"])
        if key not in touched:
            continue
        if item["kind"] == "invoice":
            inv = db.query(models.SalesInvoice).filter(models.SalesInvoice.id == item["id"]).first()
            sync_invoice_status(db, inv)
        applied.append({"kind": item["kind"], "number": item["number"], "applied": touched[key],
                        "balance_after": remaining[key], "cleared": remaining[key] <= EPS})
    return {"receipt": receipt, "total": total, "applied": applied,
            "still_owed": round(owed - total, 2)}


def remove_receipt_entry(db: Session, distributor_id: int, entry_id: int):
    """Delete ONE recorded payment line (entered by mistake) and re-open whatever it had cleared."""
    entry = db.query(models.DistributorLedgerEntry).filter(
        models.DistributorLedgerEntry.id == entry_id,
        models.DistributorLedgerEntry.distributor_id == distributor_id,
        models.DistributorLedgerEntry.direction == models.LedgerDirection.credit,
        models.DistributorLedgerEntry.ref_type.in_(("SALES_PAYMENT", "OPENING_PAYMENT")),
    ).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Payment not found")
    invoice_id = entry.ref_id if entry.ref_type == "SALES_PAYMENT" else None
    db.delete(entry)
    db.flush()
    if invoice_id:
        inv = db.query(models.SalesInvoice).filter(models.SalesInvoice.id == invoice_id).first()
        if inv:
            sync_invoice_status(db, inv)
