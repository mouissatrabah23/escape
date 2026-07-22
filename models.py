"""
Async SQLAlchemy ORM models + engine/session helpers for YaqadhaDZ.
"""
from __future__ import annotations

import enum
from datetime import datetime, timezone

from sqlalchemy import DateTime, Enum, Float, ForeignKey, Integer, String, Text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

import config


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class UserRole(str, enum.Enum):
    CITIZEN = "citizen"
    VOLUNTEER = "volunteer"
    ADMIN = "admin"


class FireSource(str, enum.Enum):
    NASA_FIRMS = "NASA_FIRMS"
    CITIZEN = "Citizen"


class IncidentStatus(str, enum.Enum):
    # Nominal/low-confidence NASA_FIRMS detections land here first — not
    # shown to citizens and no proactive alerts sent — until an admin
    # confirms them or they age out unconfirmed. High-confidence FIRMS
    # detections and citizen/admin-simulated fires go straight to ACTIVE.
    PENDING = "pending"
    ACTIVE = "active"
    CONTAINED = "contained"
    RESOLVED = "resolved"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(Integer, unique=True, index=True, nullable=False)
    phone_number: Mapped[str | None] = mapped_column(String(32), nullable=True)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, native_enum=False), default=UserRole.CITIZEN, nullable=False
    )
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_updated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    wilaya: Mapped[str | None] = mapped_column(String(64), nullable=True)
    baladiya: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    evacuation_logs: Mapped[list["EvacuationLog"]] = relationship(back_populates="user")

    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None


class Incident(Base):
    __tablename__ = "incidents"

    incident_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    confidence_score: Mapped[float] = mapped_column(Float, default=0.5)
    fire_source: Mapped[FireSource] = mapped_column(Enum(FireSource, native_enum=False), nullable=False)
    status: Mapped[IncidentStatus] = mapped_column(
        Enum(IncidentStatus, native_enum=False), default=IncidentStatus.ACTIVE
    )
    wind_speed_kmh: Mapped[float | None] = mapped_column(Float, nullable=True)
    wind_deg: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    evacuation_logs: Mapped[list["EvacuationLog"]] = relationship(back_populates="incident")


class EvacuationLog(Base):
    __tablename__ = "evacuation_logs"

    log_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incidents.incident_id"), nullable=True)
    safe_route_geojson: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship(back_populates="evacuation_logs")
    incident: Mapped["Incident | None"] = relationship(back_populates="evacuation_logs")


engine = create_async_engine(config.DATABASE_URL, echo=False)
async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
