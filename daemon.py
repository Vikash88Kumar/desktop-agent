import asyncio
import json
import os
import signal
import subprocess
from pathlib import Path

import websockets
from a11y_bridge import execute_press, execute_type, get_active_elements
from input_driver import driver
from kill_switch import ABORT_EVENT, PAUSE_EVENT, VOICE_TRIGGER_EVENT, start_killswitch
from vision_bridge import measure_screen_diff, should_attach_screenshot
from voice import capture_voice_command, detect_target_app, get_whisper_model

SOCKET_PATH = Path(
    os.getenv("DESKTOP_AGENT_SOCK", f"/run/user/{os.getuid()}/desktop-agent.sock")
)
BRAIN_WS_URL = os.getenv("BRAIN_WS_URL", "ws://127.0.0.1:8765")
DEFAULT_MODE = os.getenv("DESKTOP_AGENT_MODE", "background")
DEFAULT_PROVIDER = os.getenv("DESKTOP_AGENT_PROVIDER", "gemini")

_run_lock = asyncio.Lock()
_state = {
    "status": "idle",
    "last_goal": "",
    "last_app": None,
}


async def ensure_app_open(
    app_name: str | None, binary: str | None, timeout: float = 8.0
) -> bool:
    if not app_name or not binary:
        return True
    if await asyncio.to_thread(get_active_elements, 150, app_name):
        return True
    print(f"[DAEMON] Launching '{binary}'...", flush=True)
    subprocess.Popen(
        [binary],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if ABORT_EVENT.is_set():
            return False
        await asyncio.sleep(0.4)
        if await asyncio.to_thread(get_active_elements, 150, app_name):
            return True
    print(
        f"[DAEMON] Timed out waiting for '{app_name}' to expose AT-SPI2 elements.",
        flush=True,
    )
    return False


async def execute_goal(
    goal: str,
    app: str | None = None,
    mode: str = DEFAULT_MODE,
    provider: str = DEFAULT_PROVIDER,
    model: str | None = None,
    max_turns: int = 3,
    writer: asyncio.StreamWriter | None = None,
) -> dict:
    async def send_event(payload: dict):
        if writer is None or writer.is_closing():
            return
        writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await writer.drain()

    if not goal.strip():
        return {"ok": False, "error": "empty_goal"}

    ABORT_EVENT.clear()
    PAUSE_EVENT.clear()
    _state["status"] = "working"
    _state["last_goal"] = goal

    if not app:
        spoken_app, binary = detect_target_app(goal)
        if spoken_app:
            app = spoken_app
            await send_event({"event": "launching", "app": app, "binary": binary})
            await ensure_app_open(spoken_app, binary)

    _state["last_app"] = app
    history: list[str] = []
    last_action_failed = False

    try:
        async with websockets.connect(BRAIN_WS_URL) as ws:
            for turn in range(1, max_turns + 1):
                if ABORT_EVENT.is_set():
                    driver.release_all_keys()
                    await send_event({"event": "aborted"})
                    return {"ok": False, "error": "aborted"}

                elements = await asyncio.to_thread(get_active_elements, 150, app)
                screenshot_b64, screen_diff, dims = await asyncio.to_thread(
                    should_attach_screenshot, elements, last_action_failed
                )
                orig_w, orig_h, img_w, img_h = dims
                if orig_w > 0 and orig_h > 0:
                    driver.screen_w = orig_w
                    driver.screen_h = orig_h

                if not elements and not screenshot_b64:
                    await send_event({"event": "no_elements", "app": app})
                    return {"ok": False, "error": "no_elements"}

                elements_by_id = {el["id"]: el for el in elements}
                serializable = [
                    {"id": el["id"], "role": el["role"], "name": el["name"]}
                    for el in elements
                ]

                await send_event(
                    {
                        "event": "turn",
                        "turn": turn,
                        "elements": len(serializable),
                        "has_image": bool(screenshot_b64),
                        "screen_diff": round(screen_diff, 2),
                    }
                )

                payload = {
                    "type": "observe",
                    "goal": goal,
                    "provider": provider,
                    "model": model,
                    "elements": serializable,
                    "history": history,
                }
                if screenshot_b64:
                    payload["image_b64"] = screenshot_b64
                    payload["screen_diff"] = round(screen_diff, 2)

                await ws.send(json.dumps(payload))

                finished = False
                actions_in_turn = 0
                async for raw in ws:
                    while PAUSE_EVENT.is_set():
                        _state["status"] = "paused"
                        if ABORT_EVENT.is_set():
                            driver.release_all_keys()
                            await send_event({"event": "aborted"})
                            return {"ok": False, "error": "aborted"}
                        await asyncio.sleep(0.1)
                    _state["status"] = "working"

                    if ABORT_EVENT.is_set():
                        driver.release_all_keys()
                        await send_event({"event": "aborted"})
                        return {"ok": False, "error": "aborted"}

                    msg = json.loads(raw)
                    if msg.get("type") == "done":
                        if not history and turn < max_turns:
                            last_action_failed = True
                            entry = "no_action_emitted -> retry with a concrete command"
                            history.append(entry)
                            await send_event({"event": "action", "entry": entry})
                            break
                        await send_event({"event": "done", "history": history})
                        finished = True
                        break

                    if msg.get("type") == "action":
                        cmd = msg["cmd"]
                        if msg.get("needs_approval"):
                            await send_event(
                                {
                                    "event": "blocked_safety",
                                    "reason": msg.get("reason", "Risky action"),
                                    "cmd": cmd,
                                }
                            )
                            continue

                        if actions_in_turn > 0 and cmd["action"] != "wait":
                            await asyncio.sleep(0.12)
                        actions_in_turn += 1

                        if cmd["action"] == "wait":
                            ms = cmd["ms"]
                            if mode == "dry-run":
                                print(f"[DRY-RUN] Would wait {ms}ms", flush=True)
                            else:
                                await asyncio.sleep(ms / 1000.0)
                            entry = f"wait {ms}ms -> ok"
                            history.append(entry)
                            await send_event({"event": "action", "entry": entry})
                            continue

                        if cmd["action"] == "click":
                            raw_x, raw_y = cmd["x"], cmd["y"]
                            if orig_w > 0 and img_w > 0 and orig_h > 0 and img_h > 0:
                                real_x = int(round(raw_x * (orig_w / img_w)))
                                real_y = int(round(raw_y * (orig_h / img_h)))
                            else:
                                real_x, real_y = raw_x, raw_y

                            if mode == "dry-run":
                                print(
                                    f"[DRY-RUN] Would click ({real_x}, {real_y}) [from {raw_x},{raw_y}]",
                                    flush=True,
                                )
                                ok = True
                                entry = f"click ({real_x}, {real_y}) -> ok"
                            else:
                                await asyncio.to_thread(driver.click, real_x, real_y)
                                await asyncio.sleep(0.25)
                                diff = await asyncio.to_thread(measure_screen_diff)
                                ok = diff >= 1.0
                                status = "ok" if ok else f"no_change (diff={diff:.2f})"
                                entry = f"click ({real_x}, {real_y}) -> {status}"

                            last_action_failed = not ok
                            history.append(entry)
                            await send_event({"event": "action", "entry": entry})
                            if last_action_failed:
                                await send_event(
                                    {
                                        "event": "chain_aborted",
                                        "reason": f"Stopping chain after failed step: {entry}",
                                    }
                                )
                                break
                            continue

                        if cmd["action"] == "hotkey":
                            if mode == "dry-run":
                                print(
                                    f"[DRY-RUN] Would press hotkey {cmd['combo']!r}",
                                    flush=True,
                                )
                                ok = True
                                entry = f"hotkey {cmd['combo']!r} -> ok"
                            else:
                                pressed = await asyncio.to_thread(driver.hotkey, cmd["combo"])
                                if pressed:
                                    await asyncio.sleep(0.25)
                                    diff = await asyncio.to_thread(measure_screen_diff)
                                    ok = diff >= 0.5
                                    status = "ok" if ok else f"no_change (diff={diff:.2f})"
                                else:
                                    ok = False
                                    status = "failed"
                                entry = f"hotkey {cmd['combo']!r} -> {status}"

                            last_action_failed = not ok
                            history.append(entry)
                            await send_event({"event": "action", "entry": entry})
                            if last_action_failed:
                                await send_event(
                                    {
                                        "event": "chain_aborted",
                                        "reason": f"Stopping chain after failed step: {entry}",
                                    }
                                )
                                break
                            continue

                        if cmd["action"] == "scroll":
                            if mode == "dry-run":
                                print(f"[DRY-RUN] Would scroll dy={cmd['dy']}", flush=True)
                                ok = True
                                entry = f"scroll {cmd['dy']} -> ok"
                            else:
                                await asyncio.to_thread(driver.scroll, cmd["dy"])
                                await asyncio.sleep(0.25)
                                diff = await asyncio.to_thread(measure_screen_diff)
                                ok = diff >= 0.5
                                status = "ok" if ok else f"no_change (diff={diff:.2f})"
                                entry = f"scroll {cmd['dy']} -> {status}"

                            last_action_failed = not ok
                            history.append(entry)
                            await send_event({"event": "action", "entry": entry})
                            if last_action_failed:
                                await send_event(
                                    {
                                        "event": "chain_aborted",
                                        "reason": f"Stopping chain after failed step: {entry}",
                                    }
                                )
                                break
                            continue

                        if cmd["action"] == "type_raw":
                            if mode == "dry-run":
                                print(f"[DRY-RUN] Would type_raw {cmd['text']!r}", flush=True)
                                ok = True
                                entry = f"type_raw {cmd['text']!r} -> ok"
                            else:
                                await asyncio.to_thread(driver.type_text, cmd["text"])
                                await asyncio.sleep(0.2)
                                diff = await asyncio.to_thread(measure_screen_diff)
                                ok = diff >= 0.2
                                status = "ok" if ok else f"no_change (diff={diff:.2f})"
                                entry = f"type_raw {cmd['text']!r} -> {status}"

                            last_action_failed = not ok
                            history.append(entry)
                            await send_event({"event": "action", "entry": entry})
                            if last_action_failed:
                                await send_event(
                                    {
                                        "event": "chain_aborted",
                                        "reason": f"Stopping chain after failed step: {entry}",
                                    }
                                )
                                break
                            continue

                        if cmd["action"] == "drag":
                            rx1, ry1, rx2, ry2 = cmd["x1"], cmd["y1"], cmd["x2"], cmd["y2"]
                            if orig_w > 0 and img_w > 0 and orig_h > 0 and img_h > 0:
                                sx = int(round(rx1 * (orig_w / img_w)))
                                sy = int(round(ry1 * (orig_h / img_h)))
                                ex = int(round(rx2 * (orig_w / img_w)))
                                ey = int(round(ry2 * (orig_h / img_h)))
                            else:
                                sx, sy, ex, ey = rx1, ry1, rx2, ry2

                            if mode == "dry-run":
                                print(
                                    f"[DRY-RUN] Would drag ({sx}, {sy}) -> ({ex}, {ey})",
                                    flush=True,
                                )
                                ok = True
                                entry = f"drag ({sx}, {sy}) -> ({ex}, {ey}) -> ok"
                            else:
                                await asyncio.to_thread(driver.drag, sx, sy, ex, ey)
                                await asyncio.sleep(0.25)
                                diff = await asyncio.to_thread(measure_screen_diff)
                                ok = diff >= 0.5
                                status = "ok" if ok else f"no_change (diff={diff:.2f})"
                                entry = f"drag ({sx}, {sy}) -> ({ex}, {ey}) -> {status}"

                            last_action_failed = not ok
                            history.append(entry)
                            await send_event({"event": "action", "entry": entry})
                            if last_action_failed:
                                await send_event(
                                    {
                                        "event": "chain_aborted",
                                        "reason": f"Stopping chain after failed step: {entry}",
                                    }
                                )
                                break
                            continue

                        el = elements_by_id.get(cmd["id"])
                        if not el:
                            last_action_failed = True
                            entry = f"{cmd['action']} #{cmd['id']} -> missing_element"
                            history.append(entry)
                            await send_event(
                                {
                                    "event": "chain_aborted",
                                    "reason": f"Stopping chain after missing element #{cmd['id']}",
                                }
                            )
                            break

                        if cmd["action"] == "press":
                            ok = await asyncio.to_thread(execute_press, el, mode)
                            if not ok and mode in ("background", "drive"):
                                x, y, w, h = el.get("bbox", (0, 0, 0, 0))
                                if w > 0 and h > 0:
                                    await send_event(
                                        {"event": "escalate_drive", "id": cmd["id"]}
                                    )
                                    await asyncio.to_thread(
                                        driver.click, x + w // 2, y + h // 2
                                    )
                                    ok = True
                            entry = f"press #{cmd['id']} '{el['name']}' -> {'ok' if ok else 'failed'}"
                        elif cmd["action"] == "type":
                            if mode == "drive":
                                name_lower = el.get("name", "").lower()
                                if "address" in name_lower or "location" in name_lower:
                                    await asyncio.to_thread(driver.hotkey, "ctrl+l")
                                    await asyncio.sleep(0.1)
                                    await asyncio.to_thread(driver.type_text, cmd["text"])
                                    ok = True
                                else:
                                    x, y, w, h = el.get("bbox", (0, 0, 0, 0))
                                    if w > 0 and h > 0:
                                        await asyncio.to_thread(
                                            driver.click, x + w // 2, y + h // 2
                                        )
                                        await asyncio.sleep(0.1)
                                        await asyncio.to_thread(driver.hotkey, "ctrl+a")
                                        await asyncio.to_thread(
                                            driver.type_text, cmd["text"]
                                        )
                                        ok = True
                                    else:
                                        ok = await asyncio.to_thread(
                                            execute_type, el, cmd["text"], mode
                                        )
                            else:
                                ok = await asyncio.to_thread(
                                    execute_type, el, cmd["text"], mode
                                )
                                if not ok and mode == "background":
                                    x, y, w, h = el.get("bbox", (0, 0, 0, 0))
                                    if w > 0 and h > 0:
                                        await send_event(
                                            {"event": "escalate_drive", "id": cmd["id"]}
                                        )
                                        await asyncio.to_thread(
                                            driver.click, x + w // 2, y + h // 2
                                        )
                                        await asyncio.to_thread(
                                            driver.type_text, cmd["text"]
                                        )
                                        ok = True
                            entry = f"type #{cmd['id']} {cmd['text']!r} -> {'ok' if ok else 'failed'}"
                        else:
                            continue

                        last_action_failed = not ok
                        history.append(entry)
                        await send_event({"event": "action", "entry": entry})
                        if last_action_failed:
                            await send_event(
                                {
                                    "event": "chain_aborted",
                                    "reason": f"Stopping chain after failed step: {entry}",
                                }
                            )
                            break

                if finished:
                    return {"ok": True, "history": history}
                await asyncio.sleep(0.4)

        return {"ok": True, "history": history}
    except Exception as exc:
        print(f"[DAEMON ERROR] {exc}", flush=True)
        await send_event({"event": "error", "error": str(exc)})
        return {"ok": False, "error": str(exc)}
    finally:
        driver.release_all_keys()
        _state["status"] = "idle"


async def voice_hotkey_loop():
    while True:
        await VOICE_TRIGGER_EVENT.wait()
        VOICE_TRIGGER_EVENT.clear()
        if _run_lock.locked():
            continue
        async with _run_lock:
            _state["status"] = "listening"
            transcript = await asyncio.to_thread(capture_voice_command, True)
            if transcript:
                await execute_goal(goal=transcript)
            else:
                _state["status"] = "idle"


async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        raw = await reader.readline()
        if not raw:
            return
        req = json.loads(raw.decode("utf-8"))
        cmd = req.get("cmd", "status")

        if cmd == "status":
            writer.write((json.dumps({"ok": True, **_state}) + "\n").encode("utf-8"))
            await writer.drain()
            return

        if cmd == "abort":
            ABORT_EVENT.set()
            PAUSE_EVENT.clear()
            driver.release_all_keys()
            _state["status"] = "aborted"
            writer.write(
                (json.dumps({"ok": True, "status": "aborted"}) + "\n").encode("utf-8")
            )
            await writer.drain()
            return

        if _run_lock.locked():
            writer.write(
                (json.dumps({"ok": False, "error": "busy", **_state}) + "\n").encode(
                    "utf-8"
                )
            )
            await writer.drain()
            return

        async with _run_lock:
            if cmd == "voice":
                _state["status"] = "listening"
                transcript = await asyncio.to_thread(capture_voice_command)
                if not transcript:
                    _state["status"] = "idle"
                    writer.write(
                        (
                            json.dumps({"ok": False, "error": "empty_transcript"})
                            + "\n"
                        ).encode("utf-8")
                    )
                    await writer.drain()
                    return
                result = await execute_goal(
                    goal=transcript,
                    app=req.get("app"),
                    mode=req.get("mode", DEFAULT_MODE),
                    provider=req.get("provider", DEFAULT_PROVIDER),
                    model=req.get("model"),
                    max_turns=int(req.get("max_turns", 3)),
                    writer=writer,
                )
            elif cmd == "run":
                result = await execute_goal(
                    goal=req.get("goal", ""),
                    app=req.get("app"),
                    mode=req.get("mode", DEFAULT_MODE),
                    provider=req.get("provider", DEFAULT_PROVIDER),
                    model=req.get("model"),
                    max_turns=int(req.get("max_turns", 3)),
                    writer=writer,
                )
            else:
                result = {"ok": False, "error": f"unknown_cmd: {cmd}"}

            writer.write(
                (json.dumps({"event": "result", **result}) + "\n").encode("utf-8")
            )
            await writer.drain()
    except Exception as exc:
        print(f"[DAEMON CONN ERROR] {exc}", flush=True)
    finally:
        writer.close()
        await writer.wait_closed()


async def main():
    SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
    if SOCKET_PATH.exists():
        SOCKET_PATH.unlink()

    print("[DAEMON] Preloading Whisper model into RAM...", flush=True)
    await asyncio.to_thread(get_whisper_model)
    print("[DAEMON] Whisper warm in RAM.", flush=True)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    ks_task = asyncio.create_task(start_killswitch())
    voice_task = asyncio.create_task(voice_hotkey_loop())
    server = await asyncio.start_unix_server(handle_conn, path=str(SOCKET_PATH))
    os.chmod(SOCKET_PATH, 0o600)
    print(f"[DAEMON] Listening on {SOCKET_PATH}", flush=True)

    try:
        await stop_event.wait()
    finally:
        server.close()
        await server.wait_closed()
        if SOCKET_PATH.exists():
            SOCKET_PATH.unlink()
        ks_task.cancel()
        voice_task.cancel()
        await asyncio.gather(ks_task, voice_task, return_exceptions=True)
        driver.close()
        print("[DAEMON] Stopped cleanly.", flush=True)


if __name__ == "__main__":
    asyncio.run(main())