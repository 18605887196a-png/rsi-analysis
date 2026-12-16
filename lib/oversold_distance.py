#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同批次 RSI 超卖距离快照。

此模块不独立取行情，避免 RSI 主数据与预计快照使用不同日期/数据源。
update_all.py 在每只资产的主分析数据帧上计算并写入 OVERSOLD_DISTANCE。
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re
import tempfile
from typing import Any

_SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULT = os.path.join(_SKILL_DIR, "result")
INDEX_HTML = os.path.join(RESULT, "index.html")
DATA_JS = os.path.join(RESULT, "data.js")
EMBEDDED_JS = os.path.join(RESULT, "embedded_data.js")

THRESHOLDS = (40, 35, 30, 25, 22)
PERIOD = 14
# 必须与 index.html 的 FOCUS_CATEGORIES 完全一致；不包括 quality(21) 和 thematic(30)。
FOCUS_CATEGORIES = frozenset({
    "dividend", "bond_tier1", "global", "us_stock", "broad",
    "private", "bond", "hk", "commodity", "cn_stock",
})
SET_NAMES = (
    "BROAD_CODES", "QUALITY_CODES", "HK_CODES", "DIVIDEND_CODES",
    "THEMATIC_CODES", "BOND_CODES", "BOND_TIER1", "COMMODITY_CODES",
    "GLOBAL_CODES", "PRIVATE_CODES",
)


def load_category_sets(index_html: str = INDEX_HTML) -> dict[str, set[str]]:
    """读取页面分类代码集合，保证 Python 与页面按同一分类源判断核心资产。"""
    with open(index_html, "r", encoding="utf-8") as stream:
        text = stream.read()
    sets: dict[str, set[str]] = {}
    for name in SET_NAMES:
        match = re.search(r"const\s+" + name + r"\s*=\s*new\s+Set\(\[([^\]]*)\]\)", text, re.S)
        if not match:
            raise ValueError(f"页面缺少分类集合 {name}: {index_html}")
        sets[name] = set(re.findall(r"'([^']+)'", match.group(1)))
    match = re.search(r"const\s+FOCUS_CATEGORIES\s*=\s*new\s+Set\(\[([^\]]*)\]\)", text)
    if not match:
        raise ValueError(f"页面缺少 FOCUS_CATEGORIES: {index_html}")
    page_focus = frozenset(re.findall(r"'([^']+)'", match.group(1)))
    if page_focus != FOCUS_CATEGORIES:
        raise ValueError(f"Python/页面核心分类不一致: python={sorted(FOCUS_CATEGORIES)}, page={sorted(page_focus)}")
    return sets


def get_category(symbol: str, data_type: str, sets: dict[str, set[str]]) -> str:
    """Python 版 getCategory，顺序与 index.html 保持一致。"""
    if symbol in sets.get("PRIVATE_CODES", set()): return "private"
    if symbol in sets.get("BROAD_CODES", set()): return "broad"
    if symbol in sets.get("QUALITY_CODES", set()): return "quality"
    if symbol in sets.get("HK_CODES", set()): return "hk"
    if symbol in sets.get("DIVIDEND_CODES", set()): return "dividend"
    if symbol in sets.get("THEMATIC_CODES", set()): return "thematic"
    bond, tier1 = sets.get("BOND_CODES", set()), sets.get("BOND_TIER1", set())
    if symbol in bond and symbol not in tier1: return "bond"
    if symbol in tier1: return "bond_tier1"
    if symbol in sets.get("COMMODITY_CODES", set()): return "commodity"
    if symbol in sets.get("GLOBAL_CODES", set()): return "global"
    if data_type == "us_stock": return "us_stock"
    if data_type == "cn_stock": return "cn_stock"
    return "other"


def core_symbols(funds: list[dict[str, Any]], sets: dict[str, set[str]]) -> set[str]:
    return {
        str(fund.get("symbol", "")) for fund in funds
        if fund.get("symbol") and get_category(str(fund["symbol"]), fund.get("data_type", ""), sets) in FOCUS_CATEGORIES
    }


