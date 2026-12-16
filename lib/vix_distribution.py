#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VIX 历史价位分布更新器。

使用 Cboe 官方 VIX 历史日收盘 CSV 作为主源；Cboe 暂不可用时，用本地 FRED
历史底表加 Yahoo Finance 的日线收盘补齐。只纳入已完成的交易日，不用盘中点。
如果在线日线源失败或数据日期回退，保留上一份 JSON 和 HTML，不把旧值伪装成新值。
"""
import datetime
import io
import json
import os
import re
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULT = os.path.join(SCRIPT_DIR, 'result')
INDEX_HTML = os.path.join(RESULT, 'index.html')
JSON_OUT = os.path.join(RESULT, 'vix_price_distribution.json')
PNG_OUT = os.path.join(RESULT, 'vix_price_distribution.png')
FRED_VIX_XLSX = os.path.join(SCRIPT_DIR, 'data', 'VIXCLS.xlsx')

VIX_SYMBOL = '^VIX'
CBOE_DAILY_CSV_URL = 'https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv'
YAHOO_CHART_URL = 'https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX'
YAHOO_RANGE = '1y'
KEY_LEVELS = [15, 18, 20, 22, 25, 28, 30, 35, 40, 45, 50]
BINS = list(range(8, 62, 2)) + [200]
NY_TZ = ZoneInfo('America/New_York')


def latest_completed_trade_date(now=None):
    """交易日 17:00 ET 前一律不接受当天日线，防止把盘中值当成收盘。"""
    if now is None:
        now = datetime.datetime.now(NY_TZ)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=NY_TZ)
    else:
        now = now.astimezone(NY_TZ)
    if now.time() < datetime.time(17, 0):
        return now.date() - datetime.timedelta(days=1)
    return now.date()


def _clean_daily_frame(frame, cutoff=None):
    """规范日期/收盘列，并排除无效、重复及未完成交易日。"""
    if frame is None or frame.empty:
        return pd.DataFrame(columns=['date', 'close'])
    if cutoff is None:
        cutoff = latest_completed_trade_date()
    out = frame[['date', 'close']].copy()
    dates = pd.to_datetime(out['date'], errors='coerce', utc=True)
    out['date'] = dates.dt.tz_convert('UTC').dt.tz_localize(None).dt.normalize()
    out['close'] = pd.to_numeric(out['close'], errors='coerce')
    out = out.replace([np.inf, -np.inf], np.nan).dropna(subset=['date', 'close'])
    out = out[(out['close'] > 0) & (out['date'].dt.date <= cutoff)]
    return out.drop_duplicates(subset=['date'], keep='last').sort_values('date').reset_index(drop=True)


def parse_cboe_daily_csv(csv_text, cutoff=None):
    """解析 Cboe 官方 VIX_History.csv，只使用 DATE 与 CLOSE。"""
    raw = pd.read_csv(io.StringIO(csv_text))
    cols = {str(c).strip().upper(): c for c in raw.columns}
    if 'DATE' not in cols or 'CLOSE' not in cols:
        raise ValueError(f'Cboe CSV 缺少 DATE/CLOSE 字段: {list(raw.columns)}')
    frame = pd.DataFrame({
        'date': pd.to_datetime(raw[cols['DATE']], format='%m/%d/%Y', errors='coerce'),
        'close': pd.to_numeric(raw[cols['CLOSE']], errors='coerce'),
    })
    result = _clean_daily_frame(frame, cutoff=cutoff)
    if len(result) < 5000 or result.empty or result['date'].min() > pd.Timestamp('1990-01-31'):
        raise ValueError(f'Cboe CSV 历史范围/记录数异常: {len(result)}')
    return result


def fetch_cboe_daily_history(cutoff=None):
    """获取 Cboe 官方 VIX 历史日收盘 CSV（1990 年至今）。"""
    response = requests.get(
        CBOE_DAILY_CSV_URL,
        headers={'User-Agent': 'Mozilla/5.0 RSI-Radar daily-close updater'},
        timeout=35,
    )
    response.raise_for_status()
    return parse_cboe_daily_csv(response.text, cutoff=cutoff)


def fetch_yahoo_daily_history(cutoff=None):
    """获取 Yahoo Finance 的 1 年 VIX 日线 close；过滤当天未完成的日线。"""
    response = requests.get(
        YAHOO_CHART_URL,
        headers={'User-Agent': 'Mozilla/5.0 RSI-Radar daily-close updater'},
        params={'range': YAHOO_RANGE, 'interval': '1d', 'events': 'history'},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json().get('chart', {})
    if payload.get('error') or not payload.get('result'):
        raise ValueError(f'Yahoo Finance 返回错误: {payload.get("error")}')
    result = payload['result'][0]
    timestamps = result.get('timestamp') or []
    closes = (result.get('indicators', {}).get('quote') or [{}])[0].get('close') or []
    if len(timestamps) != len(closes):
        raise ValueError('Yahoo Finance 时间戳与 close 数量不一致')
    rows = []
    for ts, close in zip(timestamps, closes):
        if close is None:
            continue
        # Yahoo 日线时间戳代表该交易日的 UTC 日期标签；不转成纽约本地日期。
        day = datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).date()
        rows.append({'date': day, 'close': close})
    return _clean_daily_frame(pd.DataFrame(rows), cutoff=cutoff)


def load_local_fred_history(cutoff=None):
    """读取本地 FRED VIXCLS 历史底表，供在线源故障时与 Yahoo 日线合并。"""
    if not os.path.isfile(FRED_VIX_XLSX):
        return pd.DataFrame(columns=['date', 'close'])
    try:
        raw = pd.read_excel(FRED_VIX_XLSX, sheet_name='Daily, Close')
        raw = raw[['observation_date', 'VIXCLS']].rename(
            columns={'observation_date': 'date', 'VIXCLS': 'close'}
        )
        return _clean_daily_frame(raw, cutoff=cutoff)
    except Exception as exc:
        print(f'  [VIX] 本地 FRED 历史底表读取失败: {exc}')
        return pd.DataFrame(columns=['date', 'close'])


def fetch_vix_history():
    """返回已完成日收盘 DataFrame，并在 df.attrs['source'] 记录实际来源。"""
    cutoff = latest_completed_trade_date()
    cboe = None
    cboe_error = None
    try:
        cboe = fetch_cboe_daily_history(cutoff=cutoff)
        print(f'  [VIX] Cboe 官方日收盘: {len(cboe)} 条，最新 {cboe["date"].iloc[-1].date()}')
    except Exception as exc:
        cboe_error = exc
        print(f'  [VIX] Cboe 官方 CSV 暂不可用: {exc}')

    yahoo = None
    yahoo_error = None
    try:
        yahoo = fetch_yahoo_daily_history(cutoff=cutoff)
        print(f'  [VIX] Yahoo 日线 close: {len(yahoo)} 条，最新 {yahoo["date"].iloc[-1].date()}')
    except Exception as exc:
        yahoo_error = exc
        print(f'  [VIX] Yahoo 日线暂不可用: {exc}')

    if cboe is not None:
        frame = _clean_daily_frame(cboe, cutoff=cutoff)
        source = 'Cboe official daily close'
        if yahoo is not None and not yahoo.empty:
            yahoo = _clean_daily_frame(yahoo, cutoff=cutoff)
            # 官方历史 CSV 优先；仅在官方文件尚未收录的日期追加 Yahoo 日收盘。
            extra = yahoo[yahoo['date'] > frame['date'].max()]
            if not extra.empty:
                frame = pd.concat([frame, extra], ignore_index=True)
                source += ' + Yahoo daily close supplement'
        frame = _clean_daily_frame(frame, cutoff=cutoff)
        frame.attrs['source'] = source
        return frame

    # Cboe 主源不可用时，用完整 FRED 历史与 Yahoo 日线合并；盘中行已经过滤。
    local = load_local_fred_history(cutoff=cutoff)
    if yahoo is not None and not yahoo.empty and not local.empty:
        frame = pd.concat([local, yahoo], ignore_index=True)
        frame = frame.drop_duplicates(subset=['date'], keep='last').sort_values('date').reset_index(drop=True)
        frame = _clean_daily_frame(frame, cutoff=cutoff)
        frame.attrs['source'] = 'Local FRED history + Yahoo daily close'
        return frame

    raise RuntimeError(
        '无法取得可用的完整 VIX 日收盘历史；保留旧快照。'
        f' Cboe={cboe_error}; Yahoo={yahoo_error}; FRED_rows={len(local)}'
    )


def compute_distribution(prices):
    """价位分桶统计。返回 vix_price_distribution.json 使用的结构。"""
    prices = np.asarray(prices, dtype=float)
    n = len(prices)
    counts, _ = np.histogram(prices, bins=BINS)
    pcts = counts / n * 100
    cum_ge = []
    running = 0
    for i in range(len(counts) - 1, -1, -1):
        running += counts[i]
        cum_ge.insert(0, running / n * 100)
    key_levels = {str(level): round(float((prices >= level).sum() / n * 100), 3) for level in KEY_LEVELS}
    low = prices[prices < 20]
    mid = prices[(prices >= 20) & (prices < 30)]
    high = prices[prices >= 30]
    return {
        'symbol': VIX_SYMBOL,
        'name': 'VIX恐慌指数',
        'total': int(n),
        'date_range': None,
        'current': round(float(prices[-1]), 2),
        'mean': round(float(prices.mean()), 2),
        'median': round(float(np.median(prices)), 2),
        'min': round(float(prices.min()), 2),
        'max': round(float(prices.max()), 2),
        'bins': BINS[:-1],
        'counts': [int(count) for count in counts],
        'pcts': [round(float(value), 2) for value in pcts],
        'cum_ge': [round(float(value), 2) for value in cum_ge],
        'key_levels': key_levels,
        'zones': {
            'low_lt20': round(float(len(low) / n * 100), 2),
            'mid_20_30': round(float(len(mid) / n * 100), 2),
            'high_ge30': round(float(len(high) / n * 100), 2),
            'high_mean': round(float(high.mean()), 2) if len(high) else 0,
        },
    }


def render_chart(dist):
    """重新生成 VIX 分布图表 PNG。"""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    bins = dist['bins']
    pcts = dist['pcts']
    cum = dist['cum_ge']
    cur = dist['current']
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(13, 9), gridspec_kw={'height_ratios': [3, 2]})
    centers = [bins[i] + 1 for i in range(len(dist['counts']))]
    colors = ['#2ecc71' if b < 15 else ('#3498db' if b < 22 else ('#f39c12' if b < 30 else '#e74c3c')) for b in bins]
    ax1.bar(centers, pcts, width=1.8, color=colors, edgecolor='white', linewidth=0.5, alpha=0.85)
    ax1.axvline(cur, color='red', ls='--', lw=2, label=f'最近收盘 VIX={cur}')
    ax1.set_xlabel('VIX 数值')
    ax1.set_ylabel('占比 (%)')
    ax1.set_title(
        f'VIX 恐慌指数历史价位分布 ({dist["date_range"][0]}~{dist["date_range"][1]}, {dist["total"]} 个交易日)',
        fontsize=14,
        fontweight='bold',
    )
    ax1.set_xticks(list(range(10, 62, 5)))
    ax1.axvspan(8, 15, alpha=0.08, color='green')
    ax1.axvspan(15, 22, alpha=0.06, color='blue')
    ax1.axvspan(22, 30, alpha=0.08, color='orange')
    ax1.axvspan(30, 62, alpha=0.10, color='red')
    maximum = max(pcts) if pcts else 1
    ax1.text(11, maximum * 0.92, '极度平静', ha='center', fontsize=9, color='#27ae60')
    ax1.text(18, maximum * 0.92, '正常波动', ha='center', fontsize=9, color='#2980b9')
    ax1.text(26, maximum * 0.92, '波动升高', ha='center', fontsize=9, color='#e67e22')
    ax1.text(40, maximum * 0.92, '★恐慌区\n做多甜区', ha='center', fontsize=9, color='#c0392b', fontweight='bold')
    ax1.legend(fontsize=11, loc='upper right')
    ax1.grid(axis='y', alpha=0.3)
    ax2.plot(bins, cum, color='#8e44ad', lw=2.5, marker='o', ms=4)
    ax2.fill_between(bins, cum, color='#8e44ad', alpha=0.12)
    ax2.axvline(cur, color='red', ls='--', lw=2)
    ax2.axhline(10, color='gray', ls=':', alpha=0.5)
    ax2.axhline(5, color='gray', ls=':', alpha=0.5)
    for level in [30, 35, 40]:
        percent = dist['key_levels'].get(str(level), 0)
        ax2.annotate(
            f'VIX≥{level} = {percent}%',
            xy=(level, percent),
            xytext=(level + 4, percent + 8),
            fontsize=9,
            color='#c0392b',
            fontweight='bold',
            arrowprops=dict(arrowstyle='->', color='#c0392b'),
        )
    ax2.set_xlabel('VIX 数值 (≥)')
    ax2.set_ylabel('历史占比 (%)')
    ax2.set_title('高位稀有度：VIX ≥ X 的历史时间占比', fontsize=12, fontweight='bold')
    ax2.set_xticks(list(range(10, 62, 5)))
    ax2.set_ylim(0, 105)
    ax2.grid(alpha=0.3)
    plt.tight_layout()
    plt.savefig(PNG_OUT, dpi=130, bbox_inches='tight')
    plt.close(fig)


def update_index_html(dist):
    """更新 index.html 中的 VIX_DIST 常量；找不到时不修改页面。"""
    if not os.path.exists(INDEX_HTML):
        print(f'  [VIX] index.html 不存在，跳过更新: {INDEX_HTML}')
        return False
    new_line = 'const VIX_DIST = ' + json.dumps(dist, ensure_ascii=False, separators=(',', ':')) + ';'
    with open(INDEX_HTML, 'r', encoding='utf-8') as handle:
        content = handle.read()
    pattern = re.compile(r'const VIX_DIST = \{.*?\};', re.DOTALL)
    if not pattern.search(content):
        print('  [VIX] index.html 未找到 VIX_DIST 行，跳过更新')
        return False
    with open(INDEX_HTML, 'w', encoding='utf-8') as handle:
        handle.write(pattern.sub(lambda _match: new_line, content, count=1))
    print(f'  [VIX] 已更新 index.html：最近收盘 {dist["current"]} @ {dist["latest_close_date"]}')
    return True


def _existing_latest_date():
    try:
        with open(JSON_OUT, 'r', encoding='utf-8') as handle:
            previous = json.load(handle)
        previous_date = previous.get('latest_close_date')
        if not previous_date:
            previous_date = (previous.get('date_range') or [None, None])[1]
        return datetime.date.fromisoformat(previous_date) if previous_date else None
    except Exception:
        return None


def _write_json_atomically(data):
    temp_path = JSON_OUT + '.tmp'
    with open(temp_path, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(temp_path, JSON_OUT)


def main():
    print('>>> 刷新 VIX 完整日收盘价位分布', flush=True)
    try:
        df = fetch_vix_history()
    except Exception as exc:
        print(f'  [VIX] 取数失败；保留旧 JSON/HTML 与其原数据日期: {exc}', flush=True)
        return False
    if df.empty:
        print('  [VIX] 没有已完成日收盘；保留旧 JSON/HTML', flush=True)
        return False

    latest_date = df['date'].max().date()
    previous_date = _existing_latest_date()
    if previous_date and latest_date < previous_date:
        print(f'  [VIX] 来源日期回退 ({latest_date} < {previous_date})；保留旧快照', flush=True)
        return False

    dist = compute_distribution(df['close'].to_numpy())
    dist['date_range'] = [str(df['date'].min().date()), str(latest_date)]
    dist['latest_close_date'] = str(latest_date)
    dist['source'] = df.attrs.get('source', 'daily close')

    # 先完整刷新页面内嵌值；之后再原子写 JSON，供页面与静态数据文件保持同步。
    if not update_index_html(dist):
        print('  [VIX] 页面未同步，停止写 JSON 以避免文件与面板不一致', flush=True)
        return False
    _write_json_atomically(dist)
    print(f'  [VIX] 来源={dist["source"]}; 日期={dist["latest_close_date"]}; 收盘={dist["current"]}')
    print(f'  [VIX] 历史 {dist["total"]} 条：{dist["date_range"][0]}~{dist["date_range"][1]}')
    for level in [25, 30, 35, 40]:
        print(f'  [VIX] VIX≥{level}: {dist["key_levels"][str(level)]}%')
    try:
        render_chart(dist)
        print(f'  [VIX] 分布图已更新: {PNG_OUT}')
    except Exception as exc:
        print(f'  [VIX] 图表生成失败（不影响日收盘数据）: {exc}')
    print('>>> VIX 完成', flush=True)
    return True


if __name__ == '__main__':
    # VIX 失败不应中断核心 RSI 日更；失败时旧快照不会被覆盖。
    main()
