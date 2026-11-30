import asyncio
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.types.json import Jsonb

import database
from auth import verify_jwt
from dotenv import load_dotenv
from map_generator import generate_map, validate_map_inputs
from xsrf import verify_xsrf_token

load_dotenv()


@asynccontextmanager
async def lifespan(app: FastAPI):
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

# Match state is process-local. The database remains the source of truth for
# room membership and whether the host has started the room.
matches = {}
matches_lock = asyncio.Lock()
RECONNECT_GRACE_SECONDS = 30
ROOM_IDLE_SECONDS = 60
ROOM_CLEANUP_INTERVAL_SECONDS = 15
room_last_activity = {}


def touch_room(room_name):
    room_last_activity[room_name] = time.monotonic()


def make_started_match(room_name, players, layout):
    roster = {
        name: {
            "name": name,
            "lives": 3,
            "alive": True,
            "socket": None,
            "last_socket": None,
            "disconnect_task": None,
        }
        for name in players
    }
    return {
        "room_name": room_name,
        "status": "playing",
        "host": players[0],
        "expected_players": list(players),
        "players": roster,
        "spectators": {},
        "winner": None,
        "map": layout,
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
        validate_map_inputs(seed, max_player_count)
        return seed, max_player_count
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/map/preview")
async def map_preview(request: Request, seed: str, maxPlayerCount: str):
    # Public lobby cards show previews before a visitor joins the room.
    seed_value, max_players = parse_map_settings(seed, maxPlayerCount)
    try:
        return generate_map(seed_value, max_players)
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
async def create_room(request: Request):
    username = current_username(request)
    if not username:
        return JSONResponse(status_code=401, content={"error": "Please log in before creating a room."})
    form_data = await request.form()
    room_name = (form_data.get("roomName") or "").strip()
    if not 1 <= len(room_name) <= 20:
        return JSONResponse(status_code=400, content={"error": "Room name must be between 1 and 20 characters."})
    try:
        map_seed, max_player_count = parse_map_settings(form_data.get("mapSeed"), form_data.get("maxPlayerCount"))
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
                "INSERT INTO gameRooms (roomName, playerNames, max_player_count, map_seed) VALUES (%s, %s, %s, %s)",
                (room_name, [username], max_player_count, map_seed),
            )
    touch_room(room_name)
    return RedirectResponse(url=f"/your-room?roomName={quote(room_name)}", status_code=303)


@app.post("/join-room")
async def join_room(request: Request):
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
    })


@app.get("/api/room/status")
async def room_status(request: Request, roomName: str):
    username = require_username(request)
    touch_room(roomName)
    room = fetch_room(roomName)
    if not room or username not in room[1]:
        raise HTTPException(status_code=404, detail="Room not found")
    return {
        "roomName": room[0],
        "players": room[1],
        "gameStarted": room[2],
        "maxPlayerCount": room[3],
        "mapSeed": room[4],
        "mapLayout": room[5] or generate_map(room[4], room[3]),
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
            cursor.execute("SELECT roomName, playerNames, gameStarted, max_player_count, map_seed FROM gameRooms WHERE roomName = %s FOR UPDATE", (room_name,))
            room = cursor.fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            canonical_name, players, game_started, max_player_count, map_seed = room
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
            match = make_started_match(canonical_name, players, layout)
            matches[canonical_name] = match
        else:
            match["room_name"] = canonical_name
            match["status"] = "playing"
            match["expected_players"] = list(players)
            for player_name in players:
                match["players"].setdefault(player_name, {
                    "name": player_name,
                    "lives": 3,
                    "alive": True,
                    "socket": None,
                    "last_socket": None,
                    "disconnect_task": None,
                })
        ensure_absent_player_timers(match)
    return {"started": True, "roomName": canonical_name}


@app.post("/api/room/map-seed")
async def update_room_seed(request: Request, _: None = Depends(verify_xsrf_token)):
    username = require_username(request)
    body = await request.json()
    room_name = body.get("roomName")
    seed, max_player_count = parse_map_settings(body.get("mapSeed"), body.get("maxPlayerCount"))
    try:
        layout = generate_map(seed, max_player_count)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail="Could not generate a valid map. Try another seed.") from error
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
            cursor.execute("UPDATE gameRooms SET map_seed = %s WHERE roomName = %s", (seed, canonical_name))
    return {"mapSeed": seed, "mapLayout": layout}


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


