import base64
import io
import subprocess
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

_prev_action_thumb: np.ndarray | None = None
_last_sent_thumb: np.ndarray | None = None


def reset_vision_state():
    global _prev_action_thumb, _last_sent_thumb
    _prev_action_thumb = None
    _last_sent_thumb = None


def capture_screen_jpeg(
    max_width: int = 1280,
    quality: int = 80,
) -> tuple[bytes | None, np.ndarray | None, tuple[int, int, int, int]]:
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        res = subprocess.run(
            ["gnome-screenshot", "-f", str(tmp_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if res.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            return None, None, (0, 0, 0, 0)

        with Image.open(tmp_path) as img:
            img = img.convert("RGB")
            orig_w, orig_h = img.size

            if img.width > max_width:
                ratio = max_width / img.width
                img = img.resize(
                    (max_width, int(img.height * ratio)), Image.Resampling.LANCZOS
                )

            img_w, img_h = img.size
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            jpeg_bytes = buf.getvalue()

            thumb = np.asarray(
                img.resize((64, 36), Image.Resampling.BILINEAR), dtype=np.float32
            )
            return jpeg_bytes, thumb, (orig_w, orig_h, img_w, img_h)
    except Exception as exc:
        print(f"[VISION] Screen capture failed: {exc}", flush=True)
        return None, None, (0, 0, 0, 0)
    finally:
        tmp_path.unlink(missing_ok=True)


def should_attach_screenshot(
    elements: list[dict],
    last_action_failed: bool = False,
    diff_threshold: float = 0.5,
) -> tuple[str | None, float, tuple[int, int, int, int]]:
    global _prev_action_thumb, _last_sent_thumb
    needs_vision = len(elements) < 3 or last_action_failed

    jpeg_bytes, thumb, dims = capture_screen_jpeg()
    if jpeg_bytes is None or thumb is None:
        return None, 0.0, (0, 0, 0, 0)

    if _last_sent_thumb is not None:
        diff = float(np.mean(np.abs(thumb - _last_sent_thumb)))
    else:
        diff = 255.0

    _prev_action_thumb = thumb

    if needs_vision or diff >= diff_threshold:
        _last_sent_thumb = thumb
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        return b64, diff, dims
    return None, diff, dims


def measure_screen_diff() -> float:
    global _prev_action_thumb
    _, thumb, _ = capture_screen_jpeg()
    if thumb is None:
        return 0.0
    if _prev_action_thumb is None:
        _prev_action_thumb = thumb
        return 255.0
    diff = float(np.mean(np.abs(thumb - _prev_action_thumb)))
    _prev_action_thumb = thumb
    return diff