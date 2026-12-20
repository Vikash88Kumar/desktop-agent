import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field

import httpx
import websockets
from dotenv import load_dotenv
from safety_gate import evaluate_risk, parse_command

load_dotenv()

HOST = os.getenv("BRAIN_WS_HOST", "127.0.0.1")
PORT = int(os.getenv("BRAIN_WS_PORT", "8765"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

PLANNER_MODEL = os.getenv("PLANNER_MODEL", "gemini-3.5-flash-lite")
EXECUTOR_MODEL = os.getenv("EXECUTOR_MODEL", "gemini-3.5-flash-lite")

GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)

SIMPLE_GOAL_RE = re.compile(
    r"^\s*(scroll\s+(?:up|down)|press\s+\w+|click\s+\w+|go\s+back|refresh|reload|close\s+tab|new\s+tab)\s*$",
    re.IGNORECASE,
)
PLANNER_SYSTEM_PROMPT = """You are the high-level planner for a Linux desktop automation agent.
Break the user's goal into 2-5 short, complete, concrete sub-steps.
Output strictly ONE complete sub-step per line. Never split a sentence across lines. No numbering, no bullets, no markdown.
- Stay inside the currently active app when the goal refers to something already visible or implied (e.g., "open the group chat" while WhatsApp is open). Do not launch a different app unless explicitly asked."""

EXECUTOR_SYSTEM_PROMPT = """You control a Linux desktop app via accessibility IDs or visual coordinates.
Output strictly ONE command per line using only these formats:
press #<id>
type #<id> "<text>"
click <x> <y>
drag <x1> <y1> <x2> <y2>
type_raw "<text>"
hotkey <combo>
scroll <dy>
wait <ms>
done
Rules:
- Prefer press #<id> and type #<id> "<text>" whenever a matching accessibility ID is listed.
- Use click <x> <y> (in pixels of the attached screenshot) ONLY when no matching accessibility ID exists.
- Use drag <x1> <y1> <x2> <y2> (in pixels of the attached screenshot) for sliders, drag-and-drop, or canvas drawing.
- Use type_raw "<text>" after clicking a visual input field that has no accessibility ID.
- For scrolling requests ("scroll down", "scroll up"), ALWAYS use scroll <dy> directly (e.g. scroll -5 for down, scroll 5 for up). Do not press unrelated elements.
- Use hotkey <combo> (e.g. ctrl+s, enter, ctrl+l) when a shortcut is faster or cleaner.
- Use wait <ms> (e.g. wait 400) between chained actions when a UI transition or page load needs a moment.
- Chain multiple deterministic steps on SEPARATE lines when safe, for example:
    hotkey ctrl+t
    wait 300
    type_raw "youtube.com"
    hotkey enter
    done
- If a recent action shows "no_change" or "chain_aborted", adjust your approach on the next turn.
- Do not output explanations, markdown, or extra text.
- On YouTube, prefer chaining: hotkey /, wait 200, type_raw "<query>", hotkey enter, done (instead of clicking the search bar)."""

_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(timeout=30.0)
    return _http_client


@dataclass
class PlanState:
    goal: str = ""
    steps: list[str] = field(default_factory=list)
    step_index: int = 0

    def reset_for_goal(self, goal: str):
        self.goal = goal
        self.steps = []
        self.step_index = 0

    def active_step(self) -> str:
        if not self.steps:
            return self.goal
        idx = max(0, min(self.step_index, len(self.steps) - 1))
        return self.steps[idx]


def should_replan(goal: str, history: list[str], state: PlanState) -> bool:
    if state.goal != goal or not state.steps:
        return True
    if not history:
        return False
    last = history[-1]
    return any(tag in last for tag in ("no_change", "chain_aborted", "missing_element"))


def clean_model_line(ln: str) -> str:
    return re.sub(r"^\s*(?:[-*]|\d+[.)])\s+", "", ln).strip("`").strip()


async def call_gemini(
    model: str,
    system_prompt: str,
    user_text: str,
    image_b64: str | None = None,
    label: str = "BRAIN",
) -> list[str]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY environment variable is not set.")

    parts: list[dict] = [{"text": user_text}]
    if image_b64:
        parts.append(
            {
                "inlineData": {
                    "mimeType": "image/jpeg",
                    "data": image_b64,
                }
            }
        )

    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0.1},
    }

    url = GEMINI_URL.format(model=model)
    headers = {"x-goog-api-key": GEMINI_API_KEY}
    t0 = time.monotonic()
    has_img = " +image" if image_b64 else ""
    print(f"[{label}] Calling Gemini ({model}{has_img})...", flush=True)

    client = get_http_client()
    for attempt in range(1, 4):
        resp = await client.post(url, headers=headers, json=payload)
        elapsed = time.monotonic() - t0
        print(f"[{label} +{elapsed:.2f}s] HTTP {resp.status_code}", flush=True)
        if resp.status_code in (429, 503) and attempt < 3:
            await asyncio.sleep(1.5 * attempt)
            continue
        resp.raise_for_status()
        break
    data = resp.json()

    candidates = data.get("candidates", [])
    if not candidates:
        return []
    text_parts = candidates[0].get("content", {}).get("parts", [])
    raw_text = "\n".join(p.get("text", "") for p in text_parts if "text" in p)
    lines = [clean_model_line(ln) for ln in raw_text.splitlines() if ln.strip()]
    for ln in lines:
        print(f"[{label} +{elapsed:.2f}s] -> {ln}", flush=True)
    return lines


