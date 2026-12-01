import asyncio
import math
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import select_autoescape
from psycopg.types.json import Jsonb

import database
from auth import verify_jwt
from dotenv import load_dotenv
from map_generator import generate_map, validate_map_inputs
from xsrf import validate_xsrf_secret, verify_xsrf_token

load_dotenv()

ALLOWED_ORIGINS = {
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:8080, http://127.0.0.1:8080").split(",")
    if origin.strip()
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_xsrf_secret()
    wait_for_public_key()
    database.initialize_database()
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT roomName FROM gameRooms")
            for (room_name,) in cursor.fetchall():
                touch_room(room_name)
    cleanup_task = asyncio.create_task(cleanup_idle_rooms())
    try:
        yield
    finally:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass


app = FastAPI(lifespan=lifespan)
app.mount("/css", StaticFiles(directory="css"), name="css")
app.mount("/js", StaticFiles(directory="js"), name="js")
app.mount("/images", StaticFiles(directory="images"), name="images")
templates = Jinja2Templates(directory="pages")
templates.env.autoescape = select_autoescape(enabled_extensions=("html", "htm", "xml"), default_for_string=True)

# Match state is process-local. The database remains the source of truth for
# room membership and whether the host has started the room.
matches = {}
matches_lock = asyncio.Lock()
RECONNECT_GRACE_SECONDS = 30
GAME_TICK_SECONDS = 0.05
PLAYER_SPEED = 170.0
PLAYER_RADIUS = 9.0
PLAYER_MAX_HEALTH = 3
SHOT_RANGE = 32 * 12
SHOT_STEP = 4
SHOT_SPEED = 900.0
SHOT_RADIUS = 3.0
SHOT_COOLDOWN_SECONDS = 0.30
FLASHLIGHT_DRAIN_PER_SECOND = 24.0
FLASHLIGHT_RECHARGE_PER_SECOND = 10.0
FLASHLIGHT_RANGE_TILES = 9
FLASHLIGHT_CONE_DEGREES = 30
ROOM_IDLE_SECONDS = 60
ROOM_CLEANUP_INTERVAL_SECONDS = 15
room_last_activity = {}


def touch_room(room_name):
    room_last_activity[room_name] = time.monotonic()


def make_player_state(name, spawn, tile_size):
    spawn_x = (spawn["x"] + 0.5) * tile_size
    spawn_y = (spawn["y"] + 0.5) * tile_size
    return {
        "name": name,
        "x": spawn_x,
        "y": spawn_y,
        "initial_x": spawn_x,
        "initial_y": spawn_y,
        "health": PLAYER_MAX_HEALTH,
        "kills": 0,
        "alive": True,
        "left": False,
        "respawn_at": None,
        "socket": None,
        "last_socket": None,
        "disconnect_task": None,
        "keys": set(),
        "aim": 0.0,
        "flashlight_on": False,
        "battery": 100.0,
        "next_shot_at": 0.0,
    }


def make_started_match(room_name, players, layout, round_duration_seconds=60, respawn_delay_seconds=3):
    now = time.monotonic()
    spawn_by_player = {spawn["player"]: spawn for spawn in layout.get("player_spawns", [])}
    roster = {
        name: make_player_state(name, spawn_by_player.get(name, layout["spawn_points"][index]), layout["tile_size"])
        for index, name in enumerate(players)
    }
    return {
        "room_name": room_name,
        "status": "playing",
        "host": players[0],
        "expected_players": list(players),
        "players": roster,
        "spectators": {},
        "winner": None,
        "winners": [],
        "map": layout,
        "round_duration_seconds": round_duration_seconds,
        "respawn_delay_seconds": respawn_delay_seconds,
        "started_at": now,
        "ends_at": now + round_duration_seconds if round_duration_seconds else None,
        "tick_task": None,
        "state_sequence": 0,
        "next_bullet_id": 1,
        "bullets": [],
        "bullet_trails": [],
    }


def ensure_absent_player_timers(match):
    for name, player in match["players"].items():
        if player["alive"] and player["socket"] is None and player.get("disconnect_task") is None:
            player["last_socket"] = object()
            player["disconnect_task"] = asyncio.create_task(
                expire_disconnected_player(match, name, player["last_socket"])
            )


async def delete_room_when_no_active_players(match):
    if any(player.get("socket") is not None or player.get("disconnect_task") is not None
           for player in match["players"].values()):
        return False
    for socket in match.get("spectators", {}).values():
        try:
            await socket.close(code=4002, reason="No active players remain")
        except Exception:
            pass
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM gameRooms WHERE roomName = %s", (match["room_name"],))
    tick_task = match.get("tick_task")
    if tick_task and tick_task is not asyncio.current_task():
        tick_task.cancel()
    matches.pop(match["room_name"], None)
    room_last_activity.pop(match["room_name"], None)
    return True


async def cleanup_idle_rooms():
    while True:
        await asyncio.sleep(ROOM_CLEANUP_INTERVAL_SECONDS)
        now = time.monotonic()
        try:
            with database.get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT roomName, playerNames FROM gameRooms")
                    rooms = cursor.fetchall()
        except Exception:
            continue

        stale_rooms = []
        async with matches_lock:
            for room_name, players in rooms:
                match = matches.get(room_name)
                has_active_player = bool(match and any(
                    player.get("socket") is not None or player.get("disconnect_task") is not None
                    for player in match["players"].values()
                ))
                last_activity = room_last_activity.get(room_name)
                is_idle = not players or (
                    not has_active_player
                    and (last_activity is None or now - last_activity >= ROOM_IDLE_SECONDS)
                )
                if is_idle:
                    stale_rooms.append(room_name)

            if stale_rooms:
                try:
                    with database.get_connection() as conn:
                        with conn.cursor() as cursor:
                            for room_name in stale_rooms:
                                cursor.execute("DELETE FROM gameRooms WHERE roomName = %s", (room_name,))
                except Exception:
                    continue
                for room_name in stale_rooms:
                    match = matches.pop(room_name, None)
                    if match:
                        tick_task = match.get("tick_task")
                        if tick_task:
                            tick_task.cancel()
                        for player in match["players"].values():
                            task = player.get("disconnect_task")
                            if task:
                                task.cancel()
                        for socket in match.get("spectators", {}).values():
                            try:
                                await socket.close(code=4002, reason="Room expired")
                            except Exception:
                                pass
                    room_last_activity.pop(room_name, None)


def current_payload(request: Request):
    token = request.cookies.get("auth_token")
    return verify_jwt(token) if token else None


def current_username(request: Request):
    payload = current_payload(request)
    return payload.get("sub") if payload else None


def require_username(request: Request):
    username = current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="Authentication required")
    return username


