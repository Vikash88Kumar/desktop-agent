import asyncio
import time
import evdev
from evdev import ecodes

ABORT_EVENT = asyncio.Event()
PAUSE_EVENT = asyncio.Event()
VOICE_TRIGGER_EVENT = asyncio.Event()

VIRTUAL_DEVICE_NAME = "desktop-agent-virtual-input"


def find_keyboards():
    keyboards = []
    for path in evdev.list_devices():
        dev = evdev.InputDevice(path)
        if dev.name == VIRTUAL_DEVICE_NAME:
            continue
        caps = dev.capabilities().get(ecodes.EV_KEY, [])
        if ecodes.KEY_ESC in caps and ecodes.KEY_A in caps:
            keyboards.append(dev)
    return keyboards


async def watch_keyboard(dev, double_tap_window=0.8):
    last_esc = 0.0
    async for event in dev.async_read_loop():
        if event.type != ecodes.EV_KEY or event.value != 1:
            continue

        if event.code == ecodes.KEY_ESC:
            now = time.monotonic()
            if now - last_esc <= double_tap_window:
                print("\n[KILLSWITCH] Double-Esc detected! Aborting all actions.", flush=True)
                ABORT_EVENT.set()
            last_esc = now

        elif event.code == ecodes.KEY_F9:
            if PAUSE_EVENT.is_set():
                PAUSE_EVENT.clear()
                print("[KILLSWITCH] Resumed.", flush=True)
            else:
                PAUSE_EVENT.set()
                print("[KILLSWITCH] Paused. Press F9 to resume.", flush=True)

        elif event.code == ecodes.KEY_RIGHTALT:
            VOICE_TRIGGER_EVENT.set()
            print("[KILLSWITCH] Voice trigger fired.", flush=True)


async def start_killswitch():
    kbs = find_keyboards()
    if not kbs:
        raise RuntimeError(
            "No keyboard devices accessible. Did you log out/in after adding to 'input' group?"
        )
    print(f"[KILLSWITCH] Armed on {len(kbs)} keyboard device(s). Press Esc twice to abort.", flush=True)
    await asyncio.gather(*(watch_keyboard(kb) for kb in kbs))


if __name__ == "__main__":
    async def demo():
        task = asyncio.create_task(start_killswitch())
        await ABORT_EVENT.wait()
        task.cancel()

    asyncio.run(demo())