from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
from typing import TYPE_CHECKING, Any, Literal
import uuid
import zlib

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session_factory
from app.models import (
    Item,
    ItemStock,
    PcbAnalysis,
    Project,
    ProjectAsset,
    ProjectBomItem,
    ProjectCollaborator,
    ProjectLink,
    ProjectMoodboardNote,
    ProjectSnapshot,
    ProjectStatus,
    ProjectTask,
    ProjectTaskPriority,
    ProjectTaskStatus,
    RestockStatus,
    Role,
    TransactionReason,
    User,
    utcnow,
)
from app.services.image_service import ImageService
from app.services.inventory_service import InventoryService, ItemSummaryView
from app.services.wiki_service import WikiIndexService

if TYPE_CHECKING:
    from app.services.auth_service import CurrentUserContext

AvailabilityStatus = Literal["ok", "partial", "missing"]
ProjectVisibility = Literal["private", "public"]
EffectiveProjectRole = Literal["none", "viewer", "editor", "owner"]
VALID_PROJECT_VISIBILITIES: tuple[ProjectVisibility, ...] = ("private", "public")
VALID_PROJECT_ASSET_KINDS: tuple[str, ...] = ("schematic", "datasheet", "gallery", "file")
VALID_MOODBOARD_NOTE_KINDS: tuple[str, ...] = ("sticky_note", "palette")
VALID_PROJECT_LINK_CATEGORIES: tuple[str, ...] = (
    "repo",
    "pinout",
    "shop",
    "simulator",
    "pcb_analysis",
    "inspiration",
    "reference",
)
MAX_PROJECT_UPLOAD_BYTES = 25 * 1024 * 1024

_ALLOWED_PROJECT_EXTENSIONS: dict[str, str] = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".kicad_sch": "text/plain",
    ".kicad_pcb": "text/plain",
    ".kicad_pro": "application/json",
    ".sch": "text/plain",
    ".step": "model/step",
    ".stp": "model/step",
    ".stl": "model/stl",
    ".3mf": "model/3mf",
    ".obj": "model/obj",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
}


