"""Floating, always-on-top usage bar (Windows, tkinter only): AmSC budget, Codex limits, Claude Code activity.

Data sources are in usage_sources.py:
- AmSC: what is left of your personal budget, project share and Google allocation (live from the gateway).
- Codex: % of each Codex limit window used, from the Codex CLI's own session logs (as of your last Codex use).
- Claude: whether a Claude limit is active now, and tokens used by Claude Code in the last 5 h and 7 days,
  from Claude Code's session logs. A "% of plan used" figure is not available locally.

Run:  pythonw usage_widget.pyw   (or a shortcut to it)
Use:  drag to move (position is remembered) · double-click: compact / full · right-click: menu
      (sections, opacity, dashboards) · title-bar buttons: pin on top, refresh now, close · Esc closes.

Window design (borderless top-most card, drag vs click, pin toggle, bar coloured by what is left)
adapted from claude-usage-tray by ksmaster03, https://github.com/ksmaster03/claude-usage-tray,
under the MIT License:

    Copyright (c) 2026 ksmaster03

    Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
    associated documentation files (the "Software"), to deal in the Software without restriction,
    including without limitation the rights to use, copy, modify, merge, publish, distribute,
    sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all copies or
    substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT
    NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
    NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES
    OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
    CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""
import datetime as dt
import json
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import usage_sources as src  # noqa: E402

CONFIG = HERE / "widget_config.json"
LINKS = {"MAG dashboard": "https://mag.genesis.americansciencecloud.org/dashboard/",
         "Claude usage page": "https://claude.ai/settings/usage"}
POLL_S = 120                       # how often to refresh
RED_AT, ORANGE_AT = 20, 50         # % remaining
W, PAD = 310, 14
H_HEAD, H_BAR, H_TEXT = 26, 54, 38
SECTIONS = ("AmSC", "Codex", "Claude")

KEY = "#010203"                    # transparent colour (rounded corners)
BG, TXT, SUB, TRACK, LINE = "#1f2329", "#e8eaed", "#9aa0a6", "#3c4043", "#2f343b"
GREEN, ORANGE, RED, GREY = "#34a853", "#f29900", "#ea4335", "#80868b"
BTN, BTN_HOVER, BTN_ON, BTN_ON_HOVER, BTN_GAP = "#30353d", "#454b55", "#1d3a28", "#275236", 6
FONT = "Segoe UI"


def virtual_screen():
    """(left, top, right, bottom) of the whole desktop across all monitors (Windows)."""
    try:
        import ctypes
        m = ctypes.windll.user32.GetSystemMetrics
        x, y = m(76), m(77)
        return x, y, x + m(78), y + m(79)
    except Exception:
        return 0, 0, 1920, 1080


def colour(left_pct):
    return RED if left_pct <= RED_AT else ORANGE if left_pct <= ORANGE_AT else GREEN


def human(n):
    for unit, div in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if n >= div:
            return f"{n / div:.1f} {unit}"
    return str(int(n))


def at(epoch):
    """Epoch -> 'today 15:30' / 'Dec 14 15:30' (local time)."""
    t = dt.datetime.fromtimestamp(epoch)
    day = "today" if t.date() == dt.date.today() else f"{t.strftime('%b')} {t.day}"
    return f"{day} {t.strftime('%H:%M')}"


def when(text):
    """AmSC reset field: ISO time -> 'resets Jan 1 (23 d)'; 'expires …' passes through."""
    if not text or text.startswith("expires"):
        return text or ""
    try:
        t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return f"resets {t.strftime('%b')} {t.day} ({(t - dt.datetime.now(dt.timezone.utc)).days} d)"
    except ValueError:
        return ""


# ---------- turn source data into rows ----------
# bar row:  ("bar",  label, right_text, frac_used, colour, foot_left, foot_right)
# text row: ("text", label, right_text, colour, foot_left, foot_right)
def rows_amsc(d):
    if "rows" not in d:
        return [], d.get("error"), None
    rows, worst = [], 100.0
    for lbl, spend, budget, reset in d["rows"]:
        left = budget - spend
        pct = 100 * left / budget
        worst = min(worst, pct)
        rows.append(("bar", lbl, f"${left:,.2f} left", spend / budget, colour(pct),
                     f"${spend:,.2f} of ${budget:,.0f} used ({100 - pct:.1f} %)", when(reset)))
    lb = d["rows"][0]
    compact = (f"AmSC ${lb[2] - lb[1]:,.2f}", colour(worst))
    return rows, d.get("error"), compact


def rows_codex(d):
    if "windows" not in d:
        return [], d.get("error"), None
    rows, worst = [], 100.0
    for w in d["windows"]:
        left = 100 - w["used"]
        worst = min(worst, left)
        foot_r = "reset since last use" if w["expired"] else (f"resets {at(w['resets_at'])}" if w["resets_at"] else "")
        rows.append(("bar", f"{w['name'].capitalize()} limit", f"{left:.0f} % left", w["used"] / 100,
                     colour(left), f"{w['used']:.0f} % used", foot_r))
    note = None
    if d.get("as_of"):
        t = src._ts(d["as_of"])
        note = f"as of last Codex use, {at(t)}" if t else None
    if d.get("blocked"):
        note = f"limit reached: {d['blocked']}"
    return rows, note, (f"Codex {worst:.0f}%", colour(worst))


def rows_claude(d):
    if "h5" not in d:
        return [], d.get("error"), None
    rows, note = [], None
    plan = d.get("plan") or {}
    lim = d.get("limited")
    if plan.get("windows"):
        # estimate: last exact reading + weighted Claude Code tokens since (usage_sources.ClaudeScanner.estimate)
        worst = 100.0
        for w in plan["windows"]:
            left = max(0.0, 100 - w["used"])
            worst = min(worst, left)
            foot_r = f"resets {at(w['resets_at'])}" if w["resets_at"] else "new window starts with next reply"
            rows.append(("bar", f"{w['name']} limit  (estimate)", f"{left:.0f} % left", w["used"] / 100,
                         colour(left), f"~{w['used']:.0f} % used", foot_r))
        seen = max((w.get("seen") or 0) for w in plan["windows"])
        note = f"exact {at(seen)} + use since · right-click to update"
        compact = (f"Claude ~{worst:.0f}%", RED if lim else colour(worst))
        if lim:
            note = f"limit reached ({(lim[1] or '').replace('_', '-')}), resets {at(lim[2])}"
    else:
        if lim:
            kind = (lim[1] or "usage").replace("_", "-")
            rows.append(("text", "Claude limit", "reached", RED, f"{kind} limit", f"resets {at(lim[2])}"))
            compact = ("Claude limited", RED)
        else:
            last = d.get("last_limit")
            foot = f"last hit {at(last[0])} ({(last[1] or '').replace('_', '-')})" if last else "never hit"
            rows.append(("text", "Claude limit", "not limited", GREEN, foot, ""))
            compact = ("Claude ok", GREEN)
        note = "right-click > Set Claude % to start the 5-hour / weekly estimate"
    w5, w7 = d["h5"], d["d7"]
    rows.append(("text", "Claude Code tokens", f"{human(w5['tokens'])} / {human(w7['tokens'])}", TXT,
                 f"last 5 h / 7 days · {w5['replies']} / {w7['replies']} replies", "incl. cache reads"))
    return rows, note, compact


# ---------- window ----------
class Widget:
    def __init__(self):
        self.cfg = self.load_cfg()
        self.data, self.pending, self.busy = {}, None, False
        self.press, self.timer, self.pos = None, None, None
        self.buttons, self.hover = {}, None
        self.claude = src.ClaudeScanner()

        self.root = root = tk.Tk()
        root.overrideredirect(True)
        root.configure(bg=KEY)
        root.attributes("-topmost", self.cfg["pinned"])
        root.attributes("-alpha", self.cfg["opacity"])
        try:
            root.attributes("-transparentcolor", KEY)
        except tk.TclError:
            pass
        self.btn_font = tkfont.Font(family=FONT, size=8, weight="bold")
        self.cv = tk.Canvas(root, width=W, height=100, bg=KEY, highlightthickness=0, bd=0)
        self.cv.pack()

        self.menu = tk.Menu(root, tearoff=0)
        self.menu.add_command(label="Refresh now", command=self.refresh)
        self.menu.add_command(label="One line / details  (double-click)", command=self.toggle_compact)
        self.menu.add_command(label="Pin on top / unpin", command=self.toggle_pin)
        self.menu.add_command(label="Set Claude % from usage page…", command=self.ask_claude)
        self.show_vars = {}
        sec = tk.Menu(self.menu, tearoff=0)
        for s in SECTIONS:
            v = tk.BooleanVar(value=s not in self.cfg["hidden"])
            self.show_vars[s] = v
            sec.add_checkbutton(label=s, variable=v, command=lambda s=s: self.toggle_section(s))
        self.menu.add_cascade(label="Show sections", menu=sec)
        op = tk.Menu(self.menu, tearoff=0)
        for v in (1.0, 0.92, 0.8, 0.65):
            op.add_command(label=f"{int(v * 100)} %", command=lambda v=v: self.set_opacity(v))
        self.menu.add_cascade(label="Opacity", menu=op)
        links = tk.Menu(self.menu, tearoff=0)
        for name, url in LINKS.items():
            links.add_command(label=name, command=lambda u=url: webbrowser.open(u))
        self.menu.add_cascade(label="Open in browser", menu=links)
        self.menu.add_separator()
        self.menu.add_command(label="Close", command=self.close)

        self.cv.bind("<Button-1>", self.on_press)
        self.cv.bind("<B1-Motion>", self.on_drag)
        self.cv.bind("<ButtonRelease-1>", self.on_release)
        self.cv.bind("<Double-Button-1>", lambda e: self.toggle_compact())
        self.cv.bind("<Motion>", self.on_motion)
        self.cv.bind("<Leave>", lambda e: self.on_motion(type("E", (), {"x": -1, "y": -1})))
        self.cv.bind("<Button-3>", lambda e: self.menu.tk_popup(e.x_root, e.y_root))
        root.bind("<Escape>", lambda e: self.close())

        self.place()
        self.draw()
        self.refresh()
        root.after(500, self.check_pending)
        root.after(2000, self.keep_on_top)

    def keep_on_top(self):
        """Windows can drop a borderless window behind others (taskbar, full-screen apps); re-assert it."""
        if self.cfg["pinned"] and not self.press:
            self.root.attributes("-topmost", False)
            self.root.attributes("-topmost", True)
            self.root.lift()
        self.root.after(3000, self.keep_on_top)

    # config
    def load_cfg(self):
        cfg = {"x": None, "y": None, "pinned": True, "compact": False, "opacity": 0.92, "hidden": []}
        try:
            cfg.update(json.loads(CONFIG.read_text(encoding="utf-8-sig")))
        except (OSError, ValueError):
            pass
        return cfg

    def save_cfg(self):
        try:
            CONFIG.write_text(json.dumps(self.cfg, indent=1))
        except OSError:
            pass

    def place(self):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        vl, vt, vr, vb = virtual_screen()
        x = self.cfg["x"] if self.cfg["x"] is not None else sw - W - 24
        y = self.cfg["y"] if self.cfg["y"] is not None else sh - 400
        self.pos = (min(max(vl, x), vr - 60), min(max(vt, y), vb - 30))     # keep it on some monitor

    # data refresh (files and network in a thread, drawing on the Tk thread)
    def refresh(self):
        if self.busy:
            return
        self.busy = True
        self.draw()

        def work():
            out = {}
            for name, fn in (("AmSC", src.amsc), ("Codex", src.codex), ("Claude", self.claude.scan)):
                try:
                    out[name] = fn()
                except Exception as e:                      # one broken source must not stop the others
                    out[name] = {"error": f"{type(e).__name__}: {e}"[:60]}
            out["time"] = time.strftime("%H:%M")
            self.pending = out
        threading.Thread(target=work, daemon=True).start()

    def check_pending(self):
        if self.pending is not None:
            new, self.pending, self.busy = self.pending, None, False
            for k, v in new.items():                       # keep last good AmSC numbers if offline
                old = self.data.get(k)
                if k == "AmSC" and "error" in v and old and "rows" in old:
                    old["error"] = v["error"]
                else:
                    self.data[k] = v
            self.draw()
            if self.timer:
                self.root.after_cancel(self.timer)      # one poll timer, even after manual refreshes
            self.timer = self.root.after(POLL_S * 1000, self.refresh)
        self.root.after(500, self.check_pending)

    def sections(self):
        out = []
        for name, fn in (("AmSC", rows_amsc), ("Codex", rows_codex), ("Claude", rows_claude)):
            if name in self.cfg["hidden"]:
                continue
            d = self.data.get(name)
            rows, note, compact = fn(d) if d else ([], "loading…", None)
            out.append((name, rows, note, compact))
        return out

    # drawing
    def rrect(self, x0, y0, x1, y1, r, fill):
        c = self.cv
        c.create_rectangle(x0 + r, y0, x1 - r, y1, fill=fill, width=0)
        c.create_rectangle(x0, y0 + r, x1, y1 - r, fill=fill, width=0)
        for cx, cy in ((x0, y0), (x1 - 2 * r, y0), (x0, y1 - 2 * r), (x1 - 2 * r, y1 - 2 * r)):
            c.create_oval(cx, cy, cx + 2 * r, cy + 2 * r, fill=fill, width=0)

    def bar(self, x0, y0, x1, frac, fill):
        self.rrect(x0, y0, x1, y0 + 8, 4, TRACK)
        if frac > 0:
            self.rrect(x0, y0, max(x0 + 8, x0 + (x1 - x0) * min(1.0, frac)), y0 + 8, 4, fill)

    def button_specs(self):
        """(name, label, active, width) for the title-bar buttons."""
        pinned = self.cfg["pinned"]
        specs = [("mode", "Details ▾" if self.cfg["compact"] else "One line ▴", False),
                 ("refresh", "Refreshing…" if self.busy else "⟳ Refresh", False),
                 ("pin", "On top ✓" if pinned else "On top", pinned),
                 ("close", "✕", False)]
        return [(n, l, a, self.btn_font.measure(l) + 16) for n, l, a in specs]

    def on_motion(self, e):
        name = next((n for n, (x0, y0, x1, y1) in self.buttons.items()
                     if x0 <= e.x <= x1 and y0 <= e.y <= y1), None)
        if name != self.hover:
            self.hover = name
            self.cv.config(cursor="hand2" if name else "")
            self.draw()

    def draw(self):
        c = self.cv
        c.delete("all")
        secs = self.sections()
        compact = self.cfg["compact"]
        btns = self.button_specs()
        btn_w = sum(w for *_, w in btns) + BTN_GAP * (len(btns) - 1)
        ww = max(W, PAD + 60 + btn_w + PAD)
        if compact:
            h = 40
            bold = tkfont.Font(family=FONT, size=9, weight="bold")
            items = [comp or (f"{name} …", GREY) for name, _, _, comp in secs]
            ww = PAD + sum(14 + bold.measure(t) + 12 for t, _ in items) + 4 + btn_w + PAD
        else:
            h = 40 + 20
            for _, rows, note, _ in secs:
                h += H_HEAD + sum(H_BAR if r[0] == "bar" else H_TEXT for r in rows) + (16 if note else 0)
        c.config(height=h, width=ww)
        self.rrect(0, 0, ww, h, 12, BG)

        # title-bar buttons, right to left: close, on top, refresh, one line / details
        self.buttons = {}
        bx = ww - PAD
        for name, label, active, w in reversed(btns):
            x0 = bx - w
            hover = self.hover == name
            fill = (BTN_ON_HOVER if hover else BTN_ON) if active else (BTN_HOVER if hover else BTN)
            self.rrect(x0, 9, bx, 31, 6, fill)
            c.create_text((x0 + bx) / 2, 20, text=label, fill=GREEN if active else TXT, font=self.btn_font)
            self.buttons[name] = (x0, 9, bx, 31)
            bx = x0 - BTN_GAP

        if compact:
            x = PAD
            for text, col in items:
                c.create_oval(x, 15, x + 9, 24, fill=col, width=0)
                c.create_text(x + 14, 20, anchor="w", fill=TXT, font=bold, text=text)
                x += 14 + bold.measure(text) + 12
        else:
            c.create_text(PAD, 20, anchor="w", fill=TXT, font=(FONT, 11, "bold"), text="Usage")
            y = 40
            for name, rows, note, _ in secs:
                c.create_line(PAD, y + 4, W - PAD, y + 4, fill=LINE)
                c.create_text(PAD, y + 16, anchor="w", fill=SUB, font=(FONT, 8, "bold"), text=name.upper())
                y += H_HEAD
                for r in rows:
                    if r[0] == "bar":
                        _, lbl, right, frac, col, foot_l, foot_r = r
                        c.create_text(PAD, y + 6, anchor="w", fill=SUB, font=(FONT, 9), text=lbl)
                        c.create_text(W - PAD, y + 6, anchor="e", fill=TXT, font=(FONT, 10, "bold"), text=right)
                        self.bar(PAD, y + 18, W - PAD, frac, col)
                        c.create_text(PAD, y + 38, anchor="w", fill=SUB, font=(FONT, 8), text=foot_l)
                        c.create_text(W - PAD, y + 38, anchor="e", fill=SUB, font=(FONT, 8), text=foot_r)
                        y += H_BAR
                    else:
                        _, lbl, right, col, foot_l, foot_r = r
                        c.create_text(PAD, y + 6, anchor="w", fill=SUB, font=(FONT, 9), text=lbl)
                        c.create_text(W - PAD, y + 6, anchor="e", fill=col, font=(FONT, 10, "bold"), text=right)
                        c.create_text(PAD, y + 24, anchor="w", fill=SUB, font=(FONT, 8), text=foot_l)
                        c.create_text(W - PAD, y + 24, anchor="e", fill=SUB, font=(FONT, 8), text=foot_r)
                        y += H_TEXT
                if note:
                    err = rows == [] or "error" in (self.data.get(name) or {})
                    c.create_text(PAD, y + 4, anchor="w", fill=RED if err and note != "loading…" else SUB,
                                  font=(FONT, 8), text=note)
                    y += 16
            if self.data.get("time"):
                c.create_text(W - PAD, h - 14, anchor="e", fill=SUB, font=(FONT, 8),
                              text=f"updated {self.data['time']}")

        # keep the whole card on screen when it grows (above the taskbar)
        x, y = self.pos
        vl, vt, vr, vb = virtual_screen()
        y = max(vt, min(y, vb - h - 48))
        x = max(vl, min(x, vr - ww))
        self.pos = (x, y)
        self.root.geometry(f"{ww}x{h}+{x}+{y}")

    # interaction (drag vs click as in claude-usage-tray)
    def on_press(self, e):
        self.press = (e.x_root, e.y_root, *self.pos)

    def on_drag(self, e):
        if self.press:
            px, py, wx, wy = self.press
            self.pos = (wx + e.x_root - px, wy + e.y_root - py)
            self.root.geometry(f"+{self.pos[0]}+{self.pos[1]}")

    def on_release(self, e):
        if not self.press:
            return
        px, py, _, _ = self.press
        self.press = None
        if abs(e.x_root - px) < 5 and abs(e.y_root - py) < 5:
            for name, (x0, y0, x1, y1) in self.buttons.items():
                if x0 <= e.x <= x1 and y0 <= e.y <= y1:
                    {"close": self.close, "refresh": self.refresh, "pin": self.toggle_pin,
                     "mode": self.toggle_compact}[name]()
                    return
        else:
            self.cfg["x"], self.cfg["y"] = self.pos
            self.save_cfg()

    def toggle_pin(self):
        self.cfg["pinned"] = not self.cfg["pinned"]
        self.root.attributes("-topmost", self.cfg["pinned"])
        self.save_cfg()
        self.draw()

    def toggle_compact(self):
        self.cfg["compact"] = not self.cfg["compact"]
        self.save_cfg()
        self.draw()

    def toggle_section(self, name):
        hidden = set(self.cfg["hidden"])
        hidden.symmetric_difference_update({name})
        if len(hidden) == len(SECTIONS):                 # keep at least one section
            hidden.discard(name)
            self.show_vars[name].set(True)
        self.cfg["hidden"] = sorted(hidden)
        self.save_cfg()
        self.draw()

    def ask_claude(self):
        """Type in the exact figures from Settings > Usage; the estimate restarts from them."""
        webbrowser.open(LINKS.get("Claude usage page", "https://claude.ai/settings/usage"))
        top = tk.Toplevel(self.root)
        top.title("Claude usage – exact reading")
        top.attributes("-topmost", True)
        top.resizable(False, False)
        tk.Label(top, text="Copy from Claude > Settings > Usage (blank = keep):", anchor="w").grid(
            row=0, column=0, columnspan=3, sticky="w", padx=10, pady=(10, 4))
        tk.Label(top, text="% used").grid(row=1, column=1)
        tk.Label(top, text="resets in (e.g. 4h 49m, 1d 14h)").grid(row=1, column=2, padx=(0, 10))
        fields = {}
        anchors = src.read_anchors()
        for r, (key, name, _) in enumerate(src.WINDOWS, start=2):
            tk.Label(top, text=f"{name} limit").grid(row=r, column=0, sticky="w", padx=10)
            pe, re_ = tk.Entry(top, width=7), tk.Entry(top, width=16)
            pe.grid(row=r, column=1, padx=4, pady=2)
            re_.grid(row=r, column=2, padx=(0, 10), pady=2, sticky="w")
            fields[key] = (pe, re_)
        msg = tk.Label(top, text="", fg="#c0392b")
        msg.grid(row=5, column=0, columnspan=3)

        def parse_in(text):
            text = text.strip().lower()
            if not text:
                return None
            secs, num = 0, ""
            units = {"d": 86400, "h": 3600, "m": 60}
            for ch in text.replace("hr", "h").replace("min", "m").replace(" ", ""):
                if ch.isdigit():
                    num += ch
                elif ch in units and num:
                    secs += int(num) * units[ch]; num = ""
                elif ch == ":" and num:                 # 4:49 = hours:minutes
                    secs += int(num) * 3600; num = ""; units["m"] = 60
                else:
                    raise ValueError
            if num:
                secs += int(num) * 60 if ":" in text else int(num) * 3600
            return time.time() + secs

        def save(_=None):
            vals = {}
            try:
                for key, (pe, re_) in fields.items():
                    if pe.get().strip():
                        used = float(pe.get().strip().rstrip("%"))
                        if not 0 <= used <= 100:
                            raise ValueError
                        vals[key] = (used, parse_in(re_.get()))
            except ValueError:
                msg.config(text="Use numbers like 14 and times like 4h 49m.")
                return
            if vals:
                src.save_anchors(vals)
            top.destroy()
            self.refresh()

        bf = tk.Frame(top)
        bf.grid(row=6, column=0, columnspan=3, pady=(4, 10))
        tk.Button(bf, text="Save", width=10, command=save).pack(side="left", padx=4)
        tk.Button(bf, text="Cancel", width=10, command=top.destroy).pack(side="left", padx=4)
        top.bind("<Return>", save)
        top.bind("<Escape>", lambda e: top.destroy())
        fields["five_hour"][0].focus_set()

    def set_opacity(self, v):
        self.cfg["opacity"] = v
        self.root.attributes("-alpha", v)
        self.save_cfg()

    def close(self):
        self.save_cfg()
        self.root.destroy()


if __name__ == "__main__":
    Widget().root.mainloop()
