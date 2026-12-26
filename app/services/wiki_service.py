from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape
import json
import logging
from pathlib import Path
import re
import unicodedata
from typing import TYPE_CHECKING, Any, Callable, Literal
from urllib.parse import quote

from markupsafe import Markup
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.config import get_settings
from app.database import get_session_factory
from app.models import (
    Item,
    Project,
    ProjectCollaborator,
    Role,
    StorageLocation,
    User,
    WikiCategory,
    WikiCollaborator,
    WikiLink,
    WikiPage,
    WikiPageType,
    WikiTargetType,
    utcnow,
)
from app.services.hardware_service import LocationHardwareService
from app.services.inventory_service import InventoryService, ItemSummaryView

if TYPE_CHECKING:
    from app.services.auth_service import CurrentUserContext

logger = logging.getLogger(__name__)

WikiVisibility = Literal["public", "shared", "private"]
WikiAccessLevel = Literal["viewer", "editor"]
VALID_WIKI_VISIBILITIES: tuple[WikiVisibility, ...] = ("public", "shared", "private")
VALID_WIKI_ACCESS_LEVELS: tuple[WikiAccessLevel, ...] = ("viewer", "editor")

VALID_WIKI_PAGE_TYPES: tuple[str, ...] = tuple(pt.value for pt in WikiPageType)