def wilder_state(prices, period: int = PERIOD) -> tuple[float, float, float] | None:
    """Wilder RSI 状态，种子为前 period 个差值的简单均值，之后递推。"""
    values = [float(x) for x in prices]
    if len(values) <= period or any(not math.isfinite(x) or x <= 0 for x in values):
        return None
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(delta, 0.0) for delta in deltas]
    losses = [max(-delta, 0.0) for delta in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    return avg_gain, avg_loss, values[-1]


def rsi_from_state(avg_gain: float, avg_loss: float) -> float:
    if avg_gain == 0 and avg_loss == 0:
        return 50.0
    if avg_loss == 0:
        return 100.0
    return 100.0 * avg_gain / (avg_gain + avg_loss)


def required_drop_pct(avg_gain: float, avg_loss: float, reference_price: float,
                      threshold: int, display_rsi: float) -> float | None:
    """反解下一根单日下跌达到阈值所需跌幅；reference_price 与页面 latest.price 同口径。"""
    if threshold <= 0 or reference_price <= 0 or not math.isfinite(reference_price):
        return None
    # 与页面门槛状态一致：页面显示 RSI 已到/低于阈值时显示横线。
    if display_rsi <= threshold + 1e-9:
        return None
    # Wilder递推：A1=A*13/14，L1=(L*13 + D)/14；解RSI1=T。
    loss_required = (PERIOD - 1) * (avg_gain * (100 - threshold) / threshold - avg_loss)
    pct = loss_required / reference_price * 100.0
    return round(pct, 3) if 0 < pct < 99.5 else None


def compute_from_frame(df, price_col: str, latest: dict[str, Any]) -> dict[str, Any]:
    """从 update_all 正在分析的同一 DataFrame 计算一条快照，并验证日期/RSI/价格对齐。"""
    if df is None or price_col not in df.columns or "RSI_14" not in df.columns or "date" not in df.columns:
        raise ValueError("主分析 DataFrame 缺少 date/RSI_14/价格列")
    valid_positions = [i for i, value in enumerate(df["RSI_14"].tolist()) if value is not None and not _is_nan(value)]
    if not valid_positions:
        raise ValueError("没有有效 RSI_14 记录")
    pos = valid_positions[-1]
    row = df.iloc[pos]
    history = df.iloc[:pos + 1]
    raw_prices = history[price_col].tolist()
    if any(x is None or _is_nan(x) for x in raw_prices):
        raise ValueError("RSI 历史中存在缺失价格；拒绝跨缺口错误拼接")
    prices = [float(x) for x in raw_prices]
    state = wilder_state(prices)
    if state is None:
        raise ValueError("RSI 历史不足14期或价格非正/非有限")
    avg_gain, avg_loss, raw_price = state
    rsi_exact = rsi_from_state(avg_gain, avg_loss)
    source_rsi = float(row["RSI_14"])
    if abs(round(rsi_exact, 2) - source_rsi) > 1e-8:
        raise ValueError(f"Wilder状态与主 RSI_14 不一致: state={rsi_exact:.8f}, frame={source_rsi}")
    as_of = _date_string(row["date"])
    if str(latest.get("date", ""))[:10] != as_of:
        raise ValueError(f"预计快照日期与主数据不一致: {as_of} != {latest.get('date')}")
    reference_price = float(latest.get("price"))
    if not math.isfinite(reference_price) or reference_price <= 0 or abs(reference_price - raw_price) > max(0.000051, abs(raw_price) * 1e-7):
        raise ValueError(f"预计价与主数据价格不一致: frame={raw_price}, latest.price={reference_price}")
    display_rsi = float(latest.get("rsi"))
    # 主分析以 NumPy 标量执行 round；xx.x5 时与 Python float 的 round 可能不同。
    # 以 latest.rsi（页面实际使用值）为权威，验证其在源两位 RSI 的正常半格范围内。
    if abs(source_rsi - display_rsi) > 0.051:
        raise ValueError(f"主 latest.rsi 超出同帧 RSI_14 舍入范围: {display_rsi} vs {source_rsi}")
    distances = {
        str(t): required_drop_pct(avg_gain, avg_loss, reference_price, t, display_rsi)
        for t in THRESHOLDS
    }
    return {
        "rsi": display_rsi,
        "as_of": as_of,
        "price": reference_price,
        "price_basis": "main_latest.price",
        "d": distances,
    }


def _is_nan(value: Any) -> bool:
    if value is None:
        return True
    try:
        numeric = float(value)
        return math.isnan(numeric)
    except (TypeError, ValueError):
        # pandas.NA / NaT 等不可转为 float 的缺失哨兵。
        try:
            import pandas as pd
            return bool(pd.isna(value))
        except Exception:
            return False


def _date_string(value: Any) -> str:
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def parse_embedded_distance(index_html: str = INDEX_HTML) -> dict[str, Any]:
    with open(index_html, "r", encoding="utf-8") as stream:
        text = stream.read()
    matches = list(re.finditer(r"const\s+OVERSOLD_DISTANCE\s*=\s*(\{.*?\});", text, re.S))
    if len(matches) != 1:
        raise ValueError(f"期望恰好一个 OVERSOLD_DISTANCE，实际 {len(matches)}")
    return json.loads(matches[0].group(1))


def make_snapshot(updated: dict[str, dict[str, Any]], expected_symbols: set[str],
                  index_html: str = INDEX_HTML, merge_existing: bool = True) -> dict[str, Any]:
    """生成全量核心快照；局部批次仅可沿用未改动核心记录，绝不带入非核心资产。"""
    merged: dict[str, Any] = {}
    if merge_existing and os.path.exists(index_html):
        old = parse_embedded_distance(index_html)
        merged.update({s: old[s] for s in expected_symbols if s in old})
    merged.update(updated)
    missing = expected_symbols - set(merged)
    if missing:
        raise ValueError(f"预计快照覆盖不足，缺少核心资产: {sorted(missing)}")
    unexpected = set(merged) - expected_symbols
    if unexpected:
        raise ValueError(f"预计快照包含非核心资产: {sorted(unexpected)}")
    result: dict[str, Any] = {
        "_meta": {
            "generated_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "thresholds": list(THRESHOLDS),
            "note": "同批次主 RSI 数据；Wilder RSI14 次日单日跌到位；跌幅以 main latest.price 为基准；已到/低于门槛为 null，页面显示—。",
            "universe": len(expected_symbols),
            "ok": len(merged),
            "updated": len(updated),
            "formula": "loss=13*(avgGain*(100-T)/T-avgLoss); pct=loss/latest.price*100",
            "source": "same-update-frame",
        }
    }
    result.update({s: merged[s] for s in sorted(expected_symbols)})
    return result


def update_index_html(dist: dict[str, Any], index_html: str = INDEX_HTML) -> bool:
    """原子替换页面快照，避免中断时损坏 index.html。"""
    text = open(index_html, "r", encoding="utf-8").read()
    pattern = re.compile(r"const\s+OVERSOLD_DISTANCE\s*=\s*\{.*?\};", re.S)
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise ValueError(f"期望恰好一个 OVERSOLD_DISTANCE，实际 {len(matches)}")
    new_line = "const OVERSOLD_DISTANCE = " + json.dumps(dist, ensure_ascii=False, separators=(",", ":")) + ";"
    new_text = pattern.sub(lambda _: new_line, text, count=1)
    directory = os.path.dirname(os.path.abspath(index_html))
    fd, temp_path = tempfile.mkstemp(prefix=".index.html.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(new_text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, index_html)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
    return True


def _load_data_js(path: str) -> list[dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as stream:
        text = stream.read()
    marker = "var EMBEDDED_FUNDS = "
    if marker not in text:
        raise ValueError(f"缺少 EMBEDDED_FUNDS: {path}")
    return json.loads(text.split(marker, 1)[1].rstrip().rstrip(";"))


def validate_site(index_html: str = INDEX_HTML, data_js: str = DATA_JS,
                  embedded_js: str = EMBEDDED_JS, expected_symbols: set[str] | None = None) -> dict[str, Any]:
    """发布门禁：核心覆盖、日期、RSI、当前价、门槛和双数据文件必须一致。"""
    data = _load_data_js(data_js)
    embedded = _load_data_js(embedded_js)
    if data != embedded:
        raise ValueError("data.js 与 embedded_data.js 不一致")
    funds = {str(f.get("symbol")): f for f in data if f.get("symbol")}
    if expected_symbols is None:
        sets = load_category_sets(index_html)
        expected_symbols = core_symbols(data, sets)
    dist = parse_embedded_distance(index_html)
    rows = {s: v for s, v in dist.items() if not s.startswith("_")}
    if set(rows) != expected_symbols:
        raise ValueError(f"快照覆盖不匹配: expected={len(expected_symbols)}, actual={len(rows)}, missing={sorted(expected_symbols-set(rows))}, extra={sorted(set(rows)-expected_symbols)}")
    meta = dist.get("_meta", {})
    if meta.get("universe") != len(expected_symbols) or meta.get("ok") != len(expected_symbols):
        raise ValueError(f"快照元数据数量不匹配: {meta}")
    for symbol in sorted(expected_symbols):
        fund = funds.get(symbol)
        if not fund or not isinstance(fund.get("latest"), dict):
            raise ValueError(f"主数据缺少核心标的 {symbol}")
        latest, snap = fund["latest"], rows[symbol]
        if str(snap.get("as_of", ""))[:10] != str(latest.get("date", ""))[:10]:
            raise ValueError(f"{symbol} 日期错位: snapshot={snap.get('as_of')}, main={latest.get('date')}")
        if abs(float(snap.get("rsi")) - float(latest.get("rsi"))) > 1e-9:
            raise ValueError(f"{symbol} RSI错位: snapshot={snap.get('rsi')}, main={latest.get('rsi')}")
        if abs(float(snap.get("price")) - float(latest.get("price"))) > 1e-9:
            raise ValueError(f"{symbol} 价格错位: snapshot={snap.get('price')}, main={latest.get('price')}")
        if set(snap.get("d", {})) != {str(t) for t in THRESHOLDS}:
            raise ValueError(f"{symbol} 缺少阈值")
        for threshold in THRESHOLDS:
            pct = snap["d"][str(threshold)]
            if float(latest["rsi"]) <= threshold and pct is not None:
                raise ValueError(f"{symbol} RSI已到阈值{threshold}但跌幅非空")
            if pct is not None and (not math.isfinite(float(pct)) or float(pct) <= 0):
                raise ValueError(f"{symbol} 阈值{threshold}跌幅无效: {pct}")
            if pct is not None:
                expected_target = float(latest["price"]) * (1.0 - float(pct) / 100.0)
                if not (0 < expected_target < float(latest["price"])):
                    raise ValueError(f"{symbol} 阈值{threshold}目标价无效")
    return {"core": len(expected_symbols), "snapshot": len(rows), "funds": len(funds), "generated_at": meta.get("generated_at")}
