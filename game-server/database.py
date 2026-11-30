import os

import psycopg
from psycopg import sql
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = (
    f"postgresql://{os.getenv('LOCAL_USER')}:"
    f"{os.getenv('LOCAL_PASSWORD')}@postgres:5432/"
    f"{os.getenv('GAME_DB')}"
    )
GAME_DB = os.getenv("GAME_DB")
ADMIN_DATABASE_URL = (
    f"postgresql://{os.getenv('LOCAL_USER')}:"
    f"{os.getenv('LOCAL_PASSWORD')}@postgres:5432/"
    f"{os.getenv('AUTH_DB')}"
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
                    gameStarted BOOLEAN NOT NULL DEFAULT FALSE,
                    max_player_count INTEGER NOT NULL DEFAULT 10,
                    map_seed BIGINT NOT NULL DEFAULT 0,
                    map_layout JSONB,
                    round_duration_seconds INTEGER NOT NULL DEFAULT 60,
                    respawn_delay_seconds INTEGER NOT NULL DEFAULT 3,
                    CHECK (max_player_count BETWEEN 2 AND 10),
                    CHECK (map_seed BETWEEN 0 AND 2147483647),
                    CHECK (round_duration_seconds BETWEEN 0 AND 180),
                    CHECK (respawn_delay_seconds BETWEEN 0 AND 5)
                )
            """)
            cursor.execute("ALTER TABLE gameRooms ADD COLUMN IF NOT EXISTS max_player_count INTEGER NOT NULL DEFAULT 10")
            cursor.execute("ALTER TABLE gameRooms ADD COLUMN IF NOT EXISTS map_seed BIGINT NOT NULL DEFAULT 0")
            cursor.execute("ALTER TABLE gameRooms ADD COLUMN IF NOT EXISTS map_layout JSONB")
            cursor.execute("ALTER TABLE gameRooms ADD COLUMN IF NOT EXISTS round_duration_seconds INTEGER NOT NULL DEFAULT 60 CHECK (round_duration_seconds BETWEEN 0 AND 180)")
            cursor.execute("ALTER TABLE gameRooms ADD COLUMN IF NOT EXISTS respawn_delay_seconds INTEGER NOT NULL DEFAULT 3 CHECK (respawn_delay_seconds BETWEEN 0 AND 5)")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS games (
                    id SERIAL PRIMARY KEY,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        conn.commit()