SYSTEM_WIKI_CATEGORIES: tuple[tuple[str, str, str, int], ...] = (
    (WikiPageType.GENERAL.value, "Allgemein", "General", 10),
    (WikiPageType.CIRCUIT_NOTE.value, "Schaltungsnotiz", "Circuit Note", 20),
    (WikiPageType.REPAIR_LOG.value, "Reparaturprotokoll", "Repair Log", 30),
    (WikiPageType.GUIDE.value, "Anleitung", "Guide", 40),
    (WikiPageType.REFERENCE.value, "Referenz", "Reference", 50),
)

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\[\]\r\n]+?)\]\]")
_FENCED_CODE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\r\n]+?)`")
_HEADING_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
_SLUG_INVALID_RE = re.compile(r"[^a-z0-9_-]+")
_SLUG_DASH_RUN_RE = re.compile(r"-{2,}")
_VALID_INTERNAL_WIKI_SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,138}[A-Za-z0-9])?$")
_RESERVED_WIKI_ROUTE_SLUGS: frozenset[str] = frozenset(
    {"new", "save", "preview", "import", "sync", "categories", "guide"}
)
STATIC_GUIDE_SLUGS: tuple[str, ...] = (
    "user_guide_en",
    "user_guide_de",
    "plugin_dev_en",
    "plugin_dev_de",
)


def validate_internal_wiki_slug(raw: str | None) -> str:
    """
    Validate an internal wiki slug parameter such as `return_to` (Open-Redirect protection).
    Rejects external URLs, protocol schemes, slashes, dots, traversal tokens, and reserved routes.
    """
    if not raw or not isinstance(raw, str):
        return ""
    candidate = raw.strip()
    if not candidate or not _VALID_INTERNAL_WIKI_SLUG_RE.fullmatch(candidate):
        return ""
    normalized = candidate.lower()
    if normalized in _RESERVED_WIKI_ROUTE_SLUGS:
        return ""
    return normalized


def slugify_wiki_id(raw: str, fallback: str = "note") -> str:
    """Normalize an arbitrary title or file stem into a safe, portable OKF wiki slug."""
    val = unicodedata.normalize("NFKD", (raw or "").strip())
    val = (
        val.replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("Ä", "ae")
        .replace("Ö", "oe")
        .replace("Ü", "ue")
        .replace("ß", "ss")
    )
    val = val.encode("ascii", "ignore").decode("ascii").lower()
    val = val.replace("/", "-").replace("\\", "-").replace(" ", "-")
    val = _SLUG_INVALID_RE.sub("-", val)
    val = _SLUG_DASH_RUN_RE.sub("-", val).strip("-_")
    if not val:
        return fallback
    return val[:140]


def slugify_wiki_category(raw: str, fallback: str = "") -> str:
    """Normalize a wiki category name or slug into a clean snake_case/slug key."""
    base = slugify_wiki_id(raw, fallback="")
    norm = re.sub(r"[-_]+", "_", base).strip("_")[:64]
    return norm or fallback


def normalize_page_type(
    raw: str | None,
    valid_categories: set[str] | frozenset[str] | None = None,
) -> str:
    raw_clean = (raw or "").strip()
    if not raw_clean:
        return WikiPageType.GENERAL.value

    cand = raw_clean.lower().replace("-", "_").replace(" ", "_")
    slug_cand = slugify_wiki_category(raw_clean, fallback="")
    hyphen_cand = slugify_wiki_id(raw_clean, fallback="")

    aliases = {
        "general": WikiPageType.GENERAL.value,
        "allgemein": WikiPageType.GENERAL.value,
        "default": WikiPageType.GENERAL.value,
        "note": WikiPageType.CIRCUIT_NOTE.value,
        "circuit": WikiPageType.CIRCUIT_NOTE.value,
        "circuit_note": WikiPageType.CIRCUIT_NOTE.value,
        "schaltungsnotiz": WikiPageType.CIRCUIT_NOTE.value,
        "repair": WikiPageType.REPAIR_LOG.value,
        "log": WikiPageType.REPAIR_LOG.value,
        "repair_log": WikiPageType.REPAIR_LOG.value,
        "reparaturprotokoll": WikiPageType.REPAIR_LOG.value,
        "doc": WikiPageType.GUIDE.value,
        "manual": WikiPageType.GUIDE.value,
        "guide": WikiPageType.GUIDE.value,
        "anleitung": WikiPageType.GUIDE.value,
        "ref": WikiPageType.REFERENCE.value,
        "reference": WikiPageType.REFERENCE.value,
        "referenz": WikiPageType.REFERENCE.value,
    }

    known = (
        set(valid_categories)
        if valid_categories is not None
        else WikiIndexService.get_known_category_slugs()
    )
    for probe in (raw_clean.lower(), cand, slug_cand, hyphen_cand):
        if probe and probe in known:
            return probe
    if cand in aliases:
        mapped = aliases[cand]
        if not known or mapped in known:
            return mapped
    if slug_cand in aliases:
        mapped = aliases[slug_cand]
        if not known or mapped in known:
            return mapped
    return WikiPageType.GENERAL.value


def _normalize_str_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    items: list[str] = []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",")]
        items.extend(p for p in parts if p)
    elif isinstance(raw, (list, tuple, set)):
        for entry in raw:
            s = str(entry or "").strip()
            if s:
                items.append(s)
    deduped: list[str] = []
    seen: set[str] = set()
    for it in items:
        low = it.lower()
        if low not in seen:
            seen.add(low)
            deduped.append(it)
    return deduped


def _normalize_int_list(raw: Any) -> list[int]:
    if raw is None:
        return []
    raw_items: list[Any] = []
    if isinstance(raw, str):
        raw_items = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        raw_items = list(raw)
    elif isinstance(raw, int):
        raw_items = [raw]
    out: list[int] = []
    seen: set[int] = set()
    for val in raw_items:
        s = str(val).strip()
        if s.startswith(("item:", "project:", "loc:", "location:")):
            s = s.split(":", 1)[1].strip()
        if s.isdigit():
            num = int(s)
            if num > 0 and num not in seen:
                seen.add(num)
                out.append(num)
    return out


def _parse_iso_datetime(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return utcnow()


def normalize_wiki_visibility(raw: Any, *, strict: bool = False) -> WikiVisibility:
    """Normalize wiki visibility ('public' | 'shared' | 'private'; missing/legacy defaults to 'public')."""
    if raw is None or not str(raw).strip():
        return "public"
    norm = str(raw).strip().lower()
    if norm == "public":
        return "public"
    if norm == "shared":
        return "shared"
    if norm == "private":
        return "private"
    if strict:
        raise ValueError("invalid_wiki_visibility")
    return "public"


def normalize_wiki_access_level(raw: Any, *, strict: bool = False) -> WikiAccessLevel:
    """Normalize collaborator access level ('viewer' | 'editor'; defaults to 'editor')."""
    if raw is None or not str(raw).strip():
        return "editor"
    norm = str(raw).strip().lower()
    if norm == "viewer":
        return "viewer"
    if norm == "editor":
        return "editor"
    if strict:
        raise ValueError("invalid_wiki_access_level")
    return "editor"


def _normalize_owner_token(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip().lstrip("@")
    if not s or s.lower() in ("none", "null", "guest"):
        return None
    return s[:64]


@dataclass(frozen=True)
class ParsedWikiCollaboratorRef:
    user: str
    access_level: WikiAccessLevel = "editor"


@dataclass
class WikiCollaboratorView:
    collaborator: WikiCollaborator
    user: User


def _normalize_collaborator_refs(raw: Any) -> list[ParsedWikiCollaboratorRef]:
    if raw is None:
        return []
    entries: list[tuple[str, WikiAccessLevel]] = []

    def _push(raw_user: Any, raw_level: Any = "editor") -> None:
        tok = _normalize_owner_token(raw_user)
        if not tok:
            return
        entries.append((tok, normalize_wiki_access_level(raw_level)))

    parsed_raw = raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        if s.startswith(("[", "{")):
            try:
                parsed_raw = json.loads(s)
            except Exception:
                parsed_raw = [p.strip() for p in s.split(",") if p.strip()]
        else:
            parsed_raw = [p.strip() for p in s.split(",") if p.strip()]

    if isinstance(parsed_raw, dict):
        if any(k in parsed_raw for k in ("user", "username", "user_id", "id")):
            u_val = (
                parsed_raw.get("user")
                or parsed_raw.get("username")
                or parsed_raw.get("user_id")
                or parsed_raw.get("id")
            )
            lvl_val = parsed_raw.get("access_level") or parsed_raw.get("role") or "editor"
            _push(u_val, lvl_val)
        else:
            for k, v in parsed_raw.items():
                _push(k, v)
    elif isinstance(parsed_raw, (list, tuple, set)):
        for item in parsed_raw:
            if isinstance(item, ParsedWikiCollaboratorRef):
                _push(item.user, item.access_level)
            elif isinstance(item, dict):
                if any(k in item for k in ("user", "username", "user_id", "id")):
                    u_val = (
                        item.get("user")
                        or item.get("username")
                        or item.get("user_id")
                        or item.get("id")
                    )
                    lvl_val = item.get("access_level") or item.get("role") or "editor"
                    _push(u_val, lvl_val)
                elif len(item) == 1:
                    k, v = next(iter(item.items()))
                    _push(k, v)
            elif isinstance(item, str):
                part = item.strip()
                if ":" in part:
                    u_part, lvl_part = part.split(":", 1)
                    _push(u_part, lvl_part)
                else:
                    _push(part, "editor")
            elif isinstance(item, int):
                _push(str(item), "editor")

    by_key: dict[str, ParsedWikiCollaboratorRef] = {}
    order: list[str] = []
    for tok, lvl in entries:
        low = tok.lower()
        if low not in by_key:
            order.append(low)
        by_key[low] = ParsedWikiCollaboratorRef(user=tok, access_level=lvl)
    return [by_key[k] for k in order]


@dataclass(frozen=True)
class ParsedWikiLinkRef:
    target_type: str  # wiki | item | project | location
    target_id: str
    label: str | None = None


@dataclass
class ParsedWikiDocument:
    slug: str
    title: str
    page_type: str
    visibility: WikiVisibility = "public"
    owner: str | None = None
    collaborators: list[ParsedWikiCollaboratorRef] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    linked_item_ids: list[int] = field(default_factory=list)
    linked_project_ids: list[int] = field(default_factory=list)
    linked_location_ids: list[int] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    updated_at: datetime = field(default_factory=utcnow)
    body: str = ""
    links: list[ParsedWikiLinkRef] = field(default_factory=list)


@dataclass
class WikiSearchHit:
    doc_id: str
    source_type: str  # wiki | user_guide | datasheet | book
    slug: str
    title: str
    snippet_html: Markup
    tags: list[str]
    page_type: str
    updated_at: datetime | None = None
    rank: float = 0.0
    title_html: Markup | None = None
    section_title: str | None = None
    section_anchor: str | None = None
    context_snippets: list[Markup] = field(default_factory=list)
    visibility: WikiVisibility = "public"
    url: str = ""

    def __post_init__(self) -> None:
        if not self.url:
            if self.source_type == "user_guide":
                self.url = f"/wiki/guide/{self.slug}"
            elif self.source_type == "datasheet":
                clean = self.slug.lstrip("/")
                self.url = f"/attachments/{clean}"
            elif self.source_type == "book":
                clean = self.slug.lstrip("/")
                self.url = f"/literature/files/{clean}"
            else:
                self.url = f"/wiki/{self.slug}"


@dataclass
class GuideSectionSummary:
    guide_slug: str
    guide_title: str
    title: str
    anchor: str
    excerpt: str
    snippet_html: Markup | None = None


@dataclass
class RenderedEntityCards:
    items: list[ItemSummaryView] = field(default_factory=list)
    projects: list[Project] = field(default_factory=list)
    locations: list[tuple[StorageLocation, str, bool]] = field(default_factory=list)


def parse_wikilink_token(token: str) -> ParsedWikiLinkRef | None:
    """Parse inner text of `[[...]]` into a typed wiki or entity link."""
    raw = (token or "").strip()
    if not raw:
        return None
    if "|" in raw:
        target_part, label_part = raw.split("|", 1)
        label = label_part.strip() or None
    else:
        target_part = raw
        label = None

    target_clean = target_part.strip()
    if not target_clean:
        return None

    if ":" in target_clean:
        prefix, rest = target_clean.split(":", 1)
        p_low = prefix.strip().lower()
        r_clean = rest.strip()
        if p_low == "item" and r_clean.isdigit():
            return ParsedWikiLinkRef(WikiTargetType.ITEM.value, str(int(r_clean)), label)
        if p_low in ("project", "proj") and r_clean.isdigit():
            return ParsedWikiLinkRef(WikiTargetType.PROJECT.value, str(int(r_clean)), label)
        if p_low in ("loc", "location", "bin") and r_clean.isdigit():
            return ParsedWikiLinkRef(WikiTargetType.LOCATION.value, str(int(r_clean)), label)
        if p_low == "wiki" and r_clean:
            slug = slugify_wiki_id(r_clean, fallback="")
            if slug:
                explicit_lbl = label if label else (r_clean if r_clean != slug else None)
                return ParsedWikiLinkRef(WikiTargetType.WIKI.value, slug, explicit_lbl)

    slug = slugify_wiki_id(target_clean, fallback="")
    if not slug:
        return None
    explicit_lbl = label if label else (target_clean if target_clean != slug else None)
    return ParsedWikiLinkRef(WikiTargetType.WIKI.value, slug, explicit_lbl)


def extract_wikilinks_from_body(body: str) -> list[ParsedWikiLinkRef]:
    """Extract all `[[...]]` wikilinks outside fenced and inline code blocks."""
    stripped = _FENCED_CODE_RE.sub("", body or "")
    stripped = _INLINE_CODE_RE.sub("", stripped)
    found: list[ParsedWikiLinkRef] = []
    seen: set[tuple[str, str]] = set()
    for match in _WIKILINK_RE.finditer(stripped):
        parsed = parse_wikilink_token(match.group(1))
        if parsed is None:
            continue
        key = (parsed.target_type, parsed.target_id)
        if key not in seen:
            seen.add(key)
            found.append(parsed)
    return found


class WikiAccessService:
    """
    Central access-control service for LMWiki notes (`public` | `shared` | `private`),
    analogous to `Projects & BOMs` (`ProjectService`), including automatic access
    inheritance from linked `entities.projects` (`Project.owner_user_id` & `ProjectCollaborator`).
    """

    @staticmethod
    def _is_unrestricted(ctx: CurrentUserContext) -> bool:
        if get_settings().auth_mode == "disabled" or ctx.auth_method == "disabled":
            return True
        return bool(ctx.has_permission("system:admin") or ctx.role.name == "admin")

    @staticmethod
    async def _coerce_user_context(
        session: AsyncSession,
        user_or_ctx: CurrentUserContext | User | None,
    ) -> CurrentUserContext:
        from app.services.auth_service import CurrentUserContext as _Ctx

        if isinstance(user_or_ctx, _Ctx):
            return user_or_ctx

        if user_or_ctx is None:
            if get_settings().auth_mode == "disabled":
                admin_role = (
                    await session.execute(select(Role).where(Role.name == "admin"))
                ).scalars().first() or Role(
                    id=1,
                    name="admin",
                    permissions=["wiki:read", "wiki:write", "system:admin"],
                )
                sys_user = (
                    await session.execute(select(User).where(User.username == "system"))
                ).scalars().first() or User(
                    id=1,
                    username="system",
                    display_name="Workshop Admin",
                    role_id=admin_role.id or 1,
                    is_active=True,
                )
                return _Ctx(user=sys_user, role=admin_role, auth_method="disabled")

            guest_role = (
                await session.execute(select(Role).where(Role.name == "guest"))
            ).scalars().first() or Role(
                id=0,
                name="guest",
                permissions=["item:read", "hardware:trigger", "wiki:read"],
            )
            guest_user = User(
                id=0,
                username="guest",
                display_name="Guest",
                role_id=guest_role.id or 0,
                is_active=True,
            )
            return _Ctx(user=guest_user, role=guest_role, auth_method="guest")

        role: Role | None = None
        if user_or_ctx.role_id:
            role = await session.get(Role, user_or_ctx.role_id)
        if role is None:
            role = (
                await session.execute(select(Role).where(Role.name == "guest"))
            ).scalars().first() or Role(
                id=0,
                name="guest",
                permissions=["item:read", "hardware:trigger", "wiki:read"],
            )
        is_guest_user = (user_or_ctx.id or 0) <= 0 or user_or_ctx.username == "guest" or role.name == "guest"
        method: Literal["disabled", "password", "guest"] = (
            "disabled"
            if get_settings().auth_mode == "disabled"
            else ("guest" if is_guest_user else "password")
        )
        return _Ctx(user=user_or_ctx, role=role, auth_method=method)

    @staticmethod
    def _unpack_call(
        page_or_session: WikiPage | AsyncSession,
        user_or_page: CurrentUserContext | User | WikiPage | None,
        user: CurrentUserContext | User | None = None,
        session: AsyncSession | None = None,
    ) -> tuple[AsyncSession | None, WikiPage, CurrentUserContext | User | None]:
        if isinstance(page_or_session, AsyncSession):
            if not isinstance(user_or_page, WikiPage):
                raise TypeError("Expected WikiPage as second argument when passing AsyncSession first.")
            return page_or_session, user_or_page, user
        if not isinstance(page_or_session, WikiPage):
            raise TypeError("Expected WikiPage or AsyncSession as first argument.")
        if isinstance(user_or_page, WikiPage):
            raise TypeError("Unexpected WikiPage as second argument.")
        return session, page_or_session, user_or_page

    @classmethod
    async def _resolve_access_pair(
        cls,
        session: AsyncSession,
        page: WikiPage,
        user_or_ctx: CurrentUserContext | User | None,
    ) -> tuple[bool, bool]:
        ctx = await cls._coerce_user_context(session, user_or_ctx)
        if cls._is_unrestricted(ctx):
            return True, True

        is_guest = ctx.role.name == "guest" or (ctx.user.id or 0) <= 0 or ctx.username == "guest"
        uid = int(ctx.user.id or 0) if not is_guest else 0
        vis = normalize_wiki_visibility(page.visibility)
        is_owner = bool(
            not is_guest
            and uid > 0
            and page.owner_user_id is not None
            and page.owner_user_id == uid
        )

        if vis == "private":
            return (True, True) if is_owner else (False, False)

        explicit_level: WikiAccessLevel | None = None
        if not is_guest and uid > 0 and page.slug:
            wc = (
                await session.execute(
                    select(WikiCollaborator).where(
                        WikiCollaborator.wiki_page_id == page.slug,
                        WikiCollaborator.user_id == uid,
                    )
                )
            ).scalars().first()
            if wc is not None:
                explicit_level = wc.normalized_access_level

        if vis == "public":
            readable = bool(
                is_owner
                or explicit_level is not None
                or ctx.has_permission("wiki:read")
            )
            editable = bool(
                is_owner
                or explicit_level == "editor"
                or (not is_guest and ctx.has_permission("wiki:write"))
            )
            return readable, editable

        # vis == "shared"
        if is_owner:
            return True, True
        if is_guest or uid <= 0:
            return False, False

        levels: set[WikiAccessLevel] = set()
        if explicit_level is not None:
            levels.add(explicit_level)

        proj_ids: list[int] = []
        for raw_pid in page.linked_project_ids or []:
            if isinstance(raw_pid, int) and raw_pid > 0 and raw_pid not in proj_ids:
                proj_ids.append(raw_pid)
            elif str(raw_pid).strip().isdigit():
                val = int(str(raw_pid).strip())
                if val > 0 and val not in proj_ids:
                    proj_ids.append(val)

        if not proj_ids and page.slug:
            link_rows = (
                await session.execute(
                    select(WikiLink.target_id).where(
                        WikiLink.source_slug == page.slug,
                        WikiLink.target_type == WikiTargetType.PROJECT.value,
                    )
                )
            ).scalars().all()
            for raw_tid in link_rows:
                if str(raw_tid).isdigit():
                    val = int(str(raw_tid))
                    if val > 0 and val not in proj_ids:
                        proj_ids.append(val)

        if proj_ids:
            owned_proj = (
                await session.execute(
                    select(Project.id).where(
                        Project.id.in_(proj_ids),
                        Project.owner_user_id == uid,
                    )
                )
            ).scalars().first()
            if owned_proj is not None:
                levels.add("editor")

            p_collabs = (
                await session.execute(
                    select(ProjectCollaborator).where(
                        ProjectCollaborator.project_id.in_(proj_ids),
                        ProjectCollaborator.user_id == uid,
                    )
                )
            ).scalars().all()
            for pc in p_collabs:
                levels.add(pc.access_level)

        if "editor" in levels:
            return True, True
        if "viewer" in levels:
            return True, False
        return False, False

    @classmethod
    async def can_read(
        cls,
        page_or_session: WikiPage | AsyncSession,
        user_or_page: CurrentUserContext | User | WikiPage | None = None,
        user: CurrentUserContext | User | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Return True if `user` is allowed to read `page` (supports `(page, user)` and `(session, page, user)`)."""
        sess, page, usr = cls._unpack_call(page_or_session, user_or_page, user, session)
        if sess is not None:
            readable, _editable = await cls._resolve_access_pair(sess, page, usr)
            return readable
        factory = get_session_factory()
        async with factory() as temp_session:
            readable, _editable = await cls._resolve_access_pair(temp_session, page, usr)
            return readable

    @classmethod
    async def can_edit(
        cls,
        page_or_session: WikiPage | AsyncSession,
        user_or_page: CurrentUserContext | User | WikiPage | None = None,
        user: CurrentUserContext | User | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Return True if `user` is allowed to edit `page` (supports `(page, user)` and `(session, page, user)`)."""
        sess, page, usr = cls._unpack_call(page_or_session, user_or_page, user, session)
        if sess is not None:
            _readable, editable = await cls._resolve_access_pair(sess, page, usr)
            return editable
        factory = get_session_factory()
        async with factory() as temp_session:
            _readable, editable = await cls._resolve_access_pair(temp_session, page, usr)
            return editable

    @classmethod
    async def can_manage_access(
        cls,
        page_or_session: WikiPage | AsyncSession,
        user_or_page: CurrentUserContext | User | WikiPage | None = None,
        user: CurrentUserContext | User | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Return True if `user` can change `visibility` / `collaborators` of `page` (owner, admin, or unowned-note editor)."""
        sess, page, usr = cls._unpack_call(page_or_session, user_or_page, user, session)

        async def _check(active_sess: AsyncSession) -> bool:
            ctx = await cls._coerce_user_context(active_sess, usr)
            if cls._is_unrestricted(ctx):
                return True
            is_guest = ctx.role.name == "guest" or (ctx.user.id or 0) <= 0 or ctx.username == "guest"
            if is_guest:
                return False
            if page.owner_user_id is not None:
                return page.owner_user_id == int(ctx.user.id or 0)
            _r, editable = await cls._resolve_access_pair(active_sess, page, ctx)
            return editable

        if sess is not None:
            return await _check(sess)
        factory = get_session_factory()
        async with factory() as temp_session:
            return await _check(temp_session)

    @classmethod
    async def can_delete(
        cls,
        page_or_session: WikiPage | AsyncSession,
        user_or_page: CurrentUserContext | User | WikiPage | None = None,
        user: CurrentUserContext | User | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Return True if `user` can delete `page` (owner, admin, or editor on an unowned public page)."""
        sess, page, usr = cls._unpack_call(page_or_session, user_or_page, user, session)

        async def _check(active_sess: AsyncSession) -> bool:
            ctx = await cls._coerce_user_context(active_sess, usr)
            if cls._is_unrestricted(ctx):
                return True
            is_guest = ctx.role.name == "guest" or (ctx.user.id or 0) <= 0 or ctx.username == "guest"
            if is_guest:
                return False
            if page.owner_user_id is not None and page.owner_user_id == int(ctx.user.id or 0):
                return True
            if normalize_wiki_visibility(page.visibility) == "public" and page.owner_user_id is None:
                _r, editable = await cls._resolve_access_pair(active_sess, page, ctx)
                return editable
            return False

        if sess is not None:
            return await _check(sess)
        factory = get_session_factory()
        async with factory() as temp_session:
            return await _check(temp_session)

    @classmethod
    async def can_read_guides(
        cls,
        session: AsyncSession,
        user_or_ctx: CurrentUserContext | User | None,
    ) -> bool:
        ctx = await cls._coerce_user_context(session, user_or_ctx)
        if cls._is_unrestricted(ctx):
            return True
        return ctx.has_permission("wiki:read")

    @classmethod
    async def filter_readable_pages(
        cls,
        session: AsyncSession,
        pages: Sequence[WikiPage],
        user_or_ctx: CurrentUserContext | User | None,
    ) -> list[WikiPage]:
        """Batch-filter `pages` to only those readable by `user_or_ctx` without N+1 queries."""
        page_list = list(pages)
        if not page_list:
            return []
        ctx = await cls._coerce_user_context(session, user_or_ctx)
        if cls._is_unrestricted(ctx):
            return page_list

        is_guest = ctx.role.name == "guest" or (ctx.user.id or 0) <= 0 or ctx.username == "guest"
        uid = int(ctx.user.id or 0) if not is_guest else 0
        has_wiki_read = ctx.has_permission("wiki:read")

        explicit_slugs: set[str] = set()
        accessible_project_ids: set[int] = set()

        if not is_guest and uid > 0:
            slugs = [p.slug for p in page_list if p.slug]
            if slugs:
                wc_rows = (
                    await session.execute(
                        select(WikiCollaborator.wiki_page_id).where(
                            WikiCollaborator.wiki_page_id.in_(slugs),
                            WikiCollaborator.user_id == uid,
                        )
                    )
                ).scalars().all()
                explicit_slugs = {str(s) for s in wc_rows}

            shared_proj_ids: set[int] = set()
            for p in page_list:
                if normalize_wiki_visibility(p.visibility) == "shared":
                    for raw_pid in p.linked_project_ids or []:
                        if isinstance(raw_pid, int) and raw_pid > 0:
                            shared_proj_ids.add(raw_pid)
                        elif str(raw_pid).strip().isdigit():
                            val = int(str(raw_pid).strip())
                            if val > 0:
                                shared_proj_ids.add(val)

            if shared_proj_ids:
                owned_p = (
                    await session.execute(
                        select(Project.id).where(
                            Project.id.in_(shared_proj_ids),
                            Project.owner_user_id == uid,
                        )
                    )
                ).scalars().all()
                accessible_project_ids.update(int(pid) for pid in owned_p if pid is not None)

                collab_p = (
                    await session.execute(
                        select(ProjectCollaborator.project_id).where(
                            ProjectCollaborator.project_id.in_(shared_proj_ids),
                            ProjectCollaborator.user_id == uid,
                        )
                    )
                ).scalars().all()
                accessible_project_ids.update(int(pid) for pid in collab_p if pid is not None)

        visible: list[WikiPage] = []
        for p in page_list:
            vis = normalize_wiki_visibility(p.visibility)
            is_owner = bool(not is_guest and uid > 0 and p.owner_user_id is not None and p.owner_user_id == uid)
            if vis == "private":
                if is_owner:
                    visible.append(p)
            elif vis == "public":
                if is_owner or (p.slug in explicit_slugs) or has_wiki_read:
                    visible.append(p)
            else:  # shared
                if is_owner or (p.slug in explicit_slugs):
                    visible.append(p)
                    continue
                if accessible_project_ids:
                    p_ids = {
                        int(str(x).strip())
                        for x in (p.linked_project_ids or [])
                        if str(x).strip().isdigit()
                    }
                    if p_ids & accessible_project_ids:
                        visible.append(p)
        return visible


class WikiIndexService:
    """
    OKF-aligned file-backed LMWiki & SQLite FTS5 knowledge base service (SPEC.md 5.4 & Module I).
    Plain Markdown files with YAML frontmatter under `./data/wiki/*.md` remain the single source of truth.
    """

    _wiki_file_signatures: dict[str, tuple[int, int]] = {}
    _guide_file_signatures: dict[str, tuple[int, int]] = {}
    _datasheet_file_signatures: dict[str, tuple[int, int]] = {}
    _book_file_signatures: dict[str, tuple[int, int]] = {}
    _known_category_slugs: set[str] = {s[0] for s in SYSTEM_WIKI_CATEGORIES}
    _watcher_task: asyncio.Task[None] | None = None
    _watcher_stop_event: asyncio.Event | None = None
    _watcher_wake_event: asyncio.Event | None = None

    @classmethod
    def clear_stat_cache(cls) -> None:
        cls._wiki_file_signatures.clear()
        cls._guide_file_signatures.clear()
        cls._datasheet_file_signatures.clear()
        cls._book_file_signatures.clear()
        cls._known_category_slugs = {s[0] for s in SYSTEM_WIKI_CATEGORIES}

    @classmethod
    def get_known_category_slugs(cls) -> set[str]:
        return set(cls._known_category_slugs)

    @classmethod
    async def seed_system_categories(
        cls,
        session: AsyncSession,
        *,
        commit: bool = True,
    ) -> list[WikiCategory]:
        """Idempotently ensure the 5 built-in system WikiCategory rows exist."""
        rows = list((await session.execute(select(WikiCategory))).scalars().all())
        by_slug = {r.slug: r for r in rows}
        added = False
        for slug, name_de, name_en, sort_order in SYSTEM_WIKI_CATEGORIES:
            if slug not in by_slug:
                cat = WikiCategory(
                    slug=slug,
                    name_de=name_de,
                    name_en=name_en,
                    is_system=True,
                    sort_order=sort_order,
                    created_by_user_id=None,
                )
                session.add(cat)
                by_slug[slug] = cat
                added = True
        if added:
            await session.flush()
            if commit:
                await session.commit()
        ordered = sorted(by_slug.values(), key=lambda c: (c.sort_order, c.slug))
        cls._known_category_slugs = {c.slug for c in ordered}
        return ordered

    @classmethod
    async def list_categories(cls, session: AsyncSession) -> list[WikiCategory]:
        """Return all WikiCategory rows ordered by `sort_order, slug` (auto-seeding system defaults if empty)."""
        return await cls.seed_system_categories(session, commit=False)

    @classmethod
    async def list_categories_with_counts(
        cls,
        session: AsyncSession,
    ) -> list[tuple[WikiCategory, int]]:
        """Return `(WikiCategory, note_count)` pairs for `/admin?tab=catalogs`."""
        cats = await cls.list_categories(session)
        pages = (await session.execute(select(WikiPage))).scalars().all()
        valid_slugs = {c.slug for c in cats}
        counts: dict[str, int] = {c.slug: 0 for c in cats}
        for p in pages:
            eff = p.page_type if p.page_type in valid_slugs else WikiPageType.GENERAL.value
            counts[eff] = counts.get(eff, 0) + 1
        return [(c, counts.get(c.slug, 0)) for c in cats]

    @classmethod
    async def create_category(
        cls,
        session: AsyncSession,
        *,
        name_de: str = "",
        name_en: str = "",
        slug: str | None = None,
        created_by_user_id: int | None = None,
    ) -> tuple[WikiCategory, bool]:
        """Create a custom WikiCategory (or return `(existing, False)` if slug already exists)."""
        clean_de = (name_de or "").strip()
        clean_en = (name_en or "").strip()
        if not clean_de and not clean_en:
            raise ValueError("Category name must not be empty.")
        eff_de = (clean_de or clean_en)[:120]
        eff_en = (clean_en or clean_de)[:120]

        cat_slug = slugify_wiki_category(slug or eff_en or eff_de, fallback="")
        if not cat_slug:
            raise ValueError("Invalid wiki category slug.")

        existing_cats = await cls.seed_system_categories(session, commit=False)
        by_slug = {c.slug: c for c in existing_cats}
        if cat_slug in by_slug:
            return by_slug[cat_slug], False
        hyphen_alt = cat_slug.replace("_", "-")
        if hyphen_alt in by_slug:
            return by_slug[hyphen_alt], False

        next_sort = max([90, *(c.sort_order for c in existing_cats)]) + 10
        cat = WikiCategory(
            slug=cat_slug,
            name_de=eff_de,
            name_en=eff_en,
            is_system=False,
            sort_order=next_sort,
            created_by_user_id=created_by_user_id,
        )
        session.add(cat)
        await session.flush()
        cls._known_category_slugs.add(cat.slug)
        await session.commit()
        await session.refresh(cat)
        # Re-index disk files so any existing .md referencing this slug maps dynamically
        await cls.sync_all(session, force=True)
        return cat, True

    @classmethod
    async def rename_category(
        cls,
        session: AsyncSession,
        *,
        slug: str,
        name_de: str = "",
        name_en: str = "",
    ) -> WikiCategory:
        """Update bilingual display names (`name_de`, `name_en`) for a WikiCategory."""
        await cls.seed_system_categories(session, commit=False)
        target_slug = (slug or "").strip().lower()
        cat = await session.get(WikiCategory, target_slug)
        if cat is None:
            cat = await session.get(WikiCategory, slugify_wiki_category(target_slug))
        if cat is None:
            raise ValueError("Wiki category not found.")

        clean_de = (name_de or "").strip()
        clean_en = (name_en or "").strip()
        if not clean_de and not clean_en:
            raise ValueError("Category name must not be empty.")
        cat.name_de = (clean_de or clean_en)[:120]
        cat.name_en = (clean_en or clean_de)[:120]
        await session.commit()
        await session.refresh(cat)
        return cat

    @classmethod
    async def delete_category(
        cls,
        session: AsyncSession,
        *,
        slug: str,
    ) -> int:
        """Delete a user-defined WikiCategory and fall back affected notes (DB + `.md` disk files) to `general`."""
        await cls.seed_system_categories(session, commit=False)
        target_slug = (slug or "").strip().lower()
        cat = await session.get(WikiCategory, target_slug)
        if cat is None:
            cat = await session.get(WikiCategory, slugify_wiki_category(target_slug))
        if cat is None:
            raise ValueError("Wiki category not found.")
        if cat.is_system:
            raise ValueError("System wiki categories cannot be deleted.")

        removed_slug = cat.slug
        cls._known_category_slugs.discard(removed_slug)

        affected_pages = list(
            (
                await session.execute(
                    select(WikiPage).where(WikiPage.page_type == removed_slug)
                )
            )
            .scalars()
            .all()
        )
        fallback_count = 0
        for pg in affected_pages:
            pg.page_type = WikiPageType.GENERAL.value
            fallback_count += 1
            doc = cls.read_page_document(pg.slug)
            if doc is not None:
                doc.page_type = WikiPageType.GENERAL.value
                serialized = cls.serialize_markdown_document(doc)
                md_path = cls.resolve_page_path(pg.slug)
                tmp_path = md_path.with_suffix(".md.tmp")
                tmp_path.write_text(serialized, encoding="utf-8")
                tmp_path.replace(md_path)
                st = md_path.stat()
                pg.file_mtime_ns = int(st.st_mtime_ns)
                cls._wiki_file_signatures[str(md_path.resolve())] = (
                    int(st.st_mtime_ns),
                    int(st.st_size),
                )

        await session.delete(cat)
        await session.commit()
        return fallback_count

    @classmethod
    async def get_sync_interval_seconds(cls, session: AsyncSession) -> int:
        from app.services.settings_service import SettingsService

        return await SettingsService.get_wiki_sync_interval_seconds(session)

    @classmethod
    def notify_watcher_config_changed(cls) -> None:
        if cls._watcher_wake_event is not None:
            cls._watcher_wake_event.set()

    @classmethod
    def is_background_watcher_running(cls) -> bool:
        return cls._watcher_task is not None and not cls._watcher_task.done()

    @classmethod
    async def run_background_sync_once(cls) -> dict[str, int] | None:
        """Run one incremental sync tick if `wiki_sync_interval_seconds > 0`."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            interval = await cls.get_sync_interval_seconds(session)
            if interval <= 0:
                return None
            return await cls.sync_all(session, force=False)

    @classmethod
    async def _background_watcher_loop(cls) -> None:
        stop_ev = cls._watcher_stop_event
        wake_ev = cls._watcher_wake_event
        if stop_ev is None or wake_ev is None:
            return
        while not stop_ev.is_set():
            interval = 60
            try:
                session_factory = get_session_factory()
                async with session_factory() as session:
                    interval = await cls.get_sync_interval_seconds(session)
            except Exception as exc:
                logger.debug("Wiki background watcher interval lookup skipped: %s", exc)

            wake_ev.clear()
            if stop_ev.is_set():
                break

            if interval <= 0:
                await wake_ev.wait()
                continue

            timed_out = False
            try:
                await asyncio.wait_for(wake_ev.wait(), timeout=float(interval))
            except asyncio.TimeoutError:
                timed_out = True

            if stop_ev.is_set():
                break
            if timed_out:
                try:
                    await cls.run_background_sync_once()
                except Exception as exc:
                    logger.warning("Wiki background sync tick failed: %s", exc)

    @classmethod
    def start_background_watcher(cls) -> asyncio.Task[None]:
        if cls._watcher_task is not None and not cls._watcher_task.done():
            return cls._watcher_task
        cls._watcher_stop_event = asyncio.Event()
        cls._watcher_wake_event = asyncio.Event()
        cls._watcher_task = asyncio.create_task(
            cls._background_watcher_loop(),
            name="lmwiki-background-sync",
        )
        return cls._watcher_task

    @classmethod
    async def stop_background_watcher(cls) -> None:
        if cls._watcher_stop_event is not None:
            cls._watcher_stop_event.set()
        if cls._watcher_wake_event is not None:
            cls._watcher_wake_event.set()
        task = cls._watcher_task
        cls._watcher_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        cls._watcher_stop_event = None
        cls._watcher_wake_event = None

    @staticmethod
    def get_wiki_dir() -> Path:
        wiki_dir = get_settings().wiki_dir
        wiki_dir.mkdir(parents=True, exist_ok=True)
        return wiki_dir

    @staticmethod
    def get_docs_dir() -> Path:
        return get_settings().docs_dir

    @staticmethod
    def get_attachments_dir() -> Path:
        att_dir = get_settings().attachments_dir
        att_dir.mkdir(parents=True, exist_ok=True)
        return att_dir

    @staticmethod
    def get_literature_dir() -> Path:
        lit_dir = get_settings().literature_dir
        lit_dir.mkdir(parents=True, exist_ok=True)
        return lit_dir

    @classmethod
    def resolve_page_path(cls, slug: str) -> Path:
        safe_slug = slugify_wiki_id(slug, fallback="")
        if not safe_slug:
            raise ValueError("Invalid wiki page slug.")
        wiki_dir = cls.get_wiki_dir().resolve()
        candidate = (wiki_dir / f"{safe_slug}.md").resolve()
        if candidate.parent != wiki_dir:
            raise ValueError("Path traversal outside wiki directory is not allowed.")
        return candidate

    @staticmethod
    def parse_markdown_document(
        raw_text: str,
        *,
        fallback_slug: str = "note",
        fallback_mtime: datetime | None = None,
        valid_categories: set[str] | frozenset[str] | None = None,
    ) -> ParsedWikiDocument:
        text_norm = (raw_text or "").replace("\r\n", "\n")
        meta: dict[str, Any] = {}
        body = text_norm

        fm_match = _FRONTMATTER_RE.match(text_norm)
        if fm_match:
            fm_raw, body_part = fm_match.group(1), fm_match.group(2)
            try:
                loaded = yaml.safe_load(fm_raw)
                if isinstance(loaded, dict):
                    meta = loaded
                    body = body_part
            except Exception as exc:
                logger.warning("Ignoring malformed YAML frontmatter for %s: %s", fallback_slug, exc)

        raw_id = str(meta.get("id") or meta.get("slug") or fallback_slug).strip()
        slug = slugify_wiki_id(raw_id, fallback=slugify_wiki_id(fallback_slug, fallback="note"))

        raw_title = str(meta.get("title") or "").strip()
        if not raw_title:
            h1 = _HEADING_H1_RE.search(body)
            if h1:
                raw_title = h1.group(1).strip()
            else:
                raw_title = slug.replace("-", " ").replace("_", " ").title()

        raw_cat = meta.get("category")
        if raw_cat in (None, ""):
            raw_cat = meta.get("type")
        if raw_cat in (None, ""):
            raw_cat = meta.get("page_type")
        page_type = normalize_page_type(
            str(raw_cat or ""),
            valid_categories=valid_categories,
        )
        visibility = normalize_wiki_visibility(meta.get("visibility"))
        raw_owner = meta.get("owner")
        if raw_owner in (None, ""):
            raw_owner = meta.get("owner_username")
        if raw_owner in (None, ""):
            raw_owner = meta.get("owner_user_id")
        owner = _normalize_owner_token(raw_owner)
        collaborators = _normalize_collaborator_refs(meta.get("collaborators"))
        tags = _normalize_str_list(meta.get("tags"))
        sources = _normalize_str_list(meta.get("sources"))

        entities_raw = meta.get("entities") if isinstance(meta.get("entities"), dict) else {}
        item_ids = _normalize_int_list(
            entities_raw.get("items", meta.get("linked_item_ids"))
        )
        project_ids = _normalize_int_list(
            entities_raw.get("projects", meta.get("linked_project_ids"))
        )
        location_ids = _normalize_int_list(
            entities_raw.get("locations", meta.get("linked_location_ids"))
        )

        inline_links = extract_wikilinks_from_body(body)
        link_map: dict[tuple[str, str], ParsedWikiLinkRef] = {
            (lnk.target_type, lnk.target_id): lnk for lnk in inline_links
        }

        for iid in item_ids:
            link_map.setdefault(
                (WikiTargetType.ITEM.value, str(iid)),
                ParsedWikiLinkRef(WikiTargetType.ITEM.value, str(iid)),
            )
        for pid in project_ids:
            link_map.setdefault(
                (WikiTargetType.PROJECT.value, str(pid)),
                ParsedWikiLinkRef(WikiTargetType.PROJECT.value, str(pid)),
            )
        for lid in location_ids:
            link_map.setdefault(
                (WikiTargetType.LOCATION.value, str(lid)),
                ParsedWikiLinkRef(WikiTargetType.LOCATION.value, str(lid)),
            )

        for (t_type, t_id) in link_map:
            if t_type == WikiTargetType.ITEM.value and t_id.isdigit():
                val = int(t_id)
                if val not in item_ids:
                    item_ids.append(val)
            elif t_type == WikiTargetType.PROJECT.value and t_id.isdigit():
                val = int(t_id)
                if val not in project_ids:
                    project_ids.append(val)
            elif t_type == WikiTargetType.LOCATION.value and t_id.isdigit():
                val = int(t_id)
                if val not in location_ids:
                    location_ids.append(val)

        updated_at = (
            _parse_iso_datetime(meta.get("updated_at"))
            if meta.get("updated_at")
            else (fallback_mtime or utcnow())
        )

        return ParsedWikiDocument(
            slug=slug,
            title=raw_title[:240],
            page_type=page_type,
            visibility=visibility,
            owner=owner,
            collaborators=collaborators,
            tags=tags,
            linked_item_ids=item_ids,
            linked_project_ids=project_ids,
            linked_location_ids=location_ids,
            sources=sources,
            updated_at=updated_at,
            body=body.strip("\n"),
            links=list(link_map.values()),
        )

    @staticmethod
    def serialize_markdown_document(
        doc: ParsedWikiDocument,
        *,
        valid_categories: set[str] | frozenset[str] | None = None,
    ) -> str:
        """Serialize a `ParsedWikiDocument` with canonical OKF YAML frontmatter + Markdown body."""
        norm_cat = normalize_page_type(doc.page_type, valid_categories=valid_categories)
        norm_vis = normalize_wiki_visibility(doc.visibility)
        frontmatter: dict[str, Any] = {
            "id": doc.slug,
            "title": doc.title,
            "category": norm_cat,
            "type": norm_cat,
            "visibility": norm_vis,
        }
        clean_owner = _normalize_owner_token(doc.owner)
        if clean_owner:
            frontmatter["owner"] = clean_owner
        if doc.collaborators:
            frontmatter["collaborators"] = [
                {
                    "user": c.user,
                    "access_level": normalize_wiki_access_level(c.access_level),
                }
                for c in doc.collaborators
                if _normalize_owner_token(c.user)
            ]
        frontmatter.update(
            {
                "tags": list(doc.tags),
                "entities": {
                    "items": list(doc.linked_item_ids),
                    "projects": list(doc.linked_project_ids),
                    "locations": list(doc.linked_location_ids),
                },
                "sources": list(doc.sources),
                "updated_at": doc.updated_at.astimezone(timezone.utc).isoformat(),
            }
        )
        yaml_block = yaml.safe_dump(
            frontmatter,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ).strip()
        clean_body = (doc.body or "").replace("\r\n", "\n").strip("\n")
        if clean_body:
            return f"---\n{yaml_block}\n---\n\n{clean_body}\n"
        return f"---\n{yaml_block}\n---\n"

    @classmethod
    async def _ensure_fts_table(cls, session: AsyncSession) -> None:
        await session.execute(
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

    @classmethod
    async def _upsert_fts_entry(
        cls,
        session: AsyncSession,
        *,
        doc_id: str,
        source_type: str,
        slug: str,
        title: str,
        body: str,
        tags: list[str],
    ) -> None:
        await cls._ensure_fts_table(session)
        await session.execute(
            text("DELETE FROM document_index WHERE doc_id = :doc_id"),
            {"doc_id": doc_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO document_index (doc_id, source_type, slug, title, body, tags)
                VALUES (:doc_id, :source_type, :slug, :title, :body, :tags)
                """
            ),
            {
                "doc_id": doc_id,
                "source_type": source_type,
                "slug": slug,
                "title": title,
                "body": body,
                "tags": " ".join(tags),
            },
        )

    @staticmethod
    async def _resolve_user_ref(
        session: AsyncSession,
        token: str | int | None,
    ) -> User | None:
        clean = _normalize_owner_token(token)
        if not clean:
            return None
        if clean.isdigit():
            uid = int(clean)
            if uid > 0:
                by_id = await session.get(User, uid)
                if by_id is not None and by_id.username != "guest":
                    return by_id
        return (
            await session.execute(
                select(User).where(
                    func.lower(User.username) == clean.lower(),
                    User.username != "guest",
                )
            )
        ).scalars().first()

    @classmethod
    async def list_collaborators(
        cls,
        session: AsyncSession,
        slug: str,
    ) -> list[WikiCollaboratorView]:
        safe_slug = slugify_wiki_id(slug, fallback="")
        if not safe_slug:
            return []
        rows = (
            await session.execute(
                select(WikiCollaborator, User)
                .join(User, WikiCollaborator.user_id == User.id)
                .where(WikiCollaborator.wiki_page_id == safe_slug)
                .order_by(User.username.asc())
            )
        ).all()
        return [WikiCollaboratorView(collaborator=r[0], user=r[1]) for r in rows]

    @classmethod
    async def sync_page_access_to_disk(
        cls,
        session: AsyncSession,
        page_or_slug: WikiPage | str,
        *,
        commit: bool = True,
    ) -> WikiPage | None:
        """Synchronize DB `WikiPage.visibility`, `owner_user_id`, and `WikiCollaborator` rows back to YAML frontmatter on disk."""
        page = (
            page_or_slug
            if isinstance(page_or_slug, WikiPage)
            else await session.get(WikiPage, slugify_wiki_id(str(page_or_slug), fallback=""))
        )
        if page is None:
            return None
        doc = cls.read_page_document(page.slug)
        if doc is None:
            return page

        valid_cats = {c.slug for c in await cls.list_categories(session)}
        owner_user = await session.get(User, page.owner_user_id) if page.owner_user_id else None
        collab_views = await cls.list_collaborators(session, page.slug)

        doc.visibility = normalize_wiki_visibility(page.visibility)
        doc.owner = (
            owner_user.username
            if (owner_user is not None and owner_user.username != "guest")
            else None
        )
        doc.collaborators = [
            ParsedWikiCollaboratorRef(
                user=cv.user.username,
                access_level=cv.collaborator.normalized_access_level,
            )
            for cv in collab_views
            if cv.user.username != "guest" and cv.user.id != page.owner_user_id
        ]

        serialized = cls.serialize_markdown_document(doc, valid_categories=valid_cats)
        md_path = cls.resolve_page_path(page.slug)
        tmp_path = md_path.with_suffix(".md.tmp")
        tmp_path.write_text(serialized, encoding="utf-8")
        tmp_path.replace(md_path)
        st = md_path.stat()
        page.file_mtime_ns = int(st.st_mtime_ns)
        cls._wiki_file_signatures[str(md_path.resolve())] = (
            int(st.st_mtime_ns),
            int(st.st_size),
        )
        session.add(page)
        await session.flush()
        if commit:
            await session.commit()
            await session.refresh(page)
        return page

    @classmethod
    async def set_page_visibility(
        cls,
        session: AsyncSession,
        slug: str,
        visibility: str,
        *,
        owner_user_id: int | None = None,
    ) -> WikiPage:
        safe_slug = slugify_wiki_id(slug, fallback="")
        page = await session.get(WikiPage, safe_slug) if safe_slug else None
        if page is None:
            raise ValueError("wiki_page_not_found")
        page.visibility = normalize_wiki_visibility(visibility, strict=True)
        if owner_user_id is not None and owner_user_id > 0:
            page.owner_user_id = owner_user_id
        session.add(page)
        await session.flush()
        synced = await cls.sync_page_access_to_disk(session, page, commit=True)
        return synced or page

    @classmethod
    async def add_collaborator(
        cls,
        session: AsyncSession,
        slug: str,
        *,
        user_id: int,
        access_level: str = "editor",
    ) -> WikiCollaborator:
        safe_slug = slugify_wiki_id(slug, fallback="")
        page = await session.get(WikiPage, safe_slug) if safe_slug else None
        if page is None:
            raise ValueError("wiki_page_not_found")
        user = await session.get(User, user_id)
        if user is None or not user.is_active or user.username == "guest":
            raise ValueError("user_not_found")
        if page.owner_user_id is not None and page.owner_user_id == user_id:
            raise ValueError("owner_is_already_member")
        norm_lvl = normalize_wiki_access_level(access_level, strict=True)
        existing = (
            await session.execute(
                select(WikiCollaborator).where(
                    WikiCollaborator.wiki_page_id == safe_slug,
                    WikiCollaborator.user_id == user_id,
                )
            )
        ).scalars().first()
        if existing is not None:
            existing.access_level = norm_lvl
            session.add(existing)
            await session.flush()
            await cls.sync_page_access_to_disk(session, page, commit=True)
            await session.refresh(existing)
            return existing
        collab = WikiCollaborator(
            wiki_page_id=safe_slug,
            user_id=user_id,
            access_level=norm_lvl,
        )
        session.add(collab)
        await session.flush()
        await cls.sync_page_access_to_disk(session, page, commit=True)
        await session.refresh(collab)
        return collab

    @classmethod
    async def remove_collaborator(
        cls,
        session: AsyncSession,
        slug: str,
        *,
        user_id: int,
    ) -> bool:
        safe_slug = slugify_wiki_id(slug, fallback="")
        page = await session.get(WikiPage, safe_slug) if safe_slug else None
        if page is None:
            return False
        existing = (
            await session.execute(
                select(WikiCollaborator).where(
                    WikiCollaborator.wiki_page_id == safe_slug,
                    WikiCollaborator.user_id == user_id,
                )
            )
        ).scalars().first()
        if existing is None:
            return False
        await session.delete(existing)
        await session.flush()
        await cls.sync_page_access_to_disk(session, page, commit=True)
        return True

    @classmethod
    async def _upsert_parsed_page_in_db(
        cls,
        session: AsyncSession,
        doc: ParsedWikiDocument,
        *,
        file_mtime_ns: int = 0,
    ) -> WikiPage:
        owner_user = await cls._resolve_user_ref(session, doc.owner)
        owner_uid = (
            int(owner_user.id)
            if (owner_user is not None and owner_user.id is not None and owner_user.id > 0)
            else None
        )
        norm_vis = normalize_wiki_visibility(doc.visibility)

        page = await session.get(WikiPage, doc.slug)
        if page is None:
            page = WikiPage(
                slug=doc.slug,
                title=doc.title,
                page_type=doc.page_type,
                owner_user_id=owner_uid,
                visibility=norm_vis,
                tags=list(doc.tags),
                linked_item_ids=list(doc.linked_item_ids),
                linked_project_ids=list(doc.linked_project_ids),
                linked_location_ids=list(doc.linked_location_ids),
                sources=list(doc.sources),
                file_mtime_ns=file_mtime_ns,
                is_stale=False,
                updated_at=doc.updated_at,
            )
            session.add(page)
        else:
            page.title = doc.title
            page.page_type = doc.page_type
            page.owner_user_id = owner_uid
            page.visibility = norm_vis
            page.tags = list(doc.tags)
            page.linked_item_ids = list(doc.linked_item_ids)
            page.linked_project_ids = list(doc.linked_project_ids)
            page.linked_location_ids = list(doc.linked_location_ids)
            page.sources = list(doc.sources)
            page.file_mtime_ns = file_mtime_ns
            page.is_stale = False
            page.updated_at = doc.updated_at

        await session.flush()

        await session.execute(
            delete(WikiCollaborator).where(WikiCollaborator.wiki_page_id == doc.slug)
        )
        seen_collab_uids: set[int] = set()
        for c_ref in doc.collaborators:
            c_user = await cls._resolve_user_ref(session, c_ref.user)
            if c_user is None or c_user.id is None or c_user.id <= 0:
                continue
            if owner_uid is not None and c_user.id == owner_uid:
                continue
            if c_user.id in seen_collab_uids:
                continue
            seen_collab_uids.add(c_user.id)
            session.add(
                WikiCollaborator(
                    wiki_page_id=doc.slug,
                    user_id=int(c_user.id),
                    access_level=normalize_wiki_access_level(c_ref.access_level),
                )
            )

        await session.execute(
            delete(WikiLink).where(WikiLink.source_slug == doc.slug)
        )
        for lnk in doc.links:
            if lnk.target_type == WikiTargetType.WIKI.value and lnk.target_id == doc.slug:
                continue
            session.add(
                WikiLink(
                    source_slug=doc.slug,
                    target_type=lnk.target_type,
                    target_id=lnk.target_id,
                )
            )

        await cls._upsert_fts_entry(
            session,
            doc_id=f"wiki:{doc.slug}",
            source_type="wiki",
            slug=doc.slug,
            title=doc.title,
            body=doc.body,
            tags=doc.tags,
        )
        return page

    @classmethod
    async def _sync_static_guides_incremental(
        cls,
        session: AsyncSession,
        *,
        force: bool = False,
    ) -> tuple[int, int]:
        """Incrementally index `docs/user_guide_{en,de}.md` into SQLite FTS5 using `(mtime_ns, st_size)`."""
        await cls._ensure_fts_table(session)
        docs_dir = cls.get_docs_dir()
        existing_guide_ids = {
            str(r[0])
            for r in (
                await session.execute(
                    text("SELECT doc_id FROM document_index WHERE source_type = 'user_guide'")
                )
            ).all()
        }
        present = 0
        synced = 0
        for guide_slug in STATIC_GUIDE_SLUGS:
            guide_path = docs_dir / f"{guide_slug}.md"
            path_key = str(guide_path.resolve())
            doc_id = f"guide:{guide_slug}"
            if not guide_path.exists():
                cls._guide_file_signatures.pop(path_key, None)
                if doc_id in existing_guide_ids:
                    await session.execute(
                        text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                        {"doc_id": doc_id},
                    )
                    synced += 1
                continue

            present += 1
            stat = guide_path.stat()
            sig = (int(stat.st_mtime_ns), int(stat.st_size))
            if (
                not force
                and doc_id in existing_guide_ids
                and cls._guide_file_signatures.get(path_key) == sig
            ):
                continue

            raw_md = guide_path.read_text(encoding="utf-8")
            parsed = cls.parse_markdown_document(raw_md, fallback_slug=guide_slug)
            await cls._upsert_fts_entry(
                session,
                doc_id=doc_id,
                source_type="user_guide",
                slug=guide_slug,
                title=parsed.title,
                body=parsed.body,
                tags=parsed.tags,
            )
            cls._guide_file_signatures[path_key] = sig
            synced += 1
        return present, synced

    @classmethod
    async def sync_static_guides(cls, session: AsyncSession, *, force: bool = True) -> int:
        """Index static app help guides (`docs/user_guide_{en,de}.md`) into SQLite FTS5."""
        present, _synced = await cls._sync_static_guides_incremental(session, force=force)
        return present

    @classmethod
    async def _sync_datasheets_incremental(
        cls,
        session: AsyncSession,
        *,
        force: bool = False,
    ) -> tuple[int, int]:
        """Incrementally extract & index cached PDF datasheets under `<DATA_DIR>/attachments/` (`source_type='datasheet'`)."""
        from app.services.document_extract_service import extract_document_from_path

        await cls._ensure_fts_table(session)
        att_dir = cls.get_attachments_dir()
        existing_ids = {
            str(r[0])
            for r in (
                await session.execute(
                    text("SELECT doc_id FROM document_index WHERE source_type = 'datasheet'")
                )
            ).all()
        }

        pdf_files = [
            p
            for p in sorted(att_dir.rglob("*.pdf"))
            if p.is_file() and not p.name.startswith((".", "_"))
        ]
        if not pdf_files and not existing_ids:
            return 0, 0

        # Build reverse lookup from attachment filename -> linked Item(s) for rich metadata
        items_by_filename: dict[str, list[Item]] = {}
        if pdf_files:
            all_items = list((await session.execute(select(Item))).scalars().all())
            for it in all_items:
                refs: list[str] = list(it.attachments or [])
                local_ds = str((it.attributes or {}).get("datasheet_local") or "").strip()
                if local_ds and local_ds not in refs:
                    refs.append(local_ds)
                for ref in refs:
                    fname = str(ref or "").rsplit("/", 1)[-1].strip().lower()
                    if fname:
                        items_by_filename.setdefault(fname, []).append(it)

        seen_doc_ids: set[str] = set()
        seen_paths: set[str] = set()
        present = 0
        synced = 0

        for pdf_path in pdf_files:
            try:
                rel_posix = pdf_path.relative_to(att_dir).as_posix()
                doc_id = f"datasheet:{rel_posix}"
                path_key = str(pdf_path.resolve())
                seen_doc_ids.add(doc_id)
                seen_paths.add(path_key)
                present += 1

                stat = pdf_path.stat()
                sig = (int(stat.st_mtime_ns), int(stat.st_size))
                if (
                    not force
                    and doc_id in existing_ids
                    and cls._datasheet_file_signatures.get(path_key) == sig
                ):
                    continue

                extracted = extract_document_from_path(pdf_path)
                linked_items = items_by_filename.get(pdf_path.name.lower(), [])
                tags: list[str] = ["datasheet"]
                header_lines: list[str] = []
                title = extracted.title or pdf_path.stem.replace("_", " ")

                if linked_items:
                    primary = linked_items[0]
                    attrs = primary.attributes or {}
                    mpn = str(attrs.get("mpn") or "").strip()
                    mfg = str(attrs.get("manufacturer") or "").strip()
                    title = (
                        f"{primary.name} ({mpn}) — Datasheet"
                        if mpn and mpn.lower() not in primary.name.lower()
                        else f"{primary.name} — Datasheet"
                    )
                    for li in linked_items:
                        l_attrs = li.attributes or {}
                        for tok in (
                            li.code,
                            str(l_attrs.get("mpn") or ""),
                            str(l_attrs.get("manufacturer") or ""),
                            str(l_attrs.get("package") or l_attrs.get("footprint") or ""),
                        ):
                            clean_tok = str(tok or "").strip()
                            if clean_tok and clean_tok not in tags:
                                tags.append(clean_tok)
                        header_lines.append(
                            f"Component: {li.name} | Code: {li.code or ''} | MPN: {l_attrs.get('mpn', '')} | Value: {l_attrs.get('value', '')}"
                        )
                    if mfg and mfg not in header_lines[0]:
                        header_lines.append(f"Manufacturer: {mfg}")

                full_body = "\n".join(
                    part for part in ("\n".join(header_lines), extracted.body) if part.strip()
                ).strip()
                if not full_body:
                    full_body = title

                await cls._upsert_fts_entry(
                    session,
                    doc_id=doc_id,
                    source_type="datasheet",
                    slug=rel_posix,
                    title=title[:240],
                    body=full_body,
                    tags=tags,
                )
                cls._datasheet_file_signatures[path_key] = sig
                synced += 1
            except Exception as exc:
                logger.warning("Failed to index datasheet %s: %s", pdf_path, exc)

        att_prefix = str(att_dir.resolve())
        for cached_key in list(cls._datasheet_file_signatures.keys()):
            if cached_key.startswith(att_prefix) and cached_key not in seen_paths:
                cls._datasheet_file_signatures.pop(cached_key, None)

        for stale_doc_id in existing_ids - seen_doc_ids:
            await session.execute(
                text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                {"doc_id": stale_doc_id},
            )
            synced += 1

        return present, synced

    @classmethod
    async def sync_datasheets(cls, session: AsyncSession, *, force: bool = False) -> int:
        present, _synced = await cls._sync_datasheets_incremental(session, force=force)
        await session.commit()
        return present

    @classmethod
    async def _sync_literature_books_incremental(
        cls,
        session: AsyncSession,
        *,
        force: bool = False,
    ) -> tuple[int, int]:
        """Incrementally extract & index e-books (`.pdf`, `.epub`, `.md`, `.txt`) under `<DATA_DIR>/literature/` (`source_type='book'`)."""
        from app.services.document_extract_service import extract_document_from_path

        await cls._ensure_fts_table(session)
        lit_dir = cls.get_literature_dir()
        existing_ids = {
            str(r[0])
            for r in (
                await session.execute(
                    text("SELECT doc_id FROM document_index WHERE source_type = 'book'")
                )
            ).all()
        }

        supported_exts = {".pdf", ".epub", ".md", ".markdown", ".txt"}
        book_files = [
            p
            for p in sorted(lit_dir.rglob("*"))
            if p.is_file()
            and p.suffix.lower() in supported_exts
            and not p.name.startswith((".", "_"))
        ]
        if not book_files and not existing_ids:
            return 0, 0

        lit_items: list[Item] = []
        if book_files:
            lit_items = list(
                (
                    await session.execute(
                        select(Item).where(Item.plugin_type == "literature")
                    )
                )
                .scalars()
                .all()
            )

        def _match_lit_item(b_path: Path) -> Item | None:
            fname_low = b_path.name.lower()
            stem_digits = re.sub(r"\D", "", b_path.stem)
            for it in lit_items:
                for att in it.attachments or []:
                    if str(att or "").rsplit("/", 1)[-1].lower() == fname_low:
                        return it
                isbn = re.sub(r"\D", "", str((it.attributes or {}).get("isbn") or ""))
                if isbn and len(isbn) >= 10 and isbn in stem_digits:
                    return it
            return None

        seen_doc_ids: set[str] = set()
        seen_paths: set[str] = set()
        present = 0
        synced = 0

        for book_path in book_files:
            try:
                rel_posix = book_path.relative_to(lit_dir).as_posix()
                doc_id = f"book:{rel_posix}"
                path_key = str(book_path.resolve())
                seen_doc_ids.add(doc_id)
                seen_paths.add(path_key)
                present += 1

                stat = book_path.stat()
                sig = (int(stat.st_mtime_ns), int(stat.st_size))
                if (
                    not force
                    and doc_id in existing_ids
                    and cls._book_file_signatures.get(path_key) == sig
                ):
                    continue

                extracted = extract_document_from_path(book_path)
                matched_item = _match_lit_item(book_path)
                tags: list[str] = ["book", "literature", book_path.suffix.lstrip(".").lower()]
                for t_val in extracted.tags:
                    if t_val and t_val not in tags:
                        tags.append(t_val)

                header_lines: list[str] = []
                title = extracted.title or book_path.stem.replace("_", " ").replace("-", " ")
                author = extracted.author

                if matched_item is not None:
                    attrs = matched_item.attributes or {}
                    title = matched_item.name or title
                    author = str(attrs.get("author") or author or "").strip()
                    isbn = str(attrs.get("isbn") or "").strip()
                    if isbn and isbn not in tags:
                        tags.append(isbn)
                    if matched_item.code and matched_item.code not in tags:
                        tags.append(matched_item.code)
                    header_lines.append(
                        f"Book: {title} | Author: {author} | ISBN: {isbn}"
                    )
                elif author:
                    header_lines.append(f"Book: {title} | Author: {author}")

                if author:
                    for a_tok in re.findall(r"[\w]+", author):
                        if len(a_tok) >= 3 and a_tok not in tags:
                            tags.append(a_tok)

                full_body = "\n".join(
                    part for part in ("\n".join(header_lines), extracted.body) if part.strip()
                ).strip()
                if not full_body:
                    full_body = title

                await cls._upsert_fts_entry(
                    session,
                    doc_id=doc_id,
                    source_type="book",
                    slug=rel_posix,
                    title=title[:240],
                    body=full_body,
                    tags=tags,
                )
                cls._book_file_signatures[path_key] = sig
                synced += 1
            except Exception as exc:
                logger.warning("Failed to index literature e-book %s: %s", book_path, exc)

        lit_prefix = str(lit_dir.resolve())
        for cached_key in list(cls._book_file_signatures.keys()):
            if cached_key.startswith(lit_prefix) and cached_key not in seen_paths:
                cls._book_file_signatures.pop(cached_key, None)

        for stale_doc_id in existing_ids - seen_doc_ids:
            await session.execute(
                text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                {"doc_id": stale_doc_id},
            )
            synced += 1

        return present, synced

    @classmethod
    async def sync_literature_books(cls, session: AsyncSession, *, force: bool = False) -> int:
        present, _synced = await cls._sync_literature_books_incremental(session, force=force)
        await session.commit()
        return present

    @classmethod
    async def sync_all(cls, session: AsyncSession, *, force: bool = False) -> dict[str, int]:
        """
        Incrementally synchronize `./data/wiki/*.md` files and static user guides
        (`docs/user_guide_{en,de}.md`) via `(mtime_ns, st_size)` checks into `WikiPage`,
        `WikiLink`, and SQLite FTS5 `document_index`.
        """
        if force:
            cls._wiki_file_signatures.clear()
            cls._guide_file_signatures.clear()
            cls._datasheet_file_signatures.clear()
            cls._book_file_signatures.clear()
        valid_cats = {c.slug for c in await cls.seed_system_categories(session, commit=False)}
        await cls._ensure_fts_table(session)
        wiki_dir = cls.get_wiki_dir()
        existing_pages = {
            p.slug: p
            for p in (await session.execute(select(WikiPage))).scalars().all()
        }

        disk_slugs: set[str] = set()
        seen_paths: set[str] = set()
        synced_pages = 0

        for md_file in sorted(wiki_dir.glob("*.md")):
            if md_file.name.startswith((".", "_")):
                continue
            try:
                path_key = str(md_file.resolve())
                seen_paths.add(path_key)
                stat = md_file.stat()
                mtime_ns = int(stat.st_mtime_ns)
                file_size = int(stat.st_size)
                sig = (mtime_ns, file_size)

                stem_slug = slugify_wiki_id(md_file.stem, fallback="")
                if stem_slug and not force:
                    prev = existing_pages.get(stem_slug)
                    cached_sig = cls._wiki_file_signatures.get(path_key)
                    if prev is not None and prev.file_mtime_ns == mtime_ns and mtime_ns > 0:
                        if prev.is_stale:
                            prev.is_stale = False
                        if cached_sig is None:
                            cls._wiki_file_signatures[path_key] = sig
                            disk_slugs.add(stem_slug)
                            continue
                        if cached_sig == sig:
                            disk_slugs.add(stem_slug)
                            continue

                mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                raw_text = md_file.read_text(encoding="utf-8")
                parsed = cls.parse_markdown_document(
                    raw_text,
                    fallback_slug=md_file.stem,
                    fallback_mtime=mtime_dt,
                    valid_categories=valid_cats,
                )
                file_slug = stem_slug or slugify_wiki_id(md_file.stem, fallback=parsed.slug)
                parsed.slug = file_slug
                disk_slugs.add(file_slug)

                await cls._upsert_parsed_page_in_db(
                    session,
                    parsed,
                    file_mtime_ns=mtime_ns,
                )
                cls._wiki_file_signatures[path_key] = sig
                synced_pages += 1
            except Exception as exc:
                logger.warning("Failed to sync wiki file %s: %s", md_file, exc)

        # Clean stale path signatures for removed files in this wiki_dir
        wiki_root_prefix = str(wiki_dir.resolve())
        for cached_key in list(cls._wiki_file_signatures.keys()):
            if cached_key.startswith(wiki_root_prefix) and cached_key not in seen_paths:
                cls._wiki_file_signatures.pop(cached_key, None)

        # Mark DB rows whose `.md` file is missing from disk as stale
        stale_marked = 0
        for stale_slug in set(existing_pages.keys()) - disk_slugs:
            stale_page = existing_pages[stale_slug]
            if not stale_page.is_stale:
                stale_page.is_stale = True
                stale_marked += 1

        guides_present, guides_synced = await cls._sync_static_guides_incremental(
            session,
            force=force,
        )
        datasheets_present, datasheets_synced = await cls._sync_datasheets_incremental(
            session,
            force=force,
        )
        books_present, books_synced = await cls._sync_literature_books_incremental(
            session,
            force=force,
        )
        await session.commit()
        return {
            "synced_pages": synced_pages,
            "total_pages": len(disk_slugs),
            "removed_pages": 0,
            "stale_pages": stale_marked,
            "guides_indexed": guides_present,
            "synced_guides": guides_synced,
            "datasheets_indexed": datasheets_present,
            "synced_datasheets": datasheets_synced,
            "books_indexed": books_present,
            "synced_books": books_synced,
        }

    @classmethod
    def read_page_document(cls, slug: str) -> ParsedWikiDocument | None:
        try:
            md_path = cls.resolve_page_path(slug)
        except ValueError:
            return None
        if not md_path.exists():
            return None
        stat = md_path.stat()
        mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        doc = cls.parse_markdown_document(
            md_path.read_text(encoding="utf-8"),
            fallback_slug=md_path.stem,
            fallback_mtime=mtime_dt,
        )
        doc.slug = slugify_wiki_id(md_path.stem, fallback=doc.slug)
        return doc

    @classmethod
    def read_static_guide(cls, guide_slug: str) -> ParsedWikiDocument | None:
        if guide_slug not in STATIC_GUIDE_SLUGS:
            return None
        guide_path = cls.get_docs_dir() / f"{guide_slug}.md"
        if not guide_path.exists():
            return None
        doc = cls.parse_markdown_document(
            guide_path.read_text(encoding="utf-8"),
            fallback_slug=guide_slug,
        )
        doc.slug = guide_slug
        return doc

    @classmethod
    async def save_page(
        cls,
        session: AsyncSession,
        *,
        title: str,
        body: str,
        slug: str | None = None,
        original_slug: str | None = None,
        page_type: str = WikiPageType.GENERAL.value,
        visibility: str | None = None,
        owner: str | int | None = None,
        owner_user_id: int | None = None,
        collaborators: Any = None,
        tags: list[str] | str | None = None,
        linked_item_ids: list[int] | str | None = None,
        linked_project_ids: list[int] | str | None = None,
        linked_location_ids: list[int] | str | None = None,
        sources: list[str] | str | None = None,
    ) -> WikiPage:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Title must not be empty.")

        valid_cats = {c.slug for c in await cls.list_categories(session)}
        resolved_slug = slugify_wiki_id(slug or clean_title, fallback="note")
        orig_clean = slugify_wiki_id(original_slug, fallback="") if original_slug else ""
        md_path = cls.resolve_page_path(resolved_slug)

        lookup_slug = orig_clean or resolved_slug
        existing_page = await session.get(WikiPage, lookup_slug)
        existing_doc = cls.read_page_document(lookup_slug)

        # Resolve effective owner (explicit -> existing DB/frontmatter -> None)
        resolved_owner_user: User | None = None
        explicit_owner_tok = owner_user_id if owner_user_id is not None else owner
        if explicit_owner_tok is not None:
            resolved_owner_user = await cls._resolve_user_ref(session, explicit_owner_tok)
        elif existing_page is not None and existing_page.owner_user_id is not None:
            resolved_owner_user = await session.get(User, existing_page.owner_user_id)
        elif existing_doc is not None and existing_doc.owner:
            resolved_owner_user = await cls._resolve_user_ref(session, existing_doc.owner)

        effective_owner_name = (
            resolved_owner_user.username
            if (resolved_owner_user is not None and resolved_owner_user.username != "guest")
            else (_normalize_owner_token(explicit_owner_tok) if explicit_owner_tok is not None and not str(explicit_owner_tok).strip().isdigit() else (existing_doc.owner if existing_doc and existing_page is None else None))
        )

        # Resolve effective visibility (explicit -> existing DB/frontmatter -> "public")
        if visibility is not None and str(visibility).strip():
            effective_vis = normalize_wiki_visibility(visibility, strict=True)
        elif existing_page is not None:
            effective_vis = normalize_wiki_visibility(existing_page.visibility)
        elif existing_doc is not None:
            effective_vis = normalize_wiki_visibility(existing_doc.visibility)
        else:
            effective_vis = "public"

        # Resolve effective collaborators (canonicalize user IDs -> usernames for portable YAML)
        canonical_collabs: list[ParsedWikiCollaboratorRef] = []
        if collaborators is not None:
            raw_refs = _normalize_collaborator_refs(collaborators)
            seen_names: set[str] = set()
            for cref in raw_refs:
                u_obj = await cls._resolve_user_ref(session, cref.user)
                uname = u_obj.username if u_obj is not None else cref.user
                if not uname or uname.lower() == "guest":
                    continue
                if effective_owner_name and uname.lower() == effective_owner_name.lower():
                    continue
                low_u = uname.lower()
                if low_u in seen_names:
                    continue
                seen_names.add(low_u)
                canonical_collabs.append(
                    ParsedWikiCollaboratorRef(
                        user=uname,
                        access_level=normalize_wiki_access_level(cref.access_level),
                    )
                )
        elif existing_page is not None:
            existing_cviews = await cls.list_collaborators(session, existing_page.slug)
            canonical_collabs = [
                ParsedWikiCollaboratorRef(
                    user=cv.user.username,
                    access_level=cv.collaborator.normalized_access_level,
                )
                for cv in existing_cviews
                if cv.user.username != "guest"
                and (not effective_owner_name or cv.user.username.lower() != effective_owner_name.lower())
            ]
        elif existing_doc is not None:
            canonical_collabs = list(existing_doc.collaborators)

        # Build merged document (frontmatter metadata + inline wikilinks from body)
        draft_doc = ParsedWikiDocument(
            slug=resolved_slug,
            title=clean_title[:240],
            page_type=normalize_page_type(page_type, valid_categories=valid_cats),
            visibility=effective_vis,
            owner=effective_owner_name,
            collaborators=canonical_collabs,
            tags=_normalize_str_list(tags),
            linked_item_ids=_normalize_int_list(linked_item_ids),
            linked_project_ids=_normalize_int_list(linked_project_ids),
            linked_location_ids=_normalize_int_list(linked_location_ids),
            sources=_normalize_str_list(sources),
            updated_at=utcnow(),
            body=(body or "").replace("\r\n", "\n").strip("\n"),
        )
        serialized = cls.serialize_markdown_document(draft_doc, valid_categories=valid_cats)
        final_doc = cls.parse_markdown_document(
            serialized,
            fallback_slug=resolved_slug,
            valid_categories=valid_cats,
        )
        final_doc.slug = resolved_slug
        serialized = cls.serialize_markdown_document(final_doc, valid_categories=valid_cats)

        # Handle slug rename cleanly on disk & in SQLite
        if orig_clean and orig_clean != resolved_slug:
            old_path = cls.resolve_page_path(orig_clean)
            cls._wiki_file_signatures.pop(str(old_path.resolve()), None)
            if old_path.exists():
                old_path.unlink()
            await session.execute(
                delete(WikiCollaborator).where(WikiCollaborator.wiki_page_id == orig_clean)
            )
            await session.execute(delete(WikiLink).where(WikiLink.source_slug == orig_clean))
            await session.execute(delete(WikiPage).where(WikiPage.slug == orig_clean))
            await session.execute(
                text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                {"doc_id": f"wiki:{orig_clean}"},
            )

        tmp_path = md_path.with_suffix(".md.tmp")
        tmp_path.write_text(serialized, encoding="utf-8")
        tmp_path.replace(md_path)
        st = md_path.stat()
        mtime_ns = int(st.st_mtime_ns)
        cls._wiki_file_signatures[str(md_path.resolve())] = (mtime_ns, int(st.st_size))

        page = await cls._upsert_parsed_page_in_db(
            session,
            final_doc,
            file_mtime_ns=mtime_ns,
        )
        await session.commit()
        await session.refresh(page)
        return page

    @classmethod
    async def delete_page(cls, session: AsyncSession, slug: str) -> bool:
        safe_slug = slugify_wiki_id(slug, fallback="")
        if not safe_slug:
            return False
        md_path = cls.resolve_page_path(safe_slug)
        cls._wiki_file_signatures.pop(str(md_path.resolve()), None)
        existed = md_path.exists()
        if existed:
            md_path.unlink()

        page = await session.get(WikiPage, safe_slug)
        await session.execute(
            delete(WikiCollaborator).where(WikiCollaborator.wiki_page_id == safe_slug)
        )
        await session.execute(delete(WikiLink).where(WikiLink.source_slug == safe_slug))
        if page is not None:
            existed = True
            await session.delete(page)
        await cls._ensure_fts_table(session)
        await session.execute(
            text("DELETE FROM document_index WHERE doc_id = :doc_id"),
            {"doc_id": f"wiki:{safe_slug}"},
        )
        await session.commit()
        return existed

    @classmethod
    async def cleanup_stale_pages(cls, session: AsyncSession) -> int:
        """Remove all stale WikiPage, WikiCollaborator, WikiLink, and DocumentIndex rows."""
        stale_slugs = list(
            (
                await session.execute(
                    select(WikiPage.slug).where(WikiPage.is_stale.is_(True))
                )
            )
            .scalars()
            .all()
        )
        if not stale_slugs:
            return 0
        await cls._ensure_fts_table(session)
        for stale_slug in stale_slugs:
            md_path = cls.resolve_page_path(stale_slug)
            cls._wiki_file_signatures.pop(str(md_path.resolve()), None)
            await session.execute(
                delete(WikiCollaborator).where(WikiCollaborator.wiki_page_id == stale_slug)
            )
            await session.execute(
                delete(WikiLink).where(WikiLink.source_slug == stale_slug)
            )
            await session.execute(
                delete(WikiPage).where(WikiPage.slug == stale_slug)
            )
            await session.execute(
                text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                {"doc_id": f"wiki:{stale_slug}"},
            )
        await session.commit()
        return len(stale_slugs)

    @classmethod
    async def import_markdown_file(
        cls,
        session: AsyncSession,
        *,
        filename: str,
        content_text: str,
        overwrite: bool = True,
        fallback_owner_user_id: int | None = None,
    ) -> WikiPage:
        """Import an uploaded `.md` / `.markdown` file, parsing OKF YAML frontmatter if present."""
        clean_name = Path(filename or "imported-note.md").name
        ext = Path(clean_name).suffix.lower()
        if ext and ext not in (".md", ".markdown", ".txt"):
            raise ValueError("Unsupported file extension. Please upload a .md or .markdown file.")

        stem = Path(clean_name).stem or "imported-note"
        valid_cats = {c.slug for c in await cls.list_categories(session)}
        parsed = cls.parse_markdown_document(
            content_text,
            fallback_slug=stem,
            valid_categories=valid_cats,
        )
        target_slug = parsed.slug

        if not overwrite:
            base_slug = target_slug
            suffix = 2
            while cls.resolve_page_path(target_slug).exists():
                target_slug = f"{base_slug}-{suffix}"
                suffix += 1

        eff_owner: str | int | None = parsed.owner
        if eff_owner is None and fallback_owner_user_id is not None and fallback_owner_user_id > 0:
            eff_owner = fallback_owner_user_id

        return await cls.save_page(
            session,
            slug=target_slug,
            title=parsed.title,
            body=parsed.body,
            page_type=parsed.page_type,
            visibility=parsed.visibility,
            owner=eff_owner,
            collaborators=parsed.collaborators,
            tags=parsed.tags,
            linked_item_ids=parsed.linked_item_ids,
            linked_project_ids=parsed.linked_project_ids,
            linked_location_ids=parsed.linked_location_ids,
            sources=parsed.sources,
        )

    @classmethod
    def export_markdown_file(cls, slug: str) -> tuple[str, str] | None:
        """Return `(download_filename, canonical_okf_markdown)` for 1-click `.md` export."""
        doc = cls.read_page_document(slug)
        if doc is None:
            return None
        return (f"{doc.slug}.md", cls.serialize_markdown_document(doc))

    @classmethod
    async def propose_wiki_page(
        cls,
        session: AsyncSession,
        *,
        title: str,
        body: str,
        page_type: str = WikiPageType.GENERAL.value,
        tags: list[str] | None = None,
        linked_item_ids: list[int] | None = None,
        linked_project_ids: list[int] | None = None,
        linked_location_ids: list[int] | None = None,
        sources: list[str] | None = None,
        commit_immediately: bool = False,
    ) -> ParsedWikiDocument | WikiPage:
        """Prepare or persist a structured wiki draft (used by Beaker Assistant & quick templates)."""
        slug = slugify_wiki_id(title, fallback="draft-note")
        if commit_immediately:
            return await cls.save_page(
                session,
                slug=slug,
                title=title,
                body=body,
                page_type=page_type,
                tags=tags,
                linked_item_ids=linked_item_ids,
                linked_project_ids=linked_project_ids,
                linked_location_ids=linked_location_ids,
                sources=sources,
            )
        return ParsedWikiDocument(
            slug=slug,
            title=title,
            page_type=normalize_page_type(page_type),
            tags=_normalize_str_list(tags),
            linked_item_ids=_normalize_int_list(linked_item_ids),
            linked_project_ids=_normalize_int_list(linked_project_ids),
            linked_location_ids=_normalize_int_list(linked_location_ids),
            sources=_normalize_str_list(sources),
            updated_at=utcnow(),
            body=body,
        )

    @staticmethod
    def extract_search_tokens(raw_query: str) -> list[str]:
        tokens = re.findall(r"[\w]+", (raw_query or "").strip(), flags=re.UNICODE)
        return [tok.replace('"', "") for tok in tokens if tok.replace('"', "")][:12]

    @classmethod
    def build_fts5_match_query(cls, raw_query: str, *, operator: str = "AND") -> str:
        """Convert arbitrary user search input into a syntax-error-proof SQLite FTS5 prefix query."""
        clean_tokens = cls.extract_search_tokens(raw_query)
        if not clean_tokens:
            return ""
        joiner = " OR " if operator.upper() == "OR" else " AND "
        return joiner.join(f'"{tok}"*' for tok in clean_tokens)

    @classmethod
    def highlight_query_terms(cls, raw_text: str, query: str) -> Markup:
        """Safely HTML-escape `raw_text` and wrap prefix matches of `query` tokens in `<mark>`."""
        text_val = str(raw_text or "")
        tokens = sorted(set(cls.extract_search_tokens(query)), key=len, reverse=True)
        if not tokens or not text_val:
            return Markup(escape(text_val))
        pattern = re.compile(
            "(" + "|".join(re.escape(tok) + r"[\w]*" for tok in tokens) + ")",
            flags=re.IGNORECASE | re.UNICODE,
        )
        parts: list[str] = []
        last = 0
        for m in pattern.finditer(text_val):
            parts.append(escape(text_val[last : m.start()]))
            parts.append(f"<mark>{escape(m.group(0))}</mark>")
            last = m.end()
        parts.append(escape(text_val[last:]))
        return Markup("".join(parts))

    @classmethod
    def _extract_context_for_query(
        cls,
        body_text: str,
        query: str,
        *,
        max_snippets: int = 2,
    ) -> tuple[str | None, str | None, list[Markup]]:
        """
        Scan Markdown lines (analogous to Obsidian Search) to find the nearest section heading
        and 1-2 clean contextual text snippets with `<mark>` highlighting.
        """
        tokens = cls.extract_search_tokens(query)
        if not body_text or not tokens:
            return None, None, []

        tok_re = re.compile(
            "(" + "|".join(re.escape(t) + r"[\w]*" for t in sorted(set(tokens), key=len, reverse=True)) + ")",
            flags=re.IGNORECASE | re.UNICODE,
        )
        lines = body_text.replace("\r\n", "\n").split("\n")
        curr_heading: str | None = None
        curr_anchor: str | None = None
        matched_heading: str | None = None
        matched_anchor: str | None = None
        snippets: list[Markup] = []
        in_fence = False

        for idx, raw_ln in enumerate(lines):
            s = raw_ln.strip()
            if s.startswith("```"):
                in_fence = not in_fence
                continue
            if not s:
                continue
            if not in_fence:
                hm = re.match(r"^(#{1,4})\s+(.+?)\s*$", s)
                if hm:
                    h_txt = hm.group(2).strip()
                    curr_heading = h_txt
                    curr_anchor = slugify_wiki_id(h_txt, fallback=f"sec-{idx}")
                    if tok_re.search(h_txt) and matched_heading is None:
                        matched_heading = curr_heading
                        matched_anchor = curr_anchor
                    continue

            clean_ln = re.sub(r"\[\[(?:[^|\]]+\|)?([^\]]+)\]\]", r"\1", s)
            clean_ln = re.sub(r"^>\s*(?:\[![A-Za-z_-]+\][+-]?\s*)?", "", clean_ln)
            clean_ln = re.sub(r"^[-*+]\s+(?:\[[ xX]\]\s+)?", "", clean_ln)
            clean_ln = re.sub(r"^\d+\.\s+", "", clean_ln)
            clean_ln = clean_ln.replace("**", "").replace("__", "").strip()
            if not clean_ln or _is_table_divider(clean_ln):
                continue

            m = tok_re.search(clean_ln)
            if not m:
                continue

            if matched_heading is None and curr_heading is not None:
                matched_heading = curr_heading
                matched_anchor = curr_anchor

            if len(clean_ln) > 136:
                start = max(0, m.start() - 48)
                end = min(len(clean_ln), m.end() + 72)
                excerpt = ("… " if start > 0 else "") + clean_ln[start:end].strip() + (" …" if end < len(clean_ln) else "")
            else:
                excerpt = clean_ln

            snippets.append(cls.highlight_query_terms(excerpt, query))
            if len(snippets) >= max_snippets:
                break

        return matched_heading, matched_anchor, snippets

    @classmethod
    def extract_guide_sections(cls, guide_slug: str) -> list[GuideSectionSummary]:
        """Parse `##` sections of a static user guide for quick jumps and 0-hit fallbacks."""
        doc = cls.read_static_guide(guide_slug)
        if doc is None:
            return []
        lines = (doc.body or "").replace("\r\n", "\n").split("\n")
        sections: list[GuideSectionSummary] = []
        curr_title: str | None = None
        curr_anchor: str = ""
        curr_excerpt_lines: list[str] = []

        def _flush() -> None:
            if not curr_title:
                return
            excerpt = " ".join(curr_excerpt_lines).strip()
            if len(excerpt) > 130:
                excerpt = excerpt[:127].rstrip() + "…"
            sections.append(
                GuideSectionSummary(
                    guide_slug=guide_slug,
                    guide_title=doc.title,
                    title=curr_title,
                    anchor=curr_anchor,
                    excerpt=excerpt,
                )
            )

        for idx, ln in enumerate(lines):
            s = ln.strip()
            hm = re.match(r"^##\s+(.+?)\s*$", s)
            if hm:
                _flush()
                curr_title = hm.group(1).strip()
                curr_anchor = slugify_wiki_id(curr_title, fallback=f"sec-{idx}")
                curr_excerpt_lines = []
                continue
            if curr_title and s and not s.startswith(("#", "```")):
                clean_s = re.sub(r"^[-*+]\s+|^\d+\.\s+", "", s)
                clean_s = clean_s.replace("**", "").replace("`", "")
                if len(" ".join(curr_excerpt_lines)) < 140:
                    curr_excerpt_lines.append(clean_s)

        _flush()
        return sections

    @classmethod
    async def list_pages(
        cls,
        session: AsyncSession,
        *,
        page_type: str | None = None,
        tag: str | None = None,
        current_user: CurrentUserContext | User | None = None,
    ) -> list[WikiPage]:
        valid_cats = {c.slug for c in await cls.list_categories(session)}
        stmt = select(WikiPage).order_by(WikiPage.updated_at.desc(), WikiPage.title.asc())
        if page_type and page_type in valid_cats:
            stmt = stmt.where(WikiPage.page_type == page_type)
        pages = list((await session.execute(stmt)).scalars().all())
        if current_user is not None:
            pages = await WikiAccessService.filter_readable_pages(session, pages, current_user)
        if tag and tag.strip():
            needle = tag.strip().lower()
            pages = [p for p in pages if any(str(t).lower() == needle for t in (p.tags or []))]
        return pages

    @classmethod
    async def list_all_tags(
        cls,
        session: AsyncSession,
        *,
        current_user: CurrentUserContext | User | None = None,
    ) -> list[tuple[str, int]]:
        pages = list((await session.execute(select(WikiPage))).scalars().all())
        if current_user is not None:
            pages = await WikiAccessService.filter_readable_pages(session, pages, current_user)
        counts: dict[str, int] = {}
        display: dict[str, str] = {}
        for p in pages:
            for t_val in p.tags or []:
                s = str(t_val).strip()
                if not s:
                    continue
                low = s.lower()
                counts[low] = counts.get(low, 0) + 1
                display.setdefault(low, s)
        return [
            (display[k], counts[k])
            for k in sorted(counts.keys(), key=lambda x: (-counts[x], x))
        ]

    @staticmethod
    def normalize_knowledge_source_type(raw: str | None) -> str | None:
        clean = (raw or "").strip().lower()
        if not clean or clean in ("all", "*"):
            return None
        if clean in ("guide", "guides", "user_guide", "help"):
            return "user_guide"
        if clean in ("datasheet", "datasheets", "pdf"):
            return "datasheet"
        if clean in ("book", "books", "ebook", "ebooks", "literature"):
            return "book"
        if clean in ("wiki", "note", "notes"):
            return "wiki"
        return None

    @classmethod
    async def search_knowledge(
        cls,
        session: AsyncSession,
        query: str,
        *,
        source_type: str | None = None,
        page_type: str | None = None,
        tag: str | None = None,
        limit: int = 30,
        current_user: CurrentUserContext | User | None = None,
    ) -> list[WikiSearchHit]:
        """Unified full-text search across LMWiki notes, user guides, cached datasheets, and e-books via SQLite FTS5."""
        await cls._ensure_fts_table(session)
        fts_expr = cls.build_fts5_match_query(query)
        if not fts_expr:
            return []

        norm_source = cls.normalize_knowledge_source_type(source_type)
        target_limit = max(1, min(limit, 100))
        fetch_limit = min(300, max(target_limit * 4, 80)) if current_user is not None else target_limit
        params: dict[str, Any] = {"fts_query": fts_expr, "lim": fetch_limit}
        where_clauses = ["document_index MATCH :fts_query"]
        if norm_source in ("wiki", "user_guide", "datasheet", "book"):
            where_clauses.append("source_type = :source_type")
            params["source_type"] = norm_source

        sql = f"""
            SELECT
                doc_id,
                source_type,
                slug,
                title,
                snippet(document_index, 4, '[[MARK_OPEN]]', '[[MARK_CLOSE]]', ' … ', 24) AS snip,
                tags,
                bm25(document_index, 0.0, 0.0, 0.0, 5.0, 1.0, 2.5) AS score,
                body
            FROM document_index
            WHERE {' AND '.join(where_clauses)}
            ORDER BY score ASC
            LIMIT :lim
        """
        rows = (await session.execute(text(sql), params)).all()
        wiki_slugs = [str(r[2]) for r in rows if r[1] == "wiki"]
        pages_by_slug: dict[str, WikiPage] = {}
        readable_wiki_slugs: set[str] | None = None
        can_read_static_guides = True
        can_read_datasheets = True
        can_read_books = True

        if wiki_slugs:
            page_rows = list(
                (
                    await session.execute(select(WikiPage).where(WikiPage.slug.in_(wiki_slugs)))
                )
                .scalars()
                .all()
            )
            pages_by_slug = {p.slug: p for p in page_rows}
            if current_user is not None:
                readable_pages = await WikiAccessService.filter_readable_pages(
                    session, page_rows, current_user
                )
                readable_wiki_slugs = {p.slug for p in readable_pages}

        if current_user is not None:
            if readable_wiki_slugs is None:
                readable_wiki_slugs = set()
            can_read_static_guides = await WikiAccessService.can_read_guides(session, current_user)
            user_ctx = await WikiAccessService._coerce_user_context(session, current_user)
            if user_ctx is not None:
                can_read_datasheets = user_ctx.has_permission("item:read")
                can_read_books = user_ctx.has_permission(
                    "item:read"
                ) and user_ctx.can_access_plugin("literature")
            else:
                can_read_datasheets = False
                can_read_books = False

        valid_cats = {c.slug for c in await cls.list_categories(session)}
        tag_needle = tag.strip().lower() if (tag and tag.strip()) else ""
        hits: list[WikiSearchHit] = []
        for doc_id, s_type, slug, title, raw_snip, raw_tags, score, raw_body in rows:
            if s_type == "wiki":
                page_obj = pages_by_slug.get(slug)
                if page_obj is None:
                    continue
                if readable_wiki_slugs is not None and slug not in readable_wiki_slugs:
                    continue
                eff_type = page_obj.page_type
            elif s_type == "datasheet":
                page_obj = None
                if not can_read_datasheets:
                    continue
                eff_type = "datasheet"
            elif s_type == "book":
                page_obj = None
                if not can_read_books:
                    continue
                eff_type = "book"
            else:
                page_obj = None
                if not can_read_static_guides:
                    continue
                eff_type = "guide"

            if page_type and page_type in valid_cats:
                if s_type != "wiki" or eff_type != page_type:
                    continue
            eff_tags = (
                list(page_obj.tags or [])
                if page_obj is not None
                else [t for t in str(raw_tags or "").split() if t]
            )
            if tag_needle and not any(t.lower() == tag_needle for t in eff_tags):
                continue

            sec_title, sec_anchor, ctx_snippets = cls._extract_context_for_query(
                str(raw_body or ""),
                query,
                max_snippets=2,
            )
            escaped_snip = escape(str(raw_snip or ""))
            safe_snip = Markup(
                escaped_snip.replace("[[MARK_OPEN]]", "<mark>").replace("[[MARK_CLOSE]]", "</mark>")
            )
            if ctx_snippets and "<mark>" not in str(safe_snip):
                safe_snip = ctx_snippets[0]
            elif not ctx_snippets and str(safe_snip).strip():
                ctx_snippets = [safe_snip]

            hits.append(
                WikiSearchHit(
                    doc_id=str(doc_id),
                    source_type=str(s_type),
                    slug=str(slug),
                    title=str(title),
                    snippet_html=safe_snip,
                    tags=eff_tags,
                    page_type=eff_type,
                    updated_at=page_obj.updated_at if page_obj is not None else None,
                    rank=float(score or 0.0),
                    title_html=cls.highlight_query_terms(str(title), query),
                    section_title=sec_title,
                    section_anchor=sec_anchor,
                    context_snippets=ctx_snippets,
                    visibility=(
                        normalize_wiki_visibility(page_obj.visibility)
                        if page_obj is not None
                        else "public"
                    ),
                )
            )
            if len(hits) >= target_limit:
                break
        return hits

    @classmethod
    async def search_wiki(
        cls,
        session: AsyncSession,
        query: str,
        user: CurrentUserContext | User | None = None,
        *,
        source_type: str | None = None,
        page_type: str | None = None,
        tag: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """RBAC-filtered Beaker Assistant tool for searching LMWiki notes & user guides via FTS5."""
        await cls.sync_all(session)
        hits = await cls.search_knowledge(
            session,
            query,
            source_type=source_type,
            page_type=page_type,
            tag=tag,
            limit=limit,
            current_user=user,
        )
        return [
            {
                "doc_id": h.doc_id,
                "source_type": h.source_type,
                "slug": h.slug,
                "title": h.title,
                "page_type": h.page_type,
                "visibility": h.visibility,
                "tags": list(h.tags),
                "snippet": re.sub(r"</?mark>", "", str(h.snippet_html)),
            }
            for h in hits
        ]

    @classmethod
    async def get_wiki_page(
        cls,
        session: AsyncSession,
        slug: str,
        user: CurrentUserContext | User | None = None,
    ) -> dict[str, Any] | None:
        """RBAC-filtered Beaker Assistant tool returning a single LMWiki note if `can_read(page, user)`."""
        await cls.sync_all(session)
        safe_slug = slugify_wiki_id(slug, fallback="")
        if not safe_slug:
            return None
        page = await session.get(WikiPage, safe_slug)
        if page is None:
            return None
        if not await WikiAccessService.can_read(session, page, user):
            return None
        doc = cls.read_page_document(safe_slug)
        if doc is None:
            return None
        return {
            "slug": page.slug,
            "title": page.title,
            "page_type": page.page_type,
            "visibility": normalize_wiki_visibility(page.visibility),
            "owner": doc.owner,
            "owner_user_id": page.owner_user_id,
            "tags": list(page.tags or []),
            "linked_item_ids": list(page.linked_item_ids or []),
            "linked_project_ids": list(page.linked_project_ids or []),
            "linked_location_ids": list(page.linked_location_ids or []),
            "sources": list(page.sources or []),
            "body": doc.body,
            "updated_at": page.updated_at.isoformat() if page.updated_at else None,
        }

    @classmethod
    async def get_guide_fallback_suggestions(
        cls,
        session: AsyncSession,
        *,
        query: str = "",
        locale: str = "en",
        limit: int = 3,
    ) -> list[GuideSectionSummary]:
        """
        Return direct User Guide hits / sections when a wiki search or filter yields 0 matches.
        """
        preferred_slug = "user_guide_de" if locale == "de" else "user_guide_en"
        clean_q = (query or "").strip()

        if clean_q:
            await cls._ensure_fts_table(session)
            for op in ("AND", "OR"):
                fts_expr = cls.build_fts5_match_query(clean_q, operator=op)
                if not fts_expr:
                    break
                rows = (
                    await session.execute(
                        text(
                            """
                            SELECT slug, title, body
                            FROM document_index
                            WHERE source_type = 'user_guide' AND document_index MATCH :fts_query
                            ORDER BY CASE WHEN slug = :pref THEN 0 ELSE 1 END, bm25(document_index) ASC
                            LIMIT :lim
                            """
                        ),
                        {"fts_query": fts_expr, "pref": preferred_slug, "lim": limit},
                    )
                ).all()
                if rows:
                    matched_suggestions: list[GuideSectionSummary] = []
                    for g_slug, g_title, g_body in rows:
                        sec_title, sec_anchor, ctx_snips = cls._extract_context_for_query(
                            str(g_body or ""),
                            clean_q,
                            max_snippets=2,
                        )
                        snip = ctx_snips[0] if ctx_snips else cls.highlight_query_terms(str(g_title), clean_q)
                        matched_suggestions.append(
                            GuideSectionSummary(
                                guide_slug=str(g_slug),
                                guide_title=str(g_title),
                                title=sec_title or str(g_title),
                                anchor=sec_anchor or "",
                                excerpt="",
                                snippet_html=snip,
                            )
                        )
                        if len(matched_suggestions) >= limit:
                            break
                    if matched_suggestions:
                        return matched_suggestions

        sections = cls.extract_guide_sections(preferred_slug)
        if not sections and preferred_slug != "user_guide_en":
            sections = cls.extract_guide_sections("user_guide_en")
        return sections[:limit]

    @classmethod
    async def toggle_checklist_item(
        cls,
        session: AsyncSession,
        *,
        slug: str,
        task_index: int,
        checked: bool,
    ) -> WikiPage | None:
        """Persist an interactive task-list checkbox toggle directly to `./data/wiki/<slug>.md`."""
        if task_index < 0:
            return None
        doc = cls.read_page_document(slug)
        if doc is None:
            return None

        lines = (doc.body or "").replace("\r\n", "\n").split("\n")
        in_fence = False
        curr_idx = 0
        updated = False

        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            m = re.match(r"^(\s*[-*+]\s+\[)([ xX])(\]\s+.*)$", line)
            if m:
                if curr_idx == task_index:
                    mark_char = "x" if checked else " "
                    lines[i] = f"{m.group(1)}{mark_char}{m.group(3)}"
                    updated = True
                    break
                curr_idx += 1

        if not updated:
            return await session.get(WikiPage, doc.slug)

        return await cls.save_page(
            session,
            slug=doc.slug,
            original_slug=doc.slug,
            title=doc.title,
            body="\n".join(lines),
            page_type=doc.page_type,
            tags=doc.tags,
            linked_item_ids=doc.linked_item_ids,
            linked_project_ids=doc.linked_project_ids,
            linked_location_ids=doc.linked_location_ids,
            sources=doc.sources,
        )

    @classmethod
    async def get_backlinks_for_page(
        cls,
        session: AsyncSession,
        target_slug: str,
        *,
        current_user: CurrentUserContext | User | None = None,
    ) -> list[WikiPage]:
        clean = slugify_wiki_id(target_slug, fallback="")
        if not clean:
            return []
        stmt = (
            select(WikiPage)
            .join(WikiLink, WikiLink.source_slug == WikiPage.slug)
            .where(
                WikiLink.target_type == WikiTargetType.WIKI.value,
                WikiLink.target_id == clean,
                WikiPage.slug != clean,
            )
            .order_by(WikiPage.updated_at.desc(), WikiPage.title.asc())
        )
        rows = (await session.execute(stmt)).scalars().all()
        deduped: list[WikiPage] = []
        seen: set[str] = set()
        for p in rows:
            if p.slug not in seen:
                seen.add(p.slug)
                deduped.append(p)
        if current_user is not None:
            deduped = await WikiAccessService.filter_readable_pages(session, deduped, current_user)
        return deduped

    @classmethod
    async def get_pages_for_entity(
        cls,
        session: AsyncSession,
        target_type: str,
        entity_id: int,
        *,
        current_user: CurrentUserContext | User | None = None,
    ) -> list[WikiPage]:
        if target_type not in (
            WikiTargetType.ITEM.value,
            WikiTargetType.PROJECT.value,
            WikiTargetType.LOCATION.value,
        ):
            return []
        stmt = (
            select(WikiPage)
            .join(WikiLink, WikiLink.source_slug == WikiPage.slug)
            .where(
                WikiLink.target_type == target_type,
                WikiLink.target_id == str(int(entity_id)),
            )
            .order_by(WikiPage.updated_at.desc(), WikiPage.title.asc())
        )
        rows = (await session.execute(stmt)).scalars().all()
        deduped: list[WikiPage] = []
        seen: set[str] = set()
        for p in rows:
            if p.slug not in seen:
                seen.add(p.slug)
                deduped.append(p)
        if current_user is not None:
            deduped = await WikiAccessService.filter_readable_pages(session, deduped, current_user)
        return deduped

    @classmethod
    async def render_markdown_with_entities(
        cls,
        session: AsyncSession,
        body: str,
        *,
        extra_item_ids: list[int] | None = None,
        extra_project_ids: list[int] | None = None,
        extra_location_ids: list[int] | None = None,
        locale: str = "en",
        t: Callable[..., str] | None = None,
        page_slug: str | None = None,
        interactive_tasks: bool = False,
        current_user: CurrentUserContext | User | None = None,
    ) -> tuple[Markup, RenderedEntityCards]:
        """
        Render Markdown body into safe HTML while resolving `[[slug]]`, `[[item:<id>]]`,
        `[[project:<id>]]`, and `[[loc:<id>]]` references against live SQLite entities.
        """
        inline_links = extract_wikilinks_from_body(body or "")
        item_ids = list(dict.fromkeys([*(extra_item_ids or [])]))
        project_ids = list(dict.fromkeys([*(extra_project_ids or [])]))
        location_ids = list(dict.fromkeys([*(extra_location_ids or [])]))
        wiki_slugs: list[str] = []

        for lnk in inline_links:
            if lnk.target_type == WikiTargetType.ITEM.value and lnk.target_id.isdigit():
                iid = int(lnk.target_id)
                if iid not in item_ids:
                    item_ids.append(iid)
            elif lnk.target_type == WikiTargetType.PROJECT.value and lnk.target_id.isdigit():
                pid = int(lnk.target_id)
                if pid not in project_ids:
                    project_ids.append(pid)
            elif lnk.target_type == WikiTargetType.LOCATION.value and lnk.target_id.isdigit():
                lid = int(lnk.target_id)
                if lid not in location_ids:
                    location_ids.append(lid)
            elif lnk.target_type == WikiTargetType.WIKI.value:
                if lnk.target_id not in wiki_slugs:
                    wiki_slugs.append(lnk.target_id)

        existing_wiki: dict[str, WikiPage] = {}
        unreadable_wiki_slugs: set[str] = set()
        if wiki_slugs:
            w_rows = list(
                (
                    await session.execute(select(WikiPage).where(WikiPage.slug.in_(wiki_slugs)))
                )
                .scalars()
                .all()
            )
            if current_user is not None:
                readable_rows = await WikiAccessService.filter_readable_pages(
                    session, w_rows, current_user
                )
                readable_set = {p.slug for p in readable_rows}
                existing_wiki = {p.slug: p for p in readable_rows}
                unreadable_wiki_slugs = {p.slug for p in w_rows if p.slug not in readable_set}
            else:
                existing_wiki = {p.slug: p for p in w_rows}

        item_summaries: dict[int, ItemSummaryView] = {}
        for iid in item_ids:
            summ = await InventoryService.get_item_summary(session, iid, locale=locale)
            if summ is not None:
                item_summaries[iid] = summ

        projects_by_id: dict[int, Project] = {}
        if project_ids:
            p_rows = (
                await session.execute(select(Project).where(Project.id.in_(project_ids)))
            ).scalars().all()
            projects_by_id = {p.id: p for p in p_rows if p.id is not None}

        locations_by_id: dict[int, StorageLocation] = {}
        loc_crumbs: dict[int, str] = {}
        hw_capable_locs: set[int] = set()
        if location_ids:
            loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
            hw_cfg = await LocationHardwareService.get_effective_config(session)
            l_rows = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.id.in_(location_ids))
                )
            ).scalars().all()
            for loc in l_rows:
                if loc.id is not None:
                    locations_by_id[loc.id] = loc
                    if LocationHardwareService.resolve_target(loc, hw_cfg) is not None:
                        hw_capable_locs.add(loc.id)

        def _render_wikilink_chip(raw_inner: str) -> str:
            parsed = parse_wikilink_token(raw_inner)
            if parsed is None:
                return escape(f"[[{raw_inner}]]")

            if parsed.target_type == WikiTargetType.ITEM.value:
                iid = int(parsed.target_id)
                summ = item_summaries.get(iid)
                if summ is not None:
                    lbl = escape(parsed.label or summ.item.name)
                    qty_txt = (
                        str(int(summ.total_quantity))
                        if float(summ.total_quantity).is_integer()
                        else f"{summ.total_quantity:.2f}".rstrip("0").rstrip(".")
                    )
                    stock_cls = "wiki-entity-chip-warn" if summ.is_low_stock else "wiki-entity-chip-ok"
                    return (
                        f'<a href="/items/{iid}" '
                        f'@click.prevent="openItemDrawer({iid})" '
                        f'class="wiki-entity-chip wiki-entity-item {stock_cls}" '
                        f'data-entity-type="item" data-entity-id="{iid}">'
                        f'<span class="wiki-chip-prefix mono">ITEM</span>'
                        f'<span>{lbl}</span>'
                        f'<span class="wiki-chip-meta mono">{escape(qty_txt)} {escape(summ.item.unit)}</span>'
                        f"</a>"
                    )
                missing_lbl = escape(parsed.label or f"item:{iid}")
                return (
                    f'<span class="wiki-entity-chip wiki-entity-missing mono" '
                    f'data-entity-type="item" data-entity-id="{iid}">[[{missing_lbl}]]</span>'
                )

            if parsed.target_type == WikiTargetType.PROJECT.value:
                pid = int(parsed.target_id)
                proj = projects_by_id.get(pid)
                if proj is not None:
                    lbl = escape(parsed.label or proj.name)
                    return (
                        f'<a href="/projects/{pid}" class="wiki-entity-chip wiki-entity-project" '
                        f'data-entity-type="project" data-entity-id="{pid}">'
                        f'<span class="wiki-chip-prefix mono">PROJ</span>'
                        f"<span>{lbl}</span>"
                        f'<span class="wiki-chip-meta mono">{escape(proj.status.value)}</span>'
                        f"</a>"
                    )
                missing_lbl = escape(parsed.label or f"project:{pid}")
                return (
                    f'<span class="wiki-entity-chip wiki-entity-missing mono" '
                    f'data-entity-type="project" data-entity-id="{pid}">[[{missing_lbl}]]</span>'
                )

            if parsed.target_type == WikiTargetType.LOCATION.value:
                lid = int(parsed.target_id)
                loc = locations_by_id.get(lid)
                if loc is not None:
                    crumb = loc_crumbs.get(lid) or loc.name
                    lbl = escape(parsed.label or crumb)
                    code_txt = escape(loc.code or f"#{lid}")
                    return (
                        f'<a href="/locations/{lid}" class="wiki-entity-chip wiki-entity-location" '
                        f'data-entity-type="location" data-entity-id="{lid}">'
                        f'<span class="wiki-chip-prefix mono">BIN</span>'
                        f"<span>{lbl}</span>"
                        f'<span class="wiki-chip-meta mono">{code_txt}</span>'
                        f"</a>"
                    )
                missing_lbl = escape(parsed.label or f"loc:{lid}")
                return (
                    f'<span class="wiki-entity-chip wiki-entity-missing mono" '
                    f'data-entity-type="location" data-entity-id="{lid}">[[{missing_lbl}]]</span>'
                )

            # Standard [[slug]] wiki page link
            w_page = existing_wiki.get(parsed.target_id)
            if w_page is not None:
                lbl = escape(parsed.label or w_page.title)
                return (
                    f'<a href="/wiki/{escape(w_page.slug)}" class="wiki-link-pill" '
                    f'data-wiki-slug="{escape(w_page.slug)}">{lbl}</a>'
                )
            if parsed.target_id in unreadable_wiki_slugs:
                lbl = escape(parsed.label or parsed.target_id)
                return (
                    f'<span class="wiki-link-pill wiki-link-restricted mono" '
                    f'data-wiki-slug="{escape(parsed.target_id)}">{lbl}</span>'
                )
            if parsed.target_id in STATIC_GUIDE_SLUGS:
                lbl = escape(parsed.label or parsed.target_id)
                return f'<a href="/wiki/guide/{escape(parsed.target_id)}" class="wiki-link-pill">{lbl}</a>'

            lbl_raw = parsed.label or parsed.target_id.replace("-", " ").title()
            lbl = escape(lbl_raw)
            new_qs = f"slug={quote(parsed.target_id, safe='')}&title={quote(lbl_raw, safe='')}"
            safe_origin_slug = validate_internal_wiki_slug(page_slug)
            if safe_origin_slug:
                new_qs += f"&return_to={quote(safe_origin_slug, safe='')}"
            return (
                f'<a href="/wiki/new?{escape(new_qs)}" '
                f'class="wiki-link-pill wiki-link-missing" '
                f'data-wiki-slug="{escape(parsed.target_id)}" '
                f'data-missing-slug="{escape(parsed.target_id)}" '
                f'data-missing-label="{lbl}">{lbl} +</a>'
            )

        copy_label = t("wiki.copy_code_btn") if t is not None else "Copy"
        copied_label = t("wiki.copied_code_btn") if t is not None else "Copied"
        html_out = _render_markdown_blocks(
            body or "",
            _render_wikilink_chip,
            page_slug=page_slug,
            interactive_tasks=interactive_tasks,
            copy_label=copy_label,
            copied_label=copied_label,
        )
        entity_cards = RenderedEntityCards(
            items=[item_summaries[iid] for iid in item_ids if iid in item_summaries],
            projects=[projects_by_id[pid] for pid in project_ids if pid in projects_by_id],
            locations=[
                (
                    locations_by_id[lid],
                    loc_crumbs.get(lid) or locations_by_id[lid].name,
                    lid in hw_capable_locs,
                )
                for lid in location_ids
                if lid in locations_by_id
            ],
        )
        return Markup(html_out), entity_cards


def _is_safe_href(raw_url: str) -> bool:
    url = (raw_url or "").strip()
    if not url:
        return False
    low = url.lower()
    if low.startswith(("http://", "https://", "mailto:", "/", "#", "./")):
        return True
    if ":" not in url:
        return True
    return False


def _render_inline_markdown(text_line: str, wikilink_renderer: Callable[[str], str]) -> str:
    """Escape HTML and render inline code, wikilinks, links, bold, italic, and strikethrough."""
    placeholders: dict[str, str] = {}
    seq = 0

    def _stash(fragment_html: str) -> str:
        nonlocal seq
        seq += 1
        token = f"\x00PH{seq}\x00"
        placeholders[token] = fragment_html
        return token

    # 1. Stash inline code spans first so inner brackets/asterisks stay untouched
    def _repl_code(m: re.Match[str]) -> str:
        return _stash(f'<code class="mono">{escape(m.group(1))}</code>')

    work = _INLINE_CODE_RE.sub(_repl_code, text_line)

    # 2. Stash [[...]] wikilinks & entity chips
    def _repl_wiki(m: re.Match[str]) -> str:
        return _stash(wikilink_renderer(m.group(1)))

    work = _WIKILINK_RE.sub(_repl_wiki, work)

    # 3. Stash standard Markdown links [label](url)
    def _repl_md_link(m: re.Match[str]) -> str:
        lbl = escape(m.group(1))
        href_raw = m.group(2).strip()
        if not _is_safe_href(href_raw):
            return escape(m.group(0))
        href = escape(href_raw, quote=True)
        ext_attrs = (
            ' target="_blank" rel="noopener noreferrer"'
            if href_raw.lower().startswith(("http://", "https://"))
            else ""
        )
        return _stash(f'<a href="{href}"{ext_attrs}>{lbl}</a>')

    work = re.sub(r"\[([^\[\]\n]+?)\]\(([^\(\)\s]+?)\)", _repl_md_link, work)

    # 4. Escape remaining prose
    work = escape(work)

    # 5. Bold, italic, strikethrough
    work = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", work)
    work = re.sub(r"__(.+?)__", r"<strong>\1</strong>", work)
    work = re.sub(r"~~(.+?)~~", r"<del>\1</del>", work)
    work = re.sub(r"(?<!\*)\*([^\*\n]+?)\*(?!\*)", r"<em>\1</em>", work)

    # 6. Restore stashed HTML tokens
    for tok, html_frag in placeholders.items():
        work = work.replace(tok, html_frag)
    return work


def _is_table_divider(line: str) -> bool:
    s = line.strip()
    if "|" not in s:
        return False
    cells = [c.strip() for c in s.strip("|").split("|")]
    return bool(cells) and all(bool(re.fullmatch(r":?-{3,}:?", c)) for c in cells)


def _split_table_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


_SYNTAX_TOKEN_RE = re.compile(
    r"(?P<comment>//[^\n]*|/\*[\s\S]*?\*/|#[^\n]*)"
    r"|(?P<str>\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*')"
    r"|(?P<num>\b0x[0-9a-fA-F]+\b|\b\d+(?:\.\d+)?(?:[kKmMuUnNpP]?[HzVAWFΩ]?)\b)"
    r"|(?P<kw>\b(?:def|class|async|await|return|import|from|if|elif|else|for|while|try|except|with|as|pass|break|continue|True|False|None|void|int|float|double|char|bool|uint8_t|uint16_t|uint32_t|int32_t|const|static|struct|enum|switch|case|true|false|null|let|var|function|export)\b)"
)

