"""Cody MCP: a single `run` tool that drives the Cody CLI.

    AI client -> MCP -> run(command) -> cody CLI -> code ops | playwright-cli
"""

import argparse
import multiprocessing
import os
import re
import sys
import threading

if __name__ == "__main__":
    multiprocessing.freeze_support()
    if len(sys.argv) > 1 and sys.argv[1] == "--graphify-worker":
        from cody_cli.graph_worker import main as _graph_worker_main
        sys.exit(_graph_worker_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        from cody_cli.main import dispatch as _cli_dispatch
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        _cli_output = _cli_dispatch(sys.argv[2:])
        print(_cli_output)
        sys.exit(1 if _cli_output.startswith("ERR ") else 0)
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


from fastmcp import Context, FastMCP
from fastmcp.utilities.types import Image

import app_paths
from cody_cli.browser_cmds import screenshot_paths
from cody_cli.common import (
    reset_session, reset_workspace, set_payloads, set_session, set_workspace, split_line,
)
from cody_cli.main import HELP, dispatch, parse_line
from owner_auth import build_auth

if app_paths.FROZEN:
    os.environ["PATH"] = str(app_paths.resource_dir() / "bin") + os.pathsep + os.environ.get("PATH", "")

MAX_INLINE_IMAGES = 3
MAX_INLINE_BYTES = 1_500_000                  # bigger screenshots stay path-only
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def _with_images(output: str):
    """`b screenshot` saves a file on the server's disk, which a remote agent can't
    open. Attach it as MCP image content so the agent actually sees it; the path
    stays in the text as a fallback for clients that don't render images."""
    images = []
    for path in screenshot_paths(output)[:MAX_INLINE_IMAGES]:
        try:
            if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file() and path.stat().st_size <= MAX_INLINE_BYTES:
                images.append(Image(path=str(path)))
        except OSError:
            continue
    return [output, *images] if images else output


INSTRUCTIONS = (
    "One tool: run(command), a Cody CLI line, e.g. `read src/app.py:40-80`. "
    "Use `help` for the full command list."
)

mcp = FastMCP("Cody", instructions=INSTRUCTIONS)

TOOL_DESCRIPTION = (
    "Run one Cody CLI command: find glob read sym tree edit medit new append rm undo err sh proc check batch ws graph b stats. "
    "Put `-ws NAME|PATH` first. Multi-line text goes on the lines after the command (`-new -`, or `<<TAG`). "
    "Chain several reads/finds/edits in one `batch` call. `help CMD` for details."
)

RAW_HEADS = ("sh", "batch", "proc", "check")


def _prefix_argv(line: str) -> list[str] | None:
    """Fallback when shlex chokes (e.g. an apostrophe inside PowerShell text).
    sh/batch/proc read the raw line themselves, so only `[--ws NAME] <cmd>` has
    to tokenize. Returns None for any other command so it still errors loudly."""
    match = re.match(r"^(--?ws\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+)?(\w+)(?:\s|$)", line)
    if not match or match.group(2) not in RAW_HEADS:
        return None
    prefix = split_line(match.group(1)) if match.group(1) else []
    return prefix + [match.group(2)]


_WS_ALONE = re.compile(r"--?ws\s+(?:\"[^\"]*\"|'[^']*'|\S+)")


def _log_run(line: str, payload: str) -> None:
    rows = [f"[run] {line}"]
    if payload.strip():
        body = payload.replace("\r\n", "\n").rstrip("\n").split("\n")
        rows.append(f"[payload] {len(body)} lines, {len(payload)} chars")
        rows.extend(f"  | {row}" for row in body)
    text = "\n".join(rows) + "\n"
    try:
        sys.stderr.write(text)
    except UnicodeEncodeError:
        sys.stderr.write(text.encode("ascii", "replace").decode("ascii"))
    sys.stderr.flush()


_CMD_NAMES = "find|glob|read|sym|tree|edit|medit|new|append|rm|undo|err|sh|proc|check|ws|graph|b|stats"
_WS_TOKEN = r"(?:\"[^\"]*\"|'[^']*'|(?:(?!\\n)\S)+)"
_CMD_START = re.compile(r"\s*(?:--?ws\s+" + _WS_TOKEN + r"\s+)?(?:" + _CMD_NAMES + r")(?:\s|$)")
_LIT_NL = re.compile(r"(?<!\\)\\n")
_LIT_WS = re.compile(r"^(--?ws\s+" + _WS_TOKEN + r")\\n(?=\s*\w)")
_LIT_BATCH = re.compile(r"^(?:--?ws\s+" + _WS_TOKEN + r"\s+)?batch(?:\s|$)")
_RAW_TAIL = re.compile(r"(?:^|\s)--?(?:new|old|content|expect|script)\s+-\s*$")
_HEREDOC = re.compile(r"<<([A-Za-z_]\w*)(?=\s|$)")


def _line_opens(line: str):
    if _RAW_TAIL.search(line):
        return True
    return _HEREDOC.findall(line)


def _fix_newlines(text: str) -> str:
    if "\n" in text or "\\n" not in text:
        return text
    text = _LIT_WS.sub(r"\1 ", text, count=1)
    parts = _LIT_NL.split(text)
    if len(parts) == 1:
        return text
    opens = _line_opens(parts[0])
    if not opens and not _LIT_BATCH.match(parts[0]):
        return text
    out = parts[0]
    raw = opens is True
    tags = [] if raw else list(opens)
    for part in parts[1:]:
        if raw:
            out += "\n" + part
        elif tags:
            out += "\n" + part
            if part.strip() == tags[0]:
                tags.pop(0)
        elif _CMD_START.match(part):
            out += "\n" + part
            found = _line_opens(part)
            raw = found is True
            tags = [] if raw else list(found)
        else:
            out += "\\n" + part
    return out


@mcp.tool(description=TOOL_DESCRIPTION, output_schema=None)     # no schema: the reply may be text + image content
def run(command: str, ctx: Context | None = None) -> str | list:
    text = _fix_newlines((command or "").lstrip())
    line, _, payload = text.partition("\n")
    line = line.strip()
    if _WS_ALONE.fullmatch(line) and payload.strip():        # `--ws X` alone, command on the next line
        next_line, _, payload = payload.lstrip("\r\n").partition("\n")
        line = f"{line} {next_line.strip()}".strip()
    if not line:
        return HELP
    if line.startswith("cody "):
        line = line[5:]
    try:
        argv = parse_line(line)
    except ValueError as error:
        argv = _prefix_argv(line)
        if argv is None:
            return f"ERR could not parse command: {error}"
    _log_run(line, payload)
    ws_token = set_workspace("")
    session_token = set_session(getattr(ctx, "session_id", "") if ctx is not None else "")
    set_payloads(payload if payload.strip() else None)
    try:
        return _with_images(dispatch(argv, raw=line))
    finally:
        set_payloads(None)
        reset_session(session_token)
        reset_workspace(ws_token)


def _print_banner() -> None:
    width = 77
    art = ("▄▀▀ █▀█ █▀▄ █▄█  █▀▄▀█ ▄▀▀ █▀█", "▀▄▄ █▄█ █▄▀  █   █ ▀ █ ▀▄▄ █▀▀")
    rows = ["", "", art[0], art[1], "", "", "Cody MCP", ""]
    lines = ["┌" + "─" * width + "┐"]
    lines += ["│" + row.center(width) + "│" for row in rows]
    lines.append("└" + "─" * width + "┘")
    print("\n".join(lines), file=sys.stderr, flush=True)

def _warm_up() -> None:
    def work() -> None:
        try:
            import subprocess
            subprocess.run(["rg", "--version"], capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            from code_engine.languages import get_parser
            for suffix in (".py", ".ts", ".dart", ".java"):
                get_parser("x" + suffix).parse(b"x")
        except Exception:
            pass
    threading.Thread(target=work, daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description="Cody MCP (single run tool)")
    parser.add_argument("--transport", default="streamable-http",
                        choices=("streamable-http", "sse", "stdio"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8002)
    parser.add_argument("--path", default=os.environ.get("CODY_MCP_PATH", "/mcp"))
    parser.add_argument("--auth-mode", choices=("password", "token"))
    arguments = parser.parse_args()
    _warm_up()
    if arguments.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        provider, creds = build_auth(arguments.port, arguments.auth_mode)
        _print_banner()
        if provider is not None:
            mcp.auth = provider
            if creds is None:
                print("[auth] Bearer token required", file=sys.stderr, flush=True)
            else:
                print(f"[auth] OAuth enabled | server url: {creds['url']}/mcp", file=sys.stderr, flush=True)
        else:
            print("[auth] disabled (CODY_AUTH=off): anyone with the URL can run commands", file=sys.stderr, flush=True)

        mcp.run(transport=arguments.transport, host=arguments.host, port=arguments.port, path=arguments.path, show_banner=False)


if __name__ == "__main__":
    main()
