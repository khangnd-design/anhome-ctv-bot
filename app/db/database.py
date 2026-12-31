from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db.models import (
    Base,
    BotSettings,
    DEFAULT_GOLDEN_HOURS_JSON,
    DEFAULT_SOURCE_ZALO_GROUPS_JSON,
    PlatformStatus,
)


def _ensure_data_dir() -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)


def create_db_engine(url: str):
    if not url.startswith("sqlite+aiosqlite:"):
        return create_async_engine(url)
    db_engine = create_async_engine(url, connect_args={"timeout": 30})

    @event.listens_for(db_engine.sync_engine, "connect")
    def configure_sqlite(connection, _record):
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=15000")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    return db_engine


_ensure_data_dir()
engine = create_db_engine(settings.database_url)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

PLATFORMS = ("muse_web", "zalo", "nhatrovn", "facebook")


async def init_db(target_engine=None) -> None:
    eng = target_engine or engine
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Lightweight migration for existing SQLite DBs created before Fanpage API fields
        cols_res = await conn.execute(text("PRAGMA table_info(settings)"))
        existing_cols = {row[1] for row in cols_res.fetchall()}
        if "auto_scrape_zalo_groups" not in existing_cols:
            await conn.execute(text("ALTER TABLE settings ADD COLUMN auto_scrape_zalo_groups BOOLEAN NOT NULL DEFAULT 1"))
        if "zalo_group_scrape_interval_minutes" not in existing_cols:
            await conn.execute(text("ALTER TABLE settings ADD COLUMN zalo_group_scrape_interval_minutes INTEGER NOT NULL DEFAULT 15"))
        if "fb_verify_token" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN fb_verify_token VARCHAR(120) DEFAULT 'anhome_ctv_verify'")
            )
        if "fb_page_access_token" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN fb_page_access_token TEXT DEFAULT ''")
            )
        if "auto_replace_contact_name" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN auto_replace_contact_name BOOLEAN DEFAULT 1")
            )
        if "fb_browser_channel" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN fb_browser_channel VARCHAR(32) DEFAULT 'chrome'")
            )
        if "auto_reply_fb_messenger" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN auto_reply_fb_messenger BOOLEAN NOT NULL DEFAULT 0")
            )
        if "rental_trigger_enabled" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN rental_trigger_enabled BOOLEAN NOT NULL DEFAULT 1")
            )
        if "rental_trigger_keywords" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN rental_trigger_keywords TEXT NOT NULL DEFAULT ''")
            )
        if "source_zalo_groups_json" not in existing_cols:
            await conn.execute(
                text(
                    "ALTER TABLE settings ADD COLUMN source_zalo_groups_json TEXT NOT NULL "
                    f"DEFAULT '{DEFAULT_SOURCE_ZALO_GROUPS_JSON}'"
                )
            )
        if "golden_hours_enabled" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN golden_hours_enabled BOOLEAN NOT NULL DEFAULT 1")
            )
        if "golden_hours_json" not in existing_cols:
            await conn.execute(
                text(
                    "ALTER TABLE settings ADD COLUMN golden_hours_json TEXT NOT NULL "
                    f"DEFAULT '{DEFAULT_GOLDEN_HOURS_JSON}'"
                )
            )
        if "auto_notify_guide_to_customer" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN auto_notify_guide_to_customer BOOLEAN NOT NULL DEFAULT 0")
            )
        if "target_fb_group_meta_json" not in existing_cols:
            await conn.execute(
                text("ALTER TABLE settings ADD COLUMN target_fb_group_meta_json TEXT NOT NULL DEFAULT '{}'")
            )
        conversation_cols = await conn.execute(text("PRAGMA table_info(conversations)"))
        if "room_context_json" not in {row[1] for row in conversation_cols}:
            await conn.execute(text("ALTER TABLE conversations ADD COLUMN room_context_json TEXT NOT NULL DEFAULT '{}'"))
        message_cols = await conn.execute(text("PRAGMA table_info(messages)"))
        if "source_fingerprint" not in {row[1] for row in message_cols}:
            await conn.execute(text("ALTER TABLE messages ADD COLUMN source_fingerprint VARCHAR(64)"))
        room_cols_res = await conn.execute(text("PRAGMA table_info(rooms)"))
        existing_room_cols = {row[1] for row in room_cols_res.fetchall()}
        if "source_region" not in existing_room_cols:
            await conn.execute(text("ALTER TABLE rooms ADD COLUMN source_region VARCHAR(64) NOT NULL DEFAULT ''"))
        if "exact_address" not in existing_room_cols:
            await conn.execute(
                text("ALTER TABLE rooms ADD COLUMN exact_address VARCHAR(255) DEFAULT ''")
            )
        lead_cols_res = await conn.execute(text("PRAGMA table_info(leads)"))
        existing_lead_cols = {row[1] for row in lead_cols_res.fetchall()}
        lead_migrations = (
            ("viewing_date", "VARCHAR(64) DEFAULT ''"),
            ("lead_source", "VARCHAR(64) DEFAULT 'Facebook'"),
            ("occupants_count", "INTEGER DEFAULT 2"),
            ("vehicles_count", "INTEGER DEFAULT 2"),
            ("move_in_timeline", "VARCHAR(64) DEFAULT 'Xem xong mới chọn'"),
            ("pet_status", "VARCHAR(32) DEFAULT 'Chưa biết'"),
            ("guide_name", "VARCHAR(160) DEFAULT ''"),
            ("guide_phone", "VARCHAR(32) DEFAULT ''"),
            ("guide_notified_customer_at", "DATETIME"),
            ("result_feedback", "TEXT DEFAULT ''"),
        )
        for col_name, col_ddl in lead_migrations:
            if col_name not in existing_lead_cols:
                await conn.execute(text(f"ALTER TABLE leads ADD COLUMN {col_name} {col_ddl}"))

    session_factory = (
        async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        if target_engine is not None
        else AsyncSessionLocal
    )
    async with session_factory() as session:
        existing_settings = await session.get(BotSettings, 1)
        if existing_settings is None:
            session.add(
                BotSettings(
                    id=1,
                    llm_provider=settings.llm_provider,
                    muse_web_url=settings.muse_web_url,
                    ollama_base_url=settings.ollama_base_url,
                    ollama_model=settings.ollama_model,
                    openai_base_url=settings.openai_base_url,
                    openai_api_key=settings.openai_api_key,
                    openai_model=settings.openai_model,
                )
            )

        existing_platforms = set(
            (await session.execute(select(PlatformStatus.platform))).scalars().all()
        )
        for platform in PLATFORMS:
            if platform not in existing_platforms:
                session.add(
                    PlatformStatus(
                        platform=platform,
                        status="not_logged_in",
                        message="Chưa đăng nhập phiên trình duyệt",
                    )
                )
        await session.commit()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
