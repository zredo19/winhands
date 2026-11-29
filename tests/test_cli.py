import ast, importlib, json, os, pathlib, re, sys, textwrap, tomllib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest

from winhands import cli

PY = r"C:\x\Scripts\python.exe"
CMD = [PY, "-m", "winhands"]            # what setup registers: never the unsigned winhands.exe launcher
CLAUDE = r"C:\bin\claude.cmd"


class Run:
    """Fake subprocess.run: records argv and env, answers returncode per call index (default 0)."""
    def __init__(self, *codes):
        self.calls, self.envs, self.codes = [], [], list(codes)

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        self.envs.append(kw.get("env"))
        code = self.codes[len(self.calls) - 1] if len(self.calls) <= len(self.codes) else 0
        return type("R", (), {"returncode": code})()


def _which(**found):
    return lambda name: found.get(name)


@pytest.fixture(autouse=True)
def no_real_warm_up(monkeypatch):
    monkeypatch.setattr(cli, "_warm", lambda: None)       # the real one imports the whole server (seconds)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


def test_setup_warms_up_the_install_so_the_first_mcp_start_is_fast(tmp_path):
    calls = []
    cli.setup(home=tmp_path, which=_which(claude=CLAUDE), run=Run(), command=CMD, out=lambda s: None,
              warm=lambda: calls.append(1))
    assert calls == [1]


def test_warm_up_is_skipped_for_dry_run_and_remove(tmp_path):
    def boom():
        pytest.fail("warmed up")
    for kw in ({"dry_run": True}, {"remove": True}):
        assert cli.setup(home=tmp_path, which=_which(), run=Run(), command=CMD, out=lambda s: None, warm=boom, **kw) == 0


def test_a_failing_warm_up_never_fails_setup(tmp_path):
    def boom():
        raise RuntimeError("no display")
    out = []
    assert cli.setup(home=tmp_path, which=_which(claude=CLAUDE), run=Run(), command=CMD, out=out.append, warm=boom) == 0
    assert any("Warm-up skipped" in line and "no display" in line for line in out)


def test_no_arguments_starts_the_server_and_never_builds_a_parser(monkeypatch):
    import argparse
    import winhands
    monkeypatch.setattr(argparse, "ArgumentParser", lambda *a, **k: pytest.fail("argparse touched"))
    monkeypatch.delitem(winhands.__dict__, "__version__", raising=False)
    importlib.reload(cli)
    served = []
    assert cli.main([], serve=lambda: served.append(1)) == 0
    assert served == [1]
    assert "__version__" not in winhands.__dict__


def test_version_prints_the_package_version(capsys):
    import winhands
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"winhands {winhands.__version__}"


def test_package_version_falls_back_when_not_installed(monkeypatch):
    import importlib.metadata as md
    import winhands

    def missing(name):
        raise md.PackageNotFoundError(name)
    monkeypatch.setattr(md, "version", missing)
    importlib.reload(winhands)
    try:
        assert winhands.__version__ == "unknown"
    finally:
        monkeypatch.undo()
        importlib.reload(winhands)
    assert winhands.__version__ != "unknown"


def test_skill_text_is_the_packaged_skill():
    text = cli.skill_text()
    assert text.startswith("---") and "name: winhands" in text


def test_skill_text_filters_client_blocks():
    sample = "top\n\n<!-- client:antigravity -->\n## 0. AGY\n<!-- /client:antigravity -->\n\nmid\n"
    assert cli.skill_text("claude", text=sample) == "top\n\nmid\n"
    assert cli.skill_text("gemini", text=sample) == "top\n\n## 0. AGY\n\nmid\n"
    assert cli.skill_text("agents", text=sample) == "top\n\n## 0. AGY\n\nmid\n"

    claude_md = cli.skill_text("claude")
    assert "MCP Tool Schemas" not in claude_md
    assert "Offloaded screenshots" not in claude_md
    assert "<!-- client:" not in claude_md
    assert "## Speed rules" in claude_md and "## 4b. Background mode" in claude_md

    for client in ("gemini", "agents", "antigravity"):
        ag_md = cli.skill_text(client)
        assert "MCP Tool Schemas" in ag_md and "Offloaded screenshots" in ag_md
        assert "<!-- client:" not in ag_md


