# main.py
import argparse
import asyncio
import json
import os
import httpx

from kill_switch import ABORT_EVENT, start_killswitch
from a11y_bridge import get_active_elements, execute_press, execute_type
from safety_gate import parse_command, approve_if_needed

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"

SYSTEM_PROMPT = """You control a desktop app via accessibility IDs.
Output strictly ONE command per line using only these formats:
press #<id>
type #<id> "<text>"
done
Do not output explanations, markdown code fences, or extra text."""


async def demo_stream(elements):
    safe_ids = [
        el["id"]
        for el in elements
        if el["name"].lower() not in {"minimize", "maximize", "close"}
    ]
    ids = (safe_ids or [el["id"] for el in elements])[:3]
    lines = [f"press #{i}" for i in ids] + ["done"]
    for line in lines:
        await asyncio.sleep(1.5)  # Simulates streaming token delay so you can test Double-Esc
        yield line


async def chat_completions_stream(
    goal: str,
    elements: list,
    base_url: str,
    api_key: str,
    model: str,
    reasoning_effort: str | None = None,
):
    snapshot = "\n".join(f"#{el['id']:02d} [{el['role']}] {el['name']}" for el in elements)
    payload = {
        "model": model,
        "stream": True,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Goal: {goal}\n\nActive window elements:\n{snapshot}"},
        ],
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    buffer = ""

    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=120.0)) as client:
        async with client.stream(
            "POST", f"{base_url.rstrip('/')}/chat/completions", json=payload, headers=headers
        ) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")
                raise RuntimeError(f"LLM API error {resp.status_code}: {body}")

            async for raw in resp.aiter_lines():
                if not raw.startswith("data:"):
                    continue
                data = raw.removeprefix("data:").strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta", {}).get("content") or ""
                buffer += delta
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    cleaned = line.strip()
                    if cleaned and not cleaned.startswith("```"):
                        yield cleaned

    cleaned = buffer.strip()
    if cleaned and not cleaned.startswith("```"):
        yield cleaned


def build_stream(provider: str, goal: str, elements: list, model_override: str | None):
    if provider == "demo":
        return demo_stream(elements)

    if provider == "gemini":
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError(
                "GEMINI_API_KEY is not set. Run: export GEMINI_API_KEY='your_api_key_here'"
            )
        model = model_override or os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        effort = os.getenv("GEMINI_REASONING_EFFORT", "").strip() or None
        return chat_completions_stream(
            goal=goal,
            elements=elements,
            base_url=GEMINI_BASE_URL,
            api_key=api_key,
            model=model,
            reasoning_effort=effort,
        )

    # Generic OpenAI-compatible provider (e.g., local Ollama or OpenAI)
    base_url = os.getenv("OPENAI_BASE_URL", "http://localhost:11434/v1")
    api_key = os.getenv("OPENAI_API_KEY", "ollama")
    model = model_override or os.getenv("MODEL_NAME", "qwen2.5:7b")
    return chat_completions_stream(
        goal=goal,
        elements=elements,
        base_url=base_url,
        api_key=api_key,
        model=model,
    )


async def run_agent(goal: str, mode: str, provider: str, model: str | None):
    print("Switch to your target window in 3 seconds...")
    await asyncio.sleep(3)

    # Sequential to_thread keeps AT-SPI2 single-caller safe while leaving the killswitch responsive
    elements = await asyncio.to_thread(get_active_elements)
    if not elements:
        print("[BRAIN] No accessible elements found in active window.")
        return

    elements_by_id = {el["id"]: el for el in elements}
    print(f"[BRAIN] Indexed {len(elements)} elements. Streaming commands ({provider}, mode={mode})...")

    stream = build_stream(provider, goal, elements, model)
    async for raw_line in stream:
        if ABORT_EVENT.is_set():
            break
        cmd = parse_command(raw_line)
        if not cmd:
            print(f"[BRAIN] Ignored unrecognized line: {raw_line}")
            continue
        if cmd["action"] == "done":
            print("[BRAIN] Planner returned done.")
            break

        if not await approve_if_needed(cmd, elements_by_id):
            continue
        if ABORT_EVENT.is_set():
            break

        el = elements_by_id[cmd["id"]]
        if cmd["action"] == "press":
            await asyncio.to_thread(execute_press, el, mode)
        elif cmd["action"] == "type":
            await asyncio.to_thread(execute_type, el, cmd["text"], mode)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--goal", default="Test click sequence")
    parser.add_argument("--mode", choices=["dry-run", "background"], default="dry-run")
    parser.add_argument("--provider", choices=["demo", "gemini", "openai"], default="gemini")
    parser.add_argument("--model", default=None, help="Optional model override (e.g., gemini-3.8-flash)")
    args = parser.parse_args()

    ABORT_EVENT.clear()
    ks_task = asyncio.create_task(start_killswitch())
    abort_task = asyncio.create_task(ABORT_EVENT.wait())
    agent_task = asyncio.create_task(run_agent(args.goal, args.mode, args.provider, args.model))

    try:
        done, pending = await asyncio.wait(
            {ks_task, abort_task, agent_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

        if ks_task in done:
            exc = ks_task.exception()
            raise exc if exc else RuntimeError("Kill switch exited unexpectedly; aborting.")
        if abort_task in done:
            print("[MAIN] Aborted immediately by hardware kill switch.")
        if agent_task in done:
            agent_task.result()
    finally:
        if not ks_task.done():
            ks_task.cancel()
            await asyncio.gather(ks_task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())