def fetch_room(room_name: str):
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT roomName, playerNames, gameStarted, max_player_count, map_seed, map_layout FROM gameRooms WHERE roomName = %s",
                (room_name,),
            )
            return cursor.fetchone()


def fetch_room_settings(room_name: str):
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT round_duration_seconds, respawn_delay_seconds FROM gameRooms WHERE roomName = %s",
                (room_name,),
            )
            return cursor.fetchone()


def parse_map_settings(seed_value, max_player_value):
    try:
        seed_text = str(seed_value)
        max_player_text = str(max_player_value)
        if not seed_text.isascii() or not seed_text.isdecimal():
            raise ValueError("Seed must contain digits only.")
        if not max_player_text.isascii() or not max_player_text.isdecimal():
            raise ValueError("Maximum players must be a number from 2 to 10.")
        seed = int(seed_text)
        max_player_count = int(max_player_text)
        if not 2 <= max_player_count <= 10:
            raise ValueError("Maximum players must be an integer from 2 to 10.")
        validate_map_inputs(seed, max_player_count)
        return seed, max_player_count
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def parse_integer_range(value, label, minimum, maximum):
    text = str(value)
    if not text.isascii() or not text.isdecimal():
        raise HTTPException(status_code=422, detail=f"{label} must be an integer from {minimum} to {maximum}.")
    number = int(text)
    if not minimum <= number <= maximum:
        raise HTTPException(status_code=422, detail=f"{label} must be an integer from {minimum} to {maximum}.")
    return number


@app.get("/api/map/preview")
async def map_preview(request: Request, seed: str, maxPlayerCount: str):
    # Public lobby cards show previews before a visitor joins the room.
    try:
        if not seed.isascii() or not seed.isdecimal() or not maxPlayerCount.isascii() or not maxPlayerCount.isdecimal():
            raise ValueError("Seed and maximum player count must be numeric.")
        seed_value = int(seed)
        max_player_count = int(maxPlayerCount)
        validate_map_inputs(seed_value, max_player_count)
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        return generate_map(seed_value, max_player_count)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail="Could not generate a valid map. Try a different seed.") from error


@app.get("/")
async def home(request: Request):
    return templates.TemplateResponse(request=request, name="homepage.html", context={"username": current_username(request)})


@app.get("/login")
async def login(request: Request):
    return templates.TemplateResponse(request=request, name="login.html", context={"username": current_username(request)})


@app.get("/register")
async def register(request: Request):
    return templates.TemplateResponse(request=request, name="register.html", context={"username": current_username(request)})


@app.get("/lobby")
async def lobby(request: Request):
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT roomName, playerNames, gameStarted, max_player_count, map_seed FROM gameRooms ORDER BY CARDINALITY(playerNames) DESC")
            rooms = cursor.fetchall()
    rooms = [
        (*room, matches.get(room[0], {}).get("status"))
        for room in rooms
    ]
    return templates.TemplateResponse(request=request, name="lobby.html", context={"username": current_username(request), "rooms": rooms})


@app.get("/api/lobby/rooms")
async def lobby_rooms():
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT roomName, playerNames, gameStarted, max_player_count, map_seed FROM gameRooms ORDER BY CARDINALITY(playerNames) DESC")
            rows = cursor.fetchall()
    return {
        "rooms": [
            {
                "roomName": room[0],
                "players": room[1],
                "gameStarted": room[2],
                "maxPlayerCount": room[3],
                "mapSeed": room[4],
                "matchStatus": matches.get(room[0], {}).get("status"),
            }
            for room in rows
        ]
    }


@app.get("/create-room")
async def create_room_page(request: Request):
    if not current_username(request):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(request=request, name="createRoom.html", context={"username": current_username(request)})