def test_setup_syncs_antigravity_cli_dir_when_present(tmp_path):
    (tmp_path / ".gemini" / "antigravity-cli").mkdir(parents=True)
    assert cli.setup(home=tmp_path, which=_which(), run=Run(), command=CMD, out=lambda s: None, environ={}) == 0
    ag_cli = tmp_path / ".gemini" / "antigravity-cli" / "skills" / "winhands" / "SKILL.md"
    ag_bg = tmp_path / ".gemini" / "antigravity-cli" / "skills" / "winhands-background" / "SKILL.md"
    assert ag_cli.read_text(encoding="utf-8") == cli.skill_text("antigravity")
    assert ag_bg.read_text(encoding="utf-8") == cli.background_skill_text("antigravity")
    assert cli.setup(remove=True, home=tmp_path, which=_which(), run=Run(), command=CMD, out=lambda s: None, environ={}) == 0
    assert not ag_cli.exists() and not ag_bg.exists()


def test_background_skill_text_and_cli_background_flag(monkeypatch, capsys):
    claude_bg = cli.background_skill_text("claude")
    ag_bg = cli.background_skill_text("antigravity")
    assert "name: winhands-background" in claude_bg and "<!-- client:" not in claude_bg
    assert "MCP Tool Schemas" not in claude_bg and "Offloaded screenshots" not in claude_bg
    assert "MCP Tool Schemas" in ag_bg and "Offloaded screenshots" in ag_bg and "<!-- client:" not in ag_bg

    import argparse
    prev_bg = os.environ.pop("WINHANDS_BACKGROUND", None)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(argparse, "ArgumentParser", lambda *a, **k: pytest.fail("argparse touched on --background"))
            served = []
            assert cli.main(["--background"], serve=lambda: served.append(os.environ.get("WINHANDS_BACKGROUND"))) == 0
            assert served == ["1"]
    finally:
        if prev_bg is None:
            os.environ.pop("WINHANDS_BACKGROUND", None)
        else:
            os.environ["WINHANDS_BACKGROUND"] = prev_bg

    with pytest.raises(SystemExit) as e:
        cli.main(["--help"])
    assert e.value.code == 0 and "--background" in capsys.readouterr().out


