from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session_factory
from app.models import (
    Item,
    ItemStock,
    Project,
    ProjectBomItem,
    ProjectCollaborator,
    ProjectStatus,
    RestockStatus,
    Role,
    TransactionReason,
    User,
    utcnow,
)
from app.services.inventory_service import InventoryService, ItemSummaryView

if TYPE_CHECKING:
    from app.services.auth_service import CurrentUserContext

AvailabilityStatus = Literal["ok", "partial", "missing"]
ProjectVisibility = Literal["private", "public"]
EffectiveProjectRole = Literal["none", "viewer", "editor", "owner"]
VALID_PROJECT_VISIBILITIES: tuple[ProjectVisibility, ...] = ("private", "public")


def normalize_project_visibility(raw: str | None) -> ProjectVisibility:
    if raw is None or not str(raw).strip():
        return "private"
    norm = str(raw).strip().lower()
    if norm == "private":
        return "private"
    if norm == "public":
        return "public"
    raise ValueError("invalid_visibility")


@dataclass
class CollaboratorView:
    collaborator: ProjectCollaborator
    user: User


@dataclass
class BomLineView:
    bom: ProjectBomItem
    item: Item
    summary: ItemSummaryView
    required: float
    available: float
    shortage: float
    status: AvailabilityStatus

    @property
    def location_ids(self) -> list[int]:
        return [loc.id for st, loc, _ in self.summary.stocks if loc.id is not None and st.quantity > 0]


@dataclass
class ProjectAvailability:
    project: Project
    lines: list[BomLineView]
    overall_status: AvailabilityStatus
    ok_count: int
    partial_count: int
    missing_count: int

    @property
    def shortage_lines(self) -> list[BomLineView]:
        return [ln for ln in self.lines if ln.shortage > 0]

    @property
    def location_ids(self) -> list[int]:
        out: list[int] = []
        for ln in self.lines:
            for lid in ln.location_ids:
                if lid not in out:
                    out.append(lid)
        return out


@dataclass
class CheckoutLineResult:
    item_id: int
    item_name: str
    required: float
    deducted: float
    shortage: float


@dataclass
class CheckoutResult:
    project_id: int
    lines: list[CheckoutLineResult] = field(default_factory=list)
    touched_location_ids: list[int] = field(default_factory=list)

    @property
    def total_deducted(self) -> float:
        return sum(ln.deducted for ln in self.lines)

    @property
    def short_lines(self) -> list[CheckoutLineResult]:
        return [ln for ln in self.lines if ln.shortage > 0]


def _classify(required: float, available: float) -> AvailabilityStatus:
    if available >= required:
        return "ok"
    if available > 0:
        return "partial"
    return "missing"


