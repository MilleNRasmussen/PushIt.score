import os 
import pymysql
import resend
import json
import asyncio
import time
import boto3
import secrets
import html
from fastapi import FastAPI, Request, UploadFile, File, Form, Header, HTTPException 
from typing import List, Optional
from pydantic import BaseModel
from fastapi.middleware.cors import CORSMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi.responses import StreamingResponse
from fastapi.responses import JSONResponse
from fastapi import WebSocket 
from auth import auth_router, get_current_user, require_club_admin, require_super_admin
from io import BytesIO
from PIL import Image


from fastapi import APIRouter, Request

router = APIRouter()

active_test = None

hold_state = {
    "home": 0,
    "away": 0
}

COMBO_WINDOW = 1000  # ms


app = FastAPI()

app.include_router(auth_router)

# ---------- SSE CLIENTS ----------
clients = []

# ---------- CORS ----------
origins = [
    "https://pushit.games",
    "https://www.pushit.games",
    "http://localhost:3000"
]


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://pushit.games",
        "https://www.pushit.games",
        "http://localhost:3000"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------- DATABASE ----------
def get_conn():
    return pymysql.connect(
        host=os.environ["MYSQLHOST"],
        user=os.environ["MYSQLUSER"],
        password=os.environ["MYSQLPASSWORD"],
        database=os.environ["MYSQLDATABASE"],
        port=int(os.environ["MYSQLPORT"]),
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        charset="utf8mb4"
    )




def check_match_completed(cur, match_id):

    cur.execute("""
        SELECT
            mh.MatchSet,
            COALESCE(msa.HomeSet, 0) AS HomeSet,
            COALESCE(msa.AwaySet, 0) AS AwaySet
        FROM MatchHeader mh
        LEFT JOIN MatchesScoreActual msa
            ON msa.MatchHeaderID = mh.ID
        WHERE mh.ID = %s
        LIMIT 1
    """, (match_id,))

    match = cur.fetchone()

    if not match:
        return False

    # NULL betyder best-of-3
    match_set = match["MatchSet"] or 3

    sets_to_win = 3 if match_set == 5 else 2

    is_completed = int(
        match["HomeSet"] >= sets_to_win
        or match["AwaySet"] >= sets_to_win
    )

    # Opdater kun hvis værdien har ændret sig
    cur.execute("""
        UPDATE MatchHeader
        SET IsCompleted = %s
        WHERE ID = %s
          AND COALESCE(IsCompleted, 0) <> %s
    """, (is_completed, match_id, is_completed))

    # Returnerer True kun første gang kampen afsluttes
    return is_completed == 1 and cur.rowcount == 1









def get_match_rating_scopes(cur, match_id):
    """
    Returnerer alle relevante rating-scopes for en kamp.

    GLOBAL:
        Alle kampe.

    SPORT:
        Kampe med en gyldig MatchTypeID.

    GROUP:
        PRIVATE/CLUB: Alle spillere skal være medlemmer.
        COMPANY: Kampen tilhører virksomhedens CustomerClub.

    GROUP_SPORT:
        Samme grupperating opdelt pr. sportsgren.
    """

    # -------------------------------------------------
    # 1. HENT KAMPEN
    # -------------------------------------------------

    cur.execute("""
        SELECT
            MatchTypeID,
            PublicToken
        FROM MatchHeader
        WHERE ID = %s
        LIMIT 1
    """, (match_id,))

    match = cur.fetchone()

    if not match:
        return []

    match_type_id = int(match["MatchTypeID"] or 0)
    public_token = match["PublicToken"]

    # -------------------------------------------------
    # 2. GLOBAL RATING
    # -------------------------------------------------

    scopes = [
        {
            "ScopeType": "GLOBAL",
            "GroupID": 0,
            "MatchTypeID": 0
        }
    ]

    # -------------------------------------------------
    # 3. KONTROLLÉR SPORT
    # -------------------------------------------------

    cur.execute("""
        SELECT ID
        FROM MatchType
        WHERE ID = %s
        LIMIT 1
    """, (match_type_id,))

    valid_sport = (
        match_type_id > 0
        and cur.fetchone() is not None
    )

    if valid_sport:
        scopes.append({
            "ScopeType": "SPORT",
            "GroupID": 0,
            "MatchTypeID": match_type_id
        })

    # -------------------------------------------------
    # 4. FIND ANTAL SPILLERE I KAMPEN
    # -------------------------------------------------

    cur.execute("""
        SELECT COUNT(DISTINCT PlayerID) AS PlayerCount
        FROM MatchPlayers
        WHERE MatchID = %s
    """, (match_id,))

    player_count = int(cur.fetchone()["PlayerCount"])

    if player_count == 0:
        return scopes

    # Brug set for at undgå dubletter
    group_ids = set()

    # -------------------------------------------------
    # 5. FIND PRIVATE OG CLUB GRUPPER
    # -------------------------------------------------

    cur.execute("""
        SELECT pgm.GroupID
        FROM MatchPlayers mp

        JOIN PlayerGroupMembers pgm
            ON pgm.PlayerID = mp.PlayerID

        JOIN PlayerGroups pg
            ON pg.ID = pgm.GroupID

        WHERE mp.MatchID = %s
          AND pg.IsActive = 1
          AND pg.GroupType IN ('PRIVATE', 'CLUB')

        GROUP BY pgm.GroupID

        HAVING COUNT(DISTINCT mp.PlayerID) = %s
    """, (match_id, player_count))

    for row in cur.fetchall():
        group_ids.add(int(row["GroupID"]))

    # -------------------------------------------------
    # 6. FIND COMPANY GRUPPER VIA CUSTOMERCLUB
    # -------------------------------------------------

    cur.execute("""
        SELECT DISTINCT
            pg.ID AS GroupID

        FROM CustomerClub cc

        JOIN PlayerGroups pg
            ON pg.ClubID = cc.ClubID

        WHERE cc.PublicToken = %s
          AND cc.IsActive = 1
          AND pg.IsActive = 1
          AND pg.GroupType = 'COMPANY'
    """, (public_token,))

    for row in cur.fetchall():
        group_ids.add(int(row["GroupID"]))

    # -------------------------------------------------
    # 7. OPRET GROUP OG GROUP_SPORT SCOPES
    # -------------------------------------------------

    for group_id in sorted(group_ids):

        # Generel grupperating
        scopes.append({
            "ScopeType": "GROUP",
            "GroupID": group_id,
            "MatchTypeID": 0
        })

        # Grupperating for den konkrete sportsgren
        if valid_sport:
            scopes.append({
                "ScopeType": "GROUP_SPORT",
                "GroupID": group_id,
                "MatchTypeID": match_type_id
            })

    return scopes









def process_match_rating(cur, match_id):
    """
    Beregner Elo-rating for en færdig kamp.
    """

    K_FACTOR = 32.0

    # 1. Kontrollér at kampen er færdig
    cur.execute("""
        SELECT
            ID,
            MatchTypeID,
            IsCompleted
        FROM MatchHeader
        WHERE ID = %s
        LIMIT 1
    """, (match_id,))

    match = cur.fetchone()

    if not match or not match["IsCompleted"]:
        return {"status": "not_completed"}

    # 2. Find kampens resultat
    cur.execute("""
        SELECT HomeSet, AwaySet
        FROM MatchesScoreActual
        WHERE MatchHeaderID = %s
        LIMIT 1
    """, (match_id,))

    score = cur.fetchone()

    if not score:
        return {"status": "no_score"}

    if score["HomeSet"] == score["AwaySet"]:
        return {"status": "invalid_result"}

    home_won = int(score["HomeSet"] > score["AwaySet"])

    # 3. Hent spillerne og deres hold
    cur.execute("""
        SELECT
            PlayerID,
            PlayerNumber
        FROM MatchPlayers
        WHERE MatchID = %s
        ORDER BY PlayerNumber
    """, (match_id,))

    players = cur.fetchall()

    if len(players) not in (2, 4):
        return {"status": "invalid_player_count"}

    # Korrekt holdfordeling
    if len(players) == 2:
        home_players = [
            p for p in players
            if int(p["PlayerNumber"]) == 1
        ]

        away_players = [
            p for p in players
            if int(p["PlayerNumber"]) == 2
        ]

    else:
        home_players = [
            p for p in players
            if int(p["PlayerNumber"]) in (1, 2)
        ]

        away_players = [
            p for p in players
            if int(p["PlayerNumber"]) in (3, 4)
        ]

    if not home_players or not away_players:
        return {"status": "invalid_teams"}

    # 4. Find relevante rating-scopes
    scopes = get_match_rating_scopes(cur, match_id)

    processed_scopes = 0

    for scope in scopes:

        scope_type = scope["ScopeType"]
        group_id = scope["GroupID"]
        match_type_id = scope["MatchTypeID"]

        # 5. Beskyt mod dobbeltberegning
        cur.execute("""
            INSERT IGNORE INTO PlayerRatingMatchScope
            (
                MatchID,
                ScopeType,
                GroupID,
                MatchTypeID,
                HomeWon,
                KFactor
            )
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (
            match_id,
            scope_type,
            group_id,
            match_type_id,
            home_won,
            K_FACTOR
        ))

        if cur.rowcount != 1:
            continue

        # 6. Hent eksisterende ratings
        player_ratings = {}

        for player in players:
            player_id = int(player["PlayerID"])

            cur.execute("""
                SELECT Rating
                FROM PlayerRatingCurrent
                WHERE PlayerID = %s
                  AND ScopeType = %s
                  AND GroupID = %s
                  AND MatchTypeID = %s
                LIMIT 1
                FOR UPDATE
            """, (
                player_id,
                scope_type,
                group_id,
                match_type_id
            ))

            rating_row = cur.fetchone()

            player_ratings[player_id] = (
                float(rating_row["Rating"])
                if rating_row else 1500.0
            )

        # 7. Beregn holdenes gennemsnitsrating
        home_avg = sum(
            player_ratings[int(p["PlayerID"])]
            for p in home_players
        ) / len(home_players)

        away_avg = sum(
            player_ratings[int(p["PlayerID"])]
            for p in away_players
        ) / len(away_players)

        # 8. Beregn forventet resultat
        expected_home = 1 / (
            1 + 10 ** ((away_avg - home_avg) / 400)
        )

        expected_away = 1 - expected_home

        actual_home = 1.0 if home_won else 0.0
        actual_away = 1.0 - actual_home

        home_change = K_FACTOR * (
            actual_home - expected_home
        )

        away_change = K_FACTOR * (
            actual_away - expected_away
        )

        # 9. Opdater hver spiller
        for player in players:

            player_id = int(player["PlayerID"])

            is_home = player in home_players

            rating_before = player_ratings[player_id]

            rating_change = (
                home_change if is_home else away_change
            )

            rating_change = round(rating_change, 2)

            rating_after = round(
                rating_before + rating_change,
                2
            )

            team = "HOME" if is_home else "AWAY"

            # Gem historik
            cur.execute("""
                INSERT INTO PlayerRatingHistory
                (
                    MatchID,
                    GroupID,
                    PlayerID,
                    Team,
                    RatingBefore,
                    RatingAfter,
                    RatingChange,
                    ScopeType,
                    MatchTypeID
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                match_id,
                group_id,
                player_id,
                team,
                rating_before,
                rating_after,
                rating_change,
                scope_type,
                match_type_id
            ))

            # Opdater aktuel rating
            cur.execute("""
                INSERT INTO PlayerRatingCurrent
                (
                    PlayerID,
                    ScopeType,
                    GroupID,
                    MatchTypeID,
                    Rating,
                    MatchesPlayed
                )
                VALUES (%s, %s, %s, %s, %s, 1)
                ON DUPLICATE KEY UPDATE
                    Rating = VALUES(Rating),
                    MatchesPlayed = MatchesPlayed + 1
            """, (
                player_id,
                scope_type,
                group_id,
                match_type_id,
                rating_after
            ))

        processed_scopes += 1

    return {
        "status": "ok",
        "match_id": match_id,
        "processed_scopes": processed_scopes
    }







@app.post("/admin/test-rating/{match_id}")
def test_rating(
    match_id: int,
    authorization: str | None = Header(default=None)
):
    require_super_admin(authorization)

    conn = get_conn()
    cur = conn.cursor()

    try:
        result = process_match_rating(cur, match_id)

        conn.commit()

        return result

    except Exception as e:
        conn.rollback()
        print("RATING TEST ERROR:", str(e), flush=True)

        raise HTTPException(
            status_code=500,
            detail=str(e)
        )

    finally:
        conn.close()










# ---------- MODELS ----------
class MatchCreate(BaseModel):
    match_type_id: int
    match_gamemode_id: int
    players: List[int]
    public_token: Optional[str] = None
    team_a_button: str | None = None
    team_b_button: str | None = None
    server_match_player_id: int




class MatchPlayersCheck(BaseModel):
    players: List[int]

class OrganizationCreate(BaseModel):
    club_name: str



class UserUpdate(BaseModel):
    name: str | None = None
    email: str | None = None
    has_flic: int | None = None
    button_id: str | None = None


# ---------- FOLLOW USER ----------

@app.post("/{follower_id}/follow/{followed_id}")
def follow_user(follower_id: int, followed_id: int):

    if follower_id == followed_id:
        return {"error": "Du kan ikke følge dig selv"}

    conn = get_conn()
    cur = conn.cursor()

    try:
        # Kontroller at begge brugere findes
        cur.execute("""
            SELECT ID
            FROM 
            WHERE ID IN (%s, %s)
        """, (follower_id, followed_id))

        users = cur.fetchall()

        if len(users) != 2:
            return {"error": "Bruger ikke fundet"}

        # Opret follow-relation
        cur.execute("""
            INSERT IGNORE INTO UserFollow
                (FollowerUserID, FollowedUserID)
            VALUES (%s, %s)
        """, (follower_id, followed_id))

        conn.commit()

        return {
            "status": "ok",
            "following": True,
            "already_following": cur.rowcount == 0
        }

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()


# =====================================================
# SSE EVENT STREAM
# =====================================================

# =====================================================
# SSE CLIENTS
# =====================================================
clients = []

# =====================================================
# SSE EVENT STREAM (FIXET VERSION)
# =====================================================
@app.get("/flic-events")
async def flic_events():
    queue = asyncio.Queue()
    clients.append(queue)
    
    print("🔥 CLIENT CONNECTED")
    print("🔥 TOTAL CLIENTS:", len(clients))
    print("🔥 INSTANCE ID:", os.getenv("RAILWAY_SERVICE_ID"))
    async def event_generator():
        try:
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=25)
                    yield f"data: {json.dumps(data)}\n\n"
                except asyncio.TimeoutError:
                    # 🔥 keep-alive ping (MEGET vigtigt for mobile/Samsung)
                    yield "data: {}\n\n"
        finally:
            clients.remove(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )

# =====================================================
# BROADCAST FUNCTIONS (beholdt)
# =====================================================
def broadcast_flic(button_id):
    print("PAIR EVENT:", button_id, flush=True)
   
    for queue in clients:
        queue.put_nowait({
            "type": "pairing",
            "flic_id": button_id
        })
  

def broadcast_known(button_id, player_id, name):
    print("🔥 BROADCAST KNOWN", button_id, player_id, name, flush=True)
    print("🔥 CLIENTS:", len(clients), flush=True)
    
    for queue in clients:
        print("🔥 SENDER TIL CLIENT", flush=True)
        
        queue.put_nowait({
            "type": "known",
            "flic_id": button_id,
            "player_id": player_id,
            "name": name
        })

def broadcast_corporate(button_id, description):
    print("CORPORATE EVENT:", button_id, description, flush=True)

    for queue in clients:
        queue.put_nowait({
            "type": "corporate",
            "flic_id": button_id,
            "description": description
        })

# =====================================================
# MATCH ENDED EVENT (tilføj denne hvis ikke allerede)
# =====================================================
def broadcast_match_end(token):
    print("🔥 BROADCAST CALLED")
    print("🔥 CLIENT COUNT:", len(clients))

    for queue in clients:
        queue.put_nowait({
            "type": "matchEnded",
            "token": token
        })
      



# =====================================================
# CLOSE FINISHED MATCHES
# (placeholder så scheduler ikke crasher)
# =====================================================

def close_finished_matches():
    print("🔥 Scheduler tick", flush=True)
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
                        
            UPDATE MatchHeader mh
            LEFT JOIN (
                SELECT
                MatchHeaderID,
                MAX(Timestamp) AS LastPoint
                FROM MatchDetailPoint
                WHERE Deleted = 0
                GROUP BY MatchHeaderID
            ) md ON md.MatchHeaderID = mh.ID

            SET mh.Status = 'Closed'

            WHERE mh.Status IN ( 'Live','Paused','SystemPaused','ManualPaused')
            AND COALESCE(
                  mh.PausedAt,
                  md.LastPoint,
                  mh.StartedAt
                ) < NOW() - INTERVAL 10 MINUTE;

           
        """)
        conn.commit()
    finally:
        conn.close()


# =====================================================
# USERS
# =====================================================




@app.get("/player-active-match/{player_id}")
def player_active_match(player_id: int):

    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        SELECT 
            u.Navn,
            mh.ID as match_id,
            mh.TableID
        FROM MatchPlayers mp
        JOIN MatchHeader mh ON mh.ID = mp.MatchID
        JOIN Users u ON u.ID = mp.PlayerID
        WHERE mp.PlayerID = %s
        AND mh.Status IN ('Live','FinishedPending')  
        LIMIT 1
    """, (player_id,))

    row = cur.fetchone()

    conn.close()

    if row:
        return {
            "active": True,
            "name": row["Navn"],
            "match_id": row["match_id"],
            "table_id": row["TableID"]
        }

    return {
        "active": False
    }