@app.post("/your-room")
async def create_room(request: Request, _: None = Depends(verify_xsrf_token)):
    username = current_username(request)
    if not username:
        return JSONResponse(status_code=401, content={"error": "Please log in before creating a room."})
    form_data = await request.form()
    room_name = (form_data.get("roomName") or "").strip()
    if not 1 <= len(room_name) <= 20:
        return JSONResponse(status_code=400, content={"error": "Room name must be between 1 and 20 characters."})
    try:
        map_seed, max_player_count = parse_map_settings(form_data.get("mapSeed"), form_data.get("maxPlayerCount"))
        round_duration = parse_integer_range(form_data.get("roundDurationSeconds", "60"), "Round duration", 0, 180)
        respawn_delay = parse_integer_range(form_data.get("respawnDelaySeconds", "3"), "Respawn delay", 0, 5)
        generate_map(map_seed, max_player_count)
    except HTTPException as error:
        return JSONResponse(status_code=error.status_code, content={"error": error.detail})
    except RuntimeError as error:
        return JSONResponse(status_code=503, content={"error": "Could not generate a valid map. Try another seed."})
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 FROM gameRooms WHERE roomName = %s", (room_name,))
            if cursor.fetchone():
                return JSONResponse(status_code=400, content={"error": "Room exists already!"})
            cursor.execute(
                "INSERT INTO gameRooms (roomName, playerNames, max_player_count, map_seed, round_duration_seconds, respawn_delay_seconds) VALUES (%s, %s, %s, %s, %s, %s)",
                (room_name, [username], max_player_count, map_seed, round_duration, respawn_delay),
            )
    touch_room(room_name)
    return RedirectResponse(url=f"/your-room?roomName={quote(room_name)}", status_code=303)


@app.post("/join-room")
async def join_room(request: Request, _: None = Depends(verify_xsrf_token)):
    username = current_username(request)
    if not username:
        return RedirectResponse(url="/login", status_code=303)
    form_data = await request.form()
    room_name = form_data.get("roomName")
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT roomName, playerNames, gameStarted, max_player_count FROM gameRooms WHERE roomName = %s FOR UPDATE", (room_name,))
            room = cursor.fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            canonical_name, players, game_started, max_player_count = room
            if game_started:
                raise HTTPException(status_code=409, detail="This match has already started")
            if username not in players:
                if len(players) >= max_player_count:
                    raise HTTPException(status_code=409, detail="This room is full")
                players.append(username)
                cursor.execute("UPDATE gameRooms SET playerNames = %s WHERE roomName = %s", (players, canonical_name))
    touch_room(canonical_name)
    return RedirectResponse(url=f"/your-room?roomName={quote(canonical_name)}", status_code=303)


@app.get("/your-room")
async def your_room(request: Request, roomName: str):
    username = current_username(request)
    if not username:
        return RedirectResponse(url="/login", status_code=303)
    room = fetch_room(roomName)
    if not room or username not in room[1]:
        return RedirectResponse(url="/lobby", status_code=303)
    touch_room(room[0])
    canonical_name, player_names, game_started, max_player_count, map_seed, _ = room
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT round_duration_seconds, respawn_delay_seconds FROM gameRooms WHERE roomName = %s", (canonical_name,))
            round_duration, respawn_delay = cursor.fetchone()
    if game_started:
        if matches.get(canonical_name, {}).get("status") == "finished":
            return RedirectResponse(url="/lobby", status_code=303)
        return RedirectResponse(url=f"/game?roomName={quote(canonical_name)}", status_code=303)
    players = [{"username": player} for player in player_names]
    return templates.TemplateResponse(request=request, name="yourRoom.html", context={
        "username": username,
        "roomName": canonical_name,
        "players": players,
        "is_host": bool(player_names) and username == player_names[0],
        "max_player_count": max_player_count,
        "map_seed": map_seed,
        "round_duration_seconds": round_duration,
        "respawn_delay_seconds": respawn_delay,
    })


@app.get("/api/room/status")
async def room_status(request: Request, roomName: str):
    username = require_username(request)
    touch_room(roomName)
    room = fetch_room(roomName)
    if not room or username not in room[1]:
        raise HTTPException(status_code=404, detail="Room not found")
    round_duration, respawn_delay = fetch_room_settings(room[0])
    return {
        "roomName": room[0],
        "players": room[1],
        "gameStarted": room[2],
        "maxPlayerCount": room[3],
        "mapSeed": room[4],
        "mapLayout": room[5] or generate_map(room[4], room[3]),
        "roundDurationSeconds": round_duration,
        "respawnDelaySeconds": respawn_delay,
        "host": room[1][0] if room[1] else None,
        "currentUserIsHost": bool(room[1]) and username == room[1][0],
    }


