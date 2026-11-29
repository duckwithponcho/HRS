import os

import psycopg
from psycopg import sql
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = (
    f"postgresql://{os.getenv('LOCAL_USER')}:"
    f"{os.getenv('LOCAL_PASSWORD')}@postgres:5432/"
    f"{os.getenv('LOCAL_DB')}"
    )
GAME_DB = os.getenv("GAME_DB", os.getenv("LOCAL_DB", "game_db"))
ADMIN_DATABASE_URL = (
    f"postgresql://{os.getenv('LOCAL_USER')}:"
    f"{os.getenv('LOCAL_PASSWORD')}@postgres:5432/"
    f"{os.getenv('POSTGRES_ADMIN_DB', 'auth_db')}"
)

def get_connection():
    return psycopg.connect(DATABASE_URL)


def ensure_game_database():
    # postgres/init.sql only runs for a fresh data volume. This also provisions
    # game_db safely when an existing volume predates that init script.
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (GAME_DB,))
            if cursor.fetchone() is None:
                cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(GAME_DB)))


def initialize_database():
    ensure_game_database()
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cursor:
            cursor.execute("CREATE EXTENSION IF NOT EXISTS citext")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS gameRooms (
                    roomName CITEXT PRIMARY KEY,
                    playerNames TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
                    gameStarted BOOLEAN NOT NULL DEFAULT FALSE
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS games (
                    id SERIAL PRIMARY KEY,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        conn.commit()