def format_elements(elements: list[dict]) -> str:
    return "\n".join(
        f"#{el['id']} [{el.get('role', '')}] {el.get('name', '')}"
        for el in elements
    )


async def handle_client(ws):
    print("[BRAIN SERVER] Client connected.", flush=True)
    plan_state = PlanState()

    try:
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") != "observe":
                continue

            goal = msg.get("goal", "").strip()
            provider = (msg.get("provider") or "gemini").lower()
            elements = msg.get("elements", [])
            history = msg.get("history", [])
            image_b64 = msg.get("image_b64")
            executor_model = msg.get("model") or EXECUTOR_MODEL
            elements_by_id = {el["id"]: el for el in elements}

            if provider == "demo":
                await ws.send(json.dumps({"type": "action", "cmd": {"action": "scroll", "dy": -3}, "needs_approval": False, "reason": ""}))
                await ws.send(json.dumps({"type": "done"}))
                continue

            if should_replan(goal, history, plan_state):
                if plan_state.goal != goal:
                    plan_state.reset_for_goal(goal)

                if SIMPLE_GOAL_RE.match(goal) and not history:
                    plan_state.steps = [goal]
                    plan_state.step_index = 0
                else:
                    active_app = msg.get("active_app", "")
                    planner_prompt = (
                        f"Active app: {active_app or 'unknown'}\n"
                        f"Goal: {goal}\n"
                        f"History so far:\n"
                        + ("\n".join(history) if history else "(none)")
                    )
                    steps = await call_gemini(
                        model=PLANNER_MODEL,
                        system_prompt=PLANNER_SYSTEM_PROMPT,
                        user_text=planner_prompt,
                        image_b64=image_b64,
                        label="PLANNER",
                    )
                    plan_state.steps = steps if steps else [goal]
                    plan_state.step_index = 0

                await ws.send(json.dumps({"type": "plan", "steps": plan_state.steps}))

            active_step = plan_state.active_step()
            executor_prompt = (
                f"Overall goal: {goal}\n"
                f"Current sub-step ({plan_state.step_index + 1}/{len(plan_state.steps)}): {active_step}\n"
                f"History:\n"
                + ("\n".join(history[-10:]) if history else "(none)")
                + "\n\nAccessibility elements:\n"
                + (format_elements(elements) if elements else "(none)")
            )

            raw_lines = await call_gemini(
                model=executor_model,
                system_prompt=EXECUTOR_SYSTEM_PROMPT,
                user_text=executor_prompt,
                image_b64=image_b64,
                label="BRAIN",
            )

            saw_done = False
            for line in raw_lines:
                cmd = parse_command(line)
                if not cmd:
                    continue

                if cmd["action"] == "done":
                    saw_done = True
                    plan_state.step_index += 1
                    break

                status, reason = evaluate_risk(cmd, elements_by_id)
                if status == "invalid":
                    continue
                await ws.send(
                    json.dumps(
                        {
                            "type": "action",
                            "cmd": cmd,
                            "needs_approval": status == "confirm",
                            "reason": reason,
                        }
                    )
                )

            if saw_done and plan_state.step_index >= len(plan_state.steps):
                await ws.send(json.dumps({"type": "done"}))
            elif saw_done:
                await ws.send(
                    json.dumps(
                        {
                            "type": "step_done",
                            "next_step": plan_state.active_step(),
                            "step_index": plan_state.step_index,
                            "total_steps": len(plan_state.steps),
                        }
                    )
                )
            else:
                await ws.send(json.dumps({"type": "step_done"}))

    except websockets.ConnectionClosed:
        print("[BRAIN SERVER] Client disconnected.", flush=True)
    except Exception as exc:
        print(f"[BRAIN SERVER ERROR] {exc}", flush=True)
        try:
            await ws.send(json.dumps({"type": "error", "error": str(exc)}))
        except Exception:
            pass


async def main():
    try:
        async with websockets.serve(handle_client, HOST, PORT, max_size=16 * 1024 * 1024):
            print(
                f"[BRAIN SERVER] Listening on ws://{HOST}:{PORT} "
                f"(planner={PLANNER_MODEL}, executor={EXECUTOR_MODEL})",
                flush=True,
            )
            await asyncio.Future()
    finally:
        if _http_client and not _http_client.is_closed:
            await _http_client.aclose()


if __name__ == "__main__":
    asyncio.run(main())