# Lights Out

Live Demo: https://dungeonarena.uk/

## Architecture

- `frontend/pages`, `frontend/css`, and `frontend/js` contain the Jinja pages and browser behavior. The existing lobby is `/lobby`; room creation, joining, and membership use `/create-room`, `/your-room`, and `/join-room`.
- `game-server` serves pages and APIs, verifies the auth server's RS256 JWTs, and owns the authenticated `/ws/game` endpoint.
- `auth-server` issues one-hour JWTs and uses the `AUTH_DB` database for `user_accounts`.
- The `postgres` Compose service is one Postgres container with separate `AUTH_DB` and `GAME_DB` databases. `gameRooms` stores room membership, maximum players, map seed, start state, and the frozen map layout.
- nginx publishes `http://localhost:8080`, routes auth requests, and proxies WebSocket upgrades. Deployment should add TLS so browsers use HTTPS/WSS.


## Local setup

Copy `.env.example` to `.env`, set `LOCAL_USER` and `LOCAL_PASSWORD`, and generate `CSRF_SECRET` with `python -c "import secrets; print(secrets.token_hex(32))"`. The defaults use `AUTH_DB=auth_db` and `GAME_DB=game_db`. `COOKIE_SECURE=false` is for local HTTP; set it to `true` when serving the site over HTTPS. Run `docker compose up --build` from the repository root. On startup, both app servers require the shared 32-byte CSRF secret. The game server creates `GAME_DB` if it is missing, which supports existing Postgres volumes as well as fresh installs. The auth server generates the matching RSA key pair when needed.

## Lobby and match flow

Create a room and choose its maximum player count (2–10, default 10). The creator is the first member and host. The public lobby list refreshes every five seconds, so players see new rooms and roster changes without reloading. Room members can leave before the match starts; the first remaining member becomes host. The room preview uses the stored seed and maximum player count, so its layout remains stable as members join or leave. The host can change the numeric seed while the room is waiting.

The host can start after at least two players have joined. The host can set a 0–180 second round duration (default 60; zero means no round limit) and a 0–5 second respawn delay (default 3). Start validates the roster, generates the layout for the room's maximum player count, assigns unique starting rooms to the current players, freezes the layout and settings in `gameRooms`, and sets `gameStarted`. Members transition to `/game` and connect to `/ws/game` with their same-origin auth cookie. The game server verifies the JWT and permits either roster members or authenticated spectators of a started public match. It is authoritative for position, wall collision, health, kills, respawns, bullets, flashlight battery, and the round clock. The Phaser client sends movement, aim, shooting, and flashlight input. Active-player state includes aim angles and flashlight cones for player sprites and lighting; spectator state omits aim. Fired bullet positions and brief trail segments are included in live state for both players and spectators.

Players have three health points. Three hits cause death; they respawn after the configured delay at the spawn room whose shortest walkable path to its nearest living player is longest. If no other player is alive, the player's original spawn is the fallback. A disconnect gets a 30-second reconnect window. Expiry records a death, and explicit leave removes the player from the round permanently. At round end, the eligible player or players with the most kills win. Dead players see the full live map and roster while waiting to respawn. Authenticated visitors can watch a started public match without joining its player roster; spectators see no idle aim direction, but do see fired bullet positions and trails. Leaving returns to `/lobby`.

Room pages refresh room activity while waiting, and active match WebSockets keep started rooms active. Rooms with no active members are deleted from PostgreSQL and the server's in-memory match state after 60 seconds; a started match is removed as soon as every member has left or exhausted their reconnect window. Started status and map layout are stored in PostgreSQL, so after a game-server restart the roster is rebuilt as an active match and members can watch or reconnect. Lives and eliminations are in memory and reset if the game server restarts.

Match simulation state is held in the single game-server process. The persisted lobby row freezes the match roster, seed, settings, and map; live positions, health, kills, and battery are in memory and reset if the game server restarts.

## Game asset files

Gameplay art lives in `frontend/images/game/`. Replace `ground.svg`, `wall.svg`, and `player.svg` to change the floor tile, nearby wall tile, and player model. The client loads these by stable filename; keep the player artwork pointing to the right so its rotation follows the mouse aim angle. SVGs can be replaced with PNG files by changing the three `this.load.svg(...)` calls in `frontend/js/game.js` to `this.load.image(...)` and updating the filenames. The local assets are served under `/images/game/`.

The active player floor layer only creates tiles in received light cones or local light and checks wall line of sight. Nearby walls are shown only when reached by the light rays. Flashlight cones are sent to active players and reveal the lit floor, walls, and players. The lighting canvas is restored if removed or restyled while the game is open. This is a presentation safeguard; browser-side code is still under the player's control.

## Objective 4: procedural map algorithm

The generator is implemented once in `game-server/map_generator.py`. Lobby previews and the match-start transaction call this generator with the room capacity, so map geometry remains stable as players join or leave. A layout contains an 80 × 60 tile grid at 32 pixels per tile, room rectangles, graph connections, walkable tiles, and spawn points. The game uses a locally served Phaser 3.90.0 build; the map data remains renderer-independent.

The host seed is a non-empty decimal integer from 0 through 2,147,483,647. The host chooses a lobby capacity from 2 through 10 before creating the room. For `maxPlayerCount = p`, the generator places `min(20, 2p + 4)` rooms: 8 at two maximum players, 18 at seven, and 20 at eight through ten. The creation preview updates when either the seed or lobby capacity changes, and all lobby previews use the same capacity-based layout. Each room is 3 × 3 through 5 × 5 tiles, stays inside map bounds, and has a one-tile separation from other rooms. There are more rooms than players, and each participant gets a unique valid spawn room.

The generator uses a seeded pseudorandom stream keyed by the seed and maximum lobby capacity. It connects room centers with Prim's minimum spanning tree using Manhattan distance and deterministic tie-breaking, then adds up to `max(1, roomCount // 6)` extra links for alternate routes. Each link is carved as a two-tile-wide, in-bounds L-shaped corridor. Because the spanning tree connects every room, the base graph is connected before extra links are added.

Each complete layout attempt gets a deterministic sub-seed. Room placement allows up to 200 candidate positions per room; the generator retries the complete placement and carving process up to 32 times. It validates room bounds and non-overlap, distinct walkable spawn tiles, and that a flood fill from a spawn reaches every walkable tile. If all 32 attempts fail, generation returns an error instead of publishing a disconnected or invalid layout. The generator version is included in the layout; the same seed, maximum player count, and generator version produce the same map.

When the host starts, the validated layout plus initial player-to-room assignments are frozen as JSON in `map_layout`. Respawn selection runs a breadth-first search from each living player over walkable tiles, scores each room spawn by its shortest distance to the nearest living player, and selects the greatest score. Candidate ordering and tie-breaking are deterministic. If nobody else is alive, a player returns to their own initial spawn. The same connectivity validation also ensures respawn paths exist.