@app.get("/profile/me")
def get_my_profile(authorization: str | None = Header(default=None)):

    user = get_current_user(authorization)

    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT
                ID AS user_id,
                Navn AS name,
                CONCAT('/avatars/', ID, '.png') AS avatar,
                IF(ButtonID IS NULL, 0, 1) AS has_flic,
                MatchEmailNotifications AS match_email_notifications
            FROM Users
            WHERE ID = %s
            LIMIT 1
        """, (user["user_id"],))

        profile = cur.fetchone()

        if not profile:
            raise HTTPException(
                status_code=404,
                detail="User profile not found"
            )

        profile["email"] = user["email"]
        profile["match_email_notifications"] = bool(
            profile["match_email_notifications"]
        )

        return profile

    finally:
        conn.close()


class ProfileUpdate(BaseModel):
    name: str | None = None
    match_email_notifications: bool | None = None


@app.put("/profile/me")
def update_my_profile(
    data: ProfileUpdate,
    authorization: str | None = Header(default=None)
):
    user = get_current_user(authorization)

    conn = get_conn()
    cur = conn.cursor()

    try:
        # Opdater navn, hvis det er sendt med
        if data.name is not None:
            name = data.name.strip()

            if not name:
                raise HTTPException(
                    status_code=400,
                    detail="Navn må ikke være tomt"
                )

            if len(name) > 100:
                raise HTTPException(
                    status_code=400,
                    detail="Navnet må maksimalt være 100 tegn"
                )

            cur.execute("""
                UPDATE Users
                SET Navn = %s
                WHERE ID = %s
            """, (name, user["user_id"]))

        # Opdater mailindstilling, hvis den er sendt med
        if data.match_email_notifications is not None:
            cur.execute("""
                UPDATE Users
                SET MatchEmailNotifications = %s
                WHERE ID = %s
            """, (
                int(data.match_email_notifications),
                user["user_id"]
            ))

        conn.commit()

        # Hent den aktuelle værdi
        cur.execute("""
            SELECT
                Navn AS name,
                MatchEmailNotifications AS match_email_notifications
            FROM Users
            WHERE ID = %s
            LIMIT 1
        """, (user["user_id"],))

        profile = cur.fetchone()

        return {
            "status": "ok",
            "name": profile["name"],
            "match_email_notifications": bool(
                profile["match_email_notifications"]
            )
        }

    except HTTPException:
        conn.rollback()
        raise

    except Exception as e:
        conn.rollback()
        print("PROFILE UPDATE ERROR:", str(e), flush=True)

        raise HTTPException(
            status_code=500,
            detail="Kunne ikke opdatere profil"
        )

    finally:
        conn.close()







# ---------- CREATE USER + AVATAR ----------

@app.post("/users")
async def create_user(
    name: str = Form(...),
    email: str = Form(...),
    group_ids: str = Form(...),
    avatar: UploadFile | None = File(None),
    authorization: str | None = Header(default=None)
):
    user = get_current_user(authorization)

    is_super_admin = user["global_role"] == "SUPER_ADMIN"

    admin_club_ids = [
        club["club_id"]
        for club in user["clubs"]
        if club["role"] == "CLUB_ADMIN"
    ]

    try:
        selected_group_ids = list({
            int(group_id)
            for group_id in group_ids.split(",")
            if group_id.strip()
        })
    except ValueError:
        raise HTTPException(status_code=400, detail="Ugyldigt gruppe-ID")

    if not selected_group_ids:
        raise HTTPException(
            status_code=400,
            detail="Vælg mindst én gruppe"
        )

    conn = get_conn()
    cur = conn.cursor()

    try:
        placeholders = ",".join(["%s"] * len(selected_group_ids))

        cur.execute(f"""
            SELECT ID
            FROM PlayerGroups
            WHERE ID IN ({placeholders})
        """, tuple(selected_group_ids))

        allowed_groups = {
            row["ID"] for row in cur.fetchall()
        }

        if allowed_groups != set(selected_group_ids):
            raise HTTPException(
                status_code=403,
                detail="En eller flere grupper findes ikke"
            )

        if not is_super_admin:

            access_conditions = [
                "pg.CreatedByUserID = %s"
            ]

            access_params = [
                user["user_id"]
            ]

            if admin_club_ids:
                access_conditions.append(
                    f"cc.ClubID IN ({','.join(['%s'] * len(admin_club_ids))})"
                )
                access_params.extend(admin_club_ids)

            cur.execute(f"""
                SELECT pg.ID
                FROM PlayerGroups pg
                LEFT JOIN CustomerClub cc
                    ON cc.ID = pg.ClubID
                WHERE pg.ID IN ({placeholders})
                  AND (
                      {" OR ".join(access_conditions)}
                  )
            """, tuple(selected_group_ids) + tuple(access_params))

            authorized_groups = {
                row["ID"] for row in cur.fetchall()
            }

            if authorized_groups != set(selected_group_ids):
                raise HTTPException(
                    status_code=403,
                    detail="Du har ikke adgang til alle valgte grupper"
                )

        # Opret spiller
        email = email.strip().lower()

        cur.execute(
            """
            INSERT INTO Users (Navn, Email)
            VALUES (%s, %s)
            """,
            (name, email)
        )

        user_id = cur.lastrowid

        # Opret automatisk en aktiv USER-konto
        cur.execute(
            """
            INSERT INTO UserAccounts (UserID, GlobalRole)
            VALUES (%s, 'USER')
            """,
            (user_id,)
        )

        account_id = cur.lastrowid

        # Opret global Elo-rating med startværdi 1500
        cur.execute(
            """
            INSERT INTO PlayerRatingCurrent
                (PlayerID, GroupID, Rating, MatchesPlayed, ScopeType, MatchTypeID)
            VALUES (%s, 0, 1500.00, 0, 'GLOBAL', 0)
            """,
            (user_id,)
        )

        # Tilknyt e-mailen som primær, personlig og ikke-verificeret
        cur.execute(
            """
            INSERT INTO UserEmails
                (UserAccountID, Email, EmailType, IsVerified, IsPrimary)
            VALUES (%s, %s, 'PERSONAL', FALSE, TRUE)
            """,
            (account_id, email)
        )

        # Tilknyt spilleren til grupperne
        for group_id in selected_group_ids:
            cur.execute("""
                INSERT INTO PlayerGroupMembers (PlayerID, GroupID)
                VALUES (%s, %s)
            """, (user_id, group_id))

        # Gem avatar
        if avatar:
            os.makedirs("avatars", exist_ok=True)
            path = f"avatars/{user_id}.png"

            with open(path, "wb") as f:
                f.write(await avatar.read())

        conn.commit()

        return {
            "status": "ok",
            "user_id": user_id
        }

    except HTTPException:
        conn.rollback()
        raise

    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))

    finally:
        conn.close()


# ---------- UPDATE USER ----------



# ---------- UPDATE USER (SUPER_ADMIN ONLY) ----------

@app.put("/users/{user_id}")
async def update_user(
    user_id: int,
    data: UserUpdate,
    authorization: str | None = Header(default=None)
):
    require_super_admin(authorization)

    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT ID
            FROM Users
            WHERE ID = %s
            LIMIT 1
        """, (user_id,))

        if not cur.fetchone():
            raise HTTPException(
                status_code=404,
                detail="User not found"
            )

        if data.name is not None:
            cur.execute("""
                UPDATE Users
                SET Navn = %s
                WHERE ID = %s
            """, (data.name, user_id))

        if data.has_flic == 0:
            cur.execute("""
                UPDATE Users
                SET ButtonID = NULL
                WHERE ID = %s
            """, (user_id,))

        if data.button_id:
            cur.execute("""
                UPDATE Users
                SET ButtonID = %s
                WHERE ID = %s
            """, (data.button_id, user_id))

        conn.commit()

        return {"status": "ok"}

    except HTTPException:
        conn.rollback()
        raise

    except Exception:
        conn.rollback()
        raise HTTPException(
            status_code=500,
            detail="Kunne ikke opdatere bruger"
        )

    finally:
        conn.close()






# ---------- CHECK UNFINISHED MATCHES ----------
@app.post("/check-unfinished-matches")
def check_unfinished_matches(data: MatchPlayersCheck):

    if not data.players:
        return {"matches": []}

    conn = get_conn()
    cur = conn.cursor()

    try:
        player_ids = list(set(data.players))
        placeholders = ",".join(["%s"] * len(player_ids))

        cur.execute(f"""
            SELECT
                mh.ID AS match_id,
                mh.TableID,
                mh.Status,
                mh.StartedAt,
                COUNT(DISTINCT mp.PlayerID) AS player_count
            FROM MatchHeader mh
            JOIN MatchPlayers mp
                ON mp.MatchID = mh.ID
            WHERE mp.PlayerID IN ({placeholders})
              AND mh.IsCompleted = 0
            GROUP BY
                mh.ID,
                mh.TableID,
                mh.Status,
                mh.StartedAt
            HAVING COUNT(DISTINCT mp.PlayerID) = %s
            ORDER BY mh.ID DESC
        """, (*player_ids, len(player_ids)))

        matches = cur.fetchall()

        for match in matches:

            # Hent spillere
            cur.execute("""
                SELECT
                    mp.PlayerID,
                    mp.PlayerNumber,
                    u.Navn
                FROM MatchPlayers mp
                JOIN Users u
                    ON u.ID = mp.PlayerID
                WHERE mp.MatchID = %s
                ORDER BY mp.PlayerNumber
            """, (match["match_id"],))

            players = cur.fetchall()

            match["players"] = players

            # Hent aktuel stilling
            cur.execute("""
                SELECT
                    COALESCE(HomeSet, 0) AS HomeSet,
                    COALESCE(AwaySet, 0) AS AwaySet,
                    COALESCE(HomeGame, 0) AS HomeGame,
                    COALESCE(AwayGame, 0) AS AwayGame,
                    COALESCE(HomeTeamPoint, 0) AS HomeTeamPoint,
                    COALESCE(AwayTeamPoint, 0) AS AwayTeamPoint
                FROM MatchesScoreActual
                WHERE MatchHeaderID = %s
                LIMIT 1
            """, (match["match_id"],))

            score = cur.fetchone()

            match["score"] = score or {
                "HomeSet": 0,
                "AwaySet": 0,
                "HomeGame": 0,
                "AwayGame": 0,
                "HomeTeamPoint": 0,
                "AwayTeamPoint": 0
            }

        return {"matches": matches}

    except Exception as e:
        print("CHECK UNFINISHED MATCHES ERROR:", str(e))
        conn.rollback()
        return {"error": str(e)}

    finally:
        cur.close()
        conn.close()













@app.post("/resume-match/{match_id}")
def resume_match(match_id: int):

    conn = get_conn()
    cur = conn.cursor()

    try:
        # Hent kampstatus og tidspunkt for seneste aktivitet
        cur.execute("""
            SELECT
                mh.Status,
                mh.IsCompleted,

                CASE
                    WHEN TIMESTAMPDIFF(
                        MINUTE,
                        COALESCE(md.LastPoint, mh.StartedAt),
                        NOW()
                    ) > 20
                    THEN 1
                    ELSE 0
                END AS NeedsFreshTimeout

            FROM MatchHeader mh

            LEFT JOIN (
                SELECT
                    MatchHeaderID,
                    MAX(Timestamp) AS LastPoint
                FROM MatchDetailPoint
                WHERE Deleted = 0
                GROUP BY MatchHeaderID
            ) md ON md.MatchHeaderID = mh.ID

            WHERE mh.ID = %s
            LIMIT 1
        """, (match_id,))

        match = cur.fetchone()

        if not match:
            return {"status": "not_found"}

        if match["IsCompleted"]:
            return {"status": "completed"}

        if match["Status"] == "Live":
            return {"status": "already_live"}

        if match["Status"] not in [
            "Closed",
            "Paused",
            "ManualPaused",
            "SystemPaused"
        ]:
            return {"status": "invalid_status"}

        # Hvis seneste aktivitet er over 20 minutter gammel,
        # starter de 10 minutter forfra fra genoptagelsen.
        # Ellers nulstilles PausedAt, så LastPoint anvendes.
        cur.execute("""
            UPDATE MatchHeader
            SET
                Status = 'Live',
                PausedAt = CASE
                    WHEN %s = 1 THEN NOW()
                    ELSE NULL
                END
            WHERE ID = %s
              AND IsCompleted = 0
        """, (
            match["NeedsFreshTimeout"],
            match_id
        ))

        conn.commit()

        # Send statusændring til tilsluttede klienter
        for queue in clients:
            queue.put_nowait({
                "type": "matchStatusChanged",
                "match_id": match_id,
                "status": "Live"
            })

        return {
            "status": "Live",
            "fresh_timeout": bool(match["NeedsFreshTimeout"])
        }

    except Exception as e:
        conn.rollback()
        print("RESUME MATCH ERROR:", str(e))
        return {"error": str(e)}

    finally:
        cur.close()
        conn.close()







def send_match_notification(match_id, player_names):
    try:
        api_key = os.getenv("RESEND_API_KEY")

        if not api_key:
            raise RuntimeError("RESEND_API_KEY is missing")

        resend.api_key = api_key

        players_html = "".join(
            f"<li>{name}</li>" for name in player_names
        )

        resend.Emails.send({
            "from": "PushIT <kampe@pushit.games>",
            "to": ["clauslinefrederikmille@gmail.com"],
            "subject": f"Ny kamp startet – Match #{match_id}",
            "html": f"""
                <h2>Ny kamp startet på PushIT</h2>
                <p><strong>Kamp-ID:</strong> {match_id}</p>
                <p><strong>Spillere:</strong></p>
                <ul>{players_html}</ul>
            """
        })

    except Exception as e:
        print(f"Match notification failed: {e}")











def send_match_completed_notification(match_id):
    conn = None

    try:
        api_key = os.getenv("RESEND_API_KEY")

        if not api_key:
            raise RuntimeError("RESEND_API_KEY is missing")

        conn = get_conn()
        cur = conn.cursor()

        cur.execute("""
            SELECT DISTINCT
                u.ID AS UserID,
                u.Navn AS PlayerName,
                ue.Email
            FROM MatchPlayers mp
            JOIN Users u
                ON u.ID = mp.PlayerID
            JOIN UserAccounts ua
                ON ua.UserID = u.ID
               AND ua.IsActive = 1
            JOIN UserEmails ue
                ON ue.UserAccountID = ua.ID
               AND ue.IsVerified = 1
               AND ue.IsPrimary = 1
               AND ue.EmailType = 'PERSONAL'
            WHERE mp.MatchID = %s
              AND u.MatchEmailNotifications = 1
        """, (match_id,))

        players = cur.fetchall()

    except Exception as e:
        print(
            f"Could not find match email recipients for match {match_id}: {e}",
            flush=True
        )
        return

    finally:
        if conn:
            conn.close()

    if not players:
        print(
            f"No email recipients for completed match {match_id}",
            flush=True
        )
        return

    resend.api_key = api_key

    match_url = (
        f"https://pushit.games/player_stats"
        f"?matchId={match_id}&tab=sets&shared=1"
    )

    for player in players:
        try:
            player_name = html.escape(player["PlayerName"] or "Spiller")

            resend.Emails.send({
                "from": "PushIT <kampe@pushit.games>",
                "to": [player["Email"]],
                "subject": f"Kampen er afsluttet – PushIT #{match_id}",
                "html": f"""
                    <div style="font-family: Arial, sans-serif; color: #222;">
                        <h2>Din kamp er afsluttet!</h2>

                        <p>Hej {player_name}</p>

                        <p>
                            En kamp, du deltog i, er nu afsluttet.
                        </p>

                        <p>
                            <a href="{match_url}"
                               style="
                                   display: inline-block;
                                   padding: 12px 22px;
                                   background: #2563eb;
                                   color: white;
                                   text-decoration: none;
                                   border-radius: 6px;
                               ">
                                Se kampens resultat
                            </a>
                        </p>

                        <p>Venlig hilsen<br>PushIT</p>
                    </div>
                """
            })

            print(
                f"Match completion email sent to {player['Email']} "
                f"for match {match_id}",
                flush=True
            )

        except Exception as e:
            print(
                f"Match completion email failed for "
                f"{player['Email']}: {e}",
                flush=True
            )











# ---------- CREATE MATCH ----------
@app.post("/MatchHeaderInsert/")
async def create_match(data: MatchCreate):
    conn = get_conn()
    cur = conn.cursor()

    try:
        # 🔎 check om spillere allerede er i aktiv kamp
        format_strings = ','.join(['%s'] * len(data.players))

        cur.execute(f"""
        SELECT 
               u.Navn,
               mh.ID AS match_id,
               mh.TableID
        FROM MatchPlayers mp
        JOIN MatchHeader mh ON mh.ID = mp.MatchID
        JOIN Users u ON u.ID = mp.PlayerID
        WHERE mp.PlayerID IN ({format_strings})
        AND mh.Status IN ('Live','FinishedPending')
        LIMIT 1
        """, tuple(data.players))

        existing = cur.fetchone()
        if existing:
            return {
                "error": f"{existing['Navn']} spiller allerede på bane {existing['TableID']} (match {existing['match_id']})"
            }

        # 🔥 OPTIONAL TOKEN
        table_id = None

        if data.public_token and data.public_token.strip():
            cur.execute("""
                SELECT ID
                FROM CustomerClub
                WHERE PublicToken = %s
                LIMIT 1
            """, (data.public_token,))
            
            table = cur.fetchone()

            if table:
                table_id = table["ID"]

        # 🔥 INSERT MATCH
        cur.execute("""
        INSERT INTO MatchHeader 
            (TableID, MatchTypeID, MatchGameModeID, PublicToken, Team1ButtonID,
    Team2ButtonID, StartingServerMatchPlayerID,Status, StartedAt, Timestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s,'Live', NOW(), NOW())
        """, (
            table_id,
            data.match_type_id,
            data.match_gamemode_id,
            data.public_token if data.public_token else None,
            data.team_a_button,
            data.team_b_button,
            data.server_match_player_id
        ))

        match_id = cur.lastrowid

        if not match_id:
            conn.rollback()
            return {"error": "Match blev ikke oprettet"}

 
        # 🔥 indsæt spillere inkl. snapshot af ButtonID
        player_number = 1
        for player_id in data.players:
            cur.execute("""
                INSERT INTO MatchPlayers (MatchID, PlayerID, PlayerNumber, ButtonID, Timestamp)
                SELECT
                    %s,
                    ID,
                    %s,
                    ButtonID,
                    NOW()
                FROM Users
                WHERE ID = %s
            """, (match_id, player_number, player_id))

            if cur.rowcount != 1:
                raise Exception(f"Kunne ikke indsætte spiller {player_id} i MatchPlayers")

            player_number += 1










        
        
        
        conn.commit()

        # Send mail om ny kamp – må ikke påvirke kampoprettelsen
        send_match_notification(match_id, [])
        
        return {"match_id": match_id}

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()

# ---------- LIVESCORE ----------







def calculate_padel_server(cur, match_id, score, players, starting_server_id):
    """
    Beregner næste server i padel ud fra hele kampens historik.
    Håndterer både 1v1 og 2v2.
    """

    if not starting_server_id or not players:
        return None

    starting_server_id = int(starting_server_id)

    # Hent hele kampens point-historik
    cur.execute("""
        SELECT
            ID,
            HomeTeamPoint,
            AwayTeamPoint,
            HomeGame,
            AwayGame,
            HomeSet,
            AwaySet,
            ClosedRow
        FROM MatchDetailPoint
        WHERE MatchHeaderID = %s
          AND Deleted = 0
        ORDER BY ID
    """, (match_id,))

    history = cur.fetchall()

    # Tæl afsluttede games, inklusive det sidste game ved sætskifte.
    # En game-afslutning tælles kun, når:
    # - ClosedRow = 1
    # - setscoren er uændret fra forrige række
    # - samlet antal games er steget med 1
    completed_games = 0
    previous_row = None

    for row in history:
        if previous_row is not None:
            same_set = (
                int(row["HomeSet"] or 0) == int(previous_row["HomeSet"] or 0)
                and
                int(row["AwaySet"] or 0) == int(previous_row["AwaySet"] or 0)
            )

            previous_games = (
                int(previous_row["HomeGame"] or 0)
                + int(previous_row["AwayGame"] or 0)
            )

            current_games = (
                int(row["HomeGame"] or 0)
                + int(row["AwayGame"] or 0)
            )

                        
            if (
            int(row["ClosedRow"] or 0) == 1
            and (
                (
                    same_set
                    and current_games == previous_games + 1
                )
                or (
                    not same_set
                    and current_games == 0
                    and previous_games > 0
                )
            )
            ):
                completed_games += 1


            

        previous_row = row

    # Find startserverens position i spillerne
    start_player = next(
        (
            p for p in players
            if int(p["PlayerID"]) == starting_server_id
        ),
        None
    )

    if start_player is None:
        return None

    # Aktuel score
    home_game = int(score.get("HomeGame") or 0)
    away_game = int(score.get("AwayGame") or 0)

    home_points = int(score.get("HomeTeamPoint") or 0)
    away_points = int(score.get("AwayTeamPoint") or 0)

    # -------------------------------------------------
    # 1v1
    # -------------------------------------------------
    if len(players) == 2:

        ordered_players = [
            int(p["PlayerID"])
            for p in sorted(players, key=lambda p: int(p["PlayerNumber"]))
        ]

        start_index = ordered_players.index(starting_server_id)

        # Tie-break ved 6-6
        if home_game == 6 and away_game == 6:

            tb_start_index = (
                start_index + completed_games
            ) % 2

            total_tb_points = home_points + away_points

            if total_tb_points == 0:
                server_offset = 0
            else:
                server_offset = 1 + (total_tb_points - 1) // 2

            server_index = (
                tb_start_index + server_offset
            ) % 2

        else:
            server_index = (
                start_index + completed_games
            ) % 2

        return ordered_players[server_index]

    # -------------------------------------------------
    # 2v2
    # -------------------------------------------------
    if len(players) == 4:

        player_by_number = {
            int(p["PlayerNumber"]): int(p["PlayerID"])
            for p in players
        }

        start_number = int(start_player["PlayerNumber"])

        if start_number in (1, 2):
            teammate = 2 if start_number == 1 else 1
            opponent_1 = 3
            opponent_2 = 4
        else:
            teammate = 4 if start_number == 3 else 3
            opponent_1 = 1
            opponent_2 = 2

        server_order = [
            player_by_number[start_number],
            player_by_number[opponent_1],
            player_by_number[teammate],
            player_by_number[opponent_2]
        ]

        # Tie-break ved 6-6
        if home_game == 6 and away_game == 6:

            tb_start_index = completed_games % 4
            total_tb_points = home_points + away_points

            if total_tb_points == 0:
                server_offset = 0
            else:
                server_offset = 1 + (total_tb_points - 1) // 2

            server_index = (
                tb_start_index + server_offset
            ) % 4

        else:
            server_index = completed_games % 4

        return server_order[server_index]

    return None





