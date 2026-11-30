(() => {
    const { roomName, username } = document.body.dataset;
    const isSpectator = document.body.dataset.spectator === "true";
    const heading = document.getElementById("match-heading");
    const message = document.getElementById("match-message");
    const playersEl = document.getElementById("players");
    const controls = document.getElementById("hit-controls");
    const mapCanvas = document.getElementById("match-map-preview");
    const leave = document.getElementById("leave-match");
    const socketProtocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${socketProtocol}//${location.host}/ws/game?roomName=${encodeURIComponent(roomName)}`);
    let self = null;
    let status = "connecting";
    let playerList = [];
    let leaving = false;

    function render() {
        const me = playerList.find(player => player.name === username);
        self = me;
        playersEl.replaceChildren(...playerList.map(player => {
            const card = document.createElement("article");
            card.className = `player-card${player.alive ? "" : " is-dead"}`;
            const name = document.createElement("span");
            name.className = "player-name";
            name.textContent = player.name + (player.name === username ? " (you)" : "");
            const lives = document.createElement("span");
            lives.className = "lives";
            lives.textContent = `${"♥ ".repeat(player.lives)}${player.alive ? "" : "ELIMINATED"}`;
            card.append(name, lives);
            return card;
        }));
        controls.replaceChildren();
        if (!isSpectator && status === "playing" && self?.alive) {
            playerList.filter(p => p.alive && p.name !== username).forEach(player => {
                const button = document.createElement("button");
                button.className = "hit-button";
                button.textContent = `HIT ${player.name}`;
                button.addEventListener("click", () => socket.send(JSON.stringify({ type: "hit", target: player.name })));
                controls.append(button);
            });
        }
        const mayLeave = ["waiting", "playing", "finished"].includes(status);
        leave.style.display = mayLeave ? "inline-block" : "none";
    }

    socket.addEventListener("open", () => { heading.textContent = "Joining match"; message.textContent = "Waiting for every room member to connect."; });
    socket.addEventListener("message", event => {
        const data = JSON.parse(event.data);
        if (data.type === "waiting") {
            status = "waiting";
            playerList = data.players;
            heading.textContent = "Lobby ready";
            message.textContent = `Waiting for every player to connect (${playerList.length}/10).`;
            if (data.map) window.drawDungeonMapPreview(mapCanvas, data.map, playerList);
        } else if (data.type === "state") {
            status = data.status;
            playerList = data.players;
            if (data.map) window.drawDungeonMapPreview(mapCanvas, data.map, playerList);
            const current = playerList.find(player => player.name === username);
            if (status === "playing") {
                heading.textContent = isSpectator ? "Watching game" : "Fight!";
                message.textContent = isSpectator
                    ? "You are watching as a spectator. View the map and player list."
                    : current && !current.alive
                        ? "You are eliminated. Watch the match or leave."
                        : "Choose a player to hit. Each player can take three hits.";
            } else if (status === "finished") {
                heading.textContent = data.winner ? `${data.winner} wins!` : "Match over";
                message.textContent = isSpectator ? "The match is over. Leave to return to the lobby." : "The match is over. Leave to return to the lobby.";
            }
        } else if (data.type === "return") {
            location.assign("/lobby");
            return;
        }
        render();
    });
    socket.addEventListener("close", event => {
        if (leaving) location.assign("/lobby");
        else if (event.code === 4401) location.assign("/login");
        else if (event.code === 4002 || event.code === 4403) location.assign("/lobby");
        else if (event.code === 4409) { heading.textContent = "Lobby unavailable"; message.textContent = "This lobby has started, is full, or you are already connected."; }
        else if (status !== "finished") message.textContent = "Connection ended. Reload to reconnect.";
    });
    leave.addEventListener("click", () => {
        leaving = true;
        if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "leave" }));
        else location.assign("/lobby");
        leave.disabled = true;
        message.textContent = "Leaving match…";
    });
})();