def test_setup_updates_codex_and_antigravity_mcp_configs_dry_run_and_remove(tmp_path):
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    codex_toml = codex_dir / "config.toml"
    initial_toml = textwrap.dedent("""\
        model = "gpt-6.1-sol"

        [mcp_servers.codegraph]
        command = "codegraph"
        args = ["serve", "--mcp"]

        [mcp_servers.winhands]
        command = 'C:\\Users\\u\\.winhands\\venv\\Scripts\\winhands.exe'
        args = [
            "--legacy",
        ]
        startup_timeout_sec = 45

        [mcp_servers.winhands.tools.run]
        approval_mode = "approve"

        [mcp_servers.winhands.tools.observe]
        approval_mode = "approve"

        [mcp_servers.winhands-silencioso]
        command = 'C:\\Users\\u\\.winhands\\venv\\Scripts\\winhands.exe'

        [mcp_servers.winhands-silencioso.env]
        WINHANDS_OVERLAY = "0"

        [mcp_servers.thread]
        command = "node"
        """)
    codex_toml.write_text(initial_toml, encoding="utf-8")

    ag_dir = tmp_path / ".gemini" / "config"
    ag_dir.mkdir(parents=True)
    ag_cfg = ag_dir / "mcp_config.json"
    initial_json = json.dumps({
        "mcpServers": {
            "codegraph": {"command": "codegraph", "args": ["serve"]},
            "winhands": {"command": "winhands.exe"},
            "winhands-silencioso": {"command": "winhands.exe", "env": {"WINHANDS_OVERLAY": "0"}},
        }
    }, indent=2)
    ag_cfg.write_text(initial_json, encoding="utf-8")

    # 1. --dry-run reports without changing anything
    dry_out = []
    assert cli.setup(dry_run=True, home=tmp_path, which=_which(), run=Run(), command=CMD,
                     out=dry_out.append, environ={}) == 0
    assert not (codex_dir / "skills" / "winhands").exists()
    assert not (codex_dir / "skills" / "winhands-background").exists()
    assert codex_toml.read_text(encoding="utf-8") == initial_toml
    assert ag_cfg.read_text(encoding="utf-8") == initial_json
    assert any(str(codex_toml) in line for line in dry_out)
    assert any(str(ag_cfg) in line for line in dry_out)

    # 2. Normal setup installs Codex skills, rewrites winhands + winhands-background, drops winhands-silencioso, clones tools.*
    assert cli.setup(home=tmp_path, which=_which(), run=Run(), command=CMD, out=lambda s: None, environ={}) == 0
    assert (codex_dir / "skills" / "winhands" / "SKILL.md").read_text(encoding="utf-8") == cli.skill_text("agents")
    assert (codex_dir / "skills" / "winhands-background" / "SKILL.md").read_text(
        encoding="utf-8") == cli.background_skill_text("agents")

    parsed_toml = tomllib.loads(codex_toml.read_text(encoding="utf-8"))
    assert parsed_toml["model"] == "gpt-6.1-sol"
    assert parsed_toml["mcp_servers"]["codegraph"] == {"command": "codegraph", "args": ["serve", "--mcp"]}
    assert parsed_toml["mcp_servers"]["thread"] == {"command": "node"}
    assert "winhands-silencioso" not in parsed_toml["mcp_servers"]
    wh_toml = parsed_toml["mcp_servers"]["winhands"]
    assert wh_toml["command"] == PY
    assert wh_toml["args"] == ["-m", "winhands"]
    assert wh_toml["startup_timeout_sec"] == 45
    assert wh_toml["tools"] == {"run": {"approval_mode": "approve"}, "observe": {"approval_mode": "approve"}}
    bg_toml = parsed_toml["mcp_servers"]["winhands-background"]
    assert bg_toml["command"] == PY
    assert bg_toml["args"] == ["-m", "winhands", "--background"]
    assert bg_toml["tools"] == {"run": {"approval_mode": "approve"}, "observe": {"approval_mode": "approve"}}

    # Preserve existing customized winhands-background.tools.run on re-run
    custom_toml = codex_toml.read_text(encoding="utf-8").replace(
        '[mcp_servers.winhands-background.tools.run]\napproval_mode = "approve"',
        '[mcp_servers.winhands-background.tools.run]\napproval_mode = "prompt"',
    )
    codex_toml.write_text(custom_toml, encoding="utf-8")
    assert cli.setup(home=tmp_path, which=_which(), run=Run(), command=CMD, out=lambda s: None, environ={}) == 0
    assert tomllib.loads(codex_toml.read_text(encoding="utf-8"))["mcp_servers"]["winhands-background"]["tools"]["run"] == {
        "approval_mode": "prompt"
    }

    parsed_json = json.loads(ag_cfg.read_text(encoding="utf-8"))
    assert parsed_json["mcpServers"] == {
        "codegraph": {"command": "codegraph", "args": ["serve"]},
        "winhands": {"command": PY, "args": ["-m", "winhands"]},
        "winhands-background": {"command": PY, "args": ["-m", "winhands", "--background"]},
    }

    # 3. --remove --dry-run keeps everything intact
    rm_dry_out = []
    assert cli.setup(remove=True, dry_run=True, home=tmp_path, which=_which(), run=Run(), command=CMD,
                     out=rm_dry_out.append, environ={}) == 0
    assert (codex_dir / "skills" / "winhands" / "SKILL.md").is_file()
    assert (codex_dir / "skills" / "winhands-background" / "SKILL.md").is_file()
    assert "winhands-background" in tomllib.loads(codex_toml.read_text(encoding="utf-8"))["mcp_servers"]
    assert "winhands-background" in json.loads(ag_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert any(str(codex_toml) in line for line in rm_dry_out)
    assert any(str(ag_cfg) in line for line in rm_dry_out)

    # 4. --remove deletes skills and both winhands entries while keeping unrelated MCPs
    assert cli.setup(remove=True, home=tmp_path, which=_which(), run=Run(), command=CMD,
                     out=lambda s: None, environ={}) == 0
    assert not (codex_dir / "skills" / "winhands").exists()
    assert not (codex_dir / "skills" / "winhands-background").exists()
    after_toml = tomllib.loads(codex_toml.read_text(encoding="utf-8"))
    assert list(after_toml["mcp_servers"].keys()) == ["codegraph", "thread"]
    after_json = json.loads(ag_cfg.read_text(encoding="utf-8"))
    assert after_json["mcpServers"] == {"codegraph": {"command": "codegraph", "args": ["serve"]}}


def test_codex_toml_adds_missing_section_and_escapes_quotes(tmp_path):
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    codex_toml = codex_dir / "config.toml"
    codex_toml.write_text('model = "gpt-6.1-sol"\n', encoding="utf-8")
    quoted_py = r"C:\Users\O'Connor\.winhands\venv\Scripts\python.exe"
    assert cli.setup(home=tmp_path, which=_which(), run=Run(), command=[quoted_py, "-m", "winhands"],
                     out=lambda s: None, environ={}) == 0
    parsed = tomllib.loads(codex_toml.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["winhands"] == {"command": quoted_py, "args": ["-m", "winhands"]}
    assert parsed["mcp_servers"]["winhands-background"] == {
        "command": quoted_py, "args": ["-m", "winhands", "--background"]
    }


def test_silent_skill_text_matches_contract():
    text = cli.silent_skill_text()
    assert text.startswith("---") and "name: winhands-silencioso" in text
    assert "mcp__winhands__*" in text and "overlay(False)" in text and "done()" in text


def test_setup_registers_mcp_and_installs_skill(tmp_path):
    run, out = Run(), []
    assert cli.setup(home=tmp_path, which=_which(claude=CLAUDE), run=run, command=CMD,
                     out=out.append, environ={}) == 0
    assert run.calls == [[CLAUDE, "mcp", "remove", "winhands", "--scope", "user"],
                         [CLAUDE, "mcp", "remove", "winhands-silencioso", "--scope", "user"],
                         [CLAUDE, "mcp", "add", "winhands", "--scope", "user", "--", PY, "-m", "winhands"],
                         [CLAUDE, "mcp", "remove", "winhands-background", "--scope", "user"],
                         [CLAUDE, "mcp", "add", "winhands-background", "--scope", "user", "--", PY, "-m", "winhands", "--background"]]
    assert all("CLAUDE_CONFIG_DIR" not in env for env in run.envs)
    assert (tmp_path / ".claude" / "skills" / "winhands" / "SKILL.md").read_text(
        encoding="utf-8") == cli.skill_text("claude")
    assert (tmp_path / ".claude" / "skills" / "winhands-background" / "SKILL.md").read_text(
        encoding="utf-8") == cli.background_skill_text("claude")
    assert (tmp_path / ".claude" / "skills" / "winhands-silencioso" / "SKILL.md").read_text(
        encoding="utf-8") == cli.silent_skill_text()
    assert (tmp_path / ".gemini" / "skills" / "winhands" / "SKILL.md").read_text(
        encoding="utf-8") == cli.skill_text("gemini")
    assert (tmp_path / ".gemini" / "skills" / "winhands-background" / "SKILL.md").read_text(
        encoding="utf-8") == cli.background_skill_text("gemini")
    assert (tmp_path / ".agents" / "skills" / "winhands" / "SKILL.md").read_text(
        encoding="utf-8") == cli.skill_text("agents")
    assert (tmp_path / ".agents" / "skills" / "winhands-background" / "SKILL.md").read_text(
        encoding="utf-8") == cli.background_skill_text("agents")
    assert any("Restart Claude Code" in line for line in out)


def test_setup_is_idempotent_when_remove_fails(tmp_path):
    run = Run(1, 1, 0, 1, 0)                           # entries did not exist yet: removes fail, adds work
    assert cli.setup(home=tmp_path, which=_which(claude=CLAUDE), run=run, command=CMD,
                     out=lambda s: None, environ={}) == 0
    assert len(run.calls) == 5


def test_setup_reports_a_failed_add(tmp_path):
    out = []
    run = Run(0, 0, 3)
    assert cli.setup(home=tmp_path, which=_which(claude=CLAUDE), run=run, command=CMD,
                     out=out.append, environ={}) == 1
    assert any("claude mcp add" in line for line in out)


def test_setup_without_claude_prints_the_json_snippet(tmp_path):
    out = []
    run = Run()
    assert cli.setup(home=tmp_path, which=_which(), run=run, command=CMD, out=out.append, environ={}) == 0
    assert run.calls == []
    blob = next(line for line in out if line.lstrip().startswith("{"))
    assert json.loads(blob) == {
        "mcpServers": {
            "winhands": {"command": PY, "args": ["-m", "winhands"]},
            "winhands-background": {"command": PY, "args": ["-m", "winhands", "--background"]},
        }
    }
    assert (tmp_path / ".claude" / "skills" / "winhands" / "SKILL.md").is_file()
    assert (tmp_path / ".claude" / "skills" / "winhands-background" / "SKILL.md").is_file()
    assert (tmp_path / ".claude" / "skills" / "winhands-silencioso" / "SKILL.md").is_file()


def test_setup_dry_run_changes_nothing(tmp_path):
    out = []
    assert cli.setup(dry_run=True, home=tmp_path, which=_which(claude=CLAUDE),
                     run=lambda *a, **k: pytest.fail("ran a command"), command=CMD,
                     out=out.append, environ={}) == 0
    assert list(tmp_path.iterdir()) == []
    assert any("dry run" in line.lower() for line in out)


def test_remove_unregisters_and_deletes_the_skill(tmp_path):
    d = tmp_path / ".claude" / "skills" / "winhands"
    db = tmp_path / ".claude" / "skills" / "winhands-background"
    ds = tmp_path / ".claude" / "skills" / "winhands-silencioso"
    dg = tmp_path / ".gemini" / "skills" / "winhands"
    dgb = tmp_path / ".gemini" / "skills" / "winhands-background"
    for p in (d, db, ds, dg, dgb):
        p.mkdir(parents=True)
        (p / "SKILL.md").write_text("x", encoding="utf-8")
    run = Run()
    assert cli.setup(remove=True, home=tmp_path, which=_which(claude=CLAUDE), run=run, command=CMD,
                     out=lambda s: None, environ={}) == 0
    assert run.calls == [[CLAUDE, "mcp", "remove", "winhands", "--scope", "user"],
                         [CLAUDE, "mcp", "remove", "winhands-background", "--scope", "user"],
                         [CLAUDE, "mcp", "remove", "winhands-silencioso", "--scope", "user"]]
    assert not d.exists() and not db.exists() and not ds.exists() and not dg.exists() and not dgb.exists()


def test_remove_is_fine_with_nothing_installed_and_no_claude(tmp_path):
    assert cli.setup(remove=True, home=tmp_path, which=_which(), run=Run(), command=CMD,
                     out=lambda s: None, environ={}) == 0


def test_setup_profiles_discovery_dedup_and_env(tmp_path):
    personal = tmp_path / ".claude-personal"
    personal.mkdir()
    (personal / ".claude.json").write_text("{}", encoding="utf-8")
    work = tmp_path / ".claude-work"
    work.mkdir()
    (work / ".claude.json").write_text("{}", encoding="utf-8")
    empty = tmp_path / ".claude-empty"
    empty.mkdir()                                      # no .claude.json -> ignored by --all-profiles
    custom = tmp_path / "custom-claude"

    env = {"CLAUDE_CONFIG_DIR": str(personal), "EXTRA": "1"}
    run = Run()
    code = cli.setup(
        home=tmp_path,
        config_dirs=[str(personal), str(custom), str(tmp_path / ".claude")],
        all_profiles=True,
        which=_which(claude=CLAUDE),
        run=run,
        command=CMD,
        out=lambda s: None,
        environ=env,
    )
    assert code == 0
    # Order: default, $CLAUDE_CONFIG_DIR (personal), --config-dir (custom), --all-profiles (work)
    expected_profiles = [tmp_path / ".claude", personal, custom, work]
    assert len(run.calls) == 4 * 5
    for idx, prof in enumerate(expected_profiles):
        base = idx * 5
        assert run.calls[base:base + 5] == [
            [CLAUDE, "mcp", "remove", "winhands", "--scope", "user"],
            [CLAUDE, "mcp", "remove", "winhands-silencioso", "--scope", "user"],
            [CLAUDE, "mcp", "add", "winhands", "--scope", "user", "--", PY, "-m", "winhands"],
            [CLAUDE, "mcp", "remove", "winhands-background", "--scope", "user"],
            [CLAUDE, "mcp", "add", "winhands-background", "--scope", "user", "--", PY, "-m", "winhands", "--background"],
        ]
        for e in run.envs[base:base + 5]:
            assert e["EXTRA"] == "1"
            if prof == tmp_path / ".claude":
                assert "CLAUDE_CONFIG_DIR" not in e     # default profile must clear inherited CLAUDE_CONFIG_DIR
            else:
                assert e["CLAUDE_CONFIG_DIR"] == str(prof)
        assert (prof / "skills" / "winhands" / "SKILL.md").read_text(
            encoding="utf-8") == cli.skill_text("claude")
        assert (prof / "skills" / "winhands-background" / "SKILL.md").read_text(
            encoding="utf-8") == cli.background_skill_text("claude")
        assert (prof / "skills" / "winhands-silencioso" / "SKILL.md").read_text(
            encoding="utf-8") == cli.silent_skill_text()
    assert not (empty / "skills").exists()


def test_setup_dry_run_and_remove_cover_all_profiles(tmp_path):
    personal = tmp_path / ".claude-personal"
    personal.mkdir()
    (personal / ".claude.json").write_text("{}", encoding="utf-8")
    out = []
    assert cli.setup(dry_run=True, home=tmp_path, all_profiles=True, which=_which(claude=CLAUDE),
                     run=lambda *a, **k: pytest.fail("ran a command"), command=CMD,
                     out=out.append, environ={}) == 0
    assert any(f"CLAUDE_CONFIG_DIR={personal}" in line for line in out)
    assert any("winhands-background" in line for line in out)
    assert any("winhands-silencioso" in line for line in out)
    assert not (tmp_path / ".claude").exists()
    assert not (personal / "skills").exists()

    assert cli.setup(home=tmp_path, all_profiles=True, which=_which(claude=CLAUDE),
                     run=Run(), command=CMD, out=lambda s: None, environ={}) == 0
    assert (personal / "skills" / "winhands-background" / "SKILL.md").is_file()
    assert (personal / "skills" / "winhands-silencioso" / "SKILL.md").is_file()

    run_rm = Run()
    assert cli.setup(remove=True, home=tmp_path, all_profiles=True, which=_which(claude=CLAUDE),
                     run=run_rm, command=CMD, out=lambda s: None, environ={}) == 0
    assert len(run_rm.calls) == 6
    assert "CLAUDE_CONFIG_DIR" not in run_rm.envs[0]
    assert run_rm.envs[3]["CLAUDE_CONFIG_DIR"] == str(personal)
    assert not (personal / "skills" / "winhands").exists()
    assert not (personal / "skills" / "winhands-background").exists()
    assert not (personal / "skills" / "winhands-silencioso").exists()
    assert not (tmp_path / ".claude" / "skills" / "winhands").exists()
    assert not (tmp_path / ".claude" / "skills" / "winhands-background").exists()


def test_main_passes_setup_flags_through(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "setup", lambda **kw: seen.update(kw) or 7)
    assert cli.main(["setup", "--remove", "--dry-run"]) == 7
    assert seen == {"remove": True, "dry_run": True}
    seen.clear()
    assert cli.main(["setup"]) == 7
    assert seen == {"remove": False, "dry_run": False}


def test_main_passes_profile_flags_through(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "setup", lambda **kw: seen.update(kw) or 9)
    assert cli.main(["setup", "--config-dir", r"D:\p1", "--config-dir", r"D:\p2", "--all-profiles"]) == 9
    assert seen == {"remove": False, "dry_run": False, "config_dirs": [r"D:\p1", r"D:\p2"], "all_profiles": True}


def test_unknown_command_is_an_argparse_error():
    with pytest.raises(SystemExit) as e:
        cli.main(["bogus"])
    assert e.value.code == 2


def test_command_is_the_interpreter_dash_m_never_the_launcher_exe():
    # Windows App Control / Smart App Control can block the unsigned winhands.exe launcher, so the registered
    # command must not depend on it, whichever way setup was started.
    assert cli.command_for(executable=PY) == CMD
    assert cli.command_for() == [sys.executable, "-m", "winhands"]
    assert not any(pathlib.PureWindowsPath(p).name.lower() == "winhands.exe" for p in cli.command_for())


TOOL_PY = r"C:\Users\u\AppData\Roaming\uv\tools\winhands\Scripts\python.exe"
UVX_PY = r"C:\Users\u\AppData\Local\uv\cache\environments-v2\winhands-3f9a\Scripts\python.exe"


@pytest.mark.parametrize("path, ephemeral", [
    (TOOL_PY, False),                                                                          # uv tool install: stable
    (r"C:\Users\u\.winhands\venv\Scripts\python.exe", False),                                  # a plain venv
    (r"C:\Python312\python.exe", False),
    (UVX_PY, True),                                                                            # uvx
    (r"C:\Users\u\AppData\Local\uv\cache\archive-v0\abc\Scripts\python.exe", True),
    (r"C:\Users\u\AppData\Local\uv\cache\builds-v0\.tmpX\Scripts\python.exe", True),
    (r"C:\work\archive-v1\venv\Scripts\python.exe", False),                                    # not under a cache dir
])
def test_ephemeral_uv_environments_are_detected(path, ephemeral):
    assert cli.is_ephemeral(path) is ephemeral


def test_setup_refuses_to_register_a_throwaway_uvx_environment(tmp_path):
    out = []
    code = cli.setup(home=tmp_path, which=_which(claude=CLAUDE), run=lambda *a, **k: pytest.fail("ran a command"),
                     command=[UVX_PY, "-m", "winhands"], out=out.append)
    assert code == 1
    assert any("uv tool install winhands" in line for line in out)
    assert list(tmp_path.iterdir()) == []                       # nothing was installed either


def test_remove_works_even_from_a_throwaway_environment(tmp_path):
    assert cli.setup(remove=True, home=tmp_path, which=_which(), run=Run(), command=[UVX_PY, "-m", "winhands"],
                     out=lambda s: None, environ={}) == 0


def test_exo_shortcut_points_at_windowless_python(tmp_path):
    made, out = [], []
    links = cli.exo_shortcuts(executable=PY, folders=[tmp_path / "Start", tmp_path / "Desk"],
                              make=lambda path, **kw: made.append((path, kw)), out=out.append)
    assert [p.name for p, _ in made] == ["Exo.lnk", "Exo.lnk"] and links == [p for p, _ in made]
    target = made[0][1]
    assert target["target"].endswith("pythonw.exe") and target["args"] == "-m winhands.exo"
    assert target["icon"].endswith("icon.ico")


def test_main_exo_runs_the_widget_or_makes_shortcuts(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "exo_shortcuts", lambda **kw: seen.append("shortcut") or [])
    import winhands.exo.app as app
    monkeypatch.setattr(app, "main", lambda: seen.append("app"))
    assert cli.main(["exo", "--shortcut"]) == 0 and cli.main(["exo"]) == 0
    assert seen == ["shortcut", "app"]


CONTRACT = {
    "click": {"id", "name", "role", "button", "double"},
    "dclick": {"id", "name", "role", "button"},
    "rclick": {"id", "name", "role", "double"},
    "set_value": {"id", "value", "name", "role"},
    "action": {"id", "what", "name", "role"},
    "type": {"text", "id", "name", "role", "enter"},
    "key": {"spec", "times"},
    "scroll": {"id", "dir", "n", "name", "role"},
    "find": {"role", "name", "raw", "fresh"},
    "wait_for": {"name", "role", "timeout", "gone"},
    "wait_window": {"title", "exe", "timeout"},
    "focus": {"target", "hwnd", "title"},
    "app": {"cmd", "title", "timeout", "background"},
    "background": {"target", "cmd", "title", "timeout"},
    "windows": set(),
    "sh": {"cmd", "timeout"},
    "observe": {"target", "mode"},
    "show": {"what", "max_edge", "grid", "caption", "region"},
    "click_xy": {"x", "y", "shot", "button", "count"},
    "click_text": {"text", "region", "button", "count"},
    "key_down": {"k"},
    "key_up": {"k"},
    "press": {"spec", "times", "hold", "gap"},
    "hold": {"k", "secs"},
    "type_keys": {"s", "gap"},
    "move": {"x", "y"},
    "move_rel": {"dx", "dy", "steps", "duration"},
    "mouse_down": {"btn"},
    "mouse_up": {"btn"},
    "click_at": {"x", "y", "btn", "count", "hold"},
    "drag": {"path", "btn", "duration", "max_step"},
    "wheel": {"clicks"},
    "release_all": set(),
    "cursor": set(),
    "sleep": {"secs"},
    "grab": {"region"},
    "pixel": {"x", "y"},
    "find_color": {"rgb", "tol", "region", "min_px"},
    "locate": {"tpl", "region", "threshold"},
    "save_template": {"name", "region"},
    "ocr": {"region", "scale", "lang", "hwnd", "pixel"},
    "find_text": {"text", "region", "scale", "hwnd", "pixel"},
    "wait_change": {"region", "timeout", "min_cells", "interval", "hwnd"},
    "wait_stable": {"region", "timeout", "interval", "max_cells", "n", "hwnd"},
    "wait_text": {"text", "region", "timeout", "gone", "hwnd", "interval", "pixel"},
    "overlay": {"on"},
    "note": {"text", "app"},
    "notes": {"app", "query"},
    "save_skill": {"name", "code", "doc"},
    "skills": set(),
    "done": set(),
    "input_mode": {"mode", "targets"},
    "input_target": {"hwnd"},
    "input_status": set(),
    "input_pause": {"paused"},
    "input_close": set(),
    "set_provider": {"provider"},
}


def test_skill_code_blocks_use_only_contract_helpers_and_parameters():
    root = pathlib.Path(__file__).resolve().parents[1] / "winhands"
    skill_md = (root / "SKILL.md").read_text(encoding="utf-8")
    bg_md = (root / "SKILL_BACKGROUND.md").read_text(encoding="utf-8")
    silent_md = (root / "SKILL_SILENT.md").read_text(encoding="utf-8")
    assert len(skill_md.encode("utf-8")) <= 15207
    assert len(bg_md.encode("utf-8")) <= 6144
    assert "name: winhands-background" in bg_md and "mcp__winhands-background__*" in bg_md
    assert "Raw `press(\"enter\")` is NOT guarded" not in skill_md
    assert "## Speed rules" in skill_md and "## 4b. Background mode" in skill_md

    for md_name, text in (("SKILL.md", skill_md), ("SKILL_BACKGROUND.md", bg_md), ("SKILL_SILENT.md", silent_md)):
        assert text.count("<!-- client:antigravity -->") == text.count("<!-- /client:antigravity -->")
        for m in re.finditer(r"```python\r?\n(.*?)^[ \t]*```", text, re.S | re.M):
            code = textwrap.dedent(m.group(1))
            before = text[:m.start()]
            in_games = "## 3. Games" in before and "## 4." not in before
            if not in_games:
                assert "sleep(" not in code, f"sleep() found in normal-mode block of {md_name}"
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    fn = node.func.id
                    assert fn in CONTRACT, f"unknown helper {fn!r} in {md_name}"
                    bad_kw = [kw.arg for kw in node.keywords if kw.arg and kw.arg not in CONTRACT[fn]]
                    assert not bad_kw, f"unknown kwargs {bad_kw} for {fn!r} in {md_name}"


def test_setup_grants_and_removes_antigravity_mcp_permissions_and_zero_offload_guidance(tmp_path):
    ag_cli_dir = tmp_path / ".gemini" / "antigravity-cli"
    ag_cli_dir.mkdir(parents=True)
    ag_settings = ag_cli_dir / "settings.json"
    ag_settings.write_text(json.dumps({
        "model": "Gemini 4 Carbon (High)",
        "permissions": {"allow": ["mcp(thread/ver_tarea)"]},
    }, indent=2), encoding="utf-8")

    assert cli.setup(home=tmp_path, which=_which(), run=Run(), command=CMD, out=lambda s: None, environ={}) == 0
    saved = json.loads(ag_settings.read_text(encoding="utf-8"))
    allow = saved["permissions"]["allow"]
    for perm in ("mcp(winhands/observe)", "mcp(winhands/run)",
                 "mcp(winhands-background/observe)", "mcp(winhands-background/run)"):
        assert perm in allow
    assert "mcp(thread/ver_tarea)" in allow

    ag_skill = cli.skill_text("antigravity")
    ag_bg_skill = cli.background_skill_text("antigravity")
    assert 'ServerName="winhands"' in ag_skill and "Zero-Offload" in ag_skill
    assert 'ServerName="winhands-background"' in ag_bg_skill and "Zero-Offload" in ag_bg_skill

    assert cli.setup(remove=True, home=tmp_path, which=_which(), run=Run(), command=CMD, out=lambda s: None, environ={}) == 0
    after = json.loads(ag_settings.read_text(encoding="utf-8"))
    assert after["permissions"]["allow"] == ["mcp(thread/ver_tarea)"]

