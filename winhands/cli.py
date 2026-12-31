"""winhands command line.

No arguments: run the MCP stdio server (what MCP clients launch; argparse is never touched on that path).
`winhands setup` registers the server with Claude Code and installs the skill; `winhands --version`.
"""
import json, pathlib, shutil, subprocess, sys
from importlib import resources


def _version():
    """Read here, not imported at the top: a folder named `winhands` in the working directory (the repo checked
    out next to the session, e.g. D:/Workspace/winhands) shadows the package as a namespace that never runs
    __init__.py, and a top-level `from . import __version__` then kills the MCP server before it starts."""
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("winhands")
    except PackageNotFoundError:
        return "unknown"


SKILL_PARTS = (".claude", "skills", "winhands")
EXTRA_SKILL_TARGETS = (
    (".gemini", "antigravity-cli", "skills", "winhands", "SKILL.md"),
    (".gemini", "skills", "winhands", "SKILL.md"),
    (".agents", "skills", "winhands", "SKILL.md"),
    (".codex", "skills", "winhands", "SKILL.md"),
    (".gemini", "antigravity-cli", "mcp", "winhands", "instructions.md"),
)


TRY = ("Use winhands to open Notepad and write a haiku about Windows",
       "Use winhands to work out 123 x 456 in the Calculator app",
       "Use winhands to open wikipedia.org in my browser, in the background, and sum up today's featured article")


def welcome(client="your MCP client"):
    """What a first-time user sees when setup ends: three things to paste, and how to stop it."""
    return "\n".join([f"Done. Restart {client}, then paste one of these:", "",
                      *(f"  {i}. {t}" for i, t in enumerate(TRY, 1)), "",
                      "Keep using your PC meanwhile. Ctrl + Left Alt + Q stops the action in progress;",
                      "between actions, interrupt the AI in its own window (Esc in Claude Code)."])


def command_for(executable=None):
    """argv that launches this winhands: `<python> -m winhands`. Never the winhands.exe launcher: it is unsigned and
    Windows App Control / Smart App Control can block it (one friend's PC did), while the interpreter keeps working."""
    return [executable or sys.executable, "-m", "winhands"]


def is_ephemeral(executable):
    """True for a throwaway uv environment (uvx, uv run --with): its path disappears when uv cleans its cache."""
    parts = [p.lower() for p in pathlib.PureWindowsPath(executable).parts]
    return "cache" in parts and any(p.startswith(("environments-v", "archive-v", "builds-v")) for p in parts)


def skill_text():
    return resources.files("winhands").joinpath("SKILL.md").read_text(encoding="utf-8")


def _warm():
    """Import the server once so the .pyc files exist: the first MCP start of a fresh install took ~7.7 s, with this ~1.5 s."""
    import importlib
    importlib.import_module("uiautomation")
    importlib.import_module("winhands.server")


