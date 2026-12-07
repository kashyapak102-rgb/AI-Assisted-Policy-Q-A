"""Tiny helper the setup scripts use to edit .env safely on macOS and Windows.

python scripts/env_tool.py ensure-secret        # writes a random JWT_SECRET if empty
python scripts/env_tool.py set KEY VALUE         # sets KEY=VALUE
python scripts/env_tool.py get KEY               # prints the value
"""
import re
import secrets
import sys
from pathlib import Path

ENV = Path(__file__).resolve().parent.parent / ".env"


def set_key(key: str, value: str) -> None:
    text = ENV.read_text(encoding="utf-8") if ENV.exists() else ""
    line = f"{key}={value.strip()}"
    if re.search(rf"(?m)^{re.escape(key)}=.*$", text):
        text = re.sub(rf"(?m)^{re.escape(key)}=.*$", lambda _: line, text)
    else:
        text += ("" if text.endswith("\n") or not text else "\n") + line + "\n"
    ENV.write_text(text, encoding="utf-8")


def get_key(key: str) -> str:
    text = ENV.read_text(encoding="utf-8") if ENV.exists() else ""
    m = re.search(rf"(?m)^{re.escape(key)}=(.*)$", text)
    return m.group(1).strip() if m else ""


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "ensure-secret":
        if not get_key("JWT_SECRET"):
            set_key("JWT_SECRET", secrets.token_hex(32))
    elif cmd == "set" and len(sys.argv) == 4:
        set_key(sys.argv[2], sys.argv[3])
    elif cmd == "get" and len(sys.argv) == 3:
        print(get_key(sys.argv[2]))
    else:
        print(__doc__)
        sys.exit(1)
