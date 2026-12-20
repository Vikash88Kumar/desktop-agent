# safety_gate.py
import asyncio
import re
import sys

COMMAND_RE = re.compile(
    r'^(?:(press)\s+#(\d+)|(type)\s+#(\d+)\s+"((?:\\.|[^"\\])*)"|(done))$',
    re.IGNORECASE,
)

RISKY_RE = re.compile(
    r"\b(close|minimize|maximize|delete|remove|send|pay|buy|purchase|transfer|checkout|submit|sudo|format|rm|uninstall|shutdown|reboot)\b",
    re.IGNORECASE,
)

RISKY_HOTKEYS = {"alt+f4", "ctrl+q", "ctrl+w", "super+l", "ctrl+alt+del"}

CLICK_RE = re.compile(r"^click\s+(\d{1,5})\s+(\d{1,5})$", re.IGNORECASE)
HOTKEY_RE = re.compile(r"^hotkey\s+([a-z0-9_+/]+)$", re.IGNORECASE)
SCROLL_RE = re.compile(r"^scroll\s+(-?\d{1,3})$", re.IGNORECASE)
TYPE_RAW_RE = re.compile(r'^type_raw\s+"(.*)"$', re.IGNORECASE)
DRAG_RE = re.compile(
    r"^drag\s+(\d{1,5})\s+(\d{1,5})\s+(\d{1,5})\s+(\d{1,5})$", re.IGNORECASE
)
WAIT_RE = re.compile(r"^wait\s+(\d{1,5})$", re.IGNORECASE)


def parse_command(raw_line: str):
    line = raw_line.strip()
    line = re.sub(r"^\s*(?:[-*]|\d+[.)])\s+", "", line).strip("`").strip()

    m = WAIT_RE.match(line)
    if m:
        ms = max(50, min(10000, int(m.group(1))))
        return {"action": "wait", "ms": ms}

    m = SCROLL_RE.match(line)
    if m:
        return {"action": "scroll", "dy": int(m.group(1))}

    m = DRAG_RE.match(line)
    if m:
        return {
            "action": "drag",
            "x1": int(m.group(1)),
            "y1": int(m.group(2)),
            "x2": int(m.group(3)),
            "y2": int(m.group(4)),
        }

    m = TYPE_RAW_RE.match(line)
    if m:
        return {"action": "type_raw", "text": m.group(1)}

    m = CLICK_RE.match(line)
    if m:
        return {"action": "click", "x": int(m.group(1)), "y": int(m.group(2))}

    m = HOTKEY_RE.match(line)
    if m:
        return {"action": "hotkey", "combo": m.group(1).lower()}

    m = COMMAND_RE.match(line)
    if not m:
        return None
    if m.group(1):
        return {"action": "press", "id": int(m.group(2))}
    if m.group(3):
        text = m.group(5).replace('\\"', '"').replace("\\\\", "\\")
        return {"action": "type", "id": int(m.group(4)), "text": text}
    return {"action": "done"}


def evaluate_risk(cmd: dict, elements_by_id: dict) -> tuple[str, str]:
    action = cmd.get("action")
    if action in ("done", "wait", "scroll", "drag"):
        return "ok", ""

    if action == "hotkey":
        combo = cmd.get("combo", "")
        if combo in RISKY_HOTKEYS:
            return "confirm", f"Potentially destructive shortcut '{combo}'"
        return "ok", ""

    if action == "type_raw":
        match = RISKY_RE.search(cmd.get("text", ""))
        if match:
            return "confirm", f"Matched sensitive keyword '{match.group(0)}' in type_raw"
        return "ok", ""

    if action == "click":
        cx, cy = cmd.get("x", -1), cmd.get("y", -1)
        for el in elements_by_id.values():
            x, y, w, h = el.get("bbox", (0, 0, 0, 0))
            if w > 0 and h > 0 and x <= cx <= x + w and y <= cy <= y + h:
                match = RISKY_RE.search(el.get("name", ""))
                if match:
                    return (
                        "confirm",
                        f"Click ({cx}, {cy}) hits risky element '{el.get('name', '')}' ({match.group(0)})",
                    )
        return "ok", ""

    el = elements_by_id.get(cmd.get("id"))
    if not el:
        return "invalid", f"Element #{cmd.get('id')} is not in the current window snapshot."

    target_text = f"{el.get('name', '')} {cmd.get('text', '')}"
    match = RISKY_RE.search(target_text)
    if match:
        return "confirm", f"Matched sensitive keyword '{match.group(0)}' on '{el.get('name', '')}'"
    return "ok", ""


async def ainput(prompt: str) -> str:
    print(prompt, end="", flush=True)
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def on_readable():
        data = sys.stdin.readline()
        loop.remove_reader(sys.stdin)
        if not future.done():
            future.set_result(data)

    loop.add_reader(sys.stdin, on_readable)
    try:
        return await future
    except asyncio.CancelledError:
        loop.remove_reader(sys.stdin)
        raise


async def approve_if_needed(cmd: dict, elements_by_id: dict) -> bool:
    status, reason = evaluate_risk(cmd, elements_by_id)
    if status == "ok":
        return True
    if status == "invalid":
        print(f"[SAFETY] Skipping: {reason}")
        return False

    print(f"\n[SAFETY PAUSE] {reason}")
    ans = await ainput("Allow this action? [y/N]: ")
    return ans.strip().lower() == "y"