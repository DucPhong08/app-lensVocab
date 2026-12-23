from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pymongo.errors import PyMongoError

from app.dependencies.auth import get_current_admin
from app.models.setting import SystemSetting
from app.models.user import User
from app.schemas.admin import AdminStatsResponse, UpdateSystemSettingRequest
from app.services.admin_stats_service import fetch_admin_stats
from app.services.system_setting_service import fetch_system_settings, update_system_settings

router = APIRouter()


@router.get(
    "/admin/stats",
    response_model=AdminStatsResponse,
    summary="Get user, card and review totals",
)
async def get_admin_stats(current_user: User = Depends(get_current_admin)) -> AdminStatsResponse:
    return await fetch_admin_stats()


@router.get(
    "/admin/settings",
    response_model=SystemSetting,
    summary="Get active dynamic system settings",
)
async def get_admin_settings(current_user: User = Depends(get_current_admin)) -> SystemSetting:
    return await fetch_system_settings()


@router.patch(
    "/admin/settings",
    response_model=SystemSetting,
    summary="Update dynamic system settings without restarting",
)
async def update_admin_settings(
    body: UpdateSystemSettingRequest,
    current_user: User = Depends(get_current_admin),
) -> SystemSetting:
    try:
        return await update_system_settings(body.model_dump(exclude_unset=True))
    except PyMongoError as exc:
        raise HTTPException(status_code=503, detail="SETTINGS_SAVE_FAILED") from exc
