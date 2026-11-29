"""winhands command line.

No arguments: run the MCP stdio server (what MCP clients launch; argparse is never touched on that path).
`winhands setup` registers the server with Claude Code and installs the skill; `winhands --version`.
"""
import json, os, pathlib, re, shutil, subprocess, sys, tomllib
from importlib import resources

SKILL_PARTS = (".claude", "skills", "winhands")
AGENT_SKILL_DIRS = ((".gemini", "skills", "winhands"), (".agents", "skills", "winhands"))
SKILL_DIRS = (SKILL_PARTS, *AGENT_SKILL_DIRS)
AGY_MCP_PERMS = (
    "mcp(winhands/observe)",
    "mcp(winhands/run)",
    "mcp(winhands-background/observe)",
    "mcp(winhands-background/run)",
)
_CLIENT_BLOCK = re.compile(r"[ \t]*<!--\s*client:(\w+)\s*-->\r?\n?(.*?)<!--\s*/client:\1\s*-->[ \t]*\r?\n?", re.S)


def command_for(executable=None):
    """argv that launches this winhands: `<python> -m winhands`. Never the winhands.exe launcher: it is unsigned and
    Windows App Control / Smart App Control can block it (one friend's PC did), while the interpreter keeps working."""
    return [executable or sys.executable, "-m", "winhands"]


def is_ephemeral(executable):
    """True for a throwaway uv environment (uvx, uv run --with): its path disappears when uv cleans its cache."""
    parts = [p.lower() for p in pathlib.PureWindowsPath(executable).parts]
    return "cache" in parts and any(p.startswith(("environments-v", "archive-v", "builds-v")) for p in parts)


def skill_text(client="antigravity", text=None):
    """Packaged SKILL.md filtered for `client` ('claude' strips client:antigravity blocks)."""
    if text is None:
        text = resources.files("winhands").joinpath("SKILL.md").read_text(encoding="utf-8")
    keep = {"antigravity"} if client in (None, "antigravity", "gemini", "agents") else {client}
    out = _CLIENT_BLOCK.sub(lambda m: m.group(2) if m.group(1) in keep else "", text)
    return re.sub(r"(\r?\n){3,}", r"\1\1", out)


def silent_skill_text():
    return resources.files("winhands").joinpath("SKILL_SILENT.md").read_text(encoding="utf-8")


def background_skill_text(client="antigravity", text=None):
    """Packaged SKILL_BACKGROUND.md filtered for `client`."""
    if text is None:
        text = resources.files("winhands").joinpath("SKILL_BACKGROUND.md").read_text(encoding="utf-8")
    return skill_text(client, text=text)


def _mcp_entry(command):
    return {"command": command[0], **({"args": command[1:]} if command[1:] else {})}


def _toml_str(s):
    return f"'{s}'" if ("'" not in s and "\n" not in s and "\r" not in s) else json.dumps(s)


def _toml_section_path(line):
    s = line.strip()
    if not s.startswith("[") or s.startswith("[["):
        return None
    try:
        data = tomllib.loads(s)
    except tomllib.TOMLDecodeError:
        return None
    path, cur = [], data
    while isinstance(cur, dict) and len(cur) == 1:
        k, cur = next(iter(cur.items()))
        path.append(k)
    return tuple(path) if cur == {} else None


def _strip_winhands_cmd_args(lines):
    kept, i = [], 0
    while i < len(lines):
        if re.match(r"^\s*(command|args)\s*=", lines[i]):
            buf, j, parsed = [lines[i]], i, False
            while j < len(lines):
                try:
                    tomllib.loads("\n".join(buf))
                    parsed = True
                    break
                except tomllib.TOMLDecodeError:
                    j += 1
                    if j < len(lines):
                        buf.append(lines[j])
            if parsed:
                i = j + 1
                continue
        kept.append(lines[i])
        i += 1
    return kept


def _mcp_toml_lines(cmd):
    kv = [f"command = {_toml_str(cmd[0])}"]
    if cmd[1:]:
        kv.append("args = [" + ", ".join(json.dumps(a) for a in cmd[1:]) + "]")
    return kv


