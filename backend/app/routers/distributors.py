import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List, Optional
from .. import models, schemas, receivables
from ..database import get_db

router = APIRouter(prefix="/distributors", tags=["Distributors"])


@router.post("/", response_model=schemas.DistributorOut)
def create_distributor(distributor: schemas.DistributorCreate, db: Session = Depends(get_db)):
    if distributor.distributor_number:
        existing = db.query(models.Distributor).filter(models.Distributor.distributor_number == distributor.distributor_number).first()
        if existing:
            raise HTTPException(status_code=400, detail="Distributor number already exists")
    db_distributor = models.Distributor(**distributor.dict())
    db.add(db_distributor)
    db.commit()
    db.refresh(db_distributor)

    if distributor.opening_balance:
        db.add(models.DistributorLedgerEntry(
            distributor_id=db_distributor.id,
            direction=models.LedgerDirection.debit,
            amount=distributor.opening_balance,
            ref_type="OPENING_BALANCE",
            notes="Opening balance at distributor creation",
        ))
        db.commit()

    return db_distributor


@router.get("/", response_model=List[schemas.DistributorOut])
def list_distributors(db: Session = Depends(get_db)):
    return db.query(models.Distributor).filter(models.Distributor.is_active == 1).all()


@router.get("/{distributor_id}", response_model=schemas.DistributorOut)
def get_distributor(distributor_id: int, db: Session = Depends(get_db)):
    distributor = db.query(models.Distributor).filter(models.Distributor.id == distributor_id).first()
    if not distributor:
        raise HTTPException(status_code=404, detail="Distributor not found")
    return distributor


@router.put("/{distributor_id}", response_model=schemas.DistributorOut)
def update_distributor(distributor_id: int, update: schemas.DistributorUpdate, db: Session = Depends(get_db)):
    distributor = db.query(models.Distributor).filter(models.Distributor.id == distributor_id).first()
    if not distributor:
        raise HTTPException(status_code=404, detail="Distributor not found")

    data = update.dict(exclude_unset=True)
    new_opening_balance = data.pop("opening_balance", None)
    if "distributor_number" in data and data["distributor_number"] and data["distributor_number"] != distributor.distributor_number:
        existing = db.query(models.Distributor).filter(models.Distributor.distributor_number == data["distributor_number"]).first()
        if existing:
            raise HTTPException(status_code=400, detail="Distributor number already exists")
    for field, value in data.items():
        setattr(distributor, field, value)

    if new_opening_balance is not None and new_opening_balance != distributor.opening_balance:
        distributor.opening_balance = new_opening_balance
        entry = db.query(models.DistributorLedgerEntry).filter(
            models.DistributorLedgerEntry.distributor_id == distributor_id,
            models.DistributorLedgerEntry.ref_type == "OPENING_BALANCE",
        ).first()
        if entry:
            entry.amount = new_opening_balance
        elif new_opening_balance:
            db.add(models.DistributorLedgerEntry(
                distributor_id=distributor_id,
                direction=models.LedgerDirection.debit,
                amount=new_opening_balance,
                ref_type="OPENING_BALANCE",
                notes="Opening balance (added on edit)",
            ))

    db.commit()
    db.refresh(distributor)
    return distributor


@router.delete("/{distributor_id}")
def delete_distributor(distributor_id: int, db: Session = Depends(get_db)):
    distributor = db.query(models.Distributor).filter(models.Distributor.id == distributor_id).first()
    if not distributor:
        raise HTTPException(status_code=404, detail="Distributor not found")
    distributor.is_active = 0
    db.commit()
    return {"message": "Distributor deactivated", "distributor_id": distributor_id}


@router.get("/{distributor_id}/balance", response_model=schemas.DistributorBalanceOut)
def get_distributor_balance(distributor_id: int, db: Session = Depends(get_db)):
    distributor = db.query(models.Distributor).filter(models.Distributor.id == distributor_id).first()
    if not distributor:
        raise HTTPException(status_code=404, detail="Distributor not found")

    debit_total = db.query(func.coalesce(func.sum(models.DistributorLedgerEntry.amount), 0.0)).filter(
        models.DistributorLedgerEntry.distributor_id == distributor_id,
        models.DistributorLedgerEntry.direction == models.LedgerDirection.debit,
    ).scalar()
    credit_total = db.query(func.coalesce(func.sum(models.DistributorLedgerEntry.amount), 0.0)).filter(
        models.DistributorLedgerEntry.distributor_id == distributor_id,
        models.DistributorLedgerEntry.direction == models.LedgerDirection.credit,
    ).scalar()

    balance = debit_total - credit_total
    return schemas.DistributorBalanceOut(distributor_id=distributor.id, distributor_name=distributor.name, balance=balance)


