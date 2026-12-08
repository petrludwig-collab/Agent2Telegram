"""Interactive 3-step setup wizard for attach mode.

  1. **Provider** — auto-detect which agents are installed (Claude Code / Codex) and pick one.
  2. **Session** — attach to an existing tmux session or create a fresh one (launching the agent
     in it for you).
  3. **Telegram** — paste the bot token; we validate it live and capture your user id from the
     first message you send the bot, then write the config and offer to start.

Everything is validated as we go so you never end up with a config that "looks fine" but doesn't
work. Codex needs no extra setup (its rollout log records turn boundaries); for Claude Code we
also register the Stop hook that marks end-of-turn.
"""
from __future__ import annotations

import getpass
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import adapters
from .config import Config, save, config_path
from .telegram import TelegramClient, TelegramError

#: Agents fully supported in attach mode (live progress, status bubble, typing). The Telegram
#: bridge officially supports these two; other CLIs would need their own transcript reader.
ATTACH_SUPPORTED = {"claude-code", "codex"}


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    ans = input(f"{prompt}{suffix}: ").strip()
    return ans or default


def _ask_secret(prompt: str) -> str:
    """Read a secret with one asterisk per character, including short/invalid values.
    Falls back to plain input when there's no real terminal (e.g. piped)."""
    if not sys.stdin.isatty():
        return _ask(prompt)
    try:
        import termios
        import tty
    except ImportError:
        return getpass.getpass(f"{prompt}: ").strip()   # non-Unix → hidden, no live mask

    sys.stdout.write(f"{prompt}: ")
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    buf: list[str] = []
    try:
        tty.setraw(fd)
        while True:
            ch = sys.stdin.read(1)
            if ch in ("", "\r", "\n", "\x04"):          # Enter / Ctrl-D
                break
            if ch == "\x03":                         # Ctrl-C
                raise KeyboardInterrupt
            if ch in ("\x7f", "\b"):                 # backspace
                if buf:
                    buf.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if ord(ch) < 32:                         # ignore other control chars
                continue
            buf.append(ch)
            sys.stdout.write("*")
            sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\n")
        sys.stdout.flush()
    return "".join(buf).strip()


def _yes(prompt: str, default_yes: bool = False) -> bool:
    d = "Y/n" if default_yes else "y/N"
    ans = _ask(f"{prompt} ({d})").lower()
    if not ans:
        return default_yes
    return ans in ("y", "yes")


# ---------------------------------------------------------------- step 1: provider
def _find_binary(binary):
    found = shutil.which(binary)
    if found:
        return os.path.abspath(found)
    for directory in (Path.home()/'.local/bin', Path.home()/'.npm-global/bin', Path('/opt/homebrew/bin')):
        candidate = directory/binary
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _choose_provider() -> type:
    agents = [a for a in adapters.available() if a.name in ATTACH_SUPPORTED]
    print("\n── Step 1/3 · Which agent do you want to connect? ──\n")
    for i, a in enumerate(agents, 1):
        found = _find_binary(a.binary)
        mark = "✓ installed" if found else "· not found on PATH"
        print(f"  {i}) {a.label:<14} {mark}")
    print()
    while True:
        choice = _ask("Pick a number (required)")
        if choice.isdigit() and 1 <= int(choice) <= len(agents):
            a = agents[int(choice) - 1]
            if not _find_binary(a.binary):
                print('That CLI is unavailable; check PATH or open a new terminal after installing it.')
                continue
            return a
        print("Please enter a valid number.")


# ---------------------------------------------------------------- step 2: session
def _tmux() -> str | None:
    return shutil.which("tmux")


def _list_sessions() -> list[str]:
    if not _tmux():
        return []
    try:
        out = subprocess.run(["tmux", "list-sessions", "-F", "#S"],
                             capture_output=True, text=True, timeout=5)
        return [s for s in out.stdout.splitlines() if s.strip()]
    except (subprocess.SubprocessError, OSError):
        return []


