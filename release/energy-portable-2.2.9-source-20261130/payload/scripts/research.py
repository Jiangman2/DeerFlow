"""Batch public source acquisition; summaries remain an auditable single edit."""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import email.utils
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import time
import xml.etree.ElementTree as ET

from common import BEIJING, Client, Failure, digest, evidence, load, now, save
from market import previous_months, previous_weekday
import news_history

STOCKS = [('海油 A 股', '600938.SH', 'sh600938', '元'), ('海油港股', '00883.HK', 'hk00883', '港元'),
          ('中石油', '601857.SH', 'sh601857', '元'), ('中石化', '600028.SH', 'sh600028', '元'),
          ('上证指数', '000001.SH', 'sh000001', '点')]
FX = [('美元指数', 'DXY', 'DINIW', '点'), ('美元兑人民币', 'USD/CNY', 'fx_susdcny', '元/美元')]
FEEDS = [('Offshore Energy', 'https://www.offshore-energy.biz/feed/'),
         ('Oilprice', 'https://oilprice.com/rss/main'),
         ('Rigzone', 'https://www.rigzone.com/news/rss/rigzone_latest.aspx')]
NEWS_HOSTS = ('offshore-energy.biz', 'oilprice.com', 'rigzone.com')
# Number words and unit multipliers used to trace a summary number to its source.
NUMBER_WORDS = {name: value for value, name in enumerate(
    'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty'.split())}
NUMBER_WORDS.update(thirty=30, forty=40, fifty=50, sixty=60, seventy=70, eighty=80, ninety=90, hundred=100, half=0.5,
                    first=1, second=2, third=3, fourth=4, fifth=5, sixth=6, seventh=7, eighth=8, ninth=9, tenth=10, sept=9,
                    **{name: index for index, name in enumerate(
                        'january february march april may june july august september october november december'.split(), 1)},
                    **{name: index for index, name in enumerate('jan feb mar apr _ jun jul aug sep oct nov dec'.split(), 1) if name != '_'})
