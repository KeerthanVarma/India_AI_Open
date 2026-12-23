import base64
import hashlib
import hmac
import json
import time
from uuid import uuid4

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import JWT_SECRET
from app.db import get_db
from app.models import User


bearer = HTTPBearer(auto_error=False)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def issue_token(user: User) -> str:
    now = int(time.time())
    header = _b64(b'{"alg":"HS256","typ":"JWT"}')
    payload = _b64(
        json.dumps(
            {
                "sub": user.id,
                "role": user.role,
                "ver": user.token_version,
                "iat": now,
                "exp": now + 60 * 60 * 24 * 7,
            },
            separators=(",", ":"),
        ).encode()
    )
    signing_input = f"{header}.{payload}".encode()
    signature = hmac.new(JWT_SECRET.encode(), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64(signature)}"


def _decode_token(token: str) -> dict:
    try:
        header, payload, signature = token.split(".")
        expected = hmac.new(
            JWT_SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256
        ).digest()
        supplied = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
        if not hmac.compare_digest(expected, supplied):
            raise ValueError("invalid signature")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if claims.get("exp", 0) <= int(time.time()):
            raise ValueError("expired token")
        return claims
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail={"code": "invalid_token", "message": "Invalid or expired bearer token"}) from exc


def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail={"code": "authentication_required", "message": "Bearer token required"})
    claims = _decode_token(credentials.credentials)
    user = db.get(User, claims.get("sub"))
    if (
        user is None
        or claims.get("role") != user.role
        or claims.get("ver") != user.token_version
    ):
        raise HTTPException(status_code=401, detail={"code": "invalid_token", "message": "Invalid or expired bearer token"})
    return user


def require_roles(*roles: str):
    def dependency(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Role is not allowed"})
        return user

    return dependency


def new_user(role: str, latitude=None, longitude=None, capacity=1) -> User:
    from app.models import utcnow
    from app.geo import geohash_encode

    return User(
        id=str(uuid4()),
        role=role,
        latitude=latitude,
        longitude=longitude,
        location_cell=(
            geohash_encode(float(latitude), float(longitude))
            if latitude is not None and longitude is not None
            else None
        ),
        capacity=capacity,
        last_seen_at=utcnow() if role == "rider" and latitude is not None else None,
    )