@app.post("/api/room/start")
async def start_room(request: Request, _: None = Depends(verify_xsrf_token)):
    username = require_username(request)
    body = await request.json()
    room_name = body.get("roomName")
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT roomName, playerNames, gameStarted, max_player_count, map_seed, round_duration_seconds, respawn_delay_seconds FROM gameRooms WHERE roomName = %s FOR UPDATE", (room_name,))
            room = cursor.fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            canonical_name, players, game_started, max_player_count, map_seed, round_duration, respawn_delay = room
            if username not in players or not players or username != players[0]:
                raise HTTPException(status_code=403, detail="Only the room host can start the match")
            if game_started:
                raise HTTPException(status_code=409, detail="The match has already started")
            if not 2 <= len(players) <= max_player_count:
                raise HTTPException(status_code=409, detail=f"A match needs 2 to {max_player_count} players")
            try:
                layout = dict(generate_map(map_seed, max_player_count))
            except RuntimeError as error:
                raise HTTPException(status_code=503, detail="Could not generate a valid map. Try another seed.") from error
            layout["player_spawns"] = [
                {"player": player_name, **layout["spawn_points"][index]}
                for index, player_name in enumerate(players)
            ]
            cursor.execute(
                "UPDATE gameRooms SET gameStarted = TRUE, map_layout = %s WHERE roomName = %s",
                (Jsonb(layout), canonical_name),
            )
    touch_room(canonical_name)
    async with matches_lock:
        match = matches.get(canonical_name)
        if match is None:
            match = make_started_match(canonical_name, players, layout, round_duration, respawn_delay)
            matches[canonical_name] = match
        else:
            now = time.monotonic()
            match["room_name"] = canonical_name
            match["status"] = "playing"
            match["expected_players"] = list(players)
            match["round_duration_seconds"] = round_duration
            match["respawn_delay_seconds"] = respawn_delay
            match["started_at"] = now
            match["ends_at"] = now + round_duration if round_duration else None
            match["map"] = layout
            match["winners"] = []
            for index, player_name in enumerate(players):
                spawn = layout["player_spawns"][index]
                match["players"].setdefault(player_name, make_player_state(player_name, spawn, layout["tile_size"]))
        ensure_absent_player_timers(match)
        old_tick_task = match.get("tick_task")
        if old_tick_task and not old_tick_task.done():
            old_tick_task.cancel()
        match["tick_task"] = asyncio.create_task(match_tick_loop(match))
    return {"started": True, "roomName": canonical_name}


@app.post("/api/room/map-seed")
async def update_room_seed(request: Request, _: None = Depends(verify_xsrf_token)):
    username = require_username(request)
    body = await request.json()
    room_name = body.get("roomName")
    seed, max_player_count = parse_map_settings(body.get("mapSeed"), body.get("maxPlayerCount"))
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT roomName, playerNames, gameStarted, max_player_count FROM gameRooms WHERE roomName = %s FOR UPDATE", (room_name,))
            room = cursor.fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            canonical_name, players, game_started, stored_max_players = room
            if not players or username != players[0]:
                raise HTTPException(status_code=403, detail="Only the host can change the map seed")
            if game_started:
                raise HTTPException(status_code=409, detail="The map is frozen after the match starts")
            if max_player_count != stored_max_players:
                raise HTTPException(status_code=409, detail="Maximum players are fixed when the room is created")
            try:
                layout = generate_map(seed, max_player_count)
            except RuntimeError as error:
                raise HTTPException(status_code=503, detail="Could not generate a valid map. Try another seed.") from error
            cursor.execute("UPDATE gameRooms SET map_seed = %s WHERE roomName = %s", (seed, canonical_name))
    return {"mapSeed": seed, "mapLayout": layout}


@app.post("/api/room/settings")
async def update_room_settings(request: Request, _: None = Depends(verify_xsrf_token)):
    username = require_username(request)
    body = await request.json()
    round_duration = parse_integer_range(body.get("roundDurationSeconds"), "Round duration", 0, 180)
    respawn_delay = parse_integer_range(body.get("respawnDelaySeconds"), "Respawn delay", 0, 5)
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT roomName, playerNames, gameStarted FROM gameRooms WHERE roomName = %s FOR UPDATE",
                (body.get("roomName"),),
            )
            room = cursor.fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            canonical_name, players, game_started = room
            if not players or username != players[0]:
                raise HTTPException(status_code=403, detail="Only the host can change match settings")
            if game_started:
                raise HTTPException(status_code=409, detail="Match settings are frozen after the match starts")
            cursor.execute(
                "UPDATE gameRooms SET round_duration_seconds = %s, respawn_delay_seconds = %s WHERE roomName = %s",
                (round_duration, respawn_delay, canonical_name),
            )
    touch_room(canonical_name)
    return {"roundDurationSeconds": round_duration, "respawnDelaySeconds": respawn_delay}


@app.post("/api/room/leave")
async def leave_room(request: Request, _: None = Depends(verify_xsrf_token)):
    username = require_username(request)
    body = await request.json()
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT roomName, playerNames, gameStarted FROM gameRooms WHERE roomName = %s FOR UPDATE", (body.get("roomName"),))
            room = cursor.fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            canonical_name, players, game_started = room
            if game_started:
                raise HTTPException(status_code=409, detail="Leave from the match screen after it starts")
            if username not in players:
                raise HTTPException(status_code=403, detail="You are not a member of this room")
            remaining = [player for player in players if player != username]
            if remaining:
                cursor.execute("UPDATE gameRooms SET playerNames = %s WHERE roomName = %s", (remaining, canonical_name))
                touch_room(canonical_name)
            else:
                cursor.execute("DELETE FROM gameRooms WHERE roomName = %s", (canonical_name,))
                room_last_activity.pop(canonical_name, None)
    if not remaining:
        async with matches_lock:
            stale_match = matches.pop(canonical_name, None)
            if stale_match:
                tick_task = stale_match.get("tick_task")
                if tick_task:
                    tick_task.cancel()
                for player in stale_match["players"].values():
                    task = player.get("disconnect_task")
                    if task:
                        task.cancel()
                for socket in stale_match.get("spectators", {}).values():
                    try:
                        await socket.close(code=4002, reason="Room was removed")
                    except Exception:
                        pass
    return {"left": True}