def _codex_toml_update(text, command, remove=False):
    sections, cur_path, cur_lines = [], (), []
    for line in text.splitlines():
        path = _toml_section_path(line)
        if path is not None:
            sections.append((cur_path, cur_lines))
            cur_path, cur_lines = path, [line]
        else:
            cur_lines.append(line)
    sections.append((cur_path, cur_lines))

    bg_command = [*command, "--background"]
    kv_for = {
        "winhands": _mcp_toml_lines(command),
        "winhands-background": _mcp_toml_lines(bg_command),
    }

    out_lines, found, changed = [], set(), False
    wh_tools, bg_tools = {}, set()
    for path, lines in sections:
        srv = path[1] if len(path) >= 2 and path[0] == "mcp_servers" else None
        if srv == "winhands-silencioso":
            changed = True
            continue
        if srv in ("winhands", "winhands-background"):
            if remove:
                changed = True
                continue
            if len(path) == 2:
                found.add(srv)
                body = _strip_winhands_cmd_args(lines[1:])
                while body and not body[0].strip():
                    body.pop(0)
                updated = [lines[0], *kv_for[srv], *body]
                if updated != lines:
                    changed = True
                out_lines.extend(updated)
                continue
            if len(path) == 4 and path[2] == "tools":
                if srv == "winhands":
                    wh_tools[path[3]] = lines[1:]
                else:
                    bg_tools.add(path[3])
        out_lines.extend(lines)

    def _append_section(header, body_lines):
        while out_lines and not out_lines[-1].strip():
            out_lines.pop()
        if out_lines:
            out_lines.append("")
        out_lines.extend([header, *body_lines])

    if not remove:
        for srv in ("winhands", "winhands-background"):
            if srv not in found:
                _append_section(f"[mcp_servers.{srv}]", kv_for[srv])
                changed = True
        for tool_name, tlines in wh_tools.items():
            if tool_name not in bg_tools:
                tbody = list(tlines)
                while tbody and not tbody[-1].strip():
                    tbody.pop()
                _append_section(f"[mcp_servers.winhands-background.tools.{tool_name}]", tbody)
                changed = True

    while out_lines and not out_lines[-1].strip():
        out_lines.pop()
    new_text = ("\n".join(out_lines) + "\n") if out_lines else ""
    return new_text, changed


def _norm_path(p):
    return os.path.normcase(os.path.abspath(os.path.expanduser(os.fspath(p))))


def claude_profiles(home=None, config_dirs=(), all_profiles=False, environ=None):
    """Unique Claude Code config dirs: ~/.claude, $CLAUDE_CONFIG_DIR, --config-dir, ~/.claude-* with .claude.json."""
    base = pathlib.Path(home or pathlib.Path.home())
    env = os.environ if environ is None else environ
    candidates = [base / ".claude"]
    env_dir = (env.get("CLAUDE_CONFIG_DIR") or "").strip()
    if env_dir:
        candidates.append(pathlib.Path(env_dir).expanduser())
    candidates.extend(pathlib.Path(d).expanduser() for d in config_dirs if d)
    if all_profiles and base.is_dir():
        candidates.extend(
            p for p in sorted(base.glob(".claude-*"))
            if p.is_dir() and (p / ".claude.json").is_file()
        )
    seen, out = set(), []
    for p in candidates:
        k = _norm_path(p)
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _warm():
    """Import the server once so the .pyc files exist: the first MCP start of a fresh install took ~7.7 s, with this ~1.5 s."""
    import importlib
    importlib.import_module("uiautomation")
    importlib.import_module("winhands.server")


