(() => {
    const view = document.getElementById("room-view");
    if (!view) return;

    const roomName = view.dataset.roomName;
    const username = document.body.dataset.roomUsername;
    const playerList = document.querySelector(".player-list");
    const message = document.getElementById("room-message");
    const seedInput = document.getElementById("room-map-seed");
    const hostControls = document.getElementById("host-map-controls");
    const mapCanvas = document.getElementById("map-preview");
    const start = document.getElementById("start-match");
    const leave = document.getElementById("leave-room");
    const roundDuration = document.getElementById("round-duration-seconds");
    const respawnDelay = document.getElementById("respawn-delay-seconds");
    let leavingForGame = false;

    function readXsrfCookie() {
        const token = document.cookie.match(/(?:^|; )xsrf_token=([^;]*)/);
        return token ? decodeURIComponent(token[1]) : null;
    }

    async function xsrfToken() {
        let token = readXsrfCookie();
        if (!token) {
            const response = await fetch("/csrf", { cache: "no-store" });
            if (!response.ok) throw new Error("Could not get a security token.");
            token = readXsrfCookie();
        }
        if (!token) throw new Error("Could not get a security token.");
        return token;
    }

    async function postJson(url, body) {
        const token = await xsrfToken();
        const response = await fetch(url, {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-XSRF-Token": token },
            body: JSON.stringify(body)
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || "Request failed.");
        return result;
    }

    async function refresh() {
        try {
            const params = new URLSearchParams({ roomName });
            const response = await fetch(`/api/room/status?${params}`);
            const room = await response.json();
            if (!response.ok) throw new Error(room.detail || "Unable to load room.");

            playerList.replaceChildren(...room.players.map((name, index) => {
                const item = document.createElement("li");
                item.textContent = `${name}${index === 0 ? " (host)" : ""}`;
                return item;
            }));
            if (document.activeElement !== seedInput) seedInput.value = room.mapSeed;
            if (document.activeElement !== roundDuration) roundDuration.value = room.roundDurationSeconds;
            if (document.activeElement !== respawnDelay) respawnDelay.value = room.respawnDelaySeconds;
            window.drawDungeonMapPreview(mapCanvas, room.mapLayout, room.players);
            message.textContent = `${room.players.length}/${room.maxPlayerCount} players · seed ${room.mapSeed} · ${room.host} is host · ${room.roundDurationSeconds || "no limit"} sec round · ${room.respawnDelaySeconds} sec respawn.`;

            hostControls.hidden = !room.currentUserIsHost;
            start.hidden = !room.currentUserIsHost;
            start.disabled = room.players.length < 2 || room.players.length > room.maxPlayerCount;
            if (room.gameStarted && !leavingForGame) {
                leavingForGame = true;
                location.assign(`/game?${params}`);
            }
        } catch (error) {
            message.textContent = error.message;
        }
    }

    document.getElementById("save-map-seed").addEventListener("click", async () => {
        const seed = seedInput.value;
        if (!/^[0-9]+$/.test(seed) || Number(seed) > 2_147_483_647) {
            message.textContent = "Enter a seed from 0 to 2147483647.";
            return;
        }
        try {
            await postJson("/api/room/map-seed", {
                roomName,
                mapSeed: seed,
                maxPlayerCount: view.dataset.maxPlayerCount
            });
            await refresh();
        } catch (error) {
            message.textContent = error.message;
        }
    });

    document.getElementById("save-match-settings").addEventListener("click", async () => {
        if (!/^[0-9]+$/.test(roundDuration.value) || Number(roundDuration.value) > 180) {
            message.textContent = "Round duration must be an integer from 0 to 180 seconds.";
            return;
        }
        if (!/^[0-9]+$/.test(respawnDelay.value) || Number(respawnDelay.value) > 5) {
            message.textContent = "Respawn delay must be an integer from 0 to 5 seconds.";
            return;
        }
        try {
            const settings = await postJson("/api/room/settings", {
                roomName,
                roundDurationSeconds: roundDuration.value,
                respawnDelaySeconds: respawnDelay.value
            });
            roundDuration.value = settings.roundDurationSeconds;
            respawnDelay.value = settings.respawnDelaySeconds;
            message.textContent = "Match settings saved.";
        } catch (error) {
            message.textContent = error.message;
        }
    });

    start.addEventListener("click", async () => {
        start.disabled = true;
        message.textContent = "Freezing the map and starting the match…";
        try {
            await postJson("/api/room/start", { roomName });
            await refresh();
        } catch (error) {
            message.textContent = error.message;
            start.disabled = false;
        }
    });

    leave.addEventListener("click", async () => {
        leave.disabled = true;
        try {
            await postJson("/api/room/leave", { roomName });
            location.assign("/lobby");
        } catch (error) {
            message.textContent = error.message;
            leave.disabled = false;
        }
    });

    refresh();
    window.setInterval(refresh, 1500);
})();
