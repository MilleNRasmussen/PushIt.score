import os
import pymysql
import resend
import secrets
import hmac
import hashlib
from pydantic import BaseModel, EmailStr


from fastapi import APIRouter, HTTPException, Header

auth_router = APIRouter(
    prefix="/auth",
    tags=["Authentication"]
)


class AccountActivationRequest(BaseModel):
    activation_code: str
    email: EmailStr


def get_auth_conn():
    return pymysql.connect(
        host=os.getenv("MYSQLHOST"),
        user=os.getenv("MYSQLUSER"),
        password=os.getenv("MYSQLPASSWORD"),
        database=os.getenv("MYSQLDATABASE"),
        port=int(os.getenv("MYSQLPORT", 3306)),
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False
    )

@auth_router.get("/status")
def auth_status():
    return {
        "status": "ok",
        "message": "Authentication router is working"
    }




@auth_router.get("/db-status")
def auth_db_status():
    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()

        return {
            "status": "ok",
            "message": "Authentication database connection is working"
        }

    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Authentication database connection failed"
        )

    finally:
        if conn:
            conn.close()






def generate_otp():
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(otp: str):
    secret = os.getenv("OTP_SECRET")

    if not secret:
        raise RuntimeError("OTP_SECRET is missing")

    return hmac.new(
        secret.encode("utf-8"),
        otp.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()


def verify_otp(otp: str, stored_hash: str):
    calculated_hash = hash_otp(otp)

    return hmac.compare_digest(
        calculated_hash,
        stored_hash
    )






def create_login_otp(user_account_id: int, user_email_id: int):
    otp = generate_otp()
    otp_hash = hash_otp(otp)

    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            cur.execute("""
                SELECT ID
                FROM UserEmails
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND IsVerified = TRUE
                FOR UPDATE
            """, (user_email_id, user_account_id))

            if not cur.fetchone():
                raise ValueError("Verified email not found")

            limits = [
                (60, 1),
                (15 * 60, 3),
                (60 * 60, 10)
            ]

            for seconds, maximum in limits:
                cur.execute("""
                    SELECT COUNT(*) AS Total
                    FROM LoginOTP
                    WHERE UserEmailID = %s
                      AND Purpose = 'LOGIN'
                      AND CreatedAt >= DATE_SUB(
                          UTC_TIMESTAMP(),
                          INTERVAL %s SECOND
                      )
                """, (user_email_id, seconds))

                if cur.fetchone()["Total"] >= maximum:
                    raise ValueError("OTP request limit reached")

            cur.execute("""
                INSERT INTO LoginOTP (
                    UserAccountID,
                    UserEmailID,
                    OTPHash,
                    Purpose,
                    ExpiresAt
                )
                VALUES (
                    %s, %s, %s, 'LOGIN',
                    DATE_ADD(UTC_TIMESTAMP(), INTERVAL 5 MINUTE)
                )
            """, (user_account_id, user_email_id, otp_hash))

            otp_id = cur.lastrowid

        conn.commit()
        return otp, otp_id

    except Exception:
        if conn:
            conn.rollback()
        raise

    finally:
        if conn:
            conn.close()






def send_login_otp(user_account_id: int, user_email_id: int):
    api_key = os.getenv("RESEND_API_KEY")

    if not api_key:
        raise RuntimeError("RESEND_API_KEY is missing")

    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            cur.execute("""
                SELECT Email
                FROM UserEmails
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND IsVerified = TRUE
            """, (user_email_id, user_account_id))

            email_record = cur.fetchone()

        if not email_record:
            raise ValueError("Verified email not found")

        email_address = email_record["Email"]

    finally:
        if conn:
            conn.close()

    otp, otp_id = create_login_otp(
        user_account_id,
        user_email_id
    )

    try:
        resend.api_key = api_key

        result = resend.Emails.send({
            "from": "PushIT <login@mail.pushit.games>",
            "to": [email_address],
            "subject": "Din PushIT login-kode",
            "html": f"""
                <div style="font-family: Arial, sans-serif;">
                    <h2>Din PushIT login-kode</h2>
                    <p>Brug denne kode til at logge ind:</p>
                    <h1 style="letter-spacing: 8px;">{otp}</h1>
                    <p>Koden udløber om 5 minutter.</p>
                    <p>Hvis du ikke har bedt om en kode,
                    kan du ignorere denne mail.</p>
                </div>
            """
        })

        # Først når mailen er accepteret, ugyldiggøres gamle koder
        conn = get_auth_conn()

        try:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE LoginOTP
                    SET UsedAt = UTC_TIMESTAMP()
                    WHERE UserAccountID = %s
                      AND UserEmailID = %s
                      AND Purpose = 'LOGIN'
                      AND UsedAt IS NULL
                      AND ID != %s
                """, (user_account_id, user_email_id, otp_id))

            conn.commit()

        finally:
            conn.close()

        return result

    except Exception:
        conn = get_auth_conn()

        try:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE LoginOTP
                    SET UsedAt = UTC_TIMESTAMP()
                    WHERE ID = %s
                """, (otp_id,))

            conn.commit()

        finally:
            conn.close()

        raise







