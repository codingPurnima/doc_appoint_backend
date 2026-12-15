# api to generate slots

from fastapi import APIRouter, Depends, HTTPException, status, Query
from enum import Enum
from sqlalchemy.orm import Session
from datetime import datetime, timedelta, date
from sqlalchemy import and_, or_
from typing import Optional

from app.database import get_db
from app.models.slot import Slots
from app.schemas.slot import SlotGenerateRequest, SlotGenerateRangeRequest
from app.core.security import get_current_user  
from app.models.enums import StatusEnum, RoleEnum
from app.services.reservation_service import expire_pending_reservations

# Helper Functions
def time_to_minutes(t):
    return t.hour * 60 + t.minute

def minutes_to_time(m):
    return (datetime.min + timedelta(minutes=m)).time()


router = APIRouter(tags=["Slots"])

# Helper function to generate slots automatically
def generate_slots_for_date(db, doctor, request):
    start_minutes = time_to_minutes(request.day_start)
    end_minutes = time_to_minutes(request.day_end)

    if start_minutes >= end_minutes:
        raise HTTPException(
            status_code=400,
            detail="End time must be after start time"
        )
    
    now = datetime.now()
    current_minutes = now.hour * 60 + now.minute

    # Disallow generating slots for dates in the past (strictly earlier than today).
    if request.date < date.today():
        raise HTTPException(status_code=400, detail="Cannot generate slots for past date")
    
    existing_slots = db.query(Slots).filter(
        Slots.doctor_id == doctor.id,
        Slots.date == request.date
    ).all()

    for slot in existing_slots:
        slot_start= time_to_minutes(slot.start_time)
        slot_end= time_to_minutes(slot.end_time)


        if start_minutes<slot_end and end_minutes>slot_start:
            raise HTTPException(status_code=400, detail="Slots overlap with existing schedule")   
    
    duration = request.slot_duration_minutes
    if duration <= 0:
        raise HTTPException(
            status_code=400,
            detail="Slot duration must be greater than 0"
        )

    breaks = [
        (time_to_minutes(b.start), time_to_minutes(b.end))
        for b in request.breaks
    ]

    slots_created = 0

    # For same-day requests: if requested start is already past, align the
    # starting slot to the next slot boundary based on `day_start` and
    # `slot_duration_minutes` (so we don't start at odd minutes like 10:32).
    if request.date == date.today():
        if current_minutes >= end_minutes:
            return 0

        if start_minutes < current_minutes:
            delta = current_minutes - start_minutes
            # ceil division to get next slot index
            k = (delta + duration - 1) // duration
            current = start_minutes + k * duration
        else:
            current = start_minutes
    else:
        current = start_minutes

    while current + duration <= end_minutes:
        # Check if slot overlaps a break
        in_break = False
        for b_start, b_end in breaks: # these variables come from unpacking each tuple inside the breaks list from above
            if current < b_end and current + duration > b_start:
                current = b_end
                in_break = True
                break

        if in_break:
            continue

        slot = Slots(
            doctor_id=doctor.id,
            date=request.date,
            start_time=minutes_to_time(current),
            end_time=minutes_to_time(current + duration),
            status=StatusEnum.available
        )

        db.add(slot)
        slots_created += 1
        current += duration

    db.commit()

    return slots_created
    


# this is now just a wrapper for the helper function
@router.post("/generate")
def generate_slots(
    request: SlotGenerateRequest,
    db: Session= Depends(get_db),
    current_user= Depends(get_current_user)
):
    # current_user.role is an instance of RoleEnum; compare against RoleEnum.doctor, earlier you were using string
    if current_user.role != RoleEnum.doctor:
        raise HTTPException(status_code=403, detail="Not authorized")  
    
    slots_created= generate_slots_for_date(db, current_user, request)

    return {
        "message": "Slots generated successfully",
        "slots_created": slots_created
    }

