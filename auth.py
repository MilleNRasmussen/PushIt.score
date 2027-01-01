import os
import re
import hashlib
import hmac
import secrets
import logging
from datetime import datetime 
from urllib.parse import quote

import pymysql
import resend
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, Header


auth_router = APIRouter(prefix="/auth", tags=["Authentication"])
logger = logging.getLogger(__name__)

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


class RegisterRequest(BaseModel):
    name: str
    email: str


class VerifyRegistrationRequest(BaseModel):
    email: str
    otp: str

class ChangeEmailRequest(BaseModel):
    email: str


class VerifyEmailChangeRequest(BaseModel):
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
    return str(email).strip().lower()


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


def verify_secret(value: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_secret(value), stored_hash)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_otp_format(otp: str):
    if not re.fullmatch(r"\d{6}", str(otp or "")):
        raise HTTPException(status_code=400, detail="Invalid or expired code")


def create_session_in_transaction(cur, user_account_id: int):
    """Create a session inside the caller's current transaction."""
    token = secrets.token_urlsafe(48)
    cur.execute(
        """
        INSERT INTO UserSessions (UserAccountID, TokenHash, ExpiresAt)
        VALUES (%s, %s, DATE_ADD(UTC_TIMESTAMP(), INTERVAL 30 DAY))
        """,
        (user_account_id, hash_session_token(token)),
    )
    return token


def get_bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Not authenticated")

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Invalid authorization header")

    return token.strip()





def get_current_user(authorization: str | None):
    token = get_bearer_token(authorization)
    token_hash = hash_session_token(token)

    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    ua.UserID,
                    ua.ID AS UserAccountID,
                    ua.GlobalRole,
                    ue.Email
                FROM UserSessions us
                JOIN UserAccounts ua ON ua.ID = us.UserAccountID
                LEFT JOIN UserEmails ue
                    ON ue.UserAccountID = ua.ID
                   AND ue.IsPrimary = TRUE
                   AND ue.IsVerified = TRUE
                WHERE us.TokenHash = %s
                  AND us.RevokedAt IS NULL
                  AND us.ExpiresAt > UTC_TIMESTAMP()
                  AND ua.IsActive = TRUE
                LIMIT 1
                """,
                (token_hash,),
            )

            session = cur.fetchone()

            if not session:
                raise HTTPException(
                    status_code=401,
                    detail="Session is invalid or expired"
                )

            # Hent brugerens organisationer og roller
            cur.execute(
                """
                SELECT
                    ucr.ClubID AS club_id,
                    c.ClubName AS club_name,
                    ucr.Role AS role
                FROM UserClubRoles ucr
                JOIN Clubs c
                    ON c.ID = ucr.ClubID
                WHERE ucr.UserID = %s
                  AND ucr.IsActive = TRUE
                  AND c.IsActive = TRUE
                """,
                (session["UserID"],),
            )

            clubs = cur.fetchall()

            return {
                "user_id": session["UserID"],
                "user_account_id": session["UserAccountID"],
                "email": session["Email"],
                "global_role": session["GlobalRole"],
                "clubs": clubs,
            }

    finally:
        if conn:
            conn.close()










def require_super_admin(authorization: str | None):
    """Require the SUPER_ADMIN global role."""
    user = get_current_user(authorization)

    if user["global_role"] != "SUPER_ADMIN":
        raise HTTPException(
            status_code=403,
            detail="Super administrator access required"
        )

    return user


def require_club_admin(
    authorization: str | None,
    club_id: int
):
    """Require SUPER_ADMIN or CLUB_ADMIN access to the specified club."""
    user = get_current_user(authorization)

    if user["global_role"] == "SUPER_ADMIN":
        return user

    for club in user["clubs"]:
        if (
            club["club_id"] == club_id
            and club["role"] == "CLUB_ADMIN"
        ):
            return user

    raise HTTPException(
        status_code=403,
        detail="You do not have administrator access to this club"
    )






def authorize_target_email_change(cur, actor: dict, target_user_id: int):
    """Return the active target account after checking email-change rights."""
    cur.execute(
        """
        SELECT ua.ID AS UserAccountID
        FROM Users u
        JOIN UserAccounts ua ON ua.UserID = u.ID
        WHERE u.ID = %s
          AND ua.IsActive = TRUE
        LIMIT 1
        """,
        (target_user_id,),
    )
    target = cur.fetchone()

    if not target:
        raise HTTPException(
            status_code=404,
            detail="Player or active account not found",
        )

    # A user may always manage their own email.
    if target_user_id == actor["user_id"]:
        return target

    if actor["global_role"] == "SUPER_ADMIN":
        return target

    # Administratorens organisations-ID'er.
    admin_club_ids = {
        club["club_id"]
        for club in actor["clubs"]
        if club["role"] == "CLUB_ADMIN"
        and club["club_id"] is not None
    }

    if not admin_club_ids:
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to change this player's email",
        )

    # PlayerGroups.ClubID er CustomerClub.ID (QR-ID).
    # Oversæt derfor til Clubs.ID via CustomerClub.ClubID.
    cur.execute(
        """
        SELECT DISTINCT cc.ClubID
        FROM PlayerGroupMembers pgm
        JOIN PlayerGroups pg
            ON pg.ID = pgm.GroupID
        JOIN CustomerClub cc
            ON cc.ID = pg.ClubID
        WHERE pgm.PlayerID = %s
          AND pg.ClubID IS NOT NULL
        """,
        (target_user_id,),
    )

    target_club_ids = {
        row["ClubID"]
        for row in cur.fetchall()
        if row["ClubID"] is not None
    }

    if not admin_club_ids.intersection(target_club_ids):
        raise HTTPException(
            status_code=403,
            detail="You can only change email addresses for players in your own club",
        )

    return target








def enforce_otp_rate_limit(cur, user_account_id: int, user_email_id: int, purpose: str):
    """Limits: 1/minute, 3/15 minutes and 10/hour, per email and purpose."""
    limits = ((60, 1), (900, 3), (3600, 10))

    for seconds, maximum in limits:
        cur.execute(
            """
            SELECT COUNT(*) AS Total
            FROM LoginOTP
            WHERE UserAccountID = %s
              AND UserEmailID = %s
              AND Purpose = %s
              AND CreatedAt >= DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND)
            """,
            (user_account_id, user_email_id, purpose, seconds),
        )
        row = cur.fetchone()
        if row and row["Total"] >= maximum:
            raise HTTPException(
                status_code=429,
                detail="Too many code requests. Please try again later.",
            )


def create_and_send_otp(
    user_account_id: int,
    user_email_id: int,
    purpose: str,
    email_address: str,
):
    """Persist an OTP, send it, and invalidate it if the provider rejects it."""
    otp = generate_otp()
    otp_hash = hash_secret(otp)

    otp_minutes = (
    24 * 60
    if purpose in ("VERIFY_EMAIL", "CHANGE_EMAIL")
    else 5
    )
    conn = None
    otp_id = None

    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s AND IsActive = TRUE
                FOR UPDATE
                """,
                (user_account_id,),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=403, detail="Account is not active")

            cur.execute(
                """
                SELECT ID, IsVerified
                FROM UserEmails
                WHERE ID = %s AND UserAccountID = %s
                FOR UPDATE
                """,
                (user_email_id, user_account_id),
            )
            email_row = cur.fetchone()
            if not email_row:
                raise HTTPException(status_code=400, detail="Email address not found")

            if purpose == "VERIFY_EMAIL" and email_row["IsVerified"]:
                raise HTTPException(status_code=400, detail="Email is already verified")
            if purpose == "LOGIN" and not email_row["IsVerified"]:
                raise HTTPException(status_code=400, detail="Email address is not verified")

            enforce_otp_rate_limit(cur, user_account_id, user_email_id, purpose)

            cur.execute(
                """
                UPDATE LoginOTP
                SET UsedAt = UTC_TIMESTAMP()
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = %s
                  AND UsedAt IS NULL
                """,
                (user_account_id, user_email_id, purpose),
            )


            cur.execute(
                """
                INSERT INTO LoginOTP
                    (UserAccountID, UserEmailID, OTPHash, Purpose, ExpiresAt)
                VALUES
                    (%s, %s, %s, %s,
                     DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s MINUTE))
                """,
                (user_account_id, user_email_id, otp_hash, purpose, otp_minutes),
            )

            
            otp_id = cur.lastrowid

        conn.commit()

    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()

    api_key = os.getenv("RESEND_API_KEY")
    if not api_key:
        invalidate_otp(otp_id)
        raise HTTPException(status_code=503, detail="Email service is not configured")

    resend.api_key = api_key

    if purpose == "VERIFY_EMAIL":
        subject = "Bekræft din PushIT-konto"
        heading = "Bekræft din PushIT-konto"
        intro = "Indtast denne kode for at bekræfte din e-mailadresse:"
    elif purpose == "CHANGE_EMAIL":
        subject = "Bekræft din nye e-mailadresse"
        heading = "Bekræft din nye e-mailadresse"
        intro = "Indtast denne kode for at bekræfte ændringen af din e-mailadresse:"
    else:
        subject = "Din login-kode til PushIT"
        heading = "Log ind på PushIT"
        intro = "Indtast denne kode for at logge ind:"






    
    verification_link = ""

    if purpose in ("VERIFY_EMAIL", "CHANGE_EMAIL"):
        frontend_url = os.getenv(
            "FRONTEND_URL",
            "https://pushit.games"
        ).rstrip("/")

        verification_link = (
            f'{frontend_url}/verify-email-change'
            f'?email={quote(email_address)}'
        )

    verification_button = ""

    if verification_link:
        verification_button = (
            f'<p><a href="{verification_link}">'
            'Klik her for at bekræfte din nye e-mailadresse</a></p>'
        )
    

    try:
        result = resend.Emails.send(
            {
                "from": "PushIT <login@pushit.games>",
                "to": [email_address],
                "subject": subject,
                "html": f"""
                
                    <div style="font-family:Arial,sans-serif;max-width:520px">
                        <h2>{heading}</h2>
                        <p>{intro}</p>
                        <h1 style="letter-spacing:8px">{otp}</h1>
                        {verification_button}
                        
                        <p> Koden udløber om {
                                f"{otp_minutes // 60} timer"
                                if otp_minutes >= 60
                                else f"{otp_minutes} minutter"
                            }.
                        </p>
                        <p>Hvis du ikke har bedt om en kode, kan du ignorere denne mail.</p>
                    </div>
                """,
            }
        )
        return result
    except Exception as exc:
        # Log provider details for Railway diagnostics, but never log the OTP,
        # API key, or recipient email address.
        logger.exception(
            "Resend email send failed (purpose=%s, error_type=%s, error=%s)",
            purpose,
            type(exc).__name__,
            str(exc),
        )
        invalidate_otp(otp_id)
        raise HTTPException(
            status_code=503,
            detail="Could not send verification email",
        ) from exc