def _create_session(name: str, agent_cls) -> bool:
    """Create a detached tmux session and launch the agent's interactive CLI inside it, with the
    flag that lets the bridge drive it unattended (no per-command approval prompt)."""
    executable = _find_binary(agent_cls.binary)
    if not executable:
        print('Agent CLI is unavailable; no session created.')
        return False
    launch = shlex.join([executable, *agent_cls.tui_launch()[1:]])
    if not _yes(f"Create {agent_cls.label} session '{name}' with {executable}?", default_yes=False):
        return False
    try:
        subprocess.run(["tmux", "new-session", "-d", "-s", name], check=True, timeout=10)
        if launch:
            subprocess.run(["tmux", "send-keys", "-t", name, launch, "Enter"],
                           check=True, timeout=10)
            print(f"  launched: {launch}")
        return True
    except (subprocess.SubprocessError, OSError) as e:
        print(f"  ✗ couldn't create the session: {e}")
        return False


def _choose_session(agent_cls) -> str:
    print("\n── Step 2/3 · Which tmux session should I drive? ──\n")
    if not _tmux():
        print("  ⚠️  tmux isn't installed. Attach mode drives a tmux session — install tmux first.")
        return _ask("tmux session name to use anyway", "main")
    sessions = [s for s in _list_sessions()
                if (found := _detect_agent_in_session(s)) and found.name == agent_cls.name]
    print(f"  Showing only sessions identified as {agent_cls.label}.")
    for i, s in enumerate(sessions, 1):
        print(f"  {i}) {s}")
    print(f"  n) create a NEW session and launch {agent_cls.label} in it")
    print()
    while True:
        choice = _ask("Pick a number, or 'n' for new", "n" if not sessions else "1")
        if choice.lower() == "n":
            name = _ask("Name for the new session", "agent")
            if _create_session(name, agent_cls):
                print(f"  ✓ created '{name}' and started {agent_cls.label} in it.")
                return name
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(sessions):
            return sessions[int(choice) - 1]
        print("Please enter a valid number or 'n'.")


# ---------------------------------------------------------------- step 3: telegram
def _enter_token() -> tuple[str, dict]:
    print("\n── Step 3/3 · Connect Telegram ──\n")
    print("Create a bot with @BotFather and paste its token below (hidden as you type).")
    while True:
        token = _ask_secret("Telegram bot token")
        if not token:
            continue
        try:
            me = TelegramClient(token).get_me()
            print(f"  ✓ token valid — bot is @{me.get('username')}")
            return token, me
        except TelegramError as e:
            print(f"  ✗ {str(e).replace(token, '[REDACTED]')}")


def _capture_owner_id(token: str, bot_username: str) -> int | None:
    client = TelegramClient(token)
    print(f"\nOpen Telegram, message @{bot_username} anything (e.g. 'hi') — I'll detect your id.")
    input("Press Enter once you've sent it… ")
    offset = 0
    for _ in range(8):
        try:
            updates = client.get_updates(offset, timeout=5)
        except TelegramError as e:
            print(f"  (couldn't read updates: {e})")
            break
        for upd in updates:
            offset = upd["update_id"] + 1
            frm = (upd.get("message") or {}).get("from")
            if frm and frm.get("id"):
                who = frm.get("username") or frm.get("first_name") or "you"
                print(f"  ✓ authorized {who} (id {frm['id']})")
                return int(frm["id"])
        time.sleep(1)
    manual = _ask("Couldn't auto-detect. Enter your Telegram user id manually")
    return int(manual) if manual.isdigit() else None


# ---------------------------------------------------------------- Claude Stop hook
def _register_claude_hook(cfg=None, path=None) -> None:
    from .claude_hooks import register
    result = register(cfg, path)
    print(f"  {'⚠️' if result == 'error' else '✓'} Claude Stop hook: {result}.")
    if result == 'registered':
        print('  Resume the same Claude session to load the new hook.')