class ProjectService:
    """Project & BOM management: CRUD, availability check, restock hand-off and checkout."""

    # ------------------------------------------------------------------ projects

    @staticmethod
    async def list_projects(session: AsyncSession) -> list[Project]:
        stmt = select(Project).order_by(Project.created_at.desc(), Project.id.desc())
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def list_visible_projects(
        session: AsyncSession,
        current_user: CurrentUserContext,
    ) -> list[Project]:
        if not current_user.has_any_permission("project:read", "project:use", "project:read_public"):
            return []
        if current_user.has_permission("system:admin"):
            stmt = select(Project).order_by(Project.created_at.desc(), Project.id.desc())
            return list((await session.execute(stmt)).scalars().all())
        is_guest = current_user.role.name == "guest" or current_user.id <= 0
        clauses = []
        if not is_guest and current_user.id > 0:
            collab_subq = select(ProjectCollaborator.project_id).where(
                ProjectCollaborator.user_id == current_user.id
            )
            clauses.append(Project.owner_user_id == current_user.id)
            clauses.append(Project.id.in_(collab_subq))
        if (is_guest and current_user.has_permission("project:read_public")) or not is_guest:
            clauses.append(Project.visibility == "public")
        if not clauses:
            return []
        stmt = (
            select(Project)
            .where(or_(*clauses))
            .order_by(Project.created_at.desc(), Project.id.desc())
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def get_collaborator(
        session: AsyncSession,
        project_id: int,
        user_id: int,
    ) -> ProjectCollaborator | None:
        stmt = select(ProjectCollaborator).where(
            ProjectCollaborator.project_id == project_id,
            ProjectCollaborator.user_id == user_id,
        )
        return (await session.execute(stmt)).scalars().first()

    @staticmethod
    async def _coerce_user_context(
        session: AsyncSession,
        user_or_ctx: CurrentUserContext | User,
    ) -> CurrentUserContext:
        from app.services.auth_service import CurrentUserContext as _Ctx

        if isinstance(user_or_ctx, _Ctx):
            return user_or_ctx
        role: Role | None = None
        if user_or_ctx.role_id:
            role = await session.get(Role, user_or_ctx.role_id)
        if role is None:
            role = (
                await session.execute(select(Role).where(Role.name == "guest"))
            ).scalars().first() or Role(id=0, name="guest", permissions=[])
        return _Ctx(user=user_or_ctx, role=role)

    @classmethod
    async def get_effective_project_role(
        cls,
        session_or_project: AsyncSession | Project,
        project_or_user: Project | CurrentUserContext | User,
        current_user: CurrentUserContext | User | None = None,
    ) -> EffectiveProjectRole:
        """Resolve effective access level ('none' | 'viewer' | 'editor' | 'owner') for a user on a project.

        Supports both ``get_effective_project_role(session, project, user)`` and
        ``get_effective_project_role(project, user)``.
        """
        if isinstance(session_or_project, AsyncSession):
            assert isinstance(project_or_user, Project)
            assert current_user is not None
            return await cls._resolve_effective_role(
                session_or_project, project_or_user, current_user
            )
        assert isinstance(session_or_project, Project)
        assert not isinstance(project_or_user, Project)
        factory = get_session_factory()
        async with factory() as temp_session:
            return await cls._resolve_effective_role(
                temp_session, session_or_project, project_or_user
            )

    @classmethod
    async def _resolve_effective_role(
        cls,
        session: AsyncSession,
        project: Project,
        user_or_ctx: CurrentUserContext | User,
    ) -> EffectiveProjectRole:
        ctx = await cls._coerce_user_context(session, user_or_ctx)
        if ctx.has_permission("system:admin"):
            return "owner"
        is_guest = ctx.role.name == "guest" or ctx.id <= 0
        if not is_guest and ctx.id > 0 and project.owner_user_id == ctx.id:
            return "owner"
        if not is_guest and project.id is not None and ctx.id > 0:
            collab = await cls.get_collaborator(session, project.id, ctx.id)
            if collab is not None:
                if not ctx.has_any_permission("project:read", "project:use", "project:read_public"):
                    return "none"
                return collab.access_level
        vis = (project.visibility or "private").strip().lower()
        if vis == "public":
            if is_guest:
                return "viewer" if ctx.has_permission("project:read_public") else "none"
            if ctx.has_any_permission("project:read", "project:use", "project:read_public"):
                return "viewer"
        return "none"

    @classmethod
    async def can_view_project(
        cls,
        session: AsyncSession,
        project: Project,
        current_user: CurrentUserContext,
    ) -> bool:
        return (await cls.get_effective_project_role(session, project, current_user)) != "none"

    @classmethod
    async def can_edit_project(
        cls,
        session: AsyncSession,
        project: Project,
        current_user: CurrentUserContext,
    ) -> bool:
        if not current_user.has_permission("project:use"):
            return False
        role = await cls.get_effective_project_role(session, project, current_user)
        return role in ("owner", "editor")

    @staticmethod
    def can_manage_collaborators(
        project: Project,
        current_user: CurrentUserContext,
    ) -> bool:
        if current_user.has_permission("system:admin"):
            return True
        return (
            current_user.has_permission("project:use")
            and current_user.id > 0
            and project.owner_user_id == current_user.id
        )

    @staticmethod
    async def list_collaborators(
        session: AsyncSession,
        project_id: int,
    ) -> list[CollaboratorView]:
        stmt = (
            select(ProjectCollaborator, User)
            .join(User, ProjectCollaborator.user_id == User.id)
            .where(ProjectCollaborator.project_id == project_id)
            .order_by(User.display_name, User.username)
        )
        rows = (await session.execute(stmt)).all()
        return [CollaboratorView(collaborator=row[0], user=row[1]) for row in rows]

    @classmethod
    async def add_collaborator(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        user_id: int,
        role: str = "editor",
    ) -> ProjectCollaborator:
        project = await session.get(Project, project_id)
        if project is None:
            raise ValueError(f"Project {project_id} not found")
        user = await session.get(User, user_id)
        if user is None or not user.is_active or (user.id or 0) <= 0 or user.username == "guest":
            raise ValueError("user_not_found")
        if user.role_id:
            u_role = await session.get(Role, user.role_id)
            if u_role is not None and u_role.name == "guest":
                raise ValueError("user_not_found")
        if user.id == project.owner_user_id:
            raise ValueError("owner_is_already_member")
        norm_role = (role or "editor").strip().lower()
        if norm_role not in ("editor", "viewer"):
            raise ValueError("invalid_collaborator_role")
        existing = await cls.get_collaborator(session, project_id, user.id)
        if existing is not None:
            existing.role = norm_role
            await session.commit()
            await session.refresh(existing)
            return existing
        collab = ProjectCollaborator(
            project_id=project_id,
            user_id=user.id,
            role=norm_role,
        )
        session.add(collab)
        await session.commit()
        await session.refresh(collab)
        return collab

    @classmethod
    async def update_collaborator_role(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        user_id: int,
        access_level: str,
    ) -> ProjectCollaborator:
        if await session.get(Project, project_id) is None:
            raise ValueError(f"Project {project_id} not found")
        collab = await cls.get_collaborator(session, project_id, user_id)
        if collab is None:
            raise ValueError("collaborator_not_found")
        norm_role = (access_level or "").strip().lower()
        if norm_role not in ("editor", "viewer"):
            raise ValueError("invalid_collaborator_role")
        collab.role = norm_role
        await session.commit()
        await session.refresh(collab)
        return collab

    @classmethod
    async def remove_collaborator(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        user_id: int,
    ) -> None:
        collab = await cls.get_collaborator(session, project_id, user_id)
        if collab is None:
            raise ValueError("collaborator_not_found")
        await session.delete(collab)
        await session.commit()

    @staticmethod
    async def get_project(session: AsyncSession, project_id: int) -> Project | None:
        return await session.get(Project, project_id)

    @staticmethod
    async def create_project(
        session: AsyncSession,
        *,
        name: str,
        owner_user_id: int,
        description: str | None = None,
        visibility: str = "private",
        status: ProjectStatus = ProjectStatus.PLANNING,
    ) -> Project:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("Project name must not be empty")
        norm_vis = normalize_project_visibility(visibility)
        project = Project(
            name=clean[:160],
            description=(description or "").strip() or None,
            owner_user_id=owner_user_id,
            visibility=norm_vis,
            status=status,
        )
        session.add(project)
        await session.commit()
        await session.refresh(project)
        return project

    @staticmethod
    async def update_project(
        session: AsyncSession,
        project_id: int,
        *,
        name: str | None = None,
        description: str | None = None,
        visibility: str | None = None,
        status: ProjectStatus | None = None,
    ) -> Project:
        project = await session.get(Project, project_id)
        if project is None:
            raise ValueError(f"Project {project_id} not found")
        if name is not None:
            clean = name.strip()
            if not clean:
                raise ValueError("Project name must not be empty")
            project.name = clean[:160]
        if description is not None:
            project.description = description.strip() or None
        if visibility is not None:
            project.visibility = normalize_project_visibility(visibility)
        if status is not None:
            project.status = status
        await session.commit()
        await session.refresh(project)
        return project

    @staticmethod
    async def delete_project(session: AsyncSession, project_id: int) -> None:
        project = await session.get(Project, project_id)
        if project is None:
            raise ValueError(f"Project {project_id} not found")
        collabs = (
            await session.execute(
                select(ProjectCollaborator).where(ProjectCollaborator.project_id == project_id)
            )
        ).scalars().all()
        for c in collabs:
            await session.delete(c)
        boms = (
            await session.execute(select(ProjectBomItem).where(ProjectBomItem.project_id == project_id))
        ).scalars().all()
        for b in boms:
            await session.delete(b)
        await session.flush()
        await session.delete(project)
        await session.commit()

    # ---------------------------------------------------------------------- BOM

    @staticmethod
    async def list_bom_items(session: AsyncSession, project_id: int) -> list[ProjectBomItem]:
        stmt = (
            select(ProjectBomItem)
            .where(ProjectBomItem.project_id == project_id)
            .order_by(ProjectBomItem.id)
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def count_bom_items(session: AsyncSession) -> dict[int, int]:
        rows = (await session.execute(select(ProjectBomItem.project_id))).scalars().all()
        counts: dict[int, int] = {}
        for pid in rows:
            counts[int(pid)] = counts.get(int(pid), 0) + 1
        return counts

    @staticmethod
    async def resolve_item_reference(session: AsyncSession, ref: str) -> Item | None:
        """Resolve an item by numeric id, ``#id``, item code or exact name (Postel's law)."""
        text = (ref or "").strip()
        if not text:
            return None
        bare = text.lstrip("#")
        if bare.isdigit():
            item = await session.get(Item, int(bare))
            if item is not None:
                return item
        code_part = text.split(" · ", 1)[0].split(" — ", 1)[0].strip()
        item = (await session.execute(select(Item).where(Item.code == code_part))).scalars().first()
        if item is not None:
            return item
        return (await session.execute(select(Item).where(Item.name == text))).scalars().first()

    @staticmethod
    async def add_bom_item(
        session: AsyncSession,
        project_id: int,
        *,
        item_id: int,
        required_quantity: float,
        notes: str | None = None,
    ) -> ProjectBomItem:
        if await session.get(Project, project_id) is None:
            raise ValueError(f"Project {project_id} not found")
        if await session.get(Item, item_id) is None:
            raise ValueError(f"Item {item_id} not found")
        qty = float(required_quantity)
        if qty <= 0:
            raise ValueError("Required quantity must be greater than zero")
        existing = (
            await session.execute(
                select(ProjectBomItem).where(
                    ProjectBomItem.project_id == project_id,
                    ProjectBomItem.item_id == item_id,
                )
            )
        ).scalars().first()
        clean_notes = (notes or "").strip() or None
        if existing is not None:
            existing.required_quantity = float(existing.required_quantity or 0.0) + qty
            if clean_notes:
                merged = ", ".join(p for p in [existing.notes, clean_notes] if p)
                existing.notes = merged[:255]
            await session.commit()
            await session.refresh(existing)
            return existing
        bom = ProjectBomItem(
            project_id=project_id,
            item_id=item_id,
            required_quantity=qty,
            notes=clean_notes[:255] if clean_notes else None,
        )
        session.add(bom)
        await session.commit()
        await session.refresh(bom)
        return bom

    @staticmethod
    async def update_bom_item(
        session: AsyncSession,
        project_id: int,
        bom_id: int,
        *,
        required_quantity: float | None = None,
        notes: str | None = None,
    ) -> ProjectBomItem:
        bom = await session.get(ProjectBomItem, bom_id)
        if bom is None or bom.project_id != project_id:
            raise ValueError(f"BOM line {bom_id} not found")
        if required_quantity is not None:
            if float(required_quantity) <= 0:
                raise ValueError("Required quantity must be greater than zero")
            bom.required_quantity = float(required_quantity)
        if notes is not None:
            bom.notes = notes.strip()[:255] or None
        await session.commit()
        await session.refresh(bom)
        return bom

    @staticmethod
    async def remove_bom_item(session: AsyncSession, project_id: int, bom_id: int) -> None:
        bom = await session.get(ProjectBomItem, bom_id)
        if bom is None or bom.project_id != project_id:
            raise ValueError(f"BOM line {bom_id} not found")
        await session.delete(bom)
        await session.commit()

    # ------------------------------------------------------------- availability

    @classmethod
    async def compute_availability(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        locale: str = "en",
    ) -> ProjectAvailability:
        project = await session.get(Project, project_id)
        if project is None:
            raise ValueError(f"Project {project_id} not found")
        lines: list[BomLineView] = []
        for bom in await cls.list_bom_items(session, project_id):
            summary = await InventoryService.get_item_summary(session, bom.item_id, locale=locale)
            if summary is None:
                continue
            required = max(0.0, float(bom.required_quantity or 0.0))
            available = max(0.0, float(summary.total_quantity or 0.0))
            shortage = max(0.0, required - available)
            lines.append(
                BomLineView(
                    bom=bom,
                    item=summary.item,
                    summary=summary,
                    required=required,
                    available=available,
                    shortage=shortage,
                    status=_classify(required, available),
                )
            )
        ok = sum(1 for ln in lines if ln.status == "ok")
        partial = sum(1 for ln in lines if ln.status == "partial")
        missing = sum(1 for ln in lines if ln.status == "missing")
        if missing:
            overall: AvailabilityStatus = "missing"
        elif partial:
            overall = "partial"
        else:
            overall = "ok"
        return ProjectAvailability(
            project=project,
            lines=lines,
            overall_status=overall,
            ok_count=ok,
            partial_count=partial,
            missing_count=missing,
        )

    @classmethod
    async def add_shortages_to_restock(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        bom_id: int | None = None,
    ) -> int:
        """Flag BOM shortages as ``NEEDED`` on the Restock List. Returns the number of items flagged."""
        availability = await cls.compute_availability(session, project_id)
        flagged = 0
        for ln in availability.shortage_lines:
            if bom_id is not None and ln.bom.id != bom_id:
                continue
            item = ln.item
            note = f"Project '{availability.project.name}': short {ln.shortage:g} {item.unit}"
            if item.restock_status == RestockStatus.OK:
                item.restock_status = RestockStatus.NEEDED
            if item.restock_status == RestockStatus.NEEDED:
                existing_note = (item.restock_note or "").strip()
                if note not in existing_note:
                    item.restock_note = (f"{existing_note} | {note}" if existing_note else note)[:512]
            item.updated_at = utcnow()
            flagged += 1
        await session.commit()
        return flagged

    # ------------------------------------------------------------------ checkout

    @classmethod
    async def checkout(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        user_id: int,
    ) -> CheckoutResult:
        """Deduct all available BOM quantities (bins first, then unassigned stock).

        Every bin deduction is booked as a ``StockTransaction`` with
        ``reason=project_checkout``.
        """
        project = await session.get(Project, project_id)
        if project is None:
            raise ValueError(f"Project {project_id} not found")
        result = CheckoutResult(project_id=project_id)
        note = f"Project #{project_id}: {project.name}"[:255]

        for bom in await cls.list_bom_items(session, project_id):
            item = await session.get(Item, bom.item_id)
            if item is None:
                continue
            required = max(0.0, float(bom.required_quantity or 0.0))
            remaining = required
            stocks = (
                await session.execute(
                    select(ItemStock)
                    .where(ItemStock.item_id == bom.item_id, ItemStock.quantity > 0)
                    .order_by(ItemStock.quantity.desc(), ItemStock.id)
                )
            ).scalars().all()
            plan: list[tuple[int, float]] = []
            for st in stocks:
                if remaining <= 0:
                    break
                take = min(remaining, float(st.quantity or 0.0))
                if take > 0:
                    plan.append((st.storage_location_id, take))
                    remaining -= take
            deducted = 0.0
            for loc_id, take in plan:
                await InventoryService.adjust_stock(
                    session,
                    item_id=bom.item_id,
                    storage_location_id=loc_id,
                    user_id=user_id,
                    delta=-take,
                    reason=TransactionReason.PROJECT_CHECKOUT,
                    note=note,
                )
                deducted += take
                if loc_id not in result.touched_location_ids:
                    result.touched_location_ids.append(loc_id)
            if remaining > 0:
                await session.refresh(item)
                unassigned = max(0.0, float(item.unassigned_quantity or 0.0))
                take_un = min(remaining, unassigned)
                if take_un > 0:
                    await InventoryService.adjust_unassigned_stock(
                        session, item_id=bom.item_id, delta=-take_un
                    )
                    deducted += take_un
                    remaining -= take_un
            result.lines.append(
                CheckoutLineResult(
                    item_id=bom.item_id,
                    item_name=item.name,
                    required=required,
                    deducted=deducted,
                    shortage=max(0.0, remaining),
                )
            )

        await session.refresh(project)
        if project.status == ProjectStatus.PLANNING and result.total_deducted > 0:
            project.status = ProjectStatus.ACTIVE
            await session.commit()
        return result