def debug_padel_server_history(cur, match_id, players, starting_server_id):
    """
    Debug: Viser beregnet server for hvert historisk point.
    Sammenlignes med SQL-reference for kamp 624.
    """

    if not starting_server_id or not players:
        return []

    starting_server_id = int(starting_server_id)

    cur.execute("""
        SELECT
            ID,
            HomeTeamPoint,
            AwayTeamPoint,
            HomeGame,
            AwayGame,
            HomeSet,
            AwaySet,
            ClosedRow
        FROM MatchDetailPoint
        WHERE MatchHeaderID = %s
          AND Deleted = 0
        ORDER BY ID
    """, (match_id,))

    history = cur.fetchall()

    start_player = next(
        (
            p for p in players
            if int(p["PlayerID"]) == starting_server_id
        ),
        None
    )

    if start_player is None:
        return []

    player_by_number = {
        int(p["PlayerNumber"]): int(p["PlayerID"])
        for p in players
    }

    result = []
    completed_games = 0
    previous_row = None

    # Serverrækkefølge
    if len(players) == 4:
        start_number = int(start_player["PlayerNumber"])

        if start_number in (1, 2):
            teammate = 2 if start_number == 1 else 1
            opponent_1 = 3
            opponent_2 = 4
        else:
            teammate = 4 if start_number == 3 else 3
            opponent_1 = 1
            opponent_2 = 2

        server_order = [
            player_by_number[start_number],
            player_by_number[opponent_1],
            player_by_number[teammate],
            player_by_number[opponent_2]
        ]

    elif len(players) == 2:
        server_order = [
            int(p["PlayerID"])
            for p in sorted(
                players,
                key=lambda p: int(p["PlayerNumber"])
            )
        ]

    else:
        return []

    player_count = len(server_order)

    for row in history:

        home_game = int(row["HomeGame"] or 0)
        away_game = int(row["AwayGame"] or 0)

        home_points = int(row["HomeTeamPoint"] or 0)
        away_points = int(row["AwayTeamPoint"] or 0)

        # Beregn server for det aktuelle historiske point
        if home_game == 6 and away_game == 6:

            if (
                previous_row is not None
                and int(previous_row["HomeGame"] or 0) == 6
                and int(previous_row["AwayGame"] or 0) == 6
            ):
                previous_points = (
                    int(previous_row["HomeTeamPoint"] or 0)
                    + int(previous_row["AwayTeamPoint"] or 0)
                )

                server_offset = (
                    0 if previous_points == 0
                    else 1 + (previous_points - 1) // 2
                )
            else:
                server_offset = 0

            server_index = (
                completed_games + server_offset
            ) % player_count

        else:
            server_index = completed_games % player_count

        server_id = server_order[server_index]

        result.append({
            "PointID": row["ID"],
            "HomeSet": row["HomeSet"],
            "AwaySet": row["AwaySet"],
            "HomeGame": home_game,
            "AwayGame": away_game,
            "HomeTeamPoint": home_points,
            "AwayTeamPoint": away_points,
            "CompletedGamesBefore": completed_games,
            "ServerIndex": server_index,
            "ServerPlayerID": server_id
        })

        # Tæl afsluttet game efter at serveren for rækken er beregnet
        if previous_row is not None:

            same_set = (
                int(row["HomeSet"] or 0)
                == int(previous_row["HomeSet"] or 0)
                and
                int(row["AwaySet"] or 0)
                == int(previous_row["AwaySet"] or 0)
            )

            previous_games = (
                int(previous_row["HomeGame"] or 0)
                + int(previous_row["AwayGame"] or 0)
            )

            current_games = home_game + away_game

            

            

            if (
                int(row["ClosedRow"] or 0) == 1
                and (
                    (
                        same_set
                        and current_games == previous_games + 1
                    )
                    or (
                        not same_set
                        and current_games == 0
                        and previous_games > 0
                    )
                )
            ):
                completed_games += 1



        

        previous_row = row

    return result













@app.get("/debug/server-history/{match_id}")
def debug_server_history(match_id: int):

    conn = get_conn()
    cur = conn.cursor()

    try:
        # Hent kampens startserver
        cur.execute("""
            SELECT StartingServerMatchPlayerID
            FROM MatchHeader
            WHERE ID = %s
            LIMIT 1
        """, (match_id,))

        match = cur.fetchone()

        if not match:
            return {"error": "Kampen findes ikke"}

        starting_server_id = match["StartingServerMatchPlayerID"]

        # Hent kampens spillere
        cur.execute("""
            SELECT PlayerID, PlayerNumber
            FROM MatchPlayers
            WHERE MatchID = %s
            ORDER BY PlayerNumber
        """, (match_id,))

        players = cur.fetchall()

        # Beregn server for hvert historisk point
        result = debug_padel_server_history(
            cur,
            match_id,
            players,
            starting_server_id
        )

        return {
            "match_id": match_id,
            "starting_server_id": starting_server_id,
            "point_count": len(result),
            "server_history": result
        }

    finally:
        cur.close()
        conn.close()










@app.get("/api/server-stats/{match_id}")
def get_server_stats(match_id: int):
    conn = get_conn()
    cur = conn.cursor()

    try:
        # Hent kampens startserver
        cur.execute("""
            SELECT StartingServerMatchPlayerID, Status
            FROM MatchHeader
            WHERE ID = %s
            LIMIT 1
        """, (match_id,))

        match = cur.fetchone()

        if not match:
            return {"error": "Kampen findes ikke"}

        starting_server_id = match["StartingServerMatchPlayerID"]

        if not starting_server_id:
            return {"error": "Kampen har ingen registreret startserver"}

        # Hent kampens spillere
              


        cur.execute("""
            SELECT
                mp.PlayerID,
                mp.PlayerNumber,
                u.Navn AS PlayerName
            FROM MatchPlayers mp
            JOIN Users u ON u.ID = mp.PlayerID
            WHERE mp.MatchID = %s
            ORDER BY mp.PlayerNumber
        """, (match_id,))



        players = cur.fetchall()

        # Beregn serverhistorik med den eksisterende servermotor
        server_history = debug_padel_server_history(
            cur,
            match_id,
            players,
            starting_server_id
        )

# Hent den tilhørende pointhistorik
        cur.execute("""
            SELECT
                ID,
                HomeTeamPoint,
                AwayTeamPoint,
                HomeGame,
                AwayGame,
                HomeSet,
                AwaySet,
                ClosedRow
            FROM MatchDetailPoint
            WHERE MatchHeaderID = %s
              AND Deleted = 0
            ORDER BY ID
        """, (match_id,))

        history = cur.fetchall()
        # Initialiser statistik for hver spiller
        player_stats = {}

        for player in players:
            player_id = int(player["PlayerID"])


            # Initialiser statistik for hver spiller
            player_stats = {}

            for player in players:
                player_id = int(player["PlayerID"])
                player_number = int(player["PlayerNumber"])

                # Single: spiller 1 = hjemme, spiller 2 = ude
                # Double: spiller 1+2 = hjemme, spiller 3+4 = ude
                if len(players) == 2:
                    team = "home" if player_number == 1 else "away"
                else:
                    team = "home" if player_number <= 2 else "away"

                player_stats[player_id] = {
                "PlayerID": player_id,
                "PlayerNumber": player_number,
                "PlayerName": player["PlayerName"],
                "Team": team,
                "ServeGames": 0,
                "WonServeGames": 0,
                "LostServeGames": 0,
                "ServeHoldPct": None,
                "GoldenWins": 0,
                "GoldenBreaks": 0,
                "Breaks": 0,
            }











        # Gennemgå historikken
        for i in range(1, min(len(history), len(server_history))):

            row = history[i]
            previous = history[i - 1]

            # Kun afsluttede games
            if int(row["ClosedRow"] or 0) != 1:
                continue

            previous_games = (
                int(previous["HomeGame"] or 0)
                + int(previous["AwayGame"] or 0)
            )

            current_games = (
                int(row["HomeGame"] or 0)
                + int(row["AwayGame"] or 0)
            )

            previous_home_set = int(previous["HomeSet"] or 0)
            previous_away_set = int(previous["AwaySet"] or 0)

            current_home_set = int(row["HomeSet"] or 0)
            current_away_set = int(row["AwaySet"] or 0)

            # Find ud af om et game faktisk blev afsluttet
            same_set = (
                previous_home_set == current_home_set
                and previous_away_set == current_away_set
            )

            if same_set:
                if current_games != previous_games + 1:
                    continue

                home_won = (
                    int(row["HomeGame"] or 0)
                    > int(previous["HomeGame"] or 0)
                )

            else:
                if current_games != 0:
                    continue

                home_won = current_home_set > previous_home_set

            # Serveren findes i den eksisterende serverhistorik
            server_id = int(
                server_history[i]["ServerPlayerID"]
            )

            if server_id not in player_stats:
                continue

            stats = player_stats[server_id]
            server_team = stats["Team"]

            stats["ServeGames"] += 1

            server_won = (
                (server_team == "home" and home_won)
                or
                (server_team == "away" and not home_won)
            )

            if server_won:
                stats["WonServeGames"] += 1
            else:
                stats["LostServeGames"] += 1
                stats["Breaks"] += 1

            # Golden Point:
            # Undersøg om gamet tidligere nåede 40-40.


            

            # Find starten på det aktuelle game
            game_start = i - 1

            while game_start > 0:
                if int(history[game_start]["ClosedRow"] or 0) == 1:
                    break
                game_start -= 1

            game_rows = history[game_start + 1:i]





            

            golden_point_reached = any(
                int(game_row["HomeTeamPoint"] or 0) == 40
                and int(game_row["AwayTeamPoint"] or 0) == 40
                for game_row in game_rows
            )

           


            if golden_point_reached:
                if server_won:
                    stats["GoldenWins"] += 1
                else:
                    stats["GoldenBreaks"] += 1

        # Beregn Serve Hold %
        for stats in player_stats.values():

            if stats["ServeGames"] > 0:
                stats["ServeHoldPct"] = round(
                    stats["WonServeGames"]
                    / stats["ServeGames"] * 100,
                    1
                )

        # Samlet statistik for hjemme- og udehold
        home_stats = {
            "ServeGames": 0,
            "WonServeGames": 0,
            "LostServeGames": 0,
            "GoldenWins": 0,
            "GoldenBreaks": 0,
            "Breaks": 0
        }

        away_stats = {
            "ServeGames": 0,
            "WonServeGames": 0,
            "LostServeGames": 0,
            "GoldenWins": 0,
            "GoldenBreaks": 0,
            "Breaks": 0
        }

        for stats in player_stats.values():

            target = (
                home_stats
                if stats["Team"] == "home"
                else away_stats
            )

            target["ServeGames"] += stats["ServeGames"]
            target["WonServeGames"] += stats["WonServeGames"]
            target["LostServeGames"] += stats["LostServeGames"]
            target["GoldenWins"] += stats["GoldenWins"]
            target["GoldenBreaks"] += stats["GoldenBreaks"]
            target["Breaks"] += stats["Breaks"]
            

        for team_stats in (home_stats, away_stats):

            if team_stats["ServeGames"] > 0:
                team_stats["ServeHoldPct"] = round(
                    team_stats["WonServeGames"]
                    / team_stats["ServeGames"] * 100,
                    1
                )
            else:
                team_stats["ServeHoldPct"] = None

        return {
            "match_id": match_id,
            "status": match["Status"],
            "players": list(player_stats.values()),
            "home": home_stats,
            "away": away_stats
        }

    finally:
        cur.close()
        conn.close()









def get_current_server(cur, match_id, score, players):
    """
    Fælles indgang til servermotoren.
    Sportsregler vælges ud fra kampens MatchTypeID.
    """

    cur.execute("""
        SELECT
            MatchTypeID,
            StartingServerMatchPlayerID
        FROM MatchHeader
        WHERE ID = %s
        LIMIT 1
    """, (match_id,))

    match_info = cur.fetchone()

    if not match_info:
        return None

    match_type_id = int(match_info["MatchTypeID"])
    starting_server_id = match_info["StartingServerMatchPlayerID"]

    if starting_server_id is None:
        return None

    # MatchTypeID 6 er bordtennis.
    # Bordtennis får sin egen beregner i næste trin.
    if match_type_id == 6:
        return None

    return calculate_padel_server(
        cur,
        match_id,
        score,
        players,
        starting_server_id
    )
















@app.get("/MatchLivescore/{match_id}")
def read_match_livescore(match_id: int):
    conn = get_conn()
    cur = conn.cursor()

    try:
        # =====================================================
        # HENT SCORE OG MATCH TYPE
        # =====================================================
        cur.execute("""
            SELECT
                mh.ID AS MatchHeaderID,
                mh.StartingServerMatchPlayerID,
                COALESCE(msa.HomeTeamPoint, 0) AS HomeTeamPoint,
                COALESCE(msa.HomeGame, 0) AS HomeGame,
                COALESCE(msa.HomeSet, 0) AS HomeSet,
                COALESCE(msa.AwayTeamPoint, 0) AS AwayTeamPoint,
                COALESCE(msa.AwayGame, 0) AS AwayGame,
                COALESCE(msa.AwaySet, 0) AS AwaySet,
                mt.SetDefault,
                mt.name
            FROM MatchHeader mh
            JOIN MatchType mt
                ON mt.ID = mh.MatchTypeID
            LEFT JOIN MatchesScoreActual msa
                ON mh.ID = msa.MatchHeaderID
            WHERE mh.ID = %s
            LIMIT 1
        """, (match_id,))

        score = cur.fetchone()

        set_default = (
            score["SetDefault"]
            if score and "SetDefault" in score
            else 3
        )

        # =====================================================
        # HENT MATCH STATUS
        # =====================================================
        cur.execute("""
            SELECT Status
            FROM MatchHeader
            WHERE ID = %s
            LIMIT 1
        """, (match_id,))

        row = cur.fetchone()
        status = row["Status"] if row else "Live"

        # =====================================================
        # HENT SPILLERE
        # =====================================================
        cur.execute("""
            SELECT
                mp.PlayerID,
                mp.PlayerNumber,
                u.Navn,
                COALESCE(
                    NULLIF(u.AvatarR2CloudFlare, ''),
                    CONCAT('/avatars/', u.ID, '.png')
                ) AS Avatar,
                IF(u.ButtonID IS NULL, 0, 1) AS HasFlic
            FROM MatchPlayers mp
            JOIN Users u
                ON u.ID = mp.PlayerID
            WHERE mp.MatchID = %s
            ORDER BY mp.PlayerNumber
        """, (match_id,))

        players = cur.fetchall()

        # =====================================================
        # FALLBACK HVIS SCORE MANGLER
        # =====================================================
        if not score:
            score = {
                "MatchHeaderID": match_id,
                "HomeTeamPoint": 0,
                "HomeGame": 0,
                "HomeSet": 0,
                "AwayTeamPoint": 0,
                "AwayGame": 0,
                "AwaySet": 0
            }

        # =====================================================
        # FORMAT SPILLERE
        # =====================================================
        def format_player(p):
            return {
                "id": p["PlayerID"],
                "name": p["Navn"],
                "avatar": p["Avatar"],
                "has_flic": bool(p["HasFlic"])
            }

        if len(players) == 2:
            home = [format_player(players[0])]
            away = [format_player(players[1])]

        else:
            home = [
                format_player(p)
                for p in players
                if p["PlayerNumber"] in (1, 2)
            ]

            away = [
                format_player(p)
                for p in players
                if p["PlayerNumber"] in (3, 4)
            ]

        # =====================================================
        # FIND AKTUEL SERVER
        # =====================================================
        # Bruger hele kampens historik via den fælles servermotor.
        # For padel beregnes serveren ud fra afsluttede games
        # og tie-break-point.
        current_server_match_player_id = get_current_server(
            cur,
            match_id,
            score,
            players
        )





        # =====================================================
        # RESPONSE
        # =====================================================
        return {
            "score": score,
            "status": status,
            "homePlayers": home,
            "awayPlayers": away,
            "setDefault": set_default,
            "currentServerMatchPlayerID":
                current_server_match_player_id
        }

    finally:
        # Forbindelsen skal holdes åben, indtil servermotoren
        # har hentet og behandlet hele kampens historik.
        cur.close()
        conn.close()

















    





  


# =====================================================
# HELPER
# =====================================================

def check_button(cur, button_id):
    # Spiller?
    cur.execute("""
        SELECT ID, Navn
        FROM Users
        WHERE ButtonID=%s
        LIMIT 1
    """, (button_id,))

    row = cur.fetchone()

    if row:
        return {
            "type": "player",
            "player_id": row["ID"],
            "name": row["Navn"]
        }

    # Corporate?
    cur.execute("""
        SELECT Description, PublicToken
        FROM CorporateButtons
        WHERE ButtonID=%s
        LIMIT 1
    """, (button_id,))

    row = cur.fetchone()

    if row:
        return {
            "type": "corporate",
            "description": row["Description"],
            "public_token": row["PublicToken"]
        }

    return {"type": "unknown"}





# =====================================================
# FLIC BUTTONS
# =====================================================

@app.post("/flic-webhook_Home/")
async def flic_webhook_home(request: Request):

    conn = get_conn()
    cur = conn.cursor()

    try:

        try:
            data = await request.json()
        except:
            data = {}

        button_id = request.headers.get("button-serial-number")
        click_type = data.get("click_type", "ButtonSingleClick")

        print("BUTTON:", button_id)
        print("CLICK:", click_type)

        if not button_id:
            return {"error": "No button id"}

        button = check_button(cur, button_id)
        print("CHECK:", button, flush=True)

        if button["type"] == "unknown":
            print("CASE: UNKNOWN", flush=True)
            broadcast_flic(button_id)
            return {"status": "pairing"}

        if button["type"] == "player":
            print("CASE: PLAYER", flush=True)
            broadcast_known(button_id, button["player_id"], button["name"])

        if button["type"] == "corporate":
            print("CASE: CORPORATE", flush=True)
            broadcast_corporate(
                button_id,
                button["description"]
            )
            return {"status": "corporate"}

        cur.callproc(
            "SP_InsertIntoMatchDetailPadel_Home",
            (button_id, click_type)
        )

        conn.commit()

        return {"status": "point"}

    except Exception as e:
        print("ERROR:", e)
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()

@app.post("/flic-webhook_Away/")
async def flic_webhook_away(request: Request):

    conn = get_conn()
    cur = conn.cursor()

    try:

        # Flic sender ofte ingen JSON body
        try:
            data = await request.json()
        except:
            data = {}

        button_id = request.headers.get("button-serial-number")
        click_type = data.get("click_type", "ButtonSingleClick")

        print("BUTTON:", button_id)
        print("CLICK:", click_type)

        if not button_id:
            return {"error": "No button id"}

        button = check_button(cur, button_id)

        if button["type"] == "unknown":
            broadcast_flic(button_id)
            return {"status": "pairing"}

        if button["type"] == "player":
            broadcast_known(button_id, button["player_id"], button["name"])

        if button["type"] == "corporate":
            broadcast_corporate(
                button_id,
                button["description"]
            )
            return {"status": "corporate"}


        cur.callproc(
            "SP_InsertIntoMatchDetailPadel_Away",
            (button_id, click_type)
        )

        conn.commit()

        return {"status": "point"}

    except Exception as e:
        print("ERROR:", e)
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()







@app.post("/api/live/setup")
def activate_live_setup(data: dict):

    token = data.get("token")

    if not token:
        return {"error": "Token mangler"}

    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute("""
            INSERT INTO LiveSetup
                (Token, Active, UpdatedAt)
            VALUES
                (%s, TRUE, NOW())
            ON DUPLICATE KEY UPDATE
                Active = TRUE,
                UpdatedAt = NOW()
        """, (token,))

        conn.commit()

        return {"ok": True}

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()



@app.post("/api/live/setup/state")
def save_live_setup_state(data: dict):

    token = data.get("token")

    if not token:
        return {"error": "Token mangler"}

    conn = get_conn()
    cur = conn.cursor()

    try:

        state = {
            "teamA": data.get("teamA"),
            "teamB": data.get("teamB"),
            "teamAButton": data.get("teamAButton"),
            "teamBButton": data.get("teamBButton"),
            "mode": data.get("mode"),
            "matchType": data.get("matchType"),
            "selectedServer": data.get("selectedServer"),
            "serverDrawRunning": data.get("serverDrawRunning"),
        }

        cur.execute("""
            INSERT INTO LiveSetupState
                (Token, State, UpdatedAt)
            VALUES
                (%s, %s, NOW())
            ON DUPLICATE KEY UPDATE
                State = VALUES(State),
                UpdatedAt = NOW()
        """, (
            token,
            json.dumps(state)
        ))

        conn.commit()

        return {"ok": True}

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()








