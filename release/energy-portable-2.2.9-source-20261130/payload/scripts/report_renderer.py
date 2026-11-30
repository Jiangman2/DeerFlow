"""Compact, self-contained HTML with source-linked news and date-aware charts."""
import datetime as dt
import html
import math
import re

_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffd]+')


def _finite(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def esc(value):
    return html.escape(_CTRL_RE.sub('', str(value)), quote=True)


def price_text(value, decimals=2):
    fixed = f"{value:,.{decimals}f}"
    if len(fixed) > 10 or value and float(fixed.replace(",", "")) == 0:
        return f"{value:.3g}"
    return fixed


def change_text(change, price=None):
    if change < 0 and price and round(abs(change), 2) == 100:
        return "▼ 近100%"
    magnitude = abs(change)
    number = f"{magnitude:.2f}" if magnitude < 100000 else f"{magnitude:.2e}"
    return f"{'▲' if change > 0 else '▼' if change < 0 else '—'} {number}%"


def short_name(name):
    """One display name per item, used alike by the key figures, cards and chart legends."""
    return name.replace('布伦特原油', '布伦特').replace('WTI 原油期货', 'WTI期货').replace(' A ', 'A')


def cards(items):
    items = items or []
    if not items:
        return ''
    result = []
    for item in items:
        raw_val = item.get('value')
        raw_chg = item.get('change')
        has_val = _finite(raw_val)
        change = float(raw_chg) if _finite(raw_chg) else None
        state, arrow = ('flat', '—') if change is None or change == 0 else ('up', '▲') if change > 0 else ('down', '▼')
        value = price_text(raw_val, item.get('decimals', 2)) if has_val else '—'
        delta = ('—' if has_val else '待核实') if change is None else change_text(change, raw_val)
        if item.get('status') == 'non_trading':
            delta = '休市'
        elif item.get('status') == 'missing' or not has_val:
            delta = '待核实'
        if item.get('url'):
            value = f'<a class="price-link" href="{esc(item["url"])}" title="{esc(item.get("source", ""))} · {esc(item.get("date", ""))}" target="_blank" rel="noopener noreferrer">{value}</a>'
        label = esc(item.get('name', ''))
        label = short_name(label).replace('上海原油期货（SC）', '上海原油<br>期货（SC）').replace('东北亚 LNG 现货（East Asia spot）', '东北亚 LNG 现货<br><span class="name-en">（East Asia spot）</span>')
        ref_tag = ''
        if item.get('status') == 'latest_available' and item.get('date') and len(item['date']) >= 10:
            mmdd = (item['date'] if item['date'][:4] != item.get('target_date', item['date'])[:4] else item['date'][5:]).replace('-', '/')
            prefix = '休市' if item.get('target_status') == 'non_trading' else '沿用'
            ref_tag = f'<span class="quote-ref-tag">{prefix} · {mmdd}价</span>'
        if item.get('review_flag'):
            ref_tag += '<span class="quote-ref-tag quote-flag">波动异常 · 待核实</span>'
        result.append(f'<article class="quote"><div class="quote-name">{label}</div>'
                      f'<strong>{value}</strong><span class="unit">{esc(item.get("unit", ""))}</span>'
                      f'<span class="change {state}">{delta}</span>{ref_tag}</article>')
    notes = ''.join('<p class="small-note">' + esc(q['name'] + '：' + q['contract_change_note']) + '</p>'
                    for q in items if q.get('contract_change_note'))
    return f'<div class="quotes cols-{len(items)}">' + ''.join(result) + '</div>' + notes


# Neutral line colours: red and green stay reserved for rise and fall.
COLORS = ['#1e4079', '#c26d18', '#148499', '#734f96']


def chart(history, kind):
    series = history.get(kind) or []
    if not series:
        return '<div class="chart"><p class="small-note">本期未取得可核实的历史曲线，不补零或沿用旧价。</p></div>'
    is_oil = kind == 'oil'
    is_gas = kind == 'gas'
    top, bottom = 20, 112
    start, end = dt.date.fromisoformat(history['start']), dt.date.fromisoformat(history['end'])

    def limits(values):
        """Three equal intervals whose step is a round multiple (1, 2, 2.5, 3, 4, 5) of a power of ten."""
        if not values:
            return 0.0, 3.0, 1.0
        lo, hi = min(values), max(values)
        if hi <= lo:
            hi = lo + max(abs(lo) * 0.02, 0.01)
        pad = (hi - lo) * 0.05
        lo, hi = max(0.0, lo - pad), hi + pad
        exp = math.floor(math.log10((hi - lo) / 3))
        for _ in range(8):
            for factor in (1, 2, 2.5, 3, 4, 5):
                step = factor * 10.0 ** exp
                base = math.floor(lo / step + 1e-9) * step
                if base + 3 * step >= hi:
                    return base, base + 3 * step, step
            exp += 1
        return lo, hi, (hi - lo) / 3

    def tick_labels(low, step):
        decimals = next((d for d in range(5) if abs(step * 10 ** d - round(step * 10 ** d)) < 1e-9), 4)
        return [f'{low + step * (3 - i):.{decimals}f}' for i in range(4)]

    is_freight_whole = kind == 'freight' and series[0].get('unit') == '万美元'

    def end_text(value):
        # Same precision as the cards/table above the chart, so one quote reads the same everywhere.
        return f'{value:,.0f}' if is_freight_whole or value >= 1000 else f'{value:.2f}'

    left_vals = [v for s in series if s.get('axis') == 'left' for v in s.get('values', []) if _finite(v)]
    right_vals = [v for s in series if s.get('axis') == 'right' for v in s.get('values', []) if _finite(v)]
    def axis_factor(values):
        peak = max((abs(v) for v in values), default=0)
        exp = math.floor(math.log10(peak)) if peak and (peak < .01 or peak >= 1e8) else 0
        exp = max(-300, min(300, exp))
        return 10.0 ** exp, (f" ×10^{exp}" if exp else "")

    lf, left_scale = axis_factor(left_vals)
    rf, right_scale = axis_factor(right_vals)
    lo, hi, left_step = limits([v / lf for v in left_vals])
    rlo, rhi, right_step = limits([v / rf for v in right_vals])
    left_labels = tick_labels(lo, left_step)
    right_labels = tick_labels(rlo, right_step)
    max_l = max((len(s) for s in left_labels), default=2)
    max_r = max((len(s) for s in right_labels), default=4) if is_gas else 0
    left = max(34, min(72, max_l * 6 + 10))
    # Right of the plot: a column for the latest value of each line, then (gas only) the right axis.
    label_column = 38
    axis_column = max(28, min(52, max_r * 6 + 6)) if is_gas else 0
    right = 366 - axis_column - label_column

    right_color = next((COLORS[j % len(COLORS)] for j, item in enumerate(series) if item.get('axis') == 'right'), None)
    parts = ['<svg viewBox="0 0 366 135" role="img" aria-label="近三个月价格走势">']
    unit = '美元/桶' if is_oil else '美元/百万BTU' if is_gas else series[0].get('unit', '')
    parts.append(f'<text x="{left}" y="10" class="axis">' + esc(unit + left_scale) + '</text>')
    if is_gas:
        r_style = f' style="fill:{right_color};opacity:.85"' if right_color else ''
        parts.append(f'<text x="366" y="10" text-anchor="end" class="axis"{r_style}>Henry Hub（右轴）{right_scale}</text>')
    for i in range(4):
        y = top + (bottom - top) * i / 3
        gcls = 'gridline-base' if i == 3 else 'gridline'
        parts.append(f'<line x1="{left}" y1="{y}" x2="{right}" y2="{y}" class="{gcls}"/>')
        parts.append(f'<text x="{left - 6}" y="{y + 3}" text-anchor="end" class="axis">{left_labels[i]}</text>')
        if is_gas and right_vals:
            r_style = f' style="fill:{right_color};opacity:.82"' if right_color else ''
            parts.append(f'<text x="366" y="{y + 3}" text-anchor="end" class="axis"{r_style}>{right_labels[i]}</text>')

    span_days = (end - start).days
    ends = []
    for j, item in enumerate(series):
        is_right = item.get('axis') == 'right'
        low, high = (rlo, rhi) if is_right else (lo, hi)
        denom_y = (high - low) if high > low else 1.0
        points = []
        for d, v in zip(item.get('dates', []), item.get('values', [])):
            if not _finite(v):
                continue
            day_off = (dt.date.fromisoformat(d) - start).days
            x = (left + right) / 2 if span_days <= 0 else left + (right - left) * day_off / span_days
            v = v / (rf if is_right else lf)
            y = bottom - (v - low) / denom_y * (bottom - top)
            points.append((x, y))
        if not points:
            continue
        color = COLORS[j % len(COLORS)]
        if is_oil:
            stroke_w = '2.2' if j == 0 else '1.65'
            dash_attr = ''
            dot_r = '2.7' if j == 0 else '2.3'
        elif is_gas:
            stroke_w = '1.8' if is_right else '1.9'
            dash_attr = ' stroke-dasharray="4.5 2.5"' if is_right else ''
            dot_r = '2.5'
        else:
            stroke_w = '1.9'
            dash_attr = ''
            dot_r = '2.4'
        breaks = sorted({0, len(points), *(b for b in item.get('break_before', []) if 0 <= b <= len(points))})
        for a, b in zip(breaks, breaks[1:]):
            seg = points[a:b]
            if not seg:
                continue
            if len(seg) == 1:
                sx, sy = seg[0]
                parts.append(f'<circle cx="{sx:.2f}" cy="{sy:.2f}" r="2.2" fill="{color}"/>')
            else:
                poly = ' '.join(f'{x:.2f},{y:.2f}' for x, y in seg)
                parts.append(f'<polyline points="{poly}" fill="none" stroke="{color}" stroke-width="{stroke_w}"{dash_attr} stroke-linejoin="round" stroke-linecap="round"/>')
        x, y = points[-1]
        parts.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{dot_r}" stroke="#fff" stroke-width="1.1" fill="{color}"/>')
        latest = [v for v in item.get('values', []) if _finite(v)][-1]
        if x >= right - (right - left) * 0.06:  # tolerates weekend/holiday carry-forward; stale lines get no end label
            ends.append([y, color, end_text(latest)])
    # Latest value at the end of each line, kept at least one text line apart.
    ends.sort(key=lambda entry: entry[0])
    for index in range(1, len(ends)):
        ends[index][0] = max(ends[index][0], ends[index - 1][0] + 9)
    if ends and ends[-1][0] > bottom + 2:
        ends[-1][0] = bottom + 2
        for index in range(len(ends) - 2, -1, -1):
            ends[index][0] = min(ends[index][0], ends[index + 1][0] - 9)
    for y, color, label in ends:
        parts.append(f'<text x="{right + 5}" y="{y + 3:.2f}" class="endlabel" fill="{color}">{label}</text>')
    if span_days <= 0:
        parts.append(f'<text x="{(left + right) / 2:.2f}" y="129" text-anchor="middle" class="axis">{start:%m/%d}</text>')
    else:
        prior_year = None
        for i in range(4):
            d = start + dt.timedelta(days=round(span_days * i / 3))
            label = d.strftime('%Y/%m/%d' if start.year != end.year and d.year != prior_year else '%m/%d')
            prior_year = d.year
            anchor = 'start' if i == 0 else 'end' if i == 3 else 'middle'
            parts.append(f'<text x="{left + (right - left) * i / 3:.2f}" y="129" text-anchor="{anchor}" class="axis">{label}</text>')
    parts.append('</svg>')
    if history.get('single_day') or span_days <= 0:
        parts.insert(-1, f'<text x="{(left + right) / 2:.1f}" y="66" text-anchor="middle" class="axis">仅有当日报价 · 历史序列待接入</text>')
    elif kind == 'freight' and all(len(s.get('dates', [])) == 1 for s in series):
        recorded = dt.date.fromisoformat(series[0]['dates'][0]).strftime('%m/%d')
        parts.insert(-1, f'<text x="{(left + right) / 2:.1f}" y="66" text-anchor="middle" class="axis">此单位仅{recorded}有记录</text>')

    def legend_name(item):
        if item.get('axis') == 'right':
            if item['name'] == '上海原油期货（SC）':
                return '上海原油期货（SC，右轴）'
            return item['name'] + '（右轴）'
        return item['name'].split('（')[0] if kind == 'freight' else short_name(item['name'])

    legend_items = []
    for j, item in enumerate(series):
        c = COLORS[j % len(COLORS)]
        if item.get('axis') == 'right':
            icon = f'<i class="leg-dash" style="border-top-color:{c}"></i>'
        else:
            h_px = '2.8px' if (is_oil and j == 0) else '2.2px'
            icon = f'<i style="background:{c};height:{h_px}"></i>'
        legend_items.append(f'<span>{icon}{esc(legend_name(item))}</span>')
    legend = ''.join(legend_items)
    return '<div class="chart">' + ''.join(parts) + '<div class="legend">' + legend + '</div></div>'


def freight_panel(data):
    items = data.get('freight') or []
    if not items:
        return '<p class="small-note">本期未取得航运运费报价。</p>'


    def cell(q):
        raw_val, raw_chg = q.get('value'), q.get('change')
        has_val = _finite(raw_val)
        change = float(raw_chg) if _finite(raw_chg) else None
        state = 'flat' if change is None or change == 0 else 'up' if change > 0 else 'down'
        delta = '—' if change is None else change_text(change, raw_val)
        if q.get('status') == 'non_trading':
            delta = '休市'
        elif not has_val:
            delta = '待核实'
        ref = ''
        if q.get('status') == 'latest_available' and q.get('date') and len(q['date']) >= 10:
            mmdd = (q['date'] if q['date'][:4] != q.get('target_date', q['date'])[:4] else q['date'][5:]).replace('-', '/')
            ref = f'<em class="freight-ref-tag">{mmdd}价</em>'
        if q.get('review_flag'):
            ref += '<em class="freight-ref-tag">波动异常 · 待核实</em>'
        return (price_text(raw_val, q.get('decimals', 2)) if has_val else '—'), f'<small class="{state}">{delta}</small>{ref}'

    rows = []
    for i in range(0, len(items), 2):
        pair = [cell(q) for q in items[i:i + 2]]
        values = ''.join(f'<td><b>{value}</b></td>' for value, _ in pair) + ('<td>—</td>' if len(pair) == 1 else '')
        notes = [note for _, note in pair]
        # Both bases move together; two lines appear only when they differ.
        change = notes[0] if len(set(notes)) == 1 else ''.join(
            f'<span class="basis">{name}</span>{note}' for name, note in zip(('整船', '每桶'), notes))
        rows.append(f'<tr><th>{esc(items[i].get("name", "").split("（")[0])}</th>{values}<td class="freight-change">{change}</td></tr>')
    units = [items[0].get('unit', ''), items[1].get('unit', '') if len(items) > 1 else '']
    body = ('<table class="freight-table"><thead><tr><th>航线</th>'
            f'<th>整船<span>{esc(units[0])}</span></th><th>每桶<span>{esc(units[1])}</span></th><th>涨跌</th></tr></thead><tbody>'
            + ''.join(rows) + '</tbody></table>')
    for unit in ['万美元']:
        series = [s for s in (data.get('history', {}).get('freight') or []) if s.get('unit') == unit]
        if series:
            body += chart(dict(data['history'], freight=series), 'freight')
    body += '<p class="small-note">数据来源：金凯讯；走势图为整船口径（万美元）。</p>'
    return body


_SENTENCE_SPLIT_RE = re.compile(
    r'(?<=[。！？!?])(?![”’」』）\)》】])'
    r'|(?<=[。！？!?][”’」』）\)》】])'
    r'|(?<!\bInc\.)(?<!\bLtd\.)(?<!\bCorp\.)(?<!\bCo\.)(?<!\bSt\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bNo\.)(?<!\bU\.S\.)(?<!\bU\.K\.)(?<=\.)(?=\s+[A-Z0-9\u4e00-\u9fff“‘（\(])'
)


def split_sentences(text):
    return [part for part in _SENTENCE_SPLIT_RE.split(str(text)) if part]


def news(items):
    items = items or []
    if not items:
        return ''
    rendered = []
    for i, x in enumerate(items, 1):
        title = _CTRL_RE.sub('', str(x.get('title', ''))).strip()
        pub_raw = str(x.get('published') or '')
        pub_txt = pub_raw[5:].replace('-', '/') if len(pub_raw) >= 10 else pub_raw
        source = esc(x.get('source', ''))
        meta_txt = f'{source} {esc(pub_txt)}'.strip()
        url = x.get('url') or ''
        tail = (f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{meta_txt}<span class="ext"> ↗</span></a>'
                if url else (f'<span class="news-src">{meta_txt}</span>' if meta_txt else ''))
        # Each sentence is its own span so the image can end a story on a sentence
        # boundary; the text itself is unchanged and the web page shows all of it.
        sentences = ''.join(f'<span class="s">{esc(part)}</span>' for part in split_sentences(x.get('text', '')))
        rendered.append(f'<article><p><b>{i}. {esc(title)}</b>{sentences}</p><div class="news-meta">{tail}</div></article>')
    return '<div class="news">' + ''.join(rendered) + '</div>'


def freight_reference_footer(data):
    """Keep the dated reference mapping explicit while moving notes to the footer."""
    quotes = data['freight']
    references = [q for q in quotes if q.get('status') == 'latest_available']
    if not references:
        return ''
    dates = {q['date'] for q in references}
    target_states = {q.get('target_status') for q in references}
    if len(references) == len(quotes) and len(dates) == len(target_states) == 1:
        target_note = '目标日休市' if target_states == {'non_trading'} else '未取得目标日有效报价'
        description = target_note + '，引用最近已取得报价（' + references[0]['date'].replace('-', '.') + '）'
    else:
        details = list(dict.fromkeys(q['name'] + ' ' + q['date'].replace('-', '.')
                       + ('（目标日休市）' if q.get('target_status') == 'non_trading' else '')
                       for q in references))
        scope = '部分项未取得目标日有效报价' if len(references) < len(quotes) else '未取得目标日有效报价'
        description = scope + '，引用最近已取得报价（' + '；'.join(details) + '）'
    description += '；查找范围为目标日前三个月，涨跌较该报价日之前的同口径有效报价'
    if not data.get('freight_reference_search_complete', False):
        description += '；部分历史日期未完成重新核查，不能确认供应商是否另有更新'
    return '<p><span class="foot-label">运费：</span><span class="foot-text">' + esc(description) + '。</span></p>'


def render(data):
    def section(title, note, body):
        return f'<section><div class="section-head"><h2>{title}</h2><span>{note}</span></div>{body}</section>'
    def dates(items, key='date'):
        return ' / '.join(d[5:].replace('-', '/') for d in sorted(set(x.get(key, '') for x in items)))
    pub = data['publication_date'].replace('-', '.')
    day = data['data_date'].replace('-', '.')
    pub_d = dt.date.fromisoformat(data['publication_date'])
    data_d = dt.date.fromisoformat(data['data_date'])
    day_label = f'{day}（回溯基准日）' if data.get('holiday_roll_reason') else day
    body = section('原油市场', '', cards(data.get('oil', []))+chart(data.get('history', {}), 'oil'))
    body += '<p class="small-note">数据来源：金凯讯</p>'
    body += section('天然气市场', '', '<div class="gas-quotes">'+cards(data.get('gas', []))+'</div>'+chart(data.get('history', {}), 'gas'))
    body += '<p class="small-note">数据来源：'+esc(data.get('gas_source','Rystad Energy'))+'</p>'
    body += section('航运运费', '', freight_panel(data))
    stocks = data.get('stocks') or []
    stocks_body = (cards(stocks[:2]) + (f'<div class="stock-rest">{cards(stocks[2:])}</div>' if len(stocks) > 2 else '')) if stocks else '<p class="small-note">暂未取得股市收盘数据。</p>'
    body += section('石油公司与股市', '收盘价', stocks_body)
    fx = data.get('fx') or []
    fx_note = '美元指数收盘｜在岸人民币16:30' if any('16:30' in x.get('basis','') for x in fx) else '日线收盘 · 在岸人民币'
    fx_body = cards(fx) if fx else '<p class="small-note">暂未取得汇率收盘数据。</p>'
    body += section('汇率与美元', fx_note, fx_body)
    def key_figure(label, group, index):
        items = data.get(group) or []
        q = items[index] if len(items) > index else {}
        value, change = q.get('value'), q.get('change')
        shown = price_text(value, q.get('decimals', 2)) if _finite(value) else '—'
        state = 'flat' if not _finite(change) or change == 0 else 'up' if change > 0 else 'down'
        delta = change_text(float(change), value) if _finite(change) and _finite(value) else '待核实' if not _finite(value) else '—'
        return f'<div class="key"><span>{label}</span><b>{shown}</b><i class="{state}">{delta}</i></div>'
    # First-screen key figures: numbers only, taken from the same quotes as the cards below.
    keyline = ('<div class="keyline">' + key_figure('布伦特期货', 'oil', 0) + key_figure('JKM', 'gas', 1)
               + key_figure('美元指数', 'fx', 0) + key_figure('海油A股', 'stocks', 0) + '</div>')
    m_news = data.get('market_news') or []
    c_news = data.get('company_news') or []
    if m_news:
        body += section('油气市场重要新闻', '', news(m_news))
    if c_news:
        body += section('石油公司动态', '', news(c_news))
    if not data.get('formal_report_ready', True):
        body = '<aside style="background:#fff0df;border:2px solid #b54708;padding:10px;font-size:13px;line-height:1.7;color:#8a3305"><b>数据不完整 · 本期含取数缺口</b><br>缺失项显示“—”，未以历史价格冒充当日；完整性与原因见随附 JSON。</aside>' + body
    history_note = '涨跌较前一有效报价计算；走势图不补非交易日。'
    if data.get('holiday_roll_reason'):
        history_note = esc(data['holiday_roll_reason']) + '。' + history_note
    else:
        history_note = f'行情日 {day}。' + history_note
    if data.get('history', {}).get('freight'):
        history_note += '未更新的数据留空；运费名称和单位沿用数据源。'
    market_refs = [q for k in ('oil', 'gas', 'stocks', 'fx') for q in (data.get(k) or []) if q.get('status') == 'latest_available']
    holiday_refs = [q for q in market_refs if q.get('target_status') == 'non_trading']
    failed_refs = [q for q in market_refs if q.get('target_status') == 'provider_failed'
                   or (q.get('target_status') != 'non_trading' and '请求失败' in (q.get('target_missing_reason') or ''))]
    failed_ids = {id(q) for q in failed_refs}
    other_refs = [q for q in market_refs if q.get('target_status') != 'non_trading' and id(q) not in failed_ids]
    def _ref_foot(label, items, reason, carry_prefix='沿用前一有效交易日'):
        if not items:
            return ''
        ref_dates = sorted({q['date'].replace('-', '.') for q in items})
        if len(ref_dates) == 1:
            names_desc = '、'.join(q['name'] for q in items)
            sep = ' ' if names_desc and names_desc[-1].isascii() else ''
            return f'<p><span class="foot-label">{label}：</span><span class="foot-text">{esc(names_desc)}{sep}{reason}，{carry_prefix} {ref_dates[0]} 收盘价（涨跌较此前有效交易日计算）。</span></p>'
        items_desc = '、'.join(f"{q['name']}（{q['date'].replace('-', '.')}）" for q in items)
        return f'<p><span class="foot-label">{label}：</span><span class="foot-text">{esc(items_desc)}{reason}，{carry_prefix.replace("前一", "对应前一").replace("最近", "对应最近")}收盘价（涨跌较此前有效交易日计算）。</span></p>'
    holiday_foot = (_ref_foot('休市', holiday_refs, f'{day} 休市')
                    + _ref_foot('异常', failed_refs, f'因 {day} 行情接口异常未取得新价', '暂沿用最近有效交易日')
                    + _ref_foot('沿用', other_refs, '未取得目标日新价'))
    freight_foot = freight_reference_footer(data)
    src_list = list(dict.fromkeys(x.get('source', '') for x in (data.get('stocks') or []) + (data.get('fx') or []) if x.get('source') and x.get('value') is not None))
    financial_sources = ('、'.join(src_list) + '。') if src_list else '暂无可用行情来源。'
    css = '''
    :root{--navy:#1c3556;--red:#c93b32;--green:#177d6e;--ink:#14263d;--sub:#52677e;--muted:#7b8795;--line:#dce3eb;--line-soft:#e8edf2}
    *{box-sizing:border-box}body{margin:0;background:#eef1f4;font-family:"Microsoft YaHei","PingFang SC",sans-serif;color:var(--ink);-webkit-font-smoothing:antialiased}
    .report{width:100%;max-width:460px;margin:auto;background:#fff;padding:20px 14px 12px}
    h1{margin:0;text-align:center;font-size:23px;line-height:1.5;font-weight:700;color:var(--navy);letter-spacing:.3px}
    .byline{display:flex;justify-content:center;flex-wrap:wrap;gap:0 12px;margin-top:6px;font-size:11px;line-height:20px;color:var(--sub);letter-spacing:.6px;white-space:nowrap}
    .publisher,.agent-line{text-align:center;font-size:11px;line-height:20px;margin:0;color:var(--sub);letter-spacing:.6px}
    section{margin-top:18px;padding-top:14px;border-top:1px solid #eef2f6}section:first-of-type{margin-top:15px;padding-top:0;border-top:0}.section-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px}
    h2{font-size:16px;line-height:22px;margin:0;padding-left:10px;position:relative;color:var(--navy);font-weight:700}
    h2::before{content:"";position:absolute;left:0;top:3.5px;width:3px;height:15px;border-radius:2px;background:var(--red)}
    .section-head>span{font-size:10px;color:var(--muted);text-align:right;line-height:1.5;white-space:nowrap}
    .quotes{display:grid;background:#f6f8fb;border:1px solid #e1e7ef;border-radius:4px}.cols-4{grid-template-columns:repeat(4,minmax(0,1fr))}.cols-3{grid-template-columns:repeat(3,minmax(0,1fr))}.cols-2{grid-template-columns:repeat(2,minmax(0,1fr))}
    .quote{padding:9px 2px 8px;min-width:0;text-align:center;border-right:1px solid var(--line-soft)}.quote:last-child{border-right:0}
    .quote-name{font-size:11px;font-weight:500;line-height:1.5;white-space:normal}.name-en{font-size:10px;white-space:nowrap}
    .quote strong{display:block;margin-top:5px;font-family:Arial,"Microsoft YaHei",sans-serif;font-size:18px;line-height:1.2;font-weight:700;color:var(--ink);letter-spacing:-.3px;font-variant-numeric:tabular-nums;white-space:nowrap}
    .unit{display:block;color:var(--muted);font-size:10px;margin-top:3px;white-space:nowrap}.change{display:inline-block;font-size:11px;font-weight:600;margin-top:4px;white-space:nowrap;font-variant-numeric:tabular-nums}
    .change.up{background:#fcebe9;padding:1px 6px;border-radius:3px}.change.down{background:#e6f4f1;padding:1px 6px;border-radius:3px}
    .quote-ref-tag{display:table;margin:3px auto 0;padding:1px 4px;font-size:9px;line-height:1.3;color:#9a5b13;background:#fdf4e7;border-radius:2px;white-space:nowrap}
    .price-link{color:inherit;text-decoration:none}
    .stock-rest{margin-top:7px}.news-slot{display:flex;justify-content:space-between;align-items:center;margin-top:8px;padding:13px 10px;border:1px dashed var(--line);border-radius:2px;background:#fafbfd;color:var(--muted);font-size:11px}
    .news-empty{padding:11px 10px;border:1px dashed var(--line);border-radius:2px;background:#fafbfd;color:var(--muted);font-size:11px;text-align:center}
    .freight-table{width:100%;border-collapse:collapse;background:#fff;border-top:1.2px solid #cbd5e1;border-bottom:1.2px solid #cbd5e1;table-layout:fixed;font-size:11px;text-align:center}.freight-table th{font-weight:500}.freight-table thead tr{background:#eef2f7}.freight-table tbody tr:nth-child(even){background:#fafbfd}.freight-table td,.freight-table th{padding:6px 3px;border:0;border-bottom:1px solid var(--line-soft)}.freight-table thead th{border-bottom:1.2px solid #cbd5e1;color:var(--sub)}.freight-table tbody tr:last-child td,.freight-table tbody tr:last-child th{border-bottom:0}.freight-table td b{font:700 14px Arial,"Microsoft YaHei",sans-serif;color:var(--ink);font-variant-numeric:tabular-nums}.freight-table thead span{display:block;font-size:9px;color:var(--muted)}.freight-table small{display:block;font-size:11px;font-weight:600;font-variant-numeric:tabular-nums}.freight-table small.up{display:inline-block;background:#fcebe9;padding:1px 5px;border-radius:3px}.freight-table small.down{display:inline-block;background:#e6f4f1;padding:1px 5px;border-radius:3px}.freight-table .basis{display:block;font-size:9px;color:var(--muted);margin-top:2px}.freight-ref-tag{display:block;font-style:normal;font-size:9px;color:#9a5b13;margin-top:2px}.freight-table th:first-child{width:24%}.freight-table .freight-change{width:24%}
    .up{color:var(--red)}.down{color:var(--green)}.flat{color:var(--muted);font-weight:400}
    .chart{padding-top:8px}.chart svg{width:100%;height:auto;display:block}
    .axis{font-size:10px;fill:var(--muted)}.endlabel{font-size:10px;font-weight:700;font-family:Arial,"Microsoft YaHei",sans-serif}.gridline{stroke:var(--line-soft);stroke-width:1;stroke-dasharray:2 3}.gridline-base{stroke:#cfd8e3;stroke-width:1}
    .legend{display:flex;justify-content:center;gap:5px 10px;flex-wrap:wrap;color:var(--sub);font-size:10px;margin-top:5px}
    .legend span{display:flex;gap:3px;align-items:center}.legend i{display:inline-block;width:13px;height:2.4px;border-radius:1.5px}.legend i.leg-dash{width:14px;height:0;background:none;border-top:2px dashed;border-radius:0}
    .small-note{font-size:10px;line-height:1.5;color:var(--muted);margin:5px 0 0}
    .news article{padding:9px 0;border-bottom:1px solid var(--line-soft)}.news article:first-child{padding-top:0}.news article:last-child{border-bottom:0;padding-bottom:0}
    .news p{font-size:13px;line-height:1.72;color:#2f4052;margin:0;overflow-wrap:anywhere}.news-meta{margin-top:4px;line-height:1.4}
    .keyline{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));margin-top:10px;border-top:2px solid var(--navy);border-bottom:1px solid var(--line);padding:7px 0}
    .key{text-align:center;min-width:0;border-right:1px solid var(--line-soft)}.key:last-child{border-right:0}.key span{display:block;font-size:10px;color:var(--sub);white-space:nowrap}
    .key b{display:block;font:700 14px Arial,"Microsoft YaHei",sans-serif;color:var(--ink);font-variant-numeric:tabular-nums;margin-top:1px;white-space:nowrap}.key i{display:inline-block;font-style:normal;font-size:10px;font-weight:600;font-variant-numeric:tabular-nums;margin-top:2px;white-space:nowrap}
    .key i.up{background:#fdf0ef;padding:1px 6px;border-radius:3px}.key i.down{background:#ecf7f5;padding:1px 6px;border-radius:3px}
    .quote-flag{color:#8a3305;background:#fff0df}.news b,.news p,footer .foot-text{text-wrap:pretty}.news b{display:block;font-size:13.5px;line-height:1.5;font-weight:700;color:var(--navy);margin-bottom:3px}.news a,.news-src{font-size:10px;color:var(--muted);text-decoration:none;white-space:nowrap}
    footer{margin-top:16px;border-top:1px solid var(--line);padding-top:9px;font-size:10px;color:var(--muted);line-height:1.7}
    footer p{margin:0 0 3px;display:flex;gap:6px}footer p:last-child{margin-bottom:0}footer .foot-label{color:var(--sub);flex:0 0 32px;font-weight:500;white-space:nowrap}footer .foot-text{flex:1;min-width:0}
    @media(min-width:600px){.report{margin:20px auto;box-shadow:0 6px 35px #1c355610}}@media(max-width:360px){.report{padding-left:10px;padding-right:10px}h1{font-size:22px}.byline,.publisher,.agent-line{font-size:10.5px}.byline{gap:0 8px}.quote strong{font-size:16px}.quote-name{font-size:10px}.gas-quotes .unit{font-size:9px}.freight-table small.up,.freight-table small.down{padding:1px 3px}.legend{gap:5px 8px;font-size:9.5px}}
    '''
    news_foot = '<p><span class="foot-label">新闻：</span><span class="foot-text">来源见各条末行；长图只显示开头的完整句子，全文见网页。</span></p>' if (m_news or c_news) else ''
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>油气与金融市场日报 · {pub}</title><style>{css}</style></head><body><main class="report"><header><h1>油气与金融市场日报</h1><div class="byline"><span>发布日期：{pub}</span><span>数据日期：{day_label}</span></div><div class="publisher">能源经济研究院</div><div class="agent-line">基于“海能”通用智能体</div>{keyline}</header>{body}<footer><p><span class="foot-label">注：</span><span class="foot-text">{history_note}</span></p>{holiday_foot}{freight_foot}<p><span class="foot-label">行情：</span><span class="foot-text">{esc(financial_sources)}</span></p>{news_foot}</footer></main></body></html>'''
