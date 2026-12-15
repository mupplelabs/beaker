from app.services.ai_job_service import AiCaptureJob, AiJobService
from app.services.auth_service import (
    ALL_PERMISSIONS,
    AuthError,
    AuthRedirectException,
    AuthService,
    CurrentUserContext,
    FLASH_COOKIE_NAME,
    InvalidCredentialsError,
    PINRateLimitError,
    SESSION_COOKIE_NAME,
    SetupAlreadyCompletedError,
    enforce_plugin_write_access,
    get_current_user,
    normalize_plugin_domain,
    require_any_permission,
    require_permission,
)
from app.services.backup_service import BackupService
from app.services.category_resolver_service import (
    CategoryResolution,
    CategoryResolverService,
    SeedCategoryDef,
)
from app.services.eseries_stock_service import (
    E_SERIES_MANTISSAS,
    ESeriesStockService,
    StockComponentMatch,
)
from app.services.footprint_service import FootprintService, get_footprint_service
from app.services.i18n_service import I18nService, get_i18n_service
from app.services.icon_service import build_svg_sprite, render_icon, resolve_icon_name
from app.services.image_service import ImageService, ProcessedCaptureImage
from app.services.inventory_service import (
    CategoryStatView,
    InventoryService,
    LocationHasStockError,
    ParsedSearchQuery,
)
from app.services.llm_service import LLMConnectionTestOutcome, LLMService, ProviderModelsOutcome
from app.services.partlens_sync_service import PartLensConnectionTestOutcome, PartLensSyncService
from app.services.plugin_service import (
    PluginAttributeDef,
    PluginLoaderService,
    PluginManifest,
    get_plugin_loader_service,
)
from app.services.hardware_service import (
    EffectiveHardwareConfig,
    HardwareError,
    HardwareTarget,
    HardwareTriggerResult,
    LocationHardwareService,
)
from app.services.project_service import (
    BomLineView,
    CheckoutResult,
    ProjectAvailability,
    ProjectService,
)
from app.services.qr_service import QrService
from app.services.restock_service import RestockService
from app.services.settings_service import (
    SECRET_MASK,
    EffectivePartLensConfig,
    ImmutableSettingError,
    SettingsService,
)
from app.services.theme_service import (
    ParsedThemeHeader,
    ThemeBranding,
    ThemeDefinition,
    ThemeLoaderService,
    get_theme_loader_service,
    parse_theme_header,
)
from app.services.tool_loader_service import (
    ToolBundle,
    ToolError,
    ToolExecutionContext,
    ToolExecutionError,
    ToolLoaderService,
    ToolNotFoundError,
    ToolPermissionError,
    get_tool_loader_service,
)
from app.services.dashboard_widget_service import (
    CORE_WIDGET_SPECS,
    DASHBOARD_DEFAULT_LAYOUT_KEY,
    DashboardWidgetBundle,
    DashboardWidgetLoaderService,
    ResolvedDashboardWidget,
    WidgetError,
    WidgetNotFoundError,
    WidgetPermissionError,
    WidgetProviderContext,
    get_dashboard_widget_loader_service,
)
from app.services.wiki_service import (
    SYSTEM_WIKI_CATEGORIES,
    VALID_WIKI_PAGE_TYPES,
    ParsedWikiDocument,
    ParsedWikiLinkRef,
    RenderedEntityCards,
    WikiIndexService,
    WikiSearchHit,
    normalize_page_type,
    slugify_wiki_category,
    slugify_wiki_id,
)

__all__ = [
    "ALL_PERMISSIONS",
    "AiCaptureJob",
    "AiJobService",
    "AuthError",
    "AuthRedirectException",
    "AuthService",
    "BackupService",
    "CategoryResolution",
    "CategoryResolverService",
    "CategoryStatView",
    "E_SERIES_MANTISSAS",
    "ESeriesStockService",
    "EffectivePartLensConfig",
    "FLASH_COOKIE_NAME",
    "InvalidCredentialsError",
    "PINRateLimitError",
    "PartLensConnectionTestOutcome",
    "SESSION_COOKIE_NAME",
    "SetupAlreadyCompletedError",
    "SeedCategoryDef",
    "CurrentUserContext",
    "FootprintService",
    "I18nService",
    "ImageService",
    "ImmutableSettingError",
    "InventoryService",
    "LLMConnectionTestOutcome",
    "LLMService",
    "LocationHasStockError",
    "ParsedSearchQuery",
    "ParsedThemeHeader",
    "PartLensSyncService",
    "PluginAttributeDef",
    "PluginLoaderService",
    "PluginManifest",
    "ProcessedCaptureImage",
    "ProjectService",
    "ProjectAvailability",
    "BomLineView",
    "CheckoutResult",
    "EffectiveHardwareConfig",
    "HardwareError",
    "HardwareTarget",
    "HardwareTriggerResult",
    "LocationHardwareService",
    "ProviderModelsOutcome",
    "QrService",
    "RestockService",
    "SECRET_MASK",
    "SettingsService",
    "StockComponentMatch",
    "ThemeBranding",
    "ThemeDefinition",
    "ThemeLoaderService",
    "ToolBundle",
    "ToolError",
    "ToolExecutionContext",
    "ToolExecutionError",
    "ToolLoaderService",
    "ToolNotFoundError",
    "ToolPermissionError",
    "build_svg_sprite",
    "enforce_plugin_write_access",
    "get_current_user",
    "get_footprint_service",
    "get_i18n_service",
    "get_plugin_loader_service",
    "get_theme_loader_service",
    "get_tool_loader_service",
    "normalize_plugin_domain",
    "parse_theme_header",
    "render_icon",
    "require_any_permission",
    "require_permission",
    "resolve_icon_name",
]
