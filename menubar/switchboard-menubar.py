#!/usr/bin/python3
"""
switchboard-menubar — Linux (AppIndicator / GTK3) & CLI menu bar monitor for running
Antigravity CLI (agy), Claude Code, and Codex sessions, locally and over SSH.
"""

import concurrent.futures
import dataclasses
import datetime
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

CONFIG_DIR = Path.home() / ".config" / "switchboard"
CONFIG_PATH = CONFIG_DIR / "menubar.json"
LEGACY_CONFIG_PATH = Path.home() / ".config" / "cc-menubar" / "config.json"
CACHE_DIR = Path.home() / ".cache" / "switchboard" / "menubar"
USAGE_PATH = CACHE_DIR / "usage.json"
ICON_DIR = CACHE_DIR / "icons"

SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=5",
    "-o", "ControlMaster=auto",
    "-o", "ControlPath=/tmp/switchboard-menubar-%C",
    "-o", "ControlPersist=600",
]

# Runs on local or remote host via `/bin/sh -s`.
# Collects both Claude Code (~/.claude/sessions/*.json) and Antigravity CLI (~/.gemini/antigravity-cli).
COLLECT_SCRIPT = r"""
PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/bin"
hname=$(hostname 2>/dev/null || uname -n 2>/dev/null)

# 1. Claude Code sessions (~/.claude/sessions/*.json)
for f in "$HOME"/.claude/sessions/*.json; do
  [ -e "$f" ] || continue
  pid=$(sed -n 's/.*"pid":\([0-9]*\).*/\1/p' "$f")
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || continue
  pane=$(sed -n 's/.*"tmux":"[^"]*\.\(%[0-9]*\)".*/\1/p' "$f")
  title=""
  if [ -n "$pane" ] && command -v tmux >/dev/null 2>&1; then
    title=$(tmux display-message -p -t "$pane" '#{pane_title}' 2>/dev/null)
    [ "$title" = "$hname" ] && title=""
  fi
  printf '%s\t%s\n' "$(tr -d '\n\t' < "$f")" "$title"
done

# 2. Antigravity CLI (agy) sessions (~/.gemini/antigravity-cli)
if [ -d "$HOME/.gemini/antigravity-cli/presence" ] && command -v python3 >/dev/null 2>&1; then
  python3 - <<'PYEOF' 2>/dev/null
import datetime, glob, json, os, re, sqlite3, subprocess

home = os.path.expanduser("~")
real_home = os.path.realpath(home)
agy_dir = os.path.join(home, ".gemini", "antigravity-cli")
real_agy_dir = os.path.realpath(agy_dir)
presence_dir = os.path.join(agy_dir, "presence")
presence_prefixes = tuple({os.path.join(agy_dir, "presence") + "/", os.path.join(real_agy_dir, "presence") + "/"})

# Map conversation_id -> (pid, comm) holding ~/.gemini/antigravity-cli/presence/<cid>.lock
locks = {}
if os.path.isdir("/proc"):
    for fd in glob.glob("/proc/[0-9]*/fd/*"):
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        if target.startswith(presence_prefixes) and target.endswith(".lock"):
            try:
                pid = int(fd.split("/")[2])
            except ValueError:
                continue
            cid = os.path.basename(target)[:-5]
            comm = ""
            try:
                with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="ignore") as cf:
                    comm = cf.read().strip()
            except OSError:
                pass
            # Prefer the main 'agy' process over child processes that inherited the fd
            prev = locks.get(cid)
            if prev is None or (comm == "agy" and prev[1] != "agy") or (comm == prev[1] and pid < prev[0]):
                locks[cid] = (pid, comm)
else:
    # Fallback for macOS / non-procfs hosts using lsof
    try:
        lock_files = glob.glob(os.path.join(presence_dir, "*.lock"))
        if lock_files:
            res = subprocess.run(["lsof", "-F", "pcn", "--"] + lock_files, capture_output=True, text=True)
            cur_pid, cur_comm = None, ""
            for line in res.stdout.splitlines():
                if line.startswith("p"):
                    cur_pid = int(line[1:])
                elif line.startswith("c"):
                    cur_comm = line[1:]
                elif line.startswith("n") and line.endswith(".lock") and cur_pid:
                    cid = os.path.basename(line[1:])[:-5]
                    prev = locks.get(cid)
                    if prev is None or (cur_comm == "agy" and prev[1] != "agy"):
                        locks[cid] = (cur_pid, cur_comm)
    except Exception:
        pass

if not locks:
    raise SystemExit(0)

db_rows = {}
db_path = os.path.join(agy_dir, "conversation_summaries.db")
if os.path.isfile(db_path):
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        q = "SELECT conversation_id, title, status, not_fully_idle, last_modified_time, last_user_input_time, workspace_uris FROM conversation_summaries"
        for row in conn.execute(q):
            db_rows[row[0]] = row[1:]
        conn.close()
    except Exception:
        pass

def parse_iso_ms(s):
    if not s or s.startswith("0001-01-01"):
        return None
    try:
        s = s.strip().replace(" ", "T")
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        # Truncate nanoseconds to microseconds for Python < 3.11 compatibility
        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?([+-]\d{2}:\d{2})?$", s)
        if m:
            base, frac, tz = m.group(1), (m.group(2) or "")[:6].ljust(6, "0"), m.group(3) or "+00:00"
            dt = datetime.datetime.fromisoformat(f"{base}.{frac}{tz}")
            return int(dt.timestamp() * 1000)
    except Exception:
        pass
    return None

for cid, (pid, _) in locks.items():
    cwd = ""
    pane = None
    if os.path.isdir("/proc"):
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            pass
        try:
            with open(f"/proc/{pid}/environ", "rb") as ef:
                for item in ef.read().split(b"\0"):
                    if item.startswith(b"TMUX_PANE="):
                        pane = item.split(b"=", 1)[1].decode("utf-8", "ignore")
                        break
        except OSError:
            pass
    else:
        try:
            out = subprocess.check_output(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], stderr=subprocess.DEVNULL, text=True)
            for ln in out.splitlines():
                if ln.startswith("n"):
                    cwd = ln[1:]
                    break
        except Exception:
            pass
        try:
            out = subprocess.check_output(["ps", "eww", "-p", str(pid), "-o", "command="], stderr=subprocess.DEVNULL, text=True)
            m = re.search(r"(?:^|\s)TMUX_PANE=(%[0-9]+)", out)
            if m:
                pane = m.group(1)
        except Exception:
            pass

    title, db_status, not_idle, mod_time, input_time, ws_uris = db_rows.get(
        cid, ("", "CASCADE_RUN_STATUS_IDLE", 0, "", "", "[]")
    )
    if not cwd:
        try:
            uris = json.loads(ws_uris)
            if uris and uris[0].startswith("file://"):
                cwd = uris[0][7:]
        except Exception:
            pass

    status = "idle"
    if db_status in ("CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_BUSY", "CASCADE_RUN_STATUS_CANCELING") or not_idle:
        status = "busy"

    status_ts = parse_iso_ms(input_time if status == "busy" else mod_time) or parse_iso_ms(mod_time)

    # Check transcript tail for WAITING status or fresher step timestamps
    tpath = os.path.join(agy_dir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
    if os.path.isfile(tpath):
        try:
            with open(tpath, "rb") as tf:
                tf.seek(0, os.SEEK_END)
                size = tf.tell()
                tf.seek(max(0, size - 32768))
                lines = [ln for ln in tf.read().splitlines() if ln.strip()]
            if lines:
                last_step = json.loads(lines[-1])
                st = last_step.get("status", "")
                if st in ("WAITING", "CORTEX_STEP_STATUS_WAITING"):
                    status = "waiting"
                    status_ts = parse_iso_ms(last_step.get("created_at")) or status_ts
                elif status == "busy":
                    for raw in reversed(lines):
                        step = json.loads(raw)
                        if step.get("type") == "USER_INPUT":
                            status_ts = parse_iso_ms(step.get("created_at")) or status_ts
                            break
                elif status == "idle" and not status_ts:
                    status_ts = parse_iso_ms(last_step.get("created_at"))
        except Exception:
            pass

    if not status_ts:
        try:
            status_ts = int(os.path.getmtime(os.path.join(presence_dir, f"{cid}.lock")) * 1000)
        except OSError:
            status_ts = int(datetime.datetime.now().timestamp() * 1000)

    is_home = cwd in (home, real_home)
    name = os.path.basename(cwd.rstrip("/")) if cwd and not is_home else ("~" if is_home else cid[:8])
    obj = {
        "pid": pid,
        "sessionId": cid,
        "name": name,
        "status": status,
        "tmux": pane,
        "cwd": cwd,
        "statusUpdatedAt": status_ts,
        "entrypoint": "agy",
    }
    clean_title = (title or "").replace("\n", " ").replace("\t", " ").strip()
    print(f"{json.dumps(obj, separators=(',', ':'))}\t{clean_title}")
PYEOF
fi

# 3. Usage limits saved by statusline.sh (switchboard-menubar), with the file's mtime.
u="$HOME/.cache/switchboard/menubar/usage.json"
[ -f "$u" ] || u="$HOME/.cache/cc-menubar/usage.json"
if [ -f "$u" ]; then printf 'USAGE\t%s\t%s\n' "$(date -r "$u" +%s)" "$(tr -d '\n\t' < "$u")"; fi
au="$HOME/.cache/switchboard/menubar/agy-usage.json"
[ -f "$au" ] || au="$HOME/.cache/cc-menubar/agy-usage.json"
if [ -f "$au" ]; then printf 'AGY_USAGE\t%s\t%s\n' "$(date -r "$au" +%s)" "$(tr -d '\n\t' < "$au")"; fi

# 4. Is the switchboard-menubar status line hook set up here?
s="$HOME/.claude/settings.json"
gs="$HOME/.gemini/antigravity-cli/settings.json"
if grep -qE '(switchboard|cc)-menubar-statusline' "$s" "$gs" 2>/dev/null; then h=installed
elif grep -q '"statusLine"' "$s" "$gs" 2>/dev/null; then h=other
elif [ -d "$HOME/.claude" ] || [ -d "$HOME/.gemini/antigravity-cli" ]; then h=none
else h=no_claude; fi
printf 'HOOK\t%s\n' "$h"
"""