TENS_WORDS = {'twenty': 20, 'thirty': 30, 'forty': 40, 'fifty': 50, 'sixty': 60, 'seventy': 70, 'eighty': 80, 'ninety': 90}
ONES_WORDS = {name: value for value, name in enumerate('one two three four five six seven eight nine'.split(), 1)}
TEENS_WORDS = {name: value for value, name in enumerate(
    'one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split(), 1)}
SOURCE_SCALES = {'thousand': 1e3, 'million': 1e6, 'billion': 1e9, 'trillion': 1e12, 'mln': 1e6, 'mn': 1e6, 'bn': 1e9,
                 'mcf': 1e3, 'mmcf': 1e6, 'mmscf': 1e6, 'mmscft': 1e6, 'bcf': 1e9, 'tcf': 1e12, 'mcm': 1e6, 'bcm': 1e9, 'tcm': 1e12,
                 'mt': 1e6, 'mmt': 1e6, 'mtpa': 1e6, 'mmtpa': 1e6, 'kb': 1e3, 'mb': 1e6, 'kboe': 1e3, 'mmboe': 1e6, 'mmbbl': 1e6}
# One-letter scales are ambiguous (300 m is metres, 2 b an appendix), so they count
# only when written tight against the number and either a currency sign precedes
# the number or a quantity unit follows.
SHORT_SCALES = {'k': 1e3, 'm': 1e6, 'b': 1e9}
SHORT_SCALE_RE = re.compile(r'(?:(?P<money>(?:us\$|usd|eur|gbp|[$€£¥])\s?))?(?P<number>\d+(?:\.\d+)?)(?P<scale>[kmb])\b'
                            r'(?P<unit>\s?(?:bpd|b/d|bbl|bbls|barrels?|boe|boepd|boe/d|tonnes?|tons?|cf|cfd|cf/d|cubic)\b)?')
SUMMARY_SCALES = (('万亿', 1e12), ('十亿', 1e9), ('百万', 1e6), ('亿', 1e8), ('万', 1e4), ('千', 1e3))
STOP_WORDS = frozenset('the and for with from that this into over after amid says said will have has its new as at by in of on to'.split())


def unsupported_numbers(summary, source, publication_year, published_date=None):
    """Numbers written in a summary that cannot be traced to the collected original.

    A number is supported when it equals a source number, possibly after the usual
    万/亿 conversion of thousand/million/billion (or a volume abbreviation such as
    Bcf, or B/M/k beside a currency sign or quantity unit) and rounding to the precision the summary shows. A year next to 年
    within one year of the edition, and explicit month/day matching the article's
    published date, are accepted. No unit conversion is attempted.
    """
    fold = str.maketrans('０１２３４５６７８９．％', '0123456789.%')
    source = re.sub(r'(?<=\d),(?=\d{3})', '', source.translate(fold)).lower()
    values = set()
    for match in re.finditer(r'(\d+(?:\.\d+)?)\s*([a-z]+)?', source):
        number = float(match[1])
        values.add(number)
        if match[2] in SOURCE_SCALES:
            values.add(number * SOURCE_SCALES[match[2]])
    for match in SHORT_SCALE_RE.finditer(source):
        if match['money'] or match['unit']:
            values.add(float(match['number']) * SHORT_SCALES[match['scale']])
    words = re.findall(r'[a-z]+', source)
    for index, word in enumerate(words):
        if word in NUMBER_WORDS:
            val = float(NUMBER_WORDS[word])
            values.add(val)
            if index + 1 < len(words) and words[index + 1] in SOURCE_SCALES:
                values.add(val * SOURCE_SCALES[words[index + 1]])
        if word in TENS_WORDS and index + 1 < len(words) and words[index + 1] in ONES_WORDS:
            compound = float(TENS_WORDS[word] + ONES_WORDS[words[index + 1]])
            values.add(compound)
            if index + 2 < len(words) and words[index + 2] in SOURCE_SCALES:
                values.add(compound * SOURCE_SCALES[words[index + 2]])
        if word in TEENS_WORDS and index + 1 < len(words) and words[index + 1] == 'hundred':
            base = float(TEENS_WORDS[word] * 100)
            values.add(base)
            next_i = index + 2
            if next_i < len(words) and words[next_i] == 'and':
                next_i += 1
            if next_i < len(words) and words[next_i] in SOURCE_SCALES:
                values.add(base * SOURCE_SCALES[words[next_i]])
            elif next_i < len(words) and (words[next_i] in TENS_WORDS or words[next_i] in TEENS_WORDS):
                extra = float(TENS_WORDS.get(words[next_i], TEENS_WORDS.get(words[next_i], 0)))
                values.add(base + extra)
                end_i = next_i + 1
                if words[next_i] in TENS_WORDS and end_i < len(words) and words[end_i] in ONES_WORDS:
                    extra += ONES_WORDS[words[end_i]]
                    values.add(base + extra)
                    end_i += 1
                if end_i < len(words) and words[end_i] in SOURCE_SCALES:
                    values.add((base + extra) * SOURCE_SCALES[words[end_i]])
    summary = re.sub(r'(?<=\d),(?=\d{3})', '', summary.translate(fold))
    allowed_date_spans = []
    if isinstance(published_date, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', published_date):
        pub_m, pub_d = int(published_date[5:7]), int(published_date[8:10])
        for dm in re.finditer(r'(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]', summary):
            if int(dm[1]) == pub_m and int(dm[2]) == pub_d:
                allowed_date_spans.append((dm.start(1), dm.end(1)))
                allowed_date_spans.append((dm.start(2), dm.end(2)))
    missing = []
    for match in re.finditer(r'\d+(?:\.\d+)?', summary):
        if any(s <= match.start() and match.end() <= e for s, e in allowed_date_spans):
            continue
        text, rest = match[0], summary[match.end():match.end() + 4].lstrip()
        number = float(text)
        if rest.startswith('年') and '.' not in text and abs(number - publication_year) <= 1:
            continue
        matched_unit = next(((unit, factor) for unit, factor in SUMMARY_SCALES if rest.startswith(unit)), ('', 1.0))
        unit_label, scale = matched_unit
        digits = len(text.split('.')[1]) if '.' in text else 0
        if not any(abs(round(value / unit, digits) - number) < 1e-9 for value in values for unit in {1.0, scale}):
            missing.append(text + unit_label)
    return missing


def title_tokens(title):
    return frozenset(word for word in re.findall(r'[a-z0-9]+', title.lower()) if len(word) >= 3 and word not in STOP_WORDS)


def same_event(tokens, others):
    """Two headlines sharing most of their distinctive words report the same event."""
    return any(len(tokens & other) >= 0.6 * len(tokens | other) for other in others if tokens and other)


def exchange_closures():
    """Operator-maintained closure dates; without the file nothing is inferred."""
    try:
        value = load(Path(__file__).resolve().parents[1] / 'assets' / 'exchange-closures.json', 262144)
        return {market: frozenset(days) for market, days in value.items()
                if market in ('SSE', 'HKEX') and isinstance(days, list) and all(isinstance(day, str) for day in days)}
    except (OSError, ValueError, AttributeError, Failure):
        return {}


def apply_exchange_calendar(quote, symbol, target, closures):
    """Label a stock without a target-day close as closed only on a published closure date."""
    market = 'SSE' if symbol.startswith('sh') else 'HKEX' if symbol.startswith('hk') else None
    if market is None or target not in closures.get(market, ()):
        return quote
    if quote['status'] == 'latest_available':
        quote.update(target_status='non_trading', target_missing_reason='交易所休市安排；沿用最近有效交易日收盘')
    elif quote['status'] == 'missing':
        quote.update(status='non_trading', missing_reason='交易所休市安排')
    return quote


ENERGY = re.compile(r'\boil\b|\bgas\b|\blng\b|petroleum|crude|opec|drilling|\brig\b|adnoc|qatarenergy|energean|vaalco|chevron|totalenergies|exxon|shell|油气|石油|天然气|原油', re.I)
MARKET = re.compile(r'price|market|opec|sanction|demand|supply|policy|tariff|attack|export hub|inventor|库存|油价|制裁|市场|政策|供需|需求|供应', re.I)


def jsonp(raw):
    body = raw.decode('utf-8-sig').strip()
    body = re.sub(r'^/\*.*?\*/\s*', '', body, count=1, flags=re.S)
    try:
        parsed = json.loads(body)
    except ValueError:
        match = re.fullmatch(r'(?:var\s+[A-Za-z_][A-Za-z0-9_]*\s*=\s*|[A-Za-z_][A-Za-z0-9_]*\s*\()(.*?)(?:;?)', body, re.S)
        if not match:
            raise Failure('FINANCE_RESPONSE_FORMAT') from None
        value = match[1].rstrip(';').strip()
        if value.startswith('(') and value.endswith(')'):
            value = value[1:-1]
        elif value.endswith(')') and not body.startswith('var '):
            value = value[:-1]
        parsed = json.loads(value)
    if not isinstance(parsed, (dict, list, str)):
        raise Failure('FINANCE_RESPONSE_FORMAT')
    return parsed


def trading_date(value):
    if not isinstance(value, str):
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return dt.date.fromisoformat(value).isoformat()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})?", value):
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    return None


def close_points(rows):
    points = {}
    conflicts = set()
    for date, close in rows:
        day = trading_date(date)
        if day is None:
            continue
        try:
            if isinstance(close, bool):
                continue
            value = float(close)
            if not 0 < value < float('inf'):
                continue
            if day in points and points[day] != value:
                conflicts.add(day)
            points[day] = value
        except (ValueError, TypeError):
            continue
    for day in conflicts:
        points.pop(day, None)
    return points, conflicts


def financial_quote(name, code, unit, target, rows, source, url, proof, *, max_lookback_days=None):
    points, conflicts = close_points(rows)
    current = points.get(target)
    previous_dates = sorted(day for day in points if day < target)
    previous = previous_dates[-1] if previous_dates else None
    quote = dict(name=name, code=code, unit=unit, date=target, value=current, change=None, source=source, url=url,
                 basis='不复权日线收盘' if code not in ('DXY', 'USD/CNY') else '日线收盘', retrieved_at=proof['retrieved_at'], evidence=[proof['file']])
    if proof.get('sha256'):
        quote['evidence_sha256'] = proof['sha256']
    if target in conflicts:
        quote.update(status='missing', missing_reason='来源对同一日期返回多个不同收盘值')
    elif current is None:
        if previous:
            target_day = dt.date.fromisoformat(target)
            latest_day = dt.date.fromisoformat(previous)
            age_days = (target_day - latest_day).days
            if latest_day >= (previous_months(target_day) if max_lookback_days is None else target_day - dt.timedelta(days=max_lookback_days)):
                prev2_dates = [day for day in previous_dates if day < previous]
                prev2 = prev2_dates[-1] if prev2_dates else None
                quote.update(date=previous, value=points[previous], status='latest_available',
                             target_date=target, target_status='missing',
                             target_missing_reason='未取得目标日有效收盘，沿用最近有效交易日收盘',
                             quote_age_days=age_days, reference_policy='latest_available_in_three_month_window' if max_lookback_days is None else 'latest_available_within_requested_window')
                if prev2:
                    quote.update(previous_date=prev2, previous_value=points[prev2],
                                 change=(points[previous] / points[prev2] - 1) * 100, change_method='calculated')
                else:
                    quote['change_method'] = 'missing_previous'
            else:
                quote.update(status='missing', missing_reason='目标日收盘值未在本次来源响应中核实，且回查窗口内无有效收盘')
        else:
            quote.update(status='missing', missing_reason='目标日收盘值未在本次来源响应中核实；不据此推定休市')
    elif previous:
        quote.update(status='available', previous_date=previous, previous_value=points[previous],
                     change=(current / points[previous] - 1) * 100, change_method='calculated')
    else:
        quote.update(status='available', change_method='missing_previous')
    if code == 'USD/CNY':
        quote['decimals'] = 4
    return quote


# Multi-source backup daily lines (unadjusted closes), requested only after the
# primary source fails or lacks the target trading day.
BACKUP_SECID = {'sh600938': '1.600938', 'hk00883': '116.00883', 'sh601857': '1.601857', 'sh600028': '1.600028',
                'sh000001': '1.000001', 'DINIW': '100.UDI'}
BACKUP_ENDPOINT = 'https://push2his.eastmoney.com/api/qt/stock/kline/get'
QQ_MIRROR_ENDPOINT = 'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get'
SINA_STOCK_ENDPOINT = 'https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData'
SOHU_STOCK_ENDPOINT = 'https://q.stock.sohu.com/hisHq'
SOHU_CODES = {'sh600938': 'cn_600938', 'sh601857': 'cn_601857', 'sh600028': 'cn_600028', 'sh000001': 'zs_000001'}
FRANKFURTER_ENDPOINT = 'https://api.frankfurter.dev/v1'
BROWSER_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'


def backup_rows(symbol, raw):
    """Unadjusted daily closes from Eastmoney backup response: 'date,open,close,high,low'."""
    parsed = json.loads(raw.decode('utf-8-sig'))
    data = parsed.get('data') if isinstance(parsed, dict) else None
    if not isinstance(data, dict) or str(data.get('code')) != BACKUP_SECID[symbol].split('.', 1)[1] or not isinstance(data.get('klines'), list):
        raise Failure('FINANCE_BACKUP_RESPONSE_INVALID')
    return [(parts[0], parts[2]) for line in data['klines'] if isinstance(line, str) and len(parts := line.split(',')) >= 3]


def sina_stock_rows(raw):
    """Unadjusted daily closes from Sina CN_MarketData.getKLineData JSON array."""
    parsed = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(parsed, list) or not parsed or not all(isinstance(r, dict) and 'day' in r and 'close' in r for r in parsed[:3]):
        raise Failure('FINANCE_BACKUP_RESPONSE_INVALID')
    return [(r.get('day'), r.get('close')) for r in parsed if isinstance(r, dict)]


def sohu_stock_rows(symbol, raw):
    """Unadjusted daily closes from Sohu hisHq JSON array: [date, open, close, ...]."""
    parsed = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], dict):
        raise Failure('FINANCE_BACKUP_RESPONSE_INVALID')
    entry = parsed[0]
    expected = SOHU_CODES.get(symbol)
    if entry.get('status') != 0 or (expected and entry.get('code') != expected) or not isinstance(entry.get('hq'), list):
        raise Failure('FINANCE_BACKUP_RESPONSE_INVALID')
    return [(row[0], row[2]) for row in entry['hq'] if isinstance(row, list) and len(row) >= 3]