def setup(remove=False, dry_run=False, home=None, config_dirs=(), all_profiles=False,
          which=shutil.which, run=subprocess.run, command=None, out=print, warm=None, environ=None):
    """Register (or with remove=True unregister) the MCP server in Claude Code profiles and the skill folders."""
    base = pathlib.Path(home or pathlib.Path.home())
    env = os.environ if environ is None else environ
    profiles = claude_profiles(base, config_dirs=config_dirs, all_profiles=all_profiles, environ=env)
    default_key = _norm_path(base / ".claude")
    agent_skills = [(base.joinpath(*p), "gemini" if p[0] == ".gemini" else "agents") for p in AGENT_SKILL_DIRS]
    if (base / ".gemini" / "antigravity-cli").is_dir():
        agent_skills.append((base / ".gemini" / "antigravity-cli" / "skills" / "winhands", "antigravity"))
    codex_dir = base / ".codex"
    codex_cfg = codex_dir / "config.toml"
    ag_cfg = base / ".gemini" / "config" / "mcp_config.json"
    ag_settings = base / ".gemini" / "antigravity-cli" / "settings.json"
    command = command or command_for()
    bg_command = [*command, "--background"]
    if not remove and is_ephemeral(command[0]):
        out("winhands is running from a temporary uvx environment, so there is no stable command to register.\n"
            "Run `uv tool install winhands` first, then `winhands setup`.")
        return 1
    claude = which("claude")
    tag = "(dry run) " if dry_run else ""

    def profile_env(profile):
        child = dict(env)
        if _norm_path(profile) == default_key:
            child.pop("CLAUDE_CONFIG_DIR", None)
            return child, None
        child["CLAUDE_CONFIG_DIR"] = str(profile)
        return child, str(profile)

    def claude_mcp(profile, *args):
        child_env, cfg_dir = profile_env(profile)
        cmd = [claude, "mcp", *args]
        prefix = f"CLAUDE_CONFIG_DIR={cfg_dir} " if cfg_dir else ""
        out(f"{tag}$ {prefix}{' '.join(cmd)}")
        return None if dry_run else run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=child_env)

    if remove:
        for p in profiles:
            if claude:
                claude_mcp(p, "remove", "winhands", "--scope", "user")
                claude_mcp(p, "remove", "winhands-background", "--scope", "user")
                claude_mcp(p, "remove", "winhands-silencioso", "--scope", "user")
            for s in (p / "skills" / "winhands", p / "skills" / "winhands-background", p / "skills" / "winhands-silencioso"):
                out(f"{tag}remove {s}")
                if not dry_run:
                    shutil.rmtree(s, ignore_errors=True)
        for s, _ in agent_skills:
            for target in (s, s.with_name("winhands-background")):
                out(f"{tag}remove {target}")
                if not dry_run:
                    shutil.rmtree(target, ignore_errors=True)
        if codex_dir.is_dir():
            for name in ("winhands", "winhands-background"):
                codex_skill = codex_dir / "skills" / name
                out(f"{tag}remove {codex_skill}")
                if not dry_run:
                    shutil.rmtree(codex_skill, ignore_errors=True)
            if codex_cfg.is_file():
                try:
                    new_toml, changed = _codex_toml_update(codex_cfg.read_text(encoding="utf-8"), command, remove=True)
                    if changed:
                        out(f"{tag}remove winhands from {codex_cfg}")
                        if not dry_run:
                            codex_cfg.write_text(new_toml, encoding="utf-8")
                except Exception as e:
                    out(f"Skipped {codex_cfg}: {e}")
        if ag_cfg.is_file():
            try:
                data = json.loads(ag_cfg.read_text(encoding="utf-8"))
                servers = data.get("mcpServers") if isinstance(data, dict) else None
                if isinstance(servers, dict) and any(k in servers for k in ("winhands", "winhands-background", "winhands-silencioso")):
                    out(f"{tag}remove winhands from {ag_cfg}")
                    if not dry_run:
                        servers.pop("winhands", None)
                        servers.pop("winhands-background", None)
                        servers.pop("winhands-silencioso", None)
                        ag_cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            except Exception as e:
                out(f"Skipped {ag_cfg}: {e}")
        if ag_settings.is_file():
            try:
                sdata = json.loads(ag_settings.read_text(encoding="utf-8"))
                allow = sdata.get("permissions", {}).get("allow") if isinstance(sdata, dict) else None
                if isinstance(allow, list) and any(p in allow for p in AGY_MCP_PERMS):
                    out(f"{tag}remove winhands permissions from {ag_settings}")
                    if not dry_run:
                        sdata["permissions"]["allow"] = [p for p in allow if p not in AGY_MCP_PERMS]
                        ag_settings.write_text(json.dumps(sdata, indent=2) + "\n", encoding="utf-8")
            except Exception as e:
                out(f"Skipped {ag_settings}: {e}")
        out("Dry run finished. Nothing was changed." if dry_run else "Removed the MCP entry and the skill.")
        return 0

    claude_text, bg_claude_text, silent_text = skill_text("claude"), background_skill_text("claude"), silent_skill_text()
    for p in profiles:
        for name, text in (("winhands", claude_text), ("winhands-background", bg_claude_text),
                           ("winhands-silencioso", silent_text)):
            s = p / "skills" / name
            out(f"{tag}install the {name} skill into {s}")
            if not dry_run:
                s.mkdir(parents=True, exist_ok=True)
                (s / "SKILL.md").write_text(text, encoding="utf-8")
    for s, client in agent_skills:
        for target, text_fn in ((s, skill_text), (s.with_name("winhands-background"), background_skill_text)):
            out(f"{tag}install the skill into {target}")
            if not dry_run:
                target.mkdir(parents=True, exist_ok=True)
                (target / "SKILL.md").write_text(text_fn(client), encoding="utf-8")
    if codex_dir.is_dir():
        for name, text_fn in (("winhands", skill_text), ("winhands-background", background_skill_text)):
            codex_skill = codex_dir / "skills" / name
            out(f"{tag}install the skill into {codex_skill}")
            if not dry_run:
                codex_skill.mkdir(parents=True, exist_ok=True)
                (codex_skill / "SKILL.md").write_text(text_fn("agents"), encoding="utf-8")
        if codex_cfg.is_file():
            try:
                new_toml, changed = _codex_toml_update(codex_cfg.read_text(encoding="utf-8"), command, remove=False)
                out(f"{tag}update {codex_cfg}")
                if not dry_run and changed:
                    codex_cfg.write_text(new_toml, encoding="utf-8")
            except Exception as e:
                out(f"Skipped {codex_cfg}: {e}")
    if ag_cfg.is_file():
        out(f"{tag}update {ag_cfg}")
        if not dry_run:
            try:
                data = json.loads(ag_cfg.read_text(encoding="utf-8"))
                servers = data.setdefault("mcpServers", {})
                servers["winhands"] = _mcp_entry(command)
                servers["winhands-background"] = _mcp_entry(bg_command)
                servers.pop("winhands-silencioso", None)
                ag_cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            except Exception as e:
                out(f"Skipped {ag_cfg}: {e}")
    if ag_settings.is_file():
        out(f"{tag}update {ag_settings}")
        if not dry_run:
            try:
                sdata = json.loads(ag_settings.read_text(encoding="utf-8"))
                perms = sdata.setdefault("permissions", {})
                allow = perms.setdefault("allow", [])
                for perm in AGY_MCP_PERMS:
                    if perm not in allow:
                        allow.append(perm)
                ag_settings.write_text(json.dumps(sdata, indent=2) + "\n", encoding="utf-8")
            except Exception as e:
                out(f"Skipped {ag_settings}: {e}")
    if claude:
        for p in profiles:
            claude_mcp(p, "remove", "winhands", "--scope", "user")  # refresh entry; failure = it was not there
            claude_mcp(p, "remove", "winhands-silencioso", "--scope", "user")  # drop legacy second server
            r = claude_mcp(p, "add", "winhands", "--scope", "user", "--", *command)
            if r is not None and r.returncode:
                out(f"`claude mcp add` failed (exit {r.returncode}): {(getattr(r, 'stderr', '') or '').strip()}")
                return 1
            claude_mcp(p, "remove", "winhands-background", "--scope", "user")
            r = claude_mcp(p, "add", "winhands-background", "--scope", "user", "--", *bg_command)
            if r is not None and r.returncode:
                out(f"`claude mcp add` failed (exit {r.returncode}): {(getattr(r, 'stderr', '') or '').strip()}")
                return 1
    else:
        out("Claude Code CLI not found. For other MCP clients add these servers to their config:")
        out(json.dumps({"mcpServers": {"winhands": _mcp_entry(command),
                                       "winhands-background": _mcp_entry(bg_command)}}, indent=2))
    if not dry_run:
        out("Warming up (so the first start in Claude Code is fast)...")
        try:
            (warm or _warm)()
        except Exception as e:  # best effort: a missing display or a broken import must not fail the setup
            out(f"Warm-up skipped: {e}")
    out("Dry run finished. Nothing was changed." if dry_run else
        'Done. Restart Claude Code, then ask it: "open Notepad and type hello".')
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
    if not argv or argv == ["--background"]:
        if argv:
            os.environ["WINHANDS_BACKGROUND"] = "1"
        if serve is None:
            from .server import main as serve
        serve()
        return 0
    import argparse
    p = argparse.ArgumentParser(prog="winhands", description="Computer use MCP server for Windows. Run without arguments to start it.")
    p.add_argument("--version", action="store_true", help="print the version and exit")
    p.add_argument("--background", action="store_true", help="run MCP server locked in pure background mode")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("setup", help="register winhands with Claude Code and install its skill")
    s.add_argument("--remove", action="store_true", help="undo setup (MCP entry and skill folder)")
    s.add_argument("--dry-run", action="store_true", help="show what would be done without changing anything")
    s.add_argument("--config-dir", action="append", default=[], metavar="DIR",
                   help="extra Claude Code config directory (repeatable)")
    s.add_argument("--all-profiles", action="store_true",
                   help="also apply to every ~/.claude-* profile containing .claude.json")
    e = sub.add_parser("exo", help="open Exo, the voice assistant widget (needs: pip install winhands[exo])")
    e.add_argument("--shortcut", action="store_true", help="create Start Menu and Desktop shortcuts instead")
    a = p.parse_args(argv)
    if a.version:
        from . import __version__
        print(f"winhands {__version__}")
        return 0
    if a.background and not a.cmd:
        os.environ["WINHANDS_BACKGROUND"] = "1"
        if serve is None:
            from .server import main as serve
        serve()
        return 0
    if a.cmd == "setup":
        extra = {k: v for k, v in (("config_dirs", a.config_dir), ("all_profiles", a.all_profiles)) if v}
        return setup(remove=a.remove, dry_run=a.dry_run, **extra)
    if a.cmd == "exo":
        if a.shortcut:
            exo_shortcuts()
        else:
            from .exo import app
            app.main()
        return 0
    p.print_help()
    return 0
