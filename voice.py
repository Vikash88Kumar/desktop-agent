import re
import time
import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel

SAMPLE_RATE = 16000
_model = None

APP_MAP = {
    "calculator": ("calculator", "gnome-calculator"),
    "text editor": ("text-editor", "gnome-text-editor"),
    "notepad": ("text-editor", "gnome-text-editor"),
    "files": ("nautilus", "nautilus"),
    "firefox": ("firefox", "firefox"),
    "vs code": ("code", "code"),
    "terminal": ("gnome-terminal-server", "gnome-terminal"),
}


def get_whisper_model():
    global _model
    if _model is None:
        print("[VOICE] Loading Whisper 'base.en' model (first run downloads ~140 MB)...", flush=True)
        _model = WhisperModel("base.en", device="cpu", compute_type="int8")
    return _model


def capture_voice_command(
    auto_start: bool = False,
    silence_threshold: float = 0.015,
    silence_duration: float = 1.2,
    max_seconds: float = 10.0,
) -> str:
    frames = []
    speech_started = False
    last_voice_time = time.monotonic()

    def callback(indata, frame_count, time_info, status):
        nonlocal speech_started, last_voice_time
        frames.append(indata.copy())
        if auto_start:
            chunk = indata.astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(chunk ** 2)))
            if rms > silence_threshold:
                speech_started = True
                last_voice_time = time.monotonic()

    if auto_start:
        print("[VOICE] Listening (speak now, stops on silence)...", flush=True)
        start = time.monotonic()
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16", callback=callback):
            while True:
                time.sleep(0.1)
                now = time.monotonic()
                if speech_started and (now - last_voice_time) >= silence_duration:
                    break
                if (now - start) >= max_seconds:
                    break
    else:
        input("\n[VOICE] Press Enter to START speaking...")
        print("[VOICE] Listening... Press Enter to STOP.", flush=True)
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16", callback=callback):
            input()

    if not frames:
        return ""

    audio = np.concatenate(frames, axis=0).flatten().astype(np.float32) / 32768.0
    if audio.size < int(SAMPLE_RATE * 0.3):
        return ""

    model = get_whisper_model()
    segments, _ = model.transcribe(audio, beam_size=5)
    transcript = " ".join(seg.text.strip() for seg in segments).strip()

    print(f"[VOICE] Heard: {transcript!r}", flush=True)
    return transcript


def detect_target_app(transcript: str) -> tuple[str | None, str | None]:
    lowered = transcript.lower()
    for spoken_name, (app_name, binary) in APP_MAP.items():
        if re.search(rf"\b{re.escape(spoken_name)}\b", lowered):
            return app_name, binary
    return None, None