_CALLOUT_TONE_MAP: dict[str, tuple[str, str]] = {
    "note": ("note", "NOTE"),
    "info": ("note", "INFO"),
    "tip": ("tip", "TIP"),
    "hint": ("tip", "TIP"),
    "success": ("tip", "SUCCESS"),
    "check": ("tip", "CHECK"),
    "important": ("important", "IMPORTANT"),
    "example": ("important", "EXAMPLE"),
    "warning": ("warning", "WARNING"),
    "warn": ("warning", "WARNING"),
    "attention": ("warning", "WARNING"),
    "caution": ("caution", "CAUTION"),
    "danger": ("caution", "DANGER"),
    "error": ("caution", "ERROR"),
}


def _highlight_code_syntax(code_text: str, lang: str) -> str:
    """Safe single-pass syntax highlighter for workshop code blocks (zero XSS, zero external JS)."""
    low_lang = (lang or "").strip().lower()
    if low_lang in ("text", "plain", "txt", "ascii"):
        return escape(code_text)

    out_parts: list[str] = []
    pos = 0
    for m in _SYNTAX_TOKEN_RE.finditer(code_text):
        if m.start() > pos:
            out_parts.append(escape(code_text[pos : m.start()]))
        tok_text = escape(m.group(0))
        kind = m.lastgroup
        if kind == "comment":
            out_parts.append(f'<span class="wiki-tok-comment">{tok_text}</span>')
        elif kind == "str":
            out_parts.append(f'<span class="wiki-tok-str">{tok_text}</span>')
        elif kind == "num":
            out_parts.append(f'<span class="wiki-tok-num">{tok_text}</span>')
        elif kind == "kw":
            out_parts.append(f'<span class="wiki-tok-kw">{tok_text}</span>')
        else:
            out_parts.append(tok_text)
        pos = m.end()
    if pos < len(code_text):
        out_parts.append(escape(code_text[pos:]))
    return "".join(out_parts)