# ---------------------------------------------------------------- run
def _start_bridge(path, state):
    """One startup path for both wizards; register only a surviving process."""
    from .monitoring import register_bridge
    state.mkdir(parents=True, exist_ok=True)
    log = state/'run.log'
    env = dict(os.environ)
    # Preserve clone installs even when the supervisor starts in another cwd.
    source = str(Path(__file__).resolve().parent.parent)
    env['PYTHONPATH'] = os.pathsep.join(filter(None, (source, env.get('PYTHONPATH'))))
    env['AGENT2TELEGRAM_CONFIG'] = str(path.absolute())
    try:
        with log.open('a') as output:
            child = subprocess.Popen([sys.executable, '-m', 'agent2telegram', 'run', '--config', str(path.absolute())],
                env=env, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        time.sleep(0.5)
        if child.poll() is not None:
            print(f'  Bridge exited during startup; check {log}. Monitoring registration skipped.')
            return False
    except OSError:
        print(f'  Bridge startup failed; check {log}.')
        return False
    print(f'  ✓ bridge process started – logs at {log}')
    register_bridge(path, state, env)
    return True


def run() -> int:
    print("=== Agent2Telegram setup ===")
    existing = config_path()
    if existing.exists() and not _yes(f"A config already exists at {existing}. Overwrite?"):
        print("Aborted — keeping the existing config.")
        return 0

    agent_cls = _choose_provider()
    session = _choose_session(agent_cls)
    token, me = _enter_token()
    owner = _capture_owner_id(token, me.get("username", "your_bot"))

    state = Path.home() / ".local" / "state" / "agent2telegram"
    cfg = Config(
        agent=agent_cls.name,
        token=token,
        allowed_user_ids=[owner] if owner else [],
        mode="attach",
        tmux_session=session,
        transcript_path="auto",
        signal_file=str(state / "answer.txt"),
        origin_prefix="[TG] ",
        progress_marker="[TG]",
        bot_username=me.get("username", ""),
        state_dir=str(state),
    )
    if _yes("\nEnable voice messages via ElevenLabs Scribe?"):
        cfg.elevenlabs_api_key = _ask_secret("ElevenLabs API key (hidden)")
        if not shutil.which("ffmpeg"):
            print("  Note: ffmpeg is not on PATH. Transcription works without it, "
                  "but spoken replies require ffmpeg with libopus support.")

    path = save(cfg)
    print(f"\n✓ Saved config to {path} (permissions 0600).")

    if agent_cls.name == "codex":
        print("  ✓ Codex needs no hook — turn boundaries come from its rollout log.")
    elif agent_cls.name == "claude-code":
        _register_claude_hook(cfg, path)

    if not cfg.allowed_user_ids:
        print("⚠️  No authorized user — add your id to 'allowed_user_ids' before using the bot.")
    # Just start it — no prompt. Asking "start now? (y/N)" only confuses people (esp. anyone
    # used to a Windows installer that simply finishes). The bridge belongs running.
    print("\nAll set! Starting the bridge in the background…")
    if not _start_bridge(path, state):
        return 1
    print(f"  Message @{me.get('username')} on Telegram to test it.")
    print("  (Stop it anytime with:  agent2telegram uninstall)")
    return 0


# ---------------------------------------------------------------- connect (one agent → one bot)
def _slug(name: str) -> str:
    import re
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return s or "bridge"


def _session_cwd(session: str) -> str | None:
    try:
        out = subprocess.run(["tmux", "display-message", "-p", "-t", session, "#{pane_current_path}"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except (subprocess.SubprocessError, OSError):
        return None


def _claude_session_id_for(session: str) -> str:
    """The Claude session UUID running in *session*, resolved from ~/.claude/projects/ by the
    session's working directory — used as the Stop-hook guard so multiple Claude bridges each get
    turn-end signals for their own session only."""
    import glob
    import os
    import re
    cwd = _session_cwd(session)
    base = Path.home() / ".claude" / "projects"
    if not cwd or not base.is_dir():
        return ""
    target = os.path.realpath(cwd)
    uuid_re = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    files = glob.glob(str(base / "**" / "*.jsonl"), recursive=True)
    files.sort(key=lambda f: os.path.getmtime(f), reverse=True)
    for f in files[:300]:
        try:
            with open(f, encoding="utf-8") as fh:
                head = [fh.readline() for _ in range(5)]
        except OSError:
            continue
        for line in head:
            try:
                c = json.loads(line).get("cwd")
            except ValueError:
                continue
            if c and os.path.realpath(c) == target:
                m = uuid_re.search(os.path.basename(f))
                return m.group(0) if m else ""
    return ""


def _detect_agent_in_session(session: str):
    """Which supported agent is actually running inside *session* — so we don't ask again after
    the user already picked the session. Walks the session's pane process subtree and matches the
    adapter binaries. Returns the adapter class, or None if it can't tell."""
    try:
        panes = subprocess.run(["tmux", "list-panes", "-t", session, "-F", "#{pane_pid}"],
                               capture_output=True, text=True, timeout=5).stdout.split()
        pane_pids = [int(p) for p in panes if p.isdigit()]
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    if not pane_pids:
        return None
    try:
        ps = subprocess.run(["ps", "-eo", "pid=,ppid=,command="], capture_output=True,
                            text=True, check=True, timeout=5).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    children: dict[int, list[int]] = {}
    cmd: dict[int, str] = {}
    for line in ps.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid = int(parts[0]), int(parts[1])
        children.setdefault(ppid, []).append(pid)
        cmd[pid] = parts[2]
    seen: set[int] = set()
    stack = list(pane_pids)
    cmds: list[str] = []
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if p in cmd:
            cmds.append(cmd[p])
        stack.extend(children.get(p, []))
    # Match executables, never prompt text, cwd or arbitrary later arguments.
    binaries = set()
    for command in cmds:
        try:
            argv = shlex.split(command)
        except ValueError:
            continue
        if not argv:
            continue
        binary = Path(argv[0]).name
        if binary in ('node', 'nodejs') and len(argv) > 1:
            path = Path(argv[1])
            binary = path.stem
            if path.name == 'cli.js' and 'claude-code' in path.parts:
                binary = 'claude'
        binaries.add(binary)
    matches = []
    for cls in adapters.available():
        if cls.name not in ATTACH_SUPPORTED or not cls.binary:
            continue
        if cls.binary in binaries:
            matches.append(cls)
    return matches[0] if len(matches) == 1 else None


def connect(name: str | None = None) -> int:
    """`agent2telegram connect` — wire ONE existing agent (a tmux session) to its OWN Telegram bot,
    as a separate bridge with its own config file. Lets you run several bots from one install
    (for example one per agent session) without touching the others."""
    print("=== Connect an agent to Telegram ===")
    if not _tmux():
        print("⚠️  tmux not found — attach mode drives a tmux session. Install tmux first.")
        return 1
    sessions = _list_sessions()
    if not sessions:
        print("No tmux sessions found — start your agent in a tmux session first, then re-run.")
        return 1
    print("\nWhich agent (tmux session) do you want to connect?\n")
    for i, s in enumerate(sessions, 1):
        print(f"  {i}) {s}")
    print()
    while True:
        ch = _ask("Pick a number", "1")
        if ch.isdigit() and 1 <= int(ch) <= len(sessions):
            session = sessions[int(ch) - 1]
            break
        print("Please enter a valid number.")

    # We know the session — detect which agent runs in it instead of asking again.
    agent_cls = _detect_agent_in_session(session)
    if agent_cls:
        print(f"\n  ✓ detected {agent_cls.label} running in '{session}'.")
    else:
        print(f"\n  (couldn't tell which agent is in '{session}')")
        agent_cls = _choose_provider()
    token, me = _enter_token()
    owner = _capture_owner_id(token, me.get("username", "your_bot"))

    slug = _slug(name or session)
    cfg_path = config_path().parent / f"{slug}.json"
    if cfg_path.exists() and not _yes(f"A bridge config {cfg_path} already exists. Overwrite?"):
        print("Aborted — keeping the existing bridge.")
        return 0
    state = Path.home() / ".local" / "state" / "agent2telegram" / slug
    cfg = Config(
        agent=agent_cls.name,
        token=token,
        allowed_user_ids=[owner] if owner else [],
        mode="attach",
        tmux_session=session,
        transcript_path="auto",
        signal_file=str(state / "answer.txt"),
        origin_prefix="[TG] ",
        progress_marker="[TG]",
        claude_session_id=(_claude_session_id_for(session) if agent_cls.name == "claude-code" else ""),
        bot_username=me.get("username", ""),
        state_dir=str(state),
    )
    path = save(cfg, cfg_path)
    print(f"\n✓ Saved bridge config to {path} (permissions 0600).")

    if agent_cls.name == "codex":
        print("  ✓ Codex needs no hook — turn boundaries come from its rollout log.")
    elif agent_cls.name == "claude-code":
        _register_claude_hook(cfg, path)
        if not cfg.claude_session_id:
            print("  ⚠️  Couldn't pin this session's id yet (talk to the agent once, then it'll "
                  "route turn-end signals precisely). It still works meanwhile.")

    if not cfg.allowed_user_ids:
        print("⚠️  No authorized user — add your id to 'allowed_user_ids' before using the bot.")
    print(f"\nAll set! Starting the bridge for '{session}' in the background…")
    if not _start_bridge(path, state):
        return 1
    print(f"  Message @{me.get('username')} on Telegram to test it.")
    print("  Keep it alive across reboots with your process supervisor "
          "(systemd, launchd — see `agent2telegram service`).")
    return 0


def set_elevenlabs(config: str | None = None) -> int:
    """`agent2telegram set-elevenlabs` — add/replace the ElevenLabs API key on an EXISTING bridge
    config (enables voice-message transcription), then restart the running bridge(s) so it applies.
    The key is entered with the same fully masked prompt as the bot token."""
    import os
    if config:
        os.environ["AGENT2TELEGRAM_CONFIG"] = config
    from .config import load, mark_secret_from_file, save, ConfigError
    try:
        cfg = load()
    except ConfigError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 2
    print("Paste your ElevenLabs API key (hidden as you type).")
    key = _ask_secret("ElevenLabs API key")
    if not key:
        print("Nothing entered — aborted.")
        return 1
    # The same shape check the /setkey chat command already does. It was missing here, and the
    # web UI hands you a "Copy Key ID" button but no way to re-read the key itself — so pasting
    # the ID is the easy mistake, and without this it only surfaces later as a bare HTTP 400.
    from . import stt
    if not stt.looks_like_api_key(key):
        print("  ✗ That looks like a key ID, not a key. ElevenLabs keys start with 'sk_' and are")
        print("    shown only once, when you create or rotate them — the list view can only copy")
        print("    the ID. Create a new key at elevenlabs.io → Developers → API keys.")
        return 1
    # Scribe guesses the language when we don't say. On a short clip it guesses badly: a
    # three-second Czech note came back as the English word "Down".
    lang = input("Language code for transcription (blank = auto-detect, e.g. cs, de, en): ").strip()
    cfg.elevenlabs_language = lang
    cfg.elevenlabs_api_key = key
    mark_secret_from_file(cfg, "elevenlabs_api_key")
    path = save(cfg)
    print(f"  ✓ Saved to {path} (permissions 0600).")
    # One ElevenLabs account = one key for ALL bots. Apply it to every bridge config in the dir
    # so voice works across every configured agent after setting it
    # once — not just the active bridge.
    from .config import config_path, load as load_cfg
    others = 0
    for p in sorted(config_path().parent.glob("*.json")):
        if p.resolve() == path.resolve():
            continue
        try:
            other = load_cfg(p)
        except Exception:
            continue
        if other.elevenlabs_api_key != key:
            other.elevenlabs_api_key = key
            mark_secret_from_file(other, "elevenlabs_api_key")
            save(other, p)
            others += 1
    if others:
        print(f"  ✓ Applied the key to {others} other bridge config(s) too.")
    # Restart ALL running bridges so the new key takes effect immediately (no manual restart).
    try:
        from . import updater
        bridges = updater._running_bridges()
        if bridges:
            src = updater._src()
            n = updater._restart(updater._plan_restarts(bridges, src), src)
            print(f"  ✓ Restarted {n} bridge(s) — voice messages now transcribe via ElevenLabs.")
            if n < len(bridges):
                print(f"\n  ⚠ {len(bridges) - n} bridge(s) NOT restarted - they keep the OLD key until restarted.")
        else:
            print("  (no running bridge found — start it and the key will be picked up).")
    except Exception as e:
        # Loud: a quiet note here left bridges on the old key and voice notes failed with 401.
        print(f"\n  ⚠ BRIDGES NOT RESTARTED ({e}).")
        print("    They still use the OLD key until restarted - restart them now to apply it.")
    _also_configure_hermes(key, cfg.elevenlabs_language)
    return 0


def _hermes_set(exe: str, key: str, value: str) -> bool:
    """`hermes config set <key> <value>`, tolerating both CLI generations.

    Older builds reject `--force` outright ("unrecognized arguments"), newer ones want it to
    overwrite an existing value. Trying the documented form first and falling back keeps this
    working on whatever the user installed."""
    import subprocess
    for argv in ([exe, "config", "set", key, value],
                 [exe, "config", "set", "--force", key, value]):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        except Exception:
            return False
        if r.returncode == 0 and "unrecognized arguments" not in (r.stderr or ""):
            return True
    return False


def _also_configure_hermes(key: str, language: str = "") -> None:
    """Hand the same key AND the same language to Hermes if it is installed here.

    Hermes runs its own Telegram gateway with its own transcription, so a key set here does
    nothing for it — someone who set the key once and then found Hermes still deaf would have
    no way to guess why. One ElevenLabs account, one key: set it in both places.

    The language matters just as much and used to be left out: Hermes then transcribed Czech
    speech into ENGLISH text (2026-09-03), which looks like a broken transcriber rather than a
    missing setting. Its key is `stt.elevenlabs.language_code`.

    Best-effort by design: Hermes not being installed is the normal case, and nothing here may
    fail the command that already succeeded.
    """
    import shutil
    exe = shutil.which("hermes")
    if not exe:
        return
    if not _hermes_set(exe, "ELEVENLABS_API_KEY", key):
        print("  (Hermes found, but setting its key failed — set it with: "
              "hermes config set ELEVENLABS_API_KEY sk_…)")
        return
    print("  ✓ Hermes found on this machine — gave it the same key.")
    # Hermes' STT provider defaults to "local" (faster-whisper). Handing it an ElevenLabs key
    # without switching the provider is a guaranteed no-op: on 2026-09-03 it kept transcribing
    # Czech speech into English through the local model while the key sat unused. Selecting the
    # provider is what makes "gave it the same key" actually mean something.
    if _hermes_set(exe, "stt.provider", "elevenlabs"):
        print("  ✓ Switched Hermes' transcription to ElevenLabs (it defaults to a local model).")
    else:
        print("  (switch it yourself:  hermes config set stt.provider elevenlabs)")
    # Hermes' LOCAL transcriber is hard-defaulted to English (DEFAULT_LOCAL_STT_LANGUAGE = "en"),
    # NOT to auto-detect. So it needs setting either way: to the chosen language, or explicitly to
    # "" when the user picked auto-detect — otherwise "auto-detect" silently means English, which
    # is the opposite of what they asked for. Belt and braces for a build that ignores the
    # provider switch, or a user who later moves back to the local model.
    _hermes_set(exe, "stt.local.language", language)
    if language:
        if _hermes_set(exe, "stt.elevenlabs.language_code", language):
            print(f"  ✓ Told Hermes to transcribe in '{language}' too.")
        else:
            print(f"  (set Hermes' language yourself:  hermes config set "
                  f"stt.elevenlabs.language_code {language})")
    r = subprocess.run([exe, "gateway", "restart"], capture_output=True, text=True, timeout=300)
    if r.returncode == 0:
        print("  ✓ Restarted the Hermes gateway so it picks the key up.")
    else:
        print("  (restart Hermes yourself to apply it:  hermes gateway restart)")


if __name__ == "__main__":   # pragma: no cover
    sys.exit(run())
