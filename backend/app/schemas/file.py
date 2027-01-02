"""File storage schemas."""
import uuid
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

# What an upload does when the collection already has a file by that name
# (one this uploader can see: their own, or a shared one).
UploadConflictMode = Literal["rename", "return_existing", "new_version", "error"]


class CollectionCreate(BaseModel):
    """Schema for creating a collection."""

    namespace: str = Field(default="default", min_length=1, max_length=100, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$")
    name: str = Field(..., min_length=1, max_length=100, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$")
    metadata_schema: dict[str, Any] = Field(default_factory=dict)
    content_filter_function: Optional[str] = Field(None, pattern=r"^[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+$")
    post_upload_function: Optional[str] = Field(None, pattern=r"^[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+$")
    max_file_size_mb: int = Field(default=100, ge=1, le=1000)
    max_total_size_gb: int = Field(default=10, ge=1, le=1000)
    is_public: bool = False
    allow_shared_files: bool = True
    allow_private_files: bool = True


class CollectionUpdate(BaseModel):
    """Schema for updating a collection."""

    metadata_schema: Optional[dict[str, Any]] = None
    content_filter_function: Optional[str] = Field(None, pattern=r"^[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+$")
    post_upload_function: Optional[str] = Field(None, pattern=r"^[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+$")
    max_file_size_mb: Optional[int] = Field(None, ge=1, le=1000)
    max_total_size_gb: Optional[int] = Field(None, ge=1, le=1000)
    is_public: Optional[bool] = None
    allow_shared_files: Optional[bool] = None
    allow_private_files: Optional[bool] = None


class CollectionResponse(BaseModel):
    """Schema for collection response."""

    id: uuid.UUID
    namespace: str
    name: str
    user_id: uuid.UUID
    metadata_schema: dict[str, Any]
    content_filter_function: Optional[str]
    post_upload_function: Optional[str]
    max_file_size_mb: int
    max_total_size_gb: int
    is_public: bool
    allow_shared_files: bool
    allow_private_files: bool
    created_at: datetime
    updated_at: datetime
    managed_by: Optional[str] = None
    # Set when it was detached from a package: {install_name, package_name,
    # detached_at, detached_by, detached_by_email}.
    detached_from: Optional[dict[str, Any]] = None

    class Config:
        from_attributes = True


class FileUpload(BaseModel):
    """Schema for file upload."""

    name: str = Field(..., min_length=1, max_length=255, pattern=r"^[^/]+$")  # No slashes
    content_base64: str = Field(..., description="Base64-encoded file content")
    content_type: str = Field(..., min_length=1, max_length=255)
    visibility: str = Field(default="private", pattern=r"^(private|shared)$")
    file_metadata: dict[str, Any] = Field(default_factory=dict)
    on_conflict: Optional[UploadConflictMode] = Field(
        default=None,
        description=(
            "When a file with this name already exists: 'rename' (default) stores the upload "
            "as a new file with a unique suffix; 'return_existing' returns the existing file "
            "(200) when its current content is identical, 409 when it differs; 'new_version' "
            "adds the upload as the existing file's next version; 'error' returns 409 with "
            "the existing file's id"
        ),
    )
    update_existing: bool = Field(
        default=False,
        description="Deprecated alias for on_conflict='new_version'",
    )

    @model_validator(mode="after")
    def _check_conflict_mode(self) -> "FileUpload":
        if self.update_existing and self.on_conflict not in (None, "new_version"):
            raise ValueError(
                f"update_existing=true means on_conflict='new_version'; "
                f"it can't be combined with on_conflict='{self.on_conflict}'"
            )
        return self

    @property
    def conflict_mode(self) -> UploadConflictMode:
        if self.on_conflict:
            return self.on_conflict
        return "new_version" if self.update_existing else "rename"


class FileResponse(BaseModel):
    """Schema for file response."""

    id: uuid.UUID
    namespace: str
    name: str
    user_id: uuid.UUID
    content_type: str
    current_version: int
    file_metadata: dict[str, Any]
    visibility: str
    url: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class FileVersionResponse(BaseModel):
    """Schema for file version response."""

    id: uuid.UUID
    file_id: uuid.UUID
    version_number: int
    size_bytes: int
    hash_sha256: str
    uploaded_by: Optional[uuid.UUID]
    actor_type: str = "user"
    agent_id: Optional[uuid.UUID] = None
    created_at: datetime

    class Config:
        from_attributes = True


class FileWithVersions(FileResponse):
    """Schema for file with version history."""

    versions: list[FileVersionResponse]


class FileDownloadResponse(BaseModel):
    """Schema for file download response."""

    content_base64: str
    content_type: str
    file_metadata: dict[str, Any]
    version: int


class FileSearchRequest(BaseModel):
    """Schema for file search request."""

    query: Optional[str] = Field(None, description="Regex pattern to search for in text files")
    metadata_filter: dict[str, Any] = Field(default_factory=dict, description="Metadata key-value filters")
    limit: int = Field(default=100, ge=1, le=1000)


class FileSearchMatch(BaseModel):
    """Schema for a single search match."""

    line: int
    text: str
    context: list[str]  # Lines before and after


class FileSearchResult(BaseModel):
    """Schema for file search result."""

    file_id: uuid.UUID
    filename: str
    version: int
    matches: list[FileSearchMatch]


class FileMetadataUpdate(BaseModel):
    """Schema for updating file metadata."""

    file_metadata: dict[str, Any]


class FileUrlResponse(BaseModel):
    """Response for temporary file URL generation."""

    url: str
    filename: str
    content_type: str
    version: int
    expires_in: int


class ContentFilterResult(BaseModel):
    """Schema for content filter function result."""

    approved: bool
    reason: Optional[str] = None
    modified_content: Optional[str] = None  # Base64
    metadata: Optional[dict[str, Any]] = None
