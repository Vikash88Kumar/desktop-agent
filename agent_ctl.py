import argparse
import json
import os
import socket
from pathlib import Path

SOCKET_PATH = Path(
    os.getenv("DESKTOP_AGENT_SOCK", f"/run/user/{os.getuid()}/desktop-agent.sock")
)


def send_request(payload: dict):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(str(SOCKET_PATH))
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        with sock.makefile("r", encoding="utf-8") as reader:
            for line in reader:
                line = line.strip()
                if line:
                    print(line, flush=True)


def main():
    parser = argparse.ArgumentParser(description="Control desktop-agent daemon")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("abort")

    p_run = sub.add_parser("run")
    p_run.add_argument("goal")
    p_run.add_argument("--app", default=None)
    p_run.add_argument("--mode", choices=["dry-run", "background", "drive"], default="background")
    p_run.add_argument("--provider", choices=["demo", "gemini"], default="gemini")
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--max-turns", type=int, default=3)

    p_voice = sub.add_parser("voice")
    p_voice.add_argument("--app", default=None)
    p_voice.add_argument("--mode", choices=["dry-run", "background"], default="background")
    p_voice.add_argument("--provider", choices=["demo", "gemini"], default="gemini")
    p_voice.add_argument("--model", default=None)
    p_voice.add_argument("--max-turns", type=int, default=3)

    args = parser.parse_args()
    send_request(vars(args))


if __name__ == "__main__":
    main()