@app.get("/game")
async def game_page(request: Request, roomName: str):
    username = current_username(request)
    if not username:
        return RedirectResponse(url="/login", status_code=303)
    room = fetch_room(roomName)
    if not room:
        return RedirectResponse(url="/lobby", status_code=303)
    if not room[2]:
        if username not in room[1]:
            return RedirectResponse(url="/lobby", status_code=303)
        return RedirectResponse(url=f"/your-room?roomName={quote(room[0])}", status_code=303)
    return templates.TemplateResponse(request=request, name="game.html", context={
        "username": username,
        "room_name": room[0],
        "is_spectator": username not in room[1],
    })


def flashlight_lit_players(match):
    players = list(match["players"].values())
    lit_by = {player["name"]: [] for player in players}
    tile_size = match["map"]["tile_size"]
    max_distance = 9 * tile_size
    half_angle = math.radians(15)
    for viewer in players:
        if not viewer["alive"] or viewer["left"] or not viewer["flashlight_on"] or viewer["battery"] <= 0:
            continue
        for target in players:
            if target is viewer or not target["alive"] or target["left"]:
                continue
            dx = target["x"] - viewer["x"]
            dy = target["y"] - viewer["y"]
            distance = math.hypot(dx, dy)
            angle_delta = math.atan2(math.sin(math.atan2(dy, dx) - viewer["aim"]), math.cos(math.atan2(dy, dx) - viewer["aim"]))
            if distance > max_distance or abs(angle_delta) > half_angle:
                continue
            steps = max(1, math.ceil(distance / 8))
            if all(
                tile_at_world(match, viewer["x"] + dx * step / steps, viewer["y"] + dy * step / steps) == "."
                for step in range(1, steps)
            ):
                lit_by[target["name"]].append(viewer["name"])
    return lit_by


def public_light_cones(match):
    max_distance = 9 * match["map"]["tile_size"]
    return [
        {
            "owner": player["name"],
            "x": round(player["x"], 1),
            "y": round(player["y"], 1),
            "angle": player["aim"],
            "range": max_distance,
            "halfAngle": math.radians(15),
        }
        for player in match["players"].values()
        if player["alive"] and not player["left"] and player["flashlight_on"] and player["battery"] > 0
    ]


def public_players(match, include_aim=False):
    now = time.monotonic()
    lit_by = flashlight_lit_players(match)
    public = []
    for player in match["players"].values():
        item = {
            "name": player["name"],
            "x": round(player["x"], 1),
            "y": round(player["y"], 1),
            "health": player["health"],
            "kills": player["kills"],
            "alive": player["alive"],
            "left": player["left"],
            "respawnIn": max(0, round(player["respawn_at"] - now, 1)) if player["respawn_at"] else None,
            "flashlightOn": player["flashlight_on"],
            "battery": round(player["battery"], 1),
            "illuminatedBy": lit_by[player["name"]],
        }
        if include_aim:
            item["aim"] = player["aim"]
        public.append(item)
    return public


def match_state(match, include_map=False, include_aim=False, viewer_name=None):
    now = time.monotonic()
    remaining = max(0, int(match["ends_at"] - time.monotonic() + 0.999)) if match.get("ends_at") else None
    winners = match.get("winners", [])
    state = {
        "type": "state",
        "sequence": match.get("state_sequence", 0),
        "players": public_players(match, include_aim=include_aim),
        "bullets": [
            {"id": bullet["id"], "shooter": bullet["shooter"], "x": round(bullet["x"], 1), "y": round(bullet["y"], 1)}
            for bullet in match.get("bullets", [])
        ],
        "shotTrails": [
            {
                "x1": round(trail["x1"], 1), "y1": round(trail["y1"], 1),
                "x2": round(trail["x2"], 1), "y2": round(trail["y2"], 1),
                "shooter": trail["shooter"],
                "remainingMs": max(0, round((trail["expires_at"] - now) * 1000)),
            }
            for trail in match.get("bullet_trails", []) if trail["expires_at"] > now
        ],
        "status": match["status"],
        "remainingSeconds": remaining,
        "winner": winners[0] if len(winners) == 1 else None,
        "winners": winners,
    }
    if include_map:
        state["map"] = match["map"]
    if include_aim:
        cones = public_light_cones(match)
        state["lightCones"] = cones
    if viewer_name in match["players"]:
        viewer = next(player for player in state["players"] if player["name"] == viewer_name)
        state["flashlightVisiblePlayers"] = viewer["illuminatedBy"]
        if include_aim:
            state["illuminatingCones"] = [
                cone for cone in cones
                if cone["owner"] in viewer["illuminatedBy"]
            ]
    return state


