import threading
import time
from evdev import AbsInfo, UInput, ecodes

DEFAULT_W = 1920
DEFAULT_H = 1080
ABS_MAX = 65535

KEY_MAP = {
    "enter": ecodes.KEY_ENTER,
    "return": ecodes.KEY_ENTER,
    "tab": ecodes.KEY_TAB,
    "esc": ecodes.KEY_ESC,
    "escape": ecodes.KEY_ESC,
    "backspace": ecodes.KEY_BACKSPACE,
    "delete": ecodes.KEY_DELETE,
    "insert": ecodes.KEY_INSERT,
    "home": ecodes.KEY_HOME,
    "end": ecodes.KEY_END,
    "pageup": ecodes.KEY_PAGEUP,
    "pagedown": ecodes.KEY_PAGEDOWN,
    "space": ecodes.KEY_SPACE,
    "up": ecodes.KEY_UP,
    "down": ecodes.KEY_DOWN,
    "left": ecodes.KEY_LEFT,
    "right": ecodes.KEY_RIGHT,
    "ctrl": ecodes.KEY_LEFTCTRL,
    "shift": ecodes.KEY_LEFTSHIFT,
    "alt": ecodes.KEY_LEFTALT,
    "super": ecodes.KEY_LEFTMETA,
    "grave": ecodes.KEY_GRAVE,
    "/": ecodes.KEY_SLASH,
    "slash": ecodes.KEY_SLASH,
}

for n in range(1, 13):
    KEY_MAP[f"f{n}"] = getattr(ecodes, f"KEY_F{n}")
for ch in "abcdefghijklmnopqrstuvwxyz":
    KEY_MAP[ch] = getattr(ecodes, f"KEY_{ch.upper()}")
for d in "0123456789":
    KEY_MAP[d] = getattr(ecodes, f"KEY_{d}")

SHIFT_CHARS = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
    "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
    "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\",
    ":": ";", '"': "'", "<": ",", ">": ".", "?": "/",
    "~": "grave",
}
PLAIN_PUNCT = {
    "-": ecodes.KEY_MINUS, "=": ecodes.KEY_EQUAL, "[": ecodes.KEY_LEFTBRACE,
    "]": ecodes.KEY_RIGHTBRACE, "\\": ecodes.KEY_BACKSLASH, ";": ecodes.KEY_SEMICOLON,
    "'": ecodes.KEY_APOSTROPHE, ",": ecodes.KEY_COMMA, ".": ecodes.KEY_DOT,
    "/": ecodes.KEY_SLASH, "`": ecodes.KEY_GRAVE, " ": ecodes.KEY_SPACE,
    "\n": ecodes.KEY_ENTER, "\t": ecodes.KEY_TAB,
}


