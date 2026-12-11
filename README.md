# AI usage widget: AmSC, Codex and Claude

A small floating, always-on-top window for Windows that shows how much of your AI usage is left.
It was made for the American Science Cloud (AmSC) Model Access Gateway, and it also tracks Codex
and Claude Code:

- **AmSC**: what is left of your American Science Cloud (MAG gateway) budget: your personal budget,
  your project share and any provider allocation, read live from the gateway.
- **Codex**: % of each Codex limit window used (5-hour and weekly), read from the Codex CLI's own
  session logs. It is as fresh as your last Codex request.
- **Claude**: whether a Claude limit is active, and the tokens Claude Code used in the last 5 hours
  and 7 days, read from Claude Code's session logs. The 5-hour and weekly % are an **estimate**:
  you type in an exact reading from claude.ai > Settings > Usage, and the widget adds the tokens
  used since then.

No Claude or Codex credentials are read or sent anywhere. Only the AmSC section makes a network
request, to the AmSC gateway, with your own AmSC token.

## Requirements

- Windows
- Python 3.9+ with tkinter (included with the python.org installer and Anaconda)
- `requests`: `pip install requests`

## Setup

1. Optional, for the AmSC section: create a Personal Access Token at
   <https://my.amsc.energy.gov/dashboard> (your project > Personal Access Tokens) and save it as a
   user environment variable:

   ```powershell
   [Environment]::SetEnvironmentVariable("AMSC_TOKEN", "<your token>", "User")
   ```

   Without it, the AmSC section shows "AMSC_TOKEN not set" and the other sections still work.
   You can hide a section from the right-click menu.

2. Start the widget:

   ```powershell
   pythonw usage_widget.pyw
   ```

   To start it with a double-click, make a shortcut whose target is
   `<path to pythonw.exe> "<path to>\usage_widget.pyw"`.

## Use

- Drag to move it. The position is remembered.
- Double-click to switch between one line and full details.
- Right-click for the menu: refresh, sections, opacity, links, and
  **Set Claude % from usage page…**, which starts the Claude 5-hour and weekly estimate.
- Title-bar buttons: one line / details, refresh, keep on top, close. Esc also closes it.

It refreshes every 2 minutes.

## Files

| File | What it is |
|---|---|
| `usage_widget.pyw` | The window |
| `usage_sources.py` | Reads the AmSC gateway, Codex logs and Claude Code logs |
| `amsc_tasks.py` | AmSC gateway helpers. Also a command-line tool: `python amsc_tasks.py usage`, `models`, `ask`, `run` |

The widget writes these next to itself. They are personal and listed in `.gitignore`:
`widget_config.json` (window position), `claude_limits.json` (your exact Claude readings) and
`claude_usage_cache_v2.json` (scan offsets and the last 7 days of reply sizes).

## Notes

- The Claude estimate converts tokens to % with `DEFAULT_RATE` in `usage_sources.py`. It was
  measured on a Pro plan. A reading of 5 % or more fine-tunes it, but only within half to double
  that rate. On a Max plan the real rate is several times higher, so edit `DEFAULT_RATE` to match
  (multiply both values by about 5 for Max 5x and 20 for Max 20x).
- Claude usage from claude.ai chats isn't in Claude Code's logs, so the estimate counts only
  Claude Code. Enter a new reading after heavy chat use.
- The AmSC figures come from the gateway's `/user/info` endpoint. AmSC doesn't document it, so it
  may change. The official view is the
  [MAG dashboard](https://mag.genesis.americansciencecloud.org/dashboard/).

## Credits

The window design (borderless top-most card, drag vs click, pin toggle, bars coloured by what is
left) is adapted from [claude-usage-tray](https://github.com/ksmaster03/claude-usage-tray) by
ksmaster03, under the MIT License. Its copyright and license notice is kept at the top of
`usage_widget.pyw`.
