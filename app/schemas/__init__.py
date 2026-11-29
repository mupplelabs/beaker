from app.schemas.admin import (
    CategoryMergeRequest,
    CategoryRenameRequest,
    GenericSettingsUpdateRequest,
    KioskSettingsUpdateRequest,
    LLMConnectionTestRequest,
    LLMModelsQueryRequest,
    LLMSettingsUpdateRequest,
)
from app.schemas.inventory import (
    CategoryCreate,
    CsvMappingConfirmRequest,
    ItemCreateRequest,
    LocationCreate,
    RestockReceiveRequest,
    RestockUpdateRequest,
    StockAdjustRequest,
)
from app.schemas.llm import DetectedBox, ElectronicsAttributes, LLMCaptureResult, TextCaptureRequest

__all__ = [
    "CategoryCreate",
    "CategoryMergeRequest",
    "CategoryRenameRequest",
    "CsvMappingConfirmRequest",
    "DetectedBox",
    "ElectronicsAttributes",
    "GenericSettingsUpdateRequest",
    "ItemCreateRequest",
    "KioskSettingsUpdateRequest",
    "LLMCaptureResult",
    "LLMConnectionTestRequest",
    "LLMModelsQueryRequest",
    "LLMSettingsUpdateRequest",
    "LocationCreate",
    "RestockReceiveRequest",
    "RestockUpdateRequest",
    "StockAdjustRequest",
    "TextCaptureRequest",
]
