#!/usr/bin/env python3
"""Export a sanitized, publish-safe snapshot of the grok-bot-trader paper desk.

Reads ONLY the desk's paper-trading state files:
    <desk>/state/{account,scout,research,validated,portfolio,risk,execution,
                  heartbeats,supervisor,chief}.json
    <desk>/journal.csv
    <desk>/logs/events.jsonl
and optionally the JSON printed by ``gbt status --json``.

It never opens ``.env`` files, credentials, keys, the engine database, or caches,
and it builds the output from an explicit allow-list of fields, so unknown or
sensitive fields are dropped rather than copied. Every free-text string is
scrubbed of local file paths, process ids and anything that looks like a token.

Usage:
    python3 scripts/export_status.py
    python3 scripts/export_status.py --desk /path/to/.desk --output data/status.json
    python3 scripts/export_status.py --no-cli      # skip running ``gbt status --json``
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SITE_ROOT = HERE.parent
DEFAULT_DESK = Path("/workspace/grok-bot-trader/.desk")
DEFAULT_OUTPUT = SITE_ROOT / "data" / "status.json"

STATE_FILES = [
    "account", "scout", "research", "validated", "portfolio",
    "risk", "execution", "heartbeats", "supervisor", "chief",
]
AGENT_ORDER = ["scout", "research", "validate", "portfolio", "risk", "execute", "chief"]
# Friendly names and asset-class groups for known instruments. desk.yaml may
# override these per symbol (see read_desk_config); unknown symbols fall back to
# the raw ticker and the "Other" group.
GROUP_ORDER = ["Indexes", "Rates", "Metals", "Energy", "Grains", "FX", "Crypto", "Other"]
SYMBOL_INFO = {
    "ES=F": ("S&P 500", "Indexes"),
    "NQ=F": ("Nasdaq 100", "Indexes"),
    "YM=F": ("Dow Jones", "Indexes"),
    "RTY=F": ("Russell 2000", "Indexes"),
    "ZN=F": ("10Y Treasury", "Rates"),
    "ZB=F": ("30Y Treasury", "Rates"),
    "ZF=F": ("5Y Treasury", "Rates"),
    "ZT=F": ("2Y Treasury", "Rates"),
    "GC=F": ("Gold", "Metals"),
    "SI=F": ("Silver", "Metals"),
    "HG=F": ("Copper", "Metals"),
    "PL=F": ("Platinum", "Metals"),
    "CL=F": ("Crude Oil", "Energy"),
    "NG=F": ("Natural Gas", "Energy"),
    "RB=F": ("Gasoline", "Energy"),
    "HO=F": ("Heating Oil", "Energy"),
    "ZC=F": ("Corn", "Grains"),
    "ZS=F": ("Soybeans", "Grains"),
    "ZW=F": ("Wheat", "Grains"),
    "6E=F": ("Euro", "FX"),
    "6J=F": ("Japanese Yen", "FX"),
    "6B=F": ("British Pound", "FX"),
    "BTC-USD": ("Bitcoin", "Crypto"),
    "ETH-USD": ("Ether", "Crypto"),
    "SOL-USD": ("Solana", "Crypto"),
}
_GROUP_ALIASES = {
    "index": "Indexes", "indexes": "Indexes", "indices": "Indexes", "equity": "Indexes",
    "equities": "Indexes", "equity index": "Indexes", "equity indexes": "Indexes",
    "rate": "Rates", "rates": "Rates", "bonds": "Rates", "treasuries": "Rates", "treasury": "Rates",
    "metal": "Metals", "metals": "Metals", "energy": "Energy", "grain": "Grains", "grains": "Grains",
    "agriculture": "Grains", "ags": "Grains", "fx": "FX", "currency": "FX", "currencies": "FX",
    "forex": "FX", "crypto": "Crypto", "cryptocurrency": "Crypto", "other": "Other",
}
FLAT_EPS = 1e-6

AGENT_LABELS = {
    "scout": "Market Scout", "research": "Strategy Researcher", "validate": "Validator",
    "portfolio": "Portfolio Manager", "risk": "Risk Officer", "execute": "Execution Trader",
    "chief": "Chief of Staff",
}

# --------------------------------------------------------------------------- #
# Sanitizing helpers
# --------------------------------------------------------------------------- #
_PATH_RE = re.compile(
    r"(?:(?:/workspace|/home|/root|/tmp|/Users|/etc|/var|/opt)/[^\s'\"]*"
    r"|\.?desk[\w.-]*/[^\s'\"]*"
    r"|[\w./-]*\.(?:env|pem|key|db|sqlite|parquet|yaml|yml)\b)",
    re.IGNORECASE,
)
_PID_RE = re.compile(r"\s*\(?\bpid\s*[:=]?\s*\d+\)?", re.IGNORECASE)
_SECRET_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:xai-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}"
    r"|github_pat_[A-Za-z0-9_]{8,}|AKIA[0-9A-Z]{12,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_.-]{10,}"
    r"|(?:api[_-]?key|secret|token|password|passwd|bearer|authorization)\s*[:=]\s*\S+))",
    re.IGNORECASE,
)


def clean_text(value, max_len: int = 240):
    """Return a short, scrubbed string (or None)."""
    if value is None:
        return None
    s = str(value)
    s = _SECRET_RE.sub("[redacted]", s)
    s = _PATH_RE.sub("[path]", s)
    s = _PID_RE.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def num(value, digits=None):
    """Coerce to a finite float, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, digits) if digits is not None else f


