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
def get_current_session(authorization: str | None = Header(default=None)):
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
            raise HTTPException(status_code=401, detail="Session is invalid or expired")

        return {
            "status": "ok",
            "user_id": session["UserID"],
            "email": session["Email"],
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Could not validate session")
    finally:
        if conn:
            conn.close()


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