def frankfurter_fx_rows(raw):
    """Daily USD/CNY reference closes from ECB/Frankfurter JSON."""
    parsed = json.loads(raw.decode('utf-8-sig'))
    rates = parsed.get('rates') if isinstance(parsed, dict) else None
    if not isinstance(parsed, dict) or parsed.get('base') != 'USD' or not isinstance(rates, dict):
        raise Failure('FINANCE_BACKUP_RESPONSE_INVALID')
    return [(day, str(vals['CNY'])) for day, vals in rates.items() if isinstance(vals, dict) and 'CNY' in vals]


def parse_finance_rows(code, symbol, raw):
    parsed = jsonp(raw)
    if isinstance(parsed, dict) and isinstance(parsed.get('data'), dict) and 'klines' in parsed['data']:
        return backup_rows(symbol, raw)  # Eastmoney backup original
    if isinstance(parsed, dict) and parsed.get('base') == 'USD' and isinstance(parsed.get('rates'), dict):
        return frankfurter_fx_rows(raw)  # ECB/Frankfurter FX backup original
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        if 'hq' in parsed[0]:
            return sohu_stock_rows(symbol, raw)  # Sohu backup original
        if 'day' in parsed[0] and 'close' in parsed[0]:
            return sina_stock_rows(raw)  # Sina stock/index backup original
    if code not in ('DXY', 'USD/CNY'):
        if not isinstance(parsed, dict) or str(parsed.get('code')) != '0':
            raise Failure('FINANCE_RESPONSE_INVALID')
        series = parsed['data'][symbol]
        if 'day' not in series:
            # Never silently substitute qfq/hfq adjusted closes.
            raise Failure('UNADJUSTED_CLOSE_UNAVAILABLE')
        return [(row[0], row[2]) for row in series['day'] if isinstance(row, list) and len(row) >= 3]
    if isinstance(parsed, str):
        # Sina publishes dated CSV in a quoted JSONP string. Documented
        # source fixture: date,open,low,high,close,(optional extra).
        rows = [parts for record in parsed.split('|') if len(parts := record.split(',')) >= 5]
        return [(row[0], row[4]) for row in rows]
    if isinstance(parsed, list):
        return [(row.get('day', row.get('date')), row.get('close')) for row in parsed if isinstance(row, dict)]
    raise Failure('FX_HISTORY_ENCODING_UNSUPPORTED')


