import logging
import os
import random
import time
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from typing import Callable, TypeVar
from uuid import uuid4

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.types import JSON


class Base(DeclarativeBase):
    pass


json_type = JSON().with_variant(JSONB, "postgresql")


class DemoUser(Base):
    __tablename__ = "demo_users"

    id: Mapped[str] = mapped_column(String(24), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    role: Mapped[str] = mapped_column(String(24), nullable=False, default="executive")


class Shipment(Base):
    __tablename__ = "shipments"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    recipient: Mapped[str] = mapped_column(String(100), nullable=False)
    address: Mapped[str] = mapped_column(String(200), nullable=False)
    assigned_to: Mapped[str] = mapped_column(ForeignKey("demo_users.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="out_for_delivery")
    scheduled_slot_id: Mapped[str | None] = mapped_column(ForeignKey("delivery_slots.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class DeliverySlot(Base):
    __tablename__ = "delivery_slots"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    service_date: Mapped[date] = mapped_column(Date, nullable=False)
    label: Mapped[str] = mapped_column(String(60), nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    booked_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    shipment_id: Mapped[str] = mapped_column(ForeignKey("shipments.id"), nullable=False)
    executive_id: Mapped[str] = mapped_column(ForeignKey("demo_users.id"), nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class DamageIncident(Base):
    __tablename__ = "damage_incidents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    shipment_id: Mapped[str] = mapped_column(ForeignKey("shipments.id"), nullable=False)
    executive_id: Mapped[str] = mapped_column(ForeignKey("demo_users.id"), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="needs_review")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class PendingAction(Base):
    __tablename__ = "pending_actions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    shipment_id: Mapped[str] = mapped_column(ForeignKey("shipments.id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("demo_users.id"), nullable=False)
    payload: Mapped[dict] = mapped_column(json_type, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    result: Mapped[dict | None] = mapped_column(json_type, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    shipment_id: Mapped[str] = mapped_column(ForeignKey("shipments.id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("demo_users.id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    summary: Mapped[str] = mapped_column(String(300), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    audience: Mapped[str] = mapped_column(String(24), nullable=False, default="dispatch")
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(String(300), nullable=False)
    shipment_id: Mapped[str] = mapped_column(ForeignKey("shipments.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "sqlite:///./dispatchos.db")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


LOGGER = logging.getLogger("dispatchos.database")
T = TypeVar("T")

_url = _database_url()
_engine_options = {
    "pool_pre_ping": True,
    "pool_recycle": 1800,
    "pool_timeout": 5,
    "pool_size": 3,
    "max_overflow": 0,
}
if _url.startswith("postgresql+psycopg://"):
    _engine_options["connect_args"] = {"connect_timeout": 5}

engine = create_engine(_url, **_engine_options)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def is_transient_database_error(exc: BaseException) -> bool:
    """Identify connection loss and pool timeouts, not SQL/data errors."""
    if isinstance(exc, SQLAlchemyTimeoutError):
        return True
    if isinstance(exc, DBAPIError):
        if exc.connection_invalidated:
            return True
        original = exc.orig
        sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        if isinstance(sqlstate, str):
            return sqlstate.startswith("08") or sqlstate in {"57P01", "57P02", "57P03"}
        return isinstance(exc, (OperationalError, InterfaceError))
    return False


def retry_transient_database_call(operation: Callable[[], T], attempts: int = 3) -> T:
    """Retry a whole read or explicitly idempotent operation after a disconnect.

    Callers must not use this for non-idempotent writes. Each retry gets a new
    SQLAlchemy session/transaction through the operation callback.
    """
    for attempt in range(attempts):
        try:
            return operation()
        except (DBAPIError, SQLAlchemyTimeoutError) as exc:
            if not is_transient_database_error(exc) or attempt + 1 >= attempts:
                raise
            LOGGER.warning(
                "Transient database connection failure; retrying operation (%d/%d, %s)",
                attempt + 1,
                attempts - 1,
                type(exc).__name__,
            )
            engine.dispose()
            time.sleep(min(0.2 * (2**attempt), 1.0) + random.uniform(0.0, 0.1))
    raise RuntimeError("Database retry loop exited unexpectedly.")


def retry_transient_database_operation(operation: Callable[..., T]) -> Callable[..., T]:
    """Decorator for read-only or idempotent database operations only."""
    @wraps(operation)
    def wrapped(*args, **kwargs):
        return retry_transient_database_call(lambda: operation(*args, **kwargs))

    return wrapped


@retry_transient_database_operation
def get_demo_user(user_id: str) -> "DemoUser | None":
    with SessionLocal() as session:
        return session.get(DemoUser, user_id)


def initialize_database() -> None:
    with SessionLocal.begin() as session:
        users = [
            DemoUser(id="exec-07", name="Rohan Patil · Executive 07"),
            DemoUser(id="exec-03", name="Priya Deshmukh · Executive 03"),
            DemoUser(id="exec-02", name="Aman Shaikh · Executive 02"),
            DemoUser(id="dispatcher", name="Dispatch control", role="dispatcher"),
        ]
        for user in users:
            if session.get(DemoUser, user.id) is None:
                session.add(user)
        session.flush()

        slots = [
            DeliverySlot(id="slot-14", service_date=date.today(), label="2–5 PM", capacity=4, booked_count=1),
            DeliverySlot(id="slot-17", service_date=date.today(), label="5–8 PM", capacity=4, booked_count=0),
            DeliverySlot(id="slot-21", service_date=date.today() + timedelta(days=1), label="10 AM–1 PM", capacity=5, booked_count=2),
            DeliverySlot(id="slot-demo-a", service_date=date.today(), label="11 AM–2 PM", capacity=8, booked_count=2),
            DeliverySlot(id="slot-demo-b", service_date=date.today(), label="5–8 PM", capacity=8, booked_count=1),
            DeliverySlot(id="slot-demo-c", service_date=date.today() + timedelta(days=1), label="10 AM–1 PM", capacity=8, booked_count=3),
            DeliverySlot(id="slot-demo-d", service_date=date.today() + timedelta(days=1), label="2–5 PM", capacity=8, booked_count=2),
        ]
        for slot in slots:
            if session.get(DeliverySlot, slot.id) is None:
                session.add(slot)
        session.flush()

        shipments = [
            Shipment(id="SH-504", recipient="Meera Kulkarni", address="Koregaon Park, Pune", assigned_to="exec-07"),
            Shipment(id="SH-602", recipient="Arjun Nair", address="Baner, Pune", assigned_to="exec-03"),
            Shipment(id="SH-611", recipient="Sana Khan", address="Kothrud, Pune", assigned_to="exec-02", status="delivery_failed"),
            Shipment(id="SH-728", recipient="Ishaan Rao", address="Viman Nagar, Pune", assigned_to="exec-07"),
            Shipment(id="SH-735", recipient="Kavya Desai", address="Aundh, Pune", assigned_to="exec-07", scheduled_slot_id="slot-demo-a"),
            Shipment(id="SH-746", recipient="Nikhil Menon", address="Wakad, Pune", assigned_to="exec-03", scheduled_slot_id="slot-demo-b"),
            Shipment(id="SH-758", recipient="Farah Qureshi", address="Hadapsar, Pune", assigned_to="exec-02", status="delivery_failed", scheduled_slot_id="slot-14"),
            Shipment(id="SH-769", recipient="Devika Rao", address="Kalyani Nagar, Pune", assigned_to="exec-07", status="delivered"),
            Shipment(id="SH-781", recipient="Kabir Shah", address="Pashan, Pune", assigned_to="exec-03", status="rescheduled", scheduled_slot_id="slot-demo-c"),
            Shipment(id="SH-793", recipient="Anaya Joshi", address="Sinhagad Road, Pune", assigned_to="exec-02", status="cancelled"),
            Shipment(id="SH-806", recipient="Aditya Kulkarni", address="Kharadi, Pune", assigned_to="exec-03", scheduled_slot_id="slot-demo-a"),
            Shipment(id="SH-817", recipient="Sara Merchant", address="Camp, Pune", assigned_to="exec-02", scheduled_slot_id="slot-demo-d"),
            Shipment(id="SH-824", recipient="Neelam Patil", address="Deccan, Pune", assigned_to="exec-07", status="on_hold"),
        ]
        additional_shipments = [
            Shipment(id="SH-830", recipient="Riya Bhosale", address="Bavdhan, Pune", assigned_to="exec-07", status="out_for_delivery", scheduled_slot_id="slot-demo-a"),
            Shipment(id="SH-831", recipient="Karan Sethi", address="Pimple Saudagar, Pune", assigned_to="exec-03", status="out_for_delivery", scheduled_slot_id="slot-demo-b"),
            Shipment(id="SH-832", recipient="Ira Fernandes", address="Mundhwa, Pune", assigned_to="exec-02", status="delivery_failed", scheduled_slot_id="slot-17"),
            Shipment(id="SH-833", recipient="Manav Shah", address="Dhanori, Pune", assigned_to="exec-02", status="out_for_delivery", scheduled_slot_id="slot-demo-c"),
            Shipment(id="SH-834", recipient="Aisha Khan", address="Model Colony, Pune", assigned_to="exec-03", status="delivered"),
            Shipment(id="SH-835", recipient="Rohan Iyer", address="Warje, Pune", assigned_to="exec-07", status="rescheduled", scheduled_slot_id="slot-demo-d"),
            Shipment(id="SH-836", recipient="Pooja Nair", address="Kondhwa, Pune", assigned_to="exec-07", status="out_for_delivery", scheduled_slot_id="slot-demo-b"),
            Shipment(id="SH-837", recipient="Zoya Merchant", address="Yerawada, Pune", assigned_to="exec-02", status="out_for_delivery", scheduled_slot_id="slot-demo-a"),
            Shipment(id="SH-838", recipient="Neil D'Souza", address="Bhosari, Pune", assigned_to="exec-03", status="on_hold"),
            Shipment(id="SH-839", recipient="Tara Kulkarni", address="Pimple Nilakh, Pune", assigned_to="exec-03", status="out_for_delivery", scheduled_slot_id="slot-demo-d"),
            Shipment(id="SH-840", recipient="Vikram Jagtap", address="Magarpatta, Pune", assigned_to="exec-02", status="delivered"),
            Shipment(id="SH-841", recipient="Anika Sen", address="Shivaji Nagar, Pune", assigned_to="exec-07", status="out_for_delivery", scheduled_slot_id="slot-demo-c"),
            Shipment(id="SH-842", recipient="Sameer Shaikh", address="Chinchwad, Pune", assigned_to="exec-03", status="delivery_failed", scheduled_slot_id="slot-14"),
            Shipment(id="SH-843", recipient="Mira Apte", address="Pune Camp, Pune", assigned_to="exec-02", status="out_for_delivery", scheduled_slot_id="slot-demo-d"),
            Shipment(id="SH-844", recipient="Yash Deshmukh", address="Balewadi, Pune", assigned_to="exec-03", status="rescheduled", scheduled_slot_id="slot-demo-c"),
            Shipment(id="SH-845", recipient="Leena Thomas", address="Katraj, Pune", assigned_to="exec-07", status="cancelled"),
            Shipment(id="SH-846", recipient="Omkar Sane", address="Pashan Sus Road, Pune", assigned_to="exec-03", status="out_for_delivery", scheduled_slot_id="slot-demo-a"),
            Shipment(id="SH-847", recipient="Nisha Kapoor", address="Fatima Nagar, Pune", assigned_to="exec-02", status="out_for_delivery", scheduled_slot_id="slot-demo-b"),
            Shipment(id="SH-848", recipient="Eshan More", address="Vishrantwadi, Pune", assigned_to="exec-07", status="delivered"),
            Shipment(id="SH-849", recipient="Sana Merchant", address="Keshav Nagar, Pune", assigned_to="exec-02", status="out_for_delivery", scheduled_slot_id="slot-demo-c"),
        ]
        for shipment in shipments:
            if session.get(Shipment, shipment.id) is None:
                session.add(shipment)
        for shipment in additional_shipments:
            if session.get(Shipment, shipment.id) is None:
                session.add(shipment)
        session.flush()

        # Seed supporting demo history once, without changing shipment state or
        # duplicating records after an app restart.
        audit_rows = [
            ("SH-611", "exec-02", "slot_pending", "Reschedule requested; waiting for an available slot."),
            ("SH-758", "exec-02", "delivery_failed", "Recipient unavailable; another delivery attempt is needed."),
            ("SH-769", "exec-07", "delivered", "Shipment delivered to the recipient."),
            ("SH-781", "exec-03", "rescheduled", "Delivery moved to the next available window."),
            ("SH-793", "exec-02", "cancelled", "Shipment cancelled before delivery."),
            ("SH-824", "exec-07", "damage_reported", "Package damage reported; shipment placed on hold for inspection."),
        ]
        event_for_status = {
            "out_for_delivery": ("out_for_delivery", "Shipment assigned to the delivery route."),
            "delivery_failed": ("delivery_failed", "Recipient unavailable; another delivery attempt is needed."),
            "delivered": ("delivered", "Shipment delivered to the recipient."),
            "rescheduled": ("rescheduled", "Delivery moved to a new delivery window."),
            "cancelled": ("cancelled", "Shipment cancelled before delivery."),
            "on_hold": ("damage_reported", "Package damage reported; shipment placed on hold for inspection."),
        }
        for shipment in additional_shipments:
            event_type, summary = event_for_status[shipment.status]
            audit_rows.append((shipment.id, shipment.assigned_to, event_type, summary))
        for shipment_id, actor_id, event_type, summary in audit_rows:
            exists = session.scalar(
                select(AuditEvent.id).where(
                    AuditEvent.shipment_id == shipment_id,
                    AuditEvent.event_type == event_type,
                ).limit(1)
            )
            if exists is None:
                session.add(AuditEvent(shipment_id=shipment_id, actor_id=actor_id, event_type=event_type, summary=summary))

        attempts = [
            ("SH-758", "exec-02", "Recipient unavailable"),
        ]
        attempts.extend(
            (shipment.id, shipment.assigned_to, "Recipient unavailable")
            for shipment in additional_shipments
            if shipment.status == "delivery_failed"
        )
        for shipment_id, executive_id, reason in attempts:
            exists = session.scalar(
                select(DeliveryAttempt.id).where(
                    DeliveryAttempt.shipment_id == shipment_id,
                    DeliveryAttempt.executive_id == executive_id,
                    DeliveryAttempt.reason == reason,
                ).limit(1)
            )
            if exists is None:
                session.add(DeliveryAttempt(shipment_id=shipment_id, executive_id=executive_id, reason=reason))

        incidents = [
            ("demo-incident-sh824", "SH-824", "exec-07", "Outer carton is crushed and one corner is open; contents need inspection."),
        ]
        incidents.extend(
            (f"demo-incident-{shipment.id.lower()}", shipment.id, shipment.assigned_to, "Outer carton is torn; possible product damage requires inspection.")
            for shipment in additional_shipments
            if shipment.status == "on_hold"
        )
        for incident_id, shipment_id, executive_id, description in incidents:
            if session.get(DamageIncident, incident_id) is None:
                session.add(DamageIncident(
                    id=incident_id,
                    shipment_id=shipment_id,
                    executive_id=executive_id,
                    description=description,
                ))

        notifications = [
            ("dispatch", "Slot unavailable", "SH-611 needs a new delivery window.", "SH-611"),
            ("dispatch", "Failed delivery", "SH-758: recipient unavailable; follow-up is needed.", "SH-758"),
            ("dispatch", "Rescheduled delivery", "SH-781 has a new delivery window.", "SH-781"),
            ("customer_demo", "New delivery window", "Your SH-781 delivery is planned for tomorrow.", "SH-781"),
            ("dispatch", "Damage needs review", "SH-824: inspect the damaged package before delivery.", "SH-824"),
        ]
        for shipment in additional_shipments:
            if shipment.status == "delivery_failed":
                notifications.append(("dispatch", "Failed delivery", f"{shipment.id}: recipient unavailable; follow-up is needed.", shipment.id))
            elif shipment.status == "rescheduled":
                notifications.extend([
                    ("dispatch", "Rescheduled delivery", f"{shipment.id} has a new delivery window.", shipment.id),
                    ("customer_demo", "New delivery window", f"Your {shipment.id} delivery has been rescheduled.", shipment.id),
                ])
            elif shipment.status == "on_hold":
                notifications.append(("dispatch", "Damage needs review", f"{shipment.id}: inspect the damaged package before delivery.", shipment.id))
        for audience, title, body, shipment_id in notifications:
            exists = session.scalar(
                select(Notification.id).where(
                    Notification.shipment_id == shipment_id,
                    Notification.audience == audience,
                    Notification.title == title,
                ).limit(1)
            )
            if exists is None:
                session.add(Notification(audience=audience, title=title, body=body, shipment_id=shipment_id))