def _render_markdown_blocks(
    body: str,
    wikilink_renderer: Callable[[str], str],
    *,
    page_slug: str | None = None,
    interactive_tasks: bool = False,
    copy_label: str = "Copy",
    copied_label: str = "Copied",
) -> str:
    lines = (body or "").replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)
    task_counter = 0

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced syntax code block with Copy button
        if stripped.startswith("```"):
            raw_lang = stripped[3:].strip()
            lang = escape(raw_lang)
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            raw_code = "\n".join(code_lines)
            highlighted_code = _highlight_code_syntax(raw_code, raw_lang)
            disp_lang = lang if lang else "code"
            safe_copy = escape(copy_label, quote=True)
            safe_copied = escape(copied_label, quote=True)
            copy_js = (
                "const b=this,c=b.closest('.wiki-code-block')?.querySelector('code');"
                "if(c&&navigator.clipboard){navigator.clipboard.writeText(c.textContent||'');"
                "const s=b.querySelector('.wiki-copy-lbl');if(s){s.textContent=b.dataset.copiedLabel||'Copied';"
                "b.classList.add('is-copied');"
                "setTimeout(()=>{s.textContent=b.dataset.copyLabel||'Copy';b.classList.remove('is-copied');},1400);}}"
            )
            out.append(
                f'<div class="wiki-code-block" data-code-lang="{disp_lang}">'
                f'<div class="wiki-code-header">'
                f'<span class="wiki-code-lang mono">{disp_lang}</span>'
                f'<button type="button" class="wiki-code-copy-btn mono" data-testid="wiki-copy-code-btn" '
                f'data-copy-label="{safe_copy}" data-copied-label="{safe_copied}" '
                f'aria-label="{safe_copy}" title="{safe_copy}" onclick="{copy_js}">'
                f'<span class="wiki-copy-lbl">{escape(copy_label)}</span>'
                f"</button>"
                f"</div>"
                f'<pre class="mono"><code>{highlighted_code}</code></pre>'
                f"</div>"
            )
            continue

        # Heading (# .. ######), including live-typed empty headings ("#", "## ")
        h_match = re.match(r"^(#{1,6})(?:\s+(.*?))?$", stripped)
        if h_match:
            level = len(h_match.group(1))
            h_text = (h_match.group(2) or "").strip()
            h_id = slugify_wiki_id(h_text, fallback=f"sec-{i}") if h_text else f"sec-{i}"
            inner = _render_inline_markdown(h_text, wikilink_renderer) if h_text else ""
            out.append(f'<h{level} id="{escape(h_id)}">{inner}</h{level}>')
            i += 1
            continue

        # Horizontal rule
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            out.append("<hr>")
            i += 1
            continue

        # GFM Table
        if "|" in stripped and (i + 1) < n and _is_table_divider(lines[i + 1]):
            headers = _split_table_row(stripped)
            i += 2
            t_rows: list[list[str]] = []
            while i < n and "|" in lines[i].strip() and lines[i].strip():
                t_rows.append(_split_table_row(lines[i]))
                i += 1
            th_html = "".join(
                f"<th>{_render_inline_markdown(h, wikilink_renderer)}</th>" for h in headers
            )
            tbody_parts: list[str] = []
            for row in t_rows:
                padded = row + [""] * max(0, len(headers) - len(row))
                tds = "".join(
                    f"<td>{_render_inline_markdown(cell, wikilink_renderer)}</td>"
                    for cell in padded[: len(headers)]
                )
                tbody_parts.append(f"<tr>{tds}</tr>")
            out.append(
                f'<div class="wiki-table-wrap"><table class="wiki-table">'
                f"<thead><tr>{th_html}</tr></thead>"
                f'<tbody>{"".join(tbody_parts)}</tbody></table></div>'
            )
            continue

        # Obsidian / GitHub Callout Block (`> [!NOTE] ...`) or Standard Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            co_match = re.match(r"^\[!([A-Za-z_-]+)\][+-]?(?:\s+(.*))?$", (q_lines[0] if q_lines else "").strip())
            if co_match:
                raw_kind = co_match.group(1).strip().lower()
                custom_title = (co_match.group(2) or "").strip()
                tone, badge_txt = _CALLOUT_TONE_MAP.get(raw_kind, ("note", raw_kind.upper()[:16]))
                title_html = (
                    f'<strong class="wiki-callout-title">{_render_inline_markdown(custom_title, wikilink_renderer)}</strong>'
                    if custom_title
                    else ""
                )
                body_lines = [ql for ql in q_lines[1:] if ql.strip() or len(q_lines) > 2]
                body_html = "<br>".join(_render_inline_markdown(ql, wikilink_renderer) for ql in body_lines)
                body_div = f'<div class="wiki-callout-body">{body_html}</div>' if body_html else ""
                out.append(
                    f'<div class="wiki-callout wiki-callout-{escape(tone)}" data-callout="{escape(raw_kind)}" role="note">'
                    f'<div class="wiki-callout-header">'
                    f'<span class="wiki-callout-badge mono">{escape(badge_txt)}</span>'
                    f"{title_html}"
                    f"</div>"
                    f"{body_div}"
                    f"</div>"
                )
            else:
                q_html = "<br>".join(_render_inline_markdown(ql, wikilink_renderer) for ql in q_lines)
                out.append(f'<blockquote class="wiki-quote">{q_html}</blockquote>')
            continue

        # Unordered list & interactive task checklist (- / * / +)
        if re.match(r"^[-*+]\s+", line.lstrip()):
            items_html: list[str] = []
            has_checks = False
            while (
                i < n
                and re.match(r"^\s*[-*+]\s+", lines[i])
                and not re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", lines[i].strip())
            ):
                item_raw = re.sub(r"^\s*[-*+]\s+", "", lines[i]).strip()
                chk = re.match(r"^\[([ xX])\](?:\s+(.*))?$", item_raw)
                if chk:
                    has_checks = True
                    checked = chk.group(1).lower() == "x"
                    t_idx = task_counter
                    task_counter += 1
                    cls = "wiki-task-item is-checked" if checked else "wiki-task-item"
                    lbl = _render_inline_markdown(chk.group(2) or "", wikilink_renderer)
                    if interactive_tasks and page_slug:
                        chk_state = " checked" if checked else ""
                        safe_slug = escape(page_slug, quote=True)
                        items_html.append(
                            f'<li class="{cls}" data-task-item="{t_idx}">'
                            f"<label>"
                            f'<input type="checkbox" class="wiki-task-checkbox" '
                            f'data-task-index="{t_idx}" data-wiki-slug="{safe_slug}"{chk_state} '
                            f'onchange="window.beakerToggleWikiTask && window.beakerToggleWikiTask(this)"> '
                            f"<span>{lbl}</span>"
                            f"</label></li>"
                        )
                    else:
                        chk_attr = " checked disabled" if checked else " disabled"
                        items_html.append(
                            f'<li class="{cls}" data-task-item="{t_idx}"><label><input type="checkbox"{chk_attr}> <span>{lbl}</span></label></li>'
                        )
                else:
                    items_html.append(f"<li>{_render_inline_markdown(item_raw, wikilink_renderer)}</li>")
                i += 1
            ul_cls = ' class="wiki-checklist"' if has_checks else ""
            out.append(f"<ul{ul_cls}>{''.join(items_html)}</ul>")
            continue

        # Ordered list (1. ...)
        if re.match(r"^\d+\.\s+", line.lstrip()):
            ol_items: list[str] = []
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                item_raw = re.sub(r"^\s*\d+\.\s+", "", lines[i]).strip()
                ol_items.append(f"<li>{_render_inline_markdown(item_raw, wikilink_renderer)}</li>")
                i += 1
            out.append(f"<ol>{''.join(ol_items)}</ol>")
            continue

        # Standard paragraph
        p_lines: list[str] = []
        while (
            i < n
            and lines[i].strip()
            and not lines[i].strip().startswith(("```", ">"))
            and not re.match(r"^#{1,6}(?:\s|$)", lines[i].strip())
            and not re.match(r"^([-*+]|\d+\.)\s+", lines[i].lstrip())
            and not re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", lines[i].strip())
            and not ("|" in lines[i] and (i + 1) < n and _is_table_divider(lines[i + 1]))
        ):
            p_lines.append(_render_inline_markdown(lines[i].strip(), wikilink_renderer))
            i += 1
        if not p_lines:
            p_lines.append(_render_inline_markdown(lines[i].strip(), wikilink_renderer))
            i += 1
        out.append(f"<p>{'<br>'.join(p_lines)}</p>")

    return "\n".join(out)


