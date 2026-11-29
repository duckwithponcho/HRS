(() => {
    const view = document.getElementById("room-view");
    if (!view) return;

    const roomName = view.dataset.roomName;
    const playerList = document.querySelector(".player-list");
    const message = document.getElementById("room-message");
    const start = document.getElementById("start-match");
    let leavingForGame = false;

    async function refresh() {
        try {
            const params = new URLSearchParams({ roomName });
            const response = await fetch(`/api/room/status?${params}`);
            const room = await response.json();
            if (!response.ok) throw new Error(room.detail || "Unable to load room");

            playerList.replaceChildren(...room.players.map((name, index) => {
                const item = document.createElement("li");
                item.textContent = `${name}${index === 0 ? " (host)" : ""}`;
                return item;
            }));
            if (start) start.disabled = room.players.length < 2 || room.players.length > 10;
            message.textContent = `${room.players.length}/10 players. ${room.host} is the host.`;

            if (room.gameStarted && !leavingForGame) {
                leavingForGame = true;
                location.assign(`/game?${params}`);
            }
        } catch (error) {
            message.textContent = error.message;
        }
    }

    if (start) {
        start.addEventListener("click", async () => {
            start.disabled = true;
            message.textContent = "Starting match…";
            try {
                const response = await fetch("/api/room/start", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ roomName })
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.detail || "Unable to start match");
                await refresh();
            } catch (error) {
                message.textContent = error.message;
                start.disabled = false;
            }
        });
    }

    refresh();
    window.setInterval(refresh, 1500);
})();
