import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect #FAST api used to create web application and define routes, Request represnets an incoming HTTP reuqest froma. client
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, RedirectResponse #allows you to return html as an HTTP response
from fastapi.staticfiles import StaticFiles #allows FAST API to serve static files, CSS files, JS files, images ->backend serves directly than generating dynamically
from fastapi.templating import Jinja2Templates #connects FAST api with Jinja2 templating engine, alows backend to load html files and dyubamically inser info into them 

import os #python access environment variables and OS functionality 
import psycopg #connect and communicate with postgreSQL
import database

from contextlib import asynccontextmanager #define a function that manages startup and shutdown operation for FASTAPI
from dotenv import load_dotenv #loads variables from .env file into python environemnt variables 
from auth import verify_jwt #import the verify_jwt function from auth.py
import bcrypt
import time

#NOTE: Keep hompage, game routes, and other application functiaonltiy in game-server/backend.py

load_dotenv()
from database import initialize_database

@asynccontextmanager
async def lifespan(app: FastAPI):
    wait_for_public_key()
    initialize_database()
    yield

app = FastAPI(lifespan=lifespan) #main object that manages the backend

app = FastAPI()
app.mount("/css", StaticFiles(directory="css"), name="css")
app.mount("/js", StaticFiles(directory="js"), name="js")
app.mount("/images", StaticFiles(directory="images"), name="images")
templates = Jinja2Templates(directory="pages")

# Temporary process-local state. Replace with shared/persistent coordination when
# the game server is scaled beyond one container.
matches = {}
matches_lock = asyncio.Lock()


def user_from_request(request: Request):
    token = request.cookies.get("auth_token")
    return verify_jwt(token) if token else None


@app.get("/")
async def home(request: Request):
    payload = user_from_request(request)
    return templates.TemplateResponse(request=request, name="homepage.html", context={"username": payload.get("sub") if payload else None})


@app.get("/login")
async def login(request: Request):
    payload = user_from_request(request)
    return templates.TemplateResponse(request=request, name="login.html", context={"username": payload.get("sub") if payload else None})


@app.get("/register")
async def register(request: Request):
    payload = user_from_request(request)
    return templates.TemplateResponse(request=request, name="register.html", context={"username": payload.get("sub") if payload else None})

