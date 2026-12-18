from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

from app.core.config import UserRole


class BootstrapAdminRequest(BaseModel):
    email: EmailStr
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    full_name: str = Field(min_length=2, max_length=128)
    password: str = Field(min_length=12, max_length=128)


class RegisterUserRequest(BootstrapAdminRequest):
    role: UserRole = UserRole.TRADER


class LoginRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    mfa_code: str | None = Field(default=None, min_length=6, max_length=8)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=16)


class LogoutRequest(BaseModel):
    refresh_token: str | None = None


class MFAVerifyRequest(BaseModel):
    code: str = Field(min_length=6, max_length=8)


class MFASetupRequest(BaseModel):
    current_code: str | None = Field(default=None, min_length=6, max_length=8)


class MFASetupResponse(BaseModel):
    secret: str
    provisioning_uri: str


class UserProfileResponse(BaseModel):
    id: uuid.UUID
    email: str
    username: str
    full_name: str
    role: str
    is_active: bool
    mfa_enabled: bool
    last_login_at: datetime | None

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"  # noqa: S105
    expires_in: int
    mfa_required: bool = False
    user: UserProfileResponse
