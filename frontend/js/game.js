(() => {
    const { roomName, username } = document.body.dataset;
    const isSpectator = document.body.dataset.spectator === "true";
    const FLASHLIGHT_RANGE_TILES = 9;
    const FLASHLIGHT_CONE_DEGREES = 30;
    const stage = document.getElementById("phaser-stage");
    const heading = document.getElementById("match-heading");
    const message = document.getElementById("match-message");
    const playersEl = document.getElementById("players");
    const leave = document.getElementById("leave-match");
    const clock = document.getElementById("round-clock");
    const healthEl = document.getElementById("own-health");
    const killsEl = document.getElementById("own-kills");
    const batteryEl = document.getElementById("own-battery");
    const batteryFill = document.getElementById("battery-fill");
    const hint = document.getElementById("control-hint");
    // const selfMarker = document.getElementById("self-marker");
    const connectionStatus = document.getElementById("connection-status");
    const socketProtocol = location.protocol === "https:" ? "wss:" : "ws:";
    let socket = null;
    let reconnectTimer = null;
    let reconnectAttempt = 0;
    let lastStateAt = 0;
    let socketOpenedAt = 0;
    let matchStatus = "connecting";
    let playerList = [];
    let matchMap = null;
    let scene = null;
    let phaser = null;
    let leaving = false;

    function formatTime(seconds) {
        if (seconds === null || seconds === undefined) return "∞";
        return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
    }

    function renderHud(data) {
        const me = playerList.find(player => player.name === username);
        clock.textContent = formatTime(data.remainingSeconds);
        healthEl.textContent = me ? `${"♥ ".repeat(me.health)}${me.health ? "" : "—"}` : "WATCHING";
        killsEl.textContent = me ? String(me.kills) : "—";
        batteryEl.textContent = me && !isSpectator ? `${Math.round(me.battery)}%` : "—";
        batteryFill.style.width = `${me ? me.battery : 0}%`;
        const fullMap = isSpectator || !me || !me.alive || data.status === "finished";
        hint.hidden = fullMap;
        // selfMarker.hidden = isSpectator || !me || !me.alive || data.status !== "playing";

        playersEl.replaceChildren(...playerList.map(player => {
            const card = document.createElement("article");
            card.className = `player-card${player.alive ? "" : " is-dead"}`;
            const name = document.createElement("span");
            name.className = "player-name";
            name.textContent = `${player.name}${player.name === username ? " (you)" : ""}`;
            const stats = document.createElement("span");
            stats.className = "player-stats";
            stats.textContent = `${"♥".repeat(player.health)}${player.health ? " · " : "Eliminated · "}${player.kills} kills`;
            if (!player.alive && player.respawnIn !== null && !player.left) {
                stats.textContent += ` · respawns ${Math.ceil(player.respawnIn)}s`;
            }
            card.append(name, stats);
            return card;
        }));

        if (data.status === "finished") {
            const winners = data.winners || [];
            heading.textContent = winners.length > 1 ? `${winners.join(" and ")} tied` : winners.length === 1 ? `${winners[0]} wins` : "Round complete";
            message.textContent = "Most kills wins. You can leave the match.";
        } else if (isSpectator) {
            heading.textContent = "Watching game";
            message.textContent = "Full map and player list. Spectators do not receive aim direction or firing controls.";
        } else if (me && !me.alive) {
            heading.textContent = "Respawning";
            message.textContent = me.left ? "You left the match." : `You are out. Respawning in ${Math.ceil(me.respawnIn || 0)} seconds; watch the full map while you wait.`;
        } else {
            heading.textContent = "Lights Out";
            message.textContent = "Stay in the light. The server resolves movement, walls, hits, and respawns.";
        }
        leave.disabled = false;
    }

    function startPhaser(map) {
        if (phaser || !window.Phaser) return;
        matchMap = map;
        class ArenaScene extends Phaser.Scene {
            constructor() {
                super("arena");
                this.entities = new Map();
                this.bullets = [];
                this.shotTrails = [];
                this.lightCones = [];
                this.flashlightOn = false;
                this.flashlightInitialized = false;
                this.lastInputAt = 0;
                this.lastState = null;
                this.lastFullMap = null;
                this.visibleTiles = new Set();
                this.pressedKeys = new Set();
                this.renderFailureReported = false;
            }

            preload() {
                this.load.svg("ground-tile", "/images/game/ground.svg", { width: 32, height: 32 });
                this.load.svg("wall-tile", "/images/game/wall.svg", { width: 32, height: 32 });
                this.load.svg("player-model", "/images/game/player.svg", { width: 28, height: 18 });
            }

            create() {
                scene = this;
                this.mapGraphics = this.add.graphics();
                this.floorTiles = new Map();
                this.wallTiles = new Map();
                this.wallGraphics = this.add.graphics().setDepth(8);
                this.effectGraphics = this.add.graphics().setDepth(9);
                this.drawMap();
                this.cameras.main.setBounds(0, 0, matchMap.width * matchMap.tile_size, matchMap.height * matchMap.tile_size);
                this.input.mouse.disableContextMenu();
                this.input.on("pointerdown", pointer => this.handlePointer(pointer));
                this.handleWindowKeyDown = event => {
                    const key = event.key.toLowerCase();
                    if (!["w", "a", "s", "d"].includes(key) || this.isFullMap() || this.lastState?.status !== "playing") return;
                    event.preventDefault();
                    this.pressedKeys.add(key);
                    this.sendInput(true);
                };
                this.handleWindowKeyUp = event => {
                    const key = event.key.toLowerCase();
                    if (!this.pressedKeys.delete(key)) return;
                    this.sendInput(true);
                };
                this.handleWindowBlur = () => {
                    if (!this.pressedKeys.size) return;
                    this.pressedKeys.clear();
                    this.sendInput(true);
                };
                window.addEventListener("keydown", this.handleWindowKeyDown);
                window.addEventListener("keyup", this.handleWindowKeyUp);
                window.addEventListener("blur", this.handleWindowBlur);
                this.events.once("shutdown", () => {
                    window.removeEventListener("keydown", this.handleWindowKeyDown);
                    window.removeEventListener("keyup", this.handleWindowKeyUp);
                    window.removeEventListener("blur", this.handleWindowBlur);
                });
                this.scale.on(Phaser.Scale.Events.RESIZE, () => this.resizeOverlay());
                this.installLightingOverlay();
                this.resizeOverlay();
                this.applyState(latestState);
            }

            drawMap() {
                const size = matchMap.tile_size;
                const graphics = this.mapGraphics;
                graphics.fillStyle(0x050809, 1);
                graphics.fillRect(0, 0, matchMap.width * size, matchMap.height * size);
                this.drawVisibleFloor();
            }

            drawVisibleFloor() {
                if (!matchMap) return;
                const size = matchMap.tile_size;
                const me = this.self();
                const fullMap = this.isFullMap();
                const originX = me ? me.x : 0;
                const originY = me ? me.y : 0;
                const aimAngle = this.currentAimAngle();
                const radius = this.flashlightOn ? FLASHLIGHT_RANGE_TILES * size : 1.5 * size;
                let minX = fullMap ? 0 : Math.max(0, Math.floor((originX - radius) / size));
                let maxX = fullMap ? matchMap.width - 1 : Math.min(matchMap.width - 1, Math.floor((originX + radius) / size));
                let minY = fullMap ? 0 : Math.max(0, Math.floor((originY - radius) / size));
                let maxY = fullMap ? matchMap.height - 1 : Math.min(matchMap.height - 1, Math.floor((originY + radius) / size));
                if (!fullMap) {
                    for (const cone of this.lightCones) {
                        minX = Math.max(0, Math.min(minX, Math.floor((cone.x - cone.range) / size)));
                        maxX = Math.min(matchMap.width - 1, Math.max(maxX, Math.ceil((cone.x + cone.range) / size)));
                        minY = Math.max(0, Math.min(minY, Math.floor((cone.y - cone.range) / size)));
                        maxY = Math.min(matchMap.height - 1, Math.max(maxY, Math.ceil((cone.y + cone.range) / size)));
                    }
                }
                const visible = new Set();
                for (let y = minY; y <= maxY; y += 1) {
                    for (let x = minX; x <= maxX; x += 1) {
                        if (matchMap.tiles[y][x] !== ".") continue;
                        const px = (x + 0.5) * size;
                        const py = (y + 0.5) * size;
                        if (!fullMap && !this.isPointIlluminated(px, py, originX, originY, aimAngle)) continue;
                        const key = `${x},${y}`;
                        visible.add(key);
                        let tile = this.floorTiles.get(key);
                        if (!tile) {
                            tile = this.textures.exists("ground-tile")
                                ? this.add.image(x * size, y * size, "ground-tile").setOrigin(0).setDisplaySize(size, size).setDepth(1)
                                : this.add.rectangle(px, py, size, size, 0x273033).setDepth(1);
                            this.floorTiles.set(key, tile);
                        }
                        tile.setVisible(true);
                    }
                }
                for (const [key, tile] of this.floorTiles) if (!visible.has(key)) tile.setVisible(false);
            }

            currentAimAngle() {
                const me = this.self();
                if (!me) return 0;
                const pointer = this.input.activePointer;
                const target = this.cameras.main.getWorldPoint(pointer.x, pointer.y);
                return Math.atan2(target.y - me.y, target.x - me.x);
            }

            isPointIlluminated(x, y, originX, originY, aimAngle) {
                const size = matchMap.tile_size;
                const visibleFrom = (sourceX, sourceY, angle, range, halfAngle = Math.PI) => {
                    const dx = x - sourceX;
                    const dy = y - sourceY;
                    const distance = Math.hypot(dx, dy);
                    if (distance > range) return false;
                    const delta = Math.atan2(Math.sin(Math.atan2(dy, dx) - angle), Math.cos(Math.atan2(dy, dx) - angle));
                    if (Math.abs(delta) > halfAngle) return false;
                    const hit = distance > 0 ? this.raycastWall(sourceX, sourceY, Math.atan2(dy, dx), distance) : null;
                    return !hit || hit.distance >= distance - 1;
                };
                if (visibleFrom(originX, originY, aimAngle, 1.5 * size)) return true;
                if (this.flashlightOn && visibleFrom(originX, originY, aimAngle, FLASHLIGHT_RANGE_TILES * size, FLASHLIGHT_CONE_DEGREES * Math.PI / 360)) return true;
                return this.lightCones.some(cone => visibleFrom(cone.x, cone.y, cone.angle, cone.range, cone.halfAngle));
            }

            installLightingOverlay() {
                const ensureOverlay = () => {
                    if (!this.overlay || !this.overlay.isConnected) {
                        this.overlay = document.createElement("canvas");
                        this.overlayContext = this.overlay.getContext("2d");
                    }
                    if (this.overlay.className !== "lighting-overlay") this.overlay.className = "lighting-overlay";
                    if (this.overlay.getAttribute("aria-hidden") !== "true") this.overlay.setAttribute("aria-hidden", "true");
                    const styles = { position: "absolute", inset: "0px", zIndex: "2", width: "100%", height: "100%", pointerEvents: "none" };
                    for (const [name, value] of Object.entries(styles)) {
                        if (this.overlay.style.getPropertyValue(name) !== value || this.overlay.style.getPropertyPriority(name) !== "important") {
                            this.overlay.style.setProperty(name, value, "important");
                        }
                    }
                    if (this.overlay.parentElement !== stage) stage.append(this.overlay);
                };
                ensureOverlay();
                this.overlayObserver = new MutationObserver(() => {
                    ensureOverlay();
                    this.resizeOverlay();
                    this.renderLighting();
                });
                this.overlayObserver.observe(stage, { childList: true, subtree: true, attributes: true, attributeFilter: ["class", "style"] });
                this.events.once("shutdown", () => this.overlayObserver?.disconnect());
            }

            resizeOverlay() {
                if (!this.overlay || !this.overlayContext) return;
                const rect = this.overlay.getBoundingClientRect();
                const ratio = window.devicePixelRatio || 1;
                this.overlay.width = Math.max(1, Math.round(rect.width * ratio));
                this.overlay.height = Math.max(1, Math.round(rect.height * ratio));
                this.overlayContext.setTransform(ratio, 0, 0, ratio, 0, 0);
            }

            applyState(data) {
                if (!data || !data.players) return;
                this.lastState = data;
                playerList = data.players;
                this.lightCones = (data.lightCones || []).filter(cone => cone.owner !== username);
                const receivedAt = performance.now();
                this.bullets = data.bullets || [];
                this.shotTrails = (data.shotTrails || []).map(trail => ({
                    ...trail,
                    expiresAt: receivedAt + Math.max(0, trail.remainingMs || 0),
                }));
                for (const player of playerList) {
                    let entity = this.entities.get(player.name);
                    if (!entity) {
                        const color = player.name === username ? 0xd8ff76 : player.alive ? 0xe5e9e7 : 0x687276;
                        const dot = this.textures.exists("player-model")
                            ? this.add.image(player.x, player.y, "player-model").setDisplaySize(28, 18).setDepth(10)
                            : this.add.rectangle(player.x, player.y, 24, 16, color).setDepth(10);
                        if (dot.setTint) dot.setTint(color);
                        const label = this.add.text(player.x, player.y - 20, player.name, {
                            fontFamily: "system-ui, sans-serif", fontSize: "12px", color: "#e8edf0",
                            stroke: "#080b0d", strokeThickness: 3
                        }).setOrigin(0.5, 1).setDepth(11);
                        entity = { dot, label, x: player.x, y: player.y, targetX: player.x, targetY: player.y };
                        this.entities.set(player.name, entity);
                    }
                    entity.targetX = player.x;
                    entity.targetY = player.y;
                    if (entity.dot.setTint) entity.dot.setTint(player.name === username ? 0xd8ff76 : player.alive ? 0xe5e9e7 : 0x687276);
                    entity.label.setText(player.name);
                }
                const me = this.self();
                if (me && !this.flashlightInitialized) {
                    this.flashlightOn = Boolean(me.flashlightOn);
                    this.flashlightInitialized = true;
                }
                if (me && (!me.alive || me.battery <= 0)) this.flashlightOn = false;
                this.refreshCameraMode();
                this.renderShots();
                this.renderLighting();
            }

            self() {
                return playerList.find(player => player.name === username);
            }

            isFullMap() {
                const me = this.self();
                return isSpectator || !me || !me.alive || this.lastState?.status === "finished";
            }

            refreshCameraMode() {
                const fullMap = this.isFullMap();
                if (fullMap === this.lastFullMap) return;
                this.lastFullMap = fullMap;
                const camera = this.cameras.main;
                if (fullMap) {
                    camera.stopFollow();
                    const fit = Math.min(this.scale.width / (matchMap.width * matchMap.tile_size), this.scale.height / (matchMap.height * matchMap.tile_size));
                    camera.setZoom(fit);
                    camera.centerOn(matchMap.width * matchMap.tile_size / 2, matchMap.height * matchMap.tile_size / 2);
                    this.setReadableMarkerScale(1 / fit);
                } else {
                    const me = this.self();
                    const entity = this.entities.get(username);
                    camera.setZoom(1.15);
                    this.setReadableMarkerScale(1 / camera.zoom);
                    if (entity && me) {
                        camera.centerOn(me.x, me.y);
                        camera.startFollow(entity.dot, true, 1, 1);
                    }
                }
            }

            setReadableMarkerScale(scale) {
                for (const entity of this.entities.values()) {
                    entity.dot.setScale(scale);
                    entity.label.setScale(scale);
                }
            }

            handlePointer(pointer) {
                if (this.isFullMap() || this.lastState?.status !== "playing" || socket.readyState !== WebSocket.OPEN) return;
                const me = this.self();
                if (!me?.alive) return;
                if (pointer.button === 2) {
                    this.flashlightOn = !this.flashlightOn;
                    this.sendInput(true);
                } else if (pointer.button === 0) {
                    const target = this.cameras.main.getWorldPoint(pointer.x, pointer.y);
                    const angle = Math.atan2(target.y - me.y, target.x - me.x);
                    socket.send(JSON.stringify({ type: "shoot", angle }));
                }
            }

            keyList() {
                return [...this.pressedKeys];
            }

            sendInput(force = false) {
                if (socket.readyState !== WebSocket.OPEN || this.isFullMap() || this.lastState?.status !== "playing") return;
                const me = this.self();
                if (!me?.alive) return;
                const pointer = this.input.activePointer;
                const target = this.cameras.main.getWorldPoint(pointer.x, pointer.y);
                const aim = Math.atan2(target.y - me.y, target.x - me.x);
                if (!force && socket.bufferedAmount > 32000) return;
                socket.send(JSON.stringify({ type: "input", keys: this.keyList(), aim, flashlightOn: this.flashlightOn }));
            }

            renderShots() {
                this.effectGraphics.clear();
                const now = performance.now();
                this.shotTrails = this.shotTrails.filter(trail => trail.expiresAt > now);
                const zoom = this.cameras.main.zoom || 1;
                for (const trail of this.shotTrails) {
                    const fade = Phaser.Math.Clamp((trail.expiresAt - now) / 140, 0.12, 1);
                    this.effectGraphics.lineStyle(10 / zoom, 0xbac9c9, 0.18 * fade);
                    this.effectGraphics.lineBetween(trail.x1, trail.y1, trail.x2, trail.y2);
                    this.effectGraphics.lineStyle(3 / zoom, 0xf2ffd2, 0.95 * fade);
                    this.effectGraphics.lineBetween(trail.x1, trail.y1, trail.x2, trail.y2);
                }
                for (const bullet of this.bullets) {
                    this.effectGraphics.fillStyle(0xf5ffd6, 1);
                    this.effectGraphics.fillCircle(bullet.x, bullet.y, 4 / zoom);
                    this.effectGraphics.fillStyle(0xc1e4d8, 0.35);
                    this.effectGraphics.fillCircle(bullet.x, bullet.y, 9 / zoom);
                }
            }

            renderNearbyWalls(fromX, fromY, player) {
                this.wallGraphics.clear();
                if (this.isFullMap()) return new Map();
                const size = matchMap.tile_size;
                const walls = new Map();
                for (let y = Math.max(0, fromY - 2); y <= Math.min(matchMap.height - 1, fromY + 2); y += 1) {
                    for (let x = Math.max(0, fromX - 2); x <= Math.min(matchMap.width - 1, fromX + 2); x += 1) {
                        if (matchMap.tiles[y][x] !== "#") continue;
                        const centerX = (x + 0.5) * size;
                        const centerY = (y + 0.5) * size;
                        if (Math.hypot(centerX - player.x, centerY - player.y) / size >= 1.5) continue;
                        if (!this.tileLineClear(fromX, fromY, x, y)) continue;
                        walls.set(`${x},${y}`, {
                            x,
                            y,
                            lit: false,
                            faces: new Set(["left", "right", "top", "bottom"]),
                        });
                    }
                }
                return walls;
            }

            raycastWall(originX, originY, angle, maxDistance) {
                const size = matchMap.tile_size;
                const directionX = Math.cos(angle);
                const directionY = Math.sin(angle);
                let tileX = Math.floor(originX / size);
                let tileY = Math.floor(originY / size);
                const stepX = directionX < 0 ? -1 : 1;
                const stepY = directionY < 0 ? -1 : 1;
                const deltaX = directionX === 0 ? Infinity : Math.abs(size / directionX);
                const deltaY = directionY === 0 ? Infinity : Math.abs(size / directionY);
                let sideX = directionX === 0 ? Infinity : (directionX > 0
                    ? ((tileX + 1) * size - originX) / directionX
                    : (originX - tileX * size) / -directionX);
                let sideY = directionY === 0 ? Infinity : (directionY > 0
                    ? ((tileY + 1) * size - originY) / directionY
                    : (originY - tileY * size) / -directionY);

                while (Math.min(sideX, sideY) <= maxDistance) {
                    let distance;
                    let face;
                    if (sideX < sideY) {
                        distance = sideX;
                        sideX += deltaX;
                        tileX += stepX;
                        face = stepX > 0 ? "left" : "right";
                    } else {
                        distance = sideY;
                        sideY += deltaY;
                        tileY += stepY;
                        face = stepY > 0 ? "top" : "bottom";
                    }
                    if (matchMap.tiles[tileY]?.[tileX] !== ".") {
                        return {
                            x: originX + directionX * distance,
                            y: originY + directionY * distance,
                            distance,
                            tileX,
                            tileY,
                            face,
                        };
                    }
                }
                return null;
            }

            collectFlashlightWalls(originX, originY, aimAngle) {
                const nearWalls = new Map();
                const litWalls = new Map();
                const halfAngle = (FLASHLIGHT_CONE_DEGREES * Math.PI / 180) / 2;
                const range = FLASHLIGHT_RANGE_TILES * matchMap.tile_size;
                const previewRange = range + matchMap.tile_size * 0.5;
                const rayCount = 120;
                const conePoints = [];

                for (let index = 0; index <= rayCount; index += 1) {
                    const angle = aimAngle - halfAngle + (2 * halfAngle * index) / rayCount;
                    const hit = this.raycastWall(originX, originY, angle, previewRange);
                    const distance = hit && hit.distance <= range ? hit.distance : range;
                    conePoints.push({
                        x: originX + Math.cos(angle) * distance,
                        y: originY + Math.sin(angle) * distance,
                    });
                    if (!hit) continue;

                    const key = `${hit.tileX},${hit.tileY}`;
                    if (!nearWalls.has(key)) nearWalls.set(key, { x: hit.tileX, y: hit.tileY, faces: new Set(), lit: false });
                    const wall = nearWalls.get(key);
                    wall.faces.add(hit.face);
                    if (hit.distance <= range) {
                        wall.lit = true;
                        litWalls.set(key, wall);
                    }
                }
                return { nearWalls, litWalls, conePoints };
            }

            collectAmbientLight(originX, originY, maxDistance) {
                const points = [];
                const rayCount = 96;
                for (let index = 0; index <= rayCount; index += 1) {
                    const angle = (2 * Math.PI * index) / rayCount;
                    const hit = this.raycastWall(originX, originY, angle, maxDistance);
                    const distance = hit ? Math.min(maxDistance, hit.distance) : maxDistance;
                    points.push({
                        x: originX + Math.cos(angle) * distance,
                        y: originY + Math.sin(angle) * distance,
                    });
                }
                return points;
            }

            drawWallHighlights(walls) {
                const size = matchMap.tile_size;
                for (const wallSprite of this.wallTiles.values()) wallSprite.setVisible(false);
                for (const wall of walls.values()) {
                    const x = wall.x * size;
                    const y = wall.y * size;
                    if (this.textures.exists("wall-tile")) {
                        const key = `${wall.x},${wall.y}`;
                        let sprite = this.wallTiles.get(key);
                        if (!sprite) {
                            sprite = this.add.image(x + size / 2, y + size / 2, "wall-tile").setDisplaySize(size, size).setDepth(8.5);
                            this.wallTiles.set(key, sprite);
                        }
                        sprite.setVisible(true);
                    } else if (wall.lit) {
                        this.wallGraphics.fillStyle(0xa8b2b6, 0.26);
                        this.wallGraphics.fillRect(x + 2, y + 2, size - 4, size - 4);
                    } else {
                        this.wallGraphics.fillStyle(0x879297, 0.14);
                        this.wallGraphics.fillRect(x + 2, y + 2, size - 4, size - 4);
                    }
                    for (const face of wall.faces) {
                        const ax = face === "left" ? x : face === "right" ? x + size : x;
                        const ay = face === "top" ? y : face === "bottom" ? y + size : y;
                        const bx = face === "left" ? x : face === "right" ? x + size : x + size;
                        const by = face === "top" ? y : face === "bottom" ? y + size : y + size;
                        this.wallGraphics.lineStyle(wall.lit ? 16 : 10, 0xb9c3c7, wall.lit ? 0.24 : 0.12);
                        this.wallGraphics.lineBetween(ax, ay, bx, by);
                        this.wallGraphics.lineStyle(wall.lit ? 3 : 2, wall.lit ? 0xe0e5e7 : 0xa8b1b5, wall.lit ? 0.9 : 0.52);
                        this.wallGraphics.lineBetween(ax, ay, bx, by);
                    }
                }
            }

            tileLineClear(fromX, fromY, toX, toY) {
                const tiles = matchMap.tiles;
                let x = fromX, y = fromY;
                const dx = Math.abs(toX - fromX), sx = fromX < toX ? 1 : -1;
                const dy = -Math.abs(toY - fromY), sy = fromY < toY ? 1 : -1;
                let error = dx + dy;
                while (true) {
                    if (x === toX && y === toY) return true;
                    if (!(x === fromX && y === fromY) && tiles[y]?.[x] !== ".") return x === toX && y === toY;
                    const twice = 2 * error;
                    if (twice >= dy) { error += dy; x += sx; }
                    if (twice <= dx) { error += dx; y += sy; }
                    if (x < 0 || y < 0 || y >= tiles.length || x >= tiles[y].length) return false;
                }
            }

            lineDistance(px, py, x1, y1, x2, y2) {
                const dx = x2 - x1, dy = y2 - y1;
                const length = dx * dx + dy * dy;
                const t = length ? Phaser.Math.Clamp(((px - x1) * dx + (py - y1) * dy) / length, 0, 1) : 0;
                return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
            }

            renderLighting() {
                if (!this.overlayContext || !matchMap) return;
                const ctx = this.overlayContext;
                const ratio = window.devicePixelRatio || 1;
                const width = this.overlay.width / ratio;
                const height = this.overlay.height / ratio;
                ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
                ctx.globalCompositeOperation = "source-over";
                ctx.globalAlpha = 1;
                ctx.clearRect(0, 0, width, height);
                this.drawVisibleFloor();
                if (this.isFullMap()) {
                    this.wallGraphics.clear();
                    for (const wallSprite of this.wallTiles.values()) wallSprite.setVisible(false);
                    for (const entity of this.entities.values()) {
                        entity.dot.setVisible(true);
                        entity.label.setVisible(true);
                    }
                    return;
                }

                ctx.fillStyle = "rgba(0, 0, 0, 0.94)";
                ctx.fillRect(0, 0, width, height);
                const me = this.self();
                const size = matchMap.tile_size;
                const entity = this.entities.get(username);
                const originX = entity ? entity.x : me.x;
                const originY = entity ? entity.y : me.y;
                const fromX = Math.floor(originX / size), fromY = Math.floor(originY / size);
                const camera = this.cameras.main;
                const cameraCanvasRect = this.game.canvas.getBoundingClientRect();
                const overlayRect = this.overlay.getBoundingClientRect();
                const cameraWorldOrigin = camera.getWorldPoint(camera.x, camera.y);
                const canvasOffsetX = cameraCanvasRect.left - overlayRect.left;
                const canvasOffsetY = cameraCanvasRect.top - overlayRect.top;
                const toScreen = (worldX, worldY) => ({
                    x: canvasOffsetX + camera.x + (worldX - cameraWorldOrigin.x) * camera.zoom,
                    y: canvasOffsetY + camera.y + (worldY - cameraWorldOrigin.y) * camera.zoom,
                });
                const lightCenter = toScreen(originX, originY);
                const ambientPoints = this.collectAmbientLight(originX, originY, size * 1.25);
                const ambientWalls = this.renderNearbyWalls(fromX, fromY, { x: originX, y: originY });
                let flashlightWalls = new Map();
                let conePoints = [];
                const otherLightCones = [];
                if (this.flashlightOn) {
                    const pointer = this.input.activePointer;
                    const aimPoint = camera.getWorldPoint(pointer.x, pointer.y);
                    const aimAngle = Math.atan2(aimPoint.y - originY, aimPoint.x - originX);
                    const flashlight = this.collectFlashlightWalls(originX, originY, aimAngle);
                    flashlightWalls = flashlight.nearWalls;
                    conePoints = flashlight.conePoints;
                }
                for (const cone of this.lightCones) {
                    const light = this.collectFlashlightWalls(cone.x, cone.y, cone.angle);
                    otherLightCones.push({ ...cone, points: light.conePoints });
                    for (const [key, wall] of light.nearWalls) {
                        const existing = flashlightWalls.get(key);
                        if (existing) {
                            existing.lit = existing.lit || wall.lit;
                            for (const face of wall.faces) existing.faces.add(face);
                        } else {
                            flashlightWalls.set(key, wall);
                        }
                    }
                }
                const highlightedWalls = new Map(ambientWalls);
                for (const [key, wall] of flashlightWalls) {
                    const existing = highlightedWalls.get(key);
                    if (existing) {
                        existing.lit = wall.lit;
                        for (const face of wall.faces) existing.faces.add(face);
                    } else {
                        highlightedWalls.set(key, wall);
                    }
                }
                this.drawWallHighlights(highlightedWalls);

                // Destination-out uses source alpha; an opaque source removes the mask completely.
                ctx.fillStyle = "rgba(255, 255, 255, 1)";
                ctx.globalCompositeOperation = "destination-out";
                ctx.beginPath();
                ctx.moveTo(lightCenter.x, lightCenter.y);
                for (const point of ambientPoints) {
                    const screenPoint = toScreen(point.x, point.y);
                    ctx.lineTo(screenPoint.x, screenPoint.y);
                }
                ctx.closePath();
                ctx.fill();
                if (conePoints.length) {
                    ctx.beginPath();
                    ctx.moveTo(lightCenter.x, lightCenter.y);
                    for (const point of conePoints) {
                        const screenPoint = toScreen(point.x, point.y);
                        ctx.lineTo(screenPoint.x, screenPoint.y);
                    }
                    ctx.closePath();
                    ctx.fill();
                }
                for (const cone of otherLightCones) {
                    ctx.beginPath();
                    const center = toScreen(cone.x, cone.y);
                    ctx.moveTo(center.x, center.y);
                    for (const point of cone.points) {
                        const screenPoint = toScreen(point.x, point.y);
                        ctx.lineTo(screenPoint.x, screenPoint.y);
                    }
                    ctx.closePath();
                    ctx.fill();
                }
                const wallsToReveal = new Set([...ambientWalls.keys(), ...flashlightWalls.keys()]);
                for (const key of wallsToReveal) {
                    const [x, y] = key.split(",").map(Number);
                    const screenTopLeft = toScreen(x * size - 8, y * size - 8);
                    const wallExtent = (size + 16) * camera.zoom;
                    ctx.fillRect(screenTopLeft.x, screenTopLeft.y, wallExtent, wallExtent);
                }
                for (const bullet of this.bullets) {
                    const bulletScreen = toScreen(bullet.x, bullet.y);
                    ctx.beginPath();
                    ctx.arc(bulletScreen.x, bulletScreen.y, size * 0.75 * camera.zoom, 0, Math.PI * 2);
                    ctx.fill();
                }

                const liveTrails = this.shotTrails.filter(trail => trail.expiresAt > performance.now());
                if (liveTrails.length) {
                    ctx.lineCap = "round";
                    ctx.lineJoin = "round";
                    ctx.strokeStyle = "rgba(255, 255, 255, 1)";
                    ctx.lineWidth = size * 1.2 * camera.zoom;
                    for (const trail of liveTrails) {
                        const from = toScreen(trail.x1, trail.y1);
                        const to = toScreen(trail.x2, trail.y2);
                        ctx.beginPath();
                        ctx.moveTo(from.x, from.y);
                        ctx.lineTo(to.x, to.y);
                        ctx.stroke();
                    }
                }
                for (const [name, entity] of this.entities) {
                    const player = playerList.find(candidate => candidate.name === name);
                    const own = name === username;
                    const visible = player && player.alive && this.isPointIlluminated(player.x, player.y, originX, originY, this.currentAimAngle());
                    const illuminatedByAnotherPlayer = this.lastState?.flashlightVisiblePlayers?.includes(name);
                    const litForMe = player?.illuminatedBy?.includes(username) || illuminatedByAnotherPlayer;
                    const show = own || visible || litForMe;
                    entity.dot.setVisible(show);
                    entity.label.setVisible(show);
                }
            }

            update(time) {
                for (const [name, entity] of this.entities) {
                    entity.x = Phaser.Math.Linear(entity.x, entity.targetX, 0.45);
                    entity.y = Phaser.Math.Linear(entity.y, entity.targetY, 0.45);
                    entity.dot.setPosition(entity.x, entity.y);
                    entity.label.setPosition(entity.x, entity.y - 18);
                    const player = playerList.find(candidate => candidate.name === name);
                    if (player && entity.dot.setTint) entity.dot.setTint(name === username ? 0xd8ff76 : player.alive ? 0xe5e9e7 : 0x687276);
                    if (name === username) entity.dot.setRotation(this.currentAimAngle());
                    else if (Number.isFinite(player?.aim)) entity.dot.setRotation(player.aim);
                }
                if (time - this.lastInputAt > 50) {
                    this.lastInputAt = time;
                    this.sendInput();
                }
                try {
                    this.renderShots();
                    this.renderLighting();
                } catch (error) {
                    this.reportRenderError(error);
                }
            }

            reportRenderError(error) {
                if (this.renderFailureReported) return;
                this.renderFailureReported = true;
                console.error("Lights Out Phaser render failed", error);
                connectionStatus.textContent = `RENDER ERROR · #${latestState?.sequence ?? "—"}`;
                message.textContent = `The live socket is connected, but Phaser rendering failed: ${error.message || error}`;
            }
        }

        phaser = new Phaser.Game({
            type: Phaser.AUTO,
            parent: "phaser-stage",
            width: Math.max(320, stage.clientWidth),
            height: Math.max(300, stage.clientHeight),
            backgroundColor: "#050809",
            render: { antialias: false, pixelArt: true },
            scale: { mode: Phaser.Scale.RESIZE, width: Math.max(320, stage.clientWidth), height: Math.max(300, stage.clientHeight) },
            scene: [ArenaScene]
        });
    }

    let latestState = null;
    function scheduleReconnect(closeEvent) {
        if (leaving) return;
        if (closeEvent.code === 4002) return location.assign("/lobby");
        if (closeEvent.code === 4401) return location.assign("/login");
        if (closeEvent.code === 4403 || closeEvent.code === 4409) return location.assign("/lobby");
        if (closeEvent.code === 4001) {
            connectionStatus.textContent = "OPEN IN ANOTHER TAB";
            message.textContent = "This match is connected in another tab.";
            return;
        }
        connectionStatus.textContent = "RECONNECTING";
        if (matchStatus !== "finished") message.textContent = "Connection interrupted. Reconnecting within the 30-second grace period…";
        if (reconnectTimer) return;
        const delay = Math.min(250 * (2 ** reconnectAttempt), 2000);
        reconnectAttempt += 1;
        reconnectTimer = window.setTimeout(() => {
            reconnectTimer = null;
            connectSocket();
        }, delay);
    }

    function connectSocket() {
        if (leaving) return;
        const connection = new WebSocket(`${socketProtocol}//${location.host}/ws/game?roomName=${encodeURIComponent(roomName)}`);
        socket = connection;
        connection.addEventListener("open", () => {
            if (connection !== socket) return;
            socketOpenedAt = Date.now();
            connectionStatus.textContent = "SYNCING";
            heading.textContent = "Connecting";
            message.textContent = "Authenticated WebSocket connected. Waiting for live match state.";
        });
        connection.addEventListener("message", event => {
            if (connection !== socket) return;
            let data;
            try { data = JSON.parse(event.data); } catch { return; }
            if (data.type === "state") {
                lastStateAt = Date.now();
                reconnectAttempt = 0;
                latestState = data;
                matchStatus = data.status;
                playerList = data.players;
                connectionStatus.textContent = `LIVE · #${data.sequence ?? "—"}`;
                renderHud(data);
                try {
                    if (data.map && !phaser) startPhaser(data.map);
                    if (scene) scene.applyState(data);
                } catch (error) {
                    if (scene) scene.reportRenderError(error);
                    else {
                        console.error("Lights Out Phaser initialization failed", error);
                        connectionStatus.textContent = `RENDER ERROR · #${data.sequence ?? "—"}`;
                        message.textContent = `The live socket is connected, but Phaser could not start: ${error.message || error}`;
                    }
                }
        } else if (data.type === "return") {
                location.assign("/lobby");
            }
        });
        connection.addEventListener("close", event => {
            if (connection === socket) scheduleReconnect(event);
        });
        connection.addEventListener("error", () => {
            if (connection === socket) connectionStatus.textContent = "CONNECTION ERROR";
        });
    }

    connectSocket();
    window.setInterval(() => {
        const lastPacketAt = lastStateAt || socketOpenedAt;
        if (socket?.readyState === WebSocket.OPEN && (matchStatus === "playing" || matchStatus === "connecting") && lastPacketAt && Date.now() - lastPacketAt > 2000) {
            connectionStatus.textContent = "STATE STREAM STALLED";
            socket.close(4000, "State stream stalled");
        }
    }, 1000);
    leave.addEventListener("click", () => {
        leaving = true;
        if (reconnectTimer) window.clearTimeout(reconnectTimer);
        leave.disabled = true;
        message.textContent = "Leaving match…";
        if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "leave" }));
        else location.assign("/lobby");
    });
})();
