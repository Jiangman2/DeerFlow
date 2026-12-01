"""JKX dated history and exact original units/calculations, with explicit gaps."""
from __future__ import annotations

import calendar
import datetime as dt
import json
import math
import os
from pathlib import Path
import shutil
import time

from common import Client, Failure, ROOT, credentials, digest, load, now, save

SPECS = {
    'LD0221': ('oil', '布伦特原油期货', '美元/桶'), 'XA0008': ('oil', '布伦特原油现货', '美元/桶'),
    'NY0121': ('oil', 'WTI 原油期货', '美元/桶'), 'NY0421': ('gas', 'Henry Hub', '美元/百万BTU'),
    'XA0942': ('gas', 'JKM', '美元/百万BTU'), 'LD1221': ('gas', 'TTF', '美元/百万BTU'),
}
FREIGHT = ['LPGD59', 'LPGD60', 'LPG1225', 'LPG1224', 'LPG1179', 'LPG1177', 'LPG1227', 'LPG1226']
NAMES = ['西非-中国（整船）', '西非-中国（美元/桶）', '阿曼湾-中国（整船）', '阿曼湾-中国（美元/桶）',
         '美湾-中国（整船）', '美湾-中国（美元/桶）', '波斯湾-中国（整船）', '波斯湾-中国（美元/桶）']
HOLIDAYS = {'周六', '周日', '休市', '节假日', '假日'}
MISSING = {'', '-', '--', '暂无', '暂无数据', '未更新'}
CORE_OIL_GAS = tuple(SPECS.keys())
MARKET_REFERENCE_LOOKBACK_DAYS = 10


def previous_weekday(day):
    """Anchor publication date to the latest weekday (Mon->Fri, Sun->Fri, Tue-Sat->prev day)."""
    offset = 3 if day.weekday() == 0 else 2 if day.weekday() == 6 else 1
    return day - dt.timedelta(days=offset)


def previous_months(day, count=3):
    year, month = divmod(day.year * 12 + day.month - 1 - count, 12)
    return dt.date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _reject_json_constant(token):
    raise ValueError('invalid json constant: %s' % token)


def _strip_stray_commas(text):
    """Channel 1: strip redundant leading, duplicate, and trailing commas outside string literals."""
    out, in_string, escaped, last_sig = [], False, False, ''
    for ch in text:
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
                last_sig = '"'
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            continue
        if ch == ',':
            if last_sig in ('', '{', '[', ','):
                continue
            out.append(ch)
            last_sig = ','
            continue
        if ch in ('}', ']'):
            if last_sig == ',':
                idx = len(out) - 1
                while idx >= 0 and out[idx].isspace():
                    idx -= 1
                if idx >= 0 and out[idx] == ',':
                    del out[idx]
            out.append(ch)
            last_sig = ch
            continue
        out.append(ch)
        if not ch.isspace():
            last_sig = ch
    return ''.join(out)


def _tokenize_outside_strings(text):
    """Lightweight JSON lexer keeping string literals verbatim for safe comma/bracket repair."""
    tokens, n, i = [], len(text), 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            j = i + 1
            while j < n and text[j].isspace():
                j += 1
            tokens.append(('WS', text[i:j]))
            i = j
            continue
        if ch == '"':
            j = i + 1
            escaped = False
            while j < n:
                c = text[j]
                if escaped:
                    escaped = False
                elif c == '\\':
                    escaped = True
                elif c == '"':
                    j += 1
                    break
                j += 1
            tokens.append(('STR', text[i:j]))
            i = j
            continue
        if ch in '{}[]:,()':
            tokens.append(('PUNC', ch))
            i += 1
            continue
        j = i + 1
        while j < n and not text[j].isspace() and text[j] not in '{}[]:,()"':
            j += 1
        tokens.append(('ATOM', text[i:j]))
        i = j
    return tokens