def public_players(match):
    return [{"name": player["name"], "lives": player["lives"], "alive": player["alive"]} for player in match["players"].values()]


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
                await socket.send_json(message)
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
    alive = [player for player in match["players"].values() if player["alive"]]
    if match["status"] == "playing" and len(alive) <= 1:
        match["status"] = "finished"
        match["winner"] = alive[0]["name"] if alive else None
    await broadcast(match, {
        "type": "state",
        "players": public_players(match),
        "status": match["status"],
        "winner": match.get("winner"),
        "map": match["map"],
    })


async def mark_player_dead(match, username):
    player = match["players"].get(username)
    if not player:
        return
    was_alive = player["alive"]
    disconnect_task = player.get("disconnect_task")
    if disconnect_task and disconnect_task is not asyncio.current_task():
        disconnect_task.cancel()
    player["disconnect_task"] = None
    player["alive"] = False
    player["lives"] = 0
    player["socket"] = None
    if not was_alive:
        return
    if match["status"] != "waiting":
        await update_match(match)
    else:
        await broadcast(match, {"type": "waiting", "players": public_players(match), "host": match["host"]})


async def maybe_start_match(match):
    ready = all(
        name in match["players"]
        and (not match["players"][name]["alive"] or match["players"][name]["socket"] is not None)
        for name in match["expected_players"]
    )
    if ready and match["status"] == "waiting":
        match["status"] = "playing"
        await update_match(match)


async def expire_disconnected_player(match, username, disconnected_socket):
    try:
        await asyncio.sleep(RECONNECT_GRACE_SECONDS)
        async with matches_lock:
            player = match["players"].get(username)
            if player and player["socket"] is None and player["last_socket"] is disconnected_socket:
                player["disconnect_task"] = None
                await mark_player_dead(match, username)
                await maybe_start_match(match)
                touch_room(match["room_name"])
                await delete_room_when_no_active_players(match)
    except asyncio.CancelledError:
        return


@app.websocket("/ws/game")
async def game_socket(websocket: WebSocket):
    room_name = websocket.query_params.get("roomName")
    payload = verify_jwt(websocket.cookies.get("auth_token", ""))
    if not payload:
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
            )
            matches[canonical_name] = match
        match.setdefault("spectators", {})
        if match["status"] == "waiting":
            # A started room must not fall back to a waiting lobby after a process restart.
            match["status"] = "playing"
            match["room_name"] = canonical_name
            for player_name in expected_players:
                match["players"].setdefault(player_name, {
                    "name": player_name,
                    "lives": 3,
                    "alive": True,
                    "socket": None,
                    "last_socket": None,
                    "disconnect_task": None,
                })
        ensure_absent_player_timers(match)
        if is_spectator:
            previous_socket = match["spectators"].get(username)
            if previous_socket is not None:
                try:
                    await previous_socket.close(code=4001, reason="Reconnected in another tab")
                except Exception:
                    pass
            match["spectators"][username] = websocket
            await websocket.send_json({
                "type": "state",
                "players": public_players(match),
                "status": match["status"],
                "winner": match.get("winner"),
                "map": match["map"],
                "spectator": True,
            })
        existing_player = match["players"].get(username)
        if is_spectator:
            pass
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
            if match["status"] == "waiting":
                await websocket.send_json({"type": "waiting", "players": public_players(match), "host": match["host"], "map": match["map"]})
                await broadcast(match, {"type": "waiting", "players": public_players(match), "host": match["host"], "map": match["map"]})
                await maybe_start_match(match)
            else:
                await websocket.send_json({"type": "state", "players": public_players(match), "status": match["status"], "winner": match.get("winner"), "map": match["map"]})
        else:
            match["players"][username] = {"name": username, "lives": 3, "alive": True, "socket": websocket, "last_socket": None, "disconnect_task": None}
            await websocket.send_json({"type": "waiting", "players": public_players(match), "host": match["host"], "map": match["map"]})
            await broadcast(match, {"type": "waiting", "players": public_players(match), "host": match["host"], "map": match["map"]})
            await maybe_start_match(match)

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
                    await mark_player_dead(match, username)
                    await maybe_start_match(match)
                    await delete_room_when_no_active_players(match)
                    await websocket.send_json({"type": "return"})
                    await websocket.close()
                    return
                if message.get("type") == "hit" and match["status"] == "playing" and player["alive"]:
                    target = match["players"].get(message.get("target"))
                    if target and target["alive"] and target is not player:
                        target["lives"] -= 1
                        if target["lives"] <= 0:
                            target["lives"] = 0
                            target["alive"] = False
                        await update_match(match)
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
