"""Send tasks (prompts) to the American Science Cloud Model Access Gateway (MAG).

Needs your AmSC Personal Access Token (PAT) in the AMSC_TOKEN environment variable.
Generate one at https://my.amsc.energy.gov/dashboard -> your project -> Personal Access Tokens.

Usage
  python amsc_tasks.py models                      list the models your token can use
  python amsc_tasks.py usage                       spend and remaining budget (USD)
  python amsc_tasks.py ask "Summarise ..."         one task, answer printed and saved
  python amsc_tasks.py ask -f prompt.md            one task read from a file
  python amsc_tasks.py run tasks/                  every .md/.txt file in a folder is one task

Options (ask / run)
  -m MODEL        model id, form <name>[:<effort>][:flex]@<provider>
                  (default: $AMSC_MODEL or claude-sonnet-5-5@google). Your project only has a Google
                  allocation, so keep the @google suffix. Examples: claude-opus-5-5:high@google,
                  gemini-4-neon:low, gemini-flash:flex (cheaper, slower).
  -p PROVIDER     X-AmSC-MAG-Provider header: google, amazon, openai or microsoft
                  (default: $AMSC_PROVIDER, else none; the @suffix in the model id is clearer)
  -s SYSTEM       system prompt text, or a path to a file holding it
  -o OUTDIR       where answers are saved (default: results/ next to this script)
  --ipv4          force IPv4 (the AmSC docs suggest this if requests are refused over IPv6)

Each answer is saved as a Markdown file in OUTDIR, and every call is appended to OUTDIR/log.jsonl.
Docs: https://docs.amsc.energy.gov/mag-get-started
"""

import argparse
import datetime as dt
import json
import os
import re
import socket
import sys
from pathlib import Path

import requests

BASE_URL = os.environ.get("AMSC_BASE_URL", "https://mag.genesis.americansciencecloud.org/v1")
HERE = Path(__file__).resolve().parent


def get_token():
    token = os.environ.get("AMSC_TOKEN")
    if not token and sys.platform == "win32":
        # A variable saved with SetEnvironmentVariable(..., "User") is not visible to
        # programs started before it was set; read it from the registry instead.
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                token, _ = winreg.QueryValueEx(key, "AMSC_TOKEN")
        except OSError:
            token = None
    if not token:
        sys.exit("AMSC_TOKEN is not set. Generate a PAT at https://my.amsc.energy.gov/dashboard "
                 "and save it as the AMSC_TOKEN environment variable.")
    return token.strip()


def force_ipv4():
    import urllib3.util.connection as conn
    conn.allowed_gai_family = lambda: socket.AF_INET


def headers(token, provider=None):
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if provider:
        h["X-AmSC-MAG-Provider"] = provider
    return h


def check(resp):
    if resp.status_code == 401:
        sys.exit("401 Unauthorized: your PAT is invalid or has expired. Generate a new one in myAmSC "
                 "and update AMSC_TOKEN.")
    if resp.status_code == 403:
        sys.exit(f"403 Forbidden: access refused (MAG may restrict by IP address; try --ipv4).\n{resp.text[:500]}")
    if not resp.ok:
        sys.exit(f"HTTP {resp.status_code}: {resp.text[:1000]}")


def list_models(token):
    resp = requests.get(f"{BASE_URL}/models", headers=headers(token), timeout=60)
    check(resp)
    data = resp.json().get("data", [])
    for m in sorted(data, key=lambda m: m.get("id", "")):
        owner = m.get("owned_by")
        print(m.get("id"), f"  ({owner})" if owner else "")
    print(f"\n{len(data)} models")


def show_usage(token):
    """Spend vs budget, read from the gateway's /user/info (LiteLLM; amounts in USD).
    Not a documented AmSC API: the official view is https://mag.genesis.americansciencecloud.org/dashboard/"""
    resp = requests.get(BASE_URL.rsplit("/v1", 1)[0] + "/user/info", headers=headers(token), timeout=60)
    check(resp)
    j = resp.json()

    def line(label, spend, budget, reset=None, extra=""):
        spend, left = spend or 0.0, (budget - (spend or 0.0)) if budget else None
        txt = f"{label:34s} spent ${spend:,.2f}"
        if budget:
            txt += f" of ${budget:,.2f}  ->  ${left:,.2f} left ({100 * spend / budget:.1f}% used)"
        if reset:
            txt += f", resets {reset[:10]}"
        print(txt + extra)

    u = j.get("user_info") or {}
    line("You (personal, 30-day budget)", u.get("spend"), u.get("max_budget"), u.get("budget_reset_at"))
    for t in j.get("teams") or []:
        print(f"\nProject: {t.get('team_alias')}")
        for m in t.get("team_memberships") or []:
            b = m.get("litellm_budget_table") or {}
            line("  Your share of the project", m.get("spend"), b.get("max_budget"), b.get("budget_reset_at"))
        line("  Whole project (30-day budget)", t.get("spend"), t.get("max_budget"), t.get("budget_reset_at"))
        for k in t.get("keys") or []:
            alias = k.get("key_alias") or ""
            prov = alias.split(":")[1] if alias.count(":") >= 2 else k.get("key_name")
            line(f"  {prov} allocation (total)", k.get("spend"), k.get("max_budget"),
                 extra=f", expires {(k.get('expires') or '-')[:10]}")
    print("\nOfficial figures: https://mag.genesis.americansciencecloud.org/dashboard/")