@app.get("/lobby")
async def lobby(request: Request):
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                           SELECT roomName, playerNames, gameStarted FROM gameRooms
                           ORDER BY
                           CASE
                           WHEN CARDINALITY(playerNames) = 10 THEN 2
                           ELSE 1
                           END ASC,
                           CARDINALITY(playerNames) DESC
                           """)
            rooms = cursor.fetchall()
            return templates.TemplateResponse(request=request, name="lobby.html", context={
                "username": get_current_username(request),
                "rooms": rooms})

# @app.get("/lobby")
# async def lobby(request: Request):
#     return templates.TemplateResponse(request=request, name="lobby.html", context={"username": get_current_username(request)})

@app.get("/create-room")
async def createRoom(request: Request):
    return templates.TemplateResponse(request=request, name="createRoom.html", context={"username": get_current_username(request)})

@app.get("/your-room")
async def renderYourRoom(request: Request, roomName: str):
    return templates.TemplateResponse(request=request, name="yourRoom.html", context={"username": get_current_username(request), 
    "roomName": roomName})

@app.post("/your-room")
async def yourRoom(request: Request):
    formData = await request.form()
    roomName = formData.get("roomName")
    with database.get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM gameRooms WHERE roomName = %s", (roomName,))
            room = cursor.fetchone()
            if len(roomName) > 20:
                return JSONResponse(status_code = 400, content = {"error": "Room Name Length Requirement not met"})
            elif room is None:
                cursor.execute("INSERT INTO gameRooms (roomName, playerNames) VALUES (%s, %s)", (roomName, [get_current_username(request)]))
            elif room is not None:
                return JSONResponse(status_code = 400, content = {"error": "Room exists already!"})

    return RedirectResponse(url="/your-room?roomName=" + roomName, status_code=303)

def get_current_username(request: Request):
    token = request.cookies.get("auth_token")
    if not token:
        return None
    
    payload = verify_jwt(token)
    
    if payload is None:
        return None
    return payload.get("sub")

def wait_for_public_key():
    public_key_path = "/app/keys/public.pem"

    for _ in range(30):
        if os.path.exists(public_key_path):
            return

        time.sleep(1)

    raise RuntimeError("Auth server did not generate the public key.")
@app.get("/game/{lobby_id}")
async def game_page(lobby_id: str, request: Request):
    payload = user_from_request(request)
    if not payload:
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(request=request, name="game.html", context={"username": payload["sub"], "lobby_id": lobby_id})


@app.post("/api/lobbies/{lobby_id}/start")
async def start_lobby(lobby_id: str, request: Request):
    """Called by the lobby host after lobby membership is finalized.

    Members must already have authenticated WebSocket connections to the lobby.
    The JWT subject identifies the host; ownership validation belongs to the
    lobby service and should be supplied here if that service has an owner id.
    """
    payload = user_from_request(request)
    if not payload:
        raise HTTPException(status_code=401, detail="Authentication required")
    async with matches_lock:
        match = matches.get(lobby_id)
        if not match:
            raise HTTPException(status_code=409, detail="No connected lobby members")
        if match["status"] != "waiting":
            raise HTTPException(status_code=409, detail="Lobby has already started")
        if payload["sub"] != match["host"]:
            raise HTTPException(status_code=403, detail="Only the lobby host can start")
        count = len(match["players"])
        if not 2 <= count <= 10:
            raise HTTPException(status_code=409, detail="A match needs 2 to 10 connected players")
        match["status"] = "playing"
        await broadcast(match, {"type": "state", "players": public_players(match), "status": match["status"]})
    return {"status": "started", "lobby_id": lobby_id}


def public_players(match):
    return [{"name": p["name"], "lives": p["lives"], "alive": p["alive"]} for p in match["players"].values()]


async def broadcast(match, message):
    stale = []
    for username, player in list(match["players"].items()):
        ws = player.get("socket")
        if ws:
            try:
                await ws.send_json(message)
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
    alive = [p for p in match["players"].values() if p["alive"]]
    if match["status"] == "playing" and len(alive) <= 1:
        match["status"] = "finished"
        match["winner"] = alive[0]["name"] if alive else None
    await broadcast(match, {"type": "state", "players": public_players(match), "status": match["status"], "winner": match.get("winner")})


@app.websocket("/ws/game/{lobby_id}")
async def game_socket(websocket: WebSocket, lobby_id: str):
    payload = verify_jwt(websocket.cookies.get("auth_token", ""))
    if not payload:
        await websocket.close(code=4401, reason="Authentication required")
        return
    username = payload["sub"]
    await websocket.accept()
    async with matches_lock:
        match = matches.setdefault(lobby_id, {"status": "waiting", "host": username, "players": {}, "winner": None, "leavers": set()})
        if match["status"] != "waiting" or (username not in match["players"] and len(match["players"]) >= 10):
            await websocket.close(code=4409, reason="Lobby is unavailable")
            return
        existing = match["players"].get(username)
        if existing and existing.get("socket"):
            await websocket.close(code=4409, reason="Already connected")
            return
        match["players"][username] = {"name": username, "lives": 3, "alive": True, "socket": websocket}
        await websocket.send_json({"type": "waiting", "players": public_players(match), "host": match["host"]})
        await broadcast(match, {"type": "waiting", "players": public_players(match), "host": match["host"]})
    try:
        while True:
            message = await websocket.receive_json()
            async with matches_lock:
                player = match["players"].get(username)
                if not player:
                    continue
                if message.get("type") == "leave":
                    match["leavers"].add(username)
                    if match["status"] == "playing":
                        await eliminate(match, username)
                    player["socket"] = None
                    await websocket.send_json({"type": "return"})
                    await websocket.close()
                    if match["status"] == "finished" and len(match["leavers"]) >= len(match["players"]):
                        await broadcast(match, {"type": "return"})
                        matches.pop(lobby_id, None)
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
            match["leavers"].add(username)
            if match.get("status") == "playing":
                await eliminate(match, username)
            else:
                match["players"].pop(username, None)
                await broadcast(match, {"type": "waiting", "players": public_players(match), "host": match["host"]})
