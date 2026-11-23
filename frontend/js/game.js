(() => {
    const { lobbyId, username } = document.body.dataset;
    const heading = document.getElementById("match-heading");
    const message = document.getElementById("match-message");
    const playersEl = document.getElementById("players");
    const controls = document.getElementById("hit-controls");
    const leave = document.getElementById("leave-match");
    const socketProtocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${socketProtocol}//${location.host}/ws/game/${encodeURIComponent(lobbyId)}`);
    let self = null;
    let status = "connecting";
    let playerList = [];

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
        if (status === "playing" && self?.alive) {
            playerList.filter(p => p.alive && p.name !== username).forEach(player => {
                const button = document.createElement("button");
                button.className = "hit-button";
                button.textContent = `HIT ${player.name}`;
                button.addEventListener("click", () => socket.send(JSON.stringify({ type: "hit", target: player.name })));
                controls.append(button);
            });
        }
        const mayLeave = status === "finished" || (status === "playing" && !self?.alive);
        leave.style.display = mayLeave ? "inline-block" : "none";
    }

    socket.addEventListener("open", () => { heading.textContent = "Waiting for the host"; message.textContent = "The match begins when the host starts the lobby."; });
    socket.addEventListener("message", event => {
        const data = JSON.parse(event.data);
        if (data.type === "waiting") {
            status = "waiting";
            playerList = data.players;
            heading.textContent = "Lobby ready";
            message.textContent = `Waiting for ${data.host} to start (${playerList.length}/10 players).`;
        } else if (data.type === "state") {
            status = data.status;
            playerList = data.players;
            const current = playerList.find(player => player.name === username);
            if (status === "playing") {
                heading.textContent = "Fight!";
                message.textContent = current && !current.alive ? "You are eliminated. Watch the match or leave." : "Choose a player to hit. Each player can take three hits.";
            } else if (status === "finished") {
                heading.textContent = data.winner ? `${data.winner} wins!` : "Match over";
                message.textContent = "The match is over. Leave to return to the homepage.";
            }
        } else if (data.type === "return") {
            location.assign("/");
            return;
        }
        render();
    });
    socket.addEventListener("close", event => {
        if (event.code === 4401) location.assign("/login");
        else if (event.code === 4409) { heading.textContent = "Lobby unavailable"; message.textContent = "This lobby has started, is full, or you are already connected."; }
        else if (status !== "finished") message.textContent = "Connection ended. Reload to reconnect.";
    });
    leave.addEventListener("click", () => {
        if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "leave" }));
        leave.disabled = true;
        message.textContent = "Leaving match…";
    });
})();