def chat(token, model, provider, prompt, system=None):
    """Stream one chat completion, echoing it to the console. Returns (text, usage)."""
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    body = {"model": model, "messages": messages, "stream": True,
            "stream_options": {"include_usage": True}}
    # Streaming avoids timeouts: the docs warn frontier models can take over 120 s to answer.
    with requests.post(f"{BASE_URL}/chat/completions", headers=headers(token, provider),
                       json=body, stream=True, timeout=(30, 600)) as resp:
        if resp.status_code == 400 and "stream_options" in resp.text:
            body.pop("stream_options")
            return chat_retry(token, provider, body)
        check(resp)
        return read_stream(resp)


def chat_retry(token, provider, body):
    with requests.post(f"{BASE_URL}/chat/completions", headers=headers(token, provider),
                       json=body, stream=True, timeout=(30, 600)) as resp:
        check(resp)
        return read_stream(resp)


def read_stream(resp):
    parts, usage = [], None
    for line in resp.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        chunk = json.loads(payload)
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices", []):
            piece = (choice.get("delta") or {}).get("content")
            if piece:
                parts.append(piece)
                print(piece, end="", flush=True)
    print()
    return "".join(parts), usage


def read_text(value):
    if value and Path(value).is_file():
        return Path(value).read_text(encoding="utf-8")
    return value


def slug(text, n=40):
    s = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return s[:n] or "task"


def do_task(args, token, name, prompt, system):
    started = dt.datetime.now()
    print(f"\n=== {name}  [{args.model}] ===")
    answer, usage = chat(token, args.model, args.provider, prompt, system)
    secs = (dt.datetime.now() - started).total_seconds()

    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = started.strftime("%Y%m%d-%H%M%S")
    path = out / f"{stamp}_{slug(name)}.md"
    path.write_text(
        f"# {name}\n\n- model: {args.model}\n- provider: {args.provider or '-'}\n"
        f"- time: {started.isoformat(timespec='seconds')} ({secs:.0f} s)\n- usage: {json.dumps(usage)}\n\n"
        f"## Prompt\n\n{prompt}\n\n## Answer\n\n{answer}\n",
        encoding="utf-8")
    with open(out / "log.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps({"time": started.isoformat(timespec="seconds"), "task": name,
                              "model": args.model, "provider": args.provider, "seconds": round(secs, 1),
                              "usage": usage, "file": path.name}) + "\n")
    print(f"--> saved {path}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ipv4", action="store_true", help="force IPv4")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models", help="list available models")
    sub.add_parser("usage", help="show spend and remaining budget")

    def task_opts(p):
        p.add_argument("-m", "--model", default=os.environ.get("AMSC_MODEL", "claude-sonnet-5-5@google"))
        p.add_argument("-p", "--provider", default=os.environ.get("AMSC_PROVIDER") or None)
        p.add_argument("-s", "--system", help="system prompt text or file")
        p.add_argument("-o", "--outdir", default=str(HERE / "results"))

    ask = sub.add_parser("ask", help="send one task")
    ask.add_argument("prompt", nargs="?", help="the task text")
    ask.add_argument("-f", "--file", help="read the task from this file")
    task_opts(ask)

    run = sub.add_parser("run", help="send every .md/.txt file in a folder as a task")
    run.add_argument("folder")
    task_opts(run)

    args = ap.parse_args()
    if args.ipv4:
        force_ipv4()
    token = get_token()

    if args.cmd == "models":
        list_models(token)
        return
    if args.cmd == "usage":
        show_usage(token)
        return

    system = read_text(args.system)
    if args.cmd == "ask":
        if args.file:
            prompt, name = Path(args.file).read_text(encoding="utf-8"), Path(args.file).stem
        elif args.prompt:
            prompt, name = args.prompt, args.prompt
        else:
            sys.exit("Give the task text, or -f FILE.")
        do_task(args, token, name, prompt, system)
    else:
        files = sorted(p for p in Path(args.folder).iterdir() if p.suffix.lower() in (".md", ".txt"))
        if not files:
            sys.exit(f"No .md or .txt files in {args.folder}")
        for p in files:
            do_task(args, token, p.stem, p.read_text(encoding="utf-8"), system)


if __name__ == "__main__":
    main()
