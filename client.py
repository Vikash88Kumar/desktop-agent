# client.py
import argparse
import asyncio
import json
import subprocess
import websockets

from voice import capture_voice_command, detect_target_app
from kill_switch import ABORT_EVENT, start_killswitch
from a11y_bridge import get_active_elements, execute_press, execute_type
from safety_gate import ainput


async def ensure_app_open(app_name: str | None, binary: str | None, timeout: float = 8.0):
    if not app_name or not binary:
        return
    if await asyncio.to_thread(get_active_elements, 150, app_name):
        return
    print(f"[CLIENT] Launching '{binary}'...", flush=True)
    subprocess.Popen(
        [binary],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.5)
        if await asyncio.to_thread(get_active_elements, 150, app_name):
            return
    print(f"[CLIENT] Timed out waiting for '{app_name}' to expose AT-SPI2 elements.", flush=True)


async def run_client(args):
    if args.voice:
        transcript = await asyncio.to_thread(capture_voice_command)
        if not transcript:
            print("[VOICE] Nothing captured. Exiting.", flush=True)
            return
        args.goal = transcript
        spoken_app, binary = detect_target_app(transcript)
        if spoken_app:
            args.app = spoken_app
            await ensure_app_open(spoken_app, binary)

    if not args.app:
        print("Switch to your target window in 3 seconds...", flush=True)
        await asyncio.sleep(3)

    history = []
    print("[CLIENT] Connecting to brain server...", flush=True)
    async with websockets.connect("ws://127.0.0.1:8765") as ws:
        print("[CLIENT] Connected!", flush=True)
        for turn in range(1, args.max_turns + 1):
            if ABORT_EVENT.is_set():
                break

            elements = await asyncio.to_thread(get_active_elements, 150, args.app)
            if not elements:
                print("[CLIENT] No accessible elements found.", flush=True)
                return

            elements_by_id = {el["id"]: el for el in elements}
            serializable = [
                {"id": el["id"], "role": el["role"], "name": el["name"]}
                for el in elements
            ]

            print(f"\n[TURN {turn}/{args.max_turns}] Sent {len(serializable)} elements to brain...", flush=True)
            await ws.send(json.dumps({
                "type": "observe",
                "goal": args.goal,
                "provider": args.provider,
                "model": args.model,
                "elements": serializable,
                "history": history,
            }))

            finished = False
            async for raw in ws:
                if ABORT_EVENT.is_set():
                    return
                msg = json.loads(raw)
                if msg["type"] == "done":
                    print("[CLIENT] Goal completed (brain returned done).", flush=True)
                    finished = True
                    break

                if msg["type"] == "action":
                    cmd = msg["cmd"]
                    if msg.get("needs_approval"):
                        print(f"\n[SAFETY PAUSE] {msg['reason']}", flush=True)
                        ans = await ainput("Allow this action? [y/N]: ")
                        if ans.strip().lower() != "y":
                            print("[SAFETY] Blocked by user.", flush=True)
                            continue

                    el = elements_by_id.get(cmd["id"])
                    if not el:
                        continue

                    if cmd["action"] == "press":
                        ok = await asyncio.to_thread(execute_press, el, args.mode)
                        history.append(f"press #{cmd['id']} '{el['name']}' -> {'ok' if ok else 'failed'}")
                    elif cmd["action"] == "type":
                        ok = await asyncio.to_thread(execute_type, el, cmd["text"], args.mode)
                        history.append(f"type #{cmd['id']} {cmd['text']!r} -> {'ok' if ok else 'failed'}")

            if finished:
                break
            await asyncio.sleep(0.5)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--goal", default="")
    parser.add_argument("--voice", action="store_true", help="Capture goal from microphone")
    parser.add_argument("--app", default=None, help="Target app name (e.g. calculator)")
    parser.add_argument("--mode", choices=["dry-run", "background"], default="dry-run")
    parser.add_argument("--provider", choices=["demo", "gemini"], default="gemini")
    parser.add_argument("--model", default=None)
    parser.add_argument("--max-turns", type=int, default=3)
    args = parser.parse_args()

    ABORT_EVENT.clear()
    ks_task = asyncio.create_task(start_killswitch())
    abort_task = asyncio.create_task(ABORT_EVENT.wait())
    client_task = asyncio.create_task(run_client(args))

    try:
        done, pending = await asyncio.wait(
            {ks_task, abort_task, client_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

        if ks_task in done:
            exc = ks_task.exception()
            raise exc if exc else RuntimeError("Kill switch exited unexpectedly.")
        if abort_task in done:
            print("[CLIENT] Aborted immediately by hardware kill switch.", flush=True)
        if client_task in done:
            client_task.result()
    finally:
        if not ks_task.done():
            ks_task.cancel()
            await asyncio.gather(ks_task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())