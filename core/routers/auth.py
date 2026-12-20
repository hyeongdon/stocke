import os
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from core.config import Config
from utils.web_auth import (
    TRUSTED_DEVICE_COOKIE,
    TRUSTED_DEVICE_MAX_AGE_SECONDS,
    clear_login_failures,
    clear_session,
    create_trusted_device_token,
    login_locked_seconds,
    mark_session_login,
    record_login_failure,
    session_username,
    verify_credentials,
)
from core.app_context import static_dir

router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str
    register_device: bool = False


@router.get("/login")
async def login_page(request: Request):
    """로그인 화면. 이미 세션이 있거나 등록된 기기면 메인으로."""
    if not Config.AUTH_ENABLED or session_username(request.session):
        return RedirectResponse(url="/")
    return FileResponse(os.path.join(static_dir, "login.html"))


@router.post("/auth/login")
async def auth_login(body: LoginRequest, request: Request):
    """아이디/비밀번호 검증 후 세션 발급 (기본 6시간)."""
    if not Config.AUTH_ENABLED:
        return {"ok": True, "auth_disabled": True}
    forwarded = (
        request.headers.get("cf-connecting-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0]
    ).strip()
    client_ip = forwarded or (request.client.host if request.client else "unknown")
    locked = login_locked_seconds(client_ip)
    if locked:
        raise HTTPException(
            status_code=429,
            detail=f"로그인 실패가 반복되어 잠겼습니다. {locked // 60 + 1}분 후 다시 시도하세요.",
        )
    if not verify_credentials(body.username, body.password):
        record_login_failure(client_ip)
        raise HTTPException(status_code=401, detail="아이디 또는 비밀번호가 올바르지 않습니다.")
    clear_login_failures(client_ip)
    mark_session_login(request.session, body.username.strip())
    response = JSONResponse({"ok": True, "username": body.username.strip()})
    if body.register_device:
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        response.set_cookie(
            TRUSTED_DEVICE_COOKIE,
            create_trusted_device_token(body.username),
            max_age=TRUSTED_DEVICE_MAX_AGE_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https" or forwarded_proto == "https",
            samesite="lax",
            path="/",
        )
    else:
        response.delete_cookie(TRUSTED_DEVICE_COOKIE, path="/")
    return response


@router.post("/auth/logout")
async def auth_logout_post(request: Request):
    clear_session(request.session)
    response = JSONResponse({"ok": True})
    response.delete_cookie(TRUSTED_DEVICE_COOKIE, path="/")
    return response


@router.get("/auth/logout")
async def auth_logout_get(request: Request):
    clear_session(request.session)
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie(TRUSTED_DEVICE_COOKIE, path="/")
    return response
