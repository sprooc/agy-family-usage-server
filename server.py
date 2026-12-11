#!/usr/bin/env python3
"""
Zero-dependency leaderboard backend for agy usage.
Python 3.12 standard library only: ThreadingHTTPServer + sqlite3 (WAL mode).

Endpoints (all under BOARD_BASE_PATH, API endpoints require `Authorization: Bearer <token>`):
  GET  /                 dashboard (index.html)
  GET  /healthz          liveness probe
  GET  /api/models       model catalog (hot-reloaded from models_catalog.json)
  GET  /api/board        rankings, time series, hour-of-day stats, quota snapshots
                         query: range=today|7d|30d|90d or from=YYYY-MM-DD&to=YYYY-MM-DD, gran=1h|5h|1d
  POST /api/report       per-device daily (+ hourly) usage; each reported day replaces that device's day
  POST /api/quota        weekly / 5h quota snapshot from a member's client
"""

import bisect
import datetime
import hmac
import json
import os
import re
import sqlite3
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
SHANGHAI_OFFSET_MS = 8 * 3600 * 1000
HOUR_MS = 3600 * 1000
DAY_MS = 24 * HOUR_MS
MAX_BODY_BYTES = 512 * 1024
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HOUR_RE = re.compile(r"^(?:[01]\d|2[0-3])$")
DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")
WINDOW_RE = re.compile(r"^[a-z0-9_-]{1,16}$")

RANGE_DAYS = {"today": 1, "7d": 7, "30d": 30, "90d": 90}
MAX_RANGE_DAYS = 366
GRAN_MS = {"1h": HOUR_MS, "5h": 5 * HOUR_MS, "1d": DAY_MS}
QUOTA_LOOKBACK_MS = 8 * DAY_MS
QUOTA_RETENTION_MS = 60 * DAY_MS

