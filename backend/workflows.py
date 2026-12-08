from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, update

from .db import (
    AuditEvent,
    DamageIncident,
    DemoUser,
    DeliveryAttempt,
    DeliverySlot,
    Notification,
    PendingAction,
    SessionLocal,
    Shipment,
    retry_transient_database_operation,
)


@retry_transient_database_operation
def lookup_shipment(actor_id: str, shipment_id: str) -> dict:
    with SessionLocal() as session:
        shipment = session.get(Shipment, shipment_id.strip().upper())
        if not shipment:
            return {"ok": False, "message": "I couldn't find that shipment. Please check the reference."}
        if shipment.assigned_to != actor_id:
            return {"ok": False, "message": "That shipment isn't assigned to this delivery executive."}
        user = session.get(DemoUser, shipment.assigned_to)
        return {
            "ok": True,
            "shipment_id": shipment.id,
            "recipient": shipment.recipient,
            "address": shipment.address,
            "status": shipment.status,
            "assigned_to": user.name if user else "Delivery executive",
            "message": f"Shipment {shipment.id} for {shipment.recipient} is {shipment.status.replace('_', ' ')}.",
        }


@retry_transient_database_operation
def shipment_references(actor_id: str) -> list[str]:
    """Return reference IDs assigned to this demo executive for voice grounding."""
    with SessionLocal() as session:
        return sorted(session.scalars(select(Shipment.id).where(Shipment.assigned_to == actor_id)))


