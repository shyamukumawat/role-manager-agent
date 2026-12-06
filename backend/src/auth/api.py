"""Auth routes: /auth/* plus /me. `router` bundles both (the registry mounts it at /api/v1)."""

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from src.auth import service
from src.auth.deps import CurrentUser, current_user
from src.auth.schemas import ChangePasswordIn, LoginIn, LogoutIn, MeOut, RefreshIn, TokenResponse
from src.db.session import get_db

auth_router = APIRouter(prefix="/auth", tags=["auth"])
me_router = APIRouter(tags=["auth"])


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@auth_router.post("/login", response_model=TokenResponse)
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)) -> TokenResponse:
    return service.login(
        db,
        email=body.email,
        password=body.password,
        client=body.client,
        ip=_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@auth_router.post("/refresh", response_model=TokenResponse)
def refresh(body: RefreshIn, request: Request, db: Session = Depends(get_db)) -> TokenResponse:
    return service.refresh(
        db,
        refresh_token=body.refresh_token,
        ip=_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@auth_router.post("/logout", status_code=204, response_class=Response)
def logout(
    body: LogoutIn,
    request: Request,
    user: CurrentUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> Response:
    service.logout(db, user, refresh_token=body.refresh_token, ip=_ip(request))
    return Response(status_code=204)


@auth_router.post("/change-password", status_code=204, response_class=Response)
def change_password(
    body: ChangePasswordIn,
    request: Request,
    user: CurrentUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> Response:
    service.change_password(
        db,
        user,
        current_password=body.current_password,
        new_password=body.new_password,
        ip=_ip(request),
    )
    return Response(status_code=204)


@me_router.get("/me", response_model=MeOut)
def me(user: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> MeOut:
    return service.me(db, user)


router = APIRouter()
router.include_router(auth_router)
router.include_router(me_router)