BIND_HOST = os.environ.get("BOARD_BIND_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("BOARD_PORT", "18787"))
DB_PATH = os.environ.get("BOARD_DB_PATH", "/opt/agy-family-board/data/board.db")
MODELS_PATH = os.environ.get("BOARD_MODELS_PATH", "/opt/agy-family-board/models_catalog.json")
INDEX_PATH = os.environ.get(
    "BOARD_INDEX_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
)
SHARED_TOKEN = os.environ.get("BOARD_SHARED_TOKEN", "").strip()
BASE_PATH = os.environ.get("BOARD_BASE_PATH", "/agy-board").rstrip("/")

DB_WRITE_LOCK = threading.Lock()
CATALOG_LOCK = threading.Lock()
_catalog_cache = {"mtime": -1.0, "data": {"version": "default", "enum_aliases": {}, "models": {}}}


# ---------------------------------------------------------------------------
# Model catalog & pricing
# ---------------------------------------------------------------------------


def load_models_catalog():
    with CATALOG_LOCK:
        try:
            st = os.stat(MODELS_PATH)
            if st.st_mtime != _catalog_cache["mtime"]:
                with open(MODELS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    _catalog_cache["data"] = {
                        "version": str(data.get("version", "custom")),
                        "enum_aliases": dict(data.get("enum_aliases") or {}),
                        "models": dict(data.get("models") or {}),
                        "quota_groups": list(data.get("quota_groups") or []),
                        "legacy_aliases": list(data.get("legacy_aliases") or []),
                    }
                    _catalog_cache["mtime"] = st.st_mtime
        except FileNotFoundError:
            pass
        except Exception as exc:
            print(f"[warn] failed reloading models_catalog.json: {exc}", file=sys.stderr)
        return _catalog_cache["data"]


def version_tuple(version: str):
    """'1.2.0' -> (1, 2, 0); missing or malformed parts count as 0."""
    parts = []
    for piece in str(version or "").split(".")[:3]:
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts + [0] * (3 - len(parts)))


def legacy_alias(raw_model: str, client_version: str, catalog: dict) -> str:
    """Model key as reported by an old client whose model table named it wrongly (`legacy_aliases`)."""
    for rule in catalog.get("legacy_aliases") or []:
        before = rule.get("before_client_version")
        aliases = rule.get("aliases") or {}
        if before and raw_model in aliases and version_tuple(client_version) < version_tuple(before):
            return str(aliases[raw_model])
    return raw_model


def resolve_model_entry(raw_model: str, catalog: dict, client_version: str = ""):
    aliases = catalog.get("enum_aliases") or {}
    models = catalog.get("models") or {}

    canonical = legacy_alias(raw_model, client_version, catalog)
    if canonical in aliases:
        canonical = aliases[canonical]
    elif canonical.startswith("model-") and canonical[6:] in aliases:
        canonical = aliases[canonical[6:]]
    elif canonical.startswith("vertex-model-") and canonical[13:] in aliases:
        canonical = aliases[canonical[13:]]

    spec = models.get(canonical)
    if spec:
        return canonical, str(spec.get("display_name") or canonical), spec
    return canonical, canonical, None


def model_quota_group(canonical: str, catalog: dict) -> str | None:
    """Name of the `agy usage` quota group a model draws from, or None if unknown."""
    spec = (catalog.get("models") or {}).get(canonical) or {}
    if spec.get("quota_group"):
        return str(spec["quota_group"])
    provider = str(spec.get("provider") or "").lower()
    model_id = canonical.lower()
    for group in catalog.get("quota_groups") or []:
        if provider and provider in [str(p).lower() for p in group.get("providers") or []]:
            return str(group.get("name"))
    for group in catalog.get("quota_groups") or []:
        if any(model_id.startswith(str(p).lower()) for p in group.get("prefixes") or []):
            return str(group.get("name"))
    return None


def compute_usd(input_t: int, output_t: int, cache_t: int, thought_t: int, fallback_usd: float, spec: dict | None):
    if not spec:
        return round(float(fallback_usd or 0.0), 6)
    usd = (
        input_t * float(spec.get("input", 1.25))
        + output_t * float(spec.get("output", 10.0))
        + cache_t * float(spec.get("cache_read", 0.125))
        + thought_t * float(spec.get("thought", spec.get("output", 10.0)))
    ) / 1_000_000.0
    return round(usd, 6)


def row_client_version(row) -> str:
    return row["client_version"] if "client_version" in row.keys() else ""


def priced_row(row, catalog):
    """Returns (canonical_model, display_name, usd, in, out, cache, thought) for a usage row."""
    in_t = int(row["input_tokens"] or 0)
    out_t = int(row["output_tokens"] or 0)
    cache_t = int(row["cache_read_tokens"] or 0)
    think_t = int(row["thought_tokens"] or 0)
    canonical, display_name, spec = resolve_model_entry(row["model"], catalog, row_client_version(row))
    usd = compute_usd(in_t, out_t, cache_t, think_t, float(row["estimated_usd"] or 0.0), spec)
    return canonical, display_name, usd, in_t, out_t, cache_t, think_t


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

USAGE_COLUMNS = """
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    thought_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_usd REAL NOT NULL DEFAULT 0.0,
    client_version TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
"""


def open_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db():
    conn = open_db()
    try:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS daily_usage (
                member TEXT NOT NULL,
                device_hash TEXT NOT NULL,
                date TEXT NOT NULL,
                model TEXT NOT NULL,
                {USAGE_COLUMNS},
                PRIMARY KEY (member, device_hash, date, model)
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_usage_date ON daily_usage(date);")
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS hourly_usage (
                member TEXT NOT NULL,
                device_hash TEXT NOT NULL,
                date TEXT NOT NULL,
                hour INTEGER NOT NULL,
                model TEXT NOT NULL,
                {USAGE_COLUMNS},
                PRIMARY KEY (member, device_hash, date, hour, model)
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_hourly_usage_date ON hourly_usage(date);")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quota_snapshots (
                member TEXT NOT NULL,
                device_hash TEXT NOT NULL,
                ts_ms INTEGER NOT NULL,
                group_name TEXT NOT NULL,
                window TEXT NOT NULL,
                remaining_fraction REAL NOT NULL,
                reset_ms INTEGER,
                PRIMARY KEY (member, device_hash, ts_ms, group_name, window)
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_quota_ts ON quota_snapshots(ts_ms);")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Time helpers (all calendar logic is Asia/Shanghai)
# ---------------------------------------------------------------------------


def now_ms() -> int:
    return int(time.time() * 1000)


def date_start_ms(date_str: str) -> int:
    d = datetime.date.fromisoformat(date_str)
    return int(datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc).timestamp() * 1000) - SHANGHAI_OFFSET_MS


def floor_bucket(ms: int, gran_ms: int) -> int:
    return ((ms + SHANGHAI_OFFSET_MS) // gran_ms) * gran_ms - SHANGHAI_OFFSET_MS


def parse_iso_ms(value) -> int | None:
    if not value:
        return None
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def iso_from_ms(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.datetime.fromtimestamp(ms / 1000, tz=datetime.timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Auth & routing
# ---------------------------------------------------------------------------


def check_bearer_auth(headers) -> bool:
    if not SHARED_TOKEN:
        return False
    auth = headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    token = auth[7:].strip()
    return hmac.compare_digest(token.encode("utf-8"), SHARED_TOKEN.encode("utf-8"))


def normalize_route(raw_path: str) -> str:
    path = urlparse(raw_path).path or "/"
    if BASE_PATH and (path == BASE_PATH or path.startswith(BASE_PATH + "/")):
        path = path[len(BASE_PATH) :] or "/"
    return path


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def aggregate_rows(rows, catalog):
    """Per-member ranking; multiple devices of the same member are summed."""
    members = {}
    for row in rows:
        member = row["member"]
        m = members.get(member)
        if m is None:
            m = {
                "member": member,
                "total_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "thought_tokens": 0,
                "devices": set(),
                "last_updated_at": "",
                "models": {},
            }
            members[member] = m

        m["devices"].add(row["device_hash"])
        if row["updated_at"] and row["updated_at"] > m["last_updated_at"]:
            m["last_updated_at"] = row["updated_at"]

        canonical, display_name, usd, in_t, out_t, cache_t, think_t = priced_row(row, catalog)
        m["input_tokens"] += in_t
        m["output_tokens"] += out_t
        m["cache_read_tokens"] += cache_t
        m["thought_tokens"] += think_t
        m["total_usd"] = round(m["total_usd"] + usd, 6)

        mod = m["models"].get(canonical)
        if mod is None:
            mod = {
                "model": canonical,
                "display_name": display_name,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "thought_tokens": 0,
                "total_tokens": 0,
                "estimated_usd": 0.0,
            }
            m["models"][canonical] = mod
        mod["input_tokens"] += in_t
        mod["output_tokens"] += out_t
        mod["cache_read_tokens"] += cache_t
        mod["thought_tokens"] += think_t
        mod["total_tokens"] += in_t + out_t + cache_t + think_t
        mod["estimated_usd"] = round(mod["estimated_usd"] + usd, 6)

    ranking = []
    for m in members.values():
        sorted_models = sorted(m["models"].values(), key=lambda x: x["estimated_usd"], reverse=True)
        ranking.append(
            {
                "member": m["member"],
                "total_usd": round(m["total_usd"], 4),
                "total_tokens": m["input_tokens"] + m["output_tokens"] + m["cache_read_tokens"] + m["thought_tokens"],
                "input_tokens": m["input_tokens"],
                "output_tokens": m["output_tokens"],
                "cache_read_tokens": m["cache_read_tokens"],
                "thought_tokens": m["thought_tokens"],
                "device_count": len(m["devices"]),
                "last_updated_at": m["last_updated_at"],
                "models": sorted_models,
            }
        )
    ranking.sort(key=lambda x: (-x["total_usd"], x["member"].lower()))
    return ranking


def add_pair(target: dict, key: str, usd: float, tokens: int):
    cur = target.get(key)
    if cur is None:
        target[key] = [usd, tokens]
    else:
        cur[0] += usd
        cur[1] += tokens


def round_pairs(mapping: dict) -> dict:
    return {k: [round(v[0], 6), v[1]] for k, v in mapping.items()}


def build_usage_series(daily_rows, hourly_rows, catalog, range_start_ms, end_ms, gran):
    """Stacked-bar series: each bucket maps member/model -> [usd, tokens]."""
    gran_ms = GRAN_MS[gran]
    first = floor_bucket(range_start_ms, gran_ms) if gran != "1d" else range_start_ms
    starts = list(range(first, floor_bucket(end_ms, gran_ms) + 1, gran_ms))
    index = {t: i for i, t in enumerate(starts)}
    # "groups": quota group -> member -> [usd, tokens], so the chart can show one group's usage per member.
    buckets = [{"t": t, "members": {}, "models": {}, "groups": {}} for t in starts]

    def place(ms, row):
        t = floor_bucket(ms, gran_ms)
        i = index.get(t)
        if i is None:
            return
        canonical, _, usd, in_t, out_t, cache_t, think_t = priced_row(row, catalog)
        tokens = in_t + out_t + cache_t + think_t
        add_pair(buckets[i]["members"], row["member"], usd, tokens)
        add_pair(buckets[i]["models"], canonical, usd, tokens)
        group = model_quota_group(canonical, catalog) or ""
        add_pair(buckets[i]["groups"].setdefault(group, {}), row["member"], usd, tokens)

    if gran == "1d":
        for row in daily_rows:
            place(date_start_ms(row["date"]), row)
    else:
        for row in hourly_rows:
            place(date_start_ms(row["date"]) + int(row["hour"]) * HOUR_MS, row)

    for b in buckets:
        b["members"] = round_pairs(b["members"])
        b["models"] = round_pairs(b["models"])
        b["groups"] = {g: round_pairs(m) for g, m in b["groups"].items()}
    return {"gran": gran, "bucket_ms": gran_ms, "buckets": buckets}


def build_hour_of_day(hourly_rows, catalog):
    """member -> 24 x [usd, tokens] across the selected range."""
    out = {}
    for row in hourly_rows:
        _, _, usd, in_t, out_t, cache_t, think_t = priced_row(row, catalog)
        slots = out.setdefault(row["member"], [[0.0, 0] for _ in range(24)])
        slot = slots[int(row["hour"])]
        slot[0] += usd
        slot[1] += in_t + out_t + cache_t + think_t
    return {m: [[round(s[0], 6), s[1]] for s in slots] for m, slots in out.items()}


def load_quota_timelines(snapshot_rows):
    """(member, group, window) -> sorted list of (ts_ms, fraction, reset_ms); devices merged, latest wins."""
    timelines = {}
    for r in snapshot_rows:
        key = (r["member"], r["group_name"], r["window"])
        timelines.setdefault(key, {})[int(r["ts_ms"])] = (float(r["remaining_fraction"]), r["reset_ms"])
    return {k: sorted((ts, v[0], v[1]) for ts, v in pts.items()) for k, pts in timelines.items()}


def quota_value_at(timeline, at_ms):
    """Remaining fraction at `at_ms`, or None if unknown. A passed reset time means fully refreshed."""
    ts_list = [p[0] for p in timeline]
    i = bisect.bisect_right(ts_list, at_ms) - 1
    if i < 0:
        return None
    ts, fraction, reset_ms = timeline[i]
    if at_ms - ts > QUOTA_LOOKBACK_MS:
        return None
    if reset_ms is not None and reset_ms <= at_ms:
        return 1.0
    return fraction


def build_quota(snapshot_rows, bucket_starts, gran_ms, current_ms):
    timelines = load_quota_timelines(snapshot_rows)
    groups = sorted({g for (_, g, _) in timelines})
    members = sorted({m for (m, _, _) in timelines})

    # Weekly remaining line: average of members' remaining fraction at each bucket end
    # (equals "group total remaining / group total capacity").
    series = {}
    for g in groups:
        points = []
        for t in bucket_starts:
            at = min(t + gran_ms, current_ms)
            per_member = {}
            for m in members:
                tl = timelines.get((m, g, "weekly"))
                if tl:
                    v = quota_value_at(tl, at)
                    if v is not None:
                        per_member[m] = round(v, 4)
            if per_member:
                points.append(
                    {
                        "t": t,
                        "avg": round(sum(per_member.values()) / len(per_member), 4),
                        "n": len(per_member),
                        "members": per_member,
                    }
                )
            else:
                points.append({"t": t, "avg": None, "n": 0, "members": {}})
        series[g] = points

    # Current per-member snapshot (latest point of every group/window)
    current = {}
    for (m, g, w), tl in timelines.items():
        ts, fraction, reset_ms = tl[-1]
        if current_ms - ts > QUOTA_LOOKBACK_MS:
            continue
        refreshed = reset_ms is not None and reset_ms <= current_ms
        entry = current.setdefault(m, {"member": m, "collected_at": None, "groups": {}})
        if entry["collected_at"] is None or ts > entry["collected_at"]:
            entry["collected_at"] = ts
        entry["groups"].setdefault(g, []).append(
            {
                "window": w,
                "remaining_fraction": 1.0 if refreshed else round(fraction, 4),
                "reset_time": None if refreshed else iso_from_ms(reset_ms),
                "refreshed": refreshed,
            }
        )
    current_list = []
    for entry in current.values():
        current_list.append(
            {
                "member": entry["member"],
                "collected_at": iso_from_ms(entry["collected_at"]),
                "groups": [
                    {"name": g, "buckets": sorted(b, key=lambda x: (x["window"] != "weekly", x["window"]))}
                    for g, b in sorted(entry["groups"].items())
                ],
            }
        )
    current_list.sort(key=lambda x: x["member"].lower())
    return {"groups": groups, "series": series, "current": current_list}


def grans_for_span(span_days: int):
    """Allowed bucket sizes (and the default) for a range of `span_days` days; keeps bar counts sane."""
    if span_days <= 1:
        return ("1h", "5h"), "1h"
    if span_days <= 7:
        return ("1h", "5h", "1d"), "5h"
    if span_days <= 31:
        return ("5h", "1d"), "1d"
    return ("1d",), "1d"


def shanghai_today() -> datetime.date:
    return datetime.datetime.now(SHANGHAI_TZ).date()


def resolve_range(query: dict):
    """Returns (range_key, start_date, end_date) from `range=` or `from=`/`to=` (inclusive, Shanghai dates)."""
    today = shanghai_today()
    start_raw = (query.get("from") or [""])[0]
    end_raw = (query.get("to") or [""])[0]
    if DATE_RE.match(start_raw) and DATE_RE.match(end_raw):
        try:
            start = datetime.date.fromisoformat(start_raw)
            end = datetime.date.fromisoformat(end_raw)
        except ValueError:
            start = end = None
        if start and end:
            if start > end:
                start, end = end, start
            end = min(end, today)
            start = min(start, end)
            start = max(start, end - datetime.timedelta(days=MAX_RANGE_DAYS - 1))
            return "custom", start, end
    range_key = (query.get("range") or ["7d"])[0]
    if range_key not in RANGE_DAYS:
        range_key = "7d"
    return range_key, today - datetime.timedelta(days=RANGE_DAYS[range_key] - 1), today


def build_board(range_key: str, range_start: datetime.date, range_end: datetime.date, gran: str):
    catalog = load_models_catalog()
    current_ms = now_ms()
    today = shanghai_today()
    span_days = (range_end - range_start).days + 1
    allowed_grans, default_gran = grans_for_span(span_days)
    if gran not in allowed_grans:
        gran = default_gran
    week_start = today - datetime.timedelta(days=6)
    fetch_start = min(range_start, week_start).isoformat()
    today_str = today.isoformat()
    range_start_ms = date_start_ms(range_start.isoformat())
    range_end_ms = min(date_start_ms(range_end.isoformat()) + DAY_MS - 1, current_ms)
    range_end_str = range_end.isoformat()

    conn = open_db()
    try:
        daily_rows = conn.execute(
            """
            SELECT member, device_hash, date, model, input_tokens, output_tokens,
                   cache_read_tokens, thought_tokens, estimated_usd, updated_at, client_version
            FROM daily_usage WHERE date >= ? AND date <= ?
            """,
            (fetch_start, today_str),
        ).fetchall()
        hourly_rows = conn.execute(
            """
            SELECT member, date, hour, model, input_tokens, output_tokens,
                   cache_read_tokens, thought_tokens, estimated_usd, client_version
            FROM hourly_usage WHERE date >= ? AND date <= ?
            """,
            (range_start.isoformat(), range_end_str),
        ).fetchall()
        snapshot_rows = conn.execute(
            """
            SELECT member, ts_ms, group_name, window, remaining_fraction, reset_ms
            FROM quota_snapshots WHERE ts_ms >= ? AND ts_ms <= ?
            """,
            (range_start_ms - QUOTA_LOOKBACK_MS, current_ms),
        ).fetchall()
    finally:
        conn.close()

    range_start_str = range_start.isoformat()
    week_start_str = week_start.isoformat()
    range_daily = [r for r in daily_rows if range_start_str <= r["date"] <= range_end_str]
    week_daily = [r for r in daily_rows if r["date"] >= week_start_str]
    today_daily = [r for r in daily_rows if r["date"] == today_str]

    week_dates = [(week_start + datetime.timedelta(days=i)).isoformat() for i in range(7)]
    by_date = {d: {} for d in week_dates}
    for r in week_daily:
        _, _, usd, *_ = priced_row(r, catalog)
        by_date[r["date"]][r["member"]] = round(by_date[r["date"]].get(r["member"], 0.0) + usd, 4)
    daily_trend = [
        {"date": d, "total_usd": round(sum(by_date[d].values()), 4), "members": by_date[d]} for d in week_dates
    ]

    series = build_usage_series(range_daily, hourly_rows, catalog, range_start_ms, range_end_ms, gran)
    bucket_starts = [b["t"] for b in series["buckets"]]
    quota = build_quota(snapshot_rows, bucket_starts, series["bucket_ms"], current_ms)

    model_names = {}
    for r in daily_rows:
        canonical, display_name, _ = resolve_model_entry(r["model"], catalog, row_client_version(r))
        model_names[canonical] = display_name
    all_members = sorted({r["member"] for r in daily_rows} | {q["member"] for q in quota["current"]}, key=str.lower)

    return {
        "ok": True,
        "today": today_str,
        "range": range_key,
        "range_start": range_start_str,
        "range_end": range_end_str,
        "span_days": span_days,
        "week_start": week_start_str,
        "gran": gran,
        "allowed_grans": list(allowed_grans),
        "members": all_members,
        "model_names": model_names,
        "model_groups": {m: model_quota_group(m, catalog) for m in model_names},
        "quota_group_names": [str(g.get("name")) for g in catalog.get("quota_groups") or []],
        "range_ranking": aggregate_rows(range_daily, catalog),
        "today_ranking": aggregate_rows(today_daily, catalog),
        "week_ranking": aggregate_rows(week_daily, catalog),
        "daily_trend": daily_trend,
        "series": series,
        "hour_of_day": build_hour_of_day(hourly_rows, catalog),
        "quota": quota,
        "catalog_version": catalog.get("version", ""),
        "now_ms": current_ms,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Payload validation
# ---------------------------------------------------------------------------


def clean_stats(stats) -> tuple | None:
    if not isinstance(stats, dict):
        return None
    try:
        return (
            max(0, int(stats.get("input_tokens") or 0)),
            max(0, int(stats.get("output_tokens") or 0)),
            max(0, int(stats.get("cache_read_tokens") or 0)),
            max(0, int(stats.get("thought_tokens") or 0)),
            max(0.0, float(stats.get("estimated_usd") or 0.0)),
        )
    except (TypeError, ValueError):
        return None


def iter_model_stats(models_map):
    if not isinstance(models_map, dict):
        return
    for model_name, stats in models_map.items():
        key = str(model_name or "").strip()[:80]
        values = clean_stats(stats)
        if key and values is not None:
            yield key, values


def validate_identity(payload):
    member = str(payload.get("member") or "").strip()
    device_hash = str(payload.get("device_hash") or "").strip()
    if not member or len(member) > 64:
        return None, None, "invalid_member"
    if not DEVICE_RE.match(device_hash):
        return None, None, "invalid_device_hash"
    return member, device_hash, None


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


class BoardHandler(BaseHTTPRequestHandler):
    server_version = "AgyBoard/1.1"

    def log_message(self, fmt, *args):
        # Compact access log; never logs headers (Authorization)
        sys.stdout.write(f"[http] {self.address_string()} - {fmt % args}\n")
        sys.stdout.flush()

    def send_bytes(self, status: int, body: bytes, content_type: str, cache: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_bytes(status, body, "application/json; charset=utf-8", "no-store")

    def unauthorized(self):
        self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})

    def read_json_body(self):
        try:
            content_len = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"})
            return None
        if content_len <= 0:
            self.send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "empty_body"})
            return None
        if content_len > MAX_BODY_BYTES:
            self.send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "payload_too_large"})
            return None
        try:
            payload = json.loads(self.rfile.read(content_len).decode("utf-8"))
        except Exception:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json"})
            return None
        if not isinstance(payload, dict):
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_payload"})
            return None
        return payload

    def run_write(self, fn):
        with DB_WRITE_LOCK:
            conn = open_db()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                fn(conn)
                conn.execute("COMMIT;")
                return True
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                print(f"[error] write failed: {exc}", file=sys.stderr)
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "write_failed"})
                return False
            finally:
                conn.close()

    # -- GET ---------------------------------------------------------------

    def do_GET(self):
        route = normalize_route(self.path)

        if route == "/healthz":
            self.send_json(HTTPStatus.OK, {"ok": True})
            return

        if route in ("/", "/index.html"):
            try:
                with open(INDEX_PATH, "rb") as f:
                    self.send_bytes(HTTPStatus.OK, f.read(), "text/html; charset=utf-8", "no-cache")
            except FileNotFoundError:
                self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "index_not_found"})
            return

        if route == "/api/models":
            if not check_bearer_auth(self.headers):
                self.unauthorized()
                return
            self.send_json(HTTPStatus.OK, load_models_catalog())
            return

        if route == "/api/board":
            if not check_bearer_auth(self.headers):
                self.unauthorized()
                return
            query = parse_qs(urlparse(self.path).query)
            range_key, start, end = resolve_range(query)
            gran = (query.get("gran") or [""])[0]
            self.send_json(HTTPStatus.OK, build_board(range_key, start, end, gran))
            return

        self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

    # -- POST --------------------------------------------------------------

    def do_POST(self):
        route = normalize_route(self.path)
        if route not in ("/api/report", "/api/quota"):
            self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})
            return
        if not check_bearer_auth(self.headers):
            self.unauthorized()
            return
        payload = self.read_json_body()
        if payload is None:
            return
        if route == "/api/report":
            self.handle_report(payload)
        else:
            self.handle_quota(payload)

    def handle_report(self, payload):
        member, device_hash, err = validate_identity(payload)
        if err:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err})
            return
        days = payload.get("days")
        client_version = str(payload.get("client_version") or "")[:32]
        updated_at = str(payload.get("updated_at") or datetime.datetime.now(datetime.timezone.utc).isoformat())[:64]
        if not isinstance(days, list) or len(days) == 0 or len(days) > 90:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_days"})
            return

        # Each day in a report is the device's full snapshot for that date: it replaces whatever
        # the device sent before (so corrections and now-empty days are applied, not merged).
        daily_rows, hourly_rows, accepted_dates, replace_hourly = [], [], [], []
        for day_item in days:
            if not isinstance(day_item, dict):
                continue
            date_str = str(day_item.get("date") or "").strip()
            if not DATE_RE.match(date_str):
                continue
            has_hours = isinstance(day_item.get("hours"), dict)
            hours_map = day_item.get("hours") if has_hours else {}
            day_totals = dict(iter_model_stats(day_item.get("models")))

            hour_items = []
            for hour_key, models_map in hours_map.items():
                hour_str = str(hour_key).zfill(2)
                if not HOUR_RE.match(hour_str):
                    continue
                for model_key, values in iter_model_stats(models_map):
                    hour_items.append((int(hour_str), model_key, values))

            # Clients that only send hours still get correct daily totals.
            if not day_totals and hour_items:
                for _, model_key, values in hour_items:
                    prev = day_totals.get(model_key, (0, 0, 0, 0, 0.0))
                    day_totals[model_key] = tuple(a + b for a, b in zip(prev, values))
            if not day_totals and not (isinstance(day_item.get("models"), dict) or has_hours):
                continue

            accepted_dates.append(date_str)
            if has_hours:
                replace_hourly.append(date_str)
            for model_key, values in day_totals.items():
                daily_rows.append((member, device_hash, date_str, model_key, *values, client_version, updated_at))
            for hour, model_key, values in hour_items:
                hourly_rows.append((member, device_hash, date_str, hour, model_key, *values, client_version, updated_at))

        if not accepted_dates:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "no_valid_usage_rows"})
            return

        update_clause = """
            input_tokens = excluded.input_tokens,
            output_tokens = excluded.output_tokens,
            cache_read_tokens = excluded.cache_read_tokens,
            thought_tokens = excluded.thought_tokens,
            estimated_usd = excluded.estimated_usd,
            client_version = excluded.client_version,
            updated_at = excluded.updated_at
        """

        def write(conn):
            # Legacy clients (no "hours") never wrote hourly rows, so only replace those when sent.
            conn.executemany(
                "DELETE FROM daily_usage WHERE member = ? AND device_hash = ? AND date = ?",
                [(member, device_hash, d) for d in set(accepted_dates)],
            )
            conn.executemany(
                "DELETE FROM hourly_usage WHERE member = ? AND device_hash = ? AND date = ?",
                [(member, device_hash, d) for d in set(replace_hourly)],
            )
            conn.executemany(
                f"""
                INSERT INTO daily_usage (
                    member, device_hash, date, model,
                    input_tokens, output_tokens, cache_read_tokens, thought_tokens,
                    estimated_usd, client_version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(member, device_hash, date, model) DO UPDATE SET {update_clause};
                """,
                daily_rows,
            )
            if hourly_rows:
                conn.executemany(
                    f"""
                    INSERT INTO hourly_usage (
                        member, device_hash, date, hour, model,
                        input_tokens, output_tokens, cache_read_tokens, thought_tokens,
                        estimated_usd, client_version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(member, device_hash, date, hour, model) DO UPDATE SET {update_clause};
                    """,
                    hourly_rows,
                )

        if not self.run_write(write):
            return
        self.send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "accepted_dates": sorted(set(accepted_dates)),
                "upserted_rows": len(daily_rows),
                "upserted_hourly_rows": len(hourly_rows),
            },
        )

    def handle_quota(self, payload):
        member, device_hash, err = validate_identity(payload)
        if err:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err})
            return
        current_ms = now_ms()
        ts_ms = parse_iso_ms(payload.get("collected_at")) or current_ms
        if ts_ms > current_ms + 10 * 60 * 1000 or ts_ms < current_ms - QUOTA_LOOKBACK_MS:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_collected_at"})
            return
        ts_ms = min(ts_ms, current_ms)

        groups = payload.get("groups")
        if not isinstance(groups, list) or not groups or len(groups) > 12:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_groups"})
            return

        rows = []
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("buckets"), list):
                continue
            name = re.sub(r"[\x00-\x1f]", " ", str(g.get("name") or "")).strip()[:64]
            if not name:
                continue
            for b in g["buckets"][:8]:
                if not isinstance(b, dict):
                    continue
                window = str(b.get("window") or "").strip().lower()
                if not WINDOW_RE.match(window):
                    continue
                try:
                    fraction = float(b.get("remaining_fraction"))
                except (TypeError, ValueError):
                    continue
                if not (0.0 <= fraction <= 1.0):
                    continue
                rows.append((member, device_hash, ts_ms, name, window, fraction, parse_iso_ms(b.get("reset_time"))))

        if not rows:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "no_valid_buckets"})
            return

        def write(conn):
            conn.executemany(
                """
                INSERT OR REPLACE INTO quota_snapshots
                    (member, device_hash, ts_ms, group_name, window, remaining_fraction, reset_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.execute("DELETE FROM quota_snapshots WHERE ts_ms < ?", (current_ms - QUOTA_RETENTION_MS,))

        if not self.run_write(write):
            return
        self.send_json(HTTPStatus.OK, {"ok": True, "stored_buckets": len(rows)})


def main():
    if not SHARED_TOKEN:
        print("[error] BOARD_SHARED_TOKEN must be set", file=sys.stderr)
        sys.exit(1)
    init_db()
    load_models_catalog()
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), BoardHandler)
    print(f"agy usage board listening on http://{BIND_HOST}:{BIND_PORT}{BASE_PATH}/ (db={DB_PATH})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
