"""Data sources for the floating usage widget: AmSC budget, Codex limits, Claude Code activity.

All three are read without sending any Claude or Codex credentials anywhere:
- AmSC: the gateway's /user/info with your AMSC_TOKEN (undocumented LiteLLM endpoint).
- Codex: the latest `rate_limits` record that the Codex CLI writes into its session logs
  (~/.codex/sessions/YYYY/MM/DD/*.jsonl). It is as fresh as your last Codex request.
- Claude: Claude Code session logs (~/.claude/projects/**/*.jsonl). They hold per-reply token usage and,
  when a limit is hit, the limit type and reset time. They do NOT hold a "% of plan used" figure, and
  claude.ai chats are not in them. The 5-hour and weekly % are therefore ESTIMATED: the last exact reading
  (claude_limits.json, typed in from the usage page or saved by Claude) plus the weighted tokens used since,
  converted with a tokens-per-% rate calibrated from that reading.
"""
import datetime as dt
import json
import os
import time
from pathlib import Path

import requests

import amsc_tasks

HERE = Path(__file__).resolve().parent
UTC = dt.timezone.utc


# ---------------- AmSC ----------------
def amsc():
    try:
        token = amsc_tasks.get_token()
    except SystemExit:
        return {"error": "AMSC_TOKEN not set"}
    try:
        r = requests.get(amsc_tasks.BASE_URL.rsplit("/v1", 1)[0] + "/user/info",
                         headers=amsc_tasks.headers(token), timeout=30)
    except requests.RequestException as e:
        return {"error": f"offline: {type(e).__name__}"}
    if r.status_code == 401:
        return {"error": "token expired: make a new PAT"}
    if not r.ok:
        return {"error": f"HTTP {r.status_code}"}
    j = r.json()
    u = j.get("user_info") or {}
    rows = [("You · 30 days", u.get("spend") or 0.0, u.get("max_budget"), u.get("budget_reset_at"))]
    for t in j.get("teams") or []:
        for m in t.get("team_memberships") or []:
            b = m.get("litellm_budget_table") or {}
            rows.append(("Project share · 30 days", m.get("spend") or 0.0, b.get("max_budget"), b.get("budget_reset_at")))
        for k in t.get("keys") or []:
            alias = k.get("key_alias") or ""
            prov = alias.split(":")[1].capitalize() if alias.count(":") >= 2 else "Allocation"
            rows.append((f"{prov} allocation · total", k.get("spend") or 0.0, k.get("max_budget"),
                         "expires " + (k.get("expires") or "")[:10]))
    return {"rows": [r for r in rows if r[2]]}


# ---------------- Codex ----------------
CODEX_DIR = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def _last_rate_limits(path, chunk=4 << 20):
    size = path.stat().st_size
    with open(path, "rb") as f:
        f.seek(max(0, size - chunk))
        lines = f.read().split(b"\n")
    for line in reversed(lines):
        if b'"rate_limits"' in line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            rl = (d.get("payload") or {}).get("rate_limits")
            if rl:
                return d.get("timestamp"), rl
    return None, None


def codex():
    if not CODEX_DIR.exists():
        return {"error": "no Codex logs"}
    files = sorted(CODEX_DIR.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]
    for f in files:
        ts, rl = _last_rate_limits(f)
        if not rl:
            continue
        now = time.time()
        wins = []
        for key in ("primary", "secondary"):
            w = rl.get(key)
            if not w:
                continue
            mins = w.get("window_minutes") or 0
            name = {300: "5-hour", 10080: "weekly"}.get(mins, f"{mins / 60:.0f}-hour")
            used, reset = float(w.get("used_percent") or 0), w.get("resets_at")
            expired = bool(reset and reset < now)
            wins.append({"name": name, "used": 0.0 if expired else used, "resets_at": reset, "expired": expired})
        return {"windows": wins, "plan": rl.get("plan_type"), "as_of": ts,
                "blocked": rl.get("rate_limit_reached_type")}
    return {"error": "no limit data in Codex logs yet"}


# ---------------- Claude plan limits: exact readings ("anchors") ----------------
LIMITS_FILE = HERE / "claude_limits.json"
WINDOWS = (("five_hour", "5-hour", 5 * 3600), ("seven_day", "Weekly", 7 * 86400))
# weighted tokens per 1 % of the limit, measured on this Pro plan on 2026-12-09 (two readings each agreed
# within 1.5 %); used only until an anchor gives its own rate
DEFAULT_RATE = {"five_hour": 102_000, "seven_day": 724_000}


def read_anchors():
    try:
        return json.loads(LIMITS_FILE.read_text(encoding="utf-8")).get("windows") or {}
    except (OSError, ValueError):
        return {}