# Send the same probe locally and over SSH; remote hosts need only Python 3.
CODEX_PROBE_PATH = Path(__file__).resolve().with_name("codex-collector.py")
if CODEX_PROBE_PATH.exists():
    COLLECT_SCRIPT += "\nif command -v python3 >/dev/null 2>&1; then\npython3 - <<'CODEXEOF'\n" + CODEX_PROBE_PATH.read_text() + "\nCODEXEOF\nfi\n"


def session_tool(session):
    return session.entrypoint if session.entrypoint in ("agy", "codex") else "cc"


@dataclasses.dataclass
class HostConfig:
    name: str
    ssh: Optional[str] = None


@dataclasses.dataclass
class Config:
    interval: float = 5.0
    notify: bool = True
    terminalApp: str = "Ghostty"
    maxWidth: float = 600.0
    showClaude: bool = True
    showAgy: bool = True
    showCodex: bool = True
    hosts: List[HostConfig] = dataclasses.field(
        default_factory=lambda: [HostConfig(name="local", ssh=None)]
    )


@dataclasses.dataclass
class Session:
    host: str
    ssh: Optional[str]
    sessionId: str
    name: str
    status: str
    pane: Optional[str]
    title: str
    cwd: str
    statusSince: Optional[float]  # epoch seconds
    entrypoint: str

    @property
    def key(self) -> str:
        return f"{self.host}/{self.sessionId}"


@dataclasses.dataclass
class UsageWindow:
    pct: float
    resetsAt: float  # epoch seconds


@dataclasses.dataclass
class HostResult:
    host: HostConfig
    sessions: List[Session] = dataclasses.field(default_factory=list)
    error: Optional[str] = None
    usage: Optional[Tuple[bytes, float]] = None
    agy_usage: Optional[Tuple[bytes, float]] = None
    codex_usage: Optional[Tuple[bytes, float]] = None
    hook: Optional[str] = None


def load_config() -> Config:
    src = CONFIG_PATH if CONFIG_PATH.exists() else (LEGACY_CONFIG_PATH if LEGACY_CONFIG_PATH.exists() else None)
    if src is not None:
        try:
            raw = json.loads(src.read_text(encoding="utf-8"))
            hosts = [
                HostConfig(name=h["name"], ssh=h.get("ssh"))
                for h in raw.get("hosts", [{"name": "local"}])
                if isinstance(h, dict) and "name" in h
            ]
            return Config(
                interval=float(raw.get("interval", 5)),
                notify=bool(raw.get("notify", True)),
                terminalApp=str(raw.get("terminalApp", "Ghostty")),
                maxWidth=float(raw.get("maxWidth", 600)),
                showClaude=bool(raw.get("showClaude", True)),
                showAgy=bool(raw.get("showAgy", True)),
                showCodex=bool(raw.get("showCodex", True)),
                hosts=hosts or [HostConfig(name="local")],
            )
        except Exception:
            pass
    cfg = Config()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists() and not LEGACY_CONFIG_PATH.exists():
        data = {
            "hosts": [{"name": h.name, **({"ssh": h.ssh} if h.ssh else {})} for h in cfg.hosts],
            "interval": int(cfg.interval),
            "maxWidth": int(cfg.maxWidth),
            "notify": cfg.notify,
            "terminalApp": cfg.terminalApp,
            "showClaude": cfg.showClaude,
            "showAgy": cfg.showAgy,
            "showCodex": cfg.showCodex,
        }
        try:
            CONFIG_PATH.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        except Exception:
            pass
    return cfg


