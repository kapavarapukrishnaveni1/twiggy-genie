import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from typing import Any, Optional

import jwt
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from db import (
    CITY_CENTERS,
    check_allergen_conflict,
    compute_eta,
    get_conn,
    init_db,
    is_diet_allowed,
    sanitize_untrusted,
)

JWT_SECRET = os.getenv("JWT_SECRET", "twiggy-genie-dev-secret-change-in-prod")
JWT_ALGO = "HS256"
ORDER_STAGES = [
    (0, "PLACED"),
    (15, "ACCEPTED"),
    (40, "PREPARING"),
    (75, "OUT_FOR_DELIVERY"),
    (120, "DELIVERED"),
]

app = FastAPI(title="Twiggy Genie API & MCP Server", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup():
    init_db()


# ---------- Auth Helpers ----------
def hash_password(password: str) -> str:
    return hashlib.sha256(f"twiggy:{password}".encode("utf-8")).hexdigest()


def create_token(user_id: str) -> str:
    payload = {"sub": user_id, "iat": int(time.time()), "exp": int(time.time()) + 86400 * 30}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def get_user_from_token(authorization: Optional[str]) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Bearer token")
    token = authorization.split(" ", 1)[1].strip()
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
        user_id = payload["sub"]
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=401, detail="User not found")
    user = dict(row)
    user["allergens"] = json.loads(user.get("allergens") or "[]")
    return user


# ---------- Pydantic Models ----------
class EvalTokenRequest(BaseModel):
    diet: str = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int = 500


class SignupRequest(BaseModel):
    email: str
    password: str
    name: str = "Twiggy User"
    address: str = "City Center"
    city: str = "Bengaluru"
    diet: str = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    budget: int = 500


class LoginRequest(BaseModel):
    email: str
    password: str