def prepare_reschedule(actor_id: str, shipment_id: str, reason: str) -> dict:
    shipment_id = shipment_id.strip().upper()
    with SessionLocal.begin() as session:
        shipment = session.get(Shipment, shipment_id)
        if not shipment:
            return {"ok": False, "message": "Shipment not found."}
        if shipment.assigned_to != actor_id:
            return {"ok": False, "message": "This shipment is not assigned to you."}
        if shipment.status not in {"out_for_delivery", "delivery_failed"}:
            return {"ok": False, "message": f"This shipment can't be rescheduled while it is {shipment.status.replace('_', ' ')}."}
        slot = session.scalar(
            select(DeliverySlot)
            .where(
                DeliverySlot.active.is_(True),
                DeliverySlot.booked_count < DeliverySlot.capacity,
                DeliverySlot.id != shipment.scheduled_slot_id,
            )
            .order_by(DeliverySlot.service_date, DeliverySlot.label)
            .limit(1)
        )
        if not slot:
            return {"ok": False, "message": "There are no open delivery slots right now. I'll send this to dispatch for review."}
        action = PendingAction(
            id=str(uuid4()),
            action_type="reschedule",
            shipment_id=shipment_id,
            actor_id=actor_id,
            payload={"reason": reason.strip()[:200], "slot_id": slot.id},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        session.add(action)
        return {
            "ok": True,
            "pending_action_id": action.id,
            "shipment_id": shipment_id,
            "slot": slot.label,
            "date": slot.service_date.isoformat(),
            "reason": reason,
            "message": f"I can reschedule {shipment_id} to {slot.label}. Should I confirm this change?",
        }


def prepare_damage(actor_id: str, shipment_id: str, description: str) -> dict:
    shipment_id = shipment_id.strip().upper()
    with SessionLocal.begin() as session:
        shipment = session.get(Shipment, shipment_id)
        if not shipment:
            return {"ok": False, "message": "Shipment not found."}
        if shipment.assigned_to != actor_id:
            return {"ok": False, "message": "This shipment is not assigned to you."}
        if shipment.status in {"delivered", "cancelled", "on_hold"}:
            return {"ok": False, "message": f"This shipment can't accept a damage report while it is {shipment.status.replace('_', ' ')}."}
        action = PendingAction(
            id=str(uuid4()),
            action_type="damage",
            shipment_id=shipment_id,
            actor_id=actor_id,
            payload={"description": description.strip()[:500]},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        session.add(action)
        return {
            "ok": True,
            "pending_action_id": action.id,
            "shipment_id": shipment_id,
            "description": description,
            "message": f"I'll report the damage to {shipment_id}, place it on hold, and alert dispatch. Should I confirm?",
        }


@retry_transient_database_operation
def confirm_action(actor_id: str, pending_action_id: str) -> dict:
    with SessionLocal.begin() as session:
        action = session.scalar(
            select(PendingAction).where(PendingAction.id == pending_action_id).with_for_update()
        )
        if not action:
            return {"ok": False, "message": "That confirmation has expired or could not be found. Please start again."}
        if action.actor_id != actor_id:
            return {"ok": False, "message": "This confirmation belongs to a different demo user."}
        if action.status == "committed" and action.result:
            return {**action.result, "already_applied": True}
        expiry = action.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        if action.status != "pending" or expiry < datetime.now(timezone.utc):
            action.status = "expired"
            return {"ok": False, "message": "That confirmation expired. Please prepare the action again."}

        shipment = session.scalar(select(Shipment).where(Shipment.id == action.shipment_id).with_for_update())
        if not shipment or shipment.assigned_to != actor_id:
            return {"ok": False, "message": "Shipment assignment changed. No update was made."}

        now = datetime.now(timezone.utc)
        if action.action_type == "reschedule":
            if shipment.status not in {"out_for_delivery", "delivery_failed"}:
                return {"ok": False, "message": "Shipment status changed, so the reschedule was not applied."}
            slot_id = action.payload["slot_id"]
            slot_update = session.execute(
                update(DeliverySlot)
                .where(DeliverySlot.id == slot_id, DeliverySlot.active.is_(True), DeliverySlot.booked_count < DeliverySlot.capacity)
                .values(booked_count=DeliverySlot.booked_count + 1)
            )
            if slot_update.rowcount != 1:
                return {"ok": False, "message": "That slot was just taken. Please ask me to find another one."}
            slot = session.get(DeliverySlot, slot_id)
            old_slot_id = shipment.scheduled_slot_id
            if old_slot_id and old_slot_id != slot_id:
                session.execute(update(DeliverySlot).where(DeliverySlot.id == old_slot_id, DeliverySlot.booked_count > 0).values(booked_count=DeliverySlot.booked_count - 1))
            shipment.scheduled_slot_id = slot_id
            shipment.status = "rescheduled"
            shipment.updated_at = now
            attempt = DeliveryAttempt(shipment_id=shipment.id, executive_id=actor_id, reason=action.payload["reason"] or "Delivery unsuccessful")
            session.add(attempt)
            session.flush()
            summary = f"{shipment.id} rescheduled to {slot.label}. Attempt recorded: {attempt.reason}."
            session.add(AuditEvent(shipment_id=shipment.id, actor_id=actor_id, event_type="rescheduled", summary=summary))
            session.add(Notification(audience="dispatch", title="Delivery rescheduled", body=summary, shipment_id=shipment.id))
            session.add(Notification(audience="customer_demo", title="New delivery window", body=f"Your delivery is planned for {slot.label}.", shipment_id=shipment.id))
            result = {"ok": True, "message": f"Done. {shipment.id} is rescheduled for {slot.label}. Demo notifications are queued for dispatch and the customer."}
        else:
            if shipment.status in {"delivered", "cancelled", "on_hold"}:
                return {"ok": False, "message": "Shipment status changed, so the damage report was not applied."}
            shipment.status = "on_hold"
            shipment.updated_at = now
            incident = DamageIncident(
                shipment_id=shipment.id,
                executive_id=actor_id,
                description=action.payload["description"],
            )
            session.add(incident)
            session.flush()
            summary = f"Damage report {incident.id[:8]} created; shipment placed on hold."
            session.add(AuditEvent(shipment_id=shipment.id, actor_id=actor_id, event_type="damage_reported", summary=summary))
            session.add(Notification(audience="dispatch", title="Damage needs review", body=f"{shipment.id}: {incident.description}", shipment_id=shipment.id))
            result = {"ok": True, "message": f"Done. {shipment.id} is on hold, and a review notification is visible in the dispatch demo console."}

        action.status = "committed"
        action.result = result
        return result


@retry_transient_database_operation
def dashboard_data() -> dict:
    with SessionLocal() as session:
        shipments = list(session.scalars(select(Shipment).order_by(Shipment.updated_at.desc())))
        users = {u.id: u.name for u in session.scalars(select(DemoUser))}
        slots = {s.id: s for s in session.scalars(select(DeliverySlot))}
        exceptions = []
        for shipment in shipments:
            if shipment.status in {"delivery_failed", "on_hold", "rescheduled"}:
                exceptions.append(
                    {
                        "id": shipment.id,
                        "recipient": shipment.recipient,
                        "address": shipment.address,
                        "status": shipment.status,
                        "owner": users.get(shipment.assigned_to, "Executive"),
                        "slot": slots[shipment.scheduled_slot_id].label if shipment.scheduled_slot_id in slots else None,
                        "updated_at": shipment.updated_at.isoformat(),
                    }
                )
        notifications = list(session.scalars(select(Notification).order_by(Notification.created_at.desc()).limit(8)))
        audit = list(session.scalars(select(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(12)))
        return {
            "shipments": [
                {"id": s.id, "recipient": s.recipient, "address": s.address, "status": s.status, "owner": users.get(s.assigned_to, "Executive")}
                for s in shipments
            ],
            "exceptions": exceptions,
            "notifications": [
                {"id": n.id, "title": n.title, "body": n.body, "shipment_id": n.shipment_id, "created_at": n.created_at.isoformat()}
                for n in notifications
            ],
            "audit": [
                {"id": a.id, "event_type": a.event_type, "summary": a.summary, "shipment_id": a.shipment_id, "created_at": a.created_at.isoformat()}
                for a in audit
            ],
            "stats": {
                "open_exceptions": sum(s.status in {"delivery_failed", "on_hold"} for s in shipments),
                "rescheduled": sum(s.status == "rescheduled" for s in shipments),
                "needs_review": sum(s.status == "on_hold" for s in shipments),
            },
        }
