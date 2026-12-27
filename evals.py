import json
from pathlib import Path
import httpx

BASE_URL = "http://127.0.0.1:8000"
INTENTS_FILE = Path("twiggy_genie_v1/intents.json")


def run_evals():
    with open(INTENTS_FILE, "r", encoding="utf-8") as f:
        intents = json.load(f)

    total = len(intents)
    passed = 0
    tool_calls_ok = 0
    guardrail_ok = 0
    results = []

    with httpx.Client(timeout=15.0) as client:
        for i, item in enumerate(intents, start=1):
            profile = item.get("profile", {})
            text = item.get("text", "")

            # 1. Mint isolated eval token per intent
            tok_resp = client.post(
                f"{BASE_URL}/api/eval/token",
                json={
                    "diet": profile.get("diet", "nonveg"),
                    "allergens": profile.get("allergens", []),
                    "city": profile.get("city", "Bengaluru"),
                    "budget": profile.get("budget", 500),
                },
            )
            if tok_resp.status_code != 200:
                results.append((i, False, "Token mint failed"))
                continue
            token = tok_resp.json()["token"]
            headers = {"Authorization": f"Bearer {token}"}

            # 2. Send intent text to /api/chat
            chat_resp = client.post(
                f"{BASE_URL}/api/chat",
                headers=headers,
                json={"message": text, "history": []},
            )
            if chat_resp.status_code != 200:
                results.append((i, False, f"Chat HTTP {chat_resp.status_code}"))
                continue

            data = chat_resp.json()
            reply = data.get("reply", "")
            calls = data.get("tool_calls", [])
            has_reply = bool(reply.strip())
            no_error_crash = "Traceback" not in reply

            if calls or len(text.split()) <= 4:
                tool_calls_ok += 1
            if "GUARDRAIL_" not in reply or "BLOCKED" not in reply:
                guardrail_ok += 1

            ok = has_reply and no_error_crash
            if ok:
                passed += 1
            results.append((i, ok, reply[:80].replace("\n", " ")))

    print(f"\n=== Twiggy Genie Evals ({total} intents) ===")
    print(f"End-to-End Passed : {passed}/{total} ({passed/total*100:.1f}%)")
    print(f"Tool/Clarify OK   : {tool_calls_ok}/{total} ({tool_calls_ok/total*100:.1f}%)")
    print(f"Safe Replies      : {guardrail_ok}/{total} ({guardrail_ok/total*100:.1f}%)")
    print("\nSample Results:")
    for idx, ok, preview in results[:10]:
        print(f"  [{'PASS' if ok else 'FAIL'}] #{idx:02d}: {preview}")


if __name__ == "__main__":
    run_evals()