def quote_with_history(project, target, spec, rows, source, url, proof):
    name, code, symbol, unit = spec
    target = str(target)
    quote = financial_quote(name, code, unit, target, rows, source, url, proof)
    folder = Path(os.getenv('ENERGY_DAILY_QUOTE_HISTORY') or project.parent / '.energy-daily-quotes')
    index_name = symbol + '-' + proof['sha256'] + '.json'
    live, blocked = close_points(rows)
    documented = [day for day in live.keys() | blocked if day <= target]
    if documented:
        try:
            save(folder / target / index_name, {'as_of': target, 'date': max(documented), 'symbol': symbol,
                 'raw': str((project / proof['file']).resolve()), 'sha256': proof['sha256'],
                 'retrieved_at': proof['retrieved_at']})
        except OSError:
            quote['history_index_status'] = 'WRITE_UNAVAILABLE'
    if quote['status'] == 'available' or quote.get('missing_reason') == '来源对同一日期返回多个不同收盘值':
        return quote
    target_day = dt.date.fromisoformat(target)
    earliest = previous_months(target_day).isoformat()
    observed = {d:v for d,v in live.items() if earliest <= d < target}
    archives = {}
    current_day = target_day
    while current_day.isoformat() >= earliest:
        as_of = current_day.isoformat()
        current_day -= dt.timedelta(days=1)
        for index in sorted((folder / as_of).glob(symbol + '-*.json')):
            try:
                entry = load(index)
                if (entry['as_of'] != as_of or entry['symbol'] != symbol
                        or not earliest <= entry['date'] <= target or entry['sha256'] in archives):
                    continue
                raw_path = Path(entry['raw'])
                if raw_path.stat().st_size > 4 * 1024 * 1024:
                    continue
                raw = raw_path.read_bytes()
                if digest(raw) != entry['sha256']:
                    continue
                points, ambiguous = close_points(parse_finance_rows(code, symbol, raw))
                if entry['date'] not in points and entry['date'] not in ambiguous:
                    continue
                points = {d:v for d,v in points.items() if earliest <= d <= entry['date'] and d < target}
                blocked.update(d for d in ambiguous if earliest <= d <= entry['date'] and d < target)
                for d,value in points.items():
                    if d in observed and observed[d] != value:
                        blocked.add(d)
                    observed[d] = value
                archives[entry['sha256']] = (points, entry)
            except (OSError, ValueError, KeyError, TypeError, Failure):
                continue
    usable = observed.keys() - blocked
    best = max(usable, default=None)
    if best is None or best in live:
        quote = financial_quote(name, code, unit, target, [(d,v) for d,v in live.items() if d not in blocked], source, url, proof)
    else:
        for sha,(points,entry) in archives.items():
            if best not in points:
                continue
            try:
                raw = Path(entry['raw']).read_bytes()
            except OSError:
                continue
            if digest(raw) != sha:
                continue
            relative = 'sources/prior-' + symbol + '-' + sha + '.json'
            path = project / relative
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(raw)
            quote = financial_quote(name, code, unit, target, [(d,v) for d,v in points.items() if d not in blocked],
                                    source, url, {'file':relative, 'sha256':sha, 'retrieved_at':entry['retrieved_at']})
            quote.update(current_response=dict(proof), reference_source='previous_verified_response')
            break
        else:
            quote = financial_quote(name, code, unit, target, [(d,v) for d,v in live.items() if d not in blocked], source, url, proof)
    if blocked:
        quote['conflicting_dates'] = sorted(blocked)
        if quote['value'] is None:
            quote['missing_reason'] = '来源收盘记录冲突，未取得其他可核实报价'

    return quote