@app.get("/api/live/setup/state/{token}")
def get_live_setup_state(token: str):
    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT
                lss.State,
                ls.UpdatedAt,
                CASE
                    WHEN ls.UpdatedAt < NOW() - INTERVAL 2 MINUTE
                    THEN 1
                    ELSE 0
                END AS IsExpired
            FROM LiveSetupState lss
            JOIN LiveSetup ls
            ON ls.Token = lss.Token
            WHERE lss.Token = %s
            LIMIT 1
        """, (token,))










        

        row = cur.fetchone()

        # Ingen gemt opsætning: sørg for, at den er deaktiveret
        if not row:
            cur.execute("""
                UPDATE LiveSetup
                SET Active = FALSE,
                    UpdatedAt = NOW()
                WHERE Token = %s
            """, (token,))

            conn.commit()

            return {
                "active": False,
                "state": None
            }

        # Opsætningen er mere end 2 minutter gammel
        if row["IsExpired"]:
            cur.execute("""
                UPDATE LiveSetup
                SET Active = FALSE,
                    UpdatedAt = NOW()
                WHERE Token = %s
            """, (token,))

            cur.execute("""
                DELETE FROM LiveSetupState
                WHERE Token = %s
            """, (token,))

            conn.commit()

            return {
                "active": False,
                "state": None
            }

        # Opsætningen er stadig gyldig
        return {
            "active": True,
            "state": json.loads(row["State"]),
            "updatedAt": row["UpdatedAt"]
        }

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()





@app.post("/api/live/setup/reset")
def reset_live_setup(data: dict):

    token = data.get("token")

    if not token:
        return {"error": "Token mangler"}

    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute("""
            UPDATE MatchHeader
            SET Status = 'Closed'
            WHERE PublicToken = %s
              AND Status IN ('FinishedPending', 'Finished')
        """, (token,))

        closed_matches = cur.rowcount

        cur.execute("""
            UPDATE LiveSetup
            SET Active = FALSE,
                UpdatedAt = NOW()
            WHERE Token = %s
        """, (token,))

        cur.execute("""
            DELETE FROM LiveSetupState
            WHERE Token = %s
        """, (token,))

        conn.commit()

        return {
            "ok": True,
            "token": token,
            "closed_matches": closed_matches
         }

    except Exception as e:

        conn.rollback()
        print("RESET LIVE SETUP ERROR:", str(e), flush=True)
        return {"ok": False, "error": str(e)}

    finally:
        conn.close()





@app.get("/api/live/{token}")
def get_live_match(token: str):
    conn = get_conn()
    cur = conn.cursor()

    try:
        # Find the latest active match for this public token.
        cur.execute("""
            SELECT ID, Status
            FROM MatchHeader
            WHERE PublicToken = %s
              AND Status IN (
                  'Live',
                  'FinishedPending',
                  'SystemPaused'
              )
            ORDER BY ID DESC
            LIMIT 1
        """, (token,))

        match = cur.fetchone()

        if match:
            return {
                "match_id": match["ID"],
                "status": match["Status"],
                "setup_active": False
            }

        # If no match exists, check whether the QR setup is still active.
        cur.execute("""
            SELECT
                ls.Active,
                lss.UpdatedAt,
                CASE
                    WHEN ls.UpdatedAt < NOW() - INTERVAL 2 MINUTE
                    THEN 1
                    ELSE 0
                END AS IsExpired
            FROM LiveSetup ls
            LEFT JOIN LiveSetupState lss
                ON lss.Token = ls.Token
            WHERE ls.Token = %s
            LIMIT 1
        """, (token,))

        setup = cur.fetchone()

        setup_active = bool(
            setup
            and setup["Active"]
            and not setup["IsExpired"]
        )

        if setup and setup["Active"] and not setup_active:
            cur.execute("""
                UPDATE LiveSetup
                SET Active = FALSE,
                    UpdatedAt = NOW()
                WHERE Token = %s
            """, (token,))

            cur.execute("""
                DELETE FROM LiveSetupState
                WHERE Token = %s
            """, (token,))

            conn.commit()

        return {
            "match_id": None,
            "status": None,
            "setup_active": setup_active
        }

    except Exception as e:
        conn.rollback()
        print("GET LIVE MATCH ERROR:", str(e))
        return {"error": str(e)}

    finally:
        cur.close()
        conn.close()















# ---------- DELETE POINT ----------
@app.post("/DeleteLastPoint/")
async def delete_last_point(request: Request):

    conn = get_conn()
    cur = conn.cursor()

    try:

        button_id = request.headers.get("button-serial-number")

        if not button_id:
            return {"error": "No button id"}

        cur.callproc("SP_DeleteLastPointPadel", (button_id,))

        check_match_completed(cur, data["match_id"])

        
        conn.commit()

        return {"status": "ok"}

    except Exception as e:

        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()








# =====================================================
# START SCHEDULER
# =====================================================

scheduler = BackgroundScheduler()


scheduler.add_job(
    close_finished_matches,
    "interval",
    minutes=1
)

scheduler.start()

print("✅ Scheduler started", flush=True)
# =====================================================
# WEBSOCKET
# =====================================================



ws_connections = []

@app.websocket("/ws/livescore")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    ws_connections.append(websocket)

    try:
        while True:
            await websocket.receive_text()  # keep alive
    except:
        ws_connections.remove(websocket)



@app.get("/test-event")
def test_event():
    broadcast_match_end("217")

    print("🔥 INSTANCE ID:", os.getenv("RAILWAY_SERVICE_ID"))
    return {"sent": True}




@app.get("/api/match/{match_id}")
def get_match_token(match_id: int):
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        SELECT PublicToken
        FROM MatchHeader
        WHERE ID = %s
        LIMIT 1
    """, (match_id,))

    row = cur.fetchone()
    conn.close()

    if row:
        return {"token": row["PublicToken"]}

    return {"token": None}


# ===============================
# HELPER
# ===============================



def get_match_data(cur, button_id):


 # =====================================
    # CORPORATE BUTTON
    # =====================================
    cur.execute("""
        SELECT
            ID as match_id,
            CASE
                WHEN Team1ButtonID = %s THEN 'home'
                WHEN Team2ButtonID = %s THEN 'away'
            END as team
        FROM MatchHeader
        WHERE Status IN ('Live','Paused','ManualPaused','FinishedPending')
        AND (%s IN (Team1ButtonID, Team2ButtonID))
        ORDER BY ID DESC
        LIMIT 1
    """, (button_id, button_id, button_id))

    row = cur.fetchone()

    if row:
        return {
            "match_id": row["match_id"],
            "team": row["team"]
        }
    

    # =====================================
    # NORMAL PLAYER FLIC
    # =====================================
    cur.execute("""
        SELECT
            mh.ID as match_id,
            mp.PlayerNumber,
            (
                SELECT COUNT(*)
                FROM MatchPlayers
                WHERE MatchID = mh.ID
            ) as total_players
        FROM Users u
        JOIN MatchPlayers mp ON mp.PlayerID = u.ID
        JOIN MatchHeader mh ON mh.ID = mp.MatchID
        WHERE u.ButtonID = %s
        AND mh.Status IN ('Live','Paused','ManualPaused','FinishedPending')
        ORDER BY mh.ID DESC
        LIMIT 1
    """, (button_id,))

    row = cur.fetchone()

    if row:

        if row["total_players"] == 2:
            is_home = row["PlayerNumber"] == 1
        else:
            is_home = row["PlayerNumber"] in (1, 2)

        return {
            "match_id": row["match_id"],
            "team": "home" if is_home else "away"
        }

    # =====================================
    # TOURNAMENT FLIC
    # =====================================
    cur.execute("""
        SELECT
            mh.ID as match_id,
            CASE
                WHEN tg.HomeFlicID = %s THEN 'home'
                ELSE 'away'
            END as team
        FROM TournamentGroups tg
        JOIN MatchHeader mh
            ON mh.PublicToken = tg.ScreenToken
        WHERE (
            tg.HomeFlicID = %s
            OR tg.AwayFlicID = %s
        )
        AND mh.Status IN (
            'Live',
            'Paused',
            'ManualPaused',
            'FinishedPending'
        )
        ORDER BY mh.ID DESC
        LIMIT 1
    """, (
        button_id,
        button_id,
        button_id
    ))

    row = cur.fetchone()

    if row:
        return {
            "match_id": row["match_id"],
            "team": row["team"]
        }

    return None
















@app.post("/webhook_point")
async def webhook_point(request: Request):
    conn = get_conn()
    cur = conn.cursor()

    try:
        print("ENDPOINT: POINT", flush=True)

        button_id = request.headers.get("button-serial-number")


        button_name = request.headers.get("button-name")

      

        if not button_id:
            return {"error": "No button id"}

        # =====================================
        # 1. FIND MATCH (SPILLER ELLER TURNERING)
        # =====================================
        data = get_match_data(cur, button_id)

        print("MATCH DATA:", data, flush=True)

        if data:
            is_home = 1 if data["team"] == "home" else 0

            print(
                "SP_InsertScore",
                button_id,
                is_home,
                flush=True
            )

            cur.callproc(
                "SP_InsertScore",
                (
                    button_id,
                    "single",
                    is_home
                )
            )



            # Kontroller om kampen netop er afsluttet
            match_completed = check_match_completed(
                cur,
                data["match_id"]
            )



            rating_result = process_match_rating(
                cur,
                data["match_id"]
            )

            print("RATING RESULT:", rating_result, flush=True)



            # Gem resultatet først
            conn.commit()

            # Send mail kun ved den første sportslige afslutning
            if match_completed:
                send_match_completed_notification(
                    data["match_id"]
                )

            return {
                "status": "ok"
            }







        # =====================================
        # 2. FINDES KNAPPEN PÅ EN BRUGER?
        # =====================================
        cur.execute("""
            SELECT ID, Navn
            FROM Users
            WHERE ButtonID = %s
        """, (button_id,))

        user = cur.fetchone()

        print("USER:", user, flush=True)

        if user:
            print("🔥 USER FOUND", user, flush=True)
            
            broadcast_known(
                button_id,
                user["ID"],
                user["Navn"]
            )

            return {
                "status": "known_no_match"
            }

        cur.execute("""
            SELECT Description
            FROM CorporateButtons
            WHERE ButtonID = %s
            LIMIT 1
        """, (button_id,))

        corp = cur.fetchone()
        print("CORPORATE:", corp, flush=True)

        if corp:
            broadcast_corporate(
                button_id,
                corp["Description"]
            )
            return {
                "status": "corporate"
            }

        # =====================================
        # 3. UKENDT KNAP -> PAIRING
        # =====================================
        print("BROADCAST: pairing", flush=True)

        broadcast_flic(button_id)

        return {
            "status": "pairing"
        }

    except Exception as e:
        print("ERROR:", str(e), flush=True)

        conn.rollback()

        return {
            "error": str(e)
        }

    finally:
        conn.close()





# ---------- DELETE POINT ----------
@app.post("/webhook_delete_point")
async def webhook_delete_point(request: Request):
    conn = get_conn()
    cur = conn.cursor()

    try:
        button_id = request.headers.get("button-serial-number")

        if not button_id:
            return {"error": "No button id"}

        # Samme flow som point
        data = get_match_data(cur, button_id)

        if not data:
            cur.execute("""
                SELECT Navn
                FROM Users
                WHERE ButtonID = %s
            """, (button_id,))

            user = cur.fetchone()

            if user:
                broadcast_known(button_id, user["Navn"])
                return {"status": "known"}

            cur.execute("""
                SELECT Description
                FROM CorporateButtons
                WHERE ButtonID = %s
                LIMIT 1
            """, (button_id,))

            corp = cur.fetchone()

            if corp:
                broadcast_corporate(button_id, corp["Description"])
                return {"status": "corporate"}

            broadcast_flic(button_id)
            return {"status": "pairing"}

        print("ENDPOINT: DELETE", flush=True)
        print("MATCH:", data["match_id"], flush=True)

        # Find kampens sportsgren
        cur.execute("""
            SELECT MatchTypeID
            FROM MatchHeader
            WHERE ID = %s
            LIMIT 1
        """, (data["match_id"],))

        match_type = cur.fetchone()

        # Vælg sletteprocedure
        if match_type and int(match_type["MatchTypeID"] or 0) == 6:
            cur.callproc(
                "SP_DeleteLastPointBordTennis",
                (button_id,)
            )
        else:
            cur.callproc(
                "SP_DeleteLastPointPadel",
                (button_id,)
            )

        conn.commit()

        return {"status": "ok"}

    except Exception as e:
        conn.rollback()
        print("DELETE ERROR:", str(e), flush=True)
        return {"error": str(e)}

    finally:
        conn.close()








@app.post("/webhook_end_game")
async def webhook_end_game(request: Request):
    print("WEBHOOK HIT", flush=True)

    conn = get_conn()
    cur = conn.cursor()

    try:
        button_id = request.headers.get("button-serial-number")
        if not button_id:
            return {"error": "No button id"}

        data = get_match_data(cur, button_id)
        if not data:
            return {"status": "no_match"}

        match_id = data["match_id"]
        team = data["team"]  # "home" / "away"
        now = int(time.time() * 1000)

        print("TEAM:", team, flush=True)

        # 🔥 reset gammel state
        if now - hold_state["home"] > COMBO_WINDOW:
            hold_state["home"] = 0
        if now - hold_state["away"] > COMBO_WINDOW:
            hold_state["away"] = 0

        # 🔥 registrer hold
        hold_state[team] = now

        # 🔥 hent status
        cur.execute("""
            SELECT Status, PublicToken
            FROM MatchHeader
            WHERE ID = %s
        """, (match_id,))
        row = cur.fetchone()

        if not row:
            return {"error": "Match not found"}

        current_status = row["Status"]
        token = row["PublicToken"]

        print("STATUS BEFORE:", current_status, flush=True)
        print("STATE:", hold_state, flush=True)

        # 💥 COMBO → CLOSE MATCH
        if (
            hold_state["home"]
            and hold_state["away"]
            and abs(hold_state["home"] - hold_state["away"]) < COMBO_WINDOW
        ):
            print("COMBO TRIGGERED → CLOSE", flush=True)

            cur.execute("""
                UPDATE MatchHeader
                SET Status = 'Closed'
                WHERE ID = %s
            """, (match_id,))

            
            cur.execute("""
                SELECT TournamentID
                FROM MatchHeader
                WHERE ID = %s
            """, (match_id,))

            row = cur.fetchone()

            if row and row["TournamentID"]:

                tournament_id = row["TournamentID"]

                cur.execute("""
                    SELECT COUNT(*) AS Remaining
                    FROM TournamentMatches tm
                    JOIN MatchHeader mh
                        ON mh.ID = tm.MatchID
                    WHERE tm.TournamentID = %s
                    AND tm.Stage = 'group'
                    AND (
                         mh.ID IS NULL
                         OR mh.Status <> 'Closed'
                    )
                """, (tournament_id,))

                remaining = cur.fetchone()["Remaining"]

                if remaining == 0:
                    generate_placement_matches(cur, tournament_id)

            conn.commit()




















            

            # 🔥 NEW: generate KPI cache
            calculate_kpi(match_id)
            
            # reset
            hold_state["home"] = 0
            hold_state["away"] = 0

            # broadcast close
            if token:
                broadcast_match_end(token)

            return {"status": "closed"}

        # 🔥 NORMAL TOGGLE (pause/resume)
        if current_status in ["Paused", "ManualPaused", "SystemPaused"]:
            new_status = "Live"
        else:
            new_status = "Paused"

        print("UPDATING TO:", new_status, flush=True)

        cur.execute("""
            UPDATE MatchHeader
            SET Status = %s
            WHERE ID = %s
        """, (new_status, match_id))

        conn.commit()

        # 🔥 broadcast pause/resume
        for queue in clients:
            queue.put_nowait({
                "type": "matchStatusChanged",
                "match_id": match_id,
                "status": new_status
            })

        return {"status": new_status}

    except Exception as e:
        print("ERROR:", str(e), flush=True)
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()







@app.get("/matchtypes")
def get_matchtypes():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("SELECT ID, Name, PlayerPerTeamDefault FROM MatchType")

    rows = cur.fetchall()
    conn.close()

    return rows





@app.get("/recent-matches")
@app.get("/player-matches/{player_id}")
def recent_matches(player_id: int = None):
    conn = get_conn()
    cur = conn.cursor()
    try:
        if player_id is not None:
            cur.execute("""
                SELECT DISTINCT
                    mh.ID,
                    mh.MatchTypeID,
                    mh.Status,
                    mh.IsCompleted
                FROM MatchHeader mh
                JOIN MatchPlayers mp
                    ON mp.MatchID = mh.ID
                WHERE mp.PlayerID = %s
                ORDER BY mh.ID DESC
            """, (player_id,))
        else:
            cur.execute("""
                SELECT
                    ID,
                    MatchTypeID,
                    Status,
                    IsCompleted
                FROM MatchHeader
                WHERE Status = 'Closed'
                ORDER BY ID DESC
                LIMIT 20
            """)

        matches = cur.fetchall()
        result = []

        for m in matches:
            match_id = m["ID"]
            match_type_id = m["MatchTypeID"]

            # 🏓 BORDTENNIS (FIXED)
            if match_type_id == 6:
                cur.execute("""
                    SELECT 
                        HomeTeamPoint,
                        AwayTeamPoint,
                        ClosedRow
                    FROM MatchDetailPoint
                    WHERE MatchHeaderID = %s
                    AND Deleted = 0
                    ORDER BY ID
                """, (match_id,))

                rows = cur.fetchall()
                sets_formatted = []

                # 🔥 find set = rækken før ClosedRow
                for i in range(1, len(rows)):
                    if rows[i]["ClosedRow"] == 1:
                        prev = rows[i - 1]
                        sets_formatted.append(
                            f"{prev['HomeTeamPoint']}-{prev['AwayTeamPoint']}"
                        )

                home_sets = sum(
                    1 for s in sets_formatted
                    if int(s.split("-")[0]) > int(s.split("-")[1])
                )

                away_sets = sum(
                    1 for s in sets_formatted
                    if int(s.split("-")[1]) > int(s.split("-")[0])
                )

            # 🎾 PADEL / TENNIS (UÆNDRET)
            else:
                cur.execute("""
                    SELECT 
                        SetNo,
                        HomeGames,
                        AwayGames
                    FROM MatchSetScore
                    WHERE MatchHeaderID = %s
                    ORDER BY SetNo
                """, (match_id,))

                sets = cur.fetchall()


                home_sets = 0
                away_sets = 0

                for s in sets:
                    home = s["HomeGames"]
                    away = s["AwayGames"]

                    if home > away:
                        home_sets += 1
                    elif away > home:
                        away_sets += 1
                    else:
                        # 🔥 6-6 → afgøres af tiebreak
                        cur.execute(
                            "SELECT HomeTeamPoint, AwayTeamPoint FROM MatchDetailPoint WHERE MatchHeaderID = %s AND Deleted = 0 AND HomeGame = 6 AND AwayGame = 6 ORDER BY ID DESC LIMIT 1",
                            (match_id,)
                        )
                        tb = cur.fetchone()

                        if tb:
                            if tb["HomeTeamPoint"] > tb["AwayTeamPoint"]:
                                home_sets += 1
                            else:
                                away_sets += 1














                

                sets_formatted = []

                for s in sets:
                    score = str(s["HomeGames"]) + "-" + str(s["AwayGames"])

                    if s["HomeGames"] == 6 and s["AwayGames"] == 6:
                        cur.execute(
                            "SELECT HomeTeamPoint, AwayTeamPoint FROM MatchDetailPoint WHERE MatchHeaderID = %s AND Deleted = 0 AND HomeGame = 6 AND AwayGame = 6 AND ClosedRow = 0 ORDER BY ID DESC LIMIT 1",
                            (match_id,)
                        )
                        tb = cur.fetchone()

                        if tb:
                            home_tb = tb["HomeTeamPoint"] if tb["HomeTeamPoint"] else 0
                            away_tb = tb["AwayTeamPoint"] if tb["AwayTeamPoint"] else 0
                            score = score + " (" + str(home_tb) + "-" + str(away_tb) + ")"

                    sets_formatted.append(score)













            
            # 🔥 timestamp
            cur.execute("""
                SELECT Timestamp
                FROM MatchDetailPoint
                WHERE MatchHeaderID = %s
                AND Deleted = 0
                ORDER BY ID DESC
                LIMIT 1
            """, (match_id,))

            last = cur.fetchone() or {}

            # 🔥 spillere
            cur.execute("""
                SELECT mp.PlayerNumber, u.Navn, mp.PlayerID
                FROM MatchPlayers mp
                JOIN Users u ON u.ID = mp.PlayerID
                WHERE mp.MatchID = %s
                ORDER BY mp.PlayerNumber
            """, (match_id,))

            players = cur.fetchall()

            if len(players) == 2:
                home = [{
                    "name": players[0]["Navn"],
                    "playerid": players[0]["PlayerID"]
                }]
                away = [{
                    "name": players[1]["Navn"],
                    "playerid": players[1]["PlayerID"]
                }]
            else:
                home = [
                    {
                        "name": p["Navn"],
                        "playerid": p["PlayerID"]
                    }
                    for p in players if p["PlayerNumber"] in (1, 2)
                ]

                away = [
                    {
                        "name": p["Navn"],
                        "playerid": p["PlayerID"]
                    }
                    for p in players if p["PlayerNumber"] in (3, 4)
                ]

            result.append({
                "id": match_id,
                "homePlayers": home,
                "awayPlayers": away,
                "homeSet": home_sets,
                "awaySet": away_sets,
                "sets": sets_formatted,
                "playedAt": last.get("Timestamp") or "",
                "matchTypeId": match_type_id,
                "status": m["Status"],
                "isCompleted": m["IsCompleted"]
            })

        return result

    except Exception as e:
        print("ERROR recent-matches:", e, flush=True)
        return {"error": str(e)}

    finally:
        conn.close()








