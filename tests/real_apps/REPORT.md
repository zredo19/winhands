# What was seen in real programs (0.6.1, 2026-12-31)

Programs: Chrome with a throwaway profile; `app.cs`, a WinForms app with a raw Win32 `Edit`, WinForms text boxes, a rich
text box, a list view with OLE drag and a card dragged with the mouse capture. All on a desktop that is never shown.
Run: `WINHANDS_REAL_APPS=1 pytest tests/test_real_apps.py` (about 11 minutes in series).

## 1. Enter in chats

| Where | Calls | Runs | Seen |
|---|---|---|---|
| Chrome page titled "WhatsApp", textarea | press, ctrl+enter, key, vkey, hold, key_down, vtext, type_keys, type(enter=True) | 3 | asks, page got no Enter; with confirm=True (6 of them) one message sent |
| the same, contenteditable | the same | 3 | the same |
| page "Notes", plain textarea | the same | 2 | never asks; one Enter each (hold/key_down: refused, they need real input) |
| winhands' invisible browser, "WhatsApp" | key, type(enter=True), type(keys=True) | 2 | asks; with the yes, one message |
| multi-line text box of the desktop app | type, vtext, press, key | 2 | never asks |

`type()`, `paste()` and `set_value()` with line breaks in a Chrome chat do NOT ask: the text is pasted whole and nothing is
sent (2 runs). That is right, but it is not what "line breaks must ask" says.

Wrong, both in `is_chat`, which is in tree.py now (strict xfails in the tests):
- **A chat with any other name sends without asking.** Page "Soporte" with a Send button: 7 kinds of call sent the message.
  Cause: `is_chat` only knows the names in `CHAT_APPS` . Needs a decision, for example to ask too
  when the last snapshot has a Send button beside the focused text field, which would also ask in contact forms.
- **It nags in a plain editor whose title holds one of those words** ("Signal processing notes"): `is_chat` reads the title
  of any program. This diff was tried on a copy: that test passes, the chat tests too, whole suite 964 passed.

```diff
--- winhands/tree.py
+++ winhands/tree.py
@@ -205,7 +205,9 @@
 
 
 def is_chat(exe, title):
-    return bool(CHAT_APPS.search(f"{exe} {title}"))
+    """By its program; by the title only where that names the site or the store app. A document can be called anything."""
+    named_by_title = not exe or exe.lower() in BROWSERS | {"firefox.exe", "applicationframehost.exe"}
+    return bool(CHAT_APPS.search(f"{exe} {title}" if named_by_title else exe))
 
 
 def route_line(target, fg):
```

## 2. Text and a busy app

The app was blocked just before the call, or at the very message that carries the text.

| Where | Blocked for | Seen |
|---|---|---|
| desktop app, 4 kinds of field; type (with and without target), set_value | 1.5 s (24 calls), 4.5 s (12) | once, except the case below |
| WinForms text box, blocked at SetValue | 23 s (2 calls) | once |
| Chrome page, textarea and contenteditable | 1 s before, 3 s at the write (12 calls, 2 runs) | once |
| paste, desktop app, 4 fields | 0 and 3 s (8 calls, 2 runs) | once; the clipboard is given back |
| paste/type of long text, Chrome page | 3 s (3 calls, 3 runs) | once; the clipboard is given back |
| the same | 10 s (3 calls, 3 runs) | "paste timed out", nothing written, and never the user's old copy |

Never twice. Not once, but said:
- A classic `Edit` blocked for more than 3 s at EM_REPLACESEL raises InputNotDelivered; nothing had arrived afterwards. The
  comment in `_set_text` (desk_controls.py) says that it is still applied later: not in the run that was looked at.
- A Chrome page blocked for 3 s before type(id): FocusFailed, nothing written.
- A Chrome page blocked for 3 s at the write: type() can raise "was not written" although the text arrives later, once. The
  message does tell to look before writing again.

Fixed:
- `paste()` never worked in a classic Edit or a WinForms text box, busy or not: "paste timed out". It now gives the field the
  text itself, without the clipboard, so a late one cannot paste what the user had copied. Restricted to `Edit`,
  `WindowsForms10.EDIT.*`, `TEdit`, and `TMemo` (other classes containing "edit" such as `TSynEdit` stay on `Ctrl+V`), uses
  keyboard focus unless `paste()` just clicked the field, checks `EM_GETLIMITTEXT` / `WM_GETTEXTLENGTH` / `EM_GETSEL` before
  and after `EM_REPLACESEL`, and allows multi-line text in single-line classic `Edit` (matching real `Ctrl+V`).
- `paste(replace=True)` in a page that is busy for 3 s left the field empty without an error, 1 of 7 times: the page read the
  text for the first Ctrl+V, only late, and the clipboard was given back before the second one.
- `_clip_restore()` previously gave up silently after ~60 ms if the clipboard was briefly locked, and `_holds_all()` released
  the clipboard lock between its `copy()` retries so a late `Ctrl+C` reply (CRLF from Chrome) could be saved as the user's
  previous clipboard by the next retry. `_clip_restore()` now retries up to 2 s (bounded), `paste()` and `_holds_all()`
  retry `_clip_give_back()` for up to 2 s (bounded), and `_holds_all()` keeps one `_clip_lock` / `_clip_save` snapshot
  across retries with `_reply_wait=1.5` and both LF/CRLF in `ours`.

Re-run after fixes (normal suite: 1003 passed, 3 skipped):
- `enter or document`: 5 passed, 2 xfailed (expected `CHAT_APPS` xfails).
- `text_reaches`: 11 passed.
- `drag`: 4 passed.
- `paste`: 6 passed, plus 4/4 repeats of `paste_reaches_a_busy_page` (and 9/9 before the `_holds_all` fix).

## 3. A drag that is stopped

| Where | Before | Now (3 runs) |
|---|---|---|
| card dragged with the capture (WinForms) | stopped at 95 %: dropped half-way on the board | stopped at 2, 50, 95 %: dropped nowhere, capture free, next click works |
| OLE drag of a file from a list view | dropped at once under the mouse cursor, stopped or not | cancelled (Escape), nothing dropped, next click works |
| pointer drag in a Chrome window | the release never arrived, not even when it ended | stopped: ends outside; ended: drops |
| HTML5 drag in a Chrome window | nothing dropped, no error | cancelled, nothing dropped, DragNotDone |

When the app stops answering in the middle of a drag, the button stays down for it until it is back, and the drag then ends
outside: InputNotDelivered says so. Only seen with fakes.

So a background `drag()` can no longer be tried with files or HTML5 in a visible browser: it raises DragNotDone and says what
to use. It never worked, because Windows takes the drop point from the real cursor.

## Not tested, and what is missing

- `drag(real=True)` stopped half-way: it released (dropped) where it was; it now presses Escape first. Only with fakes:
  SendInput needs the input desktop. Missing: the user's screen for a minute, a file dragged between two temporary folders.
- `press`, `hold` and `key_down` with real input in a chat: the guard was seen, the real Enter was not.
- An OLE drop in the user's own windows: on the hidden desktop the cursor reads (0, 0) and the test puts the target there.
- A stopped drag in the invisible browser (cdp.py): not run in a real one, only the simulated tests.
- Real chat programs, Explorer, Edge, and a window that shares its browser with the user's window in front.