def _insert_missing_commas(text):
    """Channel 2: insert missing commas only at unambiguous JSON object/member boundaries."""
    tokens = _tokenize_outside_strings(text)
    sig_pos = [idx for idx, (kind, _) in enumerate(tokens) if kind != 'WS']
    insert_before = set()
    for pos_i in range(len(sig_pos) - 1):
        p_idx, c_idx = sig_pos[pos_i], sig_pos[pos_i + 1]
        p_kind, p_val = tokens[p_idx]
        c_kind, c_val = tokens[c_idx]
        prev_before = tokens[sig_pos[pos_i - 1]] if pos_i > 0 else (None, None)
        next_after = tokens[sig_pos[pos_i + 2]] if pos_i + 2 < len(sig_pos) else (None, None)
        if p_kind == 'PUNC' and p_val == '}' and c_kind == 'PUNC' and c_val == '{':
            insert_before.add(c_idx)
        elif c_kind == 'STR' and next_after == ('PUNC', ':'):
            if p_kind == 'PUNC' and p_val in ('}', ']'):
                insert_before.add(c_idx)
            elif p_kind == 'STR' and prev_before in (('PUNC', ':'), ('PUNC', ','), ('PUNC', '[')):
                insert_before.add(c_idx)
            elif p_kind == 'ATOM' and prev_before in (('PUNC', ':'), ('PUNC', ','), ('PUNC', '[')):
                insert_before.add(c_idx)
    out = []
    for idx, (_, val) in enumerate(tokens):
        if idx in insert_before:
            out.append(',')
        out.append(val)
    return ''.join(out)


def _repair_outer_brackets(text):
    """Channel 3: yield bounded outer bracket-only repair candidates; never rescue truncated arrays."""
    candidates = []
    def add(candidate):
        c = candidate.strip()
        if c and c != text and c not in candidates:
            candidates.append(c)

    trimmed = text.strip()
    if trimmed.endswith(';'):
        trimmed = trimmed[:-1].strip()
        add(trimmed)
    # Strip one redundant outer (...) or {{...}} wrapper.
    if trimmed.startswith('(') and trimmed.endswith(')'):
        add(trimmed[1:-1])
    if trimmed.startswith('{{') and trimmed.endswith('}}'):
        add(trimmed[1:-1])

    # Scan bracket balance outside strings on trimmed text.
    in_string, escaped, stack = False, False, []
    seen_close_array = False
    first_root_end = None
    last_sig = ''
    for idx, ch in enumerate(trimmed):
        if in_string:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
                last_sig = '"'
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == '{':
            stack.append('}')
            last_sig = ch
        elif ch == '[':
            stack.append(']')
            last_sig = ch
        elif ch in ('}', ']'):
            if ch == ']':
                seen_close_array = True
            if stack and stack[-1] == ch:
                stack.pop()
                if not stack and first_root_end is None:
                    first_root_end = idx
            elif first_root_end is None:
                first_root_end = -1  # mismatched inner bracket
            last_sig = ch
        elif not ch.isspace():
            last_sig = ch

    # Case A: complete root closed, followed only by a single stray '}' or ']'.
    if not in_string and first_root_end is not None and first_root_end >= 0:
        trailing = trimmed[first_root_end + 1:].strip()
        if trailing in ('}', ']'):
            add(trimmed[:first_root_end + 1])

    # Case B: only the outermost '}' is missing AFTER the data array has closed cleanly.
    if not in_string and stack == ['}'] and seen_close_array and last_sig not in (':', ',', '{', '['):
        add(trimmed + '}')

    return candidates


def _unwrap_provider_dict(payload):
    if isinstance(payload, dict):
        return payload
    if (isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict)
            and 'errcode' in payload[0] and 'data' in payload[0]):
        return payload[0]
    return None


def _repair_provider_json(text):
    """Backward-compatible helper exposing stray-comma stripping."""
    return _strip_stray_commas(text)


