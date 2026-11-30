"""Deterministic room-and-corridor map generation for Lights Out."""

from collections import deque
from functools import lru_cache
import random

MAP_WIDTH = 80
MAP_HEIGHT = 60
TILE_SIZE = 32
MIN_MAX_PLAYER_COUNT = 2
MAX_PLAYERS = 10
MAX_SEED = 2_147_483_647
MAX_LAYOUT_ATTEMPTS = 32
ROOM_ATTEMPTS_PER_ROOM = 200


def validate_map_inputs(seed, max_player_count):
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= MAX_SEED:
        raise ValueError(f"Seed must be an integer from 0 to {MAX_SEED}.")
    if isinstance(max_player_count, bool) or not isinstance(max_player_count, int) or not MIN_MAX_PLAYER_COUNT <= max_player_count <= MAX_PLAYERS:
        raise ValueError("Maximum player count must be an integer from 2 to 10.")


@lru_cache(maxsize=256)
def generate_map(seed, max_player_count):
    """Return a validated layout, deterministic for (seed, max_player_count)."""
    validate_map_inputs(seed, max_player_count)
    room_count = min(20, 2 * max_player_count + 4)
    retry_random = random.Random(seed)

    for attempt in range(MAX_LAYOUT_ATTEMPTS):
        rng = random.Random(retry_random.getrandbits(64))
        rooms = _place_rooms(rng, room_count)
        if rooms is None:
            continue

        tree_edges = _minimum_spanning_tree(rooms, rng)
        tree_set = {tuple(sorted(edge)) for edge in tree_edges}
        extra_candidates = [
            (left, right)
            for left in range(room_count)
            for right in range(left + 1, room_count)
            if (left, right) not in tree_set
        ]
        extra_count = min(len(extra_candidates), max(1, room_count // 6))
        extra_edges = rng.sample(extra_candidates, extra_count) if extra_count else []
        connections = tree_edges + extra_edges

        tiles = [["#"] * MAP_WIDTH for _ in range(MAP_HEIGHT)]
        for room in rooms:
            for y in range(room["y"], room["y"] + room["height"]):
                for x in range(room["x"], room["x"] + room["width"]):
                    tiles[y][x] = "."

        for left, right in connections:
            _carve_corridor(tiles, rooms[left]["spawn"], rooms[right]["spawn"], rng.choice((True, False)))

        spawn_points = [
            {"room_id": room["id"], "x": room["spawn"][0], "y": room["spawn"][1]}
            for room in rooms
        ]
        if not _validate_layout(tiles, rooms, spawn_points):
            continue

        return {
            "generator_version": 2,
            "seed": seed,
            "max_player_count": max_player_count,
            "width": MAP_WIDTH,
            "height": MAP_HEIGHT,
            "tile_size": TILE_SIZE,
            "room_count": room_count,
            "attempt": attempt + 1,
            "tiles": ["".join(row) for row in tiles],
            "rooms": rooms,
            "connections": [{"from": left, "to": right} for left, right in connections],
            "spawn_points": spawn_points,
            "player_spawns": [],
        }

    raise RuntimeError(f"Could not generate a connected map after {MAX_LAYOUT_ATTEMPTS} deterministic attempts.")


def _place_rooms(rng, room_count):
    rooms = []
    for room_id in range(room_count):
        placed = False
        for _ in range(ROOM_ATTEMPTS_PER_ROOM):
            width = rng.randint(3, 5)
            height = rng.randint(3, 5)
            x = rng.randint(1, MAP_WIDTH - width - 1)
            y = rng.randint(1, MAP_HEIGHT - height - 1)
            candidate = {"id": room_id, "x": x, "y": y, "width": width, "height": height}
            if any(_rectangles_overlap(candidate, other, padding=1) for other in rooms):
                continue
            center = (x + width // 2, y + height // 2)
            candidate["center"] = {"x": center[0], "y": center[1]}
            candidate["spawn"] = center
            rooms.append(candidate)
            placed = True
            break
        if not placed:
            return None
    return rooms


def _rectangles_overlap(left, right, padding=0):
    return (
        left["x"] < right["x"] + right["width"] + padding
        and left["x"] + left["width"] + padding > right["x"]
        and left["y"] < right["y"] + right["height"] + padding
        and left["y"] + left["height"] + padding > right["y"]
    )


def _minimum_spanning_tree(rooms, rng):
    connected = {0}
    edges = []
    while len(connected) < len(rooms):
        candidates = []
        for left in sorted(connected):
            left_center = rooms[left]["center"]
            for right in range(len(rooms)):
                if right in connected:
                    continue
                right_center = rooms[right]["center"]
                distance = abs(left_center["x"] - right_center["x"]) + abs(left_center["y"] - right_center["y"])
                candidates.append((distance, rng.random(), left, right))
        _, _, left, right = min(candidates)
        edges.append((left, right))
        connected.add(right)
    return edges


def _carve_corridor(tiles, start, end, horizontal_first):
    start_x, start_y = start
    end_x, end_y = end
    if horizontal_first:
        _carve_horizontal(tiles, start_x, end_x, start_y)
        _carve_vertical(tiles, start_y, end_y, end_x)
    else:
        _carve_vertical(tiles, start_y, end_y, start_x)
        _carve_horizontal(tiles, start_x, end_x, end_y)


def _carve_horizontal(tiles, start_x, end_x, y):
    base_y = min(y, MAP_HEIGHT - 2)
    for x in range(min(start_x, end_x), max(start_x, end_x) + 1):
        tiles[base_y][x] = "."
        tiles[base_y + 1][x] = "."


def _carve_vertical(tiles, start_y, end_y, x):
    base_x = min(x, MAP_WIDTH - 2)
    for y in range(min(start_y, end_y), max(start_y, end_y) + 1):
        tiles[y][base_x] = "."
        tiles[y][base_x + 1] = "."


def _validate_layout(tiles, rooms, spawn_points):
    height = len(tiles)
    width = len(tiles[0])
    if any(len(row) != width for row in tiles):
        return False

    for index, room in enumerate(rooms):
        if room["x"] < 0 or room["y"] < 0 or room["x"] + room["width"] > width or room["y"] + room["height"] > height:
            return False
        if any(_rectangles_overlap(room, other) for other in rooms[index + 1:]):
            return False

    if len(spawn_points) != len(rooms):
        return False
    room_by_id = {room["id"]: room for room in rooms}
    spawn_coordinates = set()
    spawn_rooms = set()
    for spawn in spawn_points:
        position = (spawn["x"], spawn["y"])
        room = room_by_id.get(spawn["room_id"])
        if room is None or spawn["room_id"] in spawn_rooms:
            return False
        if not (room["x"] <= spawn["x"] < room["x"] + room["width"] and room["y"] <= spawn["y"] < room["y"] + room["height"]):
            return False
        if position in spawn_coordinates or tiles[position[1]][position[0]] != ".":
            return False
        spawn_coordinates.add(position)
        spawn_rooms.add(spawn["room_id"])

    floor = {(x, y) for y, row in enumerate(tiles) for x, value in enumerate(row) if value == "."}
    if not floor or not spawn_coordinates:
        return False
    visited = {next(iter(spawn_coordinates))}
    queue = deque(visited)
    while queue:
        x, y = queue.popleft()
        for neighbor in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if neighbor in floor and neighbor not in visited:
                visited.add(neighbor)
                queue.append(neighbor)
    return visited == floor
