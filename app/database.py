from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy import event, inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlmodel import SQLModel

from app.config import get_settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _attach_sqlite_pragmas(engine: AsyncEngine, database_url: str) -> None:
    if not database_url.startswith("sqlite"):
        return

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.close()


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        if settings.sqlite_file_path is not None:
            settings.sqlite_file_path.parent.mkdir(parents=True, exist_ok=True)
        connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
        _engine = create_async_engine(
            settings.database_url,
            echo=False,
            future=True,
            connect_args=connect_args,
        )
        _attach_sqlite_pragmas(_engine, settings.database_url)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    return _session_factory


async def configure_engine(database_url: str) -> AsyncEngine:
    """Reconfigure engine and session factory (used primarily in test fixtures)."""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    if database_url.startswith("sqlite") and ":///" in database_url and ":memory:" not in database_url:
        from pathlib import Path

        raw_path = database_url.split(":///", 1)[-1]
        Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    _engine = create_async_engine(
        database_url,
        echo=False,
        future=True,
        connect_args=connect_args,
    )
    _attach_sqlite_pragmas(_engine, database_url)
    _session_factory = async_sessionmaker(
        bind=_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    return _engine


def _ensure_legacy_columns(sync_conn: Any) -> None:
    from app.services.category_resolver_service import CategoryResolverService

    inspector = inspect(sync_conn)
    if inspector.has_table("items"):
        existing_cols = {col["name"] for col in inspector.get_columns("items")}
        if "unassigned_quantity" not in existing_cols:
            sync_conn.execute(
                text("ALTER TABLE items ADD COLUMN unassigned_quantity FLOAT NOT NULL DEFAULT 0.0")
            )
        if "crop_image_path" not in existing_cols:
            sync_conn.execute(
                text("ALTER TABLE items ADD COLUMN crop_image_path VARCHAR(512)")
            )
        if "preview_mode" not in existing_cols:
            sync_conn.execute(
                text("ALTER TABLE items ADD COLUMN preview_mode VARCHAR(24) NOT NULL DEFAULT 'FOOTPRINT'")
            )
    if inspector.has_table("storage_locations"):
        loc_cols = {col["name"] for col in inspector.get_columns("storage_locations")}
        if "location_type" not in loc_cols:
            sync_conn.execute(
                text("ALTER TABLE storage_locations ADD COLUMN location_type VARCHAR(24) NOT NULL DEFAULT 'STANDARD'")
            )
        if "collection_annotations" not in loc_cols:
            sync_conn.execute(
                text("ALTER TABLE storage_locations ADD COLUMN collection_annotations JSON NOT NULL DEFAULT '[]'")
            )
        if "visual_bbox" not in loc_cols:
            sync_conn.execute(
                text("ALTER TABLE storage_locations ADD COLUMN visual_bbox JSON")
            )
        if "hierarchy_type" not in loc_cols:
            sync_conn.execute(
                text(
                    "ALTER TABLE storage_locations ADD COLUMN hierarchy_type VARCHAR(24) NOT NULL DEFAULT 'cabinet'"
                )
            )
            sync_conn.execute(
                text(
                    "UPDATE storage_locations SET hierarchy_type = CASE "
                    "WHEN UPPER(COALESCE(location_type, '')) = 'COLLECTION' THEN 'collection' "
                    "WHEN parent_id IS NULL THEN 'cabinet' "
                    "ELSE 'bin' END"
                )
            )
        if "custom_type_label" not in loc_cols:
            sync_conn.execute(
                text("ALTER TABLE storage_locations ADD COLUMN custom_type_label VARCHAR(64)")
            )
    if inspector.has_table("items"):
        item_cols = {col["name"] for col in inspector.get_columns("items")}
        if "deleted_at" not in item_cols:
            sync_conn.execute(text("ALTER TABLE items ADD COLUMN deleted_at DATETIME"))
            sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_items_deleted_at ON items (deleted_at)"))
        if "deleted_by_user_id" not in item_cols:
            sync_conn.execute(text("ALTER TABLE items ADD COLUMN deleted_by_user_id INTEGER"))
    if inspector.has_table("categories"):
        cat_cols = {col["name"] for col in inspector.get_columns("categories")}
        if "slug" not in cat_cols or "name_en" not in cat_cols or "name" in cat_cols:
            CategoryResolverService.migrate_and_deduplicate_categories_sync(sync_conn)
    if inspector.has_table("projects"):
        proj_cols = {col["name"] for col in inspector.get_columns("projects")}
        if "owner_user_id" not in proj_cols:
            sync_conn.execute(
                text("ALTER TABLE projects ADD COLUMN owner_user_id INTEGER NOT NULL DEFAULT 1")
            )
        if "visibility" not in proj_cols:
            sync_conn.execute(
                text("ALTER TABLE projects ADD COLUMN visibility VARCHAR(16) NOT NULL DEFAULT 'private'")
            )
    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "dashboard_layout" not in user_cols:
            sync_conn.execute(
                text("ALTER TABLE users ADD COLUMN dashboard_layout JSON")
            )
        if "bio" not in user_cols:
            sync_conn.execute(
                text("ALTER TABLE users ADD COLUMN bio VARCHAR(500)")
            )
        if "avatar_type" not in user_cols:
            sync_conn.execute(
                text(
                    "ALTER TABLE users ADD COLUMN avatar_type VARCHAR(24) NOT NULL DEFAULT 'initials'"
                )
            )
        if "avatar_value" not in user_cols:
            sync_conn.execute(
                text("ALTER TABLE users ADD COLUMN avatar_value VARCHAR(255)")
            )
        if "avatar_color" not in user_cols:
            sync_conn.execute(
                text("ALTER TABLE users ADD COLUMN avatar_color VARCHAR(16)")
            )
        if "theme_preference" not in user_cols:
            sync_conn.execute(
                text("ALTER TABLE users ADD COLUMN theme_preference VARCHAR(64)")
            )
    if inspector.has_table("wiki_pages"):
        wiki_cols = {col["name"] for col in inspector.get_columns("wiki_pages")}
        if "sources" not in wiki_cols:
            sync_conn.execute(
                text("ALTER TABLE wiki_pages ADD COLUMN sources JSON NOT NULL DEFAULT '[]'")
            )
        if "file_mtime_ns" not in wiki_cols:
            sync_conn.execute(
                text("ALTER TABLE wiki_pages ADD COLUMN file_mtime_ns INTEGER NOT NULL DEFAULT 0")
            )
    if inspector.has_table("project_assets"):
        asset_cols = {col["name"] for col in inspector.get_columns("project_assets")}
        if "is_pinned" not in asset_cols:
            sync_conn.execute(
                text("ALTER TABLE project_assets ADD COLUMN is_pinned BOOLEAN NOT NULL DEFAULT 0")
            )
        if "tags" not in asset_cols:
            sync_conn.execute(
                text("ALTER TABLE project_assets ADD COLUMN tags JSON NOT NULL DEFAULT '[]'")
            )
    if inspector.has_table("project_links"):
        link_cols = {col["name"] for col in inspector.get_columns("project_links")}
        if "is_pinned" not in link_cols:
            sync_conn.execute(
                text("ALTER TABLE project_links ADD COLUMN is_pinned BOOLEAN NOT NULL DEFAULT 0")
            )
        if "tags" not in link_cols:
            sync_conn.execute(
                text("ALTER TABLE project_links ADD COLUMN tags JSON NOT NULL DEFAULT '[]'")
            )
    if inspector.has_table("bambu_printers"):
        bambu_cols = {col["name"] for col in inspector.get_columns("bambu_printers")}
        if "nickname" not in bambu_cols:
            sync_conn.execute(
                text("ALTER TABLE bambu_printers ADD COLUMN nickname VARCHAR(120)")
            )
    if sync_conn.dialect.name == "sqlite":
        sync_conn.execute(
            text(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS document_index USING fts5(
                    doc_id UNINDEXED,
                    source_type UNINDEXED,
                    slug UNINDEXED,
                    title,
                    body,
                    tags,
                    tokenize='unicode61'
                )
                """
            )
        )


async def init_db() -> None:
    """Ensure all SQLModel tables exist (safe idempotent fallback alongside Alembic)."""
    import app.models  # noqa: F401

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
        await conn.run_sync(_ensure_legacy_columns)


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        yield session
