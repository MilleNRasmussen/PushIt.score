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


def create_login_otp(user_account_id: int, user_email_id: int):
    otp = generate_otp()
    otp_hash = hash_otp(otp)

    conn = None

    try:
        conn = get_auth_conn()

        with conn.cursor() as cur:

            # Kontrollér mail og lås rækken under transaktionen
            cur.execute("""
                SELECT ID
                FROM UserEmails
                WHERE ID = %s
                  AND UserAccountID = %s
                  AND IsVerified = TRUE
                FOR UPDATE
            """, (user_email_id, user_account_id))

            email = cur.fetchone()

            if not email:
                raise ValueError("Verified email not found")

            # Maks. én kode pr. 60 sekunder
            cur.execute("""
                SELECT COUNT(*) AS Total
                FROM LoginOTP
                WHERE UserEmailID = %s
                  AND Purpose = 'LOGIN'
                  AND CreatedAt >= DATE_SUB(
                      UTC_TIMESTAMP(), INTERVAL 60 SECOND
                  )
            """, (user_email_id,))

            if cur.fetchone()["Total"] >= 1:
                raise ValueError("Please wait before requesting another code")

            # Maks. 3 koder på 15 minutter
            cur.execute("""
                SELECT COUNT(*) AS Total
                FROM LoginOTP
                WHERE UserEmailID = %s
                  AND Purpose = 'LOGIN'
                  AND CreatedAt >= DATE_SUB(
                      UTC_TIMESTAMP(), INTERVAL 15 MINUTE
                  )
            """, (user_email_id,))

            if cur.fetchone()["Total"] >= 3:
                raise ValueError("OTP limit reached")

            # Maks. 10 koder på én time
            cur.execute("""
                SELECT COUNT(*) AS Total
                FROM LoginOTP
                WHERE UserEmailID = %s
                  AND Purpose = 'LOGIN'
                  AND CreatedAt >= DATE_SUB(
                      UTC_TIMESTAMP(), INTERVAL 1 HOUR
                  )
            """, (user_email_id,))

            if cur.fetchone()["Total"] >= 10:
                raise ValueError("Hourly OTP limit reached")

            # Ugyldiggør tidligere aktive login-koder
            cur.execute("""
                UPDATE LoginOTP
                SET UsedAt = UTC_TIMESTAMP()
                WHERE UserAccountID = %s
                  AND UserEmailID = %s
                  AND Purpose = 'LOGIN'
                  AND UsedAt IS NULL
            """, (user_account_id, user_email_id))

            # Opret ny kode med 5 minutters gyldighed
            cur.execute("""
                INSERT INTO LoginOTP (
                    UserAccountID,
                    UserEmailID,
                    OTPHash,
                    Purpose,
                    ExpiresAt
                )
                VALUES (
                    %s,
                    %s,
                    %s,
                    'LOGIN',
                    DATE_ADD(UTC_TIMESTAMP(), INTERVAL 5 MINUTE)
                )
            """, (
                user_account_id,
                user_email_id,
                otp_hash
            ))

        conn.commit()
        return otp

    except Exception:
        if conn:
            conn.rollback()
        raise

    finally:
        if conn:
            conn.close()





def send_login_otp(user_account_id: int, user_email_id: int, email_address: str):
    otp = create_login_otp(user_account_id, user_email_id)

    resend.api_key = os.getenv("RESEND_API_KEY")

    params = {
        "from": "PushIT <login@mail.pushit.games>",
        "to": [email_address],
        "subject": "Din PushIT login-kode",
        "html": f"""
            <div style="font-family: Arial, sans-serif;">
                <h2>Din PushIT login-kode</h2>
                <p>Brug denne kode til at logge ind:</p>
                <h1 style="letter-spacing: 8px;">{otp}</h1>
                <p>Koden udløber om 5 minutter.</p>
                <p>Hvis du ikke har bedt om en kode, kan du ignorere denne mail.</p>
            </div>
        """
    }

    return resend.Emails.send(params)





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