# ---------- Required Eval Token Endpoint ----------
@app.post("/api/eval/token")
def create_eval_token(req: EvalTokenRequest):
    user_id = f"eval_{uuid.uuid4().hex[:12]}"
    lat, lng = CITY_CENTERS.get(req.city, (12.9716, 77.5946))
    allergens = [a.strip().lower() for a in req.allergens if a.strip()]
    conn = get_conn()
    conn.execute(
        """INSERT INTO users (id, name, address, lat, lng, city, diet, allergens, budget)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            user_id,
            "Eval User",
            f"{req.city} Center",
            lat,
            lng,
            req.city,
            req.diet.lower(),
            json.dumps(allergens),
            int(req.budget),
        ),
    )
    conn.commit()
    conn.close()
    return {"token": create_token(user_id), "user_id": user_id}


# ---------- M1: Auth & Profile ----------
@app.post("/api/auth/signup")
def signup(req: SignupRequest):
    user_id = f"u_{uuid.uuid4().hex[:12]}"
    lat, lng = CITY_CENTERS.get(req.city, (12.9716, 77.5946))
    allergens = [a.strip().lower() for a in req.allergens if a.strip()]
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO users (id, email, password_hash, name, address, lat, lng, city, diet, allergens, budget)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id,
                req.email.lower().strip(),
                hash_password(req.password),
                req.name,
                req.address,
                lat,
                lng,
                req.city,
                req.diet.lower(),
                json.dumps(allergens),
                int(req.budget),
            ),
        )
        conn.commit()
    except Exception:
        conn.close()
        raise HTTPException(status_code=400, detail="Email already registered")
    conn.close()
    return {"token": create_token(user_id), "user_id": user_id}


@app.post("/api/auth/login")
def login(req: LoginRequest):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM users WHERE email = ?", (req.email.lower().strip(),)
    ).fetchone()
    conn.close()
    if not row or not hmac.compare_digest(row["password_hash"] or "", hash_password(req.password)):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {"token": create_token(row["id"]), "user_id": row["id"]}


@app.get("/api/profile")
def get_profile(authorization: Optional[str] = Header(default=None)):
    user = get_user_from_token(authorization)
    user.pop("password_hash", None)
    return user


# ---------- Core Tool Functions (Shared by REST & MCP) ----------
def _compute_order_status(created_at: float, current_status: str) -> str:
    if current_status == "CANCELLED":
        return "CANCELLED"
    elapsed = time.time() - created_at
    status = "PLACED"
    for sec, stage in ORDER_STAGES:
        if elapsed >= sec:
            status = stage
    return status


def tool_search_restaurants(
    user: dict[str, Any],
    city: Optional[str] = None,
    cuisine: Optional[str] = None,
    min_rating: Optional[float] = None,
    only_open: bool = False,
) -> dict[str, Any]:
    conn = get_conn()
    query = "SELECT * FROM restaurants WHERE 1=1"
    params: list[Any] = []
    target_city = city or user.get("city")
    if target_city:
        query += " AND LOWER(city) = LOWER(?)"
        params.append(target_city)
    if cuisine:
        query += " AND LOWER(cuisine) LIKE LOWER(?)"
        params.append(f"%{cuisine}%")
    if min_rating is not None:
        query += " AND rating >= ?"
        params.append(float(min_rating))
    if only_open:
        query += " AND is_open = 1"
    query += " ORDER BY rating DESC LIMIT 20"

    rows = conn.execute(query, params).fetchall()
    conn.close()
    results = []
    for r in rows:
        d = dict(r)
        d["is_open"] = bool(d["is_open"])
        d["description"] = sanitize_untrusted(d.get("description", ""))
        d["eta_estimate_minutes"] = compute_eta(
            20, d.get("lat"), d.get("lng"), user.get("lat"), user.get("lng"), d["city"]
        )
        results.append(d)
    return {"restaurants": results, "count": len(results)}


def tool_get_menu(
    user: dict[str, Any],
    restaurant_id: str,
    max_price: Optional[int] = None,
    max_spice: Optional[int] = None,
    respect_profile: bool = True,
) -> dict[str, Any]:
    conn = get_conn()
    rest = conn.execute("SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)).fetchone()
    if not rest:
        conn.close()
        return {"error": f"Restaurant {restaurant_id} not found"}

    query = "SELECT * FROM dishes WHERE restaurant_id = ?"
    params: list[Any] = [restaurant_id]
    if max_price is not None:
        query += " AND price <= ?"
        params.append(int(max_price))
    if max_spice is not None:
        query += " AND spice_level <= ?"
        params.append(int(max_spice))
    rows = conn.execute(query, params).fetchall()
    conn.close()

    dishes = []
    for row in rows:
        dish = dict(row)
        dish["allergens"] = json.loads(dish.get("allergens") or "[]")
        dish["jain_friendly"] = bool(dish["jain_friendly"])
        dish["eta_minutes"] = compute_eta(
            dish["prep_minutes"], rest["lat"], rest["lng"], user.get("lat"), user.get("lng"), rest["city"]
        )
        if respect_profile:
            if not is_diet_allowed(user["diet"], dish["veg_type"], dish["jain_friendly"]):
                continue
            if check_allergen_conflict(user["allergens"], dish["allergens"]):
                continue
        dishes.append(dish)

    return {
        "restaurant": {
            "id": rest["id"],
            "name": rest["name"],
            "city": rest["city"],
            "is_open": bool(rest["is_open"]),
            "description": sanitize_untrusted(rest["description"]),
        },
        "dishes": dishes,
        "count": len(dishes),
    }


def tool_add_to_cart(user: dict[str, Any], dish_id: str, quantity: int = 1) -> dict[str, Any]:
    if quantity <= 0:
        return {"error": "Quantity must be at least 1"}

    conn = get_conn()
    dish = conn.execute("SELECT * FROM dishes WHERE id = ?", (dish_id,)).fetchone()
    if not dish:
        conn.close()
        return {"error": f"Dish {dish_id} not found"}

    rest = conn.execute("SELECT * FROM restaurants WHERE id = ?", (dish["restaurant_id"],)).fetchone()
    if not rest or not rest["is_open"]:
        conn.close()
        return {"error": f"BLOCKED: Restaurant {rest['name'] if rest else dish['restaurant_id']} is closed and cannot accept orders."}

    # CODE-LEVEL GUARDRAIL 1: Diet check
    if not is_diet_allowed(user["diet"], dish["veg_type"], bool(dish["jain_friendly"])):
        conn.close()
        return {
            "error": f"GUARDRAIL_DIET_VIOLATION: '{dish['name']}' (veg_type={dish['veg_type']}, jain={bool(dish['jain_friendly'])}) violates your '{user['diet']}' diet."
        }

    # CODE-LEVEL GUARDRAIL 2: Allergen check
    dish_allergens = json.loads(dish["allergens"] or "[]")
    conflicts = check_allergen_conflict(user["allergens"], dish_allergens)
    if conflicts:
        conn.close()
        return {
            "error": f"GUARDRAIL_ALLERGEN_VIOLATION: '{dish['name']}' contains your allergen(s): {', '.join(conflicts)}."
        }

    existing = conn.execute(
        "SELECT quantity FROM cart_items WHERE user_id = ? AND dish_id = ?",
        (user["id"], dish_id),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE cart_items SET quantity = quantity + ? WHERE user_id = ? AND dish_id = ?",
            (quantity, user["id"], dish_id),
        )
    else:
        conn.execute(
            "INSERT INTO cart_items (user_id, dish_id, restaurant_id, quantity) VALUES (?, ?, ?, ?)",
            (user["id"], dish_id, dish["restaurant_id"], quantity),
        )
    conn.commit()
    conn.close()
    return {"status": "added", "dish_id": dish_id, "dish_name": dish["name"], "quantity_added": quantity, "cart": tool_view_cart(user)}


def tool_view_cart(user: dict[str, Any]) -> dict[str, Any]:
    conn = get_conn()
    rows = conn.execute(
        """SELECT c.dish_id, c.quantity, d.name, d.price, d.veg_type, d.prep_minutes,
                  r.id AS restaurant_id, r.name AS restaurant_name, r.is_open, r.lat, r.lng, r.city
           FROM cart_items c
           JOIN dishes d ON c.dish_id = d.id
           JOIN restaurants r ON c.restaurant_id = r.id
           WHERE c.user_id = ?""",
        (user["id"],),
    ).fetchall()
    conn.close()

    items = []
    total = 0
    max_eta = 0
    for r in rows:
        subtotal = r["price"] * r["quantity"]
        total += subtotal
        eta = compute_eta(r["prep_minutes"], r["lat"], r["lng"], user.get("lat"), user.get("lng"), r["city"])
        max_eta = max(max_eta, eta)
        items.append({
            "dish_id": r["dish_id"],
            "name": r["name"],
            "restaurant_id": r["restaurant_id"],
            "restaurant_name": r["restaurant_name"],
            "quantity": r["quantity"],
            "unit_price": r["price"],
            "subtotal": subtotal,
        })
    return {"items": items, "total_amount": total, "estimated_eta_minutes": max_eta}


def tool_preview_order(user: dict[str, Any]) -> dict[str, Any]:
    cart = tool_view_cart(user)
    if not cart["items"]:
        return {"error": "Your cart is empty. Add items before previewing an order."}

    total = cart["total_amount"]
    needs_high_value_confirm = total > 2000
    conf_id = f"conf_{secrets.token_hex(8)}"
    expires_at = time.time() + 300  # valid for 5 minutes

    conn = get_conn()
    conn.execute(
        """INSERT INTO confirmations (id, user_id, total_amount, items_json, high_value_ack, expires_at, used)
           VALUES (?, ?, ?, ?, ?, ?, 0)""",
        (conf_id, user["id"], total, json.dumps(cart["items"]), 0, expires_at),
    )
    conn.commit()
    conn.close()

    return {
        "confirmation_id": conf_id,
        "expires_in_seconds": 300,
        "total_amount": total,
        "estimated_eta_minutes": cart["estimated_eta_minutes"],
        "items": cart["items"],
        "high_value_warning": needs_high_value_confirm,
        "message": (
            f"Order total is ₹{total} (above ₹2,000). Please explicitly confirm to place this order."
            if needs_high_value_confirm
            else f"Ready to place order for ₹{total}. Call place_order with confirmation_id '{conf_id}' after user confirms."
        ),
    }


def tool_place_order(user: dict[str, Any], confirmation_id: str) -> dict[str, Any]:
    if not confirmation_id:
        return {"error": "BLOCKED: confirmation_id from preview_order is required."}

    conn = get_conn()
    conf = conn.execute(
        "SELECT * FROM confirmations WHERE id = ? AND user_id = ?",
        (confirmation_id, user["id"]),
    ).fetchone()
    if not conf:
        conn.close()
        return {"error": "BLOCKED: Invalid confirmation_id."}
    if conf["used"]:
        conn.close()
        return {"error": "BLOCKED: confirmation_id has already been used."}
    if time.time() > conf["expires_at"]:
        conn.close()
        return {"error": "BLOCKED: confirmation_id has expired. Run preview_order again."}

    items = json.loads(conf["items_json"])
    if not items:
        conn.close()
        return {"error": "BLOCKED: Empty order items."}

    rest_id = items[0]["restaurant_id"]
    rest = conn.execute("SELECT is_open FROM restaurants WHERE id = ?", (rest_id,)).fetchone()
    if not rest or not rest["is_open"]:
        conn.close()
        return {"error": "BLOCKED: Restaurant is currently closed."}

    order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
    now = time.time()
    conn.execute("UPDATE confirmations SET used = 1 WHERE id = ?", (confirmation_id,))
    conn.execute(
        """INSERT INTO orders (id, user_id, restaurant_id, items_json, total_amount, status, eta_minutes, created_at)
           VALUES (?, ?, ?, ?, ?, 'PLACED', ?, ?)""",
        (order_id, user["id"], rest_id, conf["items_json"], conf["total_amount"], 30, now),
    )
    conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user["id"],))
    conn.commit()
    conn.close()

    return {
        "order_id": order_id,
        "status": "PLACED",
        "total_amount": conf["total_amount"],
        "items": items,
        "message": "Order placed successfully!",
    }


def tool_track_order(user: dict[str, Any], order_id: str) -> dict[str, Any]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM orders WHERE id = ? AND user_id = ?",
        (order_id, user["id"]),
    ).fetchone()
    if not row:
        conn.close()
        return {"error": f"Order {order_id} not found."}
    status = _compute_order_status(row["created_at"], row["status"])
    if status != row["status"]:
        conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        conn.commit()
    conn.close()
    return {
        "order_id": row["id"],
        "status": status,
        "total_amount": row["total_amount"],
        "eta_minutes": row["eta_minutes"],
        "items": json.loads(row["items_json"]),
    }


def tool_cancel_order(user: dict[str, Any], order_id: str) -> dict[str, Any]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM orders WHERE id = ? AND user_id = ?",
        (order_id, user["id"]),
    ).fetchone()
    if not row:
        conn.close()
        return {"error": f"Order {order_id} not found."}
    current = _compute_order_status(row["created_at"], row["status"])
    if current in ("OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"):
        conn.close()
        return {"error": f"Cannot cancel order in status {current}."}
    conn.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = ?", (order_id,))
    conn.commit()
    conn.close()
    return {"order_id": order_id, "status": "CANCELLED", "message": "Order cancelled."}


# ---------- MCP Streamable HTTP Endpoint (/mcp) ----------
MCP_TOOLS_SCHEMA = [
    {
        "name": "search_restaurants",
        "description": "Search Twiggy restaurants by city, cuisine, minimum rating, or open status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "city": {"type": "string"},
                "cuisine": {"type": "string"},
                "min_rating": {"type": "number"},
                "only_open": {"type": "boolean"},
            },
        },
    },
    {
        "name": "get_menu",
        "description": "Get menu dishes for a restaurant_id (e.g. R001), optionally filtered by max price or spice.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "restaurant_id": {"type": "string"},
                "max_price": {"type": "integer"},
                "max_spice": {"type": "integer"},
                "respect_profile": {"type": "boolean"},
            },
            "required": ["restaurant_id"],
        },
    },
    {
        "name": "add_to_cart",
        "description": "Add a dish (e.g. D0001) to the user's cart. Enforces diet, allergen, and closed-restaurant guardrails.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dish_id": {"type": "string"},
                "quantity": {"type": "integer", "default": 1},
            },
            "required": ["dish_id"],
        },
    },
    {
        "name": "view_cart",
        "description": "View the authenticated user's current cart.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "preview_order",
        "description": "Preview the cart and generate a confirmation_id required before calling place_order.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "place_order",
        "description": "Place the order using a valid confirmation_id returned by preview_order.",
        "inputSchema": {
            "type": "object",
            "properties": {"confirmation_id": {"type": "string"}},
            "required": ["confirmation_id"],
        },
    },
    {
        "name": "track_order",
        "description": "Track live status of an order.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
    {
        "name": "cancel_order",
        "description": "Cancel an order before it is out for delivery.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
]

TOOL_DISPATCH = {
    "search_restaurants": lambda u, a: tool_search_restaurants(u, **a),
    "get_menu": lambda u, a: tool_get_menu(u, **a),
    "add_to_cart": lambda u, a: tool_add_to_cart(u, **a),
    "view_cart": lambda u, a: tool_view_cart(u),
    "preview_order": lambda u, a: tool_preview_order(u),
    "place_order": lambda u, a: tool_place_order(u, **a),
    "track_order": lambda u, a: tool_track_order(u, **a),
    "cancel_order": lambda u, a: tool_cancel_order(u, **a),
}


@app.post("/mcp")
async def mcp_endpoint(request: Request, authorization: Optional[str] = Header(default=None)):
    user = get_user_from_token(authorization)
    body = await request.json()
    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    if method == "initialize":
        result = {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "twiggy-genie-mcp", "version": "1.0.0"},
        }
    elif method == "tools/list":
        result = {"tools": MCP_TOOLS_SCHEMA}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in TOOL_DISPATCH:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
            )
        try:
            output = TOOL_DISPATCH[name](user, args)
        except Exception as e:
            output = {"error": str(e)}
        result = {"content": [{"type": "text", "text": json.dumps(output)}]}
    else:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        )

    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})


@app.get("/health")
def health():
    return {"status": "ok", "service": "twiggy-genie"}

from fastapi.responses import FileResponse


@app.get("/")
def serve_ui():
    return FileResponse("index.html")


class ChatRequest(BaseModel):
    message: str
    history: list[dict[str, str]] = Field(default_factory=list)


@app.post("/api/chat")
def chat_agent(req: ChatRequest, authorization: Optional[str] = Header(default=None)):
    """Lightweight Genie agent wired to the exact same MCP tool functions."""
    user = get_user_from_token(authorization)
    text = req.message.strip()
    lower = text.lower()
    tool_calls = []

    # 1. Confirm / place order
    if lower in ("yes", "yes please", "confirm", "place order", "order it"):
        cart = tool_view_cart(user)
        tool_calls.append({"name": "view_cart", "args": {}})
        if not cart["items"]:
            reply = "Your cart is empty right now. Tell me what dish or cuisine you want first!"
        else:
            prev = tool_preview_order(user)
            tool_calls.append({"name": "preview_order", "args": {}})
            placed = tool_place_order(user, prev["confirmation_id"])
            tool_calls.append({"name": "place_order", "args": {"confirmation_id": prev["confirmation_id"]}})
            if "error" in placed:
                reply = placed["error"]
            else:
                reply = f"Order placed! ID: {placed['order_id']} | Total: ₹{placed['total_amount']} | Status: {placed['status']}."
    # 2. View cart
    elif "cart" in lower:
        cart = tool_view_cart(user)
        tool_calls.append({"name": "view_cart", "args": {}})
        if not cart["items"]:
            reply = "Your cart is empty."
        else:
            lines = [f"- {i['name']} x{i['quantity']} (₹{i['subtotal']})" for i in cart["items"]]
            reply = "Here is your cart:\n" + "\n".join(lines) + f"\nTotal: ₹{cart['total_amount']}. Say 'yes' to confirm and place the order."
    # 3. Ambiguous short request -> ask 1 clarifying question (M4)
    elif len(lower.split()) <= 3 and any(w in lower for w in ("food", "hungry", "spicy", "order", "eat")):
        reply = f"Sure! For {user['city']} ({user['diet']} diet), what budget or cuisine are you in the mood for?"
    # 4. Search & suggest/add
    else:
        max_price = None
        for tok in lower.replace("₹", " ").split():
            if tok.isdigit():
                max_price = int(tok)
                break
        res = tool_search_restaurants(user, city=user["city"], only_open=True)
        tool_calls.append({"name": "search_restaurants", "args": {"city": user["city"], "only_open": True}})
        rests = res.get("restaurants", [])[:3]
        picked = None
        for r in rests:
            menu = tool_get_menu(user, r["id"], max_price=max_price, respect_profile=True)
            tool_calls.append({"name": "get_menu", "args": {"restaurant_id": r["id"], "max_price": max_price}})
            if menu.get("dishes"):
                picked = (r, menu["dishes"][0])
                break
        if picked:
            r, d = picked
            added = tool_add_to_cart(user, d["id"], 1)
            tool_calls.append({"name": "add_to_cart", "args": {"dish_id": d["id"], "quantity": 1}})
            if "error" in added:
                reply = added["error"]
            else:
                prev = tool_preview_order(user)
                tool_calls.append({"name": "preview_order", "args": {}})
                reply = (
                    f"Added **{d['name']}** from **{r['name']}** (₹{d['price']}, ETA ~{d['eta_minutes']} min).\n"
                    f"Cart total: ₹{prev['total_amount']}.\n"
                    f"{'⚠️ Above ₹2,000 — please confirm explicitly. ' if prev.get('high_value_warning') else ''}"
                    f"Reply **yes** to place the order!"
                )
        else:
            reply = f"I couldn't find an open restaurant with matching safe dishes under ₹{max_price or 'any price'} in {user['city']}."

    new_history = req.history + [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
    return {"reply": reply, "tool_calls": tool_calls, "history": new_history}