async def broadcast(match, message):
    recipients = [
        (username, player.get("socket"), player)
        for username, player in list(match["players"].items())
    ] + [
        (username, socket, None)
        for username, socket in list(match.get("spectators", {}).items())
    ]
    for username, socket, player in recipients:
        if socket:
            try:
                outgoing = message
                if player is not None and message.get("type") == "state":
                    outgoing = dict(message)
                    own_state = next(entry for entry in message["players"] if entry["name"] == username)
                    outgoing["flashlightVisiblePlayers"] = own_state["illuminatedBy"]
                    cones = public_light_cones(match)
                    outgoing["lightCones"] = cones
                    outgoing["illuminatingCones"] = [
                        cone for cone in cones
                        if cone["owner"] in own_state["illuminatedBy"]
                    ]
                    outgoing["players"] = [
                        {**entry, "aim": match["players"][entry["name"]]["aim"]}
                        for entry in message["players"]
                    ]
                await socket.send_json(outgoing)
            except Exception:
                if player is None:
                    match.get("spectators", {}).pop(username, None)
                    continue
                player["socket"] = None
                player["last_socket"] = socket
                touch_room(match["room_name"])
                task = player.get("disconnect_task")
                if task:
                    task.cancel()
                player["disconnect_task"] = asyncio.create_task(
                    expire_disconnected_player(match, username, socket)
                )


async def update_match(match):
    if match["status"] == "playing" and match.get("ends_at") is not None and time.monotonic() >= match["ends_at"]:
        finish_match(match)
    match["state_sequence"] = match.get("state_sequence", 0) + 1
    await broadcast(match, match_state(match))


def finish_match(match):
    if match["status"] == "finished":
        return
    match["status"] = "finished"
    eligible = [player for player in match["players"].values() if not player["left"]]
    if not eligible:
        match["winners"] = []
        return
    high_score = max(player["kills"] for player in eligible)
    match["winners"] = [player["name"] for player in eligible if player["kills"] == high_score]