def _parse_moodboard_tags(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens = re.split(r"[\s,;]+", raw.strip())
    else:
        for entry in raw:
            tokens.extend(re.split(r"[\s,;]+", str(entry or "").strip()))
    cleaned: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        tag = re.sub(r"[^a-zA-Z0-9._-]+", "", tok.lstrip("#").strip()).lower()[:32]
        if tag and tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
            if len(cleaned) >= 10:
                break
    return cleaned


def _normalize_hex_color(raw_hex: str) -> str | None:
    candidate = (raw_hex or "").strip()
    if not candidate:
        return None
    if not candidate.startswith("#"):
        candidate = f"#{candidate}"
    if re.fullmatch(r"#[0-9a-fA-F]{3}", candidate):
        r, g, b = candidate[1], candidate[2], candidate[3]
        return f"#{r}{r}{g}{g}{b}{b}".upper()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", candidate):
        return candidate.upper()
    return None


def _parse_palette_swatches(
    swatch_names: list[str] | None = None,
    swatch_hexes: list[str] | None = None,
    raw_lines: str = "",
) -> list[dict[str, str]]:
    swatches: list[dict[str, str]] = []
    names = swatch_names or []
    hexes = swatch_hexes or []
    for idx, raw_hex in enumerate(hexes):
        norm_hex = _normalize_hex_color(raw_hex)
        if not norm_hex:
            continue
        label = (names[idx] if idx < len(names) else "").strip()[:48] or norm_hex
        swatches.append({"name": label, "hex": norm_hex})
        if len(swatches) >= 6:
            return swatches

    if raw_lines.strip():
        for line in raw_lines.splitlines():
            clean_line = line.strip()
            if not clean_line:
                continue
            match = re.search(r"#?[0-9a-fA-F]{6}\b|#?[0-9a-fA-F]{3}\b", clean_line)
            if not match:
                continue
            norm_hex = _normalize_hex_color(match.group(0))
            if not norm_hex:
                continue
            label_part = (clean_line[: match.start()] + " " + clean_line[match.end() :]).strip(" -:,·")
            swatches.append({"name": label_part[:48] or norm_hex, "hex": norm_hex})
            if len(swatches) >= 6:
                break
    return swatches


def _sanitize_project_filename(filename: str) -> tuple[str, str]:
    raw = Path(filename or "upload.bin").name.strip()
    lower = raw.lower()
    ext = ""
    for candidate_ext in sorted(_ALLOWED_PROJECT_EXTENSIONS.keys(), key=len, reverse=True):
        if lower.endswith(candidate_ext):
            ext = candidate_ext
            break
    if not ext:
        raise ValueError("unsupported_file_type")
    stem = raw[: len(raw) - len(ext)]
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._-")[:80] or "asset"
    return f"{safe_stem}{ext}", ext


def _extract_lightweight_indexable_text(raw_bytes: bytes, ext: str) -> str:
    """Offline dependency-free text extraction for FTS5 indexing of project datasheets & KiCad schematics."""
    if ext in (".txt", ".md", ".csv", ".json", ".kicad_sch", ".kicad_pcb", ".kicad_pro", ".sch", ".svg"):
        return raw_bytes[:120000].decode("utf-8", errors="ignore")
    if ext == ".pdf":
        chunks: list[str] = []
        # Extract uncompressed PDF literal strings (...) and zlib FlateDecode streams
        for m in re.finditer(rb"\(([^\(\)\\]{3,120})\)", raw_bytes[:300000]):
            txt = m.group(1).decode("latin-1", errors="ignore").strip()
            if txt.isprintable():
                chunks.append(txt)
        for sm in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw_bytes[:400000], re.DOTALL):
            try:
                dec = zlib.decompress(sm.group(1))
                for lm in re.finditer(rb"\(([^\(\)\\]{3,120})\)", dec[:120000]):
                    txt = lm.group(1).decode("latin-1", errors="ignore").strip()
                    if txt.isprintable():
                        chunks.append(txt)
            except Exception:
                continue
        from app.services.pdf_language import extract_pdf_sample_text

        # CMap-aware pass (Identity-H CID fonts, e.g. Chinese LCSC datasheets) for FTS5 recall.
        cid_text = extract_pdf_sample_text(raw_bytes, max_streams=40, max_chars=20000)
        return " ".join(filter(None, [" ".join(chunks)[:20000], cid_text]))[:40000]
    return ""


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

        assets = (
            await session.execute(select(ProjectAsset).where(ProjectAsset.project_id == project_id))
        ).scalars().all()
        for a in assets:
            if a.id is not None:
                try:
                    await session.execute(
                        text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                        {"doc_id": f"project_asset:{a.id}"},
                    )
                except Exception:
                    pass
            await session.delete(a)

        links = (
            await session.execute(select(ProjectLink).where(ProjectLink.project_id == project_id))
        ).scalars().all()
        for lnk in links:
            await session.delete(lnk)

        snaps = (
            await session.execute(select(ProjectSnapshot).where(ProjectSnapshot.project_id == project_id))
        ).scalars().all()
        for sn in snaps:
            await session.delete(sn)

        notes = (
            await session.execute(
                select(ProjectMoodboardNote).where(ProjectMoodboardNote.project_id == project_id)
            )
        ).scalars().all()
        for nt in notes:
            await session.delete(nt)

        tasks = (
            await session.execute(
                select(ProjectTask).where(ProjectTask.project_id == project_id)
            )
        ).scalars().all()
        for tk in tasks:
            await session.delete(tk)

        pcb_rows = (
            await session.execute(select(PcbAnalysis).where(PcbAnalysis.project_id == project_id))
        ).scalars().all()
        for pcb in pcb_rows:
            pcb.project_id = None

        await session.flush()
        await session.delete(project)
        await session.commit()

        proj_dir = get_settings().projects_dir / str(project_id)
        if proj_dir.exists():
            shutil.rmtree(proj_dir, ignore_errors=True)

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

    # ------------------------------------------ Moodboard & Workspace (Issue #46)

    @staticmethod
    def project_storage_dir(project_id: int) -> Path:
        return get_settings().projects_dir / str(project_id)

    @classmethod
    def resolve_asset_file_path(cls, asset: ProjectAsset) -> Path | None:
        base_dir = cls.project_storage_dir(asset.project_id).resolve()
        rel = (asset.stored_rel_path or "").strip().lstrip("/\\")
        if not rel or ".." in rel:
            return None
        candidate = (base_dir / rel).resolve()
        try:
            candidate.relative_to(base_dir)
        except ValueError:
            return None
        if not candidate.is_file():
            return None
        return candidate

    @classmethod
    async def list_assets(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        kind: str | None = None,
    ) -> list[ProjectAsset]:
        stmt = (
            select(ProjectAsset)
            .where(ProjectAsset.project_id == project_id)
            .order_by(
                ProjectAsset.is_pinned.desc(),
                ProjectAsset.sort_order,
                ProjectAsset.created_at.desc(),
                ProjectAsset.id.desc(),
            )
        )
        if kind:
            stmt = stmt.where(ProjectAsset.asset_kind == kind)
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def upload_asset(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        raw_bytes: bytes,
        original_filename: str,
        asset_kind: str = "file",
        title: str = "",
        caption: str = "",
        tags: str | list[str] | None = None,
        is_pinned: bool = False,
        uploaded_by_user_id: int | None = None,
    ) -> ProjectAsset:
        if await session.get(Project, project_id) is None:
            raise ValueError(f"Project {project_id} not found")
        if not raw_bytes:
            raise ValueError("empty_upload")
        if len(raw_bytes) > MAX_PROJECT_UPLOAD_BYTES:
            raise ValueError("upload_too_large")

        safe_name, ext = _sanitize_project_filename(original_filename)
        mime = _ALLOWED_PROJECT_EXTENSIONS[ext]

        raw_kind = (asset_kind or "file").strip().lower()
        if raw_kind == "auto":
            if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                norm_kind = "gallery"
            elif ext in (".pdf", ".svg", ".kicad_sch", ".kicad_pcb", ".kicad_pro", ".sch"):
                norm_kind = "schematic"
            else:
                norm_kind = "file"
        elif raw_kind in VALID_PROJECT_ASSET_KINDS:
            norm_kind = raw_kind
        else:
            norm_kind = "file"

        if norm_kind == "gallery" and not mime.startswith("image/"):
            raise ValueError("gallery_requires_image")

        payload_bytes = raw_bytes
        if norm_kind == "gallery" and ext in (".jpg", ".jpeg", ".png", ".webp"):
            try:
                compressed = ImageService.normalize_and_compress(
                    raw_bytes,
                    max_edge=2000,
                    quality=88,
                )
                payload_bytes = compressed.jpeg_bytes
                ext = ".jpg"
                mime = "image/jpeg"
                safe_name = f"{Path(safe_name).stem}.jpg"
            except Exception:
                payload_bytes = raw_bytes

        sub_folder = "images" if norm_kind == "gallery" else "files"
        proj_dir = cls.project_storage_dir(project_id)
        target_dir = proj_dir / sub_folder
        target_dir.mkdir(parents=True, exist_ok=True)

        stored_name = f"{uuid.uuid4().hex[:12]}_{safe_name}"
        rel_path = f"{sub_folder}/{stored_name}"
        (proj_dir / rel_path).write_bytes(payload_bytes)

        clean_title = (title or "").strip()[:200] or Path(safe_name).stem.replace("_", " ")
        clean_caption = (caption or "").strip()[:2000] or None
        parsed_tags = _parse_moodboard_tags(tags)

        asset = ProjectAsset(
            project_id=project_id,
            asset_kind=norm_kind,
            title=clean_title,
            caption=clean_caption,
            filename=safe_name,
            stored_rel_path=rel_path,
            mime_type=mime,
            size_bytes=len(payload_bytes),
            is_pinned=bool(is_pinned),
            tags=parsed_tags,
            uploaded_by_user_id=uploaded_by_user_id if (uploaded_by_user_id and uploaded_by_user_id > 0) else None,
        )
        session.add(asset)
        await session.commit()
        await session.refresh(asset)

        # Index datasheets, schematics, and text files in SQLite FTS5 DocumentIndex
        if asset.id is not None and norm_kind in ("datasheet", "schematic", "file"):
            extracted_body = _extract_lightweight_indexable_text(payload_bytes, ext)
            fts_body = "\n".join(filter(None, [clean_title, clean_caption or "", safe_name, extracted_body]))
            try:
                await WikiIndexService._upsert_fts_entry(
                    session,
                    doc_id=f"project_asset:{asset.id}",
                    source_type="project_datasheet" if norm_kind == "datasheet" else "project_asset",
                    slug=f"/projects/{project_id}/files/{asset.id}",
                    title=clean_title,
                    body=fts_body,
                    tags=[f"project:{project_id}", norm_kind, *parsed_tags],
                )
                await session.commit()
            except Exception:
                await session.rollback()

        return asset

    @classmethod
    async def update_asset_caption(
        cls,
        session: AsyncSession,
        project_id: int,
        asset_id: int,
        *,
        title: str | None = None,
        caption: str | None = None,
        tags: str | list[str] | None = None,
        is_pinned: bool | None = None,
    ) -> ProjectAsset:
        asset = await session.get(ProjectAsset, asset_id)
        if asset is None or asset.project_id != project_id:
            raise ValueError("asset_not_found")
        if title is not None and title.strip():
            asset.title = title.strip()[:200]
        if caption is not None:
            asset.caption = caption.strip()[:2000] or None
        if tags is not None:
            asset.tags = _parse_moodboard_tags(tags)
        if is_pinned is not None:
            asset.is_pinned = bool(is_pinned)
        await session.commit()
        await session.refresh(asset)
        return asset

    @classmethod
    async def toggle_asset_pin(
        cls,
        session: AsyncSession,
        project_id: int,
        asset_id: int,
    ) -> ProjectAsset:
        asset = await session.get(ProjectAsset, asset_id)
        if asset is None or asset.project_id != project_id:
            raise ValueError("asset_not_found")
        asset.is_pinned = not bool(asset.is_pinned)
        await session.commit()
        await session.refresh(asset)
        return asset

    @classmethod
    async def delete_asset(
        cls,
        session: AsyncSession,
        project_id: int,
        asset_id: int,
    ) -> None:
        asset = await session.get(ProjectAsset, asset_id)
        if asset is None or asset.project_id != project_id:
            raise ValueError("asset_not_found")
        disk_path = cls.resolve_asset_file_path(asset)
        if asset.id is not None:
            try:
                await session.execute(
                    text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                    {"doc_id": f"project_asset:{asset.id}"},
                )
            except Exception:
                pass
        await session.delete(asset)
        await session.commit()
        if disk_path is not None and disk_path.exists():
            try:
                disk_path.unlink()
            except OSError:
                pass

    @staticmethod
    def aggregate_bom_datasheets(availability: ProjectAvailability) -> list[dict[str, Any]]:
        """Auto-aggregate datasheet URLs and local attachments from ProjectBomItem entries."""
        aggregated: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for ln in availability.lines:
            attrs = ln.item.attributes or {}
            ds_url = str(attrs.get("datasheet_url") or "").strip()
            if ds_url and ds_url not in seen_urls:
                seen_urls.add(ds_url)
                aggregated.append(
                    {
                        "item_id": ln.item.id,
                        "item_code": ln.item.code or f"#{ln.item.id}",
                        "item_name": ln.item.name,
                        "url": ds_url,
                        "label": str(attrs.get("mpn") or ln.item.name),
                    }
                )
            for att in ln.item.attachments or []:
                att_str = str(att or "").strip()
                if att_str and att_str not in seen_urls:
                    seen_urls.add(att_str)
                    aggregated.append(
                        {
                            "item_id": ln.item.id,
                            "item_code": ln.item.code or f"#{ln.item.id}",
                            "item_name": ln.item.name,
                            "url": att_str,
                            "label": Path(att_str).name or ln.item.name,
                        }
                    )
        return aggregated

    @staticmethod
    async def list_links(session: AsyncSession, project_id: int) -> list[ProjectLink]:
        stmt = (
            select(ProjectLink)
            .where(ProjectLink.project_id == project_id)
            .order_by(ProjectLink.sort_order, ProjectLink.id)
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def add_link(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        title: str,
        url: str = "",
        category: str = "reference",
        description: str = "",
        pcb_analysis_id: int | None = None,
        tags: str | list[str] | None = None,
        is_pinned: bool = False,
        created_by_user_id: int | None = None,
    ) -> ProjectLink:
        if await session.get(Project, project_id) is None:
            raise ValueError(f"Project {project_id} not found")

        norm_cat = (category or "reference").strip().lower()
        if norm_cat not in VALID_PROJECT_LINK_CATEGORIES:
            norm_cat = "reference"

        eff_url = (url or "").strip()
        eff_title = (title or "").strip()

        if pcb_analysis_id is not None:
            pcb = await session.get(PcbAnalysis, pcb_analysis_id)
            if pcb is None:
                raise ValueError("pcb_analysis_not_found")
            norm_cat = "pcb_analysis"
            if not eff_url:
                eff_url = f"/tools/pcb-inspector?analysis_id={pcb.id}"
            if not eff_title:
                eff_title = f"PCB Analysis: {pcb.title}"

        if not eff_title:
            raise ValueError("invalid_link_title")
        if not eff_url:
            raise ValueError("invalid_link_url")

        # Validate safe URL scheme (http://, https://, or relative internal path /...)
        low_url = eff_url.lower()
        if not (low_url.startswith("http://") or low_url.startswith("https://") or eff_url.startswith("/")):
            eff_url = f"https://{eff_url}"
            low_url = eff_url.lower()
        if not (low_url.startswith("http://") or low_url.startswith("https://") or eff_url.startswith("/")):
            raise ValueError("invalid_link_url")

        existing = await cls.list_links(session, project_id)
        next_order = (max((lnk.sort_order for lnk in existing), default=0) + 10) if existing else 10

        link = ProjectLink(
            project_id=project_id,
            title=eff_title[:200],
            url=eff_url[:1024],
            category=norm_cat,
            description=(description or "").strip()[:500] or None,
            pcb_analysis_id=pcb_analysis_id,
            is_pinned=bool(is_pinned),
            tags=_parse_moodboard_tags(tags),
            sort_order=next_order,
            created_by_user_id=created_by_user_id if (created_by_user_id and created_by_user_id > 0) else None,
        )
        session.add(link)
        await session.commit()
        await session.refresh(link)
        return link

    @staticmethod
    async def toggle_link_pin(
        session: AsyncSession,
        project_id: int,
        link_id: int,
    ) -> ProjectLink:
        link = await session.get(ProjectLink, link_id)
        if link is None or link.project_id != project_id:
            raise ValueError("link_not_found")
        link.is_pinned = not bool(link.is_pinned)
        await session.commit()
        await session.refresh(link)
        return link

    @staticmethod
    async def list_moodboard_notes(
        session: AsyncSession,
        project_id: int,
    ) -> list[ProjectMoodboardNote]:
        stmt = (
            select(ProjectMoodboardNote)
            .where(ProjectMoodboardNote.project_id == project_id)
            .order_by(
                ProjectMoodboardNote.is_pinned.desc(),
                ProjectMoodboardNote.sort_order,
                ProjectMoodboardNote.created_at.desc(),
                ProjectMoodboardNote.id.desc(),
            )
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def add_moodboard_note(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        note_kind: str = "sticky_note",
        title: str = "",
        body: str = "",
        swatch_names: list[str] | None = None,
        swatch_hexes: list[str] | None = None,
        swatch_lines: str = "",
        tags: str | list[str] | None = None,
        is_pinned: bool = False,
        created_by_user_id: int | None = None,
    ) -> ProjectMoodboardNote:
        if await session.get(Project, project_id) is None:
            raise ValueError(f"Project {project_id} not found")

        norm_kind = (note_kind or "sticky_note").strip().lower()
        if norm_kind not in VALID_MOODBOARD_NOTE_KINDS:
            norm_kind = "sticky_note"

        clean_title = (title or "").strip()[:200]
        clean_body = (body or "").strip()[:2000]
        swatches: list[dict[str, str]] = []

        if norm_kind == "palette":
            swatches = _parse_palette_swatches(swatch_names, swatch_hexes, swatch_lines)
            if not swatches:
                raise ValueError("invalid_note_content")
            if not clean_title:
                clean_title = "Color & Material Palette"
        else:
            if not clean_body and not clean_title:
                raise ValueError("invalid_note_content")
            if not clean_title:
                clean_title = "REMINDER:"

        existing = await cls.list_moodboard_notes(session, project_id)
        next_order = (max((n.sort_order for n in existing), default=0) + 10) if existing else 10

        note = ProjectMoodboardNote(
            project_id=project_id,
            note_kind=norm_kind,
            title=clean_title,
            body=clean_body or None,
            swatches_json=swatches,
            tags=_parse_moodboard_tags(tags),
            is_pinned=bool(is_pinned),
            sort_order=next_order,
            created_by_user_id=created_by_user_id if (created_by_user_id and created_by_user_id > 0) else None,
        )
        session.add(note)
        await session.commit()
        await session.refresh(note)
        return note

    @staticmethod
    async def toggle_moodboard_note_pin(
        session: AsyncSession,
        project_id: int,
        note_id: int,
    ) -> ProjectMoodboardNote:
        note = await session.get(ProjectMoodboardNote, note_id)
        if note is None or note.project_id != project_id:
            raise ValueError("note_not_found")
        note.is_pinned = not bool(note.is_pinned)
        await session.commit()
        await session.refresh(note)
        return note

    @staticmethod
    async def delete_moodboard_note(
        session: AsyncSession,
        project_id: int,
        note_id: int,
    ) -> None:
        note = await session.get(ProjectMoodboardNote, note_id)
        if note is None or note.project_id != project_id:
            raise ValueError("note_not_found")
        await session.delete(note)
        await session.commit()

    @classmethod
    async def move_link(
        cls,
        session: AsyncSession,
        project_id: int,
        link_id: int,
        *,
        direction: str,
    ) -> None:
        links = await cls.list_links(session, project_id)
        idx = next((i for i, l in enumerate(links) if l.id == link_id), None)
        if idx is None:
            raise ValueError("link_not_found")
        swap_idx = idx - 1 if direction == "up" else idx + 1
        if swap_idx < 0 or swap_idx >= len(links):
            return
        links[idx], links[swap_idx] = links[swap_idx], links[idx]
        for pos, lnk in enumerate(links, start=1):
            lnk.sort_order = pos * 10
        await session.commit()

    @staticmethod
    async def delete_link(session: AsyncSession, project_id: int, link_id: int) -> None:
        link = await session.get(ProjectLink, link_id)
        if link is None or link.project_id != project_id:
            raise ValueError("link_not_found")
        await session.delete(link)
        await session.commit()

    @staticmethod
    async def list_snapshots(session: AsyncSession, project_id: int) -> list[ProjectSnapshot]:
        stmt = (
            select(ProjectSnapshot)
            .where(ProjectSnapshot.project_id == project_id)
            .order_by(ProjectSnapshot.created_at.desc(), ProjectSnapshot.id.desc())
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def create_snapshot(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        version_tag: str,
        notes: str = "",
        created_by_user_id: int | None = None,
    ) -> ProjectSnapshot:
        clean_tag = (version_tag or "").strip()[:64]
        if not clean_tag:
            raise ValueError("empty_version_tag")
        availability = await cls.compute_availability(session, project_id)
        bom_frozen = [
            {
                "item_id": ln.item.id,
                "code": ln.item.code or f"#{ln.item.id}",
                "name": ln.item.name,
                "required_quantity": ln.required,
                "unit": ln.item.unit,
                "notes": ln.bom.notes or "",
            }
            for ln in availability.lines
        ]
        assets = await cls.list_assets(session, project_id)
        assets_frozen = [
            {
                "asset_id": a.id,
                "kind": a.asset_kind,
                "title": a.title,
                "filename": a.filename,
                "size_bytes": a.size_bytes,
            }
            for a in assets
            if a.asset_kind in ("schematic", "datasheet", "file")
        ]
        snap = ProjectSnapshot(
            project_id=project_id,
            version_tag=clean_tag,
            notes=(notes or "").strip()[:2000] or None,
            bom_snapshot_json=bom_frozen,
            assets_snapshot_json=assets_frozen,
            created_by_user_id=created_by_user_id if (created_by_user_id and created_by_user_id > 0) else None,
        )
        session.add(snap)
        await session.commit()
        await session.refresh(snap)
        return snap

    @staticmethod
    async def delete_snapshot(session: AsyncSession, project_id: int, snapshot_id: int) -> None:
        snap = await session.get(ProjectSnapshot, snapshot_id)
        if snap is None or snap.project_id != project_id:
            raise ValueError("snapshot_not_found")
        await session.delete(snap)
        await session.commit()

    # -------------------------------------------------------------------- Tasks

    @staticmethod
    def _parse_task_status(raw: str | None) -> ProjectTaskStatus:
        val = (raw or "").strip().lower()
        for st in ProjectTaskStatus:
            if st.value == val:
                return st
        return ProjectTaskStatus.TODO

    @staticmethod
    def _parse_task_priority(raw: str | None) -> ProjectTaskPriority:
        val = (raw or "").strip().lower()
        for pr in ProjectTaskPriority:
            if pr.value == val:
                return pr
        return ProjectTaskPriority.MEDIUM

    @staticmethod
    async def list_tasks(session: AsyncSession, project_id: int) -> list[ProjectTask]:
        stmt = (
            select(ProjectTask)
            .where(ProjectTask.project_id == project_id)
            .order_by(ProjectTask.sort_order.asc(), ProjectTask.id.asc())
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def get_task_counts_by_project(
        session: AsyncSession,
        project_ids: list[int],
    ) -> dict[int, tuple[int, int]]:
        if not project_ids:
            return {}
        rows = (
            await session.execute(
                select(ProjectTask.project_id, ProjectTask.status).where(
                    ProjectTask.project_id.in_(project_ids)
                )
            )
        ).all()
        counts: dict[int, list[int]] = {pid: [0, 0] for pid in project_ids}
        for pid, status in rows:
            entry = counts.setdefault(int(pid), [0, 0])
            entry[1] += 1
            st_val = status.value if isinstance(status, ProjectTaskStatus) else str(status)
            if st_val == ProjectTaskStatus.DONE.value:
                entry[0] += 1
        return {pid: (v[0], v[1]) for pid, v in counts.items()}

    @classmethod
    async def create_task(
        cls,
        session: AsyncSession,
        project_id: int,
        *,
        title: str,
        description: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        milestone: str | None = None,
        due_date: Any = None,
        assignee_user_id: int | None = None,
        bom_item_id: int | None = None,
        created_by_user_id: int | None = None,
    ) -> ProjectTask:
        clean_title = (title or "").strip()[:200]
        if not clean_title:
            raise ValueError("empty_task_title")

        if bom_item_id is not None:
            bom = await session.get(ProjectBomItem, bom_item_id)
            if bom is None or bom.project_id != project_id:
                raise ValueError("bom_item_not_found")

        clean_assignee: int | None = None
        if assignee_user_id is not None and assignee_user_id > 0:
            u = await session.get(User, assignee_user_id)
            if u is not None and u.is_active:
                clean_assignee = u.id

        parsed_status = cls._parse_task_status(status)
        parsed_priority = cls._parse_task_priority(priority)
        clean_milestone = (milestone or "").strip()[:120] or None
        clean_desc = (description or "").strip()[:2000] or None

        existing_max = (
            await session.execute(
                select(ProjectTask.sort_order)
                .where(ProjectTask.project_id == project_id)
                .order_by(ProjectTask.sort_order.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        next_order = (int(existing_max) + 10) if existing_max is not None else 100

        task = ProjectTask(
            project_id=project_id,
            bom_item_id=bom_item_id,
            title=clean_title,
            description=clean_desc,
            status=parsed_status,
            priority=parsed_priority,
            milestone=clean_milestone,
            due_date=due_date,
            assignee_user_id=clean_assignee,
            sort_order=next_order,
            created_by_user_id=(
                created_by_user_id if (created_by_user_id and created_by_user_id > 0) else None
            ),
            completed_at=utcnow() if parsed_status == ProjectTaskStatus.DONE else None,
        )
        session.add(task)
        await session.commit()
        await session.refresh(task)

        from app.services.notifications import NotificationService

        proj = await session.get(Project, project_id)
        proj_name = proj.name if proj is not None else f"Project #{project_id}"
        recipient_email: str | None = None
        if clean_assignee is not None:
            assignee_obj = await session.get(User, clean_assignee)
            if assignee_obj is not None and getattr(assignee_obj, "email", None):
                recipient_email = str(assignee_obj.email).strip() or None
            elif assignee_obj is not None and "@" in (assignee_obj.username or ""):
                recipient_email = assignee_obj.username.strip()

        NotificationService.schedule_event(
            "project_task_created",
            f"New task in {proj_name}: {task.title}",
            f"Priority: {parsed_priority.value}"
            + (f" | Milestone: {clean_milestone}" if clean_milestone else "")
            + (f" | Due: {due_date.strftime('%Y-%m-%d')}" if due_date is not None else ""),
            recipient_email=recipient_email,
            payload={
                "project_id": project_id,
                "project_name": proj_name,
                "task_id": task.id,
                "title": task.title,
                "priority": parsed_priority.value,
                "milestone": clean_milestone,
                "due_date": due_date.strftime("%Y-%m-%d") if due_date is not None else None,
            },
        )
        return task

    @classmethod
    async def update_task(
        cls,
        session: AsyncSession,
        project_id: int,
        task_id: int,
        *,
        title: str | None = None,
        description: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        milestone: str | None = None,
        due_date: Any = ...,
        assignee_user_id: int | None = ...,  # type: ignore[assignment]
        bom_item_id: int | None = ...,  # type: ignore[assignment]
        sort_order: int | None = None,
    ) -> ProjectTask:
        task = await session.get(ProjectTask, task_id)
        if task is None or task.project_id != project_id:
            raise ValueError("task_not_found")

        if title is not None:
            clean_title = title.strip()[:200]
            if not clean_title:
                raise ValueError("empty_task_title")
            task.title = clean_title
        if description is not None:
            task.description = description.strip()[:2000] or None
        if status is not None:
            new_status = cls._parse_task_status(status)
            if new_status == ProjectTaskStatus.DONE and task.status != ProjectTaskStatus.DONE:
                task.completed_at = utcnow()
            elif new_status != ProjectTaskStatus.DONE:
                task.completed_at = None
            task.status = new_status
        if priority is not None:
            task.priority = cls._parse_task_priority(priority)
        if milestone is not None:
            task.milestone = milestone.strip()[:120] or None
        if due_date is not ...:
            task.due_date = due_date
            task.overdue_notified_at = None
        if assignee_user_id is not ...:
            if assignee_user_id is not None and assignee_user_id > 0:
                u = await session.get(User, assignee_user_id)
                task.assignee_user_id = u.id if (u is not None and u.is_active) else None
            else:
                task.assignee_user_id = None
        if bom_item_id is not ...:
            if bom_item_id is not None:
                bom = await session.get(ProjectBomItem, bom_item_id)
                if bom is None or bom.project_id != project_id:
                    raise ValueError("bom_item_not_found")
                task.bom_item_id = bom.id
            else:
                task.bom_item_id = None
        if sort_order is not None:
            task.sort_order = int(sort_order)

        session.add(task)
        await session.commit()
        await session.refresh(task)
        return task

    @classmethod
    async def toggle_task_status(
        cls,
        session: AsyncSession,
        project_id: int,
        task_id: int,
        *,
        target_status: str | None = None,
    ) -> ProjectTask:
        task = await session.get(ProjectTask, task_id)
        if task is None or task.project_id != project_id:
            raise ValueError("task_not_found")
        if target_status is not None and target_status.strip():
            next_status = cls._parse_task_status(target_status)
        else:
            next_status = (
                ProjectTaskStatus.TODO
                if task.status == ProjectTaskStatus.DONE
                else ProjectTaskStatus.DONE
            )
        task.status = next_status
        task.completed_at = utcnow() if next_status == ProjectTaskStatus.DONE else None
        session.add(task)
        await session.commit()
        await session.refresh(task)
        return task

    @staticmethod
    async def delete_task(session: AsyncSession, project_id: int, task_id: int) -> None:
        task = await session.get(ProjectTask, task_id)
        if task is None or task.project_id != project_id:
            raise ValueError("task_not_found")
        await session.delete(task)
        await session.commit()

    @classmethod
    async def list_open_tasks_for_user(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext | Any,
        *,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        visible_projects = await cls.list_visible_projects(session, current_user)
        if not visible_projects:
            return []
        project_by_id = {int(p.id): p for p in visible_projects if p.id is not None}
        if not project_by_id:
            return []

        rows = (
            await session.execute(
                select(ProjectTask).where(
                    ProjectTask.project_id.in_(list(project_by_id.keys())),
                    ProjectTask.status != ProjectTaskStatus.DONE,
                )
            )
        ).scalars().all()
        if not rows:
            return []

        uid = getattr(current_user, "id", None)
        prio_rank = {
            ProjectTaskPriority.HIGH.value: 0,
            ProjectTaskPriority.MEDIUM.value: 1,
            ProjectTaskPriority.LOW.value: 2,
        }

        def _sort_key(t: ProjectTask) -> tuple[Any, ...]:
            assigned_to_me = 0 if (uid and t.assignee_user_id == uid) else 1
            has_due = 0 if t.due_date is not None else 1
            due_ts = t.due_date.timestamp() if t.due_date is not None else float("inf")
            pr = t.priority.value if isinstance(t.priority, ProjectTaskPriority) else str(t.priority)
            return (assigned_to_me, has_due, due_ts, prio_rank.get(pr, 1), t.sort_order, t.id or 0)

        ordered = sorted(rows, key=_sort_key)[: max(1, int(limit))]
        return [
            {
                "task": t,
                "project": project_by_id.get(t.project_id),
            }
            for t in ordered
        ]

    @classmethod
    async def notify_overdue_tasks(cls, session: AsyncSession) -> int:
        """Check open project tasks with an expired due_date and schedule alerts once."""
        from app.services.notifications import NotificationService
        from app.services.settings_service import SettingsService

        cfg = await SettingsService.get_effective_notification_config(session)
        if not cfg.on_project_task_overdue:
            return 0

        now_dt = utcnow()
        today = now_dt.date()
        stmt = select(ProjectTask).where(
            ProjectTask.status != ProjectTaskStatus.DONE,
            ProjectTask.due_date.is_not(None),
            ProjectTask.overdue_notified_at.is_(None),
        )
        candidates = list((await session.execute(stmt)).scalars().all())
        if not candidates:
            return 0

        notified = 0
        for task in candidates:
            if task.due_date is None or task.due_date.date() >= today:
                continue
            proj = await session.get(Project, task.project_id)
            proj_name = proj.name if proj is not None else f"Project #{task.project_id}"
            recipient_email: str | None = None
            if task.assignee_user_id:
                assignee_obj = await session.get(User, task.assignee_user_id)
                if assignee_obj is not None and getattr(assignee_obj, "email", None):
                    recipient_email = str(assignee_obj.email).strip() or None
                elif assignee_obj is not None and "@" in (assignee_obj.username or ""):
                    recipient_email = assignee_obj.username.strip()

            due_str = task.due_date.strftime("%Y-%m-%d")
            NotificationService.schedule_event(
                "project_task_overdue",
                f"Overdue task in {proj_name}: {task.title}",
                f"Task '{task.title}' in {proj_name} was due on {due_str}.",
                recipient_email=recipient_email,
                payload={
                    "project_id": task.project_id,
                    "project_name": proj_name,
                    "task_id": task.id,
                    "title": task.title,
                    "due_date": due_str,
                },
                cfg=cfg,
            )
            task.overdue_notified_at = now_dt
            session.add(task)
            notified += 1

        if notified > 0:
            await session.commit()
        return notified
