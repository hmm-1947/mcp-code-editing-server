import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from urllib import error, parse, request

import app_paths
from version import VERSION

SITE_URL = "https://mcper.rnaserver.me"
LATEST_URL = SITE_URL + "/latest.json"
PUBLIC_KEY = "KasYVgte/pdkDfKHujHoL3+Et1YPxRLIYwxHE9uVfl8="


def platform_key():
    if sys.platform == "win32":
        return "win"
    if sys.platform == "darwin":
        return "mac"
    return "linux"


def install_id():
    path = app_paths.data_dir() / "install_id"
    try:
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    value = str(uuid.uuid4())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
    except OSError:
        pass
    return value


def parse_version(text):
    return tuple(int(x) for x in re.findall(r"\d+", text.split("-")[0])[:3])


def check(timeout=8):
    plat = platform_key()
    query = parse.urlencode({"id": install_id(), "v": VERSION, "os": plat})
    req = request.Request(f"{LATEST_URL}?{query}", headers={"User-Agent": f"CodyMCP/{VERSION}"})
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except (error.URLError, OSError, ValueError):
        return None
    entry = data.get(plat)
    if not entry:
        return None
    try:
        available = parse_version(entry["version"]) > parse_version(VERSION)
    except (KeyError, ValueError):
        return None
    return {
        "available": available,
        "current": VERSION,
        "version": entry["version"],
        "url": entry.get("url"),
        "sha256": entry.get("sha256"),
        "signature": entry.get("signature"),
        "size": entry.get("size"),
    }


EXT = {"win": ".exe", "mac": ".dmg", "linux": ".deb"}


def can_auto_install():
    return app_paths.FROZEN and sys.platform == "win32"


def verify_signature(info, digest_hex):
    signature = info.get("signature")
    if not signature:
        raise ValueError("This update is not signed, so it was not installed.")
    message = f"cody-update|{platform_key()}|{info['version']}|{digest_hex}".encode()
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(PUBLIC_KEY)).verify(
            base64.b64decode(signature), message
        )
    except (InvalidSignature, ValueError):
        raise ValueError("The update signature is invalid, so it was not installed.")


def download(info, progress=None):
    plat = platform_key()
    folder = Path(tempfile.gettempdir()) / "cody-update"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"cody-update-{info['version']}{EXT[plat]}"
    req = request.Request(info["url"], headers={"User-Agent": f"CodyMCP/{VERSION}"})
    digest = hashlib.sha256()
    done = 0
    total = info.get("size") or 0
    with request.urlopen(req, timeout=30) as resp, open(target, "wb") as out:
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    expected = info.get("sha256")
    if expected and digest.hexdigest() != expected:
        target.unlink(missing_ok=True)
        raise ValueError("The download is corrupted (checksum mismatch). Please try again.")
    try:
        verify_signature(info, digest.hexdigest())
    except ValueError:
        target.unlink(missing_ok=True)
        raise
    return target



def install(path):
    plat = platform_key()
    if plat == "win":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            [str(path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/relaunch=1"],
            creationflags=flags,
            close_fds=True,
        )
        return "restart"
    if plat == "mac":
        subprocess.Popen(["open", str(path)])
        return "Drag Cody into Applications to finish, then open it again."
    return f"Downloaded to {path}. Install it with: sudo apt install {path}"