def invalidate_otp(otp_id: int | None):
    if not otp_id:
        return
    conn = None
    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE LoginOTP
                SET UsedAt = UTC_TIMESTAMP()
                WHERE ID = %s AND UsedAt IS NULL
                """,
                (otp_id,),
            )
        conn.commit()
    except Exception:
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()


def issue_activation_code(user_account_id: int) -> str:
    code = secrets.token_urlsafe(18)
    code_hash = hash_secret(code)
    conn = None

    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            # Lock account to serialize simultaneous code issuance.
            cur.execute(
                """
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s AND IsActive = TRUE
                FOR UPDATE
                """,
                (user_account_id,),
            )
            if not cur.fetchone():
                raise ValueError("User account not found or inactive")

            cur.execute(
                """
                UPDATE UserActivationCodes
                SET UsedAt = UTC_TIMESTAMP()
                WHERE UserAccountID = %s AND UsedAt IS NULL
                """,
                (user_account_id,),
            )
            cur.execute(
                """
                INSERT INTO UserActivationCodes (UserAccountID, CodeHash, ExpiresAt)
                VALUES (%s, %s, DATE_ADD(UTC_TIMESTAMP(), INTERVAL 7 DAY))
                """,
                (user_account_id, code_hash),
            )
        conn.commit()
        return code
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()


def get_verified_email_by_address(cur, email: str):
    cur.execute(
        """
        SELECT
            ue.ID AS UserEmailID,
            ue.UserAccountID,
            ue.Email
        FROM UserEmails ue
        JOIN UserAccounts ua ON ua.ID = ue.UserAccountID
        WHERE LOWER(ue.Email) = %s
          AND ue.IsVerified = TRUE
          AND ua.IsActive = TRUE
        LIMIT 1
        """,
        (normalize_email(email),),
    )
    return cur.fetchone()


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------

@auth_router.get("/status")
def auth_status():
    return {"status": "ok", "message": "Authentication router is working"}


@auth_router.get("/db-status")
def auth_db_status():
    conn = None
    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return {"status": "ok", "message": "Authentication database connection is working"}
    except Exception:
        raise HTTPException(status_code=503, detail="Authentication database connection failed")
    finally:
        if conn:
            conn.close()


# ---------------------------------------------------------------------------
# Admin: issue activation code
# ---------------------------------------------------------------------------

@auth_router.post("/admin/activation-code")
def admin_issue_activation_code(
    user_account_id: int,
    x_admin_key: str | None = Header(default=None),
):
    admin_key = os.getenv("PUSHIT_ADMIN_KEY")
    if not admin_key:
        raise HTTPException(status_code=500, detail="Admin key is not configured")

    if not x_admin_key or not hmac.compare_digest(x_admin_key, admin_key):
        raise HTTPException(status_code=403, detail="Unauthorized")

    try:
        code = issue_activation_code(user_account_id)
        return {
            "status": "ok",
            "activation_code": code,
            "expires_in_days": ACTIVATION_DAYS,
        }
    except ValueError:
        raise HTTPException(status_code=404, detail="User account not found or inactive")


# ---------------------------------------------------------------------------
# Activation: request email verification code
# ---------------------------------------------------------------------------

@auth_router.post("/activate/request")
def request_account_activation(data: AccountActivationRequest):
    conn = None
    try:
        email = normalize_email(data.email)
        activation_hash = hash_secret(data.activation_code)

        conn = get_auth_conn()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ID, UserAccountID
                FROM UserActivationCodes
                WHERE CodeHash = %s
                  AND UsedAt IS NULL
                  AND ExpiresAt > UTC_TIMESTAMP()
                FOR UPDATE
                """,
                (activation_hash,),
            )
            activation = cur.fetchone()
            if not activation:
                raise HTTPException(status_code=400, detail="Invalid or expired activation code")

            account_id = activation["UserAccountID"]

            cur.execute(
                """
                SELECT ID, UserAccountID, IsVerified, EmailType
                FROM UserEmails
                WHERE Email = %s
                FOR UPDATE
                """,
                (email,),
            )
            existing_email = cur.fetchone()

            if existing_email:
                if existing_email["UserAccountID"] != account_id:
                    raise HTTPException(status_code=400, detail="Email already belongs to another account")
                if existing_email["IsVerified"]:
                    raise HTTPException(status_code=400, detail="Email is already verified")

            cur.execute(
                """
                SELECT ID, IsVerified
                FROM UserEmails
                WHERE UserAccountID = %s AND EmailType = 'PERSONAL'
                FOR UPDATE
                """,
                (account_id,),
            )
            personal_email = cur.fetchone()

            if personal_email and personal_email["IsVerified"]:
                raise HTTPException(status_code=400, detail="Verified personal email already exists")

            if personal_email and (
                not existing_email or personal_email["ID"] != existing_email["ID"]
            ):
                cur.execute("DELETE FROM UserEmails WHERE ID = %s", (personal_email["ID"],))

            if existing_email:
                email_id = existing_email["ID"]
                cur.execute(
                    """
                    UPDATE UserEmails
                    SET EmailType = 'PERSONAL', IsPrimary = FALSE
                    WHERE ID = %s
                    """,
                    (email_id,),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO UserEmails
                        (UserAccountID, Email, EmailType, IsVerified, IsPrimary)
                    VALUES (%s, %s, 'PERSONAL', FALSE, FALSE)
                    """,
                    (account_id, email),
                )
                email_id = cur.lastrowid

            # Maintain one primary email for the account.
            cur.execute(
                "UPDATE UserEmails SET IsPrimary = FALSE WHERE UserAccountID = %s",
                (account_id,),
            )
            cur.execute(
                "UPDATE UserEmails SET IsPrimary = TRUE WHERE ID = %s",
                (email_id,),
            )

            cur.execute(
                """
                UPDATE UserActivationSessions
                SET ExpiresAt = UTC_TIMESTAMP()
                WHERE ActivationCodeID = %s
                  AND CompletedAt IS NULL
                  AND ExpiresAt > UTC_TIMESTAMP()
                """,
                (activation["ID"],),
            )

            cur.execute(
                """
                INSERT INTO UserActivationSessions
                    (UserAccountID, UserEmailID, ActivationCodeID, ExpiresAt)
                VALUES
                    (%s, %s, %s,
                     DATE_ADD(UTC_TIMESTAMP(), INTERVAL 10 MINUTE))
                """,
                (account_id, email_id, activation["ID"]),
            )
            activation_session_id = cur.lastrowid

        conn.commit()

        send_email_verification_otp(account_id, email_id, email)

        return {
            "status": "ok",
            "message": "Verification code sent",
            "activation_session_id": activation_session_id,
            "expires_in_minutes": ACTIVATION_SESSION_MINUTES,
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception:
        if conn:
            conn.rollback()
        raise HTTPException(status_code=500, detail="Could not start account activation")
    finally:
        if conn:
            conn.close()


def send_email_verification_otp(user_account_id: int, user_email_id: int, email: str | None = None):
    conn = None
    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT Email
                FROM UserEmails
                WHERE ID = %s AND UserAccountID = %s AND IsVerified = FALSE
                """,
                (user_email_id, user_account_id),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=400, detail="Unverified email not found")
            target_email = row["Email"]
    finally:
        if conn:
            conn.close()

    return create_and_send_otp(
        user_account_id, user_email_id, "VERIFY_EMAIL", target_email
    )




