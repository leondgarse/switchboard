#!/bin/sh
# Claude Code and Antigravity (agy) status line hook for switchboard-menubar.
# Claude Code pipes session JSON (with rate_limits) or AGY pipes session JSON (with quota).
# We save it for the menu bar app and print a short status line.
dir="$HOME/.cache/switchboard/menubar"
mkdir -p "$dir"
json=$(cat)
# Concurrent sessions may redraw stale or partial data. Merge under a lock
# and replace the file atomically so readers always see a complete snapshot.
save_usage() {
  if ! command -v python3 >/dev/null 2>&1; then
    printf '%s' "$json" > "$1.$$.tmp" && mv "$1.$$.tmp" "$1"
    return
  fi
  printf '%s' "$json" | python3 -c '
import datetime, fcntl, json, os, sys, time
path, field = sys.argv[1:]
incoming = json.load(sys.stdin).get(field)
if not isinstance(incoming, dict):
    sys.exit(0)

def reading(w):
    if not isinstance(w, dict):
        return None
    if field == "rate_limits":
        pct, reset = w.get("used_percentage"), w.get("resets_at")
        if not isinstance(pct, (int, float)) or not 0 <= pct <= 100:
            return None
        if not isinstance(reset, (int, float)) or reset <= now:
            return None
        return pct, reset
    remaining = w.get("remaining_fraction")
    if not isinstance(remaining, (int, float)) or not 0 <= remaining <= 1:
        return None
    reset = w.get("reset_time")
    if reset is not None:
        try:
            reset = datetime.datetime.fromisoformat(reset.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError, OverflowError):
            return None
        if reset <= now:
            return None
    return 1 - remaining, reset

with open(path + ".lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        with open(path) as f:
            previous = json.load(f).get(field) or {}
            saved = os.fstat(f.fileno()).st_mtime
    except (OSError, ValueError):
        previous = {}
    now = time.time()
    merged = {}
    for key in previous.keys() | incoming.keys():
        old, new = previous.get(key), incoming.get(key)
        before, after = reading(old), reading(new)
        # Without a reset time we cannot assume usage only increases.
        if after and (not before or before[1] is None or after[0] >= before[0]):
            merged[key] = new
        elif before:
            merged[key] = old
            if before[1] is None:
                # Rewriting a different bucket must not renew undated readings.
                merged[key] = dict(old, observed_at=old.get("observed_at", saved))
    # An unchanged undated reading can become current again after a long idle period.
    refresh = any(k in incoming and "remaining_fraction" in w and not w.get("reset_time")
                  and now - saved >= (18000 if k.endswith("-5h") else 604800)
                  for k, w in merged.items()) if previous else False
    if merged and (merged != previous or refresh):
        with open(path + ".tmp", "w") as f:
            json.dump({field: merged}, f)
        os.replace(path + ".tmp", path)
' "$1" "$2"
}

case "$json" in
  *'"rate_limits"'*)
    save_usage "$dir/usage.json" rate_limits
    pct() {
      printf '%s' "$json" | tr -d '\n' | sed -n "s/.*\"$1\"[^}]*\"used_percentage\"[[:space:]]*:[[:space:]]*\([0-9.]*\).*/\1/p" | cut -d. -f1
    }
    h=$(pct five_hour); w=$(pct seven_day)
    out=""
    [ -n "$h" ] && out="5h ${h}%"
    [ -n "$w" ] && out="${out:+$out · }wk ${w}%"
    printf '%s' "$out"
    ;;
  *'"quota"'*)
    save_usage "$dir/agy-usage.json" quota
    if command -v python3 >/dev/null 2>&1; then
      printf '%s' "$json" | python3 -c '
import sys, json
try:
    d = json.load(sys.stdin).get("quota", {})
    def get_pct(k):
        v = d.get(k)
        if v and "remaining_fraction" in v:
            return max(0, min(100, int(round((1.0 - float(v["remaining_fraction"])) * 100))))
        return None
    parts = []
    g = get_pct("gemini-weekly") if get_pct("gemini-weekly") is not None else get_pct("gemini-5h")
    if g is not None: parts.append("gem %d%%" % g)
    a = get_pct("gemini-argon-wtu-weekly")
    if a is not None: parts.append("arg %d%%" % a)
    tp = get_pct("3p-weekly") if get_pct("3p-weekly") is not None else get_pct("3p-5h")
    if tp is not None: parts.append("3p %d%%" % tp)
    print(" · ".join(parts), end="")
except Exception:
    pass
'
    fi
    ;;
esac
