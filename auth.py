import os
import re
import hashlib
import hmac
import secrets
from datetime import datetime

import pymysql
import resend
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, Header


auth_router = APIRouter(prefix="/auth", tags=["Authentication"])

SESSION_DAYS = 30
ACTIVATION_DAYS = 7
ACTIVATION_SESSION_MINUTES = 10
OTP_MINUTES = 5
MAX_OTP_ATTEMPTS = 5


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class AccountActivationRequest(BaseModel):
    activation_code: str
    email: str


class VerifyActivationRequest(BaseModel):
    activation_session_id: int
    otp: str


class LoginRequest(BaseModel):
    email: str


class VerifyLoginRequest(BaseModel):
    email: str
    otp: str


# ---------------------------------------------------------------------------
# Database / security helpers
# ---------------------------------------------------------------------------

def get_auth_conn():
    required = ("MYSQLHOST", "MYSQLUSER", "MYSQLPASSWORD", "MYSQLDATABASE")
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        raise RuntimeError("Database configuration is incomplete")

    return pymysql.connect(
        host=os.getenv("MYSQLHOST"),
        user=os.getenv("MYSQLUSER"),
        password=os.getenv("MYSQLPASSWORD"),
        database=os.getenv("MYSQLDATABASE"),
        port=int(os.getenv("MYSQLPORT", "3306")),
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        charset="utf8mb4",
    )


def normalize_email(email: str) -> str:
    value = str(email).strip().lower()

    # Basic syntax validation without the optional email-validator package.
    # This avoids requiring pydantic[email] in the Railway environment.
    if (
        len(value) > 254
        or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value)
    ):
        raise HTTPException(status_code=422, detail="Invalid email address")

    return value


def generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_secret(value: str) -> str:
    secret = os.getenv("OTP_SECRET")
    if not secret:
        raise RuntimeError("OTP_SECRET is not configured")

    return hmac.new(
        secret.encode("utf-8"),
        value.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
