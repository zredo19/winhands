# winhands

<!-- mcp-name: io.github.zredo19/winhands -->

[![CI](https://github.com/zredo19/winhands/actions/workflows/ci.yml/badge.svg)](https://github.com/zredo19/winhands/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/winhands.svg)](https://pypi.org/project/winhands/)

**Claude works in your Windows apps while you keep using your PC.** In the background it does not
take your mouse, your keyboard focus or the window you have in front. Only games and drawing need the real mouse and keyboard.

winhands is a compact MCP server for Claude Code, or any MCP client. It operates desktop apps and open
Brave/Chrome/Edge tabs in the background, and can also drive an optional headless browser, draw in canvases and play games.

<!-- demo video goes here -->
![The window-scoped AI overlay: rounded gradient border, status pill and agent cursor](https://raw.githubusercontent.com/zredo19/winhands/main/docs/img/overlay-states.png)
*Window-scoped overlay while Claude works on a visible window: rounded gradient border and floating status pill in four states (working, thinking, paused, stopped).*

## Install

Windows 10 2004+ or 11, and Claude Code or any MCP client. In PowerShell:

```powershell
winget install astral-sh.uv    # once; installs uv, which brings its own Python (check the id with: winget search uv)
uv tool install winhands
winhands setup
```

`winhands setup` registers the MCP server in Claude Code (user scope) and installs/syncs the skill into
`~/.claude/skills/winhands` (plus Antigravity CLI skill & MCP instructions when present). If `claude` is not on your PATH it prints the config snippet for other MCP clients instead.
Then restart Claude Code and paste one of the examples below.

Already have Python 3.11+? `pip install winhands`, then `winhands setup`.

- Update: `uv tool upgrade winhands`
- Uninstall: `winhands setup --remove`, then `uv tool uninstall winhands`
- See what `setup` would do without changing anything: `winhands setup --dry-run`
- Windows blocked `winhands.exe`? See [Troubleshooting](#troubleshooting). There is also a [one-line installer](#one-line-installer).

## Try it

- "Use winhands to open Notepad and write a haiku about Windows"
- "Use winhands to work out 123 x 456 in the Calculator app"
- "Use winhands to open wikipedia.org in my browser, in the background, and sum up today's featured article"

**Ctrl + Left Alt + Q** stops the action in progress. Between actions, interrupt the AI in its own window (Esc in
Claude Code). winhands runs with the same privileges as Claude Code's shell tool: read
[Safety](#safety) before giving it anything sensitive.

## Benchmark vs Windows-MCP

The same tasks run on the same machine, with each server driven the way an optimal agent would use it.
There were 3 reps per task. Script: [`bench/bench.py`](https://github.com/zredo19/winhands/blob/main/bench/bench.py), raw data:
[`bench/results.json`](https://github.com/zredo19/winhands/blob/main/bench/results.json).

| Task | Server | Success | Tool calls | Tool time | Tokens returned |
|---|---|---|---|---|---|
| Calculator 123×456 | **winhands** | **3/3** | **2** | **8.0 s** | **603** |
| | Windows-MCP 0.8.5 | 2/3 | 12 | 31.0 s | 6,060 |
| Notepad: type, Save As, verify file | **winhands** | **3/3** | **3** | **12.9 s** | **2,037** |
| | Windows-MCP 0.8.5 | 3/3 | 7 | 21.6 s | 8,601 |

The tool schema is sent on every turn: winhands uses about 815 tokens and Windows-MCP about 4,780.

Notes on method:
- Tokens are estimated: text is chars / 3.5, and images are `ceil(w/28)·ceil(h/28)` per Anthropic's vision docs.
- Tool time excludes model thinking. Each extra call also costs a model turn in a real agent.
- Windows-MCP's snapshot lists only interactive elements of the focused window, so reading the
  calculator result needs a screenshot. Its failed rep missed the calculator in that snapshot.
- Windows-MCP dropped rapid consecutive clicks. A 1 s pause between its clicks, not counted, mimics agent pacing.

## How it works

Its design follows the computer-use harness of OpenAI's GPT-6 Astra in the Codex/ChatGPT desktop app,
and goes past it where that harness is weak (no key holds, no raw mouse, no local control loops):

1. **Accessibility tree first, pixels when needed.** A Codex-style UI Automation tree
   (`12 button "Save" (focused)`), plus screenshots automatically when a window is canvas-like
   (games, Paint), OCR, grid rulers, Set-of-Marks and burst montages.
2. **Zero-focus-steal background & Ghost Mode.** Its own virtual mouse and background UIA/Win32 input
   operate covered, minimized, or background Brave/Chrome/Edge windows while you keep working or playing
   — without moving your physical cursor or stealing window focus. Clicking an unselected browser tab
   detaches it into an invisible edge-parked Ghost window and reattaches it cleanly on `done()`.
   Native `#32770` file pickers (`upload()`) run off-screen in any OS language with zero focus steal.
3. **Optional isolated headless browser (`browser(url)`), only when you ask for one.** Launches Brave (or Chrome/Edge) on a separate
   invisible profile with persistent logins, cross-origin iframe inspection, direct `js()` evaluation,
   and hit-test verified clicks — no remote-debugging flags or prompts on your own browser.
4. **Code mode.** The model writes Python in a persistent REPL and batches many actions per turn,
   including local perceive→act loops that run at 10–30 Hz without model round-trips.
5. **Built-in validation & fail closed.** Every `run` returns a UI diff (or the full tree of a new dialog).
   Element ids are bound to the latest snapshot; changed or vanished targets raise `StaleTarget` instead
   of clicking the wrong control.
6. **Multi-agent & user safety.** Never touches the window you have in front. Concurrent Claude,
   Antigravity, or Codex sessions serialize per window via Windows kernel mutexes and preserve all
   Windows clipboard formats (keeping Win+V history clean). When you look at a window it is driving
   (foreground or side-by-side), a lightweight non-topmost AI-colored gradient border, `"winhands is working"`
   pill, and virtual cursor (click-through and excluded from screenshots) hug only that window and hide
   automatically whenever it is minimized, ghosted, or covered; `Ctrl+LeftAlt+Q` aborts immediately, and
   touching the physical mouse/keyboard during real input triggers `UserInterrupt`.
7. **Memory.** Per-app notes and reusable skills (Voyager-style) that persist across sessions.

![Agent cursor at 2x in the three palettes](https://raw.githubusercontent.com/zredo19/winhands/main/docs/img/overlay-cursor.png)
*The agent cursor at 2x: idle, moving (trail) and click (ripple), in the Claude, Antigravity and Codex palettes.*

## Tools (2, ~815 tokens of schema)

| Tool | Modes / helpers |
|---|---|
| `observe(target, mode, region, grid, marks, frames, scale)` | `auto` (tree + shot if canvas-like), `tree`, `both`, `diff`, `shot`, `ocr`, `burst`, `windows`, `tabs` |
| `run(code, timeout, confirm)` | UIA & Background: `click dclick rclick set_value action type copy paste upload key scroll find wait_for focus app windows menu minimize reattach_tabs done sh` · Browser (CDP): `browser tabs tab new_tab navigate reload back close_tab js dialog` · Input: `press hold key_down key_up type_keys move move_rel click_at drag wheel release_all` · Vision: `show grab pixel find_color locate save_template ocr find_text click_text click_xy wait_change wait_stable` · Memory: `note notes save_skill skills` |

Input uses `SendInput` with scan codes (DirectInput/raw-input games see real keys) and raw relative
mouse for game cameras. Window capture uses `PrintWindow(PW_RENDERFULLCONTENT)`, so covered windows
are read correctly. Apps launched with `app()` survive the MCP session (launched through WMI,
outside the client's kill-on-close job).

## End-to-end results (real desktop, Windows 10, Spanish UI)

| Test | Result |
|---|---|
| Paint: draw a house (shapes by drag, palette swatches found by color, bucket fills), save PNG | 6/6 layout and color checks pass; one `run` of 11 s |
| Game probe (Chrome, pointer lock): scan codes W/A/S/D/Space/ShiftLeft | all six received as physical key codes |
| Raw relative mouse under pointer lock | sent (70, 30) → page received DX 70, DY 30 exactly |
| Buttons / wheel | L, M, R and wheel −3 received |
| 10 s aim test driven by one local loop (`find_color` → `click_at`) | 88 hits, 6 misses |
| OCR of known Notepad text | 30/34 words (88%) in 118 ms. Misses: the first glyph touching the edit border, and I/l confusion |

## Other ways to install

### One-line installer

Installs uv if missing, then does the same as the commands above. You can read the
[script](https://github.com/zredo19/winhands/blob/main/install.ps1) first; it needs no admin rights.

```powershell
irm https://raw.githubusercontent.com/zredo19/winhands/main/install.ps1 | iex
```

With Exo, the voice assistant (also creates its Start Menu and Desktop shortcuts; use `winhands[exo-gpu]` with an NVIDIA GPU):

```powershell
$env:WINHANDS_SPEC='winhands[exo]'; irm https://raw.githubusercontent.com/zredo19/winhands/main/install.ps1 | iex
```

To uninstall with it:

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/zredo19/winhands/main/install.ps1))) -Uninstall
```

Prefer to do it by hand from the repo? See [Manual install](#manual-install).

### Manual install

Windows 10 2004+ / 11, Python 3.11+. To run the development version from GitHub with [uv](https://docs.astral.sh/uv/):

```powershell
uv tool install --compile-bytecode git+https://github.com/zredo19/winhands
winhands setup
```

`winhands setup` registers the MCP server and installs the skill (perceive → batch → validate, game guidance, safety
rules). To do those two steps yourself: `claude mcp add winhands --scope user -- winhands`, and copy
[`winhands/SKILL.md`](https://github.com/zredo19/winhands/blob/main/winhands/SKILL.md) to `~/.claude/skills/winhands/SKILL.md`.

Any MCP client works: the server command is just `winhands` (stdio). Set `WINHANDS_OVERLAY=0` for silent mode,
`WINHANDS_BORDER=0` for cursor-only, `WINHANDS_LINGER=90` for how long the thinking indicator stays up between
actions, and `WINHANDS_SHARED=0` for strict mode. From source:
`pip install -e .` in a venv, then point the client at `python -m winhands`.

## Exo, the voice assistant (experimental)

Exo is an optional desktop widget for Exotype: an armored robot Darwin's frog docked at the screen edge. Click it
(or press **Ctrl+Alt+Space**), talk, and it drives your PC through winhands.

```powershell
pip install "winhands[exo]"        # or winhands[exo-gpu] with an NVIDIA GPU (5x faster speech-to-text)
winhands exo --shortcut            # Start Menu + Desktop shortcuts ("Exo"), no console window
winhands exo                       # or just run it
```

- **Brain:** your own Claude Code, unmodified and logged in with your own account. Exo starts one long-lived
  `claude -p` session (stream-json) with only the winhands tools, so turns after the first start in ~2 s. Exo never
  sees your credentials and calls no API itself.
- **Ears:** Whisper runs locally (faster-whisper): `large-v3-turbo` on an NVIDIA GPU, `small` on the CPU otherwise.
  Recording stops by itself after you stop talking. `EXO_WHISPER` picks another model.
- **Voice:** Kokoro, a local neural voice that sounds human (Alex, Dora or Santa; downloaded once, ~340 MB, into
  `~/.exo/models`), spoken sentence by sentence so it starts in about a second. The Windows voice "Pablo" is the
  fallback. Pick the voice or mute it from the speaker menu in the panel.
- **Window:** translucent and always on top. It never takes the keyboard focus unless you type in it, so "this
  window" keeps meaning the app you were using. Exo tells Claude which window that was. Drag the frog to move it.
- **Safety:** the winhands guards still apply. Risky actions are asked back to you in the conversation, and you
  confirm by voice. Logs live in `~/.exo/exo.log`.

## Safety

- **Foreground protection:** real input (`real=True`, `press`, `hold`, `focus`) never touches the window the user has in front (`ForegroundBlocked`), so you can keep working or gaming while `winhands` operates another window in the background.
- **Multi-agent locking:** concurrent MCP sessions serialize access per window using Windows kernel mutexes (`WINHANDS_LOCK_TIMEOUT=15` s) and a shared clipboard lock that restores all Windows clipboard formats cleanly.
- **Ctrl + Left Alt + Q** aborts the running action. AltGr+Q still types `@`.
- Shared mode (default): the user can keep working while a run acts through UIA patterns. Physical input
  that collides with a run driving the real mouse/keyboard aborts it (`UserInterrupt`); real input waits for
  the user to go idle first. The tool never fights the user for control. `WINHANDS_SHARED=0` restores strict mode.
- The low-level keyboard/mouse hooks behind both features exist only while a `run` is acting. Nothing hooks
  system input while the server idles in a Claude Code session.
- Keys are only sent to a verified foreground target. All held keys and buttons are released on any abort.
- `sh()`, `app()` with a command for a shell (`cmd /c ...`), clicks on elements named like Send, Buy, Pay, Delete,
  Install or Allow, and Enter in chat apps require `run(..., confirm=True)`.
- Denylisted windows (password managers, banking) are refused, and so are screen captures that show one.
- `run` executes arbitrary Python: the same privilege as Claude Code's shell tool, gated by the client's permission prompts.
- Online games with anti-cheat: automation may violate their terms and risk a ban. winhands makes
  no attempt to hide or evade detection.

## Limits

- The harness makes a model faster and cheaper on the desktop. It does not make it smarter.
- Reflex gameplay needs local loops written by the model, or pausing the game. Model round-trips take seconds.
- Exclusive-fullscreen games may capture black; use borderless mode. Windows OCR skips isolated single
  characters and glyphs touching strong borders. Template matching is exact-scale.
- Elevated (admin) windows ignore input from a non-elevated server (Windows UIPI).

## Tests

```bash
python -m pytest -q
```

## Troubleshooting

**"An Application Control policy has blocked this file"** (Spanish Windows: *"Una directiva de Control de aplicaciones bloqueó este archivo"*)
when running `winhands` or `winhands setup`: Windows App Control / Smart App Control blocks unsigned `.exe` launchers such as
`winhands.exe`. winhands registers `python -m winhands`, so it never needs that `.exe`; run setup through the tool's Python instead
(add `--remove` to undo it, `--version` to check that Python itself runs):

```powershell
& (Join-Path (uv tool dir) 'winhands\Scripts\python.exe') -m winhands setup
```