class InputDriver:
    def __init__(self, screen_w: int = DEFAULT_W, screen_h: int = DEFAULT_H):
        self.screen_w = screen_w
        self.screen_h = screen_h
        self._held_keys: set[int] = set()
        self._ui: UInput | None = None
        self._lock = threading.RLock()

    def _ensure_device(self) -> UInput:
        with self._lock:
            if self._ui is not None:
                return self._ui
            cap = {
                ecodes.EV_KEY: list(
                    set(KEY_MAP.values())
                    | set(PLAIN_PUNCT.values())
                    | {ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE}
                ),
                ecodes.EV_ABS: [
                    (ecodes.ABS_X, AbsInfo(value=0, min=0, max=ABS_MAX, fuzz=0, flat=0, resolution=0)),
                    (ecodes.ABS_Y, AbsInfo(value=0, min=0, max=ABS_MAX, fuzz=0, flat=0, resolution=0)),
                ],
                ecodes.EV_REL: [ecodes.REL_WHEEL],
            }
            self._ui = UInput(cap, name="desktop-agent-virtual-input")
            time.sleep(0.15)
            return self._ui

    def _to_abs(self, x: int, y: int) -> tuple[int, int]:
        w = max(1, self.screen_w)
        h = max(1, self.screen_h)
        cx = max(0, min(w, int(x)))
        cy = max(0, min(h, int(y)))
        ax = int(round((cx / w) * ABS_MAX))
        ay = int(round((cy / h) * ABS_MAX))
        return ax, ay

    def _key_down(self, code: int):
        ui = self._ensure_device()
        ui.write(ecodes.EV_KEY, code, 1)
        ui.syn()
        self._held_keys.add(code)

    def _key_up(self, code: int):
        ui = self._ensure_device()
        ui.write(ecodes.EV_KEY, code, 0)
        ui.syn()
        self._held_keys.discard(code)

    def release_all_keys(self):
        with self._lock:
            if self._ui is None or not self._held_keys:
                return
            for code in list(self._held_keys):
                try:
                    self._ui.write(ecodes.EV_KEY, code, 0)
                except Exception:
                    pass
            try:
                self._ui.syn()
            except Exception:
                pass
            self._held_keys.clear()

    def click(self, x: int, y: int, button: str = "left"):
        with self._lock:
            ui = self._ensure_device()
            ax, ay = self._to_abs(x, y)
            btn = {
                "left": ecodes.BTN_LEFT,
                "right": ecodes.BTN_RIGHT,
                "middle": ecodes.BTN_MIDDLE,
            }.get(button, ecodes.BTN_LEFT)

            ui.write(ecodes.EV_ABS, ecodes.ABS_X, ax)
            ui.write(ecodes.EV_ABS, ecodes.ABS_Y, ay)
            ui.syn()
            time.sleep(0.03)
            self._key_down(btn)
            time.sleep(0.04)
            self._key_up(btn)
            print(f"[DRIVE] Clicked ({int(x)}, {int(y)}) [{button}]", flush=True)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        steps: int = 12,
        step_delay: float = 0.015,
        button: str = "left",
    ):
        with self._lock:
            ui = self._ensure_device()
            sx, sy = self._to_abs(x1, y1)
            ex, ey = self._to_abs(x2, y2)
            btn = {
                "left": ecodes.BTN_LEFT,
                "right": ecodes.BTN_RIGHT,
                "middle": ecodes.BTN_MIDDLE,
            }.get(button, ecodes.BTN_LEFT)

            ui.write(ecodes.EV_ABS, ecodes.ABS_X, sx)
            ui.write(ecodes.EV_ABS, ecodes.ABS_Y, sy)
            ui.syn()
            time.sleep(0.03)
            self._key_down(btn)
            time.sleep(0.04)

            total = max(1, steps)
            for i in range(1, total + 1):
                t = i / total
                cx = int(round(sx + (ex - sx) * t))
                cy = int(round(sy + (ey - sy) * t))
                ui.write(ecodes.EV_ABS, ecodes.ABS_X, cx)
                ui.write(ecodes.EV_ABS, ecodes.ABS_Y, cy)
                ui.syn()
                time.sleep(step_delay)

            self._key_up(btn)
            print(f"[DRIVE] Drag ({int(x1)}, {int(y1)}) -> ({int(x2)}, {int(y2)}) [{button}]", flush=True)

    def hotkey(self, combo: str) -> bool:
        parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
        unknown = [p for p in parts if p not in KEY_MAP]
        if unknown:
            print(f"[DRIVE] Unknown hotkey token(s): {unknown}", flush=True)
            return False
        codes = [KEY_MAP[p] for p in parts]
        if not codes:
            return False
        with self._lock:
            for c in codes:
                self._key_down(c)
                time.sleep(0.02)
            for c in reversed(codes):
                self._key_up(c)
                time.sleep(0.02)
        print(f"[DRIVE] Hotkey {combo!r}", flush=True)
        return True

    def type_text(self, text: str, delay: float = 0.015):
        skipped = []
        with self._lock:
            for ch in text:
                if ch in SHIFT_CHARS:
                    key_name = SHIFT_CHARS[ch]
                    code = KEY_MAP[key_name]
                    self._key_down(ecodes.KEY_LEFTSHIFT)
                    self._key_down(code)
                    self._key_up(code)
                    self._key_up(ecodes.KEY_LEFTSHIFT)
                elif ch.isupper() and ch.lower() in KEY_MAP:
                    code = KEY_MAP[ch.lower()]
                    self._key_down(ecodes.KEY_LEFTSHIFT)
                    self._key_down(code)
                    self._key_up(code)
                    self._key_up(ecodes.KEY_LEFTSHIFT)
                elif ch in PLAIN_PUNCT:
                    code = PLAIN_PUNCT[ch]
                    self._key_down(code)
                    self._key_up(code)
                elif ch in KEY_MAP:
                    code = KEY_MAP[ch]
                    self._key_down(code)
                    self._key_up(code)
                else:
                    skipped.append(ch)
                time.sleep(delay)
        if skipped:
            print(f"[DRIVE] Skipped unsupported char(s): {''.join(sorted(set(skipped)))!r}", flush=True)
        print(f"[DRIVE] Typed {len(text) - len(skipped)}/{len(text)} chars", flush=True)

    def scroll(self, dy: int):
        with self._lock:
            ui = self._ensure_device()
            ui.write(ecodes.EV_REL, ecodes.REL_WHEEL, int(dy))
            ui.syn()
        print(f"[DRIVE] Scroll dy={dy}", flush=True)

    def close(self):
        with self._lock:
            self.release_all_keys()
            if self._ui is not None:
                try:
                    self._ui.close()
                except Exception:
                    pass
                self._ui = None


driver = InputDriver()