def acquire_finance(project, publication, budget=60, target_date=None):
    target = target_date or previous_weekday(publication).isoformat()
    target_day = dt.date.fromisoformat(target)
    start_day = previous_months(target_day)
    deadline = time.monotonic() + budget

    def backup_channels(code, symbol):
        channels = []
        if code not in ('DXY', 'USD/CNY'):
            channels.append(('qq-mirror', '腾讯证券', 'https://gu.qq.com/' + symbol, QQ_MIRROR_ENDPOINT,
                             {'param': symbol + ',day,,,320,'}, {'User-Agent': BROWSER_UA}, 2,
                             lambda raw: parse_finance_rows(code, symbol, raw)))
        if symbol in BACKUP_SECID:
            # Eastmoney occasionally resets single connections; retry up to 3 times with short backoff and browser headers.
            channels.append(('eastmoney', '东方财富', 'https://quote.eastmoney.com/', BACKUP_ENDPOINT,
                             {'secid': BACKUP_SECID[symbol], 'fields1': 'f1,f2,f3',
                              'fields2': 'f51,f52,f53,f54,f55', 'klt': '101', 'fqt': '0', 'end': '20500101', 'lmt': '120'},
                             {'User-Agent': BROWSER_UA, 'Referer': 'https://quote.eastmoney.com/', 'Connection': 'close'}, 3,
                             lambda raw: backup_rows(symbol, raw)))
        if code not in ('DXY', 'USD/CNY') and symbol.startswith('sh'):
            channels.append(('sina-stock', '新浪财经', 'https://finance.sina.com.cn/realstock/company/' + symbol + '/nc.shtml',
                             SINA_STOCK_ENDPOINT, {'symbol': symbol, 'scale': '240', 'ma': 'no', 'datalen': '120'},
                             {'User-Agent': BROWSER_UA, 'Referer': 'https://finance.sina.com.cn/'}, 2,
                             sina_stock_rows))
        if symbol in SOHU_CODES:
            sohu_end = (target_day + dt.timedelta(days=1)).strftime('%Y%m%d')
            channels.append(('sohu', '搜狐证券', 'https://q.stock.sohu.com/', SOHU_STOCK_ENDPOINT,
                             {'code': SOHU_CODES[symbol], 'start': start_day.strftime('%Y%m%d'), 'end': sohu_end},
                             {'User-Agent': BROWSER_UA, 'Referer': 'https://q.stock.sohu.com/'}, 2,
                             lambda raw: sohu_stock_rows(symbol, raw)))
        if code == 'USD/CNY':
            fx_url = f'{FRANKFURTER_ENDPOINT}/{start_day.isoformat()}..{target}'
            channels.append(('ecb', '欧洲央行（Frankfurter）', 'https://www.frankfurter.dev/', fx_url,
                             {'base': 'USD', 'symbols': 'CNY'}, {'User-Agent': BROWSER_UA}, 2,
                             frankfurter_fx_rows))
        return channels

    def fetch(spec):
        name, code, symbol, unit = spec
        client = Client(deadline, timeout=6)
        url = 'https://gu.qq.com/' + symbol if code not in ('DXY', 'USD/CNY') else 'https://finance.sina.com.cn/money/forex/hq/' + ('USDCNY' if code == 'USD/CNY' else 'DINIW') + '.shtml'
        primary_quote = None
        reason = None
        try:
            if code not in ('DXY', 'USD/CNY'):
                endpoint = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
                raw = client.get(endpoint, params={'param': symbol + ',day,,,320,'}, redirects=0, retries=2, retry_delay=0.5)
                rows = parse_finance_rows(code, symbol, raw)
                proof = evidence(project, 'finance-' + symbol + '.json', raw, endpoint, source='腾讯证券', series=symbol)
                primary_quote = quote_with_history(Path(project), target, spec, rows, '腾讯证券', url, proof)
            else:
                endpoint = 'https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var%20_energy_daily=/NewForexService.getDayKLine'
                raw = client.get(endpoint, params={'symbol': symbol}, redirects=0, retries=2, retry_delay=0.5)
                rows = parse_finance_rows(code, symbol, raw)
                proof = evidence(project, 'finance-' + symbol + '.json', raw, endpoint, source='新浪财经', series=symbol)
                primary_quote = quote_with_history(Path(project), target, spec, rows, '新浪财经', url, proof)
            if primary_quote['status'] == 'available':
                return primary_quote
            reason = 'PRIMARY_TARGET_DATE_MISSING'
        except Exception as exc:
            reason = exc.code if isinstance(exc, Failure) else 'FINANCE_SOURCE_UNAVAILABLE'

        backup_errors = []
        best_backup = None
        for tag, src_name, src_url, ep, params, hdrs, retry_cnt, parser in backup_channels(code, symbol):
            if deadline - time.monotonic() <= 1.5:
                break
            try:
                raw = Client(deadline, timeout=6).get(ep, params=params, redirects=0, retries=retry_cnt, retry_delay=0.4, headers=hdrs)
                rows = parser(raw)
                proof = evidence(project, f'finance-{symbol}-backup-{tag}.json', raw, ep, source=src_name, series=symbol,
                                 primary_source_failure=reason)
                cand = quote_with_history(Path(project), target, spec, rows, src_name, src_url, proof)
                cand.update(source_role='backup', primary_source_failure=reason)
                if cand['status'] == 'available':
                    return cand
                if cand.get('value') is not None and (best_backup is None or cand.get('date', '') > best_backup.get('date', '')):
                    best_backup = cand
            except Exception as backup_exc:
                code_str = backup_exc.code if isinstance(backup_exc, Failure) else 'FINANCE_BACKUP_UNAVAILABLE'
                backup_errors.append(f'{tag}:{code_str}')

        if primary_quote is not None:
            if best_backup is not None and (primary_quote.get('value') is None or best_backup.get('date', '') > primary_quote.get('date', '')):
                return best_backup
            return primary_quote
        if best_backup is not None:
            return best_backup

        backup_reason = ';'.join(backup_errors) if backup_errors else None
        unavail = {'status': 'missing', 'reason': reason, 'target_date': target}
        if backup_reason:
            unavail['backup_reason'] = backup_reason
        proof = evidence(project, 'finance-' + symbol + '-unavailable.json', json.dumps(unavail).encode(), url)
        # A failed request is treated like a response without recent rows: the
        # task's earlier verified originals of the same source may supply the
        # latest close, dated as such. Nothing is carried forward as target-day data.
        quote = quote_with_history(Path(project), target, spec, [], '腾讯证券' if code not in ('DXY', 'USD/CNY') else '新浪财经', url, proof)
        if backup_reason:
            quote['backup_source_failure'] = backup_reason
        if quote['value'] is None:
            quote['missing_reason'] = '本次固定来源未能取得目标日可核实收盘数据：' + reason
        else:
            quote['target_status'] = 'provider_failed'
            quote['target_missing_reason'] = '本次固定来源请求失败（' + reason + '），沿用此前已核验的最近有效交易日收盘'
        return quote

    closures = exchange_closures()
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        quotes = [apply_exchange_calendar(quote, spec[2], target, closures)
                  for spec, quote in zip(STOCKS + FX, pool.map(fetch, STOCKS + FX))]
    result = {'data_date': target, 'stocks': quotes[:5], 'fx': quotes[5:], 'retrieved_at': now().isoformat()}
    save(Path(project) / 'financial.json', result)
    return result


