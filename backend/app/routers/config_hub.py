"""
GUMA™ Config Hub Router
- 기기별/개인별 프로필 및 북마크/채널/엔진 클라우드 동기화 API
"""

import re
import uuid
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any

try:
    from app.database import (
        list_profiles, create_profile, rename_profile, set_default_profile, delete_profile,
        get_profile_config, set_profile_config, is_db_available
    )
except ImportError:
    from backend.app.database import (
        list_profiles, create_profile, rename_profile, set_default_profile, delete_profile,
        get_profile_config, set_profile_config, is_db_available
    )

router = APIRouter(prefix="/api", tags=["ConfigHub"])

# ==========================================
# 기기별/개인별 프로필 (설정 그룹)
# ==========================================

class CreateProfileRequest(BaseModel):
    id: Optional[str] = Field(default=None, description="영문/숫자 식별자 (미입력 시 자동 생성)")
    name: str = Field(..., min_length=1, max_length=50, description="프로필 화면 표시 명칭 (예: 모바일, 회사)")

class RenameProfileRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=50, description="변경할 프로필 표시 명칭")

class SaveConfigRequest(BaseModel):
    data: Any

@router.get("/profiles")
def get_profiles():
    """등록된 프로필 목록을 반환합니다."""
    profiles = list_profiles()
    return {
        "success": True,
        "db_available": is_db_available(),
        "profiles": profiles
    }

@router.post("/profiles")
def add_profile(req: CreateProfileRequest):
    """새 프로필을 생성합니다."""
    if not is_db_available():
        raise HTTPException(status_code=503, detail="Neon DB에 연결할 수 없습니다. .env의 DATABASE_URL을 확인하세요.")

    clean_name = req.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="프로필 이름을 입력해 주세요.")

    raw_id = (req.id or "").strip().lower()
    if raw_id:
        clean_id = re.sub(r"[^a-z0-9_-]", "", raw_id)[:40]
        if not clean_id:
            clean_id = f"p_{uuid.uuid4().hex[:8]}"
    else:
        clean_id = f"p_{uuid.uuid4().hex[:8]}"

    created = create_profile(clean_id, clean_name)
    if not created:
        raise HTTPException(status_code=409, detail="이미 존재하는 프로필 ID이거나 생성에 실패했습니다.")

    return {
        "success": True,
        "profile": created,
        "profiles": list_profiles()
    }

@router.patch("/profiles/{profile_id}")
def update_profile_name(profile_id: str, req: RenameProfileRequest):
    """기존 프로필의 표시 이름을 변경합니다."""
    if not is_db_available():
        raise HTTPException(status_code=503, detail="Neon DB에 연결할 수 없습니다.")

    clean_name = req.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="변경할 프로필 이름을 입력해 주세요.")

    ok = rename_profile(profile_id, clean_name)
    if not ok:
        raise HTTPException(status_code=404, detail="해당 프로필을 찾을 수 없거나 이름 변경에 실패했습니다.")

    return {
        "success": True,
        "profiles": list_profiles()
    }

@router.patch("/profiles/{profile_id}/default")
def make_default_profile(profile_id: str):
    """특정 프로필을 전역 기본 프로필로 지정합니다."""
    if not is_db_available():
        raise HTTPException(status_code=503, detail="Neon DB에 연결할 수 없습니다.")

    ok = set_default_profile(profile_id)
    if not ok:
        raise HTTPException(status_code=404, detail="해당 프로필을 찾을 수 없거나 기본 프로필 설정에 실패했습니다.")

    return {
        "success": True,
        "profiles": list_profiles()
    }

@router.delete("/profiles/{profile_id}")
def remove_profile(profile_id: str):
    """프로필을 삭제합니다. (현재 기본 프로필은 삭제 보호)"""
    if not is_db_available():
        raise HTTPException(status_code=503, detail="Neon DB에 연결할 수 없습니다.")

    ok = delete_profile(profile_id)
    if not ok:
        raise HTTPException(status_code=400, detail="기본 프로필은 삭제할 수 없거나 해당 프로필을 찾을 수 없습니다.")

    return {
        "success": True,
        "profiles": list_profiles()
    }

@router.get("/profiles/{profile_id}/config/{config_type}")
def load_profile_config(profile_id: str, config_type: str):
    """특정 프로필의 북마크(bookmarks) 또는 유튜브 채널(youtube_channels) 설정을 조회합니다."""
    data = get_profile_config(profile_id, config_type)
    if data is None:
        return {"success": False, "data": None, "message": "해당 프로필에 저장된 설정이 없습니다."}
    return {"success": True, "data": data}

@router.post("/profiles/{profile_id}/config/{config_type}")
def save_profile_config(profile_id: str, config_type: str, req: SaveConfigRequest):
    """특정 프로필의 설정을 Neon DB에 클라우드 저장합니다."""
    if not is_db_available():
        raise HTTPException(status_code=503, detail="Neon DB에 연결할 수 없습니다. .env의 DATABASE_URL을 확인하세요.")
    success = set_profile_config(profile_id, config_type, req.data)
    if not success:
        raise HTTPException(status_code=500, detail="프로필 설정 저장에 실패했습니다.")
    return {"success": True, "message": f"[{profile_id}] 프로필의 {config_type} 설정이 저장되었습니다."}
