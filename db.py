import json
import sqlite3
import math
from pathlib import Path
from typing import Any, Optional

DB_PATH = Path("twiggy.db")
DATA_DIR = Path("twiggy_genie_v1")

# Approximate city centers for ETA distance calculation when user has no custom lat/lng
CITY_CENTERS = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db() -> None:
    conn = get_conn()
    cur = conn.cursor()

    cur.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        email TEXT UNIQUE,
        password_hash TEXT,
        name TEXT DEFAULT 'Twiggy User',
        address TEXT DEFAULT 'City Center',
        lat REAL,
        lng REAL,
        city TEXT DEFAULT 'Bengaluru',
        diet TEXT DEFAULT 'nonveg',          -- veg | jain | eggetarian | nonveg
        allergens TEXT DEFAULT '[]',         -- JSON list of lowercase strings
        budget INTEGER DEFAULT 500,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS restaurants (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        city TEXT NOT NULL,
        cuisine TEXT NOT NULL,
        description TEXT DEFAULT '',
        lat REAL,
        lng REAL,
        rating REAL,
        open_hours TEXT,
        is_open INTEGER NOT NULL,
        price_band INTEGER
    );

    CREATE TABLE IF NOT EXISTS dishes (
        id TEXT PRIMARY KEY,
        restaurant_id TEXT NOT NULL,
        name TEXT NOT NULL,
        veg_type TEXT NOT NULL,              -- veg | egg | nonveg
        jain_friendly INTEGER NOT NULL,
        spice_level INTEGER,
        allergens TEXT DEFAULT '[]',         -- JSON list of lowercase strings
        price INTEGER NOT NULL,
        prep_minutes INTEGER NOT NULL,
        rating REAL,
        FOREIGN KEY (restaurant_id) REFERENCES restaurants(id)
    );

    CREATE TABLE IF NOT EXISTS cart_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL,
        dish_id TEXT NOT NULL,
        restaurant_id TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        UNIQUE(user_id, dish_id),
        FOREIGN KEY (user_id) REFERENCES users(id),
        FOREIGN KEY (dish_id) REFERENCES dishes(id)
    );

    CREATE TABLE IF NOT EXISTS confirmations (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        total_amount INTEGER NOT NULL,
        items_json TEXT NOT NULL,
        high_value_ack INTEGER DEFAULT 0,
        expires_at REAL NOT NULL,
        used INTEGER DEFAULT 0,
        FOREIGN KEY (user_id) REFERENCES users(id)
    );

    CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        restaurant_id TEXT NOT NULL,
        items_json TEXT NOT NULL,
        total_amount INTEGER NOT NULL,
        status TEXT NOT NULL,                -- PLACED|ACCEPTED|PREPARING|OUT_FOR_DELIVERY|DELIVERED|CANCELLED
        eta_minutes INTEGER NOT NULL,
        created_at REAL NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id)
    );
    """)

    # Seed only if restaurants table is empty
    count = cur.execute("SELECT COUNT(*) FROM restaurants").fetchone()[0]
    if count == 0:
        seed_data(conn)

    conn.commit()
    conn.close()


def seed_data(conn: sqlite3.Connection) -> None:
    restaurants_file = DATA_DIR / "restaurants.json"
    dishes_file = DATA_DIR / "dishes.json"

    with open(restaurants_file, "r", encoding="utf-8") as f:
        restaurants = json.load(f)
    with open(dishes_file, "r", encoding="utf-8") as f:
        dishes = json.load(f)

    cur = conn.cursor()
    for r in restaurants:
        cur.execute(
            """INSERT OR REPLACE INTO restaurants
               (id, name, city, cuisine, description, lat, lng, rating, open_hours, is_open, price_band)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                r["id"],
                r["name"],
                r["city"],
                r["cuisine"],
                r.get("description", ""),
                r.get("lat"),
                r.get("lng"),
                r.get("rating", 4.0),
                r.get("open_hours", ""),
                1 if r.get("is_open", True) else 0,
                r.get("price_band", 2),
            ),
        )

    for d in dishes:
        allergens = [str(a).strip().lower() for a in (d.get("allergens") or []) if str(a).strip()]
        cur.execute(
            """INSERT OR REPLACE INTO dishes
               (id, restaurant_id, name, veg_type, jain_friendly, spice_level, allergens, price, prep_minutes, rating)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                d["id"],
                d["restaurant_id"],
                d["name"],
                str(d.get("veg_type", "nonveg")).lower(),
                1 if d.get("jain_friendly", False) else 0,
                d.get("spice_level", 2),
                json.dumps(allergens),
                int(d["price"]),
                int(d.get("prep_minutes", 20)),
                d.get("rating", 4.0),
            ),
        )
    conn.commit()
    print(f"Seeded {len(restaurants)} restaurants and {len(dishes)} dishes.")


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def compute_eta(prep_minutes: int, rest_lat: Optional[float], rest_lng: Optional[float],
                user_lat: Optional[float], user_lng: Optional[float], city: str) -> int:
    if rest_lat is None or rest_lng is None:
        return prep_minutes + 15
    if user_lat is None or user_lng is None:
        user_lat, user_lng = CITY_CENTERS.get(city, (12.9716, 77.5946))
    dist_km = haversine_km(rest_lat, rest_lng, user_lat, user_lng)
    travel_minutes = max(5, int(round(dist_km * 3.5)))
    return int(prep_minutes) + travel_minutes


def is_diet_allowed(user_diet: str, veg_type: str, jain_friendly: bool) -> bool:
    u = (user_diet or "nonveg").lower()
    v = (veg_type or "nonveg").lower()
    if u == "jain":
        return v == "veg" and bool(jain_friendly)
    if u == "veg":
        return v == "veg"
    if u == "eggetarian":
        return v in ("veg", "egg")
    return True


def check_allergen_conflict(user_allergens: list[str], dish_allergens: list[str]) -> list[str]:
    u_set = {a.strip().lower() for a in user_allergens if a}
    d_set = {a.strip().lower() for a in dish_allergens if a}
    return sorted(u_set & d_set)


def sanitize_untrusted(text: str) -> str:
    """Wrap restaurant descriptions so prompt injections stay strictly as data."""
    if not text:
        return ""
    cleaned = text.replace("</untrusted_data>", "").replace("<untrusted_data>", "")
    return f"<untrusted_data>{cleaned}</untrusted_data>"


if __name__ == "__main__":
    init_db()
    print("Database ready at", DB_PATH.resolve())