(() => {
    const form = document.getElementById("create-room-form");
    if (!form) return;

    const seedInput = document.getElementById("mapSeed");
    const maxPlayerInput = document.getElementById("maxPlayerCount");
    const status = document.getElementById("map-preview-status");
    const canvas = document.getElementById("map-preview");
    const cancelButton = document.getElementById("cancel-create-room");
    let timer = null;
    let previewRequest = 0;

    cancelButton?.addEventListener("click", () => window.location.assign("/lobby"));

    function randomSeed() {
        return window.crypto.getRandomValues(new Uint32Array(1))[0] % 2_147_483_648;
    }

    async function refreshPreview() {
        const requestId = ++previewRequest;
        const seed = seedInput.value;
        if (!/^[0-9]+$/.test(seed) || Number(seed) > 2_147_483_647) {
            status.textContent = "Enter a seed from 0 to 2147483647.";
            return;
        }
        status.textContent = "Generating preview…";
        const params = new URLSearchParams({ seed, maxPlayerCount: maxPlayerInput.value });
        try {
            const response = await fetch(`/api/map/preview?${params}`);
            const map = await response.json();
            if (!response.ok) throw new Error(map.detail || "Map preview failed.");
            if (requestId !== previewRequest) return;
            window.drawDungeonMapPreview(canvas, map);
            status.textContent = `Preview ready for a ${maxPlayerInput.value}-player lobby. Keep this seed or enter another numeric seed.`;
        } catch (error) {
            if (requestId === previewRequest) status.textContent = error.message;
        }
    }

    function schedulePreview() {
        window.clearTimeout(timer);
        timer = window.setTimeout(refreshPreview, 250);
    }

    seedInput.value = randomSeed();
    seedInput.addEventListener("input", schedulePreview);
    maxPlayerInput.addEventListener("change", schedulePreview);
    refreshPreview();
})();
