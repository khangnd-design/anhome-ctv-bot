from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


DEFAULT_SOURCE_ZALO_GROUPS_JSON = (
    '['
    '{"name": "Group CTV hỏi đáp", "url": "https://zalo.me/g/zrbfgcq2aeagrvaz3jns"}, '
    '{"name": "KHU SÀI GÒN", "url": "https://zalo.me/g/kj2nuo3kmjo1twkbykev"}, '
    '{"name": "KHU BÌNH DƯƠNG", "url": "https://zalo.me/g/onzpsjso494ngo1be0kk"}, '
    '{"name": "KHU HÀ NỘI", "url": "https://zalo.me/g/c38xx0vkarxclyiactk1"}'
    ']'
)
DEFAULT_GOLDEN_HOURS_JSON = '["06:30", "11:45", "20:45", "00:00"]'


class BotSettings(Base):
    __tablename__ = "settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    ctv_name: Mapped[str] = mapped_column(String(120), default="")
    ctv_phone: Mapped[str] = mapped_column(String(32), default="")
    coordinator_zalo_name: Mapped[str] = mapped_column(String(120), default="")
    source_fb_groups_json: Mapped[str] = mapped_column(Text, default="[]")
    source_zalo_groups_json: Mapped[str] = mapped_column(Text, default=DEFAULT_SOURCE_ZALO_GROUPS_JSON)
    auto_scrape_zalo_groups: Mapped[bool] = mapped_column(Boolean, default=True)
    zalo_group_scrape_interval_minutes: Mapped[int] = mapped_column(Integer, default=15)
    target_fb_groups_json: Mapped[str] = mapped_column(Text, default="[]")
    target_fb_group_meta_json: Mapped[str] = mapped_column(Text, default="{}")
    golden_hours_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    golden_hours_json: Mapped[str] = mapped_column(Text, default=DEFAULT_GOLDEN_HOURS_JSON)

    max_posts_per_day: Mapped[int] = mapped_column(Integer, default=10)
    min_delay_minutes: Mapped[int] = mapped_column(Integer, default=15)
    max_delay_minutes: Mapped[int] = mapped_column(Integer, default=45)

    llm_provider: Mapped[str] = mapped_column(String(32), default="muse_web")
    muse_web_url: Mapped[str] = mapped_column(String(255), default="https://muse.ai")
    ollama_base_url: Mapped[str] = mapped_column(String(255), default="http://localhost:11434")
    ollama_model: Mapped[str] = mapped_column(String(80), default="qwen2.5:7b")
    openai_base_url: Mapped[str] = mapped_column(String(255), default="")
    openai_api_key: Mapped[str] = mapped_column(String(255), default="")
    openai_model: Mapped[str] = mapped_column(String(80), default="gpt-4o-mini")

    # Official Facebook Fanpage Messenger API (safe mode - no personal FB Playwright login)
    fb_verify_token: Mapped[str] = mapped_column(String(120), default="anhome_ctv_verify")
    fb_page_access_token: Mapped[str] = mapped_column(Text, default="")

    # Safe-mode toggles (False = require human approval on Dashboard)
    emergency_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_replace_contact_name: Mapped[bool] = mapped_column(Boolean, default=True)
    fb_browser_channel: Mapped[str] = mapped_column(String(32), default="chrome")
    auto_post_groups: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_reply_fb_messenger: Mapped[bool] = mapped_column(Boolean, default=False)
    rental_trigger_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    rental_trigger_keywords: Mapped[str] = mapped_column(Text, default="")
    auto_submit_nhatrovn: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_notify_coordinator: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_notify_guide_to_customer: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_followup: Mapped[bool] = mapped_column(Boolean, default=False)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class Room(Base):
    __tablename__ = "rooms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_post_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    source_group_url: Mapped[str] = mapped_column(String(500), default="")
    source_region: Mapped[str] = mapped_column(String(64), default="")
    region: Mapped[str] = mapped_column(String(64), default="Hồ Chí Minh", index=True)
    district: Mapped[str] = mapped_column(String(120), default="", index=True)
    exact_address: Mapped[str] = mapped_column(String(255), default="")
    price_vnd: Mapped[int] = mapped_column(Integer, default=0, index=True)
    raw_caption: Mapped[str] = mapped_column(Text, default="")
    spun_caption: Mapped[str] = mapped_column(Text, default="")
    image_paths_json: Mapped[str] = mapped_column(Text, default="[]")
    amenities_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(32), default="available")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    posts: Mapped[list[PostQueue]] = relationship(back_populates="room", cascade="all, delete-orphan")