def parse_provider_json(raw, *, return_mode=False):
    """Parse provider JSON strictly first, then retry bounded comma/bracket-only repair channels."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode('utf-8-sig')
        except UnicodeDecodeError:
            try:
                text = bytes(raw).decode('gb18030')
            except UnicodeDecodeError:
                raise Failure('PROVIDER_RESPONSE_INVALID') from None
    elif isinstance(raw, str):
        text = raw.lstrip('\ufeff')
    else:
        raise Failure('PROVIDER_RESPONSE_INVALID')
    text = text.strip()
    if not text:
        raise Failure('PROVIDER_RESPONSE_INVALID')

    def try_load(candidate, *, strict, allow_unwrap=False):
        try:
            obj = json.loads(candidate, strict=strict, parse_constant=_reject_json_constant)
        except ValueError:
            return None
        return _unwrap_provider_dict(obj) if allow_unwrap else (obj if isinstance(obj, dict) else None)

    # Channel 0: standard strict JSON (dict only, zero transformation).
    try:
        strict_obj = json.loads(text, parse_constant=_reject_json_constant)
        if isinstance(strict_obj, dict):
            return (strict_obj, 'strict') if return_mode else strict_obj
    except ValueError:
        pass

    # Channel 1: strip stray/duplicate/trailing commas outside strings.
    c1 = _strip_stray_commas(text)
    parsed = try_load(c1, strict=False)
    if parsed is not None:
        return (parsed, 'strip_commas') if return_mode else parsed

    # Channel 2: also insert missing commas at unambiguous member/object boundaries.
    c2 = _strip_stray_commas(_insert_missing_commas(c1))
    if c2 != c1:
        parsed = try_load(c2, strict=False)
        if parsed is not None:
            return (parsed, 'fix_commas') if return_mode else parsed

    # Channel 3: bounded outer bracket-only fixes (single-item array wrapper, (...) / {{...}}, 1 extra/missing closing root brace).
    parsed = try_load(c2, strict=False, allow_unwrap=True)
    if parsed is not None:
        return (parsed, 'fix_brackets_and_commas') if return_mode else parsed
    for candidate in _repair_outer_brackets(c2):
        fixed = _strip_stray_commas(_insert_missing_commas(_strip_stray_commas(candidate)))
        parsed = try_load(fixed, strict=False, allow_unwrap=True)
        if parsed is not None:
            return (parsed, 'fix_brackets_and_commas') if return_mode else parsed

    raise Failure('PROVIDER_RESPONSE_INVALID')


def contracted_rows(payload):
    monitored = set(SPECS) | set(FREIGHT)
    keys = ('code_name', 'item', 'value_date', 'unit', 'close')
    return [{k: item[k] for k in keys if k in item} for item in payload['data']
            if isinstance(item, dict) and isinstance(item.get('code_name'), str) and item['code_name'] in monitored]


def normalize(payload, day, issues=None):
    if not isinstance(payload, dict) or str(payload.get('errcode')) != '0' or not isinstance(payload.get('data'), list):
        raise Failure('PROVIDER_RESPONSE_INVALID')
    if issues is None:
        issues = {}
    seen, invalid = {}, {}
    for item in contracted_rows(payload):
        code = item['code_name']
        if code in invalid:
            continue
        try:
            date = dt.datetime.strptime(item['value_date'].replace('/', '-'), '%Y-%m-%d').date().isoformat()
            unit = item['unit']
            if date != day:
                raise Failure('PROVIDER_DATE_MISMATCH')
            if not isinstance(unit, str) or not unit.strip() or code in SPECS and unit != SPECS[code][2]:
                raise Failure('PROVIDER_UNIT_MISMATCH')
            raw = str(item['close']).strip()
            try:
                number = float(raw)
            except ValueError:
                number = None
            value = number if number is not None and math.isfinite(number) and number > 0 else None
            status = 'available' if value is not None else 'non_trading' if raw in HOLIDAYS else 'missing'
            row = dict(code=code, date=date, value=value, status=status, unit=unit, item=str(item['item']), raw_close=raw)
            if code in seen and row != seen[code]:
                raise Failure('PROVIDER_CODE_CONFLICT')
            seen[code] = row
        except Failure as exc:
            invalid[code] = exc.code
        except (KeyError, TypeError, ValueError, AttributeError):
            invalid[code] = 'PROVIDER_ROW_INVALID'
    for code in invalid:
        seen.pop(code, None)
    issues.update(invalid)
    if payload['data']:
        for code in sorted((set(SPECS) | set(FREIGHT)) - seen.keys() - invalid.keys()):
            issues[code] = 'PROVIDER_CODE_ABSENT'
    return list(seen.values())


def valid_quote(row):
    return (isinstance(row, dict) and row.get('status') == 'available'
            and type(row.get('value')) in (int, float) and math.isfinite(row['value']) and row['value'] > 0)


def freight_reference_note(quote):
    if quote.get('status') != 'latest_available':
        return ''
    if quote.get('target_status') == 'non_trading':
        return '目标日休市；沿用最近有效报价 %s（距目标日 %d 天）' % (quote['date'], quote['quote_age_days'])
    return '按数据源发布节奏沿用最近有效报价 %s（距目标日 %d 天）' % (quote['date'], quote['quote_age_days'])


def market_reference_note(quote):
    if quote.get('status') != 'latest_available':
        return ''
    ts = quote.get('target_status')
    reason = '目标日休市' if ts == 'non_trading' else '目标日接口异常' if ts == 'provider_failed' else '目标日未更新'
    return '%s；沿用最近交易日 %s 报价（距目标日 %d 天）' % (reason, quote['date'], quote['quote_age_days'])


def resolve_effective_end(start, end, records, failures, max_lookback=MARKET_REFERENCE_LOOKBACK_DAYS):
    """Roll back only when all core oil/gas markets explicitly report non_trading on a non-failed day."""
    if end in failures:
        return end, ''
    core_on_end = [r for r in records if r['date'] == end and r['code'] in CORE_OIL_GAS]
    if len(core_on_end) < len(CORE_OIL_GAS) or not all(r.get('status') == 'non_trading' for r in core_on_end):
        return end, ''
    end_day = dt.date.fromisoformat(end)
    start_day = dt.date.fromisoformat(start)
    for offset in range(1, max_lookback + 1):
        candidate_day = end_day - dt.timedelta(days=offset)
        if candidate_day < start_day:
            break
        candidate = candidate_day.isoformat()
        if candidate in failures:
            continue
        core_on_day = [r for r in records if r['date'] == candidate and r['code'] in CORE_OIL_GAS]
        if any(valid_quote(r) for r in core_on_day):
            return candidate, '目标日（%s）全球/全市场休市，自动回退至最近有效交易日 %s' % (end, candidate)
    return end, ''


def freight_search_complete(quotes, start, end, failures, recheck_failures):
    failed_dates = set(failures) | set(recheck_failures)
    for quote in quotes:
        if quote['status'] == 'available':
            continue  # A valid target-day quote needs no historical reference.
        lower = quote['date'] if quote['status'] == 'latest_available' else start
        if any(lower <= date <= end for date in failed_dates):
            return False
    return True


def build(start, end, records, failures, *, reference_freight=True, reference_market=True, same_unit_history=True, legacy_calendar=False, row_issues=None, carry_on_failure=True):
    effective_end, holiday_roll_reason = resolve_effective_end(start, end, records, failures) if reference_market and legacy_calendar else (end, '')
    core_available_on_end = sum(1 for r in records if r['date'] == effective_end and r['code'] in CORE_OIL_GAS and valid_quote(r))
    end_failed = effective_end in failures
    snapshot = dict(data_date=effective_end, requested_data_date=end, start=start, end=end, retrieved_at=now().isoformat(),
                    oil=[], gas=[], freight=[],
                    history=dict(start=start, end=effective_end, single_day=False, oil=[], gas=[], freight=[]),
                    observations=records, acquisition_failures=failures)
    if holiday_roll_reason:
        snapshot['holiday_roll_reason'] = holiday_roll_reason
    failure_exposed = []
    for code in list(SPECS) + FREIGHT:
        rows = sorted((r for r in records if r['code'] == code and start <= r['date'] <= effective_end), key=lambda r: r['date'])
        current = next((r for r in rows if r['date'] == effective_end), None)
        kind, name, default_unit = SPECS[code] if code in SPECS else ('freight', NAMES[FREIGHT.index(code)], '万美元' if FREIGHT.index(code) % 2 == 0 else '美元/桶')
        problem = (row_issues or {}).get(effective_end, {}).get(code)
        blocked = problem is not None and problem != 'PROVIDER_CODE_ABSENT'
        selected = current
        if not blocked and reference_freight and kind == 'freight' and not valid_quote(current):
            selected = next((r for r in reversed(rows) if valid_quote(r)), current)
        elif not blocked and reference_market and kind in ('oil', 'gas') and not valid_quote(current) and (carry_on_failure and not legacy_calendar or not end_failed):
            if legacy_calendar:
                eligible = current is not None and (current['status'] == 'non_trading' or
                           current['status'] == 'missing' and core_available_on_end > 0)
                earliest = (dt.date.fromisoformat(effective_end) - dt.timedelta(days=MARKET_REFERENCE_LOOKBACK_DAYS)).isoformat()
            else:
                eligible = end_failed or current is None or current['status'] == 'non_trading' or current.get('raw_close') in MISSING
                earliest = start
            if eligible:
                selected = next((r for r in reversed(rows) if r['date'] >= earliest and valid_quote(r)), current)
        referenced = selected is not None and selected['date'] < effective_end and valid_quote(selected)
        quote_date = selected['date'] if referenced else effective_end
        unit = selected['unit'] if selected else default_unit
        previous = next((r for r in reversed(rows) if r['date'] < quote_date and valid_quote(r) and (not same_unit_history or r['unit'] == unit)), None)
        same = previous and previous['unit'] == unit
        value = selected['value'] if selected else None
        status = 'latest_available' if referenced else current['status'] if current else 'missing'
        quote = dict(name=name, code=code, unit=unit, date=quote_date, value=value, status=status,
                     change=(value / previous['value'] - 1) * 100 if value is not None and same else None,
                     previous_date=previous['date'] if same else None, previous_value=previous['value'] if same else None,
                     source='金凯讯', contract=selected['item'] if selected else '', basis='接口 close；名称及单位沿用接口',
                     decimals=0 if kind == 'freight' and FREIGHT.index(code) % 2 == 0 else 2, change_method='calculated' if value is not None and same else 'unit_changed_or_missing_previous')
        if referenced:
            if current and current['status'] == 'non_trading':
                target_status = 'non_trading'
                target_reason = '供应商明确休市'
            elif end_failed and kind in ('oil', 'gas'):
                target_status = 'provider_failed'
                target_reason = failures.get(effective_end, '目标日接口获取失败')
            elif current and current['status'] == 'missing':
                target_status = 'missing'
                target_reason = '地区休市或当日未更新' if legacy_calendar else '供应商未提供目标日有效报价'
            else:
                target_status = current['status'] if current else 'missing'
                target_reason = failures.get(effective_end, '未取得目标日有效报价')
            quote.update(target_date=effective_end, target_status=target_status,
                         target_missing_reason=target_reason,
                         quote_age_days=(dt.date.fromisoformat(effective_end) - dt.date.fromisoformat(quote_date)).days,
                         reference_policy='latest_available_in_three_month_window' if kind == 'freight' or not legacy_calendar else 'latest_available_within_10_days')
        if value is None:
            quote['missing_reason'] = '供应商明确休市' if status == 'non_trading' else problem or failures.get(effective_end, '未取得目标日有效报价')
        # A failed day matters to this quote only where it could change a shown
        # number: between the comparison base and the quote (the change), or
        # after the quote up to the target (a newer quote may exist). With no
        # value or no comparison base, any failed day in the window may be why.
        base = previous['date'] if same else None
        if value is None or base is None:
            exposed = bool(failures)
        else:
            exposed = any(base < day < quote_date or quote_date < day <= effective_end for day in failures)
        if exposed:
            failure_exposed.append(code)
        snapshot[kind].append(quote)
        segments, segment, interrupted = [], None, False
        row_map = {r['date']: r for r in rows}
        date = dt.date.fromisoformat(start)
        while date.isoformat() <= effective_end:
            row = row_map.get(date.isoformat())
            date += dt.timedelta(days=1)
            if row is None or row['status'] == 'missing':
                interrupted = True
                continue
            if row['value'] is None:
                continue  # authentic non-trading days are not filled in
            if segment is None or segment['unit'] != row['unit']:
                segment = dict(name=name, code=code, unit=row['unit'], axis='right' if code == 'NY0421' else 'left', dates=[], values=[], break_before=[])
                segments.append(segment)
            if interrupted and segment['dates']:
                segment['break_before'].append(len(segment['dates']))
            interrupted = False
            segment['dates'].append(row['date'])
            segment['values'].append(row['value'])
        snapshot['history'][kind].extend(segments)
    # Failed days that touch no shown quote only leave a gap in the trend chart;
    # they stay listed in acquisition_failures without downgrading the edition.
    snapshot['failure_exposed_codes'] = failure_exposed
    snapshot['market_complete'] = not failure_exposed and all(q['status'] in ('available', 'non_trading', 'latest_available') for k in ('oil', 'gas', 'freight') for q in snapshot[k])
    snapshot['market_reference_count'] = sum(q['status'] == 'latest_available' for k in ('oil', 'gas') for q in snapshot[k])
    snapshot['freight_reference_count'] = sum(q['status'] == 'latest_available' for q in snapshot['freight'])
    return snapshot


def settled_day(rows, issues):
    """Every monitored code answered with a valid close or an explicit holiday.

    Such a day cannot change later, so the task may keep it instead of asking the
    provider again on every edition. A day with any blank, 未更新 or absent code
    stays unsettled and is requested afresh.
    """
    return (not issues and {row['code'] for row in rows} == set(SPECS) | set(FREIGHT)
            and all(valid_quote(row) or row['status'] == 'non_trading' for row in rows))


def remember_market_day(history, date, path, replace):
    index = history / (date + '.json')
    if not replace and index.is_file():
        return
    try:
        save(index, {'file': str(path.resolve()), 'sha256': digest(path.read_bytes())})
    except OSError:
        pass  # 本期有效行情仍可用于出刊。


def restore_market_day(index, path, date):
    if not index.is_file():
        return False
    try:
        ref = load(index)
        raw = Path(ref['file']).read_bytes()
        if digest(raw) != ref['sha256']:
            return False
        payload = parse_provider_json(raw)
        issues = {}
        rows = normalize(payload, date, issues)
        if not any(valid_quote(q) for q in rows) and not settled_day(rows, issues):
            return False
        save(path, payload)
        return True
    except (OSError, KeyError, TypeError, ValueError, Failure):
        return False


def _fetch_provider_payload(client, endpoint, password, date, repairs, bad_streak):
    """Fetch and parse provider JSON, with one bounded re-fetch on unparseable transient bodies."""
    for attempt in range(2):
        raw = client.get(endpoint, params={'p': password, 'pdate': date})
        try:
            payload, mode = parse_provider_json(raw, return_mode=True)
            if mode != 'strict':
                repairs[date] = mode
            bad_streak[0] = 0
            return payload
        except Failure as exc:
            if exc.code != 'PROVIDER_RESPONSE_INVALID':
                raise
            if attempt == 0 and bad_streak[0] < 2 and client.deadline - time.monotonic() > 2:
                time.sleep(min(1.0, max(0.0, client.deadline - time.monotonic() - 1)))
                continue
            bad_streak[0] += 1
            raise


def acquire(project, publication, credential_path=None, cache=None, budget=120):
    target = previous_weekday(publication)
    start = previous_months(target)
    cache = Path(cache) if cache else Path(project) / 'cache' / 'jkx'
    cache.mkdir(parents=True, exist_ok=True)
    records, failures, recheck_failures, row_issues, parse_repairs = [], {}, {}, {}, {}
    bad_streak = [0]
    unresolved_freight = set(FREIGHT)
    history = Path(os.getenv('ENERGY_DAILY_QUOTE_HISTORY') or Path(project).parent / '.energy-daily-quotes') / 'market'
    client = Client(time.monotonic() + budget)
    try:
        endpoint, password = credentials(credential_path)
    except Failure as exc:
        endpoint, password = None, None
        failures[target.isoformat()] = exc.code
    except (OSError, ValueError, TypeError, AttributeError):
        # A malformed private file must not cost the bundled and task history.
        endpoint, password = None, None
        failures[target.isoformat()] = 'CREDENTIAL_FORMAT_INVALID'
    # Target is always fresh. While looking for a dated freight reference,
    # recheck cached missing days once, within the same acquisition deadline.
    days = [target - dt.timedelta(days=i) for i in range((target - start).days + 1)]
    for day in days:
        date = day.isoformat()
        path = cache / ('jkx_new_' + date + '.json')
        seeded = ROOT / 'assets' / 'history' / path.name
        if day != target and not path.exists():
            restored = restore_market_day(history / (date + '.json'), path, date)
            if not restored and seeded.is_file():
                shutil.copyfile(seeded, path)
        issues = {}
        try:
            cached = False
            if day != target and path.is_file():
                rows = normalize(load(path), date, issues)
                cached = True
            else:
                if not endpoint:
                    raise Failure('JKX_CREDENTIAL_UNAVAILABLE')
                payload = _fetch_provider_payload(client, endpoint, password, date, parse_repairs, bad_streak)
                rows = normalize(payload, date, issues)
                # Store only the contracted data fields, never provider error bodies.
                clean = {'errcode': '0', 'data': contracted_rows(payload)}
                save(path, clean)
                # The target day is always indexed afresh. Other freshly fetched
                # days (weekends, holidays, days before the first edition) are
                # indexed once settled, so later editions do not request them again.
                if day == target and any(valid_quote(q) for q in rows) or settled_day(rows, issues):
                    remember_market_day(history, date, path, replace=day == target)
            if cached and unresolved_freight:
                known = {r['code'] for r in rows if valid_quote(r)}
                if unresolved_freight - known:
                    try:
                        if not endpoint:
                            raise Failure('JKX_CREDENTIAL_UNAVAILABLE')
                        payload = _fetch_provider_payload(client, endpoint, password, date, parse_repairs, bad_streak)
                        refreshed_issues = {}
                        refreshed = normalize(payload, date, refreshed_issues)
                        # Keep the valid original cache if a recheck fails.
                        clean = {'errcode': '0', 'data': contracted_rows(payload)}
                        # 本次复查只填补缺项或更新有效值；不丢失已核验的同日报价。
                        replace = {r['code'] for r in refreshed if valid_quote(r)} | {
                            c for c,reason in refreshed_issues.items() if reason != 'PROVIDER_CODE_ABSENT'}
                        old_rows = contracted_rows(load(path))
                        fresh_keys = {r['code_name'] for r in clean['data']}
                        keep = (known - replace) | ({r['code_name'] for r in old_rows} - fresh_keys)
                        clean['data'] = ([r for r in old_rows if r['code_name'] in keep]
                                         + [r for r in clean['data'] if r['code_name'] not in keep])
                        issues.clear()
                        rows = normalize(clean, date, issues)
                        save(path, clean)
                    except (Failure, ValueError, KeyError, OSError) as exc:
                        if isinstance(exc, Failure) and exc.details.get('http_status') in (401, 403):
                            endpoint = None  # Do not repeat rejected credentials on older dates.
                        recheck_failures[date] = exc.code if isinstance(exc, Failure) else 'PROVIDER_RESPONSE_INVALID'
            if issues:
                row_issues[date] = issues
            records.extend(rows)
            unresolved_freight.difference_update(r['code'] for r in rows if valid_quote(r))
        except (Failure, ValueError, KeyError, OSError) as exc:
            if isinstance(exc, Failure) and exc.details.get('http_status') in (401, 403):
                endpoint = None
            failures.setdefault(date, exc.code if isinstance(exc, Failure) else 'PROVIDER_RESPONSE_INVALID')
    snapshot = build(start.isoformat(), target.isoformat(), records, failures, row_issues=row_issues)
    snapshot['provider_row_issues'] = row_issues
    snapshot['provider_parse_repairs'] = parse_repairs
    snapshot['freight_cache_recheck_failures'] = recheck_failures
    snapshot['freight_reference_search_complete'] = freight_search_complete(
        snapshot['freight'], start.isoformat(), target.isoformat(), failures, recheck_failures)
    snapshot['provider_requests'] = client.requests
    save(Path(project) / 'market.json', snapshot)
    return snapshot
