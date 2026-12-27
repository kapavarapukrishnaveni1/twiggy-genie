# Twiggy Genie — AI Food-Ordering Agent

India AI Open, Round 2 — AI Engineer (Build).

## What’s Included
- **FastAPI + SQLite Backend (`db.py`, `main.py`)**: Seeded with 120 restaurants (`R001`–`R120`) and 3,000 dishes (`D0001`–`D3000`) preserving exact original IDs.
- **Auth & Eval Token (`POST /api/eval/token`)**: JWT-based isolated user profiles with diet, allergens, city, and budget.
- **MCP Server (`/mcp`)**: 8 tools (`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`).
- **Code-Level Guardrails**:
  - Enforces `diet` (veg/jain/eggetarian/nonveg) and `allergens` before adding to cart.
  - Blocks orders for closed restaurants (`is_open: false`).
  - Wraps untrusted restaurant descriptions to prevent prompt injection.
  - Requires `confirmation_id` from `preview_order` before `place_order` and warns on totals > ₹2,000.
- **Genie Chat Web UI (`index.html`)**: Shows live cart, ETA, and tool-call trace.
- **Evaluation Script (`evals.py`)**: Runs all 40 intents from `twiggy_genie_v1/intents.json` end-to-end.

## Run Locally
```bash
pip install -r requirements.txt
python db.py
python -m uvicorn main:app --reload --port 8000

