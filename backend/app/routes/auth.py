import uuid
import hmac
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from ..config import settings
from ..db import db_session, utcnow_iso, write_audit
from ..security import (
    create_access_token,
    get_current_user,
    hash_password,
    require_role,
    verify_password,
    needs_password_rehash,
)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class SetupAdminRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    name: str = Field(..., min_length=2, max_length=100)
    password: str = Field(..., min_length=12, max_length=128)
    bootstrap_token: str = ""


class LoginRequest(BaseModel):
    email: str
    password: str


class CreateUserRequest(BaseModel):
    email: str = Field(..., min_length=5)
    name: str = Field(..., min_length=2, max_length=100)
    password: str = Field(..., min_length=12, max_length=128)
    role: str = Field(..., pattern="^(admin|blood_bank|coordinator)$")
    blood_bank_id: Optional[str] = None


@router.get("/setup-status")
def setup_status():
    with db_session() as conn:
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        return {"needs_setup": count == 0}


@router.post("/setup", status_code=201)
def setup_first_admin(body: SetupAdminRequest):
    if settings.env == "production" and not hmac.compare_digest(body.bootstrap_token, settings.bootstrap_token):
        raise HTTPException(status_code=403, detail="Invalid first-admin bootstrap token")
    email = body.email.strip().lower()
    now = utcnow_iso()
    with db_session() as conn:
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if count > 0:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Initial admin setup is already complete",
            )
        user_id = f"USR-{uuid.uuid4().hex[:8].upper()}"
        conn.execute(
            """
            INSERT INTO users (id, email, name, role, blood_bank_id, password_hash, created_at)
            VALUES (?, ?, ?, 'admin', NULL, ?, ?)
            """,
            (user_id, email, body.name.strip(), hash_password(body.password), now),
        )
        write_audit(conn, "system", user_id, "FIRST_ADMIN_SETUP", "user", user_id, {"email": email})
        token = create_access_token(
            {"sub": user_id, "email": email, "name": body.name.strip(), "role": "admin", "blood_bank_id": None}
        )
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": {"id": user_id, "email": email, "name": body.name.strip(), "role": "admin", "blood_bank_id": None},
        }


@router.post("/login")
def login(body: LoginRequest):
    with db_session() as conn:
        user = conn.execute(
            "SELECT id, email, name, role, blood_bank_id, password_hash FROM users WHERE email = ?",
            (body.email.strip().lower(),),
        ).fetchone()
        if not user or not verify_password(body.password, user["password_hash"]):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password",
            )
        if needs_password_rehash(user["password_hash"]):
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(body.password), user["id"]))
        token = create_access_token(
            {
                "sub": user["id"],
                "email": user["email"],
                "name": user["name"],
                "role": user["role"],
                "blood_bank_id": user["blood_bank_id"],
            }
        )
        write_audit(conn, "user", user["id"], "LOGIN", "user", user["id"], {"role": user["role"]})
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": {
                "id": user["id"],
                "email": user["email"],
                "name": user["name"],
                "role": user["role"],
                "blood_bank_id": user["blood_bank_id"],
            },
        }


@router.get("/users")
def list_users(user=Depends(require_role("admin"))):
    with db_session() as conn:
        rows = conn.execute(
            "SELECT id, email, name, role, blood_bank_id, created_at FROM users ORDER BY created_at DESC"
        ).fetchall()
        return {"users": [dict(r) for r in rows]}


@router.post("/users", status_code=201)
def create_user(body: CreateUserRequest, user=Depends(require_role("admin"))):
    email = body.email.strip().lower()
    now = utcnow_iso()
    user_id = f"USR-{uuid.uuid4().hex[:8].upper()}"
    with db_session() as conn:
        if body.role == "blood_bank":
            if not body.blood_bank_id or not conn.execute("SELECT id FROM blood_banks WHERE id = ? AND status = 'active'", (body.blood_bank_id,)).fetchone():
                raise HTTPException(status_code=400, detail="A valid active blood_bank_id is required for blood-bank staff")
        elif body.blood_bank_id:
            raise HTTPException(status_code=400, detail="Only blood-bank staff can be linked to a blood bank")
        if conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
            raise HTTPException(status_code=409, detail="User with this email already exists")
        conn.execute(
            """
            INSERT INTO users (id, email, name, role, blood_bank_id, password_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, email, body.name.strip(), body.role, body.blood_bank_id or None, hash_password(body.password), now),
        )
        write_audit(conn, "user", user["sub"], "CREATE_USER", "user", user_id, {"role": body.role, "email": email})
        return {"id": user_id, "email": email, "role": body.role}


@router.get("/me")
def me(user=Depends(get_current_user)):
    return {"user": user}