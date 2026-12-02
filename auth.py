import os
import pymysql
import resend
import secrets
import hmac
import hashlib


from fastapi import APIRouter, HTTPException

auth_router = APIRouter(
    prefix="/auth",
    tags=["Authentication"]
)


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


@auth_router.get("/account/{user_id}")
def get_account_status(user_id: int):
    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    u.ID,
                    u.Navn,
                    a.ID AS AccountID,
                    a.IsActive
                FROM Users u
                LEFT JOIN UserAccounts a
                    ON a.UserID = u.ID
                WHERE u.ID = %s
            """, (user_id,))

            user = cur.fetchone()

        if not user:
            raise HTTPException(
                status_code=404,
                detail="User not found"
            )

        return {
            "user_id": user["ID"],
            "name": user["Navn"],
            "has_account": user["AccountID"] is not None,
            "account_active": user["IsActive"]
        }

    except HTTPException:
        raise

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Could not retrieve account status"
        )

    finally:
        if conn:
            conn.close()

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



@auth_router.post("/test-email")
def test_email():
    try:
        if not os.getenv("RESEND_API_KEY"):
            raise HTTPException(
                status_code=500,
                detail="RESEND_API_KEY is missing"
            )

        resend.api_key = os.getenv("RESEND_API_KEY")

        params = {
            "from": "PushIT <login@mail.pushit.games>",
            "to": ["clauslinefrederikmille@gmail.com"],
            "subject": "PushIT - Test af mailafsendelse",
            "html": """
                <h2>PushIT mailtest</h2>
                <p>Hvis du modtager denne mail, fungerer forbindelsen
                mellem PushIT, Railway og Resend.</p>
            """
        }

        email = resend.Emails.send(params)

        return {
            "status": "ok",
            "message": "Test email sent",
            "email_id": email["id"]
        }

    except HTTPException:
        raise

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Could not send test email"
        )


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



@auth_router.get("/test-otp")
def test_otp():
    otp = generate_otp()
    otp_hash = hash_otp(otp)

    return {
        "otp": otp,
        "hash_created": bool(otp_hash),
        "correct_code_works": verify_otp(otp, otp_hash),
        "wrong_code_fails": not verify_otp("000000" if otp != "000000" else "000001", otp_hash)
    }
