"""Pydantic request/response models — the published HTTP contract."""

from __future__ import annotations

from .audit import AuditEventOut
from .auth import LoginRequest, PrincipalOut, TokenResponse
from .common import (
    ErrorBody,
    ErrorDetail,
    ErrorResponse,
    HealthResponse,
    Page,
    PageMeta,
    ReadinessResponse,
)
from .document import (
    DocumentDetail,
    DocumentListQuery,
    DocumentReviewRequest,
    DocumentReviewResponse,
    DocumentSubmitRequest,
    DocumentSubmitResponse,
    DocumentSummary,
    DocumentUploadResponse,
    ExtractedFieldOut,
    FieldCorrection,
    ValidationResultOut,
)

__all__ = [
    "AuditEventOut",
    "DocumentDetail",
    "DocumentListQuery",
    "DocumentReviewRequest",
    "DocumentReviewResponse",
    "DocumentSubmitRequest",
    "DocumentSubmitResponse",
    "DocumentSummary",
    "DocumentUploadResponse",
    "ErrorBody",
    "ErrorDetail",
    "ErrorResponse",
    "ExtractedFieldOut",
    "FieldCorrection",
    "HealthResponse",
    "LoginRequest",
    "Page",
    "PageMeta",
    "PrincipalOut",
    "ReadinessResponse",
    "TokenResponse",
    "ValidationResultOut",
]
