"""Guard state machine (port of the proven openhop rules, stdlib only).

Rules:
  * a used-up /64 is skipped until OpenCode's daily reset (~01:05 UTC)
  * if the limit returns within REWALL seconds after a new IP, that IP was
    already used up -> rotate again after HUNT_GAP; after FAILED_MAX in a row
    pause for PAUSE seconds
  * normal gap between rotations is COOLDOWN seconds
"""
from __future__ import annotations

import calendar
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REWALL = 180
FAILED_MAX = 15
PAUSE = 180
COOLDOWN = 75
HUNT_GAP = 10
MAX_HOP_TRIES = 8
STUCK_LOOKBACK = 30 * 60
CONTINUE_MAX_AGE = 30 * 60


def default_state() -> Dict[str, Any]:
    return {
        "blacklist": [],
        "burnt_until": {},
        "offset": 0,
        "last_hop": 0,
        "last_ok_hop": 0,
        "hops": 0,
        "failed_hops": 0,
        "backoff_until": 0,
        "hop_counted": 0,
        "current": "",
        "usque_transport": "",
    }


def load_state(path: Path) -> Dict[str, Any]:
    d: Dict[str, Any] = {}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            d = raw
    except (OSError, ValueError):
        d = {}
    out = default_state()
    out.update(d)
    if not isinstance(out.get("burnt_until"), dict):
        out["burnt_until"] = {}
    if not isinstance(out.get("blacklist"), list):
        out["blacklist"] = []
    for key in ("offset", "last_hop", "last_ok_hop", "hops", "failed_hops",
                "backoff_until", "hop_counted"):
        try:
            out[key] = int(out.get(key) or 0)
        except (TypeError, ValueError):
            out[key] = 0
    out["current"] = str(out.get("current") or "")
    out["usque_transport"] = str(out.get("usque_transport") or "")
    return out


def save_state(path: Path, state: Dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def m64(addr: str) -> str:
    parts = (addr or "").strip().lower().split(":")
    return ":".join(parts[:4])


def is_v6(addr: str) -> bool:
    return ":" in (addr or "")


def next_reset(now: float) -> int:
    """Next ~01:05 UTC: OpenCode's per-IP counters reset between 00:00 and 01:00 UTC."""
    t = time.gmtime(now)
    today = calendar.timegm((t.tm_year, t.tm_mon, t.tm_mday, 1, 5, 0, 0, 0, 0))
    return today if today > now else today + 86400


def burn(state: Dict[str, Any], addr: str, now: float) -> None:
    prefix = m64(addr)
    if not prefix or ":" not in prefix:
        return
    burnt = {k: v for k, v in state["burnt_until"].items() if float(v) > now}
    burnt[prefix] = next_reset(now)
    state["burnt_until"] = dict(list(burnt.items())[-200:])
    state["blacklist"] = list(state["burnt_until"].keys())


def burnt(state: Dict[str, Any], addr: str, now: float) -> bool:
    return float(state["burnt_until"].get(m64(addr), 0) or 0) > now


def recycle(state: Dict[str, Any]) -> None:
    """Every address came back used up: forget the one that resets first."""
    if state["burnt_until"]:
        oldest = min(state["burnt_until"], key=lambda k: state["burnt_until"][k])
        state["burnt_until"].pop(oldest, None)
        state["blacklist"] = list(state["burnt_until"].keys())


def note_wall(state: Dict[str, Any], now: float) -> Tuple[str, List[str]]:
    """Return ('pause'|'hunt'|'normal', log messages)."""
    msgs: List[str] = []
    if state["backoff_until"] and now >= state["backoff_until"]:
        state["backoff_until"] = 0
        state["failed_hops"] = 0
        msgs.append("rotation pause is over, trying again")
    if now < state["backoff_until"]:
        return "pause", msgs
    last = int(state["last_ok_hop"] or 0)
    if last and now - last <= REWALL:
        if state["hop_counted"] != last:
            state["hop_counted"] = last
            state["failed_hops"] += 1
            msgs.append(
                f"limit came back {int(now - last)}s after the last IP change "
                f"(failed attempt {state['failed_hops']} of {FAILED_MAX})"
            )
    elif last:
        state["failed_hops"] = 0
    if state["failed_hops"] >= FAILED_MAX:
        state["backoff_until"] = now + PAUSE
        msgs.append(
            f"pausing for {PAUSE // 60} min: the last {FAILED_MAX} new addresses were "
            "already used up by other people (WARP's shared addresses are busy right now)"
        )
        return "pause", msgs
    return ("hunt" if state["failed_hops"] > 0 else "normal"), msgs


def hopped(state: Dict[str, Any], addr: str, now: float) -> int:
    state["last_hop"] = now
    state["last_ok_hop"] = now
    state["current"] = addr
    state["hops"] = int(state["hops"]) + 1
    return state["hops"]


def failed(state: Dict[str, Any], now: float) -> None:
    state["last_hop"] = now


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=3.0)


def stuck(db_path: Path, now: Optional[float] = None, max_age: float = STUCK_LOOKBACK) -> List[str]:
    """Chats whose latest idle message is the free-limit error from the last max_age seconds."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return []
    now = time.time() if now is None else now
    since = (now - max_age) * 1000
    try:
        con = _connect_ro(db_path)
        try:
            rows = con.execute(
                "SELECT m.session_id, m.data FROM session_message m JOIN ("
                "  SELECT session_id, MAX(seq) AS s FROM session_message WHERE session_id IN ("
                "    SELECT DISTINCT session_id FROM session_message WHERE type = 'idle' AND time_created >= ?"
                "  ) GROUP BY session_id"
                ") last ON m.session_id = last.session_id AND m.seq = last.s"
                " WHERE m.type = 'idle' AND m.time_created >= ?", (since, since)).fetchall()
        finally:
            con.close()
    except (sqlite3.Error, OSError, ValueError):
        return []
    return [str(s) for s, data in rows if s and "provider.free-limit" in str(data or "")]


def session_dirs(db_path: Path, sids: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    db_path = Path(db_path)
    if not db_path.is_file() or not sids:
        return out
    try:
        con = _connect_ro(db_path)
        try:
            for sid in sids:
                row = con.execute("SELECT directory FROM session_v2 WHERE id = ?", (sid,)).fetchone()
                if row and row[0] and os.path.isdir(str(row[0])):
                    out[sid] = str(row[0])
        finally:
            con.close()
    except (sqlite3.Error, OSError, ValueError):
        pass
    return out


def clear_drafts(db_path: Path) -> None:
    """Clear only client-side free-limit locks in a CLI drafts database."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return
    try:
        con = sqlite3.connect(str(db_path), timeout=3.0)
        try:
            con.execute(
                "DELETE FROM state WHERE key IN ('free-limit', 'go-upsell') "
                "OR key LIKE '%free%limit%' OR key LIKE '%quota%exceeded%' "
                "OR key LIKE '%upsell%'"
            )
            con.commit()
        finally:
            con.close()
    except sqlite3.Error:
        pass
