"""Small helpers shared by read.py, remote.py and providers.py."""
import hashlib
import json
import math
import os
import tempfile


def text(value, limit=48):
    return str(value)[:limit] if isinstance(value, (str, int, float)) else ""


def money(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and 0 <= parsed < 10**9 else None


def stamp_seconds(value):
    """A Unix time in seconds or milliseconds as seconds, or 0."""
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(number) or number <= 0:
        return 0.0
    seconds = number / 1000 if number > 10**11 else number
    return seconds if seconds < 10**11 else 0.0


def state_dir():
    """$XDG_STATE_HOME/omarchy-agent-stats, where this plugin keeps its files."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "omarchy-agent-stats")


def read_json(stream, limit=2_000_000):
    body = stream.read(limit + 1)
    if len(body) > limit:
        raise ValueError("JSON exceeds size limit")
    try:
        return json.loads(body)
    except RecursionError as error:
        raise ValueError("JSON nesting exceeds limit") from error


def load_json(path):
    try:
        with open(path, "rb") as fh:
            data = read_json(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    """Write atomically, owner-only."""
    tmp = None
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp.")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, allow_nan=False)
        os.replace(tmp, path)
        return True
    except (OSError, ValueError):
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def claude_oauth():
    config = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
    oauth = load_json(os.path.join(os.path.expanduser(config), ".credentials.json")).get("claudeAiOauth")
    return oauth if isinstance(oauth, dict) else {}


def credential_id(token):
    """Fingerprint a credential to detect a change without caching the secret."""
    if not isinstance(token, str) or not 0 < len(token) < 4096 or not token.isascii() or not token.isprintable() or " " in token:
        return ""
    return hashlib.sha256(token.encode("ascii")).hexdigest()