def retarget_finance(project, target_date):
    """Recompute financial.json on cached source evidence when global holiday rollback changes data_date."""
    project = Path(project)
    existing = json.loads((project / 'financial.json').read_text(encoding='utf-8'))
    if existing.get('data_date') == target_date:
        return existing
    spec_by_code = {code: (name, code, symbol, unit) for name, code, symbol, unit in STOCKS + FX}
    quotes = []
    for old in existing['stocks'] + existing['fx']:
        name, code, symbol, unit = spec_by_code[old['code']]
        ev_file = old['evidence'][0]
        proof = {'retrieved_at': old['retrieved_at'], 'file': ev_file, 'sha256': old.get('evidence_sha256')}
        if not ev_file.endswith('-unavailable.json') and (project / ev_file).is_file():
            raw = (project / ev_file).read_bytes()
            rows = parse_finance_rows(code, symbol, raw)
            quotes.append(financial_quote(name, code, unit, target_date, rows, old['source'], old['url'], proof))
        else:
            q = financial_quote(name, code, unit, target_date, [], old['source'], old['url'], proof)
            if old.get('missing_reason'):
                q['missing_reason'] = old['missing_reason']
            quotes.append(q)
    result = {'data_date': target_date, 'stocks': quotes[:5], 'fx': quotes[5:], 'retrieved_at': existing.get('retrieved_at', now().isoformat())}
    save(project / 'financial.json', result)
    return result


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip, self.active, self.parts, self.paragraphs, self.links = 0, False, [], [], []
        self.title_parts, self.in_title, self.published = [], False, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ('script', 'style', 'nav', 'footer', 'header'):
            self.skip += 1
        if tag == 'title':
            self.in_title = True
        if tag == 'p' and not self.skip:
            self.active, self.parts = True, []
        if tag == 'a' and attrs.get('href'):
            self.links.append(attrs['href'])
        if tag == 'meta' and (attrs.get('property') in ('article:published_time', 'og:published_time') or attrs.get('name', '').lower() in ('pubdate', 'publishdate', 'publishdate', 'date')):
            self.published = attrs.get('content')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'nav', 'footer', 'header'):
            self.skip = max(0, self.skip - 1)
        if tag == 'title':
            self.in_title = False
        if tag == 'p':
            text = ' '.join(' '.join(self.parts).split())
            if self.active and len(text) >= 45:
                self.paragraphs.append(text)
            self.active = False

    def handle_data(self, value):
        if self.in_title:
            self.title_parts.append(value)
        if self.active and not self.skip:
            self.parts.append(value)


