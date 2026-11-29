import asyncio
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import database
from auth import verify_jwt
from dotenv import load_dotenv

load_dotenv()


@asynccontextmanager
async def lifespan(app: FastAPI):
    wait_for_public_key()
    database.initialize_database()
    yield


app = FastAPI(lifespan=lifespan)
app.mount("/css", StaticFiles(directory="css"), name="css")
app.mount("/js", StaticFiles(directory="js"), name="js")
app.mount("/images", StaticFiles(directory="images"), name="images")
templates = Jinja2Templates(directory="pages")

# Match state is process-local. The database remains the source of truth for
# room membership and whether the host has started the room.
matches = {}
matches_lock = asyncio.Lock()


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
                "SELECT roomName, playerNames, gameStarted FROM gameRooms WHERE roomName = %s",
                (room_name,),
            )
            return cursor.fetchone()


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
            cursor.execute("SELECT roomName, playerNames, gameStarted FROM gameRooms ORDER BY CARDINALITY(playerNames) DESC")
            rooms = cursor.fetchall()
    return templates.TemplateResponse(request=request, name="lobby.html", context={"username": current_username(request), "rooms": rooms})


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
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 FROM gameRooms WHERE roomName = %s", (room_name,))
            if cursor.fetchone():
                return JSONResponse(status_code=400, content={"error": "Room exists already!"})
            cursor.execute("INSERT INTO gameRooms (roomName, playerNames) VALUES (%s, %s)", (room_name, [username]))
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
            cursor.execute("SELECT roomName, playerNames, gameStarted FROM gameRooms WHERE roomName = %s FOR UPDATE", (room_name,))
            room = cursor.fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            canonical_name, players, game_started = room
            if game_started:
                raise HTTPException(status_code=409, detail="This match has already started")
            if username not in players:
                if len(players) >= 10:
                    raise HTTPException(status_code=409, detail="This room is full")
                players.append(username)
                cursor.execute("UPDATE gameRooms SET playerNames = %s WHERE roomName = %s", (players, canonical_name))
    return RedirectResponse(url=f"/your-room?roomName={quote(canonical_name)}", status_code=303)


@app.get("/your-room")
async def your_room(request: Request, roomName: str):
    username = current_username(request)
    if not username:
        return RedirectResponse(url="/login", status_code=303)
    room = fetch_room(roomName)
    if not room or username not in room[1]:
        return RedirectResponse(url="/lobby", status_code=303)
    canonical_name, player_names, game_started = room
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
    })


@app.get("/api/room/status")
async def room_status(request: Request, roomName: str):
    username = require_username(request)
    room = fetch_room(roomName)
    if not room or username not in room[1]:
        raise HTTPException(status_code=404, detail="Room not found")
    return {"roomName": room[0], "players": room[1], "gameStarted": room[2], "host": room[1][0] if room[1] else None}


@app.post("/api/room/start")
async def start_room(request: Request):
    username = require_username(request)
    body = await request.json()
    room_name = body.get("roomName")
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT roomName, playerNames, gameStarted FROM gameRooms WHERE roomName = %s FOR UPDATE", (room_name,))
            room = cursor.fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            canonical_name, players, game_started = room
            if username not in players or not players or username != players[0]:
                raise HTTPException(status_code=403, detail="Only the room host can start the match")
            if game_started:
                raise HTTPException(status_code=409, detail="The match has already started")
            if not 2 <= len(players) <= 10:
                raise HTTPException(status_code=409, detail="A match needs 2 to 10 players")
            cursor.execute("UPDATE gameRooms SET gameStarted = TRUE WHERE roomName = %s", (canonical_name,))
    return {"started": True, "roomName": canonical_name}


@app.get("/game")
async def game_page(request: Request, roomName: str):
    username = current_username(request)
    if not username:
        return RedirectResponse(url="/login", status_code=303)
    room = fetch_room(roomName)
    if not room or username not in room[1]:
        return RedirectResponse(url="/lobby", status_code=303)
    if not room[2]:
        return RedirectResponse(url=f"/your-room?roomName={quote(room[0])}", status_code=303)
    return templates.TemplateResponse(request=request, name="game.html", context={
        "username": username,
        "room_name": room[0],
    })


def public_players(match):
    return [{"name": player["name"], "lives": player["lives"], "alive": player["alive"]} for player in match["players"].values()]


async def broadcast(match, message):
    stale = []
    for username, player in list(match["players"].items()):
        socket = player.get("socket")
        if socket:
            try:
                await socket.send_json(message)
            except Exception:
                stale.append(username)
    for username in stale:
        await eliminate(match, username)


async def eliminate(match, username):
    player = match["players"].get(username)
    if player and player["alive"]:
        player["alive"] = False
        player["lives"] = 0
        player["socket"] = None
        await update_match(match)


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
    })


@app.websocket("/ws/game")
async def game_socket(websocket: WebSocket):
    room_name = websocket.query_params.get("roomName")
    payload = verify_jwt(websocket.cookies.get("auth_token", ""))
    if not payload:
        await websocket.close(code=4401, reason="Authentication required")
        return
    username = payload["sub"]
    room = fetch_room(room_name) if room_name else None
    if not room or username not in room[1]:
        await websocket.close(code=4403, reason="Not a member of this room")
        return
    if not room[2]:
        await websocket.close(code=4409, reason="The host has not started this room")
        return

    canonical_name, expected_players, _ = room
    await websocket.accept()
    async with matches_lock:
        match = matches.setdefault(canonical_name, {
            "status": "waiting",
            "host": expected_players[0],
            "expected_players": list(expected_players),
            "players": {},
            "winner": None,
        })
        if match["status"] != "waiting" or username in match["players"] and match["players"][username].get("socket"):
            await websocket.close(code=4409, reason="Match is unavailable or this account is already connected")
            return
        match["players"][username] = {"name": username, "lives": 3, "alive": True, "socket": websocket}
        await websocket.send_json({"type": "waiting", "players": public_players(match), "host": match["host"]})
        await broadcast(match, {"type": "waiting", "players": public_players(match), "host": match["host"]})
        if set(match["expected_players"]).issubset(match["players"]):
            match["status"] = "playing"
            await broadcast(match, {"type": "state", "players": public_players(match), "status": "playing"})

    try:
        while True:
            message = await websocket.receive_json()
            async with matches_lock:
                player = match["players"].get(username)
                if not player:
                    continue
                if message.get("type") == "leave":
                    if match["status"] == "playing":
                        await eliminate(match, username)
                    player["socket"] = None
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
            if match["status"] == "playing":
                await eliminate(match, username)
            else:
                match["players"].pop(username, None)
                await broadcast(match, {"type": "waiting", "players": public_players(match), "host": match["host"]})


def wait_for_public_key():
    public_key_path = "/app/keys/public.pem"
    for _ in range(30):
        if os.path.exists(public_key_path):
            return
        time.sleep(1)
    raise RuntimeError("Auth server did not generate the public key.")