class ZaloGroupImport(Base):
    """Persistent dedup and source references survive queue/room deletion."""

    __tablename__ = "zalo_group_imports"

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    group_key: Mapped[str] = mapped_column(String(255), index=True)
    room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id", ondelete="SET NULL"), nullable=True)
    messages_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ZaloGroupScan(Base):
    __tablename__ = "zalo_group_scans"

    group_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    last_scanned_at: Mapped[datetime] = mapped_column(DateTime)


class PostQueue(Base):
    __tablename__ = "post_queue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id"), index=True)
    target_group_url: Mapped[str] = mapped_column(String(500))
    caption_to_post: Mapped[str] = mapped_column(Text)
    image_paths_json: Mapped[str] = mapped_column(Text, default="[]")
    scheduled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending_approval", index=True)
    posted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    room: Mapped[Room] = relationship(back_populates="posts")


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(32), index=True)  # fb_messenger | zalo
    external_user_id: Mapped[str] = mapped_column(String(160), index=True)
    customer_name: Mapped[str] = mapped_column(String(160), default="Khách hàng")
    bot_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    handoff_reason: Mapped[str] = mapped_column(Text, default="")
    room_context_json: Mapped[str] = mapped_column(Text, default="{}")
    last_message_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    messages: Mapped[list[Message]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan"
    )
    leads: Mapped[list[Lead]] = relationship(back_populates="conversation")


class MessengerThreadScan(Base):
    """Durable retries and decisions for one Messenger thread/preview pair."""

    __tablename__ = "messenger_thread_scans"

    thread_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    preview_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    thread_url: Mapped[str] = mapped_column(String(500))
    customer_name: Mapped[str] = mapped_column(String(160))
    preview: Mapped[str] = mapped_column(Text, default="")
    is_request: Mapped[bool] = mapped_column(Boolean, default=False)
    is_spam: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="pending_unreplied", index=True)
    accepted_batch_json: Mapped[str] = mapped_column(Text, default="")
    reply_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    role: Mapped[str] = mapped_column(String(32))  # user | assistant | human_agent
    content: Mapped[str] = mapped_column(Text)
    source_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class Lead(Base):
    __tablename__ = "leads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("conversations.id"), nullable=True, index=True
    )
    room_id: Mapped[Optional[int]] = mapped_column(ForeignKey("rooms.id"), nullable=True)
    customer_name: Mapped[str] = mapped_column(String(160), default="Khách hàng")
    customer_phone: Mapped[str] = mapped_column(String(32), index=True)
    viewing_date: Mapped[str] = mapped_column(String(64), default="")
    viewing_time: Mapped[str] = mapped_column(String(120), default="")
    preferred_area: Mapped[str] = mapped_column(String(160), default="")
    budget_vnd: Mapped[int] = mapped_column(Integer, default=0)
    room_summary: Mapped[str] = mapped_column(Text, default="")
    lead_source: Mapped[str] = mapped_column(String(64), default="Facebook")
    occupants_count: Mapped[int] = mapped_column(Integer, default=2)
    vehicles_count: Mapped[int] = mapped_column(Integer, default=2)
    move_in_timeline: Mapped[str] = mapped_column(String(64), default="Xem xong mới chọn")
    pet_status: Mapped[str] = mapped_column(String(32), default="Chưa biết")
    guide_name: Mapped[str] = mapped_column(String(160), default="")
    guide_phone: Mapped[str] = mapped_column(String(32), default="")
    guide_notified_customer_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    result_feedback: Mapped[str] = mapped_column(Text, default="")

    nhatrovn_lead_id: Mapped[str] = mapped_column(String(80), default="")
    nhatrovn_status: Mapped[str] = mapped_column(
        String(32), default="pending_approval", index=True
    )  # pending_approval | approved | submitted | viewing_scheduled | viewed_not_closed | success | cancelled

    coordinator_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    followup_scheduled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    followup_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    conversation: Mapped[Optional[Conversation]] = relationship(back_populates="leads")
    commission: Mapped[Optional[Commission]] = relationship(
        back_populates="lead", uselist=False, cascade="all, delete-orphan"
    )


class Commission(Base):
    __tablename__ = "commissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), unique=True, index=True)
    room_price_vnd: Mapped[int] = mapped_column(Integer)
    contract_months: Mapped[int] = mapped_column(Integer, default=6)
    gross_commission_vnd: Mapped[int] = mapped_column(Integer)
    pit_tax_vnd: Mapped[int] = mapped_column(Integer)
    net_commission_vnd: Mapped[int] = mapped_column(Integer)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    payout_wednesday_date: Mapped[datetime] = mapped_column(Date)
    payout_status: Mapped[str] = mapped_column(String(32), default="pending")  # pending | paid

    lead: Mapped[Lead] = relationship(back_populates="commission")


class PlatformStatus(Base):
    __tablename__ = "platform_statuses"

    platform: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), default="not_logged_in")
    message: Mapped[str] = mapped_column(Text, default="Chưa đăng nhập")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
