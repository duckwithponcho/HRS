(() => {
    document.querySelectorAll(".lobby-map-preview").forEach(async canvas => {
        try {
            const params = new URLSearchParams({
                seed: canvas.dataset.seed,
                maxPlayerCount: canvas.dataset.maxPlayerCount
            });
            const response = await fetch(`/api/map/preview?${params}`);
            if (!response.ok) throw new Error("Preview unavailable");
            const map = await response.json();
            window.drawDungeonMapPreview(canvas, map);
        } catch {
            canvas.replaceWith(Object.assign(document.createElement("p"), {
                className: "map-preview-error",
                textContent: "Map preview unavailable"
            }));
        }
    });
})();