@app.get("/player-groups/{group_id}/matches")
def get_group_matches(group_id: int):
    conn = get_conn()
    cur = conn.cursor()

    try:
        # Hent alle medlemmer af gruppen
        cur.execute("""
            SELECT PlayerID
            FROM PlayerGroupMembers
            WHERE GroupID = %s
        """, (group_id,))

        members = cur.fetchall()

        group_player_ids = {
            int(member["PlayerID"])
            for member in members
        }

    except Exception as e:
        print("ERROR get_group_matches:", e, flush=True)
        raise HTTPException(status_code=500, detail=str(e))

    finally:
        conn.close()

    if not group_player_ids:
        return []

    matches_by_id = {}

    # Hent kampe for gruppens medlemmer
    for player_id in group_player_ids:
        player_matches = recent_matches(player_id)

        if not isinstance(player_matches, list):
            continue

        for match in player_matches:
            matches_by_id[match["id"]] = match

    # Behold kun kampe, hvor alle deltagere er gruppemedlemmer
    group_matches = []

    for match in matches_by_id.values():
        players = (
            match.get("homePlayers", [])
            + match.get("awayPlayers", [])
        )

        match_player_ids = {
            int(player["playerid"])
            for player in players
            if player.get("playerid") is not None
        }

        if (
            match_player_ids
            and match_player_ids.issubset(group_player_ids)
        ):
            group_matches.append(match)

    return sorted(
        group_matches,
        key=lambda match: match["id"],
        reverse=True
    )











class PlayerGroupCreate(BaseModel):
    name: str
    club_id: int | None = None


@app.post("/player-groups")
def create_player_group(
    data: PlayerGroupCreate,
    authorization: str | None = Header(default=None)
):
    conn = get_conn()
    cur = conn.cursor()

    try:
        user = get_current_user(authorization)

        created_by_user_id = None

        if data.club_id is None:
            # Selvstændig gruppe eller global gruppe.
            if user["global_role"] == "SUPER_ADMIN":
                # Super Admin opretter en global gruppe.
                created_by_user_id = None

            elif any(
                club["role"] == "CLUB_ADMIN"
                for club in user["clubs"]
            ):
                # Club Admin opretter sin egen selvstændige gruppe.
                created_by_user_id = user["user_id"]

            else:
                raise HTTPException(
                    status_code=403,
                    detail="Du har ikke adgang til at oprette grupper"
                )

        else:
            # Eksisterende QR-/klubgruppe.
            if user["global_role"] != "SUPER_ADMIN":

                # club_id er QR-ID.
                cur.execute("""
                    SELECT ClubID
                    FROM CustomerClub
                    WHERE ID = %s
                    LIMIT 1
                """, (data.club_id,))

                qr_club = cur.fetchone()

                if not qr_club:
                    raise HTTPException(
                        status_code=404,
                        detail="QR club not found"
                    )

                require_club_admin(
                    authorization,
                    qr_club["ClubID"]
                )

        cur.execute("""
            INSERT INTO PlayerGroups
            (
                Name,
                ClubID,
                CreatedByUserID
            )
            VALUES (%s, %s, %s)
        """, (
            data.name,
            data.club_id,
            created_by_user_id
        ))

        conn.commit()

        return {
            "id": cur.lastrowid,
            "success": True
        }

    except HTTPException:
        conn.rollback()
        raise

    except Exception as e:
        conn.rollback()
        raise HTTPException(
            status_code=500,
            detail=str(e)
        )

    finally:
        conn.close()






@app.get("/match-points/{match_id}")
def get_match_points(match_id: int):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT
              MatchHeaderID,
              SetNo,
              GameNo,
              HomeTeamPoint AS homePoint ,
              AwayTeamPoint AS awayPoint,
              Winner,
              HomeGame AS homeGame,
              Awaygame AS awayGame,
              GameType AS gameType
            FROM MatchGamesSet
            WHERE MatchHeaderID = %s
            ORDER BY SetNo, GameNo;
        """, (match_id,))
        rows = cur.fetchall()

        sets = {}

        for r in rows:
            # ✅ brug view felter (IKKE HomeSet/HomeGame)
            set_no = r["SetNo"]
            game_no = r["GameNo"]

            if set_no not in sets:
                sets[set_no] = {}

            if game_no not in sets[set_no]:
                sets[set_no][game_no] = []

            sets[set_no][game_no].append({
                # ❌ ID og Timestamp findes ikke i view → fjernet
                "team": r["Winner"],  # ✅ brug direkte fra view
                "homePoint": r["homePoint"],
                "awayPoint": r["awayPoint"],
                "homeGame": r["homeGame"],
                "awayGame": r["awayGame"],
                "gameType": r["gameType"]
                })

        return sets

    except Exception as e:
        print("ERROR:", e)
        return {"error": str(e)}

    finally:
        conn.close()


@app.get("/match-timeline/{match_id}")
def get_match_timeline(match_id: int):
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        SELECT
            HomeSet,
            AwaySet,
            HomePoint,
            AwayPoint
        FROM MatchDetailPoint
        WHERE MatchHeaderID = %s
        AND Deleted = 0
        ORDER BY ID ASC
    """, (match_id,))

    rows = cur.fetchall()

    sets = {}


    conn.close()
    return {
        "points": rows
    }


@app.get("/match-points-tabletennis/{match_id}")
def get_tabletennis_points(match_id: int):
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        SELECT
            HomeSet,
            HomeTeamPoint,
            AwayTeamPoint,
            ClosedRow
        FROM MatchDetailPoint
        WHERE MatchHeaderID = %s
        AND Deleted = 0
        ORDER BY ID
    """, (match_id,))

    rows = cur.fetchall()

    sets = {}
    current_set = 1

    for r in rows:
        if current_set not in sets:
            sets[current_set] = {}

        # 🔥 fake game = 1 (så frontend virker)
        if 1 not in sets[current_set]:
            sets[current_set][1] = []

        sets[current_set][1].append({
            "team": 1 if r["HomeTeamPoint"] > r["AwayTeamPoint"] else 0,
            "homePoint": r["HomeTeamPoint"],
            "awayPoint": r["AwayTeamPoint"]
        })

        if r["ClosedRow"] == 1:
            current_set += 1

    return sets



    

# =====================================================
# KPI
# =====================================================

@app.get("/KPI")
def read_KPI():

    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        SELECT 
        Name,
        KPI 
        FROM SystemStatistics;
    """)

    KPI = cur.fetchall()

    conn.close()

    return KPI








class TeamInput(BaseModel):
    name: str
    players: list[int]

class TournamentCreate(BaseModel):
    name: str
    matchTypeId: int 
    mode: str
    matchType: str
    duration: Optional[int] = None
    rounds: Optional[int] = None
    players: Optional[List[int]] = None
    teams: Optional[List[TeamInput]] = None
    createdBy: int
    groupCount: Optional[int] = 2


@app.post("/tournaments")
def create_tournament(data: TournamentCreate):
    conn = get_conn()
    cur = conn.cursor()
    try:
        # 🔥 1. GET matchtype info
        cur.execute("""
            SELECT PlayerPerTeamDefault
            FROM MatchType
            WHERE ID = %s
        """, (data.matchTypeId,))
        
        mt = cur.fetchone()
        if not mt:
            return {"error": "Invalid match type"}

        players_per_team = mt["PlayerPerTeamDefault"]
        group_count = data.groupCount or 2

        # 🔥 VALIDATION
        if players_per_team == 1 and not data.players:
            return {"error": "players missing"}

        if players_per_team > 1 and not data.teams:
            return {"error": "teams missing"}

        # 🔥 2. CREATE TOURNAMENT
        cur.execute("""
            INSERT INTO Tournaments (
                Name,
                Sport,
                Mode,
                MatchType,
                MatchDurationMinutes,
                TotalRounds,
                Status,
                CreatedBy,
                CreatedAt,
                GroupCount
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s, NOW(), %s)
        """, (
            data.name,
            data.matchTypeId,
            data.mode,
            data.matchType,
            data.duration,
            data.rounds,
            data.createdBy,
            group_count
        ))

        tournament_id = cur.lastrowid

        # =====================================================
        # 🔥 SINGLE PLAYER MODE
        # =====================================================
        if players_per_team == 1:
            for player_id in data.players:
                cur.execute("""
                    INSERT INTO TournamentPlayers (TournamentId, PlayerId)
                    VALUES (%s, %s)
                """, (tournament_id, player_id))

        # =====================================================
        # 🔥 TEAM MODE
        # =====================================================
        else:
            team_ids = []

            for i, team in enumerate(data.teams):
                cur.execute("""
                    INSERT INTO TournamentTeams (TournamentID, Name, Seed)
                    VALUES (%s, %s, %s)
                """, (
                    tournament_id,
                    team.name,
                    i + 1
                ))

                team_id = cur.lastrowid
                team_ids.append(team_id)

                for pos, player_id in enumerate(team.players):
                    cur.execute("""
                        INSERT INTO TournamentTeamPlayers 
                        (TournamentTeamID, PlayerID, Position)
                        VALUES (%s, %s, %s)
                    """, (team_id, player_id, pos + 1))

            generate_groups_and_matches(cur, tournament_id, team_ids, group_count)

        conn.commit()

        return {
            "success": True,
            "tournamentId": tournament_id
        }

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()








@app.get("/api/test-kpi/{match_id}")
def test_kpi(match_id: int):
    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT *
            FROM MatchKpi
            WHERE MatchHeaderID = %s
        """, (match_id,))

        row = cur.fetchone()

        if not row:
            return {"error": "No KPI data"}

        return row

    finally:
        cur.close()
        conn.close()









@app.post("/flic-webhook-tournament")
async def flic_webhook_tournament(request: Request):
    conn = get_conn()
    cur = conn.cursor()

    try:
        try:
            data = await request.json()
        except:
            data = {}

        button_id = request.headers.get("button-serial-number")

        if not button_id:
            return {"error": "No button id"}

        # 🔥 find aktiv turnering (eller hardcode hvis kun 1)
        cur.execute("""
            SELECT ID
            FROM Tournaments
            WHERE Status = 'active'
            ORDER BY ID DESC
            LIMIT 1
        """)
        t = cur.fetchone()

        if not t:
            return {"status": "no_active_tournament"}

        tournament_id = t["ID"]

        # 🔥 find group + team
        cur.execute("""
            SELECT 
                GroupName,
                CASE 
                    WHEN HomeFlicID = %s THEN 'home'
                    WHEN AwayFlicID = %s THEN 'away'
                END as team
            FROM TournamentFlics
            WHERE TournamentID = %s
            AND (HomeFlicID = %s OR AwayFlicID = %s)
            LIMIT 1
        """, (button_id, button_id, tournament_id, button_id, button_id))

        mapping = cur.fetchone()

        if not mapping:
            return {"status": "unknown_flic"}

        group_name = mapping["GroupName"]
        team = mapping["team"]

        # 🔥 find aktiv kamp i gruppen
        cur.execute("""
            SELECT ID
            FROM MatchHeader
            WHERE GroupName = %s
            AND Status = 'Live'
            ORDER BY ID DESC
            LIMIT 1
        """, (group_name,))

        match = cur.fetchone()

        if not match:
            return {"status": "no_active_match"}

        is_home = 1 if team == "home" else 0

        cur.callproc(
            "SP_InsertScore",
            (button_id, "single", is_home)
        )

        conn.commit()

        return {"status": "ok"}

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()


# =====================================================
# TOKENS
# =====================================================
@app.get("/api/tokens")
def get_tokens():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT PublicToken,
                   DefaultMatchTypeID,
                   ClubID,
                   PublicToken,
                   EXISTS (
                       SELECT 1
                       FROM CorporateButtons cb
                       WHERE cb.PublicToken = c.PublicToken
                       AND cb.Active = 1
                    ) AS IsCorporate
            FROM CustomerClub AS c
            WHERE IsActive = 1
        """)
        
        rows = cur.fetchall()

        return rows

    except Exception as e:
        print("ERROR tokens:", e)
        return []
    finally:
        conn.close()


def generate_groups_and_matches(cur, tournament_id, team_ids, group_count):
    import random

    random.shuffle(team_ids)

    groups = [[] for _ in range(group_count)]

    for i, team in enumerate(team_ids):
        groups[i % group_count].append(team)

    def round_robin(teams, group_no):
        teams = teams[:]

        if len(teams) % 2:
            teams.append(None)

        rounds = len(teams) - 1

        for round_no in range(rounds):

            for i in range(len(teams) // 2):
                home = teams[i]
                away = teams[-1 - i]
            
                if home and away:
                    cur.execute("""
                        INSERT INTO TournamentMatches (
                            TournamentID,
                            HomeTeamID,
                            AwayTeamID,
                            Round,
                            Stage,
                            GroupNo,
                            Status,
                            CreatedAt
                        )
                       VALUES (%s, %s, %s, %s, %s, %s, 'pending', NOW())
                   """, (
                       tournament_id,
                       home,
                       away,
                       round_no + 1,
                       "group",
                       group_no
                   ))
          
            teams = (
                [teams[0]]
                + [teams[-1]]
                + teams[1:-1]
          )





   

    for index, group in enumerate(groups):
        group_no = index + 1
        group_name = chr(65 + index)

        round_robin(group, group_no)

        for team_id in group:
            cur.execute("""
                UPDATE TournamentTeams
                SET GroupName = %s
                WHERE ID = %s
            """, (group_name, team_id))


@app.get("/tournaments")
def get_tournaments():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        SELECT
            ID as id,
            Name as name
        FROM Tournaments
        ORDER BY ID DESC
    """)

    rows = cur.fetchall()
    conn.close()

    return rows


@app.get("/tournaments/{tournament_id}/plan")
def get_tournament_plan(tournament_id: int):
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        
        SELECT
            tm.ID,
            tm.GroupNo,
            tm.MatchID,
            tm.Stage,
            tm.Round,
            ht.Name AS HomeTeam,
            at.Name AS AwayTeam,
            msa.HomeTeamPoint AS HomeScore,
            msa.AwayTeamPoint AS AwayScore,
            mh.Status
        FROM TournamentMatches tm
        LEFT JOIN TournamentTeams ht
        ON ht.ID = tm.HomeTeamID
        LEFT JOIN TournamentTeams at
        ON at.ID = tm.AwayTeamID
        LEFT JOIN MatchesScoreActual msa
        ON msa.MatchHeaderID = tm.MatchID
        LEFT JOIN MatchHeader mh
        ON mh.ID = tm.MatchID
        WHERE tm.TournamentID = %s
        ORDER BY tm.GroupNo, tm.Round, tm.ID


        
    """, (tournament_id,))

    rows = cur.fetchall()
    conn.close()

    return rows


class TournamentGroupCreate(BaseModel):
    group: str
    screenToken: str | None = None
    homeFlic: str | None = None
    awayFlic: str | None = None


@app.post("/tournaments/{tournament_id}/groups")
def create_tournament_groups(
    tournament_id: int,
    groups: list[TournamentGroupCreate]
):
    conn = get_conn()
    cur = conn.cursor()

    try:
        for g in groups:
            cur.execute("""
                INSERT INTO TournamentGroups (
                    TournamentID,
                    GroupName,
                    ScreenToken,
                    HomeFlicID,
                    AwayFlicID
                )
                VALUES (%s,%s,%s,%s,%s)
            """, (
                tournament_id,
                g.group,
                g.screenToken,
                g.homeFlic,
                g.awayFlic
            ))

        conn.commit()

        return {"success": True}

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()



@app.get("/tournaments/{tournament_id}/full-view")
def get_full_view_v2(tournament_id: int):
    conn = get_conn()
    cur = conn.cursor()

    # Hold
    cur.execute("""
        SELECT
            ID as TeamID,
            Name,
            GroupName
        FROM TournamentTeams
        WHERE TournamentID = %s
    """, (tournament_id,))

    teams = cur.fetchall()

    stats = {}

    for t in teams:
        stats[t["TeamID"]] = {
            "TeamID": t["TeamID"],
            "Name": t["Name"],
            "GroupName": t["GroupName"],
            "Played": 0,
            "Wins": 0,
            "Draws": 0,
            "GoalsScored": 0,
            "GoalsAgainst": 0,
            "Points": 0
        }

    # Spillede kampe
    cur.execute("""
        SELECT
            tm.HomeTeamID,
            tm.AwayTeamID,
            msa.HomeTeamPoint,
            msa.AwayTeamPoint
        FROM TournamentMatches tm
        JOIN MatchHeader mh
            ON mh.ID = tm.MatchID
        JOIN MatchesScoreActual msa
            ON msa.MatchHeaderID = mh.ID
        WHERE tm.TournamentID = %s
        AND mh.Status IN ('Finished','FinishedPending','Closed')
    """, (tournament_id,))

    matches = cur.fetchall()

    for m in matches:

        home = stats.get(m["HomeTeamID"])
        away = stats.get(m["AwayTeamID"])

        if not home or not away:
            continue

        home_score = m["HomeTeamPoint"] or 0
        away_score = m["AwayTeamPoint"] or 0

        home["Played"] += 1
        away["Played"] += 1

        home["GoalsScored"] += home_score
        home["GoalsAgainst"] += away_score

        away["GoalsScored"] += away_score
        away["GoalsAgainst"] += home_score

        if home_score > away_score:
            home["Wins"] += 1
            home["Points"] += 2

        elif away_score > home_score:
            away["Wins"] += 1
            away["Points"] += 2

        else:
            home["Draws"] += 1
            away["Draws"] += 1

            home["Points"] += 1
            away["Points"] += 1

    groups = {}

    for team in stats.values():

        group = team["GroupName"] or "A"

        if group not in groups:
            groups[group] = []

        groups[group].append(team)

    # Sortering
    for group in groups:

        groups[group].sort(
            key=lambda t: (
                t["Points"],
                t["GoalsScored"] - t["GoalsAgainst"],
                t["GoalsScored"]
            ),
            reverse=True
        )

    conn.close()

    return {
        "groups": groups,
        "finals": []
    }



def generate_placement_matches(cur, tournament_id):


    # Undgå dobbelt-oprettelse
    cur.execute("""
        SELECT COUNT(*) AS Cnt
        FROM TournamentMatches
        WHERE TournamentID = %s
        AND Stage = 'placement'
    """, (tournament_id,))

    if cur.fetchone()["Cnt"] > 0:
        return
    
    groups = get_group_standings(cur, tournament_id)

    if "A" not in groups or "B" not in groups:
        return

    groupA = groups["A"]
    groupB = groups["B"]

    max_matches = min(len(groupA), len(groupB))

    for i in range(max_matches):

        # Finalen får højeste round
        round_no = max_matches - i

        group_no = 1 if i % 2 == 0 else 2
        
        cur.execute("""
            INSERT INTO TournamentMatches (
                TournamentID,
                HomeTeamID,
                AwayTeamID,
                Round,
                GroupNo,
                Stage,
                Status,
                CreatedAt
            )
            VALUES (
                %s,
                %s,
                %s,
                %s,
                %s,
                'placement',
                'pending',
                NOW()
            )
        """, (
            tournament_id,
            groupA[i]["TeamID"],
            groupB[i]["TeamID"],
            round_no,
            group_no
        ))

def get_group_standings(cur, tournament_id):

    cur.execute("""
        SELECT
            ID as TeamID,
            Name,
            GroupName
        FROM TournamentTeams
        WHERE TournamentID = %s
    """, (tournament_id,))

    teams = cur.fetchall()

    stats = {}

    for t in teams:
        stats[t["TeamID"]] = {
            "TeamID": t["TeamID"],
            "Name": t["Name"],
            "GroupName": t["GroupName"],
            "Played": 0,
            "Wins": 0,
            "Draws": 0,
            "GoalsScored": 0,
            "GoalsAgainst": 0,
            "Points": 0
        }

    cur.execute("""
        SELECT
            tm.HomeTeamID,
            tm.AwayTeamID,
            msa.HomeTeamPoint,
            msa.AwayTeamPoint
        FROM TournamentMatches tm
        JOIN MatchHeader mh
            ON mh.ID = tm.MatchID
        JOIN MatchesScoreActual msa
            ON msa.MatchHeaderID = mh.ID
        WHERE tm.TournamentID = %s
        AND tm.Stage = 'group'
        AND mh.Status = 'Closed'
    """, (tournament_id,))

    matches = cur.fetchall()

    for m in matches:

        home = stats[m["HomeTeamID"]]
        away = stats[m["AwayTeamID"]]

        hs = m["HomeTeamPoint"] or 0
        aw = m["AwayTeamPoint"] or 0

        home["Played"] += 1
        away["Played"] += 1

        home["GoalsScored"] += hs
        home["GoalsAgainst"] += aw

        away["GoalsScored"] += aw
        away["GoalsAgainst"] += hs

        if hs > aw:
            home["Points"] += 2
        elif aw > hs:
            away["Points"] += 2
        else:
            home["Points"] += 1
            away["Points"] += 1

    groups = {}

    for team in stats.values():

        group = team["GroupName"]

        if group not in groups:
            groups[group] = []

        groups[group].append(team)

    for group in groups:

        groups[group].sort(
            key=lambda t: (
                t["Points"],
                t["GoalsScored"] - t["GoalsAgainst"],
                t["GoalsScored"]
            ),
            reverse=True
        )

    return groups


