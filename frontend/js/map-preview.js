(() => {
    const palette = ["#d8ff76", "#77d6c7", "#ff8f70", "#a9a6ff", "#f2d45c", "#e9f2f2", "#89b8ff", "#f1a4d1", "#8be28b", "#ffb55c"];

    window.drawDungeonMapPreview = (canvas, map, players = []) => {
        if (!canvas || !map || !Array.isArray(map.tiles)) return;
        const ctx = canvas.getContext("2d");
        const width = map.width;
        const height = map.height;
        const tileSize = 10;
        canvas.width = width * tileSize;
        canvas.height = height * tileSize;
        ctx.fillStyle = "#111";
        ctx.fillRect(0, 0, canvas.width, canvas.height);

        const rooms = map.rooms || [];
        for (let y = 0; y < height; y += 1) {
            const row = map.tiles[y];
            for (let x = 0; x < width; x += 1) {
                if (row[x] !== ".") continue;
                const inRoom = rooms.some(room =>
                    x >= room.x && x < room.x + room.width && y >= room.y && y < room.y + room.height
                );
                ctx.fillStyle = inRoom ? "#273033" : "#1c2427";
                ctx.fillRect(x * tileSize, y * tileSize, tileSize, tileSize);
                ctx.strokeStyle = "rgba(145, 165, 171, 0.12)";
                ctx.strokeRect(x * tileSize, y * tileSize, tileSize, tileSize);
            }
        }

        rooms.forEach(room => {
            ctx.strokeStyle = "#58676b";
            ctx.lineWidth = 2;
            ctx.strokeRect(room.x * tileSize + 1, room.y * tileSize + 1, room.width * tileSize - 2, room.height * tileSize - 2);
        });

        let markers = map.player_spawns || [];
        if (!markers.length) {
            const spawnPoints = map.spawn_points || [];
            const count = players.length || Math.min(map.max_player_count || 0, spawnPoints.length);
            markers = spawnPoints.slice(0, count).map((spawn, index) => ({
                ...spawn,
                player: players[index] || `Spawn ${index + 1}`
            }));
        }
        markers.forEach((marker, index) => {
            const centerX = (marker.x + 0.5) * tileSize;
            const centerY = (marker.y + 0.5) * tileSize;
            ctx.beginPath();
            ctx.fillStyle = palette[index % palette.length];
            ctx.arc(centerX, centerY, 3.2, 0, Math.PI * 2);
            ctx.fill();
            ctx.strokeStyle = "#080b0d";
            ctx.lineWidth = 1;
            ctx.stroke();
            ctx.fillStyle = "#080b0d";
            ctx.font = "bold 7px Arial";
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillText(String(index + 1), centerX, centerY);
        });

        const summary = document.getElementById("map-preview-summary");
        if (summary) {
            summary.textContent = `${map.width} × ${map.height} tiles · ${map.room_count} rooms · seed ${map.seed} · 32 px/tile`;
        }
    };
})();