@router.post("/generate-range")
def generate_slots_for_range(
    request: SlotGenerateRangeRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    if current_user.role != RoleEnum.doctor:
        raise HTTPException(
            status_code=403,
            detail="Not authorized",
        )

    # Validate the common schedule before processing dates.
    if request.start_date < date.today():
        raise HTTPException(
            status_code=400,
            detail="Start date cannot be in the past",
        )

    start_minutes = time_to_minutes(request.day_start)
    end_minutes = time_to_minutes(request.day_end)

    if start_minutes >= end_minutes:
        raise HTTPException(
            status_code=400,
            detail="End time must be after start time",
        )

    if request.slot_duration_minutes <= 0:
        raise HTTPException(
            status_code=400,
            detail="Slot duration must be greater than 0",
        )

    for item in request.breaks:
        break_start = time_to_minutes(item.start)
        break_end = time_to_minutes(item.end)

        if break_start >= break_end:
            raise HTTPException(
                status_code=400,
                detail="Break end time must be after break start time",
            )

        if (
            break_start < start_minutes
            or break_end > end_minutes
        ):
            raise HTTPException(
                status_code=400,
                detail="Breaks must fall within working hours",
            )

    total_created = 0
    results = []

    for offset in range(request.duration_days):
        target_date = request.start_date + timedelta(days=offset)

        # Optionally exclude Saturday and Sunday.
        if request.weekdays_only and target_date.weekday() >= 5:
            results.append({
                "date": target_date.isoformat(),
                "status": "skipped",
                "slots_created": 0,
                "reason": "Weekend excluded",
            })
            continue

        daily_request = SlotGenerateRequest(
            date=target_date,
            day_start=request.day_start,
            day_end=request.day_end,
            slot_duration_minutes=request.slot_duration_minutes,
            breaks=request.breaks,
        )

        try:
            created = generate_slots_for_date(
                db,
                current_user,
                daily_request,
            )

            total_created += created

            results.append({
                "date": target_date.isoformat(),
                "status": "success",
                "slots_created": created,
            })

        except HTTPException as exc:
            # The existing helper rejects overlapping schedules.
            # Skip that date and continue with the others.
            db.rollback()

            results.append({
                "date": target_date.isoformat(),
                "status": "skipped",
                "slots_created": 0,
                "reason": exc.detail,
            })

    return {
        "message": "Slot generation completed",
        "total_slots_created": total_created,
        "results": results,
    }

@router.get("")
def get_slots(
    date: Optional[date] = Query(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    now= datetime.now()
    today =now.date()
    current_time = now.time()

    query = db.query(Slots).filter(
        Slots.doctor_id == current_user.id,
        Slots.date >= today,
    )

    if date is not None:
        query = query.filter(Slots.date == date)

    query = query.filter(
        or_(
            Slots.date > today,
            and_(
                Slots.date == today,
                Slots.start_time > current_time,
            ),
        )
    )

    return query.order_by(
        Slots.date,
        Slots.start_time,
    ).all()

@router.get("/available")
def get_available_slots(
    date: date = Query(...),
    db: Session = Depends(get_db),
):
    expire_pending_reservations(db)

    today = datetime.now().date()
    if date < today:
        return []

    query = db.query(Slots).filter(
        Slots.date == date,
        Slots.status == StatusEnum.available,
    )

    # Only hide past times when viewing today's available slots.
    if date == today:
        query = query.filter(
            Slots.start_time > datetime.now().time()
        )

    slots = query.order_by(Slots.start_time).all()

    return slots


@router.patch("/{slot_id}/freeze")
def toggle_freeze_slot(
    slot_id: int,
    db: Session= Depends(get_db),
    current_user= Depends(get_current_user)
):
    if current_user.role != RoleEnum.doctor:
        raise HTTPException(status_code= 403, detail='Not authorized')
    
    slot=(
        db.query(Slots)
        .filter(
            Slots.id == slot_id,
            Slots.doctor_id== current_user.id
        )
        .first()
    )

    if not slot:
        raise HTTPException(status_code=404, detail="Slot not found")

    if slot.status == StatusEnum.booked:
        raise HTTPException(status_code=400, detail="Cannot freeze booked slot")

    slot.status = StatusEnum.frozen if slot.status == StatusEnum.available else StatusEnum.available
    db.commit()

    return {"message": f"Slot marked as {slot.status}"}