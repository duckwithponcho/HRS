(() => {
    const { roomName, username } = document.body.dataset;
    const isSpectator = document.body.dataset.spectator === "true";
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
    const socketProtocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${socketProtocol}//${location.host}/ws/game?roomName=${encodeURIComponent(roomName)}`);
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
                this.shots = [];
                this.flashlightOn = false;
                this.lastInputAt = 0;
                this.lastState = null;
                this.lastFullMap = null;
                this.visibleTiles = new Set();
            }

            create() {
                scene = this;
                this.mapGraphics = this.add.graphics();
                this.effectGraphics = this.add.graphics().setDepth(5);
                this.drawMap();
                this.cameras.main.setBounds(0, 0, matchMap.width * matchMap.tile_size, matchMap.height * matchMap.tile_size);
                this.keys = this.input.keyboard.addKeys("W,A,S,D");
                this.input.mouse.disableContextMenu();
                this.input.on("pointerdown", pointer => this.handlePointer(pointer));
                this.scale.on(Phaser.Scale.Events.RESIZE, () => this.resizeOverlay());
                this.overlay = document.createElement("canvas");
                this.overlay.className = "lighting-overlay";
                stage.append(this.overlay);
                this.overlayContext = this.overlay.getContext("2d");
                this.resizeOverlay();
                this.applyState(latestState);
            }

            drawMap() {
                const size = matchMap.tile_size;
                const graphics = this.mapGraphics;
                graphics.fillStyle(0x0b1012, 1);
                graphics.fillRect(0, 0, matchMap.width * size, matchMap.height * size);
                for (let y = 0; y < matchMap.height; y += 1) {
                    const row = matchMap.tiles[y];
                    for (let x = 0; x < matchMap.width; x += 1) {
                        if (row[x] !== ".") continue;
                        graphics.fillStyle(0x273033, 1);
                        graphics.fillRect(x * size, y * size, size, size);
                        graphics.lineStyle(1, 0x303a3d, 0.28);
                        graphics.strokeRect(x * size, y * size, size, size);
                    }
                }
                for (const room of matchMap.rooms || []) {
                    graphics.lineStyle(2, 0x657276, 0.65);
                    graphics.strokeRect(room.x * size + 1, room.y * size + 1, room.width * size - 2, room.height * size - 2);
                }
            }

            resizeOverlay() {
                if (!this.overlay || !this.overlayContext) return;
                const rect = stage.getBoundingClientRect();
                const ratio = window.devicePixelRatio || 1;
                this.overlay.width = Math.max(1, Math.round(rect.width * ratio));
                this.overlay.height = Math.max(1, Math.round(rect.height * ratio));
                this.overlayContext.setTransform(ratio, 0, 0, ratio, 0, 0);
            }

            applyState(data) {
                if (!data || !data.players) return;
                this.lastState = data;
                playerList = data.players;
                for (const player of playerList) {
                    let entity = this.entities.get(player.name);
                    if (!entity) {
                        const color = player.name === username ? 0xd8ff76 : player.alive ? 0xe5e9e7 : 0x687276;
                        const dot = this.add.circle(player.x, player.y, 10, color).setDepth(10);
                        dot.setStrokeStyle(2, 0x101416, 1);
                        const label = this.add.text(player.x, player.y - 20, player.name, {
                            fontFamily: "system-ui, sans-serif", fontSize: "12px", color: "#e8edf0",
                            stroke: "#080b0d", strokeThickness: 3
                        }).setOrigin(0.5, 1).setDepth(11);
                        entity = { dot, label, x: player.x, y: player.y, targetX: player.x, targetY: player.y };
                        this.entities.set(player.name, entity);
                    }
                    entity.targetX = player.x;
                    entity.targetY = player.y;
                    entity.dot.setFillStyle(player.name === username ? 0xd8ff76 : player.alive ? 0xe5e9e7 : 0x687276);
                    entity.label.setText(player.name);
                }
                this.flashlightOn = this.self()?.flashlightOn || false;
                this.refreshCameraMode();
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
                        camera.startFollow(entity.dot, false, 0.18, 0.18);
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
                return [
                    ["w", this.keys.W], ["a", this.keys.A], ["s", this.keys.S], ["d", this.keys.D]
                ].filter(([, key]) => key.isDown).map(([name]) => name);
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

            receiveShot(shot) {
                this.shots.push({ ...shot, expiresAt: performance.now() + 180 });
                this.renderShots();
                this.renderLighting();
            }

            renderShots() {
                this.effectGraphics.clear();
                const now = performance.now();
                this.shots = this.shots.filter(shot => shot.expiresAt > now);
                for (const shot of this.shots) {
                    this.effectGraphics.lineStyle(9, 0xf4f5be, 0.18);
                    this.effectGraphics.lineBetween(shot.x1, shot.y1, shot.x2, shot.y2);
                    this.effectGraphics.lineStyle(2, 0xf5ffbe, 0.9);
                    this.effectGraphics.lineBetween(shot.x1, shot.y1, shot.x2, shot.y2);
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
                ctx.clearRect(0, 0, width, height);
                if (this.isFullMap()) {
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
                const fromX = Math.floor(me.x / size), fromY = Math.floor(me.y / size);
                const visible = new Set();
                const maxDistance = this.flashlightOn ? FLASHLIGHT_RANGE_TILES : 1.4;
                const aimPoint = this.cameras.main.getWorldPoint(this.input.activePointer.x, this.input.activePointer.y);
                const flashlightAngle = Math.atan2(aimPoint.y - me.y, aimPoint.x - me.x);
                const cone = Math.PI * FLASHLIGHT_CONE_DEGREES / 180;
                const radius = Math.ceil(maxDistance);
                const shots = this.shots.filter(shot => shot.expiresAt > performance.now());
                for (let y = Math.max(0, fromY - radius); y <= Math.min(matchMap.height - 1, fromY + radius); y += 1) {
                    for (let x = Math.max(0, fromX - radius); x <= Math.min(matchMap.width - 1, fromX + radius); x += 1) {
                        const wx = (x + 0.5) * size, wy = (y + 0.5) * size;
                        const dx = wx - me.x, dy = wy - me.y;
                        const distance = Math.hypot(dx, dy) / size;
                        let lit = distance <= 1.4;
                        if (!lit && this.flashlightOn && distance <= FLASHLIGHT_RANGE_TILES) {
                            const angle = Math.atan2(dy, dx);
                            const delta = Math.atan2(Math.sin(angle - flashlightAngle), Math.cos(angle - flashlightAngle));
                            lit = Math.abs(delta) <= cone;
                        }
                        if (!lit) {
                            lit = shots.some(shot => this.lineDistance(wx, wy, shot.x1, shot.y1, shot.x2, shot.y2) <= size * 0.8);
                        }
                        if (lit && this.tileLineClear(fromX, fromY, x, y)) visible.add(`${x},${y}`);
                    }
                }
                ctx.globalCompositeOperation = "destination-out";
                const camera = this.cameras.main;
                ctx.setTransform(ratio * camera.zoom, 0, 0, ratio * camera.zoom, -ratio * camera.scrollX * camera.zoom, -ratio * camera.scrollY * camera.zoom);
                for (const tile of visible) {
                    const [x, y] = tile.split(",").map(Number);
                    ctx.fillRect(x * size, y * size, size + 0.5, size + 0.5);
                }
                ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
                ctx.globalCompositeOperation = "source-over";
                this.visibleTiles = visible;
                const zoom = camera.zoom;
                const screenX = (me.x - camera.scrollX) * zoom;
                const screenY = (me.y - camera.scrollY) * zoom;
                const auraRadius = size * 1.35 * zoom;
                ctx.save();
                ctx.beginPath();
                for (const tile of visible) {
                    const [x, y] = tile.split(",").map(Number);
                    const tileX = (x * size - camera.scrollX) * zoom;
                    const tileY = (y * size - camera.scrollY) * zoom;
                    ctx.rect(tileX, tileY, size * zoom + 0.5, size * zoom + 0.5);
                }
                ctx.clip();
                const aura = ctx.createRadialGradient(screenX, screenY, 1, screenX, screenY, auraRadius);
                aura.addColorStop(0, "rgba(216, 255, 118, 0.24)");
                aura.addColorStop(0.45, "rgba(175, 226, 143, 0.12)");
                aura.addColorStop(1, "rgba(104, 183, 171, 0)");
                ctx.fillStyle = aura;
                ctx.fillRect(screenX - auraRadius, screenY - auraRadius, auraRadius * 2, auraRadius * 2);
                ctx.restore();
                for (const [name, entity] of this.entities) {
                    const player = playerList.find(candidate => candidate.name === name);
                    const own = name === username;
                    const tile = `${Math.floor((player?.x || 0) / size)},${Math.floor((player?.y || 0) / size)}`;
                    const show = own || visible.has(tile);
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
                    if (player) entity.dot.setFillStyle(name === username ? 0xd8ff76 : player.alive ? 0xe5e9e7 : 0x687276);
                }
                if (time - this.lastInputAt > 50) {
                    this.lastInputAt = time;
                    this.sendInput();
                }
                this.renderShots();
                this.renderLighting();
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
    socket.addEventListener("open", () => {
        heading.textContent = "Connecting";
        message.textContent = "Authenticated WebSocket connected. Loading the frozen map.";
    });
    socket.addEventListener("message", event => {
        let data;
        try { data = JSON.parse(event.data); } catch { return; }
        if (data.type === "state") {
            latestState = data;
            matchStatus = data.status;
            playerList = data.players;
            if (data.map && !phaser) startPhaser(data.map);
            if (scene) scene.applyState(data);
            renderHud(data);
        } else if (data.type === "shot") {
            if (scene) scene.receiveShot(data);
        } else if (data.type === "return") {
            location.assign("/lobby");
        }
    });
    socket.addEventListener("close", event => {
        if (leaving || event.code === 4002) location.assign("/lobby");
        else if (event.code === 4401) location.assign("/login");
        else if (event.code === 4403) location.assign("/lobby");
        else if (matchStatus !== "finished") message.textContent = "Connection dropped. Refresh to reconnect within 30 seconds.";
    });
    leave.addEventListener("click", () => {
        leaving = true;
        leave.disabled = true;
        message.textContent = "Leaving match…";
        if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "leave" }));
        else location.assign("/lobby");
    });
})();
