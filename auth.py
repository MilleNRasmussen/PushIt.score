import os
import pymysql


from fastapi import APIRouter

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
