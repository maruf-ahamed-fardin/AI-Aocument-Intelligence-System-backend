"""Stdlib-only authentication, HS256 JWT sessions, RBAC, audit logging, and approval rules."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from decimal import Decimal

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import ApprovalRule, AuditLog, User

VALID_ROLES = ("admin", "accountant", "viewer")
SESSION_COOKIE = "docdesk_session"
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(txt: str) -> bytes:
    pad = "=" * ((4 - len(txt) % 4) % 4)
    return base64.urlsafe_b64decode(txt + pad)


def slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "workspace").lower()).strip("-")[:60] or "workspace"
    return base


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_DKLEN)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64url_encode(salt)}${_b64url_encode(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = _b64url_decode(salt_b64)
        expected = _b64url_decode(hash_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def create_access_token(user: User) -> str:
    s = get_settings()
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": user.id,
        "wid": user.workspace_id,
        "email": user.email,
        "role": user.role,
        "iat": now,
        "exp": now + max(1, s.auth_token_expire_hours) * 3600,
    }
    h_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(s.auth_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url_encode(sig)}"


def decode_access_token(token: str) -> dict | None:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        h_b64, p_b64, sig_b64 = parts
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        expected_sig = hmac.new(
            get_settings().auth_secret.encode("utf-8"), signing_input, hashlib.sha256
        ).digest()
        if not hmac.compare_digest(_b64url_decode(sig_b64), expected_sig):
            return None
        payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def auth_is_enforced(db: Session) -> bool:
    if get_settings().auth_required:
        return True
    return (db.scalar(select(func.count()).select_from(User)) or 0) > 0


def _extract_token(request: Request, authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        tok = authorization[7:].strip()
        if tok:
            return tok
    cookie_tok = request.cookies.get(SESSION_COOKIE)
    return cookie_tok.strip() if cookie_tok else None


def get_optional_user(
    request: Request,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User | None:
    token = _extract_token(request, authorization)
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload or not payload.get("sub"):
        return None
    user = db.get(User, str(payload["sub"]))
    if user is None or not user.is_active:
        return None
    return user


def require_auth(
    request: Request,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User | None:
    user = get_optional_user(request, authorization, db)
    if user is None and auth_is_enforced(db):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required. Please sign in.")
    request.state.user = user
    return user


def require_roles(*roles: str):
    def _checker(user: User | None = Depends(require_auth)) -> User | None:
        if user is not None and user.role not in roles:
            allowed = " or ".join(roles)
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Permission denied: requires {allowed} role (your role is '{user.role}').",
            )
        return user

    return _checker


def record_audit(
    db: Session,
    user: User | None,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    detail: str | None = None,
    workspace_id: str | None = None,
) -> None:
    db.add(
        AuditLog(
            workspace_id=workspace_id or (user.workspace_id if user else None),
            user_id=user.id if user else None,
            user_email=user.email if user else None,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail,
        )
    )


def evaluate_approval_rule(
    db: Session,
    workspace_id: str | None,
    total: Decimal | None,
    currency: str | None,
    issue_count: int,
) -> dict:
    """Evaluate active approval threshold rules for an invoice total & currency."""
    cur = (currency or "").upper().strip()
    stmt = select(ApprovalRule).where(ApprovalRule.enabled.is_(True))
    if workspace_id:
        stmt = stmt.where(ApprovalRule.workspace_id == workspace_id)
    rules = list(db.scalars(stmt).all())
    if not rules:
        return {"auto_approve": False, "requires_admin": False, "admin_threshold": None, "currency": cur or None}

    rule = next((r for r in rules if cur and r.currency.upper() == cur), None)
    if rule is None:
        rule = next((r for r in rules if r.currency == "*"), None)
    if rule is None:
        return {"auto_approve": False, "requires_admin": False, "admin_threshold": None, "currency": cur or None}

    amt = Decimal(str(total)) if total is not None else None
    auto_approve = False
    if amt is not None and rule.auto_approve_max_amount is not None:
        issues_ok = (issue_count == 0) if rule.require_zero_issues else True
        if issues_ok and amt <= Decimal(str(rule.auto_approve_max_amount)):
            auto_approve = True

    requires_admin = False
    threshold: Decimal | None = None
    if amt is not None and rule.require_admin_above is not None:
        threshold = Decimal(str(rule.require_admin_above)).quantize(Decimal("0.01"))
        if amt > threshold:
            requires_admin = True

    return {
        "auto_approve": auto_approve,
        "requires_admin": requires_admin,
        "admin_threshold": threshold,
        "currency": rule.currency if rule.currency != "*" else (cur or ""),
    }