def tile_at_world(match, x, y):
    tile_size = match["map"]["tile_size"]
    tile_x = int(x // tile_size)
    tile_y = int(y // tile_size)
    if tile_x < 0 or tile_y < 0 or tile_x >= match["map"]["width"] or tile_y >= match["map"]["height"]:
        return "#"
    return match["map"]["tiles"][tile_y][tile_x]


def can_occupy(match, x, y):
    radius = PLAYER_RADIUS
    return all(
        tile_at_world(match, test_x, test_y) == "."
        for test_x, test_y in ((x - radius, y - radius), (x + radius, y - radius), (x - radius, y + radius), (x + radius, y + radius))
    )


def move_player(match, player, delta):
    keys = player["keys"]
    dx = float("d" in keys) - float("a" in keys)
    dy = float("s" in keys) - float("w" in keys)
    length = (dx * dx + dy * dy) ** 0.5
    if not length:
        return
    distance = PLAYER_SPEED * delta / length
    next_x = player["x"] + dx * distance
    next_y = player["y"] + dy * distance
    if can_occupy(match, next_x, player["y"]):
        player["x"] = next_x
    if can_occupy(match, player["x"], next_y):
        player["y"] = next_y


def path_distances(match, start):
    tile_x = int(start[0] // match["map"]["tile_size"])
    tile_y = int(start[1] // match["map"]["tile_size"])
    tiles = match["map"]["tiles"]
    if tile_at_world(match, *start) != ".":
        return {}
    distances = {(tile_x, tile_y): 0}
    queue = deque([(tile_x, tile_y)])
    while queue:
        x, y = queue.popleft()
        for next_tile in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            nx, ny = next_tile
            if next_tile in distances or nx < 0 or ny < 0 or ny >= len(tiles) or nx >= len(tiles[ny]) or tiles[ny][nx] != ".":
                continue
            distances[next_tile] = distances[(x, y)] + 1
            queue.append(next_tile)
    return distances


def choose_respawn(match, player):
    living = [other for other in match["players"].values() if other["alive"] and other is not player]
    if not living:
        return player["initial_x"], player["initial_y"]
    distance_maps = [path_distances(match, (other["x"], other["y"])) for other in living]
    candidates = []
    for spawn in match["map"].get("spawn_points", []):
        tile = (spawn["x"], spawn["y"])
        if tile_at_world(match, (spawn["x"] + 0.5) * match["map"]["tile_size"], (spawn["y"] + 0.5) * match["map"]["tile_size"]) != ".":
            continue
        nearest = min((distances.get(tile, 0) for distances in distance_maps), default=0)
        candidates.append((nearest, tile[1], tile[0]))
    if not candidates:
        return player["initial_x"], player["initial_y"]
    best_distance = max(candidate[0] for candidate in candidates)
    best = sorted(candidate for candidate in candidates if candidate[0] == best_distance)
    offset = (match["map"].get("seed", 0) + player["kills"] + len(player["name"])) % len(best)
    _, y, x = best[offset]
    size = match["map"]["tile_size"]
    return (x + 0.5) * size, (y + 0.5) * size


async def mark_player_dead(match, username, permanent=False):
    player = match["players"].get(username)
    if not player:
        return
    disconnect_task = player.get("disconnect_task")
    if disconnect_task and disconnect_task is not asyncio.current_task():
        disconnect_task.cancel()
    player["disconnect_task"] = None
    player["socket"] = None
    if not player["alive"] and not permanent:
        return
    player["alive"] = False
    player["health"] = 0
    player["keys"] = set()
    player["flashlight_on"] = False
    if permanent:
        player["left"] = True
        player["respawn_at"] = None
    elif not player["left"]:
        player["respawn_at"] = time.monotonic() + match["respawn_delay_seconds"]
    await update_match(match)


def respawn_player(match, player):
    player["x"], player["y"] = choose_respawn(match, player)
    player["health"] = PLAYER_MAX_HEALTH
    player["alive"] = True
    player["respawn_at"] = None
    player["keys"] = set()
    player["flashlight_on"] = False


async def shoot(match, shooter, angle):
    now = time.monotonic()
    if not shooter["alive"] or shooter["left"] or now < shooter["next_shot_at"]:
        return
    shooter["next_shot_at"] = now + SHOT_COOLDOWN_SECONDS
    try:
        angle = float(angle)
    except (TypeError, ValueError):
        return
    if not math.isfinite(angle):
        return
    shooter["aim"] = angle
    bullet_id = match.get("next_bullet_id", 1)
    match["next_bullet_id"] = bullet_id + 1
    match.setdefault("bullets", []).append({
        "id": bullet_id,
        "owner": shooter["name"],
        "shooter": shooter["name"],
        "x": shooter["x"],
        "y": shooter["y"],
        "angle": angle,
        "distance": 0.0,
    })
    await update_match(match)


def advance_bullets(match, delta, now):
    survivors = []
    new_trails = []
    max_travel = SHOT_SPEED * delta
    for bullet in match.get("bullets", []):
        start_x, start_y = bullet["x"], bullet["y"]
        remaining_range = SHOT_RANGE - bullet["distance"]
        travel = min(max_travel, remaining_range)
        steps = max(1, math.ceil(travel / SHOT_STEP))
        step_distance = travel / steps
        removed = False

        for _ in range(steps):
            next_x = bullet["x"] + math.cos(bullet["angle"]) * step_distance
            next_y = bullet["y"] + math.sin(bullet["angle"]) * step_distance
            if tile_at_world(match, next_x, next_y) != ".":
                removed = True
                break

            bullet["x"], bullet["y"] = next_x, next_y
            bullet["distance"] += step_distance
            target = next((
                player for player in match["players"].values()
                if player["name"] != bullet["owner"] and player["alive"] and not player["left"]
                and (player["x"] - next_x) ** 2 + (player["y"] - next_y) ** 2 <= (PLAYER_RADIUS + SHOT_RADIUS) ** 2
            ), None)
            if target:
                target["health"] -= 1
                if target["health"] <= 0:
                    target["health"] = 0
                    target["alive"] = False
                    target["respawn_at"] = now + match["respawn_delay_seconds"]
                    target["keys"] = set()
                    target["flashlight_on"] = False
                    shooter = match["players"].get(bullet["owner"])
                    if shooter and not shooter["left"]:
                        shooter["kills"] += 1
                removed = True
                break

        if bullet["x"] != start_x or bullet["y"] != start_y:
            new_trails.append({
                "x1": start_x, "y1": start_y,
                "x2": bullet["x"], "y2": bullet["y"],
                "shooter": bullet["shooter"],
                "expires_at": now + 0.14,
            })
        if not removed and bullet["distance"] < SHOT_RANGE:
            survivors.append(bullet)

    match["bullets"] = survivors
    match["bullet_trails"] = [
        trail for trail in match.get("bullet_trails", []) if trail["expires_at"] > now
    ] + new_trails


async def match_tick_loop(match):
    previous = time.monotonic()
    try:
        while match["status"] == "playing":
            await asyncio.sleep(GAME_TICK_SECONDS)
            async with matches_lock:
                if match["status"] != "playing":
                    return
                now = time.monotonic()
                delta = min(now - previous, GAME_TICK_SECONDS * 2)
                previous = now
                if match.get("ends_at") is not None and now >= match["ends_at"]:
                    finish_match(match)
                    await update_match(match)
                    return
                for player in match["players"].values():
                    if player["alive"] and not player["left"]:
                        move_player(match, player, delta)
                        if player["flashlight_on"]:
                            player["battery"] = max(0.0, player["battery"] - FLASHLIGHT_DRAIN_PER_SECOND * delta)
                            if player["battery"] <= 0:
                                player["flashlight_on"] = False
                        else:
                            player["battery"] = min(100.0, player["battery"] + FLASHLIGHT_RECHARGE_PER_SECOND * delta)
                    elif not player["left"] and player["respawn_at"] is not None and now >= player["respawn_at"]:
                        respawn_player(match, player)
                advance_bullets(match, delta, now)
                await update_match(match)
    except asyncio.CancelledError:
        return


async def expire_disconnected_player(match, username, disconnected_socket):
    try:
        await asyncio.sleep(RECONNECT_GRACE_SECONDS)
        async with matches_lock:
            player = match["players"].get(username)
            if player and player["socket"] is None and player["last_socket"] is disconnected_socket:
                player["disconnect_task"] = None
                await mark_player_dead(match, username)
                touch_room(match["room_name"])
                await delete_room_when_no_active_players(match)
    except asyncio.CancelledError:
        return


@app.websocket("/ws/game")
async def game_socket(websocket: WebSocket):
    origin = websocket.headers.get("origin")
    print("DEBUG origin:", origin)
    print("DEBUG allowed origins:", ALLOWED_ORIGINS)
    if origin not in ALLOWED_ORIGINS:
        print("REJECTED: origin mismatch")
        await websocket.close(code=4403, reason="Origin not allowed")
        return

    room_name = websocket.query_params.get("roomName")
    payload = verify_jwt(websocket.cookies.get("auth_token", ""))
    
    print("DEBUG room:", room_name)
    print("DEBUG token received:", bool(token))
    print("DEBUG payload:", payload)
    if not payload:
        print("REJECTED: JWT verification failed")
        await websocket.close(code=4401, reason="Authentication required")
        return
    username = payload["sub"]
    room = fetch_room(room_name) if room_name else None
    if not room or (username not in room[1] and not room[2]):
        await websocket.close(code=4403, reason="This match is not available to spectate")
        return
    if not room[2]:
        await websocket.close(code=4409, reason="The host has not started this room")
        return

    canonical_name, expected_players, _, max_player_count, map_seed, map_layout = room
    round_duration, respawn_delay = fetch_room_settings(canonical_name)
    is_spectator = username not in expected_players
    touch_room(canonical_name)
    await websocket.accept()
    async with matches_lock:
        match = matches.get(canonical_name)
        if match is None:
            match = make_started_match(
                canonical_name,
                expected_players,
                map_layout or generate_map(map_seed, max_player_count),
                round_duration,
                respawn_delay,
            )
            matches[canonical_name] = match
        match.setdefault("spectators", {})
        if match["status"] == "waiting":
            # A started room must never be presented as a lobby.
            match["status"] = "playing"
            match["room_name"] = canonical_name
            for index, player_name in enumerate(expected_players):
                spawn = (map_layout or {}).get("player_spawns", [])
                spawn = spawn[index] if index < len(spawn) else (map_layout or generate_map(map_seed, max_player_count))["spawn_points"][index]
                match["players"].setdefault(player_name, make_player_state(player_name, spawn, (map_layout or {}).get("tile_size", 32)))
        ensure_absent_player_timers(match)
        if match["status"] == "playing" and (match.get("tick_task") is None or match["tick_task"].done()):
            match["tick_task"] = asyncio.create_task(match_tick_loop(match))
        if is_spectator:
            previous_socket = match["spectators"].get(username)
            if previous_socket is not None:
                try:
                    await previous_socket.close(code=4001, reason="Reconnected in another tab")
                except Exception:
                    pass
            match["spectators"][username] = websocket
            initial_state = match_state(match, include_map=True)
            initial_state["spectator"] = True
            await websocket.send_json(initial_state)
        existing_player = match["players"].get(username)
        if is_spectator:
            pass
        elif existing_player and existing_player.get("left"):
            await websocket.close(code=4403, reason="You left this match")
            return
        elif not existing_player and match["status"] != "waiting":
            await websocket.close(code=4409, reason="Match is already in progress")
            return
        elif existing_player:
            previous_socket = existing_player.get("socket")
            if previous_socket is not None:
                try:
                    await previous_socket.close(code=4001, reason="Reconnected in another tab")
                except Exception:
                    pass
            task = existing_player.get("disconnect_task")
            if task:
                task.cancel()
            existing_player["disconnect_task"] = None
            existing_player["socket"] = websocket
            existing_player["last_socket"] = None
            await websocket.send_json(match_state(match, include_map=True, include_aim=True, viewer_name=username))

    try:
        while True:
            message = await websocket.receive_json()
            async with matches_lock:
                player = match["players"].get(username)
                if is_spectator and match["spectators"].get(username) is websocket:
                    if message.get("type") == "leave":
                        match["spectators"].pop(username, None)
                        await websocket.send_json({"type": "return"})
                        await websocket.close()
                        return
                    continue
                if not player or player["socket"] is not websocket:
                    await websocket.close(code=4001, reason="This player reconnected elsewhere")
                    return
                if message.get("type") == "leave":
                    await mark_player_dead(match, username, permanent=True)
                    await delete_room_when_no_active_players(match)
                    await websocket.send_json({"type": "return"})
                    await websocket.close()
                    return
                if message.get("type") == "input" and match["status"] == "playing" and player["alive"]:
                    keys = message.get("keys", [])
                    if isinstance(keys, list):
                        player["keys"] = {key for key in keys if key in {"w", "a", "s", "d"}}
                    try:
                        aim = float(message.get("aim", player["aim"]))
                        if math.isfinite(aim):
                            player["aim"] = aim
                    except (TypeError, ValueError):
                        pass
                    player["flashlight_on"] = bool(message.get("flashlightOn")) and player["battery"] > 0
                elif message.get("type") == "shoot" and match["status"] == "playing" and player["alive"]:
                    await shoot(match, player, message.get("angle"))
    except WebSocketDisconnect:
        async with matches_lock:
            player = match["players"].get(username)
            if player and player["socket"] is websocket:
                player["socket"] = None
                player["last_socket"] = websocket
                touch_room(match["room_name"])
                player["disconnect_task"] = asyncio.create_task(
                    expire_disconnected_player(match, username, websocket)
                )
            elif match.get("spectators", {}).get(username) is websocket:
                match["spectators"].pop(username, None)


def wait_for_public_key():
    public_key_path = "/app/keys/public.pem"
    for _ in range(30):
        if os.path.exists(public_key_path):
            return
        time.sleep(1)
    raise RuntimeError("Auth server did not generate the public key.")