async def search_wiki(
    session_or_query: AsyncSession | str,
    query_or_user: str | CurrentUserContext | User | None = None,
    user: CurrentUserContext | User | None = None,
    *,
    source_type: str | None = None,
    page_type: str | None = None,
    tag: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Assistant tool wrapper for `WikiIndexService.search_wiki` (supports `(session, query, user)` and `(query, user)`)."""
    if isinstance(session_or_query, AsyncSession):
        return await WikiIndexService.search_wiki(
            session_or_query,
            str(query_or_user or ""),
            user=user,
            source_type=source_type,
            page_type=page_type,
            tag=tag,
            limit=limit,
        )
    if isinstance(query_or_user, str):
        raise TypeError("Expected user as second argument when omitting AsyncSession.")
    factory = get_session_factory()
    async with factory() as temp_session:
        return await WikiIndexService.search_wiki(
            temp_session,
            session_or_query,
            user=query_or_user,
            source_type=source_type,
            page_type=page_type,
            tag=tag,
            limit=limit,
        )


async def get_wiki_page(
    session_or_slug: AsyncSession | str,
    slug_or_user: str | CurrentUserContext | User | None = None,
    user: CurrentUserContext | User | None = None,
) -> dict[str, Any] | None:
    """Assistant tool wrapper for `WikiIndexService.get_wiki_page` (supports `(session, slug, user)` and `(slug, user)`)."""
    if isinstance(session_or_slug, AsyncSession):
        return await WikiIndexService.get_wiki_page(
            session_or_slug,
            str(slug_or_user or ""),
            user=user,
        )
    if isinstance(slug_or_user, str):
        raise TypeError("Expected user as second argument when omitting AsyncSession.")
    factory = get_session_factory()
    async with factory() as temp_session:
        return await WikiIndexService.get_wiki_page(
            temp_session,
            session_or_slug,
            user=slug_or_user,
        )