def save_anchors(values, when=None):
    """values: {"five_hour": (used_pct, resets_at or None), ...}. Keeps the old reset time when None."""
    when = when or time.time()
    try:
        d = json.loads(LIMITS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    wins = d.setdefault("windows", {})
    for key, (used, resets_at) in values.items():
        old = wins.get(key) or {}
        if resets_at is None:
            resets_at = old.get("resets_at")
            length = dict((k, n) for k, _, n in WINDOWS)[key]
            if key == "seven_day" and resets_at:
                while resets_at < when:                 # the weekly reset keeps its weekly cadence
                    resets_at += length
            elif not resets_at or resets_at < when:     # 5-hour window unknown: assume it started now
                resets_at = when + length
        wins[key] = {"used": float(used), "resets_at": resets_at, "seen": when}
    tmp = LIMITS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    tmp.replace(LIMITS_FILE)


# ---------------- Claude Code ----------------
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
CACHE = HERE / "claude_usage_cache_v2.json"     # v2: replies carry a weighted cost
WEEK = 7 * 86400


def weighted(u, model):
    """Tokens weighted roughly like API prices: output 5x, cache writes 1.25x, cache reads 0.1x;
    Haiku/Sonnet replies count less than Opus. This tracked the real 5-hour/weekly meters closely."""
    m = (model or "").lower()
    scale = 0.2 if "haiku" in m else 0.6 if "sonnet" in m else 1.0
    return scale * ((u.get("input_tokens") or 0) + 5 * (u.get("output_tokens") or 0)
                    + 1.25 * (u.get("cache_creation_input_tokens") or 0)
                    + 0.1 * (u.get("cache_read_input_tokens") or 0))


def _ts(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


class ClaudeScanner:
    """Reads Claude Code logs incrementally; offsets and the last 7 days of replies are cached on disk."""

    def __init__(self):
        self.files, self.replies, self.limits = {}, {}, []
        try:
            c = json.loads(CACHE.read_text())
            self.files, self.replies, self.limits = c["files"], c["replies"], c["limits"]
        except (OSError, ValueError, KeyError):
            pass

    def _save(self):
        cutoff = time.time() - WEEK
        self.replies = {k: v for k, v in self.replies.items() if v[0] >= cutoff}
        self.limits = self.limits[-50:]
        try:
            CACHE.write_text(json.dumps({"files": self.files, "replies": self.replies, "limits": self.limits}))
        except OSError:
            pass

    def _line(self, line):
        # cheap filter before parsing: replies have the role near the start; limit records carry quotaLimits
        if b'"role":"assistant"' not in line[:600] and b'"quotaLimits"' not in line:
            return
        try:
            d = json.loads(line)
        except ValueError:
            return
        if d.get("type") != "assistant":
            return
        t = _ts(d.get("timestamp"))
        if t is None:
            return
        q = d.get("quotaLimits") or (d.get("apiErrorParams") or {}).get("rate_limit_info")
        if q and q.get("resetsAt"):
            self.limits.append([t, q.get("rateLimitType"), q.get("resetsAt"), q.get("status")])
        msg = d.get("message") or {}
        u = msg.get("usage")
        if not u or t < time.time() - WEEK:
            return
        key = f"{msg.get('id')}:{d.get('requestId')}"
        tot = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                          "cache_read_input_tokens", "output_tokens"))
        out = u.get("output_tokens") or 0
        old = self.replies.get(key)
        if not old or out > old[2]:                         # same reply logged once per content block
            self.replies[key] = [t, tot, out, round(weighted(u, msg.get("model")))]

    def scan(self):
        if not CLAUDE_DIR.exists():
            return {"error": "no Claude Code logs"}
        cutoff = time.time() - WEEK
        for p in CLAUDE_DIR.rglob("*.jsonl"):
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff:
                continue
            key = str(p)
            off = self.files.get(key, 0)
            if st.st_size < off:
                off = 0                                     # file was rewritten
            if st.st_size == off:
                continue
            with open(p, "rb") as f:
                f.seek(off)
                while True:
                    line = f.readline()
                    if not line or not line.endswith(b"\n"):
                        break                               # partial last line: read it next time
                    off += len(line)
                    self._line(line)
            self.files[key] = off
        self._save()
        return self.summary()

    def summary(self):
        now = time.time()

        def window(sec):
            rs = [v for v in self.replies.values() if v[0] >= now - sec]
            return {"replies": len(rs), "tokens": sum(v[1] for v in rs), "output": sum(v[2] for v in rs)}

        active = [l for l in self.limits if l[2] and l[2] > now and l[3] == "rejected"]
        last = max(self.limits, key=lambda l: l[0]) if self.limits else None
        return {"h5": window(5 * 3600), "d7": window(WEEK),
                "limited": max(active, key=lambda l: l[2]) if active else None,
                "last_limit": last, "plan": self.estimate(now)}

    def _cost(self, t0, t1):
        return sum(v[3] for v in self.replies.values() if t0 < v[0] <= t1)

    def estimate(self, now=None):
        """5-hour and weekly % used: last exact reading + weighted tokens since, or None without a reading."""
        now = now or time.time()
        anchors = read_anchors()
        wins = []
        for key, name, length in WINDOWS:
            a = anchors.get(key)
            if not a:
                continue
            used, reset, seen = a["used"], a.get("resets_at"), a["seen"]
            rate = DEFAULT_RATE[key]
            if reset and used >= 5:                         # calibrate from the reading itself if logs cover it
                c = self._cost(reset - length, seen)
                if c > 0 and 0.5 < c / used / rate < 2:
                    rate = c / used
            if reset and now < reset:
                pct = used + self._cost(seen, now) / rate
            else:
                # the window has reset since the reading: roll it forward
                end = reset if reset else seen              # end of the last known window
                pct = 0.0
                for _ in range(10000):                      # always moves forward; the cap is only a safety net
                    if key == "five_hour":                  # a new 5-hour window opens with the next reply
                        nxt = min((v[0] for v in self.replies.values() if v[0] >= end), default=None)
                        if nxt is None:
                            reset = None
                            break
                        start, reset = nxt - 1, nxt + length
                    else:                                   # the weekly window keeps a fixed weekly cadence
                        start, reset = end, end + length
                    if now < reset:
                        pct = self._cost(start, now) / rate
                        break
                    end = reset
            wins.append({"key": key, "name": name, "used": min(pct, 100.0), "resets_at": reset,
                         "exact": now - seen < 60 and pct == used, "seen": seen, "rate": rate})
        return {"windows": wins} if wins else None