@app.post("/tournaments/{tournament_id}/generate-placement")
def generate_placement(tournament_id: int):
    conn = get_conn()
    cur = conn.cursor()

    try:
        generate_placement_matches(cur, tournament_id)
        conn.commit()

        return {
            "success": True
        }

    except Exception as e:
        conn.rollback()
        return {"error": str(e)}

    finally:
        conn.close()



@app.get("/matches/{match_id}/timeline")
def get_match_timeline(match_id: int):

    conn = get_conn()
    cur = conn.cursor()

    # Match info
    cur.execute("""
        SELECT
            tm.ID,
            ht.Name AS HomeTeam,
            at.Name AS AwayTeam,
            A.HomeTeamPoint AS HomeScore,
            A.AwayTeamPoint AS AwayScore
        FROM TournamentMatches tm
        LEFT JOIN TournamentTeams ht
            ON ht.ID = tm.HomeTeamID
        LEFT JOIN TournamentTeams at
            ON at.ID = tm.AwayTeamID
        LEFT JOIN MatchDetailPoint A
            ON A.MatchHeaderID = tm.MatchID
        WHERE tm.MatchID = %s
        AND Deleted = 0
        
    """, (match_id,))
    

    match = cur.fetchone()

    if not match:
        return {
            "success": False,
            "message": "Match not found"
        }

    # Goals
    cur.execute("""
        SELECT
            ID,
            HomeTeamPoint,
            AwayTeamPoint,
            Timestamp AS CreatedAt
        FROM MatchDetailPoint
        WHERE MatchHeaderID = %s
        AND Deleted = 0
        ORDER BY Timestamp
    """, (match_id,))

    points = cur.fetchall()

    timeline = []
    first_time = None

    previous_home = 0
    previous_away = 0

    for goal_number, p in enumerate(points, start=1):

        if first_time is None:
            first_time = p["CreatedAt"]

        seconds = int(
            (p["CreatedAt"] - first_time).total_seconds()
        )

        scoring_team = "home"

        if p["AwayTeamPoint"] > previous_away:
            scoring_team = "away"

        timeline.append({
            "goalNumber": goal_number,
            "matchDetailPointId": p["ID"],
            "scoreHome": p["HomeTeamPoint"],
            "scoreAway": p["AwayTeamPoint"],
            "scoringTeam": scoring_team,
            "timestamp": p["CreatedAt"].isoformat(),
            "seconds": seconds
        })

        previous_home = p["HomeTeamPoint"]
        previous_away = p["AwayTeamPoint"]

    return {
        "success": True,
        "matchId": match["ID"],
        "homeTeam": match["HomeTeam"],
        "awayTeam": match["AwayTeam"],
        "homeScore": match["HomeScore"],
        "awayScore": match["AwayScore"],
        "goalCount": len(timeline),
        "timeline": timeline
    }



@app.post("/admin/clubs")
def create_admin_club(
    data: OrganizationCreate,
    authorization: str | None = Header(default=None)
):
    require_super_admin(authorization)

    club_name = data.club_name.strip()

    if not club_name:
        raise HTTPException(
            status_code=400,
            detail="Organization name is required"
        )

    if len(club_name) > 100:
        raise HTTPException(
            status_code=400,
            detail="Organization name cannot exceed 100 characters"
        )

    conn = get_conn()
    cur = conn.cursor()

    try:
        # Opret organisation
        cur.execute("""
            INSERT INTO Clubs (ClubName, IsActive)
            VALUES (%s, 1)
        """, (club_name,))

        club_id = cur.lastrowid

        # Generer unik PublicToken på 10 tegn
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

        for _ in range(10):
            public_token = "".join(
                secrets.choice(alphabet) for _ in range(10)
            )

            cur.execute("""
                SELECT ID
                FROM CustomerClub
                WHERE PublicToken = %s
            """, (public_token,))

            if not cur.fetchone():
                break
        else:
            raise Exception("Could not generate unique QR token")

        # Opret organisationens første QR-kode
        cur.execute("""
            INSERT INTO CustomerClub (
                ClubID,
                ClubName,
                PublicToken,
                DefaultMatchTypeID,
                IsActive
            )
            VALUES (%s, %s, %s, NULL, 1)
        """, (
            club_id,
            club_name,
            public_token
        ))

        qr_id = cur.lastrowid

        conn.commit()

        return {
            "success": True,
            "club_id": club_id,
            "club_name": club_name,
            "qr_id": qr_id,
            "public_token": public_token
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))

    finally:
        conn.close()





