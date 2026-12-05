from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response, status

from app.core.deps import (
    Services,
    Tenant,
    client_ip,
    get_principal,
    get_services,
    resolve_tenant,
    tenant_from_header,
)
from app.core.security import Principal
from app.modules.auth import service
from app.modules.auth.schemas import (
    LogoutIn,
    OtpRequestIn,
    OtpRequestOut,
    OtpVerifyIn,
    RefreshIn,
    ShopperLoginOut,
    StaffLoginIn,
    StaffLoginOut,
    TokenPair,
)

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.post("/otp/request", status_code=status.HTTP_202_ACCEPTED, response_model=OtpRequestOut)
async def otp_request(
    body: OtpRequestIn, request: Request,
    tenant: Tenant = Depends(tenant_from_header), svc: Services = Depends(get_services),
) -> OtpRequestOut:
    # Always 202 regardless of whether the number is registered (no account enumeration).
    ttl = await service.request_otp(svc, tenant, body.phone, body.device_id, client_ip(request))
    return OtpRequestOut(expires_in=ttl, resend_after=svc.settings.otp_resend_interval_s)


@router.post("/otp/verify", response_model=ShopperLoginOut)
async def otp_verify(
    body: OtpVerifyIn, request: Request,
    tenant: Tenant = Depends(tenant_from_header), svc: Services = Depends(get_services),
) -> ShopperLoginOut:
    return await service.verify_otp(svc, tenant, body.phone, body.code, body.device_id, body.platform,
                                    client_ip(request))


@router.post("/refresh", response_model=TokenPair)
async def refresh(body: RefreshIn, svc: Services = Depends(get_services)) -> TokenPair:
    return await service.refresh(svc, body.refresh_token, body.device_id)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    body: LogoutIn, p: Principal = Depends(get_principal), svc: Services = Depends(get_services)
) -> Response:
    await service.logout(svc, p, body.refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/staff/login", response_model=StaffLoginOut)
async def staff_login(
    body: StaffLoginIn, request: Request, svc: Services = Depends(get_services)
) -> StaffLoginOut:
    tenant = await resolve_tenant(svc, body.retailer_slug)
    return await service.staff_login(svc, tenant, body.email, body.password, body.totp_code, client_ip(request))