def timestamp(value):
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        # A date-only item on edition day cannot establish a pre-cutoff time.
        if parsed.tzinfo is None:
            if len(value) <= 10:
                return None
            parsed = parsed.replace(tzinfo=BEIJING)
        return parsed
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(value)
            return parsed if parsed.tzinfo else None
        except (ValueError, TypeError):
            return None


def feed_items(raw, source, cutoff):
    result = []
    root = ET.fromstring(raw)
    for item in root.findall('.//item')[:80]:
        title = item.findtext('title', '').strip()
        date = timestamp(item.findtext('pubDate'))
        url = item.findtext('link', '').strip()
        if not date or not cutoff - dt.timedelta(days=7) <= date <= cutoff or not url.startswith('https://'):
            continue
        if not ENERGY.search(title):
            continue
        result.append({'original_title': title, 'url': url, 'published_at': date.isoformat(), 'published': date.astimezone(BEIJING).date().isoformat(), 'source': source})
    return result


def acquire_news(project, publication, cutoff, budget=90):
    deadline, candidates, errors = time.monotonic() + budget, [], []
    for source, feed in FEEDS:
        try:
            raw = Client(deadline).get(feed, redirects=2, allowed_hosts=NEWS_HOSTS, compressed=True)
            evidence(project, 'feed-' + re.sub(r'\W', '-', source) + '.xml', raw, feed)
            candidates.extend(feed_items(raw, source, cutoff))
        except Exception as exc:
            errors.append({'source': source, 'error_code': exc.code if isinstance(exc, Failure) else 'NEWS_FEED_INVALID'})
    # Pages already published by this task are excluded before the fetch slots are
    # assigned, so a quiet day still spends its requests on unpublished stories.
    # An unreadable publication index is handled later (quotes-only edition).
    published = news_history.used_urls(Path(project), publication.isoformat(), [])
    unique, kept_tokens = {}, []
    for item in sorted(candidates, key=lambda x: timestamp(x['published_at']), reverse=True):
        key = re.sub(r'\W', '', item['original_title']).casefold()
        tokens = title_tokens(item['original_title'])
        # The newest report of an event is kept; later-listed retellings are skipped.
        if key not in unique and item['url'] not in published and not same_event(tokens, kept_tokens):
            unique[key] = item
            kept_tokens.append(tokens)
    # Discover at most 24 titles, fetch only the small batch needed for 3+5.
    # Extra margins allow one unavailable/duplicate story in either section.
    selected = list(unique.values())[:24]

    def fetch(pair):
        index, item = pair
        try:
            raw = Client(deadline, timeout=18).get(item['url'], redirects=2, limit=2 * 1024 * 1024, allowed_hosts=NEWS_HOSTS, compressed=True)
            page = Page()
            page.feed(raw.decode('utf-8', 'replace'))
            paragraphs = [p for p in page.paragraphs if len(p) < 5000]
            if not paragraphs:
                raise Failure('NEWS_ORIGINAL_BODY_UNAVAILABLE')
            proof = evidence(project, 'article-%02d.html' % index, raw, item['url'])
            return dict(item, id='article-%02d' % index, retrieved_at=proof['retrieved_at'], evidence=[proof['file']], evidence_sha256=proof['sha256'],
                        paragraphs=paragraphs, suggested_section='market_news' if MARKET.search(item['original_title']) else 'company_news')
        except Exception:
            return None

    market_indexes = [i for i, item in enumerate(selected) if MARKET.search(item['original_title'])]
    company_indexes = [i for i, item in enumerate(selected) if not MARKET.search(item['original_title'])]
    initial = sorted(set(market_indexes[:4] + company_indexes[:6]))
    remaining = [i for i in range(len(selected)) if i not in initial]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        articles = [item for item in pool.map(fetch, [(i, selected[i]) for i in initial]) if item]
        for offset in (0, 4):
            if sum(item['suggested_section'] == 'market_news' for item in articles) >= 3 and sum(item['suggested_section'] == 'company_news' for item in articles) >= 5:
                break
            extra = remaining[offset:offset + 4]
            articles.extend(item for item in pool.map(fetch, [(i, selected[i]) for i in extra]) if item)
    # Site furniture repeats across pages: other stories' headlines, author notes,
    # promotions. A paragraph found in two fetched pages, or equal to a listed
    # headline, is not part of any single story. The saved original is untouched.
    seen = {}
    for item in articles:
        for paragraph in set(item['paragraphs']):
            seen[paragraph] = seen.get(paragraph, 0) + 1
    headlines = {re.sub(r'\W', '', entry['original_title']).casefold() for entry in candidates}
    for item in articles:
        paragraphs = item.pop('paragraphs')
        own = [p for p in paragraphs if seen[p] == 1 and re.sub(r'\W', '', p).casefold() not in headlines]
        item['body'] = '\n'.join((own or paragraphs)[:14])[:10000]
    articles.sort(key=lambda item: timestamp(item['published_at']), reverse=True)
    result = {'publication_date': publication.isoformat(), 'news_as_of': cutoff.isoformat(), 'retrieved_at': now().isoformat(), 'articles': articles,
              'source_failures': errors, 'automatic_fetch_is_not_editorial_verification': True}
    save(Path(project) / 'research.json', result)
    write_summary_tasks(project, result)
    return result


