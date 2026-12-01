(() => {
    const grid = document.getElementById("roomsGrid");
    if (!grid) return;

    const username = document.body.dataset.lobbyUsername;
    const mapCache = new Map();
    let currentSignature = null;
    let updating = false;

    function addAction(card, label, url, roomName, disabled = false) {
        const button = document.createElement("button");
        button.className = "room-action";
        button.type = disabled ? "button" : "submit";
        button.textContent = label;
        button.disabled = disabled;

        if (!disabled) {
            const form = document.createElement("form");
            form.action = url;
            form.method = "GET";
            const input = document.createElement("input");
            input.type = "hidden";
            input.name = "roomName";
            input.value = roomName;
            form.append(input, button);
            card.append(form);
        } else {
            card.append(button);
        }
    }

    function drawPreview(canvas, players) {
        const key = `${canvas.dataset.seed}:${canvas.dataset.maxPlayerCount}`;
        if (mapCache.has(key)) {
            window.drawDungeonMapPreview(canvas, mapCache.get(key), players);
            return;
        }
        const params = new URLSearchParams({ seed: canvas.dataset.seed, maxPlayerCount: canvas.dataset.maxPlayerCount });
        fetch(`/api/map/preview?${params}`, { cache: "no-store" })
            .then(response => {
                if (!response.ok) throw new Error("Preview unavailable");
                return response.json();
            })
            .then(map => {
                mapCache.set(key, map);
                if (canvas.isConnected) window.drawDungeonMapPreview(canvas, map, players);
            })
            .catch(() => {
                if (!canvas.isConnected) return;
                canvas.replaceWith(Object.assign(document.createElement("p"), {
                    className: "map-preview-error",
                    textContent: "Map preview unavailable"
                }));
            });
    }

    function render(rooms) {
        grid.replaceChildren();
        if (!rooms.length) {
            const empty = document.createElement("p");
            empty.textContent = "No active rooms available. Create one to get started!";
            grid.append(empty);
            return;
        }

        rooms.forEach(room => {
            const card = document.createElement("div");
            card.className = "room-card";

            const status = document.createElement("div");
            status.className = `room-status ${room.gameStarted ? "started" : "waiting"}`;
            status.textContent = room.gameStarted ? "Game started" : "Waiting for players...";

            const canvas = document.createElement("canvas");
            canvas.className = "lobby-map-preview";
            canvas.dataset.seed = room.mapSeed;
            canvas.dataset.maxPlayerCount = room.maxPlayerCount;
            canvas.setAttribute("aria-label", `Map preview for ${room.roomName}`);

            const title = document.createElement("h3");
            title.textContent = room.roomName;
            const count = document.createElement("p");
            count.className = "player-count";
            count.textContent = `${room.players.length}/${room.maxPlayerCount} Players · Seed ${room.mapSeed}`;

            card.append(status, canvas, title, count);
            if (username && room.gameStarted) {
                if (room.matchStatus === "finished") addAction(card, "MATCH OVER", "", room.roomName, true);
                else addAction(card, "WATCH GAME", "/game", room.roomName);
            } else if (username && room.players.includes(username)) {
                addAction(card, "OPEN ROOM", "/your-room", room.roomName);
            } else if (username && room.players.length < room.maxPlayerCount) {
                const form = document.createElement("form");
                form.action = "/join-room";
                form.method = "POST";
                form.className = "join-room-form";
                const input = document.createElement("input");
                input.type = "hidden";
                input.name = "roomName";
                input.value = room.roomName;
                const button = document.createElement("button");
                button.className = "room-action";
                button.type = "submit";
                button.textContent = "JOIN ROOM";
                form.append(input, button);
                card.append(form);
            }
            grid.append(card);
            drawPreview(canvas, room.players);
        });
    }

    async function refreshRooms() {
        if (updating) return;
        updating = true;
        try {
            const response = await fetch("/api/lobby/rooms", { cache: "no-store" });
            if (!response.ok) return;
            const data = await response.json();
            const signature = JSON.stringify(data.rooms);
            if (signature !== currentSignature) {
                currentSignature = signature;
                render(data.rooms);
            }
        } catch {
            // Keep the last rendered lobby if a refresh fails.
        } finally {
            updating = false;
        }
    }
    // Join forms (server-rendered and JS-rendered) are sent with fetch so the
// XSRF header can be attached. One listener on the grid covers both.
grid.addEventListener("submit", async event => {
    const form = event.target.closest(".join-room-form");
    if (!form) return;
    event.preventDefault();
    const button = form.querySelector("button");
    if (button) button.disabled = true;
    try {
        const token = await initializeXsrfToken(); // defined in auth.js
        const response = await fetch(form.action, {
            method: "POST",
            headers: { "X-XSRF-Token": token },
            body: new FormData(form)
        });
        if (response.redirected) {
            window.location.href = response.url;
            return;
        }
        const result = await response.json().catch(() => ({}));
        window.alert(result.detail || "Could not join this room.");
    } catch (error) {
        window.alert(error.message || "Could not join this room.");
    }
    if (button) button.disabled = false;
    refreshRooms();
});
    refreshRooms();
    window.setInterval(refreshRooms, 5000);
})();
