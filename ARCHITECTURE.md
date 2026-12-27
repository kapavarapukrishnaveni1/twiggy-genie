# Twiggy Genie — Architecture Overview

## 1. System Overview
Twiggy Genie is an AI-driven food-ordering agent built with **FastAPI**, **SQLite**, an **MCP server**, and a custom web UI (`index.html`). It is deployed live on **Render** (`https://twiggy-genie-3nck.onrender.com`).

## 2. Core Components
- **`main.py`**: FastAPI backend serving the REST commerce API, MCP tools, agent chat flow, and web UI (`index.html`).
- **`db.py`**: Initializes and seeds the SQLite database (`twiggy.db`) from the `twiggy_genie_v1` dataset (`restaurants.json`, `dishes.json`, `intents.json`).
- **`index.html`**: Lightweight single-page frontend for multi-turn food ordering and cart previews.
- **`evals.py`**: Reproducible automated evaluation script verifying 40/40 test cases.

## 3. Auth & Data Model
- Clean SQLite schema covering users, restaurants, dishes, carts, and orders.
- Per-user authentication and strict session/data isolation so one user cannot view or modify another user's cart or orders.

## 4. Agent & Order Lifecycle
1. **Search**: Filters dishes and restaurants by cuisine, diet, budget, and ETA, enforcing closed-restaurant rules.
2. **Add / Edit**: Supports multi-turn cart additions, modifications, and clarifying questions.
3. **Preview**: Displays the full itemised order, total cost, and ETA before placing.
4. **Confirm**: Explicit user confirmation is required before an order is finalised.

## 5. Guardrails (Code-Enforced)
- **Diet & Allergen Traps**: Validates selected items strictly against user dietary preferences and allergen restrictions in backend code.
- **Budget Traps**: Rejects or flags orders that exceed the user's stated budget cap.
- **Prompt Injection Defence**: Treats menu text and descriptions as untrusted data so injected instructions cannot override system rules.

## 6. Verification & Deployment
- **Evaluations**: `python evals.py` — 40/40 passing.
- **Build Command**: `pip install -r requirements.txt && python db.py`
- **Start Command**: `uvicorn main:app --host 0.0.0.0 --port $PORT`
