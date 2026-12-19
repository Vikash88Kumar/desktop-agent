# killswitch.py
import asyncio
import time
import evdev
from evdev import ecodes

ABORT_EVENT = asyncio.Event()

# Add alongside ABORT_EVENT
PAUSE_EVENT = asyncio.Event()
VOICE_TRIGGER_EVENT = asyncio.Event()

def find_keyboards():
    keyboards = []
    for path in evdev.list_devices():
        dev = evdev.InputDevice(path)
        caps = dev.capabilities().get(ecodes.EV_KEY, [])
        if ecodes.KEY_ESC in caps and ecodes.KEY_A in caps:
            keyboards.append(dev)
    return keyboards


async def watch_keyboard(dev, double_tap_window=0.8):
    last_esc = 0.0
    async for event in dev.async_read_loop():
        if event.type != ecodes.EV_KEY or event.value != 1:
            continue

    # Double-Esc hard abort (keep your existing double-Esc code here)
        if event.code == ecodes.KEY_ESC:
            ...

    # Toggle pause with F9
        elif event.code == ecodes.KEY_F9:
            if PAUSE_EVENT.is_set():
                PAUSE_EVENT.clear()
                print("[KILLSWITCH] Resumed.", flush=True)
            else:
                PAUSE_EVENT.set()
                print("[KILLSWITCH] Paused. Press F9 to resume.", flush=True)

    # Trigger voice command on Right Alt
        elif event.code == ecodes.KEY_RIGHTALT:
            VOICE_TRIGGER_EVENT.set()
            print("[KILLSWITCH] Voice trigger fired.", flush=True)
            if event.type == ecodes.EV_KEY and event.code == ecodes.KEY_ESC and event.value == 1:
                now = time.monotonic()
                if now - last_esc <= double_tap_window:
                    print("\n[KILLSWITCH] Double-Esc detected! Aborting all actions.")
                    ABORT_EVENT.set()
                last_esc = now
            # Toggle pause with F9
            if event.code == ecodes.KEY_F9 and event.value == 1:
                if PAUSE_EVENT.is_set():
                    PAUSE_EVENT.clear()
                    print("[KILLSWITCH] Resumed.", flush=True)
            else:
                PAUSE_EVENT.set()
                print("[KILLSWITCH] Paused. Press F9 to resume.", flush=True)

            # Trigger voice command on Right Alt tap (or double-tap)
            if event.code == ecodes.KEY_RIGHTALT and event.value == 1:
                VOICE_TRIGGER_EVENT.set()
                print("[KILLSWITCH] Voice trigger fired.", flush=True)


async def start_killswitch():
    kbs = find_keyboards()
    if not kbs:
        raise RuntimeError("No keyboard devices accessible. Did you log out/in after adding to 'input' group?")
    print(f"[KILLSWITCH] Armed on {len(kbs)} keyboard device(s). Press Esc twice to abort.")
    await asyncio.gather(*(watch_keyboard(kb) for kb in kbs))


if __name__ == "__main__":
    async def demo():
        task = asyncio.create_task(start_killswitch())
        await ABORT_EVENT.wait()
        task.cancel()

    asyncio.run(demo())