@auth_router.post("/register/request")
def request_public_registration(data: RegisterRequest):
    name = str(data.name or "").strip()
    email = normalize_email(data.email)

    if not name or len(name) > 100:
        raise HTTPException(status_code=400, detail="Invalid name")

    if not email or len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(status_code=400, detail="Invalid email address")

    conn = None
    account_id = None
    email_id = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            # Check whether this email is already registered.
            cur.execute(
                """
                SELECT
                    ue.ID AS UserEmailID,
                    ue.UserAccountID,
                    ue.IsVerified,
                    ua.IsActive
                FROM UserEmails ue
                JOIN UserAccounts ua ON ua.ID = ue.UserAccountID
                WHERE LOWER(ue.Email) = %s
                FOR UPDATE
                """,
                (email,),
            )
            existing_email = cur.fetchone()

            if existing_email:
                if existing_email["IsVerified"]:
                    raise HTTPException(
                        status_code=409,
                        detail="Email is already registered"
                    )

                account_id = existing_email["UserAccountID"]
                email_id = existing_email["UserEmailID"]

                if not existing_email["IsActive"]:
                    raise HTTPException(
                        status_code=403,
                        detail="Account is inactive"
                    )

            else:
                # Reuse an existing player if the legacy email matches
                # and the player does not already have an account.
                cur.execute(
                    """
                    SELECT
                        u.ID,
                        ua.ID AS UserAccountID
                    FROM Users u
                    LEFT JOIN UserAccounts ua ON ua.UserID = u.ID
                    WHERE LOWER(u.Email) = %s
                    LIMIT 1
                    FOR UPDATE
                    """,
                    (email,),
                )
                existing_player = cur.fetchone()

                if existing_player and existing_player["UserAccountID"]:
                    raise HTTPException(
                        status_code=409,
                        detail="An account already exists for this player"
                    )

                if existing_player:
                    user_id = existing_player["ID"]
                else:
                    cur.execute(
                        """
                        INSERT INTO Users (Navn, Timestamp)
                        VALUES (%s, UTC_TIMESTAMP())
                        """,
                        (name,),
                    )
                    user_id = cur.lastrowid

                # Public registrations always receive the USER role.
                cur.execute(
                    """
                    INSERT INTO UserAccounts (UserID, GlobalRole)
                    VALUES (%s, 'USER')
                    """,
                    (user_id,),
                )
                account_id = cur.lastrowid

                cur.execute(
                    """
                    INSERT INTO UserEmails
                        (UserAccountID, Email, EmailType, IsVerified, IsPrimary)
                    VALUES (%s, %s, 'PERSONAL', FALSE, TRUE)
                    """,
                    (account_id, email),
                )
                email_id = cur.lastrowid

            # Ensure every registered player has a global Elo rating.
            # INSERT IGNORE preserves an existing rating.
            cur.execute(
                """
                INSERT IGNORE INTO PlayerRatingCurrent
                    (PlayerID, GroupID, Rating, MatchesPlayed, ScopeType, MatchTypeID)
                SELECT
                    UserID, 0, 1500.00, 0, 'GLOBAL', 0
                FROM UserAccounts
                WHERE ID = %s
                """,
                (account_id,),
            )

        conn.commit()

        # Send OTP using the existing verification system.
        create_and_send_otp(
            account_id,
            email_id,
            "VERIFY_EMAIL",
            email,
        )

        return {
            "status": "ok",
            "message": "Verification code sent",
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise

    except Exception:
        if conn:
            conn.rollback()
        logger.exception("Could not start public registration")
        raise HTTPException(
            status_code=500,
            detail="Could not start registration"
        )

    finally:
        if conn:
            conn.close()





















# ---------------------------------------------------------------------------
# Public registration: verify email and create login session
# ---------------------------------------------------------------------------

@auth_router.post("/register/verify")
def verify_public_registration(data: VerifyRegistrationRequest):
    validate_otp_format(data.otp)
    email = normalize_email(data.email)
    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            # Find the pending registration.
            cur.execute(
                """
                SELECT
                    ue.ID AS UserEmailID,
                    ue.UserAccountID
                FROM UserEmails ue
                JOIN UserAccounts ua ON ua.ID = ue.UserAccountID
                WHERE LOWER(ue.Email) = %s
                  AND ue.IsVerified = FALSE
                  AND ua.IsActive = TRUE
                LIMIT 1
                FOR UPDATE
                """,
                (email,),
            )
            record = cur.fetchone()

            if not record:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            account_id = record["UserAccountID"]
            email_id = record["UserEmailID"]

            # Lock the account.
            cur.execute(
                """
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s AND IsActive = TRUE
                FOR UPDATE
                """,
                (account_id,),
            )

            if not cur.fetchone():
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            # Find the latest unused verification OTP.
            cur.execute(
                """
                SELECT ID, OTPHash, Attempts,
                       (ExpiresAt > UTC_TIMESTAMP()) AS IsValidTime
                FROM LoginOTP
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = 'VERIFY_EMAIL'
                  AND UsedAt IS NULL
                ORDER BY CreatedAt DESC
                LIMIT 1
                FOR UPDATE
                """,
                (account_id, email_id),
            )
            otp_row = cur.fetchone()

            if (
                not otp_row
                or not otp_row["IsValidTime"]
                or otp_row["Attempts"] >= MAX_OTP_ATTEMPTS
            ):
                if otp_row:
                    cur.execute(
                        """
                        UPDATE LoginOTP
                        SET UsedAt = UTC_TIMESTAMP()
                        WHERE ID = %s
                        """,
                        (otp_row["ID"],),
                    )

                conn.commit()
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            # Count this verification attempt.
            cur.execute(
                """
                UPDATE LoginOTP
                SET Attempts = Attempts + 1
                WHERE ID = %s
                """,
                (otp_row["ID"],),
            )

            if not verify_secret(data.otp, otp_row["OTPHash"]):
                cur.execute(
                    """
                    UPDATE LoginOTP
                    SET UsedAt = CASE
                        WHEN Attempts + 1 >= %s
                        THEN UTC_TIMESTAMP()
                        ELSE UsedAt
                    END
                    WHERE ID = %s
                    """,
                    (MAX_OTP_ATTEMPTS, otp_row["ID"]),
                )

                conn.commit()
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            # Verify the email and make it the primary login address.
            cur.execute(
                """
                UPDATE UserEmails
                SET IsVerified = TRUE,
                    IsPrimary = TRUE,
                    VerifiedAt = UTC_TIMESTAMP()
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND IsVerified = FALSE
                """,
                (email_id, account_id),
            )

            if cur.rowcount != 1:
                raise HTTPException(
                    status_code=400,
                    detail="Email could not be verified"
                )

            cur.execute(
                """
                UPDATE UserEmails
                SET IsPrimary = FALSE
                WHERE UserAccountID = %s
                  AND ID != %s
                """,
                (account_id, email_id),
            )

            # Consume the OTP.
            cur.execute(
                """
                UPDATE LoginOTP
                SET UsedAt = UTC_TIMESTAMP()
                WHERE ID = %s
                """,
                (otp_row["ID"],),
            )

            # Automatically create a login session.
            access_token = create_session_in_transaction(cur, account_id)

            cur.execute(
                """
                SELECT UserID
                FROM UserAccounts
                WHERE ID = %s
                """,
                (account_id,),
            )
            account = cur.fetchone()

        conn.commit()

        return {
            "status": "ok",
            "message": "Registration completed",
            "user_id": account["UserID"],
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": SESSION_DAYS * 24 * 60 * 60,
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise

    except Exception:
        if conn:
            conn.rollback()

        logger.exception("Could not verify public registration")

        raise HTTPException(
            status_code=500,
            detail="Could not complete registration"
        )

    finally:
        if conn:
            conn.close()






# ---------------------------------------------------------------------------
# Activation: verify email OTP and automatically create login session
# ---------------------------------------------------------------------------

@auth_router.post("/activate/verify")
def verify_account_activation(data: VerifyActivationRequest):
    validate_otp_format(data.otp)
    conn = None

    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ActivationCodeID, UserAccountID, UserEmailID
                FROM UserActivationSessions
                WHERE ID = %s
                  AND CompletedAt IS NULL
                  AND ExpiresAt > UTC_TIMESTAMP()
                """,
                (data.activation_session_id,),
            )
            activation_ref = cur.fetchone()
            if not activation_ref:
                raise HTTPException(status_code=400, detail="Activation session expired or invalid")

            # Always lock the activation code first to serialize activation requests.
            cur.execute(
                """
                SELECT ID
                FROM UserActivationCodes
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND UsedAt IS NULL
                  AND ExpiresAt > UTC_TIMESTAMP()
                FOR UPDATE
                """,
                (activation_ref["ActivationCodeID"], activation_ref["UserAccountID"]),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=400, detail="Activation code is invalid or expired")

            cur.execute(
                """
                SELECT ID, UserAccountID, UserEmailID, ActivationCodeID
                FROM UserActivationSessions
                WHERE ID = %s
                  AND ActivationCodeID = %s
                  AND CompletedAt IS NULL
                  AND ExpiresAt > UTC_TIMESTAMP()
                FOR UPDATE
                """,
                (data.activation_session_id, activation_ref["ActivationCodeID"]),
            )
            activation_session = cur.fetchone()
            if not activation_session:
                raise HTTPException(status_code=400, detail="Activation session expired or invalid")

            cur.execute(
                """
                SELECT ID, OTPHash, Attempts,
                       (ExpiresAt > UTC_TIMESTAMP()) AS IsValidTime
                FROM LoginOTP
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = 'VERIFY_EMAIL'
                  AND UsedAt IS NULL
                ORDER BY CreatedAt DESC
                LIMIT 1
                FOR UPDATE
                """,
                (activation_session["UserAccountID"], activation_session["UserEmailID"]),
            )
            otp_row = cur.fetchone()

            if not otp_row or not otp_row["IsValidTime"] or otp_row["Attempts"] >= MAX_OTP_ATTEMPTS:
                if otp_row:
                    cur.execute(
                        "UPDATE LoginOTP SET UsedAt = UTC_TIMESTAMP() WHERE ID = %s",
                        (otp_row["ID"],),
                    )
                conn.commit()
                raise HTTPException(status_code=400, detail="Invalid or expired code")

            cur.execute(
                "UPDATE LoginOTP SET Attempts = Attempts + 1 WHERE ID = %s",
                (otp_row["ID"],),
            )

            if not verify_secret(data.otp, otp_row["OTPHash"]):
                cur.execute(
                    """
                    UPDATE LoginOTP
                    SET UsedAt = CASE
                        WHEN Attempts + 1 >= %s THEN UTC_TIMESTAMP()
                        ELSE UsedAt
                    END
                    WHERE ID = %s
                    """,
                    (MAX_OTP_ATTEMPTS, otp_row["ID"]),
                )
                conn.commit()
                raise HTTPException(status_code=400, detail="Invalid or expired code")

            cur.execute(
                """
                UPDATE UserEmails
                SET IsVerified = TRUE, VerifiedAt = UTC_TIMESTAMP()
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND IsVerified = FALSE
                """,
                (activation_session["UserEmailID"], activation_session["UserAccountID"]),
            )
            if cur.rowcount != 1:
                raise HTTPException(status_code=400, detail="Email could not be verified")

            cur.execute(
                "UPDATE LoginOTP SET UsedAt = UTC_TIMESTAMP() WHERE ID = %s",
                (otp_row["ID"],),
            )
            cur.execute(
                """
                UPDATE UserActivationCodes
                SET UsedAt = UTC_TIMESTAMP()
                WHERE ID = %s AND UserAccountID = %s AND UsedAt IS NULL
                """,
                (activation_session["ActivationCodeID"], activation_session["UserAccountID"]),
            )
            if cur.rowcount != 1:
                raise HTTPException(status_code=400, detail="Activation code is no longer valid")

            cur.execute(
                """
                UPDATE UserActivationSessions
                SET CompletedAt = UTC_TIMESTAMP()
                WHERE ID = %s AND CompletedAt IS NULL
                """,
                (data.activation_session_id,),
            )

            cur.execute(
                """
                SELECT ua.UserID
                FROM UserAccounts ua
                WHERE ua.ID = %s AND ua.IsActive = TRUE
                """,
                (activation_session["UserAccountID"],),
            )
            account = cur.fetchone()
            if not account:
                raise HTTPException(status_code=403, detail="Account is not active")

            access_token = create_session_in_transaction(cur, activation_session["UserAccountID"])

        conn.commit()
        return {
            "status": "ok",
            "message": "Account activated",
            "user_id": account["UserID"],
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": SESSION_DAYS * 24 * 60 * 60,
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception:
        if conn:
            conn.rollback()
        raise HTTPException(status_code=500, detail="Could not verify account activation")
    finally:
        if conn:
            conn.close()


# ---------------------------------------------------------------------------
# Login: request OTP and verify OTP
# ---------------------------------------------------------------------------

@auth_router.post("/login/request")
def request_login(data: LoginRequest):
    email = normalize_email(data.email)
    conn = None
    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            record = get_verified_email_by_address(cur, email)

        # Do not reveal whether an email address exists in PushIT.
        if record:
            create_and_send_otp(
                record["UserAccountID"],
                record["UserEmailID"],
                "LOGIN",
                record["Email"],
            )

        return {
            "status": "ok",
            "message": "If the email is registered, a login code has been sent.",
        }
    except HTTPException as exc:
        if exc.status_code == 429:
            raise
        # Return the same generic response for unknown/unverified addresses.
        if exc.status_code in (400, 403):
            return {
                "status": "ok",
                "message": "If the email is registered, a login code has been sent.",
            }
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Could not process login request")
    finally:
        if conn:
            conn.close()




@auth_router.post("/verification/request")
def request_email_verification(data: LoginRequest):
    email = normalize_email(data.email)
    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    ue.ID AS UserEmailID,
                    ue.UserAccountID,
                    ue.Email
                FROM UserEmails ue
                JOIN UserAccounts ua ON ua.ID = ue.UserAccountID
                WHERE LOWER(ue.Email) = %s
                  AND ue.IsVerified = FALSE
                  AND ua.IsActive = TRUE
                LIMIT 1
                """,
                (email,),
            )
            record = cur.fetchone()

        if record:
            create_and_send_otp(
                record["UserAccountID"],
                record["UserEmailID"],
                "VERIFY_EMAIL",
                record["Email"],
            )

        return {
            "status": "ok",
            "message": "If verification is required, a new email has been sent.",
        }

    except HTTPException as exc:
        if exc.status_code == 429:
            raise
        raise

    except Exception:
        logger.exception("Could not request email verification")
        raise HTTPException(
            status_code=503,
            detail="Could not process verification request",
        )

    finally:
        if conn:
            conn.close()










@auth_router.post("/login/verify")
def verify_login(data: VerifyLoginRequest):
    validate_otp_format(data.otp)
    email = normalize_email(data.email)
    conn = None

    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            record = get_verified_email_by_address(cur, email)
            if not record:
                raise HTTPException(status_code=400, detail="Invalid or expired code")

            # Lock the account first, then the OTP row.
            cur.execute(
                """
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s AND IsActive = TRUE
                FOR UPDATE
                """,
                (record["UserAccountID"],),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=400, detail="Invalid or expired code")

            cur.execute(
                """
                SELECT ID, OTPHash, Attempts,
                       (ExpiresAt > UTC_TIMESTAMP()) AS IsValidTime
                FROM LoginOTP
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = 'LOGIN'
                  AND UsedAt IS NULL
                ORDER BY CreatedAt DESC
                LIMIT 1
                FOR UPDATE
                """,
                (record["UserAccountID"], record["UserEmailID"]),
            )
            otp_row = cur.fetchone()

            if not otp_row or not otp_row["IsValidTime"] or otp_row["Attempts"] >= MAX_OTP_ATTEMPTS:
                if otp_row:
                    cur.execute(
                        "UPDATE LoginOTP SET UsedAt = UTC_TIMESTAMP() WHERE ID = %s",
                        (otp_row["ID"],),
                    )
                conn.commit()
                raise HTTPException(status_code=400, detail="Invalid or expired code")

            cur.execute(
                "UPDATE LoginOTP SET Attempts = Attempts + 1 WHERE ID = %s",
                (otp_row["ID"],),
            )

            if not verify_secret(data.otp, otp_row["OTPHash"]):
                cur.execute(
                    """
                    UPDATE LoginOTP
                    SET UsedAt = CASE
                        WHEN Attempts + 1 >= %s THEN UTC_TIMESTAMP()
                        ELSE UsedAt
                    END
                    WHERE ID = %s
                    """,
                    (MAX_OTP_ATTEMPTS, otp_row["ID"]),
                )
                conn.commit()
                raise HTTPException(status_code=400, detail="Invalid or expired code")

            cur.execute(
                "UPDATE LoginOTP SET UsedAt = UTC_TIMESTAMP() WHERE ID = %s",
                (otp_row["ID"],),
            )
            token = create_session_in_transaction(cur, record["UserAccountID"])

            cur.execute(
                "SELECT UserID FROM UserAccounts WHERE ID = %s",
                (record["UserAccountID"],),
            )
            account = cur.fetchone()

        conn.commit()
        return {
            "status": "ok",
            "user_id": account["UserID"],
            "access_token": token,
            "token_type": "bearer",
            "expires_in": SESSION_DAYS * 24 * 60 * 60,
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception:
        if conn:
            conn.rollback()
        raise HTTPException(status_code=500, detail="Could not verify login")
    finally:
        if conn:
            conn.close()


# ---------------------------------------------------------------------------
# Session: validate current token and logout
# ---------------------------------------------------------------------------


@auth_router.get("/session")
def get_current_session(
    authorization: str | None = Header(default=None)
):
    return {
        "status": "ok",
        **get_current_user(authorization)
    }

















@auth_router.post("/logout")
def logout(authorization: str | None = Header(default=None)):
    token = get_bearer_token(authorization)
    conn = None

    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE UserSessions
                SET RevokedAt = UTC_TIMESTAMP()
                WHERE TokenHash = %s
                  AND RevokedAt IS NULL
                """,
                (hash_session_token(token),),
            )
        conn.commit()
        return {"status": "ok", "message": "Logged out"}
    except Exception:
        if conn:
            conn.rollback()
        raise HTTPException(status_code=503, detail="Could not log out")
    finally:
        if conn:
            conn.close()





@auth_router.post("/admin/users/{target_user_id}/email/change/request")
def admin_request_email_change(
    target_user_id: int,
    data: ChangeEmailRequest,
    authorization: str | None = Header(default=None),
):
    """Request OTP verification for a player's new email address."""
    actor = get_current_user(authorization)
    email = normalize_email(data.email)

    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address")

    conn = None
    email_id = None
    target_account_id = None

    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            target = authorize_target_email_change(cur, actor, target_user_id)
            target_account_id = target["UserAccountID"]

            # Prevent an address already verified on another account from being reused.
            cur.execute(
                """
                SELECT ID, UserAccountID, IsVerified
                FROM UserEmails
                WHERE LOWER(Email) = %s
                FOR UPDATE
                """,
                (email,),
            )
            existing = cur.fetchone()

            if existing and existing["UserAccountID"] != target_account_id:
                raise HTTPException(
                    status_code=400,
                    detail="Email already belongs to another account",
                )

            if existing and existing["IsVerified"]:
                raise HTTPException(
                    status_code=400,
                    detail="Email is already verified",
                )

            # Keep only the current pending PERSONAL address for this account.
            cur.execute(
                """
                DELETE FROM UserEmails
                WHERE UserAccountID = %s
                  AND EmailType = 'PERSONAL'
                  AND IsVerified = FALSE
                  AND LOWER(Email) != %s
                """,
                (target_account_id, email),
            )

            if existing:
                email_id = existing["ID"]
                cur.execute(
                    """
                    UPDATE UserEmails
                    SET EmailType = 'PERSONAL', IsPrimary = FALSE
                    WHERE ID = %s
                      AND UserAccountID = %s
                      AND IsVerified = FALSE
                    """,
                    (email_id, target_account_id),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO UserEmails
                        (UserAccountID, Email, EmailType, IsVerified, IsPrimary)
                    VALUES (%s, %s, 'PERSONAL', FALSE, FALSE)
                    """,
                    (target_account_id, email),
                )
                email_id = cur.lastrowid

        conn.commit()

        create_and_send_otp(
            target_account_id,
            email_id,
            "CHANGE_EMAIL",
            email,
        )

        return {
            "status": "ok",
            "message": "Verification code sent",
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise

    except Exception:
        if conn:
            conn.rollback()
        logger.exception("Could not start admin email change")
        raise HTTPException(
            status_code=500,
            detail="Could not start email change",
        )

    finally:
        if conn:
            conn.close()






@auth_router.post("/admin/users/{target_user_id}/verification/resend")
def admin_resend_email_verification(
    target_user_id: int,
    authorization: str | None = Header(default=None),
):
    actor = get_current_user(authorization)
    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            target = authorize_target_email_change(
                cur, actor, target_user_id
            )

            cur.execute(
                """
                SELECT ID, Email
                FROM UserEmails
                WHERE UserAccountID = %s
                  AND IsVerified = FALSE
                  AND EmailType = 'PERSONAL'
                ORDER BY ID DESC
                LIMIT 1
                """,
                (target["UserAccountID"],),
            )
            email_record = cur.fetchone()

        if not email_record:
            raise HTTPException(
                status_code=400,
                detail="No unverified email address found",
            )

        create_and_send_otp(
            target["UserAccountID"],
            email_record["ID"],
            "VERIFY_EMAIL",
            email_record["Email"],
        )

        return {
            "status": "ok",
            "message": "Verification email sent",
        }

    except HTTPException:
        raise

    except Exception:
        logger.exception("Could not resend email verification")
        raise HTTPException(
            status_code=500,
            detail="Could not resend verification email",
        )

    finally:
        if conn:
            conn.close()








@auth_router.post("/email/change/request")
def request_email_change(
    data: ChangeEmailRequest,
    authorization: str | None = Header(default=None)
):
    user = get_current_user(authorization)
    email = normalize_email(data.email)

    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address")

    conn = None
    email_id = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:

            # Lock the account
            cur.execute(
                """
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s AND IsActive = TRUE
                FOR UPDATE
                """,
                (user["user_account_id"],)
            )
            account = cur.fetchone()

            if not account:
                raise HTTPException(
                    status_code=403,
                    detail="Account is not active"
                )

            # Check whether the email already belongs to an account
            cur.execute(
                """
                SELECT ID, UserAccountID, IsVerified
                FROM UserEmails
                WHERE LOWER(Email) = %s
                FOR UPDATE
                """,
                (email,)
            )
            existing = cur.fetchone()

            if existing and existing["UserAccountID"] != user["user_account_id"]:
                raise HTTPException(
                    status_code=400,
                    detail="Email already belongs to another account"
                )

            if existing and existing["IsVerified"]:
                raise HTTPException(
                    status_code=400,
                    detail="Email is already verified"
                )

            # Remove previous unverified personal email, if different
            cur.execute(
                """
                DELETE FROM UserEmails
                WHERE UserAccountID = %s
                  AND EmailType = 'PERSONAL'
                  AND IsVerified = FALSE
                  AND LOWER(Email) != %s
                """,
                (user["user_account_id"], email)
            )

            if existing:
                email_id = existing["ID"]

                # Ensure the email is registered as PERSONAL
                cur.execute(
                    """
                    UPDATE UserEmails
                    SET EmailType = 'PERSONAL',
                        IsPrimary = FALSE
                    WHERE ID = %s
                      AND UserAccountID = %s
                      AND IsVerified = FALSE
                    """,
                    (email_id, user["user_account_id"])
                )

                if cur.rowcount != 1:
                    raise HTTPException(
                        status_code=400,
                        detail="Email could not be updated"
                    )

            else:
                cur.execute(
                    """
                    INSERT INTO UserEmails
                        (UserAccountID, Email, EmailType, IsVerified, IsPrimary)
                    VALUES (%s, %s, 'PERSONAL', FALSE, FALSE)
                    """,
                    (user["user_account_id"], email)
                )
                email_id = cur.lastrowid

        conn.commit()

        # Send verification code
        create_and_send_otp(
            user["user_account_id"],
            email_id,
            "CHANGE_EMAIL",
            email
        )

        return {
            "status": "ok",
            "message": "Verification code sent"
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise

    except Exception:
        if conn:
            conn.rollback()

        logger.exception("Could not start email change")

        raise HTTPException(
            status_code=500,
            detail="Could not start email change"
        )

    finally:
        if conn:
            conn.close()






@auth_router.post("/admin/users/{target_user_id}/email/change/verify")
def admin_verify_email_change(
    target_user_id: int,
    data: VerifyEmailChangeRequest,
    authorization: str | None = Header(default=None),
):
    """Verify a player's pending email change after an admin OTP request."""
    validate_otp_format(data.otp)
    actor = get_current_user(authorization)
    email = normalize_email(data.email)
    conn = None

    try:
        conn = get_auth_conn()
        with conn.cursor() as cur:
            # Recheck permissions here; a request-time permission is not enough.
            target = authorize_target_email_change(cur, actor, target_user_id)
            target_account_id = target["UserAccountID"]

            cur.execute(
                """
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s AND IsActive = TRUE
                FOR UPDATE
                """,
                (target_account_id,),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=403, detail="Account is not active")

            cur.execute(
                """
                SELECT ID
                FROM UserEmails
                WHERE UserAccountID = %s
                  AND LOWER(Email) = %s
                  AND EmailType = 'PERSONAL'
                  AND IsVerified = FALSE
                FOR UPDATE
                """,
                (target_account_id, email),
            )
            email_row = cur.fetchone()
            if not email_row:
                raise HTTPException(status_code=400, detail="Pending email change not found")

            cur.execute(
                """
                SELECT ID, OTPHash, Attempts,
                       (ExpiresAt > UTC_TIMESTAMP()) AS IsValidTime
                FROM LoginOTP
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = 'CHANGE_EMAIL'
                  AND UsedAt IS NULL
                ORDER BY CreatedAt DESC
                LIMIT 1
                FOR UPDATE
                """,
                (target_account_id, email_row["ID"]),
            )
            otp_row = cur.fetchone()

            if (
                not otp_row
                or not otp_row["IsValidTime"]
                or otp_row["Attempts"] >= MAX_OTP_ATTEMPTS
            ):
                if otp_row:
                    cur.execute(
                        "UPDATE LoginOTP SET UsedAt = UTC_TIMESTAMP() WHERE ID = %s",
                        (otp_row["ID"],),
                    )
                conn.commit()
                raise HTTPException(status_code=400, detail="Invalid or expired code")

            cur.execute(
                "UPDATE LoginOTP SET Attempts = Attempts + 1 WHERE ID = %s",
                (otp_row["ID"],),
            )

            if not verify_secret(data.otp, otp_row["OTPHash"]):
                cur.execute(
                    """
                    UPDATE LoginOTP
                    SET UsedAt = CASE
                        WHEN Attempts + 1 >= %s THEN UTC_TIMESTAMP()
                        ELSE UsedAt
                    END
                    WHERE ID = %s
                    """,
                    (MAX_OTP_ATTEMPTS, otp_row["ID"]),
                )
                conn.commit()
                raise HTTPException(status_code=400, detail="Invalid or expired code")

            cur.execute(
                """
                UPDATE UserEmails
                SET IsVerified = TRUE,
                    VerifiedAt = UTC_TIMESTAMP()
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND IsVerified = FALSE
                """,
                (email_row["ID"], target_account_id),
            )
            if cur.rowcount != 1:
                raise HTTPException(status_code=400, detail="Email could not be verified")

            # Retire the previous PERSONAL address as a login address.
            cur.execute(
                """
                UPDATE UserEmails
                SET IsPrimary = FALSE,
                    IsVerified = FALSE,
                    VerifiedAt = NULL
                WHERE UserAccountID = %s
                  AND EmailType = 'PERSONAL'
                  AND ID != %s
                """,
                (target_account_id, email_row["ID"]),
            )

            cur.execute(
                "UPDATE UserEmails SET IsPrimary = TRUE WHERE ID = %s",
                (email_row["ID"],),
            )
            cur.execute(
                "UPDATE LoginOTP SET UsedAt = UTC_TIMESTAMP() WHERE ID = %s",
                (otp_row["ID"],),
            )

        conn.commit()
        return {
            "status": "ok",
            "message": "Email address successfully changed",
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception:
        if conn:
            conn.rollback()
        logger.exception("Could not verify admin email change")
        raise HTTPException(status_code=500, detail="Could not verify email change")
    finally:
        if conn:
            conn.close()



@auth_router.post("/email/change/verify-public")
def verify_email_change_public(data: VerifyEmailChangeRequest):
    """Verify a pending email change without requiring a login session."""
    validate_otp_format(data.otp)
    email = normalize_email(data.email)
    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            # Find the pending email and its active account.
            cur.execute(
                """
                SELECT
                    ue.ID AS UserEmailID,
                    ue.UserAccountID
                FROM UserEmails ue
                JOIN UserAccounts ua ON ua.ID = ue.UserAccountID
                WHERE LOWER(ue.Email) = %s
                  AND ue.EmailType = 'PERSONAL'
                  AND ue.IsVerified = FALSE
                  AND ua.IsActive = TRUE
                LIMIT 1
                FOR UPDATE
                """,
                (email,)
            )
            email_row = cur.fetchone()

            if not email_row:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            account_id = email_row["UserAccountID"]

            # Lock the account.
            cur.execute(
                """
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s AND IsActive = TRUE
                FOR UPDATE
                """,
                (account_id,)
            )
            if not cur.fetchone():
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            # Find the latest unused CHANGE_EMAIL OTP.
            cur.execute(
                """
                SELECT ID, OTPHash, Attempts,
                       (ExpiresAt > UTC_TIMESTAMP()) AS IsValidTime
                FROM LoginOTP
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = 'CHANGE_EMAIL'
                  AND UsedAt IS NULL
                ORDER BY CreatedAt DESC
                LIMIT 1
                FOR UPDATE
                """,
                (account_id, email_row["UserEmailID"])
            )
            otp_row = cur.fetchone()

            if (
                not otp_row
                or not otp_row["IsValidTime"]
                or otp_row["Attempts"] >= MAX_OTP_ATTEMPTS
            ):
                if otp_row:
                    cur.execute(
                        """
                        UPDATE LoginOTP
                        SET UsedAt = UTC_TIMESTAMP()
                        WHERE ID = %s
                        """,
                        (otp_row["ID"],)
                    )

                conn.commit()
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            # Count this verification attempt.
            cur.execute(
                """
                UPDATE LoginOTP
                SET Attempts = Attempts + 1
                WHERE ID = %s
                """,
                (otp_row["ID"],)
            )

            if not verify_secret(data.otp, otp_row["OTPHash"]):
                cur.execute(
                    """
                    UPDATE LoginOTP
                    SET UsedAt = CASE
                        WHEN Attempts + 1 >= %s
                        THEN UTC_TIMESTAMP()
                        ELSE UsedAt
                    END
                    WHERE ID = %s
                    """,
                    (MAX_OTP_ATTEMPTS, otp_row["ID"])
                )

                conn.commit()
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            # Verify the new email.
            cur.execute(
                """
                UPDATE UserEmails
                SET IsVerified = TRUE,
                    VerifiedAt = UTC_TIMESTAMP()
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND IsVerified = FALSE
                """,
                (email_row["UserEmailID"], account_id)
            )

            if cur.rowcount != 1:
                raise HTTPException(
                    status_code=400,
                    detail="Email could not be verified"
                )

            # Retire previous personal email addresses as login addresses.
            cur.execute(
                """
                UPDATE UserEmails
                SET IsPrimary = FALSE,
                    IsVerified = FALSE,
                    VerifiedAt = NULL
                WHERE UserAccountID = %s
                  AND EmailType = 'PERSONAL'
                  AND ID != %s
                """,
                (account_id, email_row["UserEmailID"])
            )

            # Make the new email the primary login email.
            cur.execute(
                """
                UPDATE UserEmails
                SET IsPrimary = TRUE
                WHERE ID = %s
                """,
                (email_row["UserEmailID"],)
            )

            # Consume the OTP.
            cur.execute(
                """
                UPDATE LoginOTP
                SET UsedAt = UTC_TIMESTAMP()
                WHERE ID = %s
                """,
                (otp_row["ID"],)
            )

        conn.commit()

        return {
            "status": "ok",
            "message": "Email address successfully changed"
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise

    except Exception:
        if conn:
            conn.rollback()
        logger.exception("Could not verify public email change")
        raise HTTPException(
            status_code=500,
            detail="Could not verify email change"
        )

    finally:
        if conn:
            conn.close()







@auth_router.post("/email/change/verify")
def verify_email_change(
    data: VerifyEmailChangeRequest,
    authorization: str | None = Header(default=None)
):
    validate_otp_format(data.otp)

    user = get_current_user(authorization)
    email = normalize_email(data.email)
    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            # Lock the account first
            cur.execute(
                """
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s AND IsActive = TRUE
                FOR UPDATE
                """,
                (user["user_account_id"],)
            )
            if not cur.fetchone():
                raise HTTPException(
                    status_code=403,
                    detail="Account is not active"
                )

            # Find and lock the new email
            cur.execute(
                """
                SELECT ID
                FROM UserEmails
                WHERE UserAccountID = %s
                  AND LOWER(Email) = %s
                  AND EmailType = 'PERSONAL'
                  AND IsVerified = FALSE
                FOR UPDATE
                """,
                (user["user_account_id"], email)
            )
            email_row = cur.fetchone()

            if not email_row:
                raise HTTPException(
                    status_code=400,
                    detail="Pending email change not found"
                )

            # Find the latest unused change-email OTP
            cur.execute(
                """
                SELECT ID, OTPHash, Attempts,
                       (ExpiresAt > UTC_TIMESTAMP()) AS IsValidTime
                FROM LoginOTP
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = 'CHANGE_EMAIL'
                  AND UsedAt IS NULL
                ORDER BY CreatedAt DESC
                LIMIT 1
                FOR UPDATE
                """,
                (user["user_account_id"], email_row["ID"])
            )
            otp_row = cur.fetchone()

            if (
                not otp_row
                or not otp_row["IsValidTime"]
                or otp_row["Attempts"] >= MAX_OTP_ATTEMPTS
            ):
                if otp_row:
                    cur.execute(
                        """
                        UPDATE LoginOTP
                        SET UsedAt = UTC_TIMESTAMP()
                        WHERE ID = %s
                        """,
                        (otp_row["ID"],)
                    )

                conn.commit()
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            # Count this verification attempt
            cur.execute(
                """
                UPDATE LoginOTP
                SET Attempts = Attempts + 1
                WHERE ID = %s
                """,
                (otp_row["ID"],)
            )

            if not verify_secret(data.otp, otp_row["OTPHash"]):
                cur.execute(
                    """
                    UPDATE LoginOTP
                    SET UsedAt = CASE
                        WHEN Attempts + 1 >= %s
                        THEN UTC_TIMESTAMP()
                        ELSE UsedAt
                    END
                    WHERE ID = %s
                    """,
                    (MAX_OTP_ATTEMPTS, otp_row["ID"])
                )

                conn.commit()
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired code"
                )

            # Verify the new email
            cur.execute(
                """
                UPDATE UserEmails
                SET IsVerified = TRUE,
                    VerifiedAt = UTC_TIMESTAMP()
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND IsVerified = FALSE
                """,
                (email_row["ID"], user["user_account_id"])
            )

            if cur.rowcount != 1:
                raise HTTPException(
                    status_code=400,
                    detail="Email could not be verified"
                )

            # Remove login status from previous personal email addresses
            cur.execute(
                """
                UPDATE UserEmails
                SET IsPrimary = FALSE,
                    IsVerified = FALSE,
                    VerifiedAt = NULL
                WHERE UserAccountID = %s
                  AND EmailType = 'PERSONAL'
                  AND ID != %s
                """,
                (user["user_account_id"], email_row["ID"])
            )

            # Make the new email the primary login email
            cur.execute(
                """
                UPDATE UserEmails
                SET IsPrimary = TRUE
                WHERE ID = %s
                """,
                (email_row["ID"],)
            )

            # Consume the OTP
            cur.execute(
                """
                UPDATE LoginOTP
                SET UsedAt = UTC_TIMESTAMP()
                WHERE ID = %s
                """,
                (otp_row["ID"],)
            )

        conn.commit()

        return {
            "status": "ok",
            "message": "Email address successfully changed"
        }

    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception:
        if conn:
            conn.rollback()
        logger.exception("Could not verify email change")
        raise HTTPException(
            status_code=500,
            detail="Could not verify email change"
        )
    finally:
        if conn:
            conn.close()