def verify_login_otp(
    user_account_id: int,
    user_email_id: int,
    otp: str
):
    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:

            cur.execute("""
                SELECT ID, OTPHash, Attempts,
                       ExpiresAt > UTC_TIMESTAMP() AS IsValidTime
                FROM LoginOTP
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = 'LOGIN'
                  AND UsedAt IS NULL
                ORDER BY CreatedAt DESC
                LIMIT 1
                FOR UPDATE
            """, (user_account_id, user_email_id))

            record = cur.fetchone()

            if not record:
                conn.commit()
                return False

            if not record["IsValidTime"] or record["Attempts"] >= 5:
                cur.execute("""
                    UPDATE LoginOTP
                    SET UsedAt = UTC_TIMESTAMP()
                    WHERE ID = %s
                """, (record["ID"],))

                conn.commit()
                return False

            cur.execute("""
                UPDATE LoginOTP
                SET Attempts = Attempts + 1
                WHERE ID = %s
            """, (record["ID"],))

            is_correct = verify_otp(otp, record["OTPHash"])

            if is_correct:
                cur.execute("""
                    UPDATE LoginOTP
                    SET UsedAt = UTC_TIMESTAMP()
                    WHERE ID = %s
                """, (record["ID"],))

            conn.commit()
            return is_correct

    except Exception:
        if conn:
            conn.rollback()
        raise

    finally:
        if conn:
            conn.close()





def create_activation_code(user_account_id: int):
    code = secrets.token_urlsafe(12)
    code_hash = hash_otp(code)

    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            # Kontrollér at kontoen findes
            cur.execute("""
                SELECT ID
                FROM UserAccounts
                WHERE ID = %s
            """, (user_account_id,))

            if not cur.fetchone():
                raise ValueError("User account not found")

            # Ugyldiggør tidligere aktiveringskoder
            cur.execute("""
                UPDATE UserActivationCodes
                SET UsedAt = UTC_TIMESTAMP()
                WHERE UserAccountID = %s
                  AND UsedAt IS NULL
            """, (user_account_id,))

            # Opret ny aktiveringskode
            cur.execute("""
                INSERT INTO UserActivationCodes
                    (UserAccountID, CodeHash, ExpiresAt)
                VALUES (
                    %s,
                    %s,
                    DATE_ADD(UTC_TIMESTAMP(), INTERVAL 7 DAY)
                )
            """, (user_account_id, code_hash))

        conn.commit()

        return code

    except Exception:
        if conn:
            conn.rollback()
        raise

    finally:
        if conn:
            conn.close()



@auth_router.post("/admin/activation-code")
def issue_activation_code(
    user_account_id: int,
    x_admin_key: str = Header(None)
):
    admin_key = os.getenv("PUSHIT_ADMIN_KEY")

    if not admin_key:
        raise HTTPException(
            status_code=500,
            detail="Admin key is not configured"
        )

    if not x_admin_key or not hmac.compare_digest(
        x_admin_key, admin_key
    ):
        raise HTTPException(
            status_code=403,
            detail="Unauthorized"
        )

    try:
        code = create_activation_code(user_account_id)

        return {
            "status": "ok",
            "activation_code": code,
            "expires_in_days": 7
        }

    except ValueError:
        raise HTTPException(
            status_code=404,
            detail="User account not found"
        )






def validate_activation_code(activation_code: str):
    code_hash = hash_otp(activation_code)

    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            cur.execute("""
                SELECT ID, UserAccountID
                FROM UserActivationCodes
                WHERE CodeHash = %s
                  AND UsedAt IS NULL
                  AND ExpiresAt > UTC_TIMESTAMP()
                LIMIT 1
                FOR UPDATE
            """, (code_hash,))

            record = cur.fetchone()

            if not record:
                return None

            return {
                "activation_id": record["ID"],
                "user_account_id": record["UserAccountID"]
            }

    finally:
        if conn:
            conn.close()