def run_cmd(
    exe: str,
    args: List[str],
    stdin: Optional[str] = None,
    timeout: float = 15.0,
    extra_env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    env = os.environ.copy()
    env["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:{env.get('PATH', '')}"
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.run(
            [exe] + args,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 15, "", "timed out"
    except Exception as e:
        return -1, "", str(e)


def status_category(status: str) -> str:
    """Returns 'red' (waiting), 'orange' (working), or 'green' (idle)."""
    if status == "idle":
        return "green"
    if status in ("waiting", "needs_input", "awaiting_input", "permission"):
        return "red"
    return "orange"


def tool_enabled(config: Config, tool: str) -> bool:
    return {"cc": config.showClaude, "agy": config.showAgy, "codex": config.showCodex}[tool]


def visible_results(results: List[HostResult], config: Config) -> List[HostResult]:
    return [dataclasses.replace(
        r, sessions=[s for s in r.sessions if tool_enabled(config, session_tool(s))],
        usage=r.usage if config.showClaude else None,
        agy_usage=r.agy_usage if config.showAgy else None,
        codex_usage=r.codex_usage if config.showCodex else None,
        hook=r.hook if config.showClaude else None,
    ) for r in results]


def shown_tools(results: List[HostResult], config: Config):
    shown = {tool: tool_enabled(config, tool) and has_tool_sessions(results, tool)
             for tool in ("cc", "agy", "codex")}
    if not any(shown.values()) and config.showClaude:
        shown["cc"] = True
    return shown


def status_dot(cat: str, tool: str = "codex") -> str:
    if tool == "cc":
        return {"red": "🟥", "orange": "🟧", "green": "🟦"}.get(cat, "🟧")
    if tool == "agy":
        return {"red": "♦️", "orange": "🔶", "green": "🔷"}.get(cat, "🔶")
    return {"red": "🔴", "orange": "🟠", "green": "🔵"}.get(cat, "🟠")


def ago(ts: Optional[float]) -> str:
    if ts is None:
        return ""
    s = max(0, int(time.time() - ts))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def until_string(ts: float) -> str:
    s = max(0, int(ts - time.time()))
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def short_path(p: str) -> str:
    home = str(Path.home())
    return ("~" + p[len(home):]) if p.startswith(home) else p


def collect(host: HostConfig) -> HostResult:
    res = HostResult(host=host)
    if host.ssh:
        code, out, err = run_cmd("/usr/bin/ssh", SSH_OPTS + [host.ssh, "sh", "-s"], stdin=COLLECT_SCRIPT)
    else:
        code, out, err = run_cmd("/bin/sh", ["-s"], stdin=COLLECT_SCRIPT)

    if code != 0 and not out.strip():
        last_err = [ln for ln in err.splitlines() if ln.strip()]
        res.error = "timed out" if code == 15 else (last_err[-1] if last_err else f"exit {code}")
        return res

    for line in out.splitlines():
        if not line:
            continue
        if line.startswith("HOOK\t"):
            res.hook = line[5:].strip()
            continue
        if line.startswith("USAGE\t"):
            parts = line.split("\t", 2)
            if len(parts) == 3:
                try:
                    res.usage = (parts[2].encode("utf-8"), float(parts[1]))
                except ValueError:
                    pass
            continue
        if line.startswith("CODEX_USAGE\t"):
            parts = line.split("\t", 2)
            if len(parts) == 3:
                try:
                    res.codex_usage = (parts[2].encode("utf-8"), float(parts[1]))
                except ValueError:
                    pass
            continue
        if line.startswith("AGY_USAGE\t"):
            parts = line.split("\t", 2)
            if len(parts) == 3:
                try:
                    res.agy_usage = (parts[2].encode("utf-8"), float(parts[1]))
                except ValueError:
                    pass
            continue
        parts = line.split("\t", 1)
        try:
            j = json.loads(parts[0])
        except Exception:
            continue
        title = parts[1] if len(parts) > 1 else ""
        title = re.sub(r"^[✳✻·*\s]+", "", title)
        raw_tmux = j.get("tmux")
        pane = raw_tmux.split(".")[-1] if isinstance(raw_tmux, str) and raw_tmux else None
        ts = j.get("statusUpdatedAt") or j.get("updatedAt")
        status_since = (float(ts) / 1000.0) if isinstance(ts, (int, float)) else None
        res.sessions.append(
            Session(
                host=host.name,
                ssh=host.ssh,
                sessionId=str(j.get("sessionId", "?")),
                name=str(j.get("name", "-")),
                status=str(j.get("status", "unknown")),
                pane=pane,
                title=title,
                cwd=str(j.get("cwd", "")),
                statusSince=status_since,
                entrypoint=str(j.get("entrypoint", "")),
            )
        )

    # Disambiguate if multiple sessions on the same host share the same derived directory name
    name_counts: Dict[str, int] = {}
    for s in res.sessions:
        name_counts[s.name] = name_counts.get(s.name, 0) + 1
    for s in res.sessions:
        if name_counts.get(s.name, 0) > 1 and s.pane:
            s.name = f"{s.name}:{s.pane.lstrip('%')}"

    res.sessions.sort(key=lambda s: (1 if s.status == "idle" else 0, s.name))
    return res


def read_usage(
    results: List[HostResult],
    tool: str = "cc",
) -> Tuple[Optional[UsageWindow], Optional[UsageWindow], Optional[float], Optional[str]]:
    candidates: List[Tuple[bytes, float, str]] = []
    for r in results:
        reading = r.codex_usage if tool == "codex" else r.usage
        if reading:
            candidates.append((reading[0], reading[1], r.host.name))
    if tool == "cc" and not any(c[2] in ("local", "Local", "this Mac") for c in candidates) and USAGE_PATH.exists():
        try:
            candidates.append((USAGE_PATH.read_bytes(), USAGE_PATH.stat().st_mtime, "local"))
        except Exception:
            pass
    if not candidates:
        return None, None, None, None

    now = time.time()

    def parse_window(k: str) -> List[Tuple[UsageWindow, float, str]]:
        readings: List[Tuple[UsageWindow, float, str]] = []
        for raw_json, ts, src in candidates:
            try:
                j = json.loads(raw_json)
                rl = j.get("rate_limits") or {}
                w = rl.get(k)
                if not isinstance(w, dict):
                    continue
                p = w.get("used_percentage")
                r = w.get("resets_at")
                if not isinstance(p, (int, float)) or not isinstance(r, (int, float)):
                    continue
                r_float = float(r)
                if r_float <= now:
                    continue
                observed = float(w.get("observed_at", ts))
                readings.append((UsageWindow(pct=float(p), resetsAt=r_float), observed, src))
            except Exception:
                continue
        return readings

    def sort_key(item: Tuple[UsageWindow, float, str]):
        w, ts, _ = item
        return (ts,) if tool == "codex" else (w.pct, ts)

    five_h_readings = parse_window("five_hour")
    weekly_readings = parse_window("seven_day")

    best_5h = max(five_h_readings, key=sort_key) if five_h_readings else None
    best_wk = max(weekly_readings, key=sort_key) if weekly_readings else None

    all_best = [x for x in (best_5h, best_wk) if x is not None]
    if not all_best:
        return None, None, None, None

    primary = max(all_best, key=sort_key)
    return (
        best_5h[0] if best_5h else None,
        best_wk[0] if best_wk else None,
        primary[1],
        primary[2],
    )


AGY_USAGE_PATH = CACHE_DIR / "agy-usage.json"


@dataclasses.dataclass
class AgyBucket:
    used_pct: float
    remaining_fraction: float
    resets_at: Optional[float]
    disabled: bool


@dataclasses.dataclass
class AgyUsage:
    gemini_5h: Optional[AgyBucket] = None
    gemini_weekly: Optional[AgyBucket] = None
    argon_weekly: Optional[AgyBucket] = None
    tp_5h: Optional[AgyBucket] = None
    tp_weekly: Optional[AgyBucket] = None
    updated: Optional[float] = None
    source: Optional[str] = None

    @property
    def has_data(self) -> bool:
        return any(
            x is not None
            for x in (
                self.gemini_5h,
                self.gemini_weekly,
                self.argon_weekly,
                self.tp_5h,
                self.tp_weekly,
            )
        )

    @property
    def gemini_pct(self) -> Optional[float]:
        return self.gemini_weekly.used_pct if self.gemini_weekly else (self.gemini_5h.used_pct if self.gemini_5h else None)

    @property
    def argon_pct(self) -> Optional[float]:
        return self.argon_weekly.used_pct if self.argon_weekly else None

    @property
    def tp_pct(self) -> Optional[float]:
        return self.tp_weekly.used_pct if self.tp_weekly else (self.tp_5h.used_pct if self.tp_5h else None)


def read_agy_usage(results: List[HostResult]) -> AgyUsage:
    candidates: List[Tuple[bytes, float, str]] = []
    for r in results:
        if r.agy_usage:
            candidates.append((r.agy_usage[0], r.agy_usage[1], r.host.name))
    if not any(c[2] in ("local", "Local", "this Mac") for c in candidates) and AGY_USAGE_PATH.exists():
        try:
            candidates.append((AGY_USAGE_PATH.read_bytes(), AGY_USAGE_PATH.stat().st_mtime, "local"))
        except Exception:
            pass
    if not candidates:
        return AgyUsage()

    now = time.time()

    def parse_bucket(k: str) -> List[Tuple[AgyBucket, float, str]]:
        readings = []
        for raw_json, ts, src in candidates:
            try:
                j = json.loads(raw_json)
                q = j.get("quota") or {}
                b = q.get(k)
                if not isinstance(b, dict):
                    continue
                rem = b.get("remaining_fraction")
                if not isinstance(rem, (int, float)):
                    continue
                rem_val = float(rem)
                resets_at = None
                rt = b.get("reset_time")
                observed = float(b.get("observed_at", ts))
                if rt is not None:
                    resets_at = datetime.datetime.fromisoformat(rt.replace("Z", "+00:00")).timestamp()
                    if resets_at <= now:
                        continue
                elif now - observed >= (18000 if k.endswith("-5h") else 604800):
                    continue
                disabled = bool(b.get("disabled", False))
                eff_rem = max(0.0, min(1.0, rem_val))
                used_pct = round((1.0 - eff_rem) * 100.0)
                bucket = AgyBucket(
                    used_pct=used_pct,
                    remaining_fraction=eff_rem,
                    resets_at=resets_at,
                    disabled=disabled,
                )
                readings.append((bucket, observed, src))
            except Exception:
                continue
        return readings

    def sort_key(item: Tuple[AgyBucket, float, str]):
        b, ts, _ = item
        return (b.resets_at is not None, b.used_pct if b.resets_at is not None else 0, ts)

    g5_list = parse_bucket("gemini-5h")
    gwk_list = parse_bucket("gemini-weekly")
    arg_list = parse_bucket("gemini-argon-wtu-weekly")
    tp5_list = parse_bucket("3p-5h")
    tpwk_list = parse_bucket("3p-weekly")

    g5 = max(g5_list, key=sort_key) if g5_list else None
    gwk = max(gwk_list, key=sort_key) if gwk_list else None
    arg = max(arg_list, key=sort_key) if arg_list else None
    tp5 = max(tp5_list, key=sort_key) if tp5_list else None
    tpwk = max(tpwk_list, key=sort_key) if tpwk_list else None

    all_best = [x for x in (g5, gwk, arg, tp5, tpwk) if x is not None]
    if not all_best:
        return AgyUsage()

    primary = max(all_best, key=sort_key)
    return AgyUsage(
        gemini_5h=g5[0] if g5 else None,
        gemini_weekly=gwk[0] if gwk else None,
        argon_weekly=arg[0] if arg else None,
        tp_5h=tp5[0] if tp5 else None,
        tp_weekly=tpwk[0] if tpwk else None,
        updated=primary[1],
        source=primary[2],
    )


def build_tool_title(
    results: List[HostResult],
    last_finished: Dict[str, float],
    tool: str,
    level: int = 0,
    expand_idle: bool = False,
    show_usage: bool = True,
) -> str:
    """
    Build top-bar title for a specific tool ('cc', 'agy', or 'codex').
    expand_idle: list each idle session by name instead of a count.
    show_usage: include 5h/wk (or agy quota) usage prefix.
    level 0: full
    level 1: shorter names, tighter gaps
    level 2: working sessions as '🟠 time' without names
    level 3: counts only
    """
    parts: List[str] = []
    name_len = 20 if level == 0 else 12
    host_gap = "     " if level == 0 else ("    " if level == 1 else "   ")

    def clip(s: str) -> str:
        return (s[: name_len - 1] + "…") if len(s) > name_len else s

    if show_usage and tool in ("cc", "codex"):
        five_h, weekly, updated, _ = read_usage(results, tool=tool)
        if updated is not None or (tool == "cc" and any(r.hook == "installed" for r in results)):
            u_parts = []
            for label, w in (("5h", five_h), ("wk", weekly)):
                pct = f"{int(w.pct)}%" if w else "?"
                u_parts.append(f"{label} {pct}")
            parts.append("  ".join(u_parts))
    elif show_usage and tool == "agy":
        agy_usage = read_agy_usage(results)
        if level == 0 and agy_usage.has_data:
            u_parts = []
            for label, pct in (("gem", agy_usage.gemini_pct), ("arg", agy_usage.argon_pct), ("3p", agy_usage.tp_pct)):
                if pct is not None:
                    u_parts.append(f"{label} {int(pct)}%")
            if u_parts:
                parts.append("  ".join(u_parts))

    host_segments: List[str] = []
    now = time.time()
    for h in results:
        tool_sessions = [
            s for s in h.sessions if session_tool(s) == tool
        ]
        if h.error is None and not tool_sessions:
            continue
        seg = f"{h.host.name} "
        if h.error is not None and not tool_sessions:
            seg += "⚠"
        else:
            groups_out: List[str] = []
            for cat in ("red", "orange", "green"):
                group = [s for s in tool_sessions if status_category(s.status) == cat]
                if not group:
                    continue
                dot = status_dot(cat, tool)
                if cat == "orange" and level < 3:
                    sorted_g = sorted(group, key=lambda s: s.statusSince if s.statusSince is not None else float("inf"))
                    items: List[str] = []
                    for s in sorted_g:
                        piece = dot
                        if level < 2:
                            piece += f" {clip(s.name)}"
                        since = ago(s.statusSince)
                        if since:
                            piece += f" {since}"
                        items.append(piece)
                    sep = "  " if level < 2 else " "
                    groups_out.append(sep.join(items))
                    continue

                if cat == "green" and expand_idle and level < 2:
                    sorted_g = sorted(group, key=lambda s: s.statusSince if s.statusSince is not None else float("-inf"), reverse=True)
                    piece = "  ".join(f"{dot} {clip(s.name)}" for s in sorted_g)
                    done = last_finished.get(f"{tool}:{h.host.name}")
                    if done is not None and (now - done) < 3600:
                        piece += f" ✓{ago(done)}"
                    groups_out.append(piece)
                    continue

                piece = f"{dot}{len(group)}"
                oldest = min(group, key=lambda s: s.statusSince if s.statusSince is not None else float("inf"))
                if level >= 3:
                    pass
                elif cat == "orange":
                    since = ago(oldest.statusSince)
                    if since:
                        piece += f" {since}"
                elif cat == "red":
                    piece += f" {clip(oldest.name)}"
                    if len(group) > 1:
                        piece += f" +{len(group) - 1}"
                elif cat == "green":
                    done = last_finished.get(f"{tool}:{h.host.name}")
                    if done is not None and (now - done) < 3600:
                        piece += f" ✓{ago(done)}"
                groups_out.append(piece)
            seg += "  ".join(groups_out)
        host_segments.append(seg)

    if host_segments:
        if parts:
            parts.append(host_gap)
        parts.append(host_gap.join(host_segments))
    return "".join(parts)


def allocate_tool_widths(
    results: List[HostResult],
    tools: List[str],
    total_width: float,
    last_finished: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    if not tools:
        return {}
    if len(tools) == 1:
        return {tools[0]: max(160.0, total_width)}
    lf = last_finished or {}
    # Reserve enough width for each tool's compact counts+usage string when total_width allows,
    # then share any remaining space proportionally by session+host count.
    char_px = 7.5
    mins: Dict[str, float] = {}
    weights: Dict[str, float] = {}
    for t in tools:
        compact = build_tool_title(results, lf, tool=t, level=3, expand_idle=False, show_usage=True)
        mins[t] = len(compact) * char_px
        n_sessions = sum(1 for r in results for s in r.sessions if session_tool(s) == t)
        n_hosts = sum(
            1
            for r in results
            if any(session_tool(s) == t for s in r.sessions)
            or (r.error is not None and not r.sessions)
        )
        weights[t] = float(max(1, n_sessions + n_hosts))
    total_weight = sum(weights.values())
    total_min = sum(mins.values())
    if total_min <= total_width:
        remaining = total_width - total_min
        return {t: mins[t] + remaining * (weights[t] / total_weight) for t in tools}
    floor = min(100.0, total_width / len(tools))
    remaining = max(0.0, total_width - floor * len(tools))
    return {t: floor + remaining * (weights[t] / total_weight) for t in tools}


def render_compact_title(
    results: List[HostResult],
    last_finished: Dict[str, float],
    max_width: float,
    tool: str = "cc",
) -> str:
    # Approximate 1 character ~ 7.5 points in top bar font
    max_chars = max(16, int(max_width / 7.5))
    # Keep usage (5h/wk) whenever it fits with collapsed session counts;
    # drop usage only when needed so session status stays visible.
    attempts = [
        (0, True, True),
        (1, True, True),
        (0, False, True),
        (1, False, True),
        (2, False, True),
        (3, False, True),
        (3, False, False),
    ]
    t = build_tool_title(results, last_finished, tool=tool, level=0, expand_idle=True, show_usage=True)
    for lvl, expand, show_usage in attempts[1:]:
        if len(t) > max_chars:
            t = build_tool_title(
                results,
                last_finished,
                tool=tool,
                level=lvl,
                expand_idle=expand,
                show_usage=show_usage,
            )
    return t


def ensure_icons() -> str:
    """
    Create small SVG icons for Claude Code ('switchboard-menubar-clawd.svg') and
    Antigravity CLI ('switchboard-menubar-agy.svg').
    """
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    clawd_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 18 16">'
        '<g fill="#E05A47">'
        '<rect x="3" y="3" width="13" height="2"/>'
        '<rect x="3" y="5" width="2" height="2"/>'
        '<rect x="6" y="5" width="7" height="2"/>'
        '<rect x="14" y="5" width="2" height="2"/>'
        '<rect x="1" y="7" width="17" height="2"/>'
        '<rect x="3" y="9" width="13" height="2"/>'
        '<rect x="3" y="11" width="1.3" height="2.2"/>'
        '<rect x="5" y="11" width="1.3" height="2.2"/>'
        '<rect x="13" y="11" width="1.3" height="2.2"/>'
        '<rect x="15" y="11" width="1.3" height="2.2"/>'
        "</g>"
        "</svg>\n"
    )
    (ICON_DIR / "switchboard-menubar-clawd.svg").write_text(clawd_svg, encoding="utf-8")

    agy_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
        "<defs>"
        '<linearGradient id="agyGrad" x1="2" y1="2" x2="13" y2="14" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#FABB05"/>'
        '<stop offset="28%" stop-color="#EA4335"/>'
        '<stop offset="58%" stop-color="#34A853"/>'
        '<stop offset="85%" stop-color="#2B86FF"/>'
        "</linearGradient>"
        "</defs>"
        '<path fill="url(#agyGrad)" d="M8 1.8 C6.1 1.8 4.9 4.5 3.4 8.6 C2.3 11.5 1.4 13.1 2.0 13.8 C2.6 14.4 3.8 13.4 5.1 11.3 C6.2 9.4 7.0 8.3 8.0 8.3 C9.0 8.3 9.8 9.4 10.9 11.3 C12.2 13.4 13.4 14.4 14.0 13.8 C14.6 13.1 13.7 11.5 12.6 8.6 C11.1 4.5 9.9 1.8 8 1.8 Z"/>'
        "</svg>\n"
    )
    (ICON_DIR / "switchboard-menubar-agy.svg").write_text(agy_svg, encoding="utf-8")
    codex_svg = Path(__file__).resolve().with_name("chatgpt.svg")
    if not codex_svg.exists():
        codex_svg = Path(__file__).resolve().parent / "assets" / "chatgpt.svg"
    (ICON_DIR / "switchboard-menubar-codex.svg").write_text(
        codex_svg.read_text(encoding="utf-8").replace('<svg ', '<svg fill="#10A37F" ', 1),
        encoding="utf-8")
    return str(ICON_DIR)


def escape_dbusmenu_label(text: str) -> str:
    """
    ubuntu-appindicators' dbusMenu.js runs `.replace(/_([^_])/, '$1')` (non-global) on every
    menu item label. Doubling the first underscore preserves all literal underscores.
    """
    return text.replace("_", "__", 1)


def send_notification(title: str, body: str) -> None:
    if shutil.which("notify-send"):
        subprocess.Popen(
            ["notify-send", "-a", "switchboard-menubar", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def tmux_select_script(pane: str) -> str:
    """
    Select a tmux pane (preferring a client already attached to its session,
    otherwise switching the most recently active client) and print
    "<client tty>\\t<ssh source port>\\t<GHOSTTY_SURFACE_ID>".
    """
    p = shlex.quote(pane)
    return (
        f"s=$(tmux display-message -p -t {p} '#{{session_name}}') || exit 0\n"
        f"c=$(tmux list-clients -t \"$s\" -F '#{{client_activity}} #{{client_tty}} #{{client_pid}}' 2>/dev/null | sort -rn | head -n 1)\n"
        f"if [ -z \"$c\" ]; then\n"
        f"  c=$(tmux list-clients -F '#{{client_activity}} #{{client_tty}} #{{client_pid}}' 2>/dev/null | sort -rn | head -n 1)\n"
        f"  [ -n \"$c\" ] && tmux switch-client -c \"$(echo \"$c\" | cut -d' ' -f2)\" -t {p}\n"
        f"fi\n"
        f"tmux select-window -t {p}; tmux select-pane -t {p}\n"
        f"set -- $c\n"
        f"[ -n \"$2\" ] || exit 0\n"
        f"port=\"\"\n"
        f"[ -r \"/proc/$3/environ\" ] && port=$(tr '\\0' '\\n' < \"/proc/$3/environ\" | sed -n 's/^SSH_CONNECTION=[^ ]* \\([0-9]*\\) .*/\\1/p')\n"
        f"[ -n \"$port\" ] || port=$(tmux show-environment -t \"$s\" SSH_CONNECTION 2>/dev/null | sed -n 's/^SSH_CONNECTION=[^ ]* \\([0-9]*\\) .*/\\1/p')\n"
        f"sid=\"\"\n"
        f"[ -r \"/proc/$3/environ\" ] && sid=$(tr '\\0' '\\n' < \"/proc/$3/environ\" | sed -n 's/^GHOSTTY_SURFACE_ID=//p' | head -n 1)\n"
        f"printf '%s\\t%s\\t%s\\n' \"$2\" \"$port\" \"$sid\"\n"
    )


def read_proc_env(pid: str, key: str) -> Optional[str]:
    prefix = f"{key}="
    try:
        data = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    for entry in data.split(b"\0"):
        text = entry.decode("utf-8", "ignore")
        if text.startswith(prefix):
            val = text[len(prefix):].strip()
            return val or None
    return None


def ghostty_surface_id_for_tty(tty: str) -> Optional[str]:
    if not tty:
        return None
    short_tty = tty[5:] if tty.startswith("/dev/") else tty
    if not short_tty or short_tty in ("?", "??"):
        return None
    _, out, _ = run_cmd("/bin/ps", ["-Ao", "pid=,tty="], timeout=2.0)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == short_tty:
            sid = read_proc_env(parts[0], "GHOSTTY_SURFACE_ID")
            if sid:
                return sid
    return None


def local_ssh_pids_for_port(port: str) -> List[Tuple[str, str]]:
    """Return list of (pid, tty) for local ssh processes using TCP source port."""
    if not port.isdigit():
        return []
    pids: List[str] = []
    if shutil.which("ss"):
        _, out, _ = run_cmd("ss", ["-tnp", "sport", "=", f":{port}"], timeout=2.0)
        for pid in re.findall(r'"ssh",pid=(\d+)', out):
            if pid not in pids:
                pids.append(pid)
    if not pids and shutil.which("lsof"):
        _, out, _ = run_cmd(
            "lsof", ["-nP", "-a", "-c", "ssh", f"-iTCP:{port}", "-sTCP:ESTABLISHED", "-Fp"], timeout=2.0
        )
        for line in out.splitlines():
            if line.startswith("p") and line[1:].isdigit() and line[1:] not in pids:
                pids.append(line[1:])
    result: List[Tuple[str, str]] = []
    for pid in pids:
        _, tty_out, _ = run_cmd("/bin/ps", ["-o", "tty=", "-p", pid], timeout=2.0)
        tty = tty_out.strip()
        if tty and tty not in ("?", "??"):
            result.append((pid, "/dev/" + tty))
    return result


def local_ssh_pids_for_dest(dest: str) -> List[Tuple[str, str]]:
    """Fallback: return (pid, tty) of interactive ssh processes connected to `dest`."""
    host = dest
    _, g_out, _ = run_cmd("/usr/bin/ssh", ["-G", dest], timeout=2.0)
    for line in g_out.splitlines():
        if line.startswith("hostname "):
            host = line[9:].strip() or dest
            break
    _, ps_out, _ = run_cmd("/bin/ps", ["-Ao", "pid=,tty=,command="], timeout=2.0)
    result: List[Tuple[str, str]] = []
    for line in ps_out.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[1] in ("?", "??"):
            continue
        pid, tty, cmd = parts[0], parts[1], parts[2]
        if cmd != "ssh" and not cmd.endswith("/ssh"):
            continue
        args = parts[3:]
        if any(a == dest or a == host or a.endswith("@" + dest) or a.endswith("@" + host) for a in args):
            result.append((pid, "/dev/" + tty))
    return result


def focus_ghostty_surface(surface_id: str) -> bool:
    """Focus a Ghostty 1.4+ window/tab/split via org.gtk.Actions present-surface."""
    if not surface_id:
        return False
    try:
        sid = int(surface_id.strip(), 0)
    except ValueError:
        return False
    try:
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            "com.mitchellh.ghostty",
            "/com/mitchellh/ghostty",
            "org.gtk.Actions",
            "Activate",
            GLib.Variant("(sava{sv})", ("present-surface", [GLib.Variant("t", sid)], {})),
            None,
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return True
    except Exception:
        return False


def focus_terminal_app(app_name: Optional[str]) -> None:
    if not app_name:
        return
    # On X11 / XWayland with wmctrl installed, raise existing window without spawning a duplicate
    if shutil.which("wmctrl"):
        subprocess.Popen(
            ["wmctrl", "-xa", app_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def has_tool_sessions(results: List[HostResult], tool: str) -> bool:
    return any(
        r.error is not None or any(session_tool(s) == tool for s in r.sessions)
        for r in results
    )


SNAPSHOT_PATH = CACHE_DIR / "sessions.json"


def write_snapshot(results: List[HostResult]) -> None:
    """Every host's sessions as JSON, for other tools (e.g. switchboard). Written atomically."""
    snap = {
        "generated": time.time(),
        "hosts": [{"name": r.host.name, "ssh": r.host.ssh, "error": r.error} for r in results],
        "sessions": [
            {"host": s.host, "sessionId": s.sessionId, "name": s.name, "status": s.status,
             "statusSince": s.statusSince, "cwd": s.cwd, "title": s.title, "pane": s.pane,
             "tool": session_tool(s)}
            for r in results for s in r.sessions
        ],
    }
    try:
        SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = SNAPSHOT_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snap))
        os.replace(tmp, SNAPSHOT_PATH)
    except OSError:
        pass


def snapshot_cli() -> int:
    cfg = load_config()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(cfg.hosts))) as pool:
        results = list(pool.map(collect, cfg.hosts))
    write_snapshot(results)
    return 0


def run_once_cli() -> int:
    cfg = load_config()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(cfg.hosts))) as pool:
        results = list(pool.map(collect, cfg.hosts))
    results = visible_results(results, cfg)
    shown = shown_tools(results, cfg)
    show_cc, show_agy, show_codex = (shown[t] for t in ("cc", "agy", "codex"))
    segs = []
    if show_cc:
        segs.append(f"[CC] {render_compact_title(results, {}, cfg.maxWidth, tool='cc')}")
    if show_agy:
        segs.append(f"[AGY] {render_compact_title(results, {}, cfg.maxWidth, tool='agy')}")
    if show_codex:
        segs.append(f"[Codex] {render_compact_title(results, {}, cfg.maxWidth, tool='codex')}")
    print("Top bar: " + ("   ".join(segs) or "SwitchboardMenubar") + "\n")
    for r in results:
        hdr = f"[{r.host.name}]"
        if r.error:
            print(f"{hdr} ⚠ {r.error}")
            continue
        print(f"{hdr} {len(r.sessions)} session(s):")
        for s in r.sessions:
            dot = status_dot(status_category(s.status), session_tool(s))
            kind = session_tool(s)
            print(
                f"  {dot} {s.name:<20} {s.status:<8} {ago(s.statusSince):<5} "
                f"[{kind}] pane={s.pane or '-'}  {s.title or '-'}  ({short_path(s.cwd)})"
            )
    return 0