@app.get("/admin/clubs")
def get_admin_clubs(
    authorization: str | None = Header(default=None)
):
    require_super_admin(authorization)

    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT
                ID AS club_id,
                ClubName AS club_name
            FROM Clubs
            WHERE IsActive = TRUE
            ORDER BY ClubName
        """)

        return cur.fetchall()

    finally:
        conn.close()






@app.get("/admin/dashboard")
def get_admin_dashboard(
    club_id: int | None = None,
    authorization: str | None = Header(default=None)
):
    user = get_current_user(authorization)

    is_super_admin = user["global_role"] == "SUPER_ADMIN"

    admin_club_ids = [
        club["club_id"]
        for club in user["clubs"]
        if club["role"] == "CLUB_ADMIN"
    ]

    conn = get_conn()
    cur = conn.cursor()

    try:
        if is_super_admin:
            if club_id is not None:
                cur.execute("""
                    SELECT ID, PublicToken
                    FROM CustomerClub
                    WHERE ClubID = %s AND IsActive = 1
                """, (club_id,))
            else:
                cur.execute("""
                    SELECT ID, PublicToken
                    FROM CustomerClub
                    WHERE IsActive = 1
                """)

        else:
            if not admin_club_ids:
                raise HTTPException(status_code=403, detail="No admin access")

            if club_id is not None:
                if club_id not in admin_club_ids:
                    raise HTTPException(status_code=403, detail="Access denied")

                cur.execute("""
                    SELECT ID, PublicToken
                    FROM CustomerClub
                    WHERE ClubID = %s AND IsActive = 1
                """, (club_id,))
            else:
                placeholders = ",".join(["%s"] * len(admin_club_ids))

                cur.execute(f"""
                    SELECT ID, PublicToken
                    FROM CustomerClub
                    WHERE ClubID IN ({placeholders})
                      AND IsActive = 1
                """, tuple(admin_club_ids))

        qr_clubs = cur.fetchall()

        qr_club_ids = [c["ID"] for c in qr_clubs]
        tokens = [c["PublicToken"] for c in qr_clubs]

        # Hent QR-posterne igen, så både ID'er og tokens kommer fra samme resultat.
        # (Resultatet ovenfor er allerede hentet; derfor bruges listerne nedenfor.)
        if not qr_club_ids:
            return {
                "players": 0,
                "groups": 0,
                "matches_this_month": 0,
                "corporate_buttons": 0
            }

        

        qr_placeholders = ",".join(["%s"] * len(qr_club_ids))
        token_placeholders = ",".join(["%s"] * len(tokens))

        cur.execute(f"""
            SELECT COUNT(DISTINCT pgm.PlayerID) AS total
            FROM PlayerGroups pg
            JOIN PlayerGroupMembers pgm ON pgm.GroupID = pg.ID
            WHERE pg.ClubID IN ({qr_placeholders})
        """, tuple(qr_club_ids))
        players = cur.fetchone()["total"]

        cur.execute(f"""
            SELECT COUNT(*) AS total
            FROM PlayerGroups
            WHERE ClubID IN ({qr_placeholders})
        """, tuple(qr_club_ids))
        groups = cur.fetchone()["total"]

        cur.execute(f"""
            SELECT COUNT(*) AS total
            FROM MatchHeader
            WHERE PublicToken IN ({token_placeholders})
              AND StartedAt >= DATE_FORMAT(CURDATE(), '%%Y-%%m-01')
              AND StartedAt < DATE_FORMAT(
                  CURDATE() + INTERVAL 1 MONTH, '%%Y-%%m-01'
              )
        """, tuple(tokens))
        matches = cur.fetchone()["total"]

        cur.execute(f"""
            SELECT COUNT(*) AS total
            FROM CorporateButtons
            WHERE PublicToken IN ({token_placeholders})
              AND Active = 1
        """, tuple(tokens))
        buttons = cur.fetchone()["total"]

        return {
            "players": players,
            "groups": groups,
            "matches_this_month": matches,
            "corporate_buttons": buttons
        }

    finally:
        conn.close()



# ---------- User groups ----------



@app.get("/player-groups")
def get_player_groups(
    club_id: int | None = None,
    authorization: str | None = Header(default=None)
):
    user = get_current_user(authorization)

    is_super_admin = user["global_role"] == "SUPER_ADMIN"

    admin_club_ids = [
        club["club_id"]
        for club in user["clubs"]
        if club["role"] == "CLUB_ADMIN"
    ]

    conn = get_conn()
    cur = conn.cursor()

    try:
        # SUPER_ADMIN kan se alle grupper eller filtrere på et QR-ID.
        if is_super_admin:
            if club_id is not None:
                cur.execute("""
                    SELECT ID, Name, ClubID
                    FROM PlayerGroups
                    WHERE ClubID = %s
                    ORDER BY Name
                """, (club_id,))
            else:
                cur.execute("""
                    SELECT ID, Name, ClubID
                    FROM PlayerGroups
                    ORDER BY Name
                """)

        # CLUB_ADMIN kan kun se grupper i egne organisationer.




        # CLUB_ADMIN kan se egne selvstændige grupper
        # samt grupper fra egne organisationer.
        elif any(
            club["role"] == "CLUB_ADMIN"
            for club in user["clubs"]
        ):

            if club_id is not None:
                # club_id er et QR-ID.
                # Kontroller at QR-koden tilhører administratorens organisation.
                cur.execute("""
                    SELECT ClubID
                    FROM CustomerClub
                    WHERE ID = %s
                    LIMIT 1
                """, (club_id,))

                qr_club = cur.fetchone()

                if not qr_club or qr_club["ClubID"] not in admin_club_ids:
                    return []

                # Ved specifikt QR-filter vises kun grupper til dette QR-ID.
                cur.execute("""
                    SELECT ID, Name, ClubID
                    FROM PlayerGroups
                    WHERE ClubID = %s
                    ORDER BY Name
                """, (club_id,))

            else:
                conditions = [
                    "pg.CreatedByUserID = %s"
                ]
                params = [user["user_id"]]

                if admin_club_ids:
                    placeholders = ",".join(
                        ["%s"] * len(admin_club_ids)
                    )

                    conditions.append(f"""
                        pg.ClubID IN (
                            SELECT cc.ID
                            FROM CustomerClub cc
                            WHERE cc.ClubID IN ({placeholders})
                        )
                    """)

                    params.extend(admin_club_ids)

                cur.execute(f"""
                    SELECT DISTINCT
                        pg.ID,
                        pg.Name,
                        pg.ClubID
                    FROM PlayerGroups pg
                    WHERE {" OR ".join(conditions)}
                    ORDER BY pg.Name
                """, tuple(params))









        

        # Almindelige brugere ser kun egne grupper.
        else:
            if club_id is not None:
                cur.execute("""
                    SELECT DISTINCT pg.ID, pg.Name, pg.ClubID
                    FROM PlayerGroups pg
                    JOIN PlayerGroupMembers pgm
                        ON pgm.GroupID = pg.ID
                    WHERE pgm.PlayerID = %s
                      AND (pg.ClubID = %s OR pg.ClubID IS NULL)
                    ORDER BY pg.Name
                """, (user["user_id"], club_id))
            else:
                cur.execute("""
                    SELECT DISTINCT pg.ID, pg.Name, pg.ClubID
                    FROM PlayerGroups pg
                    JOIN PlayerGroupMembers pgm
                        ON pgm.GroupID = pg.ID
                    WHERE pgm.PlayerID = %s
                    ORDER BY pg.Name
                """, (user["user_id"],))

        return cur.fetchall()

    finally:
        conn.close()











def authorize_group_access(
    cur,
    authorization: str | None,
    group_id: int
):
    user = get_current_user(authorization)

    cur.execute("""
        SELECT
            pg.ID,
            pg.ClubID,
            pg.CreatedByUserID,
            cc.ClubID AS OrganizationID
        FROM PlayerGroups pg
        LEFT JOIN CustomerClub cc
            ON cc.ID = pg.ClubID
        WHERE pg.ID = %s
        LIMIT 1
    """, (group_id,))

    group = cur.fetchone()

    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )

    # Super Admin har adgang til alle grupper.
    if user["global_role"] == "SUPER_ADMIN":
        return user, group

    # Selvstændig gruppe.
    if group["ClubID"] is None:

        # Global gruppe: CreatedByUserID er NULL.
        if group["CreatedByUserID"] is None:
            raise HTTPException(
                status_code=403,
                detail="Only SUPER_ADMIN can manage global groups"
            )

        # Selvstændig gruppe: kun ejeren.
        if group["CreatedByUserID"] != user["user_id"]:
            raise HTTPException(
                status_code=403,
                detail="You do not have administrator access to this group"
            )

        return user, group

    # Eksisterende klub-/QR-gruppe.
    if group["OrganizationID"] is None:
        raise HTTPException(
            status_code=403,
            detail="Group is not linked to an organisation"
        )

    is_club_admin = any(
        club["club_id"] == group["OrganizationID"]
        and club["role"] == "CLUB_ADMIN"
        for club in user["clubs"]
    )

    if not is_club_admin:
        raise HTTPException(
            status_code=403,
            detail="You do not have administrator access to this group"
        )

    return user, group










class PlayerGroupUpdate(BaseModel):
    name: str



@app.put("/player-groups/{group_id}")
def update_player_group(
    group_id: int,
    data: PlayerGroupUpdate,
    authorization: str | None = Header(default=None)
):
    conn = get_conn()
    cur = conn.cursor()

    try:
        authorize_group_access(cur, authorization, group_id)

        cur.execute("""
            UPDATE PlayerGroups
            SET Name = %s
            WHERE ID = %s
        """, (
            data.name,
            group_id
        ))

        conn.commit()

        return {"success": True}

    except HTTPException:
        conn.rollback()
        raise

    except Exception as e:
        conn.rollback()
        raise HTTPException(
            status_code=500,
            detail=str(e)
        )

    finally:
        conn.close()






@app.delete("/player-groups/{group_id}")
def delete_player_group(
    group_id: int,
    authorization: str | None = Header(default=None)
):
    conn = get_conn()
    cur = conn.cursor()

    try:
        authorize_group_access(cur, authorization, group_id)

        cur.execute("""
            DELETE FROM PlayerGroups
            WHERE ID = %s
        """, (group_id,))

        conn.commit()

        return {"success": True}

    except HTTPException:
        conn.rollback()
        raise

    except Exception as e:
        conn.rollback()
        raise HTTPException(
            status_code=500,
            detail=str(e)
        )

    finally:
        conn.close()





class PlayerGroupMember(BaseModel):
    player_id: int
    group_id: int









@app.get("/users/{user_id}/groups")
def get_user_groups(
    user_id: int,
    authorization: str | None = Header(default=None)
):
    user = get_current_user(authorization)

    conn = get_conn()
    cur = conn.cursor()

    try:
        # Brugeren må altid se sine egne grupper.
        if user_id == user["user_id"]:
            cur.execute("""
                SELECT pg.ID, pg.Name, pg.ClubID
                FROM PlayerGroupMembers pgm
                JOIN PlayerGroups pg
                    ON pg.ID = pgm.GroupID
                WHERE pgm.PlayerID = %s
                ORDER BY pg.Name
            """, (user_id,))

            return cur.fetchall()

        # Super Admin må se alle brugeres grupper.
        if user["global_role"] == "SUPER_ADMIN":
            cur.execute("""
                SELECT pg.ID, pg.Name, pg.ClubID
                FROM PlayerGroupMembers pgm
                JOIN PlayerGroups pg
                    ON pg.ID = pgm.GroupID
                WHERE pgm.PlayerID = %s
                ORDER BY pg.Name
            """, (user_id,))

            return cur.fetchall()

        admin_club_ids = [
            club["club_id"]
            for club in user["clubs"]
            if club["role"] == "CLUB_ADMIN"
        ]

        conditions = ["pg.CreatedByUserID = %s"]
        params = [user_id, user["user_id"]]

        if admin_club_ids:
            placeholders = ",".join(["%s"] * len(admin_club_ids))
            conditions.append(f"""
                pg.ClubID IN (
                    SELECT cc.ID
                    FROM CustomerClub cc
                    WHERE cc.ClubID IN ({placeholders})
                )
            """)
            params.extend(admin_club_ids)

        if not any(
            club["role"] == "CLUB_ADMIN"
            for club in user["clubs"]
        ):
            raise HTTPException(
                status_code=403,
                detail="You do not have permission to view this player's groups"
            )

        cur.execute(f"""
            SELECT DISTINCT
                pg.ID,
                pg.Name,
                pg.ClubID
            FROM PlayerGroupMembers pgm
            JOIN PlayerGroups pg
                ON pg.ID = pgm.GroupID
            WHERE pgm.PlayerID = %s
              AND ({" OR ".join(conditions)})
            ORDER BY pg.Name
        """, tuple(params))

        return cur.fetchall()

    finally:
        conn.close()









@app.post("/users/{user_id}/groups/{group_id}")
def add_user_to_group(
    user_id: int,
    group_id: int,
    authorization: str | None = Header(default=None)
):
    conn = get_conn()
    cur = conn.cursor()

    try:
        authorize_group_access(cur, authorization, group_id)

        # Kontrollér at spilleren eksisterer
        cur.execute("""
            SELECT ID
            FROM Users
            WHERE ID = %s
            LIMIT 1
        """, (user_id,))

        if not cur.fetchone():
            raise HTTPException(
                status_code=404,
                detail="Player not found"
            )

        cur.execute("""
            INSERT IGNORE INTO PlayerGroupMembers
            (
                PlayerID,
                GroupID
            )
            VALUES (%s, %s)
        """, (user_id, group_id))

        conn.commit()

        return {"success": True}

    except HTTPException:
        conn.rollback()
        raise

    except Exception as e:
        conn.rollback()
        raise HTTPException(
            status_code=500,
            detail=str(e)
        )

    finally:
        conn.close()


@app.delete("/users/{user_id}/groups/{group_id}")
def remove_user_from_group(
    user_id: int,
    group_id: int,
    authorization: str | None = Header(default=None)
):
    conn = get_conn()
    cur = conn.cursor()

    try:
        authorize_group_access(cur, authorization, group_id)

        cur.execute("""
            DELETE FROM PlayerGroupMembers
            WHERE PlayerID = %s
              AND GroupID = %s
        """, (user_id, group_id))

        conn.commit()

        return {"success": True}

    except HTTPException:
        conn.rollback()
        raise

    except Exception as e:
        conn.rollback()
        raise HTTPException(
            status_code=500,
            detail=str(e)
        )

    finally:
        conn.close()









@app.get("/users")
def read_users(
    group_id: int | None = None,
    match_type_id: int | None = None,
    authorization: str | None = Header(default=None)
):
    user = get_current_user(authorization)

    is_super_admin = user["global_role"] == "SUPER_ADMIN"

    conn = get_conn()
    cur = conn.cursor()

    try:
        if is_super_admin:
            if group_id is None:
                cur.execute("""
                    SELECT
                        u.ID as id,
                        u.Navn as name,
                        COALESCE(
                            NULLIF(u.AvatarR2CloudFlare, ''),
                            CONCAT('/avatars/', u.ID, '.png')
                        ) as avatar,
                        IF(u.ButtonID IS NULL, 0, 1) as has_flic,
                        (
                            SELECT ue.Email
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email,
                        (
                            SELECT ue.IsVerified
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email_verified
                    FROM Users u
                    ORDER BY u.Navn
                """)

            elif group_id == -1:
                cur.execute("""
                    SELECT
                        u.ID as id,
                        u.Navn as name,
                        COALESCE(
                            NULLIF(u.AvatarR2CloudFlare, ''),
                            CONCAT('/avatars/', u.ID, '.png')
                        ) as avatar,
                        IF(u.ButtonID IS NULL, 0, 1) as has_flic,
                        (
                            SELECT ue.Email
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email,
                        (
                            SELECT ue.IsVerified
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email_verified
                    FROM Users u
                    LEFT JOIN PlayerGroupMembers pgm
                        ON pgm.PlayerID = u.ID
                    WHERE pgm.PlayerID IS NULL
                    ORDER BY u.Navn
                """)

            else:
                cur.execute("""
                    SELECT DISTINCT
                        u.ID as id,
                        u.Navn as name,
                        COALESCE(
                            NULLIF(u.AvatarR2CloudFlare, ''),
                            CONCAT('/avatars/', u.ID, '.png')
                        ) as avatar,
                        IF(u.ButtonID IS NULL, 0, 1) as has_flic,
                        (
                            SELECT ue.Email
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email,
                        (
                            SELECT ue.IsVerified
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email_verified
                    FROM Users u
                    JOIN PlayerGroupMembers pgm
                        ON pgm.PlayerID = u.ID
                    WHERE pgm.GroupID = %s
                    ORDER BY u.Navn
                """, (group_id,))

        else:
            if group_id == -1:
                return []

            if group_id is None:
                cur.execute("""
                    SELECT DISTINCT
                        u.ID as id,
                        u.Navn as name,
                        COALESCE(
                            NULLIF(u.AvatarR2CloudFlare, ''),
                            CONCAT('/avatars/', u.ID, '.png')
                        ) as avatar,
                        IF(u.ButtonID IS NULL, 0, 1) as has_flic,
                        (
                            SELECT ue.Email
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email,
                        (
                            SELECT ue.IsVerified
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email_verified
                    FROM Users u
                    JOIN PlayerGroupMembers pgm
                        ON pgm.PlayerID = u.ID
                    WHERE pgm.GroupID IN (
                        SELECT GroupID
                        FROM PlayerGroupMembers
                        WHERE PlayerID = %s
                    )
                    ORDER BY u.Navn
                """, (user["user_id"],))

            else:
                cur.execute("""
                    SELECT DISTINCT
                        u.ID as id,
                        u.Navn as name,
                        COALESCE(
                            NULLIF(u.AvatarR2CloudFlare, ''),
                            CONCAT('/avatars/', u.ID, '.png')
                        ) as avatar,
                        IF(u.ButtonID IS NULL, 0, 1) as has_flic,
                        (
                            SELECT ue.Email
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email,
                        (
                            SELECT ue.IsVerified
                            FROM UserAccounts ua
                            JOIN UserEmails ue
                                ON ue.UserAccountID = ua.ID
                            WHERE ua.UserID = u.ID
                              AND ue.EmailType = 'PERSONAL'
                            ORDER BY ue.IsPrimary DESC, ue.ID DESC
                            LIMIT 1
                        ) as email_verified
                    FROM Users u
                    JOIN PlayerGroupMembers pgm
                        ON pgm.PlayerID = u.ID
                    WHERE pgm.GroupID = %s
                      AND EXISTS (
                          SELECT 1
                          FROM PlayerGroupMembers own
                          WHERE own.GroupID = pgm.GroupID
                            AND own.PlayerID = %s
                      )
                    ORDER BY u.Navn
                """, (group_id, user["user_id"]))

        players = cur.fetchall()

        # Hent rating for den valgte sport
        if match_type_id is not None and players:
            player_ids = [
                int(player["id"])
                for player in players
            ]

            placeholders = ",".join(["%s"] * len(player_ids))

            cur.execute(f"""
                SELECT
                    PlayerID,
                    Rating
                FROM PlayerRatingCurrent
                WHERE ScopeType = 'SPORT'
                  AND GroupID = 0
                  AND MatchTypeID = %s
                  AND PlayerID IN ({placeholders})
            """, (match_type_id, *player_ids))

            rating_rows = cur.fetchall()

            ratings = {
                int(row["PlayerID"]): float(row["Rating"])
                for row in rating_rows
            }

            for player in players:
                player["rating"] = ratings.get(
                    int(player["id"]),
                    1500.0
                )

        return players

    finally:
        conn.close()

















@app.get("/club/{token}")
def get_club(token: str):
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        SELECT ClubName
        FROM CustomerClub
        WHERE PublicToken = %s
        LIMIT 1
    """, (token,))

    row = cur.fetchone()
    conn.close()

    return {
        "clubName": row["ClubName"] if row else ""
    }












@app.get("/api/scoreboard/{token}")
def get_scoreboard(token: str):
    conn = get_conn()

    try:
        with conn.cursor() as cursor:

            # =====================================================
            # 1. FIND KUNDEN VIA TOKEN
            # =====================================================

            cursor.execute("""
                SELECT
                    c.ID AS ClubID,
                    c.ClubName
                FROM CustomerClub cc
                INNER JOIN Clubs c
                    ON c.ID = cc.ClubID
                WHERE cc.PublicToken COLLATE utf8mb4_general_ci =
                      %s COLLATE utf8mb4_general_ci
                  AND cc.IsActive = 1
                  AND c.IsActive = 1
            """, (token,))

            club = cursor.fetchone()

            if not club:
                raise HTTPException(
                    status_code=404,
                    detail="Club not found"
                )

            club_id = club["ClubID"]

            # =====================================================
            # 2. HENT ALLE AKTIVE BANER UNDER KUNDEN
            # =====================================================

            cursor.execute("""
                SELECT
                    ID AS CustomerClubID,
                    ClubName AS CourtName,
                    PublicToken
                FROM CustomerClub
                WHERE ClubID = %s
                  AND IsActive = 1
                ORDER BY ClubName
            """, (club_id,))

            courts = cursor.fetchall()

            court_stats = {}

            for court in courts:
                court_stats[court["PublicToken"]] = {
                    "CustomerClubID": court["CustomerClubID"],
                    "CourtName": court["CourtName"],
                    "TotalMatches": 0,
                    "HomeWins": 0,
                    "AwayWins": 0
                }

            # =====================================================
            # 3. HENT ALLE FÆRDIGSPILLEDE KAMPE
            # =====================================================

            cursor.execute("""
                SELECT
                    mh.ID AS MatchID,
                    mh.PublicToken,
                    mh.Timestamp,
                    mh.StartedAt,
                    mh.FinishedAt,
                    mh.Status,
                    mh.IsCompleted,
                    mh.MatchTypeID,
                    mh.StartingServerMatchPlayerID,
                    mt.Name AS MatchTypeName
                FROM MatchHeader mh
                LEFT JOIN MatchType mt
                    ON mt.ID = mh.MatchTypeID
                WHERE mh.PublicToken COLLATE utf8mb4_general_ci IN (
                    SELECT PublicToken COLLATE utf8mb4_general_ci
                    FROM CustomerClub
                    WHERE ClubID = %s
                      AND IsActive = 1
                )
                  AND mh.IsCompleted = 1
                ORDER BY mh.Timestamp DESC
            """, (club_id,))

            matches = cursor.fetchall()

            # =====================================================
            # 4. INITIALISER SAMLET STATISTIK
            # =====================================================

            total_players = set()

            home_wins = 0
            away_wins = 0

            player_stats = {}

            # =====================================================
            # 5. GENNEMGÅ ALLE KAMPE
            # =====================================================

            for match in matches:

                match_id = match["MatchID"]

                # -------------------------------------------------
                # HENT KAMPENS SPILLERE OG AVATARS
                # -------------------------------------------------

                cursor.execute("""
                    SELECT
                        mp.PlayerNumber,
                        u.ID AS PlayerID,
                        u.Navn AS PlayerName,

                        COALESCE(
                            NULLIF(TRIM(u.AvatarR2CloudFlare), ''),
                            '/avatars/default.png'
                        ) AS Avatar

                    FROM MatchPlayers mp
                    LEFT JOIN Users u
                        ON u.ID = mp.PlayerID
                    WHERE mp.MatchID = %s
                    ORDER BY mp.PlayerNumber
                """, (match_id,))

                players = cursor.fetchall()

                # Sørg for både stort og lille feltnavn
                for player in players:
                    player["avatar"] = player["Avatar"]

                # Opdel hold
                if len(players) == 2:

                    match["HomePlayers"] = [players[0]]
                    match["AwayPlayers"] = [players[1]]

                else:

                    match["HomePlayers"] = [
                        p for p in players
                        if p["PlayerNumber"] in (1, 2)
                    ]

                    match["AwayPlayers"] = [
                        p for p in players
                        if p["PlayerNumber"] in (3, 4)
                    ]

                # -------------------------------------------------
                # FIND BANEN
                # -------------------------------------------------

                match["CourtName"] = next(
                    (
                        court["CourtName"]
                        for court in courts
                        if court["PublicToken"] == match["PublicToken"]
                    ),
                    None
                )

                # -------------------------------------------------
                # HENT SÆTRESULTATER
                # -------------------------------------------------

                cursor.execute("""
                    SELECT
                        SetNo,
                        HomeGames,
                        AwayGames
                    FROM MatchSetScore
                    WHERE MatchHeaderID = %s
                    ORDER BY SetNo
                """, (match_id,))

                set_scores = cursor.fetchall()

                match["SetScores"] = set_scores

                home_sets = 0
                away_sets = 0

                for score in set_scores:

                    if score["HomeGames"] > score["AwayGames"]:
                        home_sets += 1

                    elif score["AwayGames"] > score["HomeGames"]:
                        away_sets += 1

                match["HomeSetsWon"] = home_sets
                match["AwaySetsWon"] = away_sets

                # -------------------------------------------------
                # FIND KAMPENS VINDER
                # -------------------------------------------------

                if home_sets > away_sets:

                    winner = "Home"
                    home_wins += 1

                elif away_sets > home_sets:

                    winner = "Away"
                    away_wins += 1

                else:

                    winner = None

                match["Winner"] = winner

                # -------------------------------------------------
                # STATISTIK PR. BANE
                # -------------------------------------------------

                court_token = match["PublicToken"]

                if court_token in court_stats:

                    court_stats[court_token]["TotalMatches"] += 1

                    if winner == "Home":
                        court_stats[court_token]["HomeWins"] += 1

                    elif winner == "Away":
                        court_stats[court_token]["AwayWins"] += 1

                # =================================================
                # 6. INDIVIDUEL SPILLERSTATISTIK
                # =================================================

                for player in players:

                    if player["PlayerID"] is None:
                        continue

                    player_id = int(player["PlayerID"])

                    total_players.add(player_id)

                    if player_id not in player_stats:

                        player_stats[player_id] = {
                            "PlayerID": player_id,
                            "PlayerName": player["PlayerName"],
                            "Avatar": player["Avatar"],
                            "avatar": player["avatar"],

                            "Matches": 0,
                            "Wins": 0,
                            "Losses": 0,

                            "WinPercentage": 0,
                            "RankingScore": 0,

                            "ServeGames": 0,
                            "WonServeGames": 0,
                            "ServeHoldPct": None
                        }

                    stats = player_stats[player_id]

                    stats["Matches"] += 1

                    player_number = int(player["PlayerNumber"])

                    if winner == "Home" and player_number in (1, 2):
                        stats["Wins"] += 1

                    elif winner == "Away" and player_number in (3, 4):
                        stats["Wins"] += 1

                    elif winner == "Home" and player_number in (3, 4):
                        stats["Losses"] += 1

                    elif winner == "Away" and player_number in (1, 2):
                        stats["Losses"] += 1

                # =================================================
                # 7. SCORE HOLD % – EKSISTERENDE SERVERMOTOR
                # =================================================

                starting_server_id = match["StartingServerMatchPlayerID"]

                if starting_server_id:

                    cursor.execute("""
                        SELECT
                            PlayerID,
                            PlayerNumber
                        FROM MatchPlayers
                        WHERE MatchID = %s
                        ORDER BY PlayerNumber
                    """, (match_id,))

                    server_players = cursor.fetchall()

                    server_history = debug_padel_server_history(
                        cursor,
                        match_id,
                        server_players,
                        starting_server_id
                    )

                    cursor.execute("""
                        SELECT
                            ID,
                            HomeTeamPoint,
                            AwayTeamPoint,
                            HomeGame,
                            AwayGame,
                            HomeSet,
                            AwaySet,
                            ClosedRow
                        FROM MatchDetailPoint
                        WHERE MatchHeaderID = %s
                          AND Deleted = 0
                        ORDER BY ID
                    """, (match_id,))

                    history = cursor.fetchall()

                    for i in range(
                        1,
                        min(len(history), len(server_history))
                    ):

                        row = history[i]
                        previous = history[i - 1]

                        if int(row["ClosedRow"] or 0) != 1:
                            continue

                        previous_games = (
                            int(previous["HomeGame"] or 0)
                            + int(previous["AwayGame"] or 0)
                        )

                        current_games = (
                            int(row["HomeGame"] or 0)
                            + int(row["AwayGame"] or 0)
                        )

                        previous_home_set = int(
                            previous["HomeSet"] or 0
                        )

                        previous_away_set = int(
                            previous["AwaySet"] or 0
                        )

                        current_home_set = int(
                            row["HomeSet"] or 0
                        )

                        current_away_set = int(
                            row["AwaySet"] or 0
                        )

                        same_set = (
                            previous_home_set == current_home_set
                            and previous_away_set == current_away_set
                        )

                        if same_set:

                            if current_games != previous_games + 1:
                                continue

                            home_won = (
                                int(row["HomeGame"] or 0)
                                > int(previous["HomeGame"] or 0)
                            )

                        else:

                            if current_games != 0:
                                continue

                            home_won = (
                                current_home_set > previous_home_set
                            )

                        server_id = int(
                            server_history[i]["ServerPlayerID"]
                        )

                        if server_id not in player_stats:
                            continue

                        stats = player_stats[server_id]

                        server_player = next(
                            (
                                p for p in server_players
                                if int(p["PlayerID"]) == server_id
                            ),
                            None
                        )

                        if not server_player:
                            continue

                        server_is_home = (
                            int(server_player["PlayerNumber"]) <= 2
                        )

                        stats["ServeGames"] += 1

                        server_won = (
                            (server_is_home and home_won)
                            or
                            (not server_is_home and not home_won)
                        )

                        if server_won:
                            stats["WonServeGames"] += 1

            # =====================================================
            # 8. BEREGN PROCENTER OG RANKING
            # =====================================================

            player_statistics = []

            for stats in player_stats.values():

                if stats["Matches"] > 0:

                    stats["WinPercentage"] = round(
                        stats["Wins"] / stats["Matches"] * 100,
                        1
                    )

                else:

                    stats["WinPercentage"] = 0

                stats["RankingScore"] = round(
                    (
                        (stats["Wins"] + 2.5)
                        /
                        (stats["Matches"] + 5)
                    ) * 100,
                    1
                )

                if stats["ServeGames"] > 0:

                    stats["ServeHoldPct"] = round(
                        stats["WonServeGames"]
                        / stats["ServeGames"] * 100,
                        1
                    )

                else:

                    stats["ServeHoldPct"] = None

                player_statistics.append(stats)

            # =====================================================
            # 9. HENT GLOBAL ELO-RATING
            # =====================================================

            if player_statistics:

                player_ids = [
                    int(player["PlayerID"])
                    for player in player_statistics
                ]

                placeholders = ",".join(
                    ["%s"] * len(player_ids)
                )

                cursor.execute(f"""
                    SELECT
                        PlayerID,
                        Rating
                    FROM PlayerRatingCurrent
                    WHERE ScopeType = 'GLOBAL'
                      AND GroupID = 0
                      AND MatchTypeID = 0
                      AND PlayerID IN ({placeholders})
                """, tuple(player_ids))

                rating_rows = cursor.fetchall()

                ratings = {
                    int(row["PlayerID"]): float(row["Rating"])
                    for row in rating_rows
                }

                for player in player_statistics:
                    player["Rating"] = ratings.get(
                        int(player["PlayerID"]),
                        1500.0
                    )

            # =====================================================
            # 10. SORTER EFTER ELO
            # =====================================================

            player_statistics.sort(
                key=lambda x: x["Rating"],
                reverse=True
            )

            # =====================================================
            # 11. SAMLET STATISTIK
            # =====================================================

            statistics = {
                "TotalMatches": len(matches),
                "TotalPlayers": len(total_players),
                "HomeWins": home_wins,
                "AwayWins": away_wins,
                "MatchesPerCourt": list(court_stats.values())
            }

            # =====================================================
            # 12. RETURNER SCOREBOARD
            # =====================================================

            return {
                "club": club,
                "courts": courts,
                "statistics": statistics,
                "playerStatistics": player_statistics,
                "matches": matches
            }

    finally:
        conn.close()



















@app.get("/api/group-scoreboard/{group_id}")
def get_group_scoreboard(group_id: int, period: str = "30days", sport: str = "all"):

    # Kun tilladte perioder
    period_intervals = {
        "14days": 14,
        "30days": 30,
        "quarter": 90,
        "halfyear": 180,
        "year": 365,
        "always": None
    }

    if period not in period_intervals:
        raise HTTPException(
            status_code=400,
            detail="Invalid period"
        )

    conn = get_conn()

    try:
        with conn.cursor() as cursor:

            # -------------------------------------------------
            # 1. HENT GRUPPEN
            # -------------------------------------------------

            cursor.execute("""
                SELECT
                    ID AS GroupID,
                    Name AS GroupName
                FROM PlayerGroups
                WHERE ID = %s
                  AND IsActive = 1
            """, (group_id,))

            group = cursor.fetchone()

            if not group:
                raise HTTPException(
                    status_code=404,
                    detail="Group not found"
                )

            # -------------------------------------------------
            # 2. HENT AFSLUTTEDE KAMPE I GRUPPEN
            # -------------------------------------------------

            interval_days = period_intervals[period]

            period_sql = ""
            sport_sql = ""
            query_params = [group_id]

            if interval_days is not None:
                period_sql = """
                    AND COALESCE(mh.StartedAt, mh.Timestamp)
                        >= DATE_SUB(NOW(), INTERVAL %s DAY)
                """
                query_params.append(interval_days)

            if sport == "padel":
                sport_sql = "AND LOWER(mt.Name) LIKE '%%padel%%'"

            elif sport == "tennis":
                sport_sql = """
                    AND LOWER(mt.Name) LIKE '%%tennis%%'
                    AND LOWER(mt.Name) NOT LIKE '%%padel%%'
                """

            elif sport == "bordtennis":
                sport_sql = "AND LOWER(mt.Name) LIKE '%%bordtennis%%'"

            elif sport != "all":
                raise HTTPException(
                    status_code=400,
                    detail="Invalid sport"
                )

            query = f"""
                SELECT
                    mh.ID AS MatchID,
                    mh.PublicToken,
                    mh.Timestamp,
                    mh.StartedAt,
                    mh.FinishedAt,
                    mh.Status,
                    mh.IsCompleted,
                    mh.MatchTypeID,
                    mh.StartingServerMatchPlayerID,
                    mt.Name AS MatchTypeName

                FROM MatchHeader mh

                LEFT JOIN MatchType mt
                    ON mt.ID = mh.MatchTypeID

                INNER JOIN MatchPlayers mp
                    ON mp.MatchID = mh.ID

                LEFT JOIN PlayerGroupMembers pgm
                    ON pgm.GroupID = %s
                    AND pgm.PlayerID = CAST(mp.PlayerID AS UNSIGNED)
                    AND mp.PlayerID REGEXP '^[0-9]+$'

                WHERE mh.IsCompleted = 1
                {period_sql}
                {sport_sql}

                GROUP BY
                    mh.ID,
                    mh.PublicToken,
                    mh.Timestamp,
                    mh.StartedAt,
                    mh.FinishedAt,
                    mh.Status,
                    mh.IsCompleted,
                    mh.MatchTypeID,
                    mh.StartingServerMatchPlayerID,
                    mt.Name

                HAVING
                    COUNT(mp.ID) IN (2, 4)
                    AND COUNT(DISTINCT
                        CASE
                            WHEN pgm.PlayerID IS NOT NULL
                            THEN CAST(mp.PlayerID AS UNSIGNED)
                        END
                    ) = COUNT(mp.ID)

                ORDER BY COALESCE(mh.FinishedAt, mh.Timestamp) DESC
            """

            cursor.execute(query, tuple(query_params))

            matches = cursor.fetchall()

            # -------------------------------------------------
            # 3. INITIALISER STATISTIK
            # -------------------------------------------------

            total_players = set()
            home_wins = 0
            away_wins = 0
            player_stats = {}

            # -------------------------------------------------
            # 4. GENNEMGÅ KAMPENE
            # -------------------------------------------------

            for match in matches:

                match_id = match["MatchID"]

                # Hent spillere og avatarer
                cursor.execute("""
                    SELECT
                        mp.PlayerNumber,
                        u.ID AS PlayerID,
                        u.Navn AS PlayerName,
                        COALESCE(
                            NULLIF(TRIM(u.AvatarR2CloudFlare), ''),
                            '/avatars/default.png'
                        ) AS Avatar
                    FROM MatchPlayers mp
                    LEFT JOIN Users u
                        ON u.ID = mp.PlayerID
                    WHERE mp.MatchID = %s
                    ORDER BY mp.PlayerNumber
                """, (match_id,))

                players = cursor.fetchall()

                for player in players:
                    player["avatar"] = player["Avatar"]

                if len(players) == 2:
                    match["HomePlayers"] = [players[0]]
                    match["AwayPlayers"] = [players[1]]
                else:
                    match["HomePlayers"] = [
                        p for p in players
                        if p["PlayerNumber"] in (1, 2)
                    ]

                    match["AwayPlayers"] = [
                        p for p in players
                        if p["PlayerNumber"] in (3, 4)
                    ]

                # Hent sætresultater
                cursor.execute("""
                    SELECT
                        SetNo,
                        HomeGames,
                        AwayGames
                    FROM MatchSetScore
                    WHERE MatchHeaderID = %s
                    ORDER BY SetNo
                """, (match_id,))

                set_scores = cursor.fetchall()
                match["SetScores"] = set_scores

                home_sets = 0
                away_sets = 0

                for score in set_scores:
                    if score["HomeGames"] > score["AwayGames"]:
                        home_sets += 1
                    elif score["AwayGames"] > score["HomeGames"]:
                        away_sets += 1

                match["HomeSetsWon"] = home_sets
                match["AwaySetsWon"] = away_sets

                if home_sets > away_sets:
                    winner = "Home"
                    home_wins += 1
                elif away_sets > home_sets:
                    winner = "Away"
                    away_wins += 1
                else:
                    winner = None

                match["Winner"] = winner

                # ---------------------------------------------
                # INDIVIDUEL SPILLERSTATISTIK
                # ---------------------------------------------

                for player in players:

                    if player["PlayerID"] is None:
                        continue

                    player_id = int(player["PlayerID"])
                    total_players.add(player_id)

                    if player_id not in player_stats:
                        player_stats[player_id] = {
                            "PlayerID": player_id,
                            "PlayerName": player["PlayerName"],
                            "Avatar": player["Avatar"],
                            "avatar": player["avatar"],
                            "Matches": 0,
                            "Wins": 0,
                            "Losses": 0,
                            "WinPercentage": 0,
                            "RankingScore": 0,
                            "ServeGames": 0,
                            "WonServeGames": 0,
                            "ServeHoldPct": None
                        }

                    stats = player_stats[player_id]
                    stats["Matches"] += 1

                    player_number = int(player["PlayerNumber"])

                    if winner == "Home" and player_number in (1, 2):
                        stats["Wins"] += 1
                    elif winner == "Away" and player_number in (3, 4):
                        stats["Wins"] += 1
                    elif winner == "Home" and player_number in (3, 4):
                        stats["Losses"] += 1
                    elif winner == "Away" and player_number in (1, 2):
                        stats["Losses"] += 1

                # ---------------------------------------------
                # SCORE HOLD – SAMME SERVERMOTOR SOM CORPORATE
                # ---------------------------------------------

                starting_server_id = match["StartingServerMatchPlayerID"]

                if starting_server_id:

                    cursor.execute("""
                        SELECT
                            PlayerID,
                            PlayerNumber
                        FROM MatchPlayers
                        WHERE MatchID = %s
                        ORDER BY PlayerNumber
                    """, (match_id,))

                    server_players = cursor.fetchall()

                    server_history = debug_padel_server_history(
                        cursor,
                        match_id,
                        server_players,
                        starting_server_id
                    )

                    cursor.execute("""
                        SELECT
                            ID,
                            HomeTeamPoint,
                            AwayTeamPoint,
                            HomeGame,
                            AwayGame,
                            HomeSet,
                            AwaySet,
                            ClosedRow
                        FROM MatchDetailPoint
                        WHERE MatchHeaderID = %s
                          AND Deleted = 0
                        ORDER BY ID
                    """, (match_id,))

                    history = cursor.fetchall()

                    for i in range(
                        1,
                        min(len(history), len(server_history))
                    ):

                        row = history[i]
                        previous = history[i - 1]

                        if int(row["ClosedRow"] or 0) != 1:
                            continue

                        previous_games = (
                            int(previous["HomeGame"] or 0)
                            + int(previous["AwayGame"] or 0)
                        )

                        current_games = (
                            int(row["HomeGame"] or 0)
                            + int(row["AwayGame"] or 0)
                        )

                        previous_home_set = int(
                            previous["HomeSet"] or 0
                        )
                        previous_away_set = int(
                            previous["AwaySet"] or 0
                        )
                        current_home_set = int(
                            row["HomeSet"] or 0
                        )
                        current_away_set = int(
                            row["AwaySet"] or 0
                        )

                        same_set = (
                            previous_home_set == current_home_set
                            and previous_away_set == current_away_set
                        )

                        if same_set:

                            if current_games != previous_games + 1:
                                continue

                            home_won = (
                                int(row["HomeGame"] or 0)
                                > int(previous["HomeGame"] or 0)
                            )

                        else:

                            if current_games != 0:
                                continue

                            home_won = (
                                current_home_set > previous_home_set
                            )

                        server_id = int(
                            server_history[i]["ServerPlayerID"]
                        )

                        if server_id not in player_stats:
                            continue

                        server_player = next(
                            (
                                p for p in server_players
                                if int(p["PlayerID"]) == server_id
                            ),
                            None
                        )

                        if not server_player:
                            continue

                        stats = player_stats[server_id]

                        server_is_home = (
                            int(server_player["PlayerNumber"]) <= 2
                        )

                        stats["ServeGames"] += 1

                        server_won = (
                            (server_is_home and home_won)
                            or (not server_is_home and not home_won)
                        )

                        if server_won:
                            stats["WonServeGames"] += 1

            # -------------------------------------------------
            # 5. BEREGN RANKING OG PROCENTER
            # -------------------------------------------------

            player_statistics = []

            for stats in player_stats.values():

                if stats["Matches"] > 0:
                    stats["WinPercentage"] = round(
                        stats["Wins"] / stats["Matches"] * 100,
                        1
                    )
                else:
                    stats["WinPercentage"] = 0

                stats["RankingScore"] = round(
                    (
                        (stats["Wins"] + 2.5)
                        /
                        (stats["Matches"] + 5)
                    ) * 100,
                    1
                )

                if stats["ServeGames"] > 0:
                    stats["ServeHoldPct"] = round(
                        stats["WonServeGames"]
                        / stats["ServeGames"] * 100,
                        1
                    )
                else:
                    stats["ServeHoldPct"] = None

                player_statistics.append(stats)

            # -------------------------------------------------
            # 6. HENT GRUPPENS ELO-RATING
            # -------------------------------------------------

            if player_statistics:

                player_ids = [
                    int(player["PlayerID"])
                    for player in player_statistics
                ]

                placeholders = ",".join(
                    ["%s"] * len(player_ids)
                )

                cursor.execute(f"""
                    SELECT
                        PlayerID,
                        Rating
                    FROM PlayerRatingCurrent
                    WHERE ScopeType = 'GROUP'
                      AND GroupID = %s
                      AND MatchTypeID = 0
                      AND PlayerID IN ({placeholders})
                """, tuple([group_id] + player_ids))

                rating_rows = cursor.fetchall()

                ratings = {
                    int(row["PlayerID"]): float(row["Rating"])
                    for row in rating_rows
                }

                for player in player_statistics:
                    player["Rating"] = ratings.get(
                        int(player["PlayerID"]),
                        1500.0
                    )

            # -------------------------------------------------
            # 7. SORTER EFTER GRUPPENS ELO
            # -------------------------------------------------

            player_statistics.sort(
                key=lambda x: x["Rating"],
                reverse=True
            )

            # -------------------------------------------------
            # 8. RETURNER SCOREBOARD
            # -------------------------------------------------

            statistics = {
                "TotalMatches": len(matches),
                "TotalPlayers": len(total_players),
                "HomeWins": home_wins,
                "AwayWins": away_wins
            }

            return {
                "group": group,
                "period": period,
                "statistics": statistics,
                "playerStatistics": player_statistics,
                "matches": matches
            }

    finally:
        conn.close()

















class CorporateButtonCreate(BaseModel):
    button_id: str
    public_token: str
    description: str


class CorporateButtonCheck(BaseModel):
    button_id: str


@app.get("/corporate-buttons")
def get_corporate_buttons():

    conn = get_conn()
    cur = conn.cursor()

    try:

        cur.execute("""
            SELECT
                cb.ID,
                cb.ButtonID,
                cb.PublicToken,
                cb.Description,
                cb.Active,
                cb.CreatedDate,
                c.ClubName
            FROM CorporateButtons cb
            LEFT JOIN CustomerClub c
            ON cb.PublicToken = c.PublicToken
            ORDER BY Description
        """)

        return cur.fetchall()

    finally:
        conn.close()



@app.post("/corporate-buttons")
def create_corporate_button(data: CorporateButtonCreate):

    conn = get_conn()
    cur = conn.cursor()

    try:

        cur.execute("""
            INSERT INTO CorporateButtons
            (
                ButtonID,
                PublicToken,
                Description
            )
            VALUES
            (
                %s,
                %s,
                %s
            )
        """,
        (
            data.button_id,
            data.public_token,
            data.description
        ))

        conn.commit()

        return {
            "success": True,
            "id": cur.lastrowid
        }

    except Exception as e:

        conn.rollback()

        return {
            "error": str(e)
        }

    finally:

        conn.close()



@app.delete("/corporate-buttons/{button_id}")
def delete_corporate_button(button_id:int):

    conn = get_conn()
    cur = conn.cursor()

    try:

        cur.execute("""
            DELETE
            FROM CorporateButtons
            WHERE ID=%s
        """,(button_id,))

        conn.commit()

        return {
            "success":True
        }

    except Exception as e:

        conn.rollback()

        return {
            "error":str(e)
        }

    finally:

        conn.close()




@app.post("/corporate-buttons/check")
def check_corporate_button(data: CorporateButtonCheck):

    conn = get_conn()
    cur = conn.cursor()

    try:

        # Findes den på en spiller?
        cur.execute("""
            SELECT Navn
            FROM Users
            WHERE ButtonID=%s
            LIMIT 1
        """,(data.button_id,))

        user = cur.fetchone()

        if user:

            return {
                "status":"player",
                "name":user["Navn"]
            }

        # Findes den som corporate?

        cur.execute("""
            SELECT ID
            FROM CorporateButtons
            WHERE ButtonID=%s
            LIMIT 1
        """,(data.button_id,))

        corp = cur.fetchone()

        if corp:

            return {
                "status":"corporate"
            }

        return {
            "status":"free"
        }

    finally:

        conn.close()





@app.post("/webhook_test/{action}")
async def webhook_test(action: str, request: Request):
    global active_test

    print(f"\n=== FLIC TEST ({action}) ===")

    button_id = request.headers.get("button-serial-number")
    button_name = request.headers.get("button-name")

    print("\nHeaders:")
    for key, value in request.headers.items():
        print(f"{key}: {value}")

    body = await request.body()

    print("\nBody:")
    print(body.decode())

    # Ingen aktiv test
    if not active_test:
        return {
            "success": True,
            "action": action,
        }

    # Timeout efter 2 minutter
    if time.time() - active_test["started"] > 120:
        active_test = None
        return {
            "success": True,
            "action": action,
        }

    # Opdater testen
    active_test["button"] = button_id
    active_test["button_name"] = button_name

    if action == "push":
        active_test["push"] = True
    elif action == "double_push":
        active_test["double_push"] = True
    elif action == "hold":
        active_test["hold"] = True

    print("UPDATED:", active_test, flush=True)

    # Er testen færdig?
    if (
        active_test["push"]
        and active_test["double_push"]
        and active_test["hold"]
    ):
        print("TEST COMPLETED", flush=True)
        active_test["completed"] = True

    print("============================\n")

    return {
        "success": True,
        "action": action,
    }



@app.post("/api/flic/test/start")
def start_flic_test():
    import uuid
    
    global active_test

    # Er der en aktiv test?
    if (
        active_test
        and time.time() - active_test["started"] < 120
    ):
        return {
            "success": False,
            "message": "En anden bruger tester allerede en Flic Button."
        }
    
    session_id = str(uuid.uuid4())

    active_test = {
        "session_id": session_id,
        "started": time.time(),
        "button": None,
        "button_name": None,
        "push": False,
        "double_push": False,
        "hold": False,
    }
    print("START", session_id, flush=True)
    print(active_test, flush=True)
    return {
        "success": True,
        "session_id": session_id
    }


@app.get("/api/flic/test/{session_id}")
def get_flic_test(session_id: str):
    global active_test
    print("GET", session_id, flush=True)
    print(active_test, flush=True)
    

    if not active_test:
        return {}

    if active_test["session_id"] != session_id:
        return {}

    # timeout
    if time.time() - active_test["started"] > 120:
        active_test = None
        return {}

    return active_test
    

from uuid import uuid4
from datetime import datetime, timedelta
from fastapi import HTTPException


@app.get("/match-button-points/{match_id}")
def get_match_button_points(match_id: int):
    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute("""
            WITH source1 AS (
                SELECT
                    ButtonID_Home AS ButtonID,
                    COUNT(*) AS AntalPoint
                FROM MatchDetailPoint
                WHERE MatchHeaderID = %s
                  AND Deleted = 0
                  AND ButtonID_Home IS NOT NULL
                GROUP BY ButtonID_Home

                UNION ALL

                SELECT
                    ButtonID_away AS ButtonID,
                    COUNT(*) AS AntalPoint
                FROM MatchDetailPoint
                WHERE MatchHeaderID = %s
                  AND Deleted = 0
                  AND ButtonID_away IS NOT NULL
                GROUP BY ButtonID_away
            )
            SELECT
                mp.PlayerNumber,
                mp.PlayerID,
                u.navn AS Navn,
                mp.ButtonID,
                COALESCE(s.AntalPoint, 0) AS AntalPoint
            FROM MatchPlayers mp
            LEFT JOIN Users u
                ON u.ID = mp.PlayerID
            LEFT JOIN source1 s
                ON s.ButtonID = mp.ButtonID
            WHERE mp.MatchID = %s
            ORDER BY mp.PlayerNumber
        """, (match_id, match_id, match_id))

        return cur.fetchall()

    finally:
        cur.close()
        conn.close()




@app.post("/admin/r2-test")
def test_r2_connection(
    authorization: str | None = Header(default=None)
):
    user = get_current_user(authorization)

    if user["global_role"] != "SUPER_ADMIN":
        raise HTTPException(
            status_code=403,
            detail="Superadmin adgang kræves"
        )

    required = [
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
        "R2_PUBLIC_BASE_URL"
    ]

    missing = [
        key for key in required
        if not os.getenv(key)
    ]

    if missing:
        raise HTTPException(
            status_code=500,
            detail=f"Manglende R2 environment variables: {missing}"
        )

    try:
        s3 = boto3.client(
            "s3",
            endpoint_url=(
                f"https://{os.environ['R2_ACCOUNT_ID']}"
                ".r2.cloudflarestorage.com"
            ),
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            region_name="auto"
        )

        bucket = os.environ["R2_BUCKET_NAME"]
        key = "r2-test/connection-test.txt"

        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=b"PushIT R2 connection test OK",
            ContentType="text/plain"
        )

        public_url = (
            os.environ["R2_PUBLIC_BASE_URL"].rstrip("/")
            + "/"
            + key
        )

        return {
            "status": "ok",
            "message": "R2 upload successful",
            "object_key": key,
            "public_url": public_url
        }

    except Exception as e:
        print("R2 TEST ERROR:", str(e), flush=True)

        raise HTTPException(
            status_code=500,
            detail=f"R2 test failed: {str(e)}"
        )





@app.post("/users/{user_id}/avatar-r2")
async def upload_avatar_r2(
    user_id: int,
    avatar: UploadFile = File(...),
    authorization: str | None = Header(default=None)
):
    # --------------------------------------------------
    # 1. LOGIN OG ADGANGSKONTROL
    # --------------------------------------------------

    user = get_current_user(authorization)

    is_super_admin = user["global_role"] == "SUPER_ADMIN"

    admin_club_ids = {
        club["club_id"]
        for club in user.get("clubs", [])
        if club["role"] == "CLUB_ADMIN"
        and club["club_id"] is not None
    }

    # --------------------------------------------------
    # 2. VALIDER FILEN
    # --------------------------------------------------

    if avatar.content_type != "image/png":
        raise HTTPException(
            status_code=400,
            detail="Kun PNG-filer accepteres"
        )

    image_data = await avatar.read()

    if not image_data:
        raise HTTPException(
            status_code=400,
            detail="Filen er tom"
        )

    original_size = len(image_data)

    # Maksimal uploadstørrelse: 10 MB
    if original_size > 10 * 1024 * 1024:
        raise HTTPException(
            status_code=400,
            detail="Maksimal filstørrelse er 10 MB"
        )

    # --------------------------------------------------
    # 3. KONTROLLER SPILLER OG ADMINRETTIGHEDER
    # --------------------------------------------------

    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute(
            """
            SELECT ID
            FROM Users
            WHERE ID = %s
            """,
            (user_id,)
        )

        player = cur.fetchone()

        if not player:
            raise HTTPException(
                status_code=404,
                detail="Bruger ikke fundet"
            )

        # Club Admin må kun uploade til spillere
        # med medlemskab i egen klub.

        if not is_super_admin:

            if not admin_club_ids:
                raise HTTPException(
                    status_code=403,
                    detail="Administratoradgang kræves"
                )

            placeholders = ",".join(
                ["%s"] * len(admin_club_ids)
            )

            cur.execute(
                f"""
                SELECT COUNT(*) AS player_count
                FROM PlayerGroupMembers pgm
                JOIN PlayerGroups pg
                    ON pg.ID = pgm.GroupID
                WHERE pgm.PlayerID = %s
                  AND pg.ClubID IN ({placeholders})
                """,
                (user_id, *admin_club_ids)
            )

            result = cur.fetchone()

            if not result or result["player_count"] == 0:
                raise HTTPException(
                    status_code=403,
                    detail="Du har ikke adgang til denne spiller"
                )

    finally:
        conn.close()

    # --------------------------------------------------
    # 4. OPTIMER BILLEDET
    # --------------------------------------------------

    try:
        image = Image.open(BytesIO(image_data))

        if image.format != "PNG":
            raise HTTPException(
                status_code=400,
                detail="Filen er ikke et gyldigt PNG-billede"
            )

        image.load()

        # Skaler ned til maksimalt 700 x 700.
        # Billedets proportioner bevares.
        image.thumbnail(
            (700, 700),
            Image.Resampling.LANCZOS
        )

        width, height = image.size

        output = BytesIO()

        image.save(
            output,
            format="PNG",
            optimize=True,
            compress_level=9
        )

        optimized_data = output.getvalue()

        optimized_size = len(optimized_data)

    except HTTPException:
        raise

    except Exception as e:
        print("IMAGE PROCESSING ERROR:", str(e), flush=True)

        raise HTTPException(
            status_code=400,
            detail="Billedet kunne ikke behandles"
        )

    # --------------------------------------------------
    # 5. UPLOAD TIL CLOUDFLARE R2
    # --------------------------------------------------

    try:
        s3 = boto3.client(
            "s3",
            endpoint_url=(
                f"https://{os.environ['R2_ACCOUNT_ID']}"
                ".r2.cloudflarestorage.com"
            ),
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            region_name="auto"
        )

        bucket = os.environ["R2_BUCKET_NAME"]

        key = f"avatars/{user_id}.png"

        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=optimized_data,
            ContentType="image/png"
        )

        public_url = (
            os.environ["R2_PUBLIC_BASE_URL"].rstrip("/")
            + "/"
            + key
        )

    except Exception as e:
        print("R2 AVATAR ERROR:", str(e), flush=True)

        raise HTTPException(
            status_code=500,
            detail="Avatar kunne ikke uploades til Cloudflare R2"
        )

    # --------------------------------------------------
    # 6. GEM URL I DATABASE
    # --------------------------------------------------

    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute(
            """
            UPDATE Users
            SET AvatarR2CloudFlare = %s
            WHERE ID = %s
            """,
            (public_url, user_id)
        )

        conn.commit()

    except Exception as e:
        conn.rollback()

        print("AVATAR DATABASE ERROR:", str(e), flush=True)

        raise HTTPException(
            status_code=500,
            detail="Billedet blev uploadet, men URL kunne ikke gemmes i databasen"
        )

    finally:
        conn.close()

    # --------------------------------------------------
    # 7. RETURNER RESULTAT
    # --------------------------------------------------

    return {
        "status": "ok",
        "user_id": user_id,
        "object_key": key,
        "avatar_url": public_url,
        "original_size_kb": round(original_size / 1024, 2),
        "optimized_size_kb": round(optimized_size / 1024, 2),
        "width": width,
        "height": height
    }