def _get_distributor(distributor_id: int, db: Session) -> models.Distributor:
    distributor = db.query(models.Distributor).filter(models.Distributor.id == distributor_id).first()
    if not distributor:
        raise HTTPException(status_code=404, detail="Distributor not found")
    return distributor


@router.get("/{distributor_id}/open-invoices")
def get_open_invoices(distributor_id: int, db: Session = Depends(get_db)):
    """What this distributor still owes, in the order a payment will clear it (oldest first): the opening balance,
    then invoices by date. Powers the 'Receive payment' preview."""
    d = _get_distributor(distributor_id, db)
    items = receivables.open_items(db, distributor_id)
    return {"distributor_id": d.id, "distributor_name": d.name, "items": items,
            "total_owed": round(sum(i["balance"] for i in items), 2)}


@router.post("/{distributor_id}/payments")
def receive_distributor_payment(distributor_id: int, body: schemas.ReceiptCreate, db: Session = Depends(get_db)):
    """
    A payment from the distributor that is applied to their OLDEST open items first (FIFO): the opening balance, then
    invoices in date order. Partial amounts are fine — the last item cleared may stay part-paid. It cannot be more than
    what they owe. Each cleared item gets its own ledger credit carrying the cash / cheque / online details.
    """
    d = _get_distributor(distributor_id, db)
    result = receivables.receive_fifo(db, d, body.splits, body.payment_date, body.notes)
    db.commit()
    return result


@router.post("/{distributor_id}/payment")
def record_payment(distributor_id: int, amount: float, notes: str = "", db: Session = Depends(get_db)):
    """Older, simple form: a cash payment of `amount`, applied oldest-invoice-first like everything else."""
    d = _get_distributor(distributor_id, db)
    split = schemas.PaymentSplitLine(amount=amount, payment_method=models.PaymentMethod.cash)
    result = receivables.receive_fifo(db, d, [split], None, notes or None)
    db.commit()
    return {"message": "Payment recorded", "distributor_id": distributor_id, "amount": amount, **result}


@router.delete("/{distributor_id}/payments/{entry_id}")
def delete_distributor_payment(distributor_id: int, entry_id: int, db: Session = Depends(get_db)):
    """Removes ONE recorded payment line (entered by mistake). The invoice (or opening balance) it cleared owes that
    amount again. A payment that was spread over several invoices has one line per invoice — remove each of them."""
    _get_distributor(distributor_id, db)
    receivables.remove_receipt_entry(db, distributor_id, entry_id)
    db.commit()
    return {"deleted": True}


@router.get("/{distributor_id}/ledger", response_model=schemas.DistributorLedgerDetailOut)
def get_distributor_ledger(
    distributor_id: int,
    start_date: Optional[datetime.datetime] = None,
    end_date: Optional[datetime.datetime] = None,
    db: Session = Depends(get_db),
):
    """Every ledger entry for this distributor (sales invoices + payments received,
    with full payment method detail), optionally filtered to a date range, plus
    the running balance owed as of the end of that range."""
    distributor = db.query(models.Distributor).filter(models.Distributor.id == distributor_id).first()
    if not distributor:
        raise HTTPException(status_code=404, detail="Distributor not found")

    query = db.query(models.DistributorLedgerEntry).filter(models.DistributorLedgerEntry.distributor_id == distributor_id)
    if start_date:
        query = query.filter(models.DistributorLedgerEntry.entry_date >= start_date)
    if end_date:
        query = query.filter(models.DistributorLedgerEntry.entry_date <= end_date)
    entries = query.order_by(models.DistributorLedgerEntry.entry_date.desc()).all()

    period_debit = sum(e.amount for e in entries if e.direction == models.LedgerDirection.debit)
    period_credit = sum(e.amount for e in entries if e.direction == models.LedgerDirection.credit)

    balance_query = db.query(models.DistributorLedgerEntry).filter(models.DistributorLedgerEntry.distributor_id == distributor_id)
    if end_date:
        balance_query = balance_query.filter(models.DistributorLedgerEntry.entry_date <= end_date)
    all_up_to_end = balance_query.all()
    balance_as_of_end = (
        sum(e.amount for e in all_up_to_end if e.direction == models.LedgerDirection.debit)
        - sum(e.amount for e in all_up_to_end if e.direction == models.LedgerDirection.credit)
    )

    return schemas.DistributorLedgerDetailOut(
        entries=entries, period_debit=period_debit, period_credit=period_credit, balance_as_of_end=balance_as_of_end,
    )