def setup(remove=False, dry_run=False, home=None, which=shutil.which, run=subprocess.run, command=None, out=print, warm=None):
    """Register (or with remove=True unregister) the MCP server in Claude Code and the skill folder. Returns an exit code."""
    skill = pathlib.Path(home or pathlib.Path.home()).joinpath(*SKILL_PARTS)
    command = command or command_for()
    if not remove and is_ephemeral(command[0]):
        out("winhands is running from a temporary uvx environment, so there is no stable command to register.\n"
            "Run `uv tool install winhands` first, then `winhands setup`.")
        return 1
    claude = which("claude")
    tag = "(dry run) " if dry_run else ""

    def claude_mcp(*args):
        cmd = [claude, "mcp", *args]
        out(f"{tag}$ {' '.join(cmd)}")
        return None if dry_run else run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)

    if remove:
        if claude:
            claude_mcp("remove", "winhands", "--scope", "user")
        out(f"{tag}remove {skill}")
        if not dry_run:
            shutil.rmtree(skill, ignore_errors=True)
        out("Dry run finished. Nothing was changed." if dry_run else "Removed the MCP entry and the skill.")
        return 0

    out(f"{tag}install the skill into {skill}")
    if not dry_run:
        text = skill_text()
        skill.mkdir(parents=True, exist_ok=True)
        (skill / "SKILL.md").write_text(text, encoding="utf-8")
        base_home = pathlib.Path(home or pathlib.Path.home())
        for parts in EXTRA_SKILL_TARGETS:
            dest = base_home.joinpath(*parts)
            # Sync any additional client skill/instructions directories that already exist on this machine
            if dest.parent.parent.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")
    if claude:
        claude_mcp("remove", "winhands", "--scope", "user")  # re-running setup refreshes the entry; failure = it was not there
        r = claude_mcp("add", "winhands", "--scope", "user", "--", *command)
        if r is not None and r.returncode:
            out(f"`claude mcp add` failed (exit {r.returncode}): {(getattr(r, 'stderr', '') or '').strip()}")
            return 1
    else:
        out("Claude Code CLI not found. For other MCP clients add this server to their config:")
        out(json.dumps({"mcpServers": {"winhands": {"command": command[0], **({"args": command[1:]} if command[1:] else {})}}}, indent=2))
    if not dry_run:
        out("Warming up (so the first start in Claude Code is fast)...")
        try:
            (warm or _warm)()
        except Exception as e:  # best effort: a missing display or a broken import must not fail the setup
            out(f"Warm-up skipped: {e}")
    out("Dry run finished. Nothing was changed." if dry_run else welcome("Claude Code" if claude else "your MCP client"))
    return 0


def _shell():
    import win32com.client
    return win32com.client.Dispatch("WScript.Shell")


def _lnk(path, target, args, icon, workdir):
    s = _shell().CreateShortCut(str(path))
    s.TargetPath, s.Arguments, s.WorkingDirectory = target, args, workdir
    s.Description = "Exo, the winhands voice assistant"
    if pathlib.Path(icon).exists():
        s.IconLocation = icon
    s.Save()


def exo_shortcuts(executable=None, folders=None, make=_lnk, out=print):
    """Start Menu + Desktop shortcuts that open Exo with pythonw (no console window). Returns the .lnk paths."""
    pyw = pathlib.Path(executable or sys.executable).with_name("pythonw.exe")
    icon = str(resources.files("winhands").joinpath("exo", "ui", "icon.ico"))
    if folders is None:
        sh = _shell()
        folders = [pathlib.Path(sh.SpecialFolders("Programs")), pathlib.Path(sh.SpecialFolders("Desktop"))]
    links = []
    for folder in folders:
        link = pathlib.Path(folder) / "Exo.lnk"
        make(link, target=str(pyw), args="-m winhands.exo", icon=icon, workdir=str(pathlib.Path.home()))
        out(f"shortcut: {link}")
        links.append(link)
    return links


def main(argv=None, serve=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        if serve is None:
            from .server import main as serve
        serve()
        return 0
    import argparse
    p = argparse.ArgumentParser(prog="winhands", description="Computer use MCP server for Windows. Run without arguments to start it.")
    p.add_argument("--version", action="store_true", help="print the version and exit")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("setup", help="register winhands with Claude Code and install its skill")
    s.add_argument("--remove", action="store_true", help="undo setup (MCP entry and skill folder)")
    s.add_argument("--dry-run", action="store_true", help="show what would be done without changing anything")
    e = sub.add_parser("exo", help="open Exo, the voice assistant widget (needs: pip install winhands[exo])")
    e.add_argument("--shortcut", action="store_true", help="create Start Menu and Desktop shortcuts instead")
    a = p.parse_args(argv)
    if a.version:
        print(f"winhands {_version()}")
        return 0
    if a.cmd == "setup":
        return setup(remove=a.remove, dry_run=a.dry_run)
    if a.cmd == "exo":
        if a.shortcut:
            exo_shortcuts()
        else:
            from .exo import app
            app.main()
        return 0
    p.print_help()
    return 0