def write_summary_tasks(project, result):
    articles = sorted(result['articles'], key=lambda item: timestamp(item['published_at']), reverse=True)
    for item in articles:
        if item.get('suggested_section') not in ('market_news', 'company_news'):
            item['suggested_section'] = 'market_news' if MARKET.search(item['original_title']) else 'company_news'
    market_items = [item for item in articles if item['suggested_section'] == 'market_news'][:3]
    company_items = [item for item in articles if item['suggested_section'] == 'company_news'][:5]
    compact = {'publication_date': result['publication_date'], 'news_as_of': result['news_as_of'],
               'section_assignment': 'suggested_section 只是按标题关键词的初判；写入 news.json 时由编辑按内容归入 market_news 或 company_news',
               'length_rule': '通常两三句话，每句以句号结尾；第一句写清谁做了什么和关键数字，长图只显示开头的完整句子，长度由程序处理',
               'number_rule': '摘要中的数字须能在该条原文中找到，可作万、亿换算，不做单位换算；找不到来源的条目构建时自动剔除',
               'market_news': [dict(item, body=item['body'][:4500]) for item in market_items],
               'company_news': [dict(item, body=item['body'][:4500]) for item in company_items],
               'additional_candidates': [{'id': item['id'], 'title': item['original_title'], 'section': item['suggested_section']} for item in articles if item not in market_items + company_items]}
    save(Path(project) / 'summary-tasks.json', compact)
    return compact
