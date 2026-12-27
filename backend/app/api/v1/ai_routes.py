"""Gemini AI 影视助手独立子路由（仅常规 / 午夜影视域，严禁 AV 域接入）。

遵循 ARCHITECTURE.md 代码治理约束：独立拆分为子路由模块，不堆积 routes.py。
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ...core.security import enforce_web_space_access, require_admin, require_api_auth
from ...db.session import Session
from ...services import users as _users
from ...services.ai_assistant import (
    assert_film_adult_mode,
    chat_with_library,
    generate_viewing_insights,
    get_gemini_public_status,
    parse_semantic_search,
    recommend_works,
    save_gemini_settings,
    save_recommendations_to_collection,
    suggest_work_metadata,
    test_gemini_connection,
)

router = APIRouter()


class GeminiConfigReq(BaseModel):
    api_key: Optional[str] = None
    clear_api_key: bool = False
    base_url: Optional[str] = None
    model: Optional[str] = None
    enabled: Optional[bool] = None


class GeminiTestReq(BaseModel):
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None


class AiRecommendReq(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=500)
    adult_mode: str = "exclude"
    limit: int = Field(default=8, ge=3, le=15)
    playable_only: bool = True
    unplayed_only: bool = False


class AiSavePlaylistReq(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    description: str = Field(default="", max_length=300)
    work_ids: List[str] = Field(..., min_length=1, max_length=50)
    adult_mode: str = "exclude"


class AiSemanticSearchReq(BaseModel):
    query: str = Field(..., min_length=1, max_length=300)
    adult_mode: str = "exclude"


class AiInsightsReq(BaseModel):
    adult_mode: str = "exclude"


class AiChatMessage(BaseModel):
    role: str = Field(..., min_length=1, max_length=20)
    content: str = Field(..., min_length=1, max_length=1500)


class AiChatReq(BaseModel):
    messages: List[AiChatMessage] = Field(..., min_length=1, max_length=20)
    adult_mode: str = "exclude"


@router.get("/ai/status", dependencies=[Depends(require_api_auth)])
def ai_status():
    """读取 Gemini 配置与就绪状态（绝不回显明文 API Key）。"""
    with Session() as s:
        return get_gemini_public_status(s, include_config=_users.is_admin())


@router.post("/ai/config", dependencies=[Depends(require_admin)])
def ai_save_config(body: GeminiConfigReq):
    with Session() as s:
        st = save_gemini_settings(
            s,
            api_key=body.api_key,
            clear_api_key=body.clear_api_key,
            base_url=body.base_url,
            model=body.model,
            enabled=body.enabled,
        )
    return {"ok": True, **st}


@router.post("/ai/test", dependencies=[Depends(require_admin)])
def ai_test_connection(body: GeminiTestReq):
    return test_gemini_connection(
        api_key=body.api_key,
        base_url=body.base_url,
        model=body.model,
    )


@router.post("/ai/recommend", dependencies=[Depends(require_api_auth)])
def ai_recommend(body: AiRecommendReq, request: Request):
    mode = assert_film_adult_mode(body.adult_mode)
    enforce_web_space_access(mode, request=request)
    return recommend_works(
        mode,
        body.prompt,
        limit=body.limit,
        playable_only=body.playable_only,
        unplayed_only=body.unplayed_only,
    )


@router.post("/ai/recommend/save-playlist", dependencies=[Depends(require_api_auth)])
def ai_save_playlist(body: AiSavePlaylistReq, request: Request):
    mode = assert_film_adult_mode(body.adult_mode)
    enforce_web_space_access(mode, request=request)
    return save_recommendations_to_collection(
        mode,
        name=body.name,
        description=body.description,
        work_ids=body.work_ids,
    )


@router.post("/ai/semantic-search", dependencies=[Depends(require_api_auth)])
def ai_semantic_search(body: AiSemanticSearchReq, request: Request):
    mode = assert_film_adult_mode(body.adult_mode)
    enforce_web_space_access(mode, request=request)
    return parse_semantic_search(mode, body.query)


@router.post("/ai/insights", dependencies=[Depends(require_api_auth)])
def ai_viewing_insights(body: AiInsightsReq, request: Request):
    mode = assert_film_adult_mode(body.adult_mode)
    enforce_web_space_access(mode, request=request)
    return generate_viewing_insights(mode)


@router.post("/ai/chat", dependencies=[Depends(require_api_auth)])
def ai_chat(body: AiChatReq, request: Request):
    mode = assert_film_adult_mode(body.adult_mode)
    enforce_web_space_access(mode, request=request)
    return chat_with_library(
        mode,
        [{"role": m.role, "content": m.content} for m in body.messages],
    )


@router.post("/ai/works/{work_id}/suggest-metadata", dependencies=[Depends(require_admin)])
def ai_suggest_work_metadata(work_id: str):
    return suggest_work_metadata(work_id)