def integer(value):
    f = num(value)
    return None if f is None else int(f)


def boolean(value):
    return value if isinstance(value, bool) else None


def iso_time(value):
    """Keep only timestamps that parse as ISO-8601; normalize to UTC 'Z'."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def symbol(value):
    s = clean_text(value, 20)
    if not s or not re.fullmatch(r"[A-Za-z0-9.\-^=]{1,20}", s):
        return None
    return s


def normalize_group(value):
    if not isinstance(value, str):
        return None
    return _GROUP_ALIASES.get(value.strip().lower())


def side_of(weight):
    """long / short / flat from the sign of a weight or quantity."""
    w = num(weight)
    if w is None:
        return None
    if w > FLAT_EPS:
        return "long"
    if w < -FLAT_EPS:
        return "short"
    return "flat"


def rule_present(value):
    return isinstance(value, str) and bool(value.strip())


def strategy_direction(item, specs_by_id):
    """long-only / short-only / both from which entry (or exit) rules exist."""
    item = as_dict(item)
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else None
    if spec is None:
        spec = specs_by_id.get(clean_text(item.get("id"), 16))
    if not isinstance(spec, dict):
        explicit = item.get("direction")
        if isinstance(explicit, str):
            e = explicit.strip().lower().replace("_", "-").replace("/", "-")
            if e in ("long", "long-only", "long only"):
                return "long-only"
            if e in ("short", "short-only", "short only"):
                return "short-only"
            if e in ("both", "long-short", "long-and-short"):
                return "both"
        return None
    has_long = rule_present(spec.get("entry_long")) or rule_present(spec.get("exit_long"))
    has_short = rule_present(spec.get("entry_short")) or rule_present(spec.get("exit_short"))
    if has_long and has_short:
        return "both"
    if has_short:
        return "short-only"
    if has_long:
        return "long-only"
    return None


def as_dict(value):
    return value if isinstance(value, dict) else {}


def as_list(value):
    return value if isinstance(value, list) else []


# --------------------------------------------------------------------------- #
# Readers (tolerant of missing / empty / corrupt files)
# --------------------------------------------------------------------------- #
def read_json(path: Path, notes: list, label: str):
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        notes.append(f"{label} not found")
        return {}
    except OSError:
        notes.append(f"{label} unreadable")
        return {}
    if not raw.strip():
        notes.append(f"{label} is empty")
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        notes.append(f"{label} is not valid JSON")
        return {}
    return data if isinstance(data, dict) else {}


def read_journal(path: Path, notes: list, limit: int):
    rows = []
    held = {}  # running signed quantity per symbol, to tell shorts/covers from buys/sells
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if not isinstance(row, dict):
                    continue
                sym_ = symbol(row.get("symbol"))
                side_ = (clean_text(row.get("side"), 8) or "").lower() or None
                qty_ = num(row.get("qty"), 6)
                action = side_
                if side_ in ("short", "cover", "sell_short", "buy_to_cover"):
                    action = {"sell_short": "short", "buy_to_cover": "cover"}.get(side_, side_)
                elif side_ in ("buy", "sell") and qty_ is not None and sym_:
                    before = held.get(sym_, 0.0)
                    if side_ == "sell":
                        # Selling from flat or from an existing short opens/adds a short.
                        action = "short" if before <= FLAT_EPS else "sell"
                    else:
                        # Buying while short covers (part of) the short.
                        action = "cover" if before < -FLAT_EPS else "buy"
                    held[sym_] = before + (abs(qty_) if side_ == "buy" else -abs(qty_))
                rows.append({
                    "action": action,
                    "time": iso_time(row.get("time")),
                    "symbol": symbol(row.get("symbol")),
                    "side": clean_text(row.get("side"), 8),
                    "qty": num(row.get("qty"), 6),
                    "price": num(row.get("price"), 4),
                    "notional": num(row.get("notional"), 2),
                    "fee": num(row.get("fee"), 2),
                    "slippage_bps": num(row.get("slippage_bps"), 2),
                    "reason": clean_text(row.get("reason"), 120),
                    "broker": clean_text(row.get("broker"), 20),
                })
    except FileNotFoundError:
        notes.append("journal.csv not found (no fills recorded yet)")
        return [], 0
    except OSError:
        notes.append("journal.csv unreadable")
        return [], 0
    return list(reversed(rows[-limit:])), len(rows)


def read_events(path: Path, notes: list, limit: int):
    events = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        notes.append("events log not found")
        return [], 0
    except OSError:
        notes.append("events log unreadable")
        return [], 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        events.append({
            "at": iso_time(ev.get("at")),
            "agent": clean_text(ev.get("agent"), 24),
            "kind": clean_text(ev.get("kind"), 32),
            "message": clean_text(ev.get("message"), 240),
        })
    return list(reversed(events[-limit:])), len(events)


def read_desk_config(project: Path):
    """Pull only non-sensitive desk settings (model, universe, limits) from desk.yaml."""
    cfg = {"model": None, "provider": None, "universe": [], "broker": None,
           "starting_cash": None, "limits": {}, "symbol_meta": {}, "allow_short": None}
    try:
        text = (project / "desk.yaml").read_text(encoding="utf-8")
    except OSError:
        return cfg
    data = None
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(text)
    except Exception:
        data = None
    if not isinstance(data, dict):
        data = {}
        section = None
        for line in text.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith(" ") and line.rstrip().endswith(":"):
                section = line.strip()[:-1]
                data.setdefault(section, {})
                continue
            m = re.match(r"^\s*([\w_]+):\s*(.*)$", line)
            if m and section:
                val = m.group(2).split("#")[0].strip().strip("'\"")
                if val.startswith("[") and val.endswith("]"):
                    val = [v.strip().strip("'\"") for v in val[1:-1].split(",") if v.strip()]
                if m.group(1) == "symbols" and val == "":
                    val = []  # block list follows on the next lines
                data[section][m.group(1)] = val
            elif section and line.strip().startswith("- "):
                cur = data[section].setdefault("symbols", [])
                if isinstance(cur, list):
                    cur.append(line.strip()[2:].strip().strip("'\""))
    research = as_dict(data.get("research"))
    markets = as_dict(data.get("markets"))
    execution = as_dict(data.get("execution"))
    cfg["model"] = clean_text(research.get("model"), 40)
    cfg["provider"] = clean_text(research.get("provider"), 20)
    universe, meta = [], {}
    for x in as_list(markets.get("symbols")):
        if isinstance(x, dict):
            s = symbol(x.get("symbol") or x.get("ticker"))
            if not s:
                continue
            m = {}
            nm = clean_text(x.get("name") or x.get("label"), 40)
            grp = normalize_group(x.get("asset_class") or x.get("group") or x.get("class"))
            if nm:
                m["name"] = nm
            if grp:
                m["group"] = grp
            meta[s] = m
        else:
            s = symbol(x)
            if not s:
                continue
        if s not in universe:
            universe.append(s)
    # Optional per-symbol metadata maps, if a future desk.yaml adds them.
    for key in ("names", "asset_classes", "groups"):
        for src_map in (markets.get(key), data.get(key)):
            for k, v in as_dict(src_map).items():
                s = symbol(k)
                if not s:
                    continue
                if key == "names":
                    nm = clean_text(v, 40)
                    if nm:
                        meta.setdefault(s, {})["name"] = nm
                else:
                    grp = normalize_group(v)
                    if grp:
                        meta.setdefault(s, {})["group"] = grp
    cfg["universe"] = universe
    cfg["symbol_meta"] = meta
    allow_short = as_dict(data.get("portfolio")).get("allow_short")
    if isinstance(allow_short, str):  # fallback YAML parser keeps scalars as strings
        allow_short = {"true": True, "false": False}.get(allow_short.strip().lower())
    cfg["allow_short"] = boolean(allow_short)
    cfg["broker"] = clean_text(execution.get("broker"), 20)
    cfg["starting_cash"] = num(execution.get("starting_cash"), 2)
    limits = {}
    for sec, keys in (("risk", ["max_gross", "daily_loss_halt", "max_drawdown", "max_data_age_hours"]),
                      ("portfolio", ["vol_target", "max_strategy_weight", "max_symbol_weight", "corr_cap"])):
        for k in keys:
            v = num(as_dict(data.get(sec)).get(k), 4)
            if v is not None:
                limits[k] = v
    cfg["limits"] = limits
    return cfg


def run_status_cli(project: Path, notes: list):
    """Run ``gbt status --json`` read-only; returns the parsed dict or {}."""
    gbt = project / ".venv" / "bin" / "gbt"
    cmd = [str(gbt)] if gbt.exists() else ["gbt"]
    try:
        proc = subprocess.run(cmd + ["status", "--json"], cwd=str(project), capture_output=True,
                              text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        notes.append("gbt status --json could not be run")
        return {}
    if proc.returncode != 0:
        notes.append("gbt status --json exited with an error")
        return {}
    out = proc.stdout
    start = out.find("{")
    try:
        data = json.loads(out[start:]) if start >= 0 else {}
    except json.JSONDecodeError:
        notes.append("gbt status --json output was not valid JSON")
        return {}
    return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- #
# Snapshot assembly
# --------------------------------------------------------------------------- #
def weight_map(value):
    out = {}
    for k, v in as_dict(value).items():
        s, w = symbol(k), num(v, 4)
        if s is not None and w is not None:
            out[s] = w
    return out


def strategy_summary(item):
    item = as_dict(item)
    checks = as_dict(item.get("checks"))
    trades = item.get("trades")
    if trades is None:
        trades = as_dict(checks.get("trades")).get("value")
    failed = [clean_text(k, 32) for k, c in checks.items() if isinstance(c, dict) and c.get("pass") is False]
    return {
        "id": clean_text(item.get("id"), 16),
        "symbol": symbol(item.get("symbol")),
        "name": clean_text(item.get("name"), 120),
        "agent": clean_text(item.get("agent"), 40),
        "thesis": clean_text(item.get("thesis"), 240),
        "sharpe_is": num(item.get("sharpe_is"), 3),
        "sharpe_oos": num(item.get("sharpe_oos"), 3),
        "dsr": num(item.get("dsr"), 3),
        "trades": integer(trades),
        "score": num(item.get("score"), 3),
        "weight": num(item.get("weight"), 4),
        "signal": num(item.get("signal"), 4),
        "failed_checks": failed,
        "reason": clean_text(item.get("reason") or item.get("reject_reason"), 160),
    }


def build(desk: Path, project: Path, use_cli: bool, fills_limit: int, events_limit: int):
    notes: list = []
    st = {name: read_json(desk / "state" / f"{name}.json", notes, f"state/{name}.json")
          for name in STATE_FILES}
    fills, fills_total = read_journal(desk / "journal.csv", notes, fills_limit)
    events, events_total = read_events(desk / "logs" / "events.jsonl", notes, events_limit)
    cfg = read_desk_config(project)
    cli = run_status_cli(project, notes) if use_cli else {}
    if cli:
        # Ignore CLI output that belongs to a different desk (e.g. exporting a demo desk).
        cli_eq = num(cli.get("equity"), 2)
        own_eq = num(st["execution"].get("equity"), 2)
        if own_eq is None:
            own_eq = num(st["risk"].get("equity"), 2)
        if cli_eq is not None and own_eq is not None and abs(cli_eq - own_eq) > 0.01:
            notes.append("gbt status --json describes a different desk; ignored")
            cli = {}

    account, risk, execution = st["account"], st["risk"], st["execution"]

    # ---- account / KPIs -------------------------------------------------- #
    starting = num(account.get("starting_cash"), 2)
    if starting is None:
        starting = cfg["starting_cash"]
    cash = num(account.get("cash"), 2)
    # Prefer the desk's own state files; the CLI only fills gaps (and only when it
    # describes this same desk, see cli_matches below).
    equity = num(execution.get("equity"), 2)
    if equity is None:
        equity = num(risk.get("equity"), 2)
    if equity is None:
        equity = num(risk.get("equity"), 2)

    positions = []
    pos_value = 0.0
    net_value = 0.0
    for sym, p in as_dict(account.get("positions")).items():
        s = symbol(sym)
        if s is None:
            continue
        p = as_dict(p) if isinstance(p, dict) else {"qty": p}
        qty, last, avg = num(p.get("qty"), 6), num(p.get("last"), 4), num(p.get("avg_price"), 4)
        mv = qty * last if qty is not None and last is not None else None
        if mv is not None:
            pos_value += abs(mv)
            net_value += mv
        upnl = (last - avg) * qty if None not in (qty, last, avg) else None
        positions.append({"symbol": s, "qty": qty, "avg_price": avg, "last": last,
                          "market_value": num(mv, 2), "unrealized_pnl": num(upnl, 2),
                          "side": side_of(qty if qty is not None else mv)})
    if equity is None and cash is not None:
        equity = round(cash + sum((p["market_value"] or 0) for p in positions), 2)
    for p in positions:
        p["weight"] = num(p["market_value"] / equity, 4) if p["market_value"] is not None and equity else None

    history = []
    for h in as_list(account.get("equity_history")):
        h = as_dict(h)
        at, eq = iso_time(h.get("at")), num(h.get("equity"), 2)
        if at and eq is not None:
            history.append({"at": at, "equity": eq})
    history = history[-365:]
    if equity is None and history:
        equity = history[-1]["equity"]

    peak = num(risk.get("peak"), 2)
    if peak is None and history:
        peak = max(h["equity"] for h in history)
    drawdown = num(cli.get("drawdown"), 4)
    if drawdown is None:
        drawdown = num(risk.get("drawdown"), 4)
    if drawdown is None and equity is not None and peak:
        drawdown = round(max(0.0, 1 - equity / peak), 4)

    pnl = round(equity - starting, 2) if equity is not None and starting is not None else None
    pnl_pct = round(pnl / starting, 6) if pnl is not None and starting else None
    gross = round(pos_value / equity, 4) if equity else (0.0 if not positions else None)
    net = round(net_value / equity, 4) if equity else (0.0 if not positions else None)

    # ---- scout / regimes -------------------------------------------------- #
    scout = st["scout"]
    markets = []
    for m in as_list(scout.get("markets")):
        m = as_dict(m)
        row = {}
        for k in ("symbol", "price", "last_bar", "trend", "vol_regime", "ann_vol",
                  "vol_percentile", "hurst", "character", "mispricing_z", "rsi_14",
                  "ret_1w", "ret_1m"):
            if k == "symbol":
                row[k] = symbol(m.get(k))
            elif k == "last_bar":
                row[k] = iso_time(m.get(k))
            elif k in ("trend", "vol_regime", "character"):
                row[k] = clean_text(m.get(k), 80)
            else:
                row[k] = num(m.get(k), 4)
        markets.append(row)
    universe = cfg["universe"] or [m["symbol"] for m in markets if m["symbol"]]
    changes = []
    for c in as_list(scout.get("changes")):
        if isinstance(c, dict):
            msg = c.get("message") or c.get("change") or ", ".join(
                f"{k}: {v}" for k, v in c.items() if k in ("from", "to", "field"))
            changes.append({"symbol": symbol(c.get("symbol")), "message": clean_text(msg, 160)})
        else:
            changes.append({"symbol": None, "message": clean_text(c, 160)})

    # ---- portfolio & risk ------------------------------------------------- #
    research, validated = st["research"], st["validated"]
    specs_by_id = {}
    for src_rows in (research.get("candidates"), validated.get("approved"), validated.get("rejected")):
        for c in as_list(src_rows):
            c = as_dict(c)
            cid = clean_text(c.get("id"), 16)
            if cid and isinstance(c.get("spec"), dict) and cid not in specs_by_id:
                specs_by_id[cid] = c["spec"]

    portfolio = st["portfolio"]
    targets = weight_map(portfolio.get("targets"))
    current = weight_map(risk.get("current"))
    requested = weight_map(risk.get("requested"))
    approved = weight_map(risk.get("approved"))
    syms = list(dict.fromkeys(universe + list(targets) + list(current) + list(approved)
                              + list(requested) + [p["symbol"] for p in positions]))
    pos_w = {p["symbol"]: p["weight"] for p in positions}
    weights = []
    for s in syms:
        actual = current.get(s, pos_w.get(s))
        weights.append({
            "symbol": s,
            "target": targets.get(s, 0.0) if portfolio else None,
            "requested": requested.get(s),
            "approved": approved.get(s),
            "actual": actual if actual is not None else 0.0,
        })
    strategies = []
    for x in as_list(portfolio.get("strategies")):
        s = {k: v for k, v in strategy_summary(x).items()
             if k in ("id", "symbol", "name", "weight", "signal")}
        s["direction"] = strategy_direction(x, specs_by_id)
        s["signal_side"] = {-1: "short", 0: "flat", 1: "long"}.get(integer(as_dict(x).get("signal")))
        strategies.append(s)

    def flag_text(f):
        if isinstance(f, dict):
            f = f.get("message") or ", ".join(f"{k}: {v}" for k, v in f.items()
                                             if k in ("kind", "limit", "symbol", "value"))
        return clean_text(f, 160)
    flags = [flag_text(f) for f in as_list(risk.get("flags") if risk.get("flags") is not None else cli.get("flags"))]
    killed = boolean(risk.get("killed"))
    if killed is None:
        killed = boolean(cli.get("killed"))
    throttle = num(risk.get("throttle"), 3)
    if killed:
        gate = "killed"
    elif flags:
        gate = "flagged"
    elif throttle is not None and throttle < 1:
        gate = "throttled"
    elif risk:
        gate = "clear"
    else:
        gate = "unknown"

    # ---- research & validation ------------------------------------------- #
    def with_direction(rows):
        out = []
        for x in as_list(rows):
            s = strategy_summary(x)
            s["direction"] = strategy_direction(x, specs_by_id)
            out.append(s)
        return out

    candidates = with_direction(research.get("candidates"))
    approved_list = with_direction(validated.get("approved"))
    rejected_list = with_direction(validated.get("rejected"))

    def in_universe(rows):
        return sum(1 for r in rows if r["symbol"] in universe)

    # ---- markets: universe joined with scout, positions and targets -------- #
    meta = cfg.get("symbol_meta") or {}

    def market_info(sym_):
        base_name, base_group = SYMBOL_INFO.get(sym_, (None, None))
        m = meta.get(sym_, {})
        return m.get("name") or base_name or sym_, m.get("group") or base_group or "Other"

    scout_by_sym = {m["symbol"]: m for m in markets if m.get("symbol")}
    pos_by_sym = {p["symbol"]: p for p in positions}
    market_syms = list(dict.fromkeys(
        universe + [m["symbol"] for m in markets if m.get("symbol") and m["symbol"] in universe]
    )) if universe else list(dict.fromkeys(m["symbol"] for m in markets if m.get("symbol")))
    # Keep positions on symbols that dropped out of the universe visible.
    for s_ in [p["symbol"] for p in positions] + list(current) + list(targets):
        if s_ not in market_syms and (abs(current.get(s_, 0.0) or 0.0) > FLAT_EPS
                                     or abs(targets.get(s_, 0.0) or 0.0) > FLAT_EPS
                                     or s_ in pos_by_sym):
            market_syms.append(s_)

    market_rows = []
    for s_ in market_syms:
        sc = scout_by_sym.get(s_, {})
        name_, group_ = market_info(s_)
        pos_ = pos_by_sym.get(s_)
        if s_ in current:
            pos_w = current[s_]
        elif pos_ is not None and pos_.get("weight") is not None:
            pos_w = pos_["weight"]
        elif pos_ is None and account:
            pos_w = 0.0
        else:
            pos_w = None
        pos_side = side_of(pos_["qty"]) if pos_ is not None and pos_.get("qty") is not None else side_of(pos_w)
        if pos_w is None and pos_side is None and (account or risk):
            pos_w, pos_side = 0.0, "flat"
        if s_ in targets:
            tgt_w = targets[s_]
        elif portfolio:
            tgt_w = 0.0
        elif s_ in requested:
            tgt_w = requested[s_]
        else:
            tgt_w = None
        row = {
            "symbol": s_,
            "name": name_,
            "group": group_,
            "in_universe": s_ in universe,
            "has_scout": bool(sc),
        }
        for k in ("price", "last_bar", "trend", "vol_regime", "ann_vol", "vol_percentile", "hurst",
                  "character", "mispricing_z", "rsi_14", "ret_1w", "ret_1m"):
            row[k] = sc.get(k)
        row["regime"] = sc.get("trend")
        row["position_weight"] = num(pos_w, 4)
        row["position_side"] = pos_side
        row["position_qty"] = pos_["qty"] if pos_ is not None else (0.0 if pos_side == "flat" else None)
        row["target_weight"] = num(tgt_w, 4)
        row["target_side"] = side_of(tgt_w)
        market_rows.append(row)
    group_rank = {g: i for i, g in enumerate(GROUP_ORDER)}
    market_rows.sort(key=lambda r: (group_rank.get(r["group"], len(GROUP_ORDER)), market_syms.index(r["symbol"])))
    groups = []
    for g in GROUP_ORDER:
        members = [r["symbol"] for r in market_rows if r["group"] == g]
        if members:
            groups.append({"name": g, "count": len(members), "symbols": members})

    # Label weights with names/groups too, and keep them in market order.
    order_index = {r["symbol"]: i for i, r in enumerate(market_rows)}
    for w in weights:
        w["name"], w["group"] = market_info(w["symbol"])
        w["target_side"] = side_of(w["target"])
        w["actual_side"] = side_of(w["actual"])
    weights.sort(key=lambda w: order_index.get(w["symbol"], len(order_index) + 1))

    long_count = sum(1 for r in market_rows if r["position_side"] == "long")
    short_count = sum(1 for r in market_rows if r["position_side"] == "short")
    if gross is None and current and equity:
        gross = round(sum(abs(v) for v in current.values()), 4)
    if net is None and current and equity:
        net = round(sum(current.values()), 4)

    # ---- agents / supervisor ---------------------------------------------- #
    hb = st["heartbeats"] or as_dict(cli.get("agents"))
    agents = []
    for name in AGENT_ORDER + [a for a in hb if a not in AGENT_ORDER]:
        h = hb.get(name)
        if h is None and name not in AGENT_ORDER:
            continue
        h = as_dict(h)
        agents.append({
            "id": clean_text(name, 24),
            "label": AGENT_LABELS.get(name, clean_text(name, 24)),
            "status": (clean_text(h.get("status"), 16) if h else None) or "unknown",
            "at": iso_time(h.get("at")),
            "summary": clean_text(h.get("summary"), 200),
            "seconds": num(h.get("seconds"), 2),
        })
    sup = st["supervisor"]
    jobs = []
    for jn, j in as_dict(sup.get("jobs")).items():
        j = as_dict(j)
        jobs.append({"name": clean_text(jn, 24), "last_run": iso_time(j.get("last_run")),
                     "running": boolean(j.get("running"))})
    sup_at = iso_time(sup.get("at"))
    running = boolean(cli.get("desk_running"))
    if running is None and sup_at:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(sup_at.replace("Z", "+00:00"))).total_seconds()
        running = age < 15 * 60

    chief = st["chief"]
    decisions = [clean_text(d if not isinstance(d, dict) else d.get("message") or d.get("title"), 200)
                 for d in as_list(chief.get("decisions"))]

    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        "schema_version": 2,
        "generated_at": now,
        "paper_trading": True,
        "desk": {
            "name": "Grok Bot Trader",
            "mode": "paper",
            "broker": cfg["broker"] or "paper",
            "model": cfg["model"] or "grok-4.7",
            "provider": cfg["provider"],
            "universe": universe,
            "market_count": len(universe),
            "allow_short": cfg.get("allow_short"),
            "groups": groups,
            "running": running,
            "killed": killed,
            "starting_capital": starting,
        },
        "account": {
            "equity": equity,
            "cash": cash,
            "starting_cash": starting,
            "peak_equity": peak,
            "total_pnl": pnl,
            "total_pnl_pct": pnl_pct,
            "day_pnl": num(risk.get("day_pnl") if risk.get("day_pnl") is not None else cli.get("day_pnl"), 6),
            "drawdown": drawdown,
            "open_positions": len(positions),
            "gross_exposure": gross,
            "net_exposure": net,
            "long_positions": long_count,
            "short_positions": short_count,
            "positions_value": round(pos_value, 2),
            "net_positions_value": round(net_value, 2),
            "positions": positions,
            "equity_history": history,
        },
        "markets": market_rows,
        "scout": {"at": iso_time(scout.get("at")), "markets": markets, "changes": changes},
        "portfolio": {
            "at": iso_time(portfolio.get("at")),
            "weights": weights,
            "strategies": strategies,
            "merged_count": len(as_list(portfolio.get("merged"))),
            "vol_target": num(portfolio.get("vol_target"), 4),
        },
        "risk": {
            "at": iso_time(risk.get("at")),
            "gate": gate,
            "killed": killed,
            "throttle": throttle,
            "drawdown": drawdown,
            "peak": peak,
            "flags": flags,
            "limits": cfg["limits"],
        },
        "research": {
            "at": iso_time(research.get("at")),
            "run_id": integer(research.get("run_id")),
            "tested": integer(research.get("tested")),
            "winners": integer(research.get("winners")),
            "seconds": num(research.get("seconds"), 2),
            "candidates_count": len(candidates),
            "candidates_in_universe": in_universe(candidates),
            "candidates": candidates,
        },
        "validation": {
            "at": iso_time(validated.get("at")),
            "research_run": integer(validated.get("research_run")),
            "approved_count": len(approved_list),
            "rejected_count": len(rejected_list),
            "approved": approved_list,
            "rejected": rejected_list,
        },
        "agents": agents,
        "supervisor": {"at": sup_at, "jobs": jobs},
        "chief": {"at": iso_time(chief.get("at")), "decisions": decisions},
        "fills": {"total": fills_total, "recent": fills},
        "events": {"total": events_total, "recent": events},
        "sources": {
            "status_cli": bool(cli),
            "missing_or_empty": sorted(set(clean_text(n, 80) for n in notes)),
        },
    }


def audit(snapshot: dict) -> list:
    """Final guard: refuse to publish if anything secret-like survived."""
    text = json.dumps(snapshot)
    problems = []
    if _SECRET_RE.search(text):
        problems.append("secret-like token")
    if re.search(r"/workspace|/home/|\.env\b", text):
        problems.append("local path")
    if re.search(r"\bpid\b", text, re.IGNORECASE):
        problems.append("process id")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--desk", type=Path, default=Path(os.environ.get("GBT_DESK", str(DEFAULT_DESK))),
                    help="desk home directory (default: %(default)s)")
    ap.add_argument("--project", type=Path, default=None,
                    help="grok-bot-trader project dir holding desk.yaml and .venv (default: parent of --desk)")
    ap.add_argument("--output", "-o", type=Path, default=DEFAULT_OUTPUT,
                    help="where to write status.json (default: %(default)s)")
    ap.add_argument("--no-cli", action="store_true", help="do not run 'gbt status --json'")
    ap.add_argument("--fills", type=int, default=25, help="number of recent fills to include")
    ap.add_argument("--events", type=int, default=40, help="number of recent events to include")
    args = ap.parse_args(argv)

    desk = args.desk.resolve()
    project = (args.project or desk.parent).resolve()
    if not desk.is_dir():
        print("warning: desk directory not found; exporting an empty snapshot", file=sys.stderr)

    snap = build(desk, project, not args.no_cli, max(1, args.fills), max(1, args.events))
    problems = audit(snap)
    if problems:
        print("refusing to write snapshot: " + ", ".join(problems), file=sys.stderr)
        return 2

    out = args.output.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix=".status-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, out)
    a = snap["account"]
    print(f"wrote {out} | equity={a['equity']} positions={a['open_positions']} "
          f"fills={snap['fills']['total']} events={snap['events']['total']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
