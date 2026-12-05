from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Project, ProjectBomItem


class ProjectService:
    """Repository layer for Project & BOM entities (Phase 2 UI/checkout ready)."""

    @staticmethod
    async def list_projects(session: AsyncSession) -> list[Project]:
        stmt = select(Project).order_by(Project.created_at.desc())
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def list_bom_items(session: AsyncSession, project_id: int) -> list[ProjectBomItem]:
        stmt = select(ProjectBomItem).where(ProjectBomItem.project_id == project_id)
        return list((await session.execute(stmt)).scalars().all())