def run_tray_app() -> int:
    import fcntl
    import gi

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    lock_file = open(CACHE_DIR / "instance.lock", "w", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("switchboard-menubar is already running.", file=sys.stderr)
        return 0

    gi.require_version("Gtk", "3.0")
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator3
    except ValueError:
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3

    from gi.repository import Gdk, Gio, GLib, Gtk

    class TrayApp:
        def __init__(self) -> None:
            self.config = load_config()
            self.results: List[HostResult] = []
            self.last_status: Dict[str, str] = {}
            self.last_finished: Dict[str, float] = {}
            self.cc_label: str = "CC …"
            self.agy_label: str = "AGY …"
            self.start_time: float = time.time()
            self.polling = False
            self.poll_timer_id: Optional[int] = None
            self.tick_timer_id: Optional[int] = None
            self._open_menus = set()
            self._dirty_menus = set()

            saved_state = os.environ.get("SWITCHBOARD_MENUBAR_STATE")
            if saved_state:
                try:
                    st = json.loads(saved_state)
                    self.last_status = st.get("last_status", {})
                    self.last_finished = {k: float(v) for k, v in st.get("last_finished", {}).items()}
                    self.cc_label = st.get("cc_label", "CC …")
                    self.agy_label = st.get("agy_label", "AGY …")
                except Exception:
                    pass

            icon_theme_path = ensure_icons()
            # Register AGY first and CC second so CC is at index 1 (leftmost) and AGY is right next to it
            self.indicator_agy = AppIndicator3.Indicator.new(
                "switchboard-menubar-agy",
                "switchboard-menubar-agy",
                AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
            )
            self.indicator_agy.set_icon_theme_path(icon_theme_path)
            self.indicator_agy.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self.indicator_agy.set_label(self.agy_label, self.agy_label)
            self.menu_agy = Gtk.Menu()
            self.indicator_agy.set_menu(self.menu_agy)
            self._watch_menu_state(self.indicator_agy, self.menu_agy)

            self.indicator_cc = AppIndicator3.Indicator.new(
                "switchboard-menubar-cc",
                "switchboard-menubar-clawd",
                AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
            )
            self.indicator_cc.set_icon_theme_path(icon_theme_path)
            self.indicator_cc.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self.indicator_cc.set_label(self.cc_label, self.cc_label)
            self.menu_cc = Gtk.Menu()
            self.indicator_cc.set_menu(self.menu_cc)
            self._watch_menu_state(self.indicator_cc, self.menu_cc)

            self.indicator_codex = AppIndicator3.Indicator.new(
                "switchboard-menubar-codex", "switchboard-menubar-codex", AppIndicator3.IndicatorCategory.APPLICATION_STATUS)
            self.indicator_codex.set_icon_theme_path(icon_theme_path)
            self.indicator_codex.set_status(AppIndicator3.IndicatorStatus.PASSIVE)
            self.menu_codex = Gtk.Menu()
            self.indicator_codex.set_menu(self.menu_codex)
            self._watch_menu_state(self.indicator_codex, self.menu_codex)

            self.start_timers()
            self.poll()

        def start_timers(self) -> None:
            if self.poll_timer_id is not None:
                GLib.source_remove(self.poll_timer_id)
            interval_ms = int(max(2.0, self.config.interval) * 1000)
            self.poll_timer_id = GLib.timeout_add(interval_ms, self._on_poll_timer)
            if self.tick_timer_id is None:
                self.tick_timer_id = GLib.timeout_add(1000, self._on_tick_timer)

        def _on_poll_timer(self) -> bool:
            self.poll()
            return True

        def _on_tick_timer(self) -> bool:
            now = time.time()
            recent = lambda ts: (ts is not None) and ((now - ts) < 61)
            working = [
                s
                for r in self.results
                for s in r.sessions
                if status_category(s.status) != "green"
            ]
            if any(recent(s.statusSince) for s in working) or any(
                recent(ts) for ts in self.last_finished.values()
            ):
                self.render_title()
            return True

        def poll(self) -> None:
            if self.polling:
                return
            self.polling = True
            hosts = list(self.config.hosts)

            def worker() -> None:
                with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
                    res = list(pool.map(collect, hosts))
                GLib.idle_add(self._on_poll_complete, res)

            threading.Thread(target=worker, daemon=True).start()

        def _on_poll_complete(self, results: List[HostResult]) -> bool:
            self.polling = False
            write_snapshot(results)
            self.results = visible_results(results, self.config)
            all_sessions = [s for r in self.results for s in r.sessions]

            for s in all_sessions:
                prev_cat = status_category(self.last_status.get(s.key, "idle"))
                if s.status == "idle" and prev_cat == "orange":
                    tool_key = session_tool(s)
                    self.last_finished[f"{tool_key}:{s.host}"] = s.statusSince or time.time()
                    if self.config.notify:
                        agent_label = {"agy": "Antigravity", "cc": "Claude", "codex": "Codex"}[session_tool(s)]
                        body = f"{s.host} · {s.title if s.title else short_path(s.cwd)}"
                        send_notification(f"{agent_label} finished: {s.name}", body)

            self.last_status = {s.key: s.status for s in all_sessions}
            self.render_title()
            for menu in (self.menu_cc, self.menu_agy, self.menu_codex):
                if menu in self._open_menus and menu.get_children():
                    self._dirty_menus.add(menu)
                else:
                    self._dirty_menus.discard(menu)
                    self.rebuild_menu(menu)
            if not self._open_menus:
                self._ensure_leftmost()
            return False

        def _watch_menu_state(self, indicator, menu: Gtk.Menu) -> None:
            try:
                server = indicator.get_property("dbus-menu-server")
                root = server.get_property("root-node") if server is not None else None
                if root is None:
                    return
                root.connect("event", self._on_menu_event, menu)
            except Exception:
                pass

        def _on_menu_event(self, _item, event_id: str, _data, _timestamp: int, menu: Gtk.Menu) -> bool:
            if event_id == "opened":
                self._open_menus.add(menu)
            elif event_id == "closed":
                self._open_menus.discard(menu)
                if menu in self._dirty_menus:
                    self._dirty_menus.discard(menu)
                    self.rebuild_menu(menu)
            return False

        def render_title(self) -> None:
            shown = shown_tools(self.results, self.config)
            show_cc, show_agy, show_codex = (shown[t] for t in ("cc", "agy", "codex"))
            placeholder = not any(shown.values())
            active_tools = [t for t in ("cc", "agy", "codex") if shown[t]]
            widths = allocate_tool_widths(self.results, active_tools, float(self.config.maxWidth), self.last_finished)
            if show_codex:
                label = render_compact_title(self.results, self.last_finished, widths["codex"], tool="codex")
                self.indicator_codex.set_label(label, label)
                self.indicator_codex.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            else:
                self.indicator_codex.set_label("", "")
                self.indicator_codex.set_status(AppIndicator3.IndicatorStatus.PASSIVE)
            if show_cc or placeholder:
                self.cc_label = "SwitchboardMenubar" if placeholder else render_compact_title(self.results, self.last_finished, widths["cc"], tool="cc")
                self.indicator_cc.set_label(self.cc_label, self.cc_label)
                self.indicator_cc.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            else:
                self.indicator_cc.set_label("", "")
                self.indicator_cc.set_status(AppIndicator3.IndicatorStatus.PASSIVE)

            if show_agy:
                self.agy_label = render_compact_title(self.results, self.last_finished, widths["agy"], tool="agy")
                self.indicator_agy.set_label(self.agy_label, self.agy_label)
                self.indicator_agy.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            else:
                self.indicator_agy.set_label("", "")
                self.indicator_agy.set_status(AppIndicator3.IndicatorStatus.PASSIVE)

        def _ensure_leftmost(self) -> None:
            """
            ubuntu-appindicators inserts each newly-registered StatusNotifierItem at index 1
            (the leftmost tray slot). Since we register AGY then CC, the end of
            RegisteredStatusNotifierItems should be [..., '.../switchboard_menubar_agy', '.../switchboard_menubar_cc']
            so on screen from left to right it reads: [CC icon] ... [AGY icon] ...
            """
            if time.time() - self.start_time < 8.0:
                return
            try:
                bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
                ret = bus.call_sync(
                    "org.kde.StatusNotifierWatcher",
                    "/StatusNotifierWatcher",
                    "org.freedesktop.DBus.Properties",
                    "Get",
                    GLib.Variant("(ss)", ("org.kde.StatusNotifierWatcher", "RegisteredStatusNotifierItems")),
                    GLib.VariantType("(v)"),
                    Gio.DBusCallFlags.NONE,
                    500,
                    None,
                )
                items = [i for i in ret.unpack()[0] if not i.endswith("/switchboard_menubar_codex")]
                has_cc = any(i.endswith("/switchboard_menubar_cc") for i in items)
                has_agy = any(i.endswith("/switchboard_menubar_agy") for i in items)
                if has_cc and has_agy and len(items) >= 2:
                    if not (items[-2].endswith("/switchboard_menubar_agy") and items[-1].endswith("/switchboard_menubar_cc")):
                        os.environ["SWITCHBOARD_MENUBAR_STATE"] = json.dumps(
                            {
                                "last_status": self.last_status,
                                "last_finished": self.last_finished,
                                "cc_label": self.cc_label,
                                "agy_label": self.agy_label,
                            }
                        )
                        lock_file.close()
                        os.execv(sys.executable, [sys.executable] + sys.argv)
            except Exception:
                pass

        def _make_item(
            self,
            label: str,
            sensitive: bool = True,
            callback=None,
            arg=None,
        ) -> Gtk.MenuItem:
            item = Gtk.MenuItem.new_with_label(escape_dbusmenu_label(label))
            item.set_use_underline(False)
            item.set_sensitive(sensitive)
            if callback is not None:
                if arg is not None:
                    item.connect("activate", callback, arg)
                else:
                    item.connect("activate", callback)
            return item

        def rebuild_menu(self, menu: Gtk.Menu) -> None:
            for child in menu.get_children():
                menu.remove(child)

            def rank(st: str) -> int:
                c = status_category(st)
                return 0 if c == "red" else (1 if c == "orange" else 2)

            def clip(s: str, n: int) -> str:
                return (s[: n - 1] + "…") if len(s) > n else s

            def add_header(r: HostResult) -> None:
                if menu.get_children():
                    menu.append(Gtk.SeparatorMenuItem())
                h = r.host.name
                if r.error:
                    h += f"  ⚠ {r.error}"
                else:
                    h += f"  · {len(r.sessions)}"
                menu.append(self._make_item(h, sensitive=False))

            all_sorted: List[Session] = []
            for r in self.results:
                s_list = sorted(
                    r.sessions,
                    key=lambda s: (rank(s.status), -(s.statusSince or 0.0)),
                )
                all_sorted.extend(s_list)

            emitted = set()
            last_host: Optional[str] = None

            for s in all_sorted:
                if s.host != last_host:
                    for r in self.results:
                        if r.host.name not in emitted:
                            emitted.insert(r.host.name) if hasattr(emitted, "insert") else emitted.add(r.host.name)
                            add_header(r)
                            if r.host.name == s.host:
                                break
                    last_host = s.host

                dot = status_dot(status_category(s.status), session_tool(s))
                title = "" if s.title in ("", "Claude Code") else clip(s.title, 44)
                age_str = f"{s.status} {ago(s.statusSince)}".strip()
                tag = session_tool(s)
                parts = [f"{dot} {clip(s.name, 28)} [{tag}]", age_str]
                if title:
                    parts.append(title)
                parts.append(short_path(s.cwd))
                row_text = "   ·   ".join(parts)
                menu.append(self._make_item(row_text, sensitive=True, callback=self.on_activate_session, arg=s))

            for r in self.results:
                if r.host.name not in emitted:
                    add_header(r)

            c5, cw, updated, source = read_usage(self.results, tool="codex")
            if self.config.showCodex and updated is not None:
                menu.append(Gtk.SeparatorMenuItem())
                for label, window in (("5-hour", c5), ("Weekly", cw)):
                    if window:
                        note = "window reset; awaiting update" if window.resetsAt < time.time() else f"resets in {until_string(window.resetsAt)}"
                        menu.append(self._make_item(f"Codex {label} usage   {int(window.pct)}%   ({note})", sensitive=False))
                menu.append(self._make_item(f"Codex usage as of {ago(updated)} ago, from {source} (updates during Codex activity)", sensitive=False))

            # Usage section (shown if usage exists or Claude Code is present on any host)
            five_h, weekly, updated, source = read_usage(self.results)
            has_claude = any(r.hook in ("installed", "other", "none") for r in self.results)
            if self.config.showClaude and (updated is not None or has_claude):
                menu.append(Gtk.SeparatorMenuItem())
                if updated is not None or any(r.hook == "installed" for r in self.results):
                    for label, w in (("Claude 5-hour", five_h), ("Claude weekly", weekly)):
                        pct = f"{int(w.pct)}%" if w else "?"
                        note = f"resets in {until_string(w.resetsAt)}" if w else "no data"
                        menu.append(
                            self._make_item(f"{label} usage   {pct}   ({note})", sensitive=False)
                        )
                    if updated is not None:
                        menu.append(
                            self._make_item(
                                f"Usage as of {ago(updated)} ago, from {source or '?'}",
                                sensitive=False,
                            )
                        )

            # Antigravity Quota section
            agy = read_agy_usage(self.results)
            if self.config.showAgy and agy.has_data:
                menu.append(Gtk.SeparatorMenuItem())
                agy_groups = [
                    ("Gemini", agy.gemini_5h, agy.gemini_weekly),
                    ("Argon", None, agy.argon_weekly),
                    ("3P (Claude/GPT)", agy.tp_5h, agy.tp_weekly),
                ]
                for name, b5h, bwk in agy_groups:
                    if b5h is None and bwk is None:
                        continue
                    primary = bwk or b5h
                    pct = int(primary.used_pct)
                    left_pct = int(round(primary.remaining_fraction * 100))
                    resets = f"resets in {until_string(primary.resets_at)}" if primary.resets_at and primary.resets_at >= time.time() else "window reset" if primary.resets_at else ""
                    note = f"{left_pct}% left" + (f", {resets}" if resets else "")
                    menu.append(
                        self._make_item(f"{name} usage   {pct}%   ({note})", sensitive=False)
                    )
                    if b5h is not None and bwk is not None:
                        b5_pct = int(b5h.used_pct)
                        b5_left = int(round(b5h.remaining_fraction * 100))
                        b5_resets = f"resets in {until_string(b5h.resets_at)}" if b5h.resets_at and b5h.resets_at >= time.time() else "window reset" if b5h.resets_at else ""
                        b5_note = f"{b5_left}% left" + (f", {b5_resets}" if b5_resets else "")
                        menu.append(
                            self._make_item(f"    5h usage   {b5_pct}%   ({b5_note})", sensitive=False)
                        )
                if agy.updated is not None:
                    menu.append(
                        self._make_item(
                            f"Antigravity quota as of {ago(agy.updated)} ago, from {agy.source or '?'}",
                            sensitive=False,
                        )
                    )

                missing = [r for r in self.results if r.error is None and r.hook == "none"]
                for r in missing:
                    menu.append(
                        self._make_item(
                            f"Enable usage tracking on {r.host.name}…",
                            sensitive=True,
                            callback=self.on_enable_usage,
                            arg=[r.host.name],
                        )
                    )
                if len(missing) > 1:
                    menu.append(
                        self._make_item(
                            f"Enable usage tracking on all {len(missing)} hosts…",
                            sensitive=True,
                            callback=self.on_enable_usage,
                            arg=[r.host.name for r in missing],
                        )
                    )
                for r in self.results:
                    if r.hook == "other":
                        menu.append(
                            self._make_item(
                                f"{r.host.name}: has its own status line, usage not tracked",
                                sensitive=False,
                            )
                        )

            menu.append(Gtk.SeparatorMenuItem())
            menu.append(self._make_item("Refresh now", callback=lambda _: self.poll()))
            menu.append(self._make_item("Edit hosts…", callback=self.on_edit_config))
            menu.append(self._make_item("Reload config", callback=self.on_reload_config))
            menu.append(self._make_item("Quit", callback=lambda _: Gtk.main_quit()))
            menu.show_all()

        def on_activate_session(self, _item: Gtk.MenuItem, s: Session) -> None:
            if not s.pane:
                resume_bin = f"agy --conversation {shlex.quote(s.sessionId)}" if s.entrypoint == "agy" else (f"codex resume {shlex.quote(s.sessionId)}" if s.entrypoint == "codex" else f"claude --resume {shlex.quote(s.sessionId)}")
                cmd = f"cd {shlex.quote(s.cwd)} && {resume_bin}"
                if s.ssh:
                    cmd = f"ssh -t {shlex.quote(s.ssh)} {shlex.quote(cmd)}"
                clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                clip.set_text(cmd, -1)
                clip.store()
                send_notification("Copied resume command", cmd)
                return

            tm = tmux_select_script(s.pane)
            term = self.config.terminalApp

            def worker() -> None:
                if s.ssh:
                    _, out, _ = run_cmd(
                        "/usr/bin/ssh",
                        SSH_OPTS + [s.ssh, "sh", "-s"],
                        stdin=f'PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"\n{tm}\n',
                    )
                else:
                    _, out, _ = run_cmd("/bin/sh", ["-c", tm])

                lines = [ln for ln in out.splitlines() if ln.strip()]
                fields = lines[-1].split("\t") if lines else []
                client_tty = fields[0] if len(fields) > 0 else ""
                ssh_port = fields[1] if len(fields) > 1 else ""
                remote_sid = fields[2] if len(fields) > 2 else ""

                focused = False
                if term and term.lower() == "ghostty":
                    sid: Optional[str] = None
                    if not s.ssh:
                        sid = remote_sid or ghostty_surface_id_for_tty(client_tty)
                    else:
                        candidates = local_ssh_pids_for_port(ssh_port) if ssh_port else []
                        if not candidates:
                            candidates = local_ssh_pids_for_dest(s.ssh)
                        for pid, tty in candidates:
                            sid = read_proc_env(pid, "GHOSTTY_SURFACE_ID") or ghostty_surface_id_for_tty(tty)
                            if sid:
                                break
                    if sid:
                        focused = focus_ghostty_surface(sid)
                if not focused:
                    focus_terminal_app(term)

            threading.Thread(target=worker, daemon=True).start()

        def on_enable_usage(self, _item: Gtk.MenuItem, host_names: List[str]) -> None:
            installer = Path(__file__).resolve().parent / "install-statusline.sh"
            if not installer.exists():
                send_notification("switchboard-menubar", f"Missing {installer}")
                return
            hosts = [h for h in self.config.hosts if h.name in host_names]
            opts = " ".join(SSH_OPTS)

            def worker() -> None:
                lines = []
                for h in hosts:
                    args = [str(installer)] + ([h.ssh] if h.ssh else [])
                    code, out, err = run_cmd("/bin/sh", args, timeout=30.0, extra_env={"SSH_OPTS": opts})
                    msg = (out + err).strip() or f"exit {code}"
                    lines.append(f"{h.name}: {msg}")
                send_notification("Usage tracking", "\n".join(lines))
                GLib.idle_add(lambda: (self.poll(), False)[1])

            threading.Thread(target=worker, daemon=True).start()

        def on_edit_config(self, _item: Gtk.MenuItem) -> None:
            load_config()
            editor = Gio.AppInfo.get_default_for_type("text/plain", False)
            if editor is None:
                send_notification("Edit hosts", "No default text editor is configured.")
                return
            try:
                editor.launch([Gio.File.new_for_path(str(CONFIG_PATH))], None)
            except GLib.Error as error:
                send_notification("Edit hosts", error.message)

        def on_reload_config(self, _item: Gtk.MenuItem) -> None:
            self.config = load_config()
            self.start_timers()
            self.poll()

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    TrayApp()
    Gtk.main()
    return 0


def main() -> int:
    if "--snapshot" in sys.argv:
        return snapshot_cli()
    if "--once" in sys.argv or "--dump" in sys.argv:
        return run_once_cli()
    return run_tray_app()


if __name__ == "__main__":
    sys.exit(main())
