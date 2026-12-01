"""Regression scenarios for energy-market-daily. ASCII only; CJK strings come from smoke_data.json.

python tests/smoke.py list
python tests/smoke.py all [--runs DIR] [--credentials FILE]
python tests/smoke.py <group> [<group> ...] [--runs DIR] [--credentials FILE]

The provider is a local mock on 127.0.0.1, so no credential is needed. Stocks, FX
and news use the public sources. Groups real_dates and sequence call the real
provider and run only when --credentials names a private credential JSON.
Editions are written under --runs (default: a new temporary directory).
Run it after every change to the scripts and before every release.
"""
import datetime as dt
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.stdout.reconfigure(encoding='utf-8')
HERE = Path(__file__).resolve().parent
PKG = HERE.parent


def option(name):
    if name in sys.argv:
        index = sys.argv.index(name)
        value = sys.argv[index + 1]
        del sys.argv[index:index + 2]
        return value
    return None


DAILY = PKG / 'scripts' / 'daily.py'
WEBHOOK = PKG / 'scripts' / 'send_webhook.py'
RUNS = Path(option('--runs') or tempfile.mkdtemp(prefix='energy-daily-smoke-')).resolve()
REAL = option('--credentials')
REAL = Path(REAL).resolve() if REAL else None
REAL_GROUPS = ('real_dates', 'sequence')
DATA = json.loads((HERE / 'smoke_data.json').read_text(encoding='utf-8'))
SEED = json.loads((PKG / 'assets/history/jkx_new_2026-11-06.json').read_text(encoding='utf-8'))['data']
CONV = 'https://hn.example.com/workspace/chats/'
ENV_KEYS = ('DEERFLOW_CONVERSATION_URL', 'ENERGY_DAILY_CREDENTIALS', 'ENERGY_DAILY_HTTP_PROXY', 'ENERGY_DAILY_NEWS_HISTORY',
            'ENERGY_DAILY_QUOTE_HISTORY', 'JKX_API_URL', 'JKX_API_ENDPOINT', 'JKX_API_PASSWORD', 'REPORT_BROWSER_EXECUTABLE')
MODES = {}
COUNTS = {}
HITS = []
RESULTS = []


def mock_rows(date, mode):
    day = dt.date.fromisoformat(date)
    rows = []
    for index, base in enumerate(SEED):
        row = dict(base, value_date=date)
        if mode == 'holiday':
            row['close'] = DATA['holiday']
        elif day.weekday() >= 5:
            row['close'] = DATA['sat'] if day.weekday() == 5 else DATA['sun']
        else:
            factor = 1 + (((day.toordinal() * 31 + index * 17) % 41) - 20) / 1000.0
            row['close'] = '%.4f' % (float(base['close']) * factor)
        rows.append(row)
    if mode == 'partial':
        for row in rows:
            if row['code_name'] == 'XA0942':
                row['close'] = '-'
            if row['code_name'] == 'NY0421':
                row['close'] = ''
        rows = [row for row in rows if not row['code_name'].startswith('LPG')]
    if mode == 'spike':
        for row in rows:
            if row['code_name'] == 'LD0221':
                row['close'] = '%.4f' % (float(row['close']) * 1.5)
    if mode == 'unit':
        for row in rows:
            if row['code_name'] == 'NY0421':
                row['unit'] = 'USD/MMBtu'
            if row['code_name'] == 'LPGD59':
                row['unit'] = DATA['alt_unit']
    return rows


class Mock(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        query = parse_qs(urlsplit(self.path).query)
        date = query.get('pdate', [''])[0]
        mode = MODES.get(date, MODES.get('*', 'ok'))
        HITS.append((date, mode))
        COUNTS[date] = COUNTS.get(date, 0) + 1
        if mode == 'flaky':
            mode = 'http500' if COUNTS[date] == 1 else 'ok'
        if mode == 'flaky_bad_json':
            mode = 'garbage' if COUNTS[date] == 1 else 'double_comma'
        if mode == 'slow':
            time.sleep(12)
            mode = 'ok'
        if mode in ('http500', 'http403'):
            self.send_response(int(mode[4:]))
            self.end_headers()
            return
        if mode == 'redirect':
            self.send_response(302)
            self.send_header('Location', 'https://example.com/elsewhere')
            self.end_headers()
            return
        if mode == 'garbage':
            body = b'<html>not json</html>'
        elif mode == 'errcode':
            body = json.dumps({'errcode': '1001', 'errmsg': 'denied'}).encode()
        elif mode == 'empty':
            body = json.dumps({'errcode': '0', 'data': []}).encode()
        elif mode == 'double_comma':
            rows_json = json.dumps(mock_rows(date, 'ok'), ensure_ascii=False)
            body = ('{ "errcode":"0",\r\n,"data":' + rows_json + '\r\n,"elapsed":"243ms",\r\n}\r\n').encode('utf-8')
        elif mode == 'bracket_comma_quirk':
            rows = mock_rows(date, 'ok')
            joined = '\r\n'.join(json.dumps(r, ensure_ascii=False) for r in rows)
            body = ('({ "errcode":"0"\r\n"data":[' + joined + ',]\r\n"elapsed":"243ms"\r\n});\r\n').encode('utf-8')
        else:
            body = json.dumps({'errcode': '0', 'data': mock_rows(date, mode)}, ensure_ascii=False).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_mock():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Mock)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = RUNS / '_mock_credentials.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'JKX_API_URL': 'http://127.0.0.1:%d/api' % server.server_address[1], 'JKX_API_PASSWORD': 'smoke-test'}), encoding='utf-8')
    return path


def cli(action, ws, extra=(), env=None, script=DAILY, timeout=420):
    full = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    full.update(env or {})
    argv = [sys.executable, str(script)] + ([action] if action else []) + ['--workspace', str(ws)] + list(extra)
    started = time.monotonic()
    try:
        done = subprocess.run(argv, capture_output=True, env=full, timeout=timeout)
        lines = [line for line in done.stdout.decode('utf-8', 'replace').splitlines() if line.strip()]
        try:
            value = json.loads(lines[-1])
        except (IndexError, ValueError):
            value = {'status': 'NO_JSON', 'stderr_tail': done.stderr.decode('utf-8', 'replace')[-400:]}
        value['_exit'] = done.returncode
    except subprocess.TimeoutExpired:
        value = {'status': 'DRIVER_TIMEOUT', '_exit': -1}
    value['_seconds'] = round(time.monotonic() - started, 1)
    return value


def code(result):
    return result.get('error_code') or result.get('status')


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def fill_news(ws, market=3, company=5):
    tasks, news, state = load(ws / 'summary-tasks.json'), load(ws / 'news.json'), load(ws / 'PROJECT.json')
    news.update(publication_date=state['publication_date'], news_as_of=state['news_as_of'])
    for key, count in (('market_news', market), ('company_news', company)):
        news[key] = [{'article_id': item['id'], 'title': item['original_title'][:100], 'text': item['body'][:400]}
                     for item in tasks[key][:count] if len(item['body']) >= 30]
    (ws / 'news.json').write_text(json.dumps(news, ensure_ascii=False, indent=1), encoding='utf-8')
    return len(news['market_news']), len(news['company_news'])


def inspect(receipt):
    """Independent look at the four delivered files."""
    out = {}
    files = {Path(item['path']).suffix: Path(item['path']) for item in receipt.get('files', [])}
    out['files_ok'] = set(files) == {'.png', '.html', '.json', '.txt'} and all(p.is_file() and p.stat().st_size > 0 for p in files.values())
    if not out['files_ok']:
        return out
    raw = files['.png'].read_bytes()
    out['png'] = '%dx%d' % struct.unpack('>II', raw[16:24])
    out['png_kb'] = len(raw) // 1024
    html = files['.html'].read_text(encoding='utf-8')
    out['h2'] = len(re.findall(r'<h2[ >]', html))
    out['html_kb'] = len(html.encode('utf-8')) // 1024
    out['html_external_refs'] = len(re.findall(r'(?:src|href)="https?://', html)) - len(re.findall(r'<a [^>]*href="https?://', html))
    data = load(files['.json'])
    out['quality'] = data['quality']
    out['flags'] = [q['name'] for k in ('oil', 'gas', 'freight', 'stocks', 'fx') for q in data[k] if q.get('review_flag')]
    out['rejections'] = len(data.get('news_number_rejections') or [])
    out['flag_in_html'] = DATA['flag_text'] in html
    out['keyline'] = 'class="keyline"' in html
    checks = receipt.get('png', {}).get('programmatic_checks', {})
    out['clipped'] = checks.get('text_clipped_elements')
    out['sentences_hidden'] = checks.get('image_news_sentences_hidden')
    out['market_complete'] = data['formal_report_ready']
    out['fx'] = [q.get('status') for q in data['fx']]
    out['failures'] = len(data.get('acquisition_failures') or {})
    out['no_source_footer'] = DATA['no_source'] in html
    out['news'] = '%d+%d' % (len(data['market_news']), len(data['company_news']))
    quotes = [q for k in ('oil', 'gas', 'freight', 'stocks', 'fx') for q in data[k]]
    out['quotes'] = {s: sum(q.get('status') == s for q in quotes) for s in ('available', 'latest_available', 'non_trading', 'missing')}
    text = files['.txt'].read_text(encoding='utf-8')
    out['txt_first'] = text.splitlines()[0][:40]
    out['txt_links'] = len(re.findall(r'^\[', text, re.M))
    return out


def record(name, purpose, steps, expect, got, detail=None):
    verdict = 'PASS' if expect == got else 'FAIL'
    RESULTS.append({'scenario': name, 'purpose': purpose, 'steps': steps, 'expect': expect, 'got': got, 'verdict': verdict, 'detail': detail})
    print('%-4s %-26s expect=%s got=%s %s' % (verdict, name, expect, got, json.dumps(detail, ensure_ascii=False) if detail else ''), flush=True)


def flow(name, purpose, expect, *, date=None, creds=None, modes=None, news=(3, 5), env=None, prepare_extra=(), parent=None,
         pre=None, quality=None, sections=None, proj=None, check=None):
    """doctor-less standard flow: prepare -> fill news -> build -> inspect."""
    MODES.clear()
    COUNTS.clear()
    MODES.update(modes or {})
    ws = (parent or RUNS / name) / (proj or 'proj')
    if ws.exists() and not parent:
        shutil.rmtree(ws.parent)
    ws.mkdir(parents=True, exist_ok=True)
    if pre:
        pre(ws)
    extra = list(prepare_extra) + (['--date', date] if date else []) + (['--credentials', str(creds)] if creds else [])
    steps = []
    prepared = cli('prepare', ws, extra, env)
    steps.append(('prepare', code(prepared), prepared['_seconds']))
    detail = {}
    if prepared.get('_exit') == 0:
        detail['data_date'] = prepared.get('data_date')
        detail['candidates'] = '%s+%s' % (prepared.get('market_news_candidates'), prepared.get('company_news_candidates'))
        detail['news_used'] = '%d+%d' % fill_news(ws, *news)
        built = cli('build', ws, (), env)
        steps.append(('build', code(built), built['_seconds']))
        if built.get('_exit') == 0:
            detail.update(inspect(built))
            detail['next_action'] = built.get('next_action')
        got = code(built)
    else:
        got = code(prepared)
    if got == 'REPORT_ACCEPTED':
        fin_gap = detail.get('quality') == DATA['q_fin_missing'] and quality != 'q_incomplete'
        if quality and detail.get('market_complete') is not (quality != 'q_incomplete'):
            got = 'COMPLETE_%s' % detail.get('market_complete')
        elif quality and not fin_gap and detail.get('quality') != DATA[quality]:
            got = 'QUALITY_' + str(detail.get('quality'))
        if check and got == 'REPORT_ACCEPTED':
            problem = check(ws, detail)
            if problem:
                got = problem
        if sections and detail.get('h2') != sections:
            got = 'SECTIONS_%s' % detail.get('h2')
        if not detail.get('files_ok') or not str(detail.get('png', '')).startswith('780x'):
            got = 'OUTPUT_INVALID'
        if detail.get('clipped') != 0:  # every accepted image is free of cut-off text
            got = 'TEXT_CLIPPED_%s' % detail.get('clipped')
    record(name, purpose, steps, expect, got, detail)
    return ws


def holiday_cache(dates):
    def pre(ws):
        cache = ws / 'cache' / 'jkx'
        cache.mkdir(parents=True, exist_ok=True)
        for date in dates:
            (cache / ('jkx_new_' + date + '.json')).write_text(
                json.dumps({'errcode': '0', 'data': mock_rows(date, 'holiday')}, ensure_ascii=False), encoding='utf-8')
    return pre


# ---------------------------------------------------------------- scenarios
def s_guards(mock):
    ws = RUNS / 'guards' / 'proj'
    for label, extra, expect in (('future_date', ['--date', '2026-12-31'], 'FUTURE_EDITION_NOT_AVAILABLE'),
                                 ('bad_date', ['--date', '2026-13-40'], 'EDITION_DATE_OR_CUTOFF_INVALID'),
                                 ('bad_budget', ['--market-budget', '999'], 'ACQUISITION_BUDGET_INVALID')):
        result = cli('prepare', ws, extra + ['--credentials', str(mock)])
        record('guard_' + label, 'input guard', [('prepare', code(result), result['_seconds'])], expect, code(result))
    result = cli('build', RUNS / 'guards' / 'missing')
    record('guard_build_no_project', 'build without project', [('build', code(result), result['_seconds'])], 'WORKSPACE_REQUIRED', code(result))
    result = cli('doctor', ws, ['--credentials', str(mock)])
    record('doctor_ready', 'doctor with credentials', [('doctor', code(result), result['_seconds'])], True, result.get('ready_for_report'))
    result = cli('doctor', ws)
    record('doctor_no_credentials', 'doctor without credentials', [('doctor', code(result), result['_seconds'])],
           ['CREDENTIALS_NOT_CONFIGURED'], result.get('readiness_error_codes'))


def s_real_dates(mock):
    # Real provider, historical editions: weekday / Sat / Sun / Mon / National Day holiday week.
    for name, date, purpose in (('real_weekday_1021', '2026-10-21', 'Wed edition, Tue quotes'),
                                ('real_sat_1024', '2026-10-24', 'Saturday edition -> Friday quotes'),
                                ('real_sun_1025', '2026-10-25', 'Sunday edition -> Friday quotes'),
                                ('real_mon_1026', '2026-10-26', 'Monday edition -> Friday quotes'),
                                ('real_holiday_1002', '2026-10-02', 'National Day: A-share closed'),
                                ('real_holiday_1008', '2026-10-08', 'Last day of holiday week'),
                                ('real_tue_1117', '2026-11-17', 'recent edition beyond bundled history')):
        flow(name, purpose, 'REPORT_ACCEPTED', date=date, creds=REAL)


def s_mock_faults(mock):
    target = '2026-10-20'
    common = dict(date='2026-10-21', creds=mock)
    flow('mock_ok', 'mock provider normal day', 'REPORT_ACCEPTED', quality='q_full', sections=5, **common)
    flow('mock_target_holiday', 'provider says holiday on target day', 'REPORT_ACCEPTED', modes={target: 'holiday'}, quality='q_reference', **common)
    flow('mock_long_holiday', '7 consecutive holiday days before target', 'REPORT_ACCEPTED', date='2026-10-08', creds=mock,
         modes={'2026-10-0%d' % d: 'holiday' for d in range(1, 8)}, pre=holiday_cache(['2026-10-0%d' % d for d in range(1, 7)]), quality='q_reference')
    flow('mock_partial', 'JKM "-" / HH blank / freight rows absent', 'REPORT_ACCEPTED', modes={target: 'partial'}, quality='q_reference', **common)
    flow('mock_empty_data', 'provider returns empty data list', 'REPORT_ACCEPTED', modes={target: 'empty'}, quality='q_reference', **common)
    flow('mock_unit_change', 'unit mismatch on HH, freight unit changed', 'REPORT_ACCEPTED', modes={target: 'unit'}, quality='q_incomplete', **common)
    for mode in ('http500', 'http403', 'errcode', 'garbage', 'redirect'):
        flow('mock_' + mode, 'provider failure on target day: ' + mode, 'REPORT_ACCEPTED', modes={target: mode}, quality='q_incomplete', **common)
    flow('mock_slow', 'provider slower than request timeout', 'REPORT_ACCEPTED', modes={target: 'slow'}, quality='q_incomplete',
         prepare_extra=['--market-budget', '5'], **common)
    flow('mock_all_down', 'provider down for every day (bundled history only)', 'REPORT_ACCEPTED', modes={'*': 'http500'}, quality='q_incomplete', **common)


def s_degraded(mock):
    flow('nocred_today', 'no credentials at all, today', 'REPORT_ACCEPTED', quality='q_incomplete')
    flow('offline_today', 'dead proxy: market+finance+news all fail', 'REPORT_ACCEPTED', quality='q_incomplete', sections=5,
         env={'ENERGY_DAILY_HTTP_PROXY': 'http://127.0.0.1:9'})
    flow('bad_conv_url', 'invalid host conversation URL', 'REPORT_ACCEPTED', date='2026-10-21', creds=mock,
         env={'DEERFLOW_CONVERSATION_URL': 'http://localhost/workspace/chats/x'})


def s_news_variants(mock):
    env = {'DEERFLOW_CONVERSATION_URL': CONV + 'smoke-news-1'}
    parent = RUNS / 'news_variants'
    if parent.exists():
        shutil.rmtree(parent)
    ws = flow('news_3_5', 'today, mock quotes, 3+5 news, conversation link', 'REPORT_ACCEPTED', creds=mock, env=env, parent=parent, sections=7)
    first = load(ws / 'RESULT.json')

    def rebuild(label, purpose, expect, market, company, sections=None, mutate=None):
        used = fill_news(ws, market, company)
        if mutate:
            news = load(ws / 'news.json')
            mutate(news)
            (ws / 'news.json').write_text(json.dumps(news, ensure_ascii=False), encoding='utf-8')
        built = cli('build', ws, (), env)
        detail = inspect(built) if built.get('_exit') == 0 else {}
        detail['news_used'] = '%d+%d' % used
        got = code(built)
        if got == 'REPORT_ACCEPTED' and sections and detail.get('h2') != sections:
            got = 'SECTIONS_%s' % detail.get('h2')
        record(label, purpose, [('build', code(built), built['_seconds'])], expect, got, detail)
        return built

    rebuild('news_0_0', 'no news -> five sections', 'REPORT_ACCEPTED', 0, 0, 5)
    rebuild('news_market_only', 'market news only -> six sections', 'REPORT_ACCEPTED', 3, 0, 6)
    rebuild('news_company_only', 'company news only -> six sections', 'REPORT_ACCEPTED', 0, 5, 6)
    rebuild('news_1_1', 'one item each', 'REPORT_ACCEPTED', 1, 1, 7)
    rebuild('news_bad_id', 'unknown article id', 'NEWS_SOURCE_OR_DUPLICATE_INVALID', 1, 1, mutate=lambda n: n['market_news'][0].update(article_id='nope'))
    rebuild('news_short_text', 'summary shorter than 30 chars', 'NEWS_SUMMARY_INVALID', 1, 1, mutate=lambda n: n['market_news'][0].update(text='short'))
    rebuild('news_duplicate', 'same article in both sections', 'NEWS_SOURCE_OR_DUPLICATE_INVALID', 1, 1,
            mutate=lambda n: n['company_news'].append(dict(n['market_news'][0])))
    rebuild('news_wrong_edition', 'news.json for another date', 'NEWS_EDITION_MISMATCH', 1, 1, mutate=lambda n: n.update(publication_date='2020-01-01'))
    # select: widen to every collected article, up to 5 + 8
    catalog = load(ws / 'research.json')['articles']
    market_ids = [a['id'] for a in catalog if a['suggested_section'] == 'market_news'][:5]
    company_ids = [a['id'] for a in catalog if a['suggested_section'] != 'market_news'][:8]
    chosen = cli('select', ws, ['--market-ids', ','.join(market_ids), '--company-ids', ','.join(company_ids)], env)
    record('news_select', 'select alternates', [('select', code(chosen), chosen['_seconds'])], 'SUMMARY_BATCH_READY', code(chosen),
           {'market': chosen.get('market_count'), 'company': chosen.get('company_count')})
    final = rebuild('news_max', 'all selected articles (max 5+8)', 'REPORT_ACCEPTED', 5, 8, 7)
    again = cli('build', ws, (), env)
    record('build_idempotent', 'second build reuses accepted files', [('build', code(again), again['_seconds'])], True, again.get('reused'),
           {'same_generation': again.get('outputs_generation') == final.get('outputs_generation')})
    again = cli('prepare', ws, ['--credentials', str(mock)], env)
    record('prepare_idempotent', 'second prepare does not re-acquire', [('prepare', code(again), again['_seconds'])], 'SOURCES_ALREADY_PREPARED', code(again))
    other = cli('build', ws, (), {'DEERFLOW_CONVERSATION_URL': CONV + 'another-thread'})
    record('conv_mismatch', 'project reused from another conversation', [('build', code(other), other['_seconds'])], 'PROJECT_CONVERSATION_MISMATCH', code(other))
    nolink = cli('build', ws, ())
    record('conv_missing_after_linked', 'linked project built without host context', [('build', code(nolink), nolink['_seconds'])],
           'HOST_CONVERSATION_CONTEXT_REQUIRED', code(nolink))
    accept = cli('accept', ws, (), env)
    record('accept_needs_flag', 'accept without --visual-reviewed', [('accept', code(accept), accept['_seconds'])], 'ACTUAL_VISUAL_REVIEW_REQUIRED', code(accept))
    done = cli('record-publication', ws, ['--generation', final.get('outputs_generation', 'x')], env)
    record('record_publication', 'register published URLs', [('record-publication', code(done), done['_seconds'])], 'PUBLICATION_RECORDED', code(done))
    stale = cli('record-publication', ws, ['--generation', first.get('outputs_generation', 'x')], env)
    record('record_stale_generation', 'register an old generation', [('record-publication', code(stale), stale['_seconds'])],
           'PUBLICATION_GENERATION_MISMATCH', code(stale))
    text = cli('final-text', ws, (), env)
    record('final_text_compat', 'legacy final-text entry', [('final-text', code(text), text['_seconds'])], 'FINAL_TEXT_READY', code(text))
    # webhook guards only: never contacts a real bot
    hook = cli(None, ws, (), env, script=WEBHOOK)
    record('webhook_not_published', 'send before host published files', [('send_webhook', code(hook), hook['_seconds'])],
           'WEBHOOK_PUBLISHED_OUTPUTS_UNAVAILABLE', code(hook))
    # tamper last
    market_file = ws / 'market.json'
    market_file.write_bytes(market_file.read_bytes() + b' ')
    broken = cli('build', ws, (), env)
    record('tampered_source', 'market.json changed after prepare', [('build', code(broken), broken['_seconds'])], 'PREPARED_SOURCE_CHANGED', code(broken))


def s_sequence(mock):
    """Unattended daily task: consecutive editions share one parent directory."""
    parent = RUNS / 'sequence'
    if parent.exists():
        shutil.rmtree(parent)
    seen, repeated, requests = set(), 0, []
    for index, date in enumerate(('2026-11-20', '2026-11-21', '2026-11-22', '2026-11-23')):
        MODES.clear()
        ws = parent / ('edition-' + date)
        ws.mkdir(parents=True)
        env = {'DEERFLOW_CONVERSATION_URL': CONV + 'smoke-seq-%d' % index}
        prepared = cli('prepare', ws, ['--date', date, '--credentials', str(REAL)], env)
        steps = [('prepare', code(prepared), prepared['_seconds'])]
        detail = {'candidates': '%s+%s' % (prepared.get('market_news_candidates'), prepared.get('company_news_candidates')),
                  'warnings': len(prepared.get('news_history_warnings') or [])}
        got = code(prepared)
        if prepared.get('_exit') == 0:
            requests.append(load(ws / 'market.json').get('provider_requests'))
            detail['pages_fetched'] = len(list((ws / 'sources').glob('article-*.html')))
            detail['news_used'] = '%d+%d' % fill_news(ws)
            built = cli('build', ws, (), env)
            steps.append(('build', code(built), built['_seconds']))
            got = code(built)
            if built.get('_exit') == 0:
                detail.update(inspect(built))
                report = load(next(f['path'] for f in built['files'] if f['path'].endswith('.json')))
                urls = {item['url'] for key in ('market_news', 'company_news') for item in report[key]}
                repeated += len(urls & seen)
                seen |= urls
                done = cli('record-publication', ws, ['--generation', built['outputs_generation']], env)
                steps.append(('record-publication', code(done), done['_seconds']))
        record('seq_' + date, 'consecutive edition', steps, 'REPORT_ACCEPTED', got, detail)
    record('seq_requests_drop', 'later editions reuse settled days instead of re-requesting', [], True,
           all(n <= 3 for n in requests[1:]), {'provider_requests': requests})
    record('seq_no_repeat_news', 'published URLs never repeat across editions', [], 0, repeated, {'distinct_urls': len(seen)})
    # corrupted published index -> quotes only
    ws = parent / 'edition-corrupt'
    ws.mkdir()
    bad = parent / '.energy-daily-news' / '2026-11-22' / 'published-corrupt.json'
    bad.write_text('{not json', encoding='utf-8')
    env = {'DEERFLOW_CONVERSATION_URL': CONV + 'smoke-seq-9'}
    prepared = cli('prepare', ws, ['--date', '2026-11-23', '--credentials', str(REAL)], env)
    built = cli('build', ws, (), env) if prepared.get('_exit') == 0 else {}
    detail = inspect(built) if built.get('_exit') == 0 else {}
    detail['warnings'] = len(prepared.get('news_history_warnings') or [])
    record('seq_corrupt_history', 'unreadable published index -> quotes only', [('prepare', code(prepared), prepared['_seconds']), ('build', code(built), built.get('_seconds'))],
           ('REPORT_ACCEPTED', '0+0'), (code(built), detail.get('news')), detail)
    bad.unlink()


def s_webhook(mock):
    """Guard paths with a simulated thread layout. The only URL used is on an unsupported host, so nothing is sent."""
    root = RUNS / 'webhook'
    if root.exists():
        shutil.rmtree(root)
    env = {'DEERFLOW_CONVERSATION_URL': CONV + 'smoke-hook-1'}
    ws = flow('webhook_project', 'linked project inside thread workspace', 'REPORT_ACCEPTED', date='2026-10-21', creds=mock, env=env,
              parent=root / 'workspace')
    receipt = load(ws / 'RESULT.json')
    (root / 'outputs').mkdir()
    result = cli(None, ws, (), env, script=WEBHOOK)
    record('webhook_files_missing', 'thread outputs empty', [('send_webhook', code(result), result['_seconds'])], 'WEBHOOK_FILES_NOT_PUBLISHED', code(result))
    for item in receipt['files']:
        shutil.copy2(item['path'], root / 'outputs' / Path(item['path']).name)
    (ws / 'delivery').mkdir(exist_ok=True)
    request = ws / 'delivery' / 'webhook-request.json'
    request.write_text(json.dumps({'webhook_url': 'https://example.com/open-apis/bot/v2/hook/' + 'a' * 24}), encoding='utf-8')
    result = cli(None, ws, (), env, script=WEBHOOK)
    record('webhook_host_rejected', 'URL on a host outside the allow-list', [('send_webhook', code(result), result['_seconds'])], 'WEBHOOK_URL_NOT_SUPPORTED', code(result))
    request.write_text(json.dumps({'webhook_url': 'x', 'extra': 1}), encoding='utf-8')
    result = cli(None, ws, (), env, script=WEBHOOK)
    record('webhook_request_shape', 'request file with extra keys', [('send_webhook', code(result), result['_seconds'])], 'WEBHOOK_EXPLICIT_URL_REQUIRED', code(result))
    target = root / 'outputs' / Path(receipt['files'][1]['path']).name
    target.write_bytes(target.read_bytes() + b' ')
    result = cli(None, ws, (), env, script=WEBHOOK)
    record('webhook_published_changed', 'published copy differs from accepted file', [('send_webhook', code(result), result['_seconds'])], 'WEBHOOK_PUBLISHED_FILE_CHANGED', code(result))


def s_fixes(mock):
    """Second round: behaviours added for unattended runs."""
    common = dict(date='2026-10-21', creds=mock)
    flow('fix_retry_target', 'target day fails once, retry succeeds', 'REPORT_ACCEPTED', modes={'2026-10-20': 'flaky'}, quality='q_full',
         check=lambda ws, d: None if d['failures'] == 0 else 'FAILURES_%d' % d['failures'], **common)
    flow('fix_history_gap_only', 'a far history day stays down: chart gap, no downgrade', 'REPORT_ACCEPTED', modes={'2026-07-27': 'http500'},
         quality='q_full', check=lambda ws, d: None if d['failures'] == 1 else 'FAILURES_%d' % d['failures'], **common)
    recent = dict(date='2026-11-17', creds=mock, news=(0, 0))
    flow('fix_base_day_down', 'comparison base day stays down: still downgraded', 'REPORT_ACCEPTED', modes={'2026-11-13': 'http500'},
         quality='q_incomplete', **recent)
    flow('fix_mid_day_down', 'an earlier recent day stays down: no downgrade', 'REPORT_ACCEPTED', modes={'2026-11-10': 'http500'},
         quality='q_full', **recent)
    bad = RUNS / '_plain_url_credentials.txt'
    bad.write_text('http://127.0.0.1:9/api?p=x&pdate=2026-01-01', encoding='utf-8')
    doc = cli('doctor', RUNS / 'fix_cred' / 'proj', ['--credentials', str(bad)])
    record('fix_doctor_names_defect', 'doctor names a non-JSON credential file', [('doctor', code(doc), doc['_seconds'])],
           'CREDENTIAL_FILE_NOT_JSON', doc.get('credential_error_code'))

    def keeps_history(ws, d):
        market = load(ws / 'market.json')
        return None if len(market['observations']) > 500 and 'CREDENTIAL_FILE_NOT_JSON' in market['acquisition_failures'].values() else 'HISTORY_LOST'
    flow('fix_cred_not_json', 'malformed credential file keeps bundled history', 'REPORT_ACCEPTED', date='2026-10-21', creds=bad,
         quality='q_incomplete', check=keeps_history)
    parent = RUNS / 'fix_finance_carry'
    if parent.exists():
        shutil.rmtree(parent)
    flow('fix_finance_day1', 'edition 1 archives verified finance originals', 'REPORT_ACCEPTED', parent=parent, proj='day1', **common)
    flow('fix_finance_day2_down', 'edition 2: finance requests fail, verified closes carried with their date', 'REPORT_ACCEPTED',
         date='2026-10-22', creds=mock, parent=parent, proj='day2', env={'ENERGY_DAILY_HTTP_PROXY': 'http://127.0.0.1:9'},
         check=lambda ws, d: None if d['fx'] == ['latest_available', 'latest_available'] else 'FX_%s' % d['fx'])
    flow('fix_footer_no_source', 'no finance value at all: footer names no source', 'REPORT_ACCEPTED',
         env={'ENERGY_DAILY_HTTP_PROXY': 'http://127.0.0.1:9'}, check=lambda ws, d: None if d['no_source_footer'] else 'FOOTER_LISTS_SOURCES')


def s_features(mock):
    """Third round: number tracing, review marks, second pass, one-command start, pruning, health streak."""
    sys.path.insert(0, str(PKG / 'scripts'))
    import research
    import report_renderer
    import market as market_mod
    import daily as daily_mod
    from common import Failure as DailyFailure
    valid_quirks = [
        b'{ "errcode":"0",\r\n,"data":[{"code_name":"LD0221","close":"96.57"}\r\n]\r\n,"elapsed":"243ms"\r\n}\r\n',
        b'\xef\xbb\xbf{ ,"errcode":"0", , "data":[ , {"code_name":"LD0221","item":"a,,\\"b\\",\tc","close":"96.57",}, , ] , }',
        b'{"errcode":"0"\r\n"data":[{"code_name":"LD0221","close":"96.57"}\r\n{"code_name":"XA0008","close":"97.50"}]\r\n"elapsed":"200ms"}',
        b'({"errcode":"0",,"data":[{"code_name":"LD0221","close":"96.57"}]});',
        b'{{"errcode":"0","data":[{"code_name":"LD0221","close":"96.57"}]}}',
        b'[{"errcode":"0","data":[{"code_name":"LD0221","close":"96.57"}]}]',
        b'{"errcode":"0","data":[{"code_name":"LD0221","close":"96.57"}]}}',
        b'{"errcode":"0","data":[{"code_name":"LD0221","close":"96.57"}],"elapsed":"243ms"',
    ]
    parsed_quirks = [market_mod.parse_provider_json(raw, return_mode=True) for raw in valid_quirks]
    bad_inputs = [
        b'',
        b'<html>not json</html>',
        b'{"errcode":"0",,"data":[{"code_name":"LD0221"',
        b'{"errcode":"0"',
        b'{"errcode":"0","data":[{"code_name":"LD0221"}]}}}',
        b'[1, 2, 3]',
        b'{"errcode":"0","data":[{"close":NaN}]}',
        b'{"errcode":"0","data":[{code_name:LD0221}]}',
        b'{"errcode":"0","data":[{"code_name":"LD0221","item":"bad" "extra"}]}',
    ]
    bad_rejected = []
    for raw in bad_inputs:
        try:
            market_mod.parse_provider_json(raw)
            bad_rejected.append('ACCEPTED')
        except DailyFailure as exc:
            bad_rejected.append(exc.code)
    record('unit_provider_json_resilience', 'tiered comma/bracket retry channels repair outer syntax quirks and reject corrupt/truncated bodies', [],
           ('0', '96.57', 'a,,"b",\tc', 2, ['strip_commas', 'strip_commas', 'fix_commas', 'fix_brackets_and_commas', 'fix_brackets_and_commas', 'fix_brackets_and_commas', 'fix_brackets_and_commas', 'fix_brackets_and_commas'],
            ['PROVIDER_RESPONSE_INVALID'] * len(bad_inputs)),
           (parsed_quirks[0][0]['errcode'], parsed_quirks[0][0]['data'][0]['close'], parsed_quirks[1][0]['data'][0]['item'],
            len(parsed_quirks[2][0]['data']), [m for _, m in parsed_quirks], bad_rejected))
    cases = DATA['number_cases']
    got = [bool(research.unsupported_numbers(c['summary'], c['source'], 2026)) for c in cases]
    record('unit_number_tracing', 'summary numbers traced to source text', [], [c['unsupported'] for c in cases], got)
    cases221 = DATA['number_cases_221']
    got221 = [bool(research.unsupported_numbers(c['summary'], c['source'], 2026, published_date=c['published'])) for c in cases221]
    record('unit_number_tracing_221', 'published date, B/M/k, spaced scales, compound words and Sept.', [],
           [c['unsupported'] for c in cases221], got221)
    record('unit_sentence_split', 'closing quotes and abbreviations stay intact on sentence split', [],
           (DATA['split_quote_expect'], DATA['split_abbr_expect']),
           (report_renderer.split_sentences(DATA['split_quote_text']), report_renderer.split_sentences(DATA['split_abbr_text'])))
    news_html = report_renderer.news([{'title': DATA['freight_chart_name'], 'text': DATA['split_quote_text'], 'source': 'Oilprice', 'published': '2026-11-24'}])
    record('unit_news_title_no_period', 'standalone news title does not append trailing period', [],
           '<b>1. ' + DATA['freight_chart_name'] + '</b>', re.search(r'<b>[^<]+</b>', news_html).group(0))
    record('unit_sse_composite_spec', 'Shanghai index tracks SSE Composite 000001.SH on primary and backup', [],
           (DATA['sse_index_name'], '000001.SH', 'sh000001', '1.000001', 'zs_000001'),
           (*research.STOCKS[-1][:3], research.BACKUP_SECID.get('sh000001'), research.SOHU_CODES.get('sh000001')))
    sina_raw = b'[{"day":"2026-11-25","open":"3522.59","close":"3476.47"},{"day":"2026-11-26","open":"3490.15","close":"3476.882"}]'
    sohu_raw = b'[{"status":0,"hq":[["2026-11-26","3490.14","3476.88"],["2026-11-25","3522.59","3476.47"]],"code":"zs_000001"}]'
    ecb_raw = b'{"amount":1.0,"base":"USD","rates":{"2026-11-25":{"CNY":6.6757},"2026-11-26":{"CNY":6.6602}}}'
    qfq_only = b'{"code":0,"data":{"sh600938":{"qfqday":[["2026-11-26","30.1","30.87"]]}}}'
    wrong_sohu = b'[{"status":0,"hq":[["2026-11-26","30.1","30.87"]],"code":"cn_600938"}]'
    bad_fin = []
    for sym, raw in (('sh600938', qfq_only), ('sh000001', wrong_sohu)):
        try:
            research.parse_finance_rows('000001.SH', sym, raw)
            bad_fin.append('ACCEPTED')
        except DailyFailure as exc:
            bad_fin.append(exc.code)
    record('unit_finance_multisource_parsers', 'Sina, Sohu and ECB/Frankfurter backups parse unadjusted closes while rejecting adjusted/mismatched payloads', [],
           (('2026-11-26', '3476.882'), ('2026-11-26', '3476.88'), ('2026-11-26', '6.6602'),
            ['UNADJUSTED_CLOSE_UNAVAILABLE', 'FINANCE_BACKUP_RESPONSE_INVALID']),
           (research.parse_finance_rows('000001.SH', 'sh000001', sina_raw)[-1],
            research.parse_finance_rows('000001.SH', 'sh000001', sohu_raw)[0],
            sorted(research.parse_finance_rows('USD/CNY', 'USDCNY', ecb_raw))[-1],
            bad_fin))
    fhist = {'start': '2026-08-23', 'end': '2026-11-23',
             'freight': [{'name': DATA['freight_chart_name'], 'unit': DATA['freight_chart_unit'], 'axis': 'left',
                          'dates': ['2026-08-23', '2026-11-20'], 'values': [800.0, 850.0]}]}
    fsvg = report_renderer.chart(fhist, 'freight')
    record('unit_freight_endlabel', 'freight whole-vessel end label is integer and tolerates weekend carry', [],
           ['850'], re.findall(r'class="endlabel"[^>]*>([^<]+)<', fsvg))
    oil_svg = report_renderer.chart({'start': '2026-11-18', 'end': '2026-11-24', 'oil': [
        {'name': 'Brent', 'axis': 'left', 'dates': ['2026-11-18', '2026-11-24'], 'values': [90.0, 91.4]},
        {'name': 'WTI', 'axis': 'left', 'dates': ['2026-11-18', '2026-11-24'], 'values': [80.0, 82.05]}]}, 'oil')
    gas_svg = report_renderer.chart({'start': '2026-11-18', 'end': '2026-11-24', 'gas': [
        {'name': 'Henry Hub', 'axis': 'right', 'dates': ['2026-11-18', '2026-11-24'], 'values': [3.1, 3.32]},
        {'name': 'JKM', 'axis': 'left', 'dates': ['2026-11-18', '2026-11-24'], 'values': [28.0, 28.66]}]}, 'gas')
    record('unit_chart_visual_hierarchy', 'chart palette, primary/secondary stroke widths, right-axis dashed line and base gridline', [],
           (True, True, True, True, True),
           (report_renderer.COLORS == ['#1e4079', '#c26d18', '#148499', '#734f96'],
            'stroke-width="2.2"' in oil_svg and 'stroke-width="1.65"' in oil_svg,
            'class="gridline-base"' in oil_svg,
            'stroke-dasharray="4.5 2.5"' in gas_svg and 'class="leg-dash"' in gas_svg,
            'fill:#1e4079' in gas_svg))
    hol_html = report_renderer.render({
        'publication_date': '2026-11-27', 'data_date': '2026-11-26', 'formal_report_ready': True,
        'oil': [{'name': 'WTI', 'value': 83.68, 'unit': 'USD/bbl', 'change': 1.99, 'status': 'latest_available', 'target_status': 'non_trading', 'date': '2026-11-25'}],
        'gas': [{'name': 'Henry Hub', 'value': 3.27, 'unit': 'USD/MMBtu', 'change': -1.63, 'status': 'latest_available', 'target_status': 'missing', 'date': '2026-11-25'}],
        'freight': [{'name': 'RouteA', 'value': 2348.0, 'unit': 'kUSD', 'change': 0.57, 'status': 'latest_available', 'target_status': 'missing', 'date': '2026-11-25'}],
        'stocks': [], 'fx': [], 'market_news': [], 'company_news': [], 'history': {}})
    record('unit_holiday_footer_note', 'footer separates holiday carry notes and folds normal freight carry into general note', [],
           (True, True, True, True),
           (DATA['holiday'] + '\uff1a</span>' in hol_html, '2026.11.26 ' + DATA['holiday'] in hol_html,
            '2026.11.25' in hol_html, '<span class="foot-label">\u8fd0\u8d39\uff1a</span>' not in hol_html and '\u822a\u8fd0\u8fd0\u8d39\u6309\u53d1\u5e03\u8282\u594f\u6cbf\u7528\u6700\u8fd1\u6709\u6548\u62a5\u4ef7\uff082026.11.25\uff09' in hol_html))
    outage_recs = [
        {'code': c, 'date': '2026-11-24', 'value': 80.0 + i, 'status': 'available', 'unit': u, 'item': c, 'raw_close': str(80.0 + i)}
        for i, (c, (_, _, u)) in enumerate(market_mod.SPECS.items())
    ] + [
        {'code': c, 'date': '2026-11-25', 'value': 82.0 + i, 'status': 'available', 'unit': u, 'item': c, 'raw_close': str(82.0 + i)}
        for i, (c, (_, _, u)) in enumerate(market_mod.SPECS.items())
    ]
    outage_snap = market_mod.build('2026-08-26', '2026-11-26', outage_recs, {'2026-11-26': 'HTTP_500'})
    outage_html = report_renderer.render({
        'publication_date': '2026-11-27', 'data_date': '2026-11-26', 'formal_report_ready': False,
        'oil': outage_snap['oil'], 'gas': outage_snap['gas'], 'freight': [], 'stocks': [], 'fx': [],
        'market_news': [], 'company_news': [], 'history': outage_snap['history']})
    empty_outage = market_mod.build('2026-08-26', '2026-11-26', [], {'2026-11-26': 'HTTP_500'})
    record('unit_outage_carry_and_footer', 'outage carries prior valid oil/gas closes with footer note, stays missing if no history', [],
           (6, 6, False, True, True, 6),
           (sum(q['status'] == 'latest_available' and q['date'] == '2026-11-25' and q['value'] is not None for q in outage_snap['oil'] + outage_snap['gas']),
            sum(q.get('target_status') == 'provider_failed' for q in outage_snap['oil'] + outage_snap['gas']),
            outage_snap['market_complete'],
            '\u5f02\u5e38\uff1a</span>' in outage_html and '2026.11.26' in outage_html and '2026.11.25' in outage_html,
            '\u6cbf\u7528 \u00b7 11/25\u4ef7' in outage_html,
            sum(q['status'] == 'missing' and q['value'] is None for q in empty_outage['oil'] + empty_outage['gas'])))
    wd_root = RUNS / 'unit_workday_health'
    if wd_root.exists():
        shutil.rmtree(wd_root)
    (wd_root / '.energy-daily-health').mkdir(parents=True)
    for d_str in ('2026-11-20', '2026-11-23'):
        (wd_root / '.energy-daily-health' / (d_str + '.json')).write_text(
            json.dumps({'publication_date': d_str, 'degraded': True}), encoding='utf-8')
    wd_proj = wd_root / 'edition-2026-11-24'
    wd_proj.mkdir()
    wd_rec = daily_mod.health_record(wd_proj, {'publication_date': '2026-11-24', 'data_date': '2026-11-23', 'quality': DATA['q_incomplete'],
                                               'formal_report_ready': False, 'oil': [], 'gas': [], 'freight': [], 'stocks': [], 'fx': [],
                                               'market_news': [], 'company_news': []})
    record('unit_workday_health_streak', 'workday-only degraded streak bridges weekend', [],
           (3, True), (wd_rec['consecutive_degraded_editions'], wd_rec['operator_attention']))
    a, b, c = (research.title_tokens(t) for t in ('Oil Prices Slide as AI Bubble Fears Rattle Global Markets',
                                                   'Oil prices slide as AI bubble fears rattle markets', 'North America Enters Rig Addition Streak'))
    record('unit_same_event', 'retold headline recognised, unrelated one kept', [], [True, False],
           [research.same_event(b, [a]), research.same_event(c, [a])])
    closed = {'SSE': frozenset(['2026-10-01'])}
    carried = research.apply_exchange_calendar({'status': 'latest_available'}, 'sh600938', '2026-10-01', closed)
    absent = research.apply_exchange_calendar({'status': 'missing'}, 'sh600938', '2026-10-01', closed)
    other = research.apply_exchange_calendar({'status': 'missing'}, 'hk00883', '2026-10-01', closed)
    record('unit_exchange_calendar', 'closure date labels only the listed exchange', [], ['non_trading', 'non_trading', 'missing'],
           [carried.get('target_status'), absent['status'], other['status']])

    common = dict(date='2026-10-21', creds=mock)
    flow('feat_provider_double_comma', 'provider response with stray double comma and trailing comma still yields full edition',
         'REPORT_ACCEPTED', modes={'2026-10-20': 'double_comma'}, quality='q_full',
         check=lambda ws, d: None if d['failures'] == 0 else 'FAILURES_%d' % d['failures'], **common)
    flow('feat_provider_bracket_comma_retry', 'outer wrapper + missing commas between objects + trailing comma repaired with diagnostic record',
         'REPORT_ACCEPTED', modes={'2026-10-20': 'bracket_comma_quirk'},
         check=lambda ws, d: None if (d['failures'] == 0 and load(ws / 'market.json').get('provider_parse_repairs', {}).get('2026-10-20') == 'fix_brackets_and_commas')
                             else 'REPAIR_%s' % load(ws / 'market.json').get('provider_parse_repairs'), **common)
    flow('feat_provider_bad_json_refetch', 'transient HTML glitch on first request automatically re-fetched once and repaired',
         'REPORT_ACCEPTED', modes={'2026-10-20': 'flaky_bad_json'},
         check=lambda ws, d: None if d['failures'] == 0 else 'FAILURES_%d' % d['failures'], **common)
    def check_outage(ws, d):
        rec = load(ws / 'RESULT.json')
        rpt = load(next(Path(f['path']) for f in rec['files'] if f['path'].endswith('.json')))
        html_txt = Path(next(f['path'] for f in rec['files'] if f['path'].endswith('.html'))).read_text(encoding='utf-8')
        og = rpt['oil'] + rpt['gas']
        ok = (len(og) == 6
              and all(q['status'] == 'latest_available' and q.get('target_status') == 'provider_failed' and q['value'] is not None for q in og)
              and rec.get('health', {}).get('degraded') is True
              and '\u5f02\u5e38\uff1a</span>' in html_txt)
        return None if ok else 'OUTAGE_OILGAS_%s' % [(q['code'], q['status'], q.get('target_status')) for q in og]
    flow('feat_provider_outage_shows_data', 'provider HTTP 500 still displays prior closes for oil/gas with outage footer and degraded health',
         'REPORT_ACCEPTED', modes={'2026-10-20': 'http500'}, quality='q_incomplete', check=check_outage, **common)
    flow('feat_review_mark', 'Brent +50% in one day: shown with a review mark', 'REPORT_ACCEPTED', modes={'2026-10-20': 'spike'},
         check=lambda ws, d: None if len(d['flags']) == 1 and d['flag_in_html'] else 'FLAGS_%s' % d['flags'], **common)
    flow('feat_keyline', 'first-screen key figures present', 'REPORT_ACCEPTED', check=lambda ws, d: None if d['keyline'] else 'NO_KEYLINE', **common)

    # second pass
    ws = flow('feat_gap_edition', 'edition goes out with carried quotes', 'REPORT_ACCEPTED', modes={'2026-10-20': 'partial'}, quality='q_reference', **common)
    extra = ['--credentials', str(mock)]
    still = cli('refresh', ws, extra)
    record('feat_refresh_no_gain', 'second pass finds nothing new: sources restored', [('refresh', code(still), still['_seconds'])], 'REFRESH_NO_IMPROVEMENT', code(still))
    rebuilt = cli('build', ws)
    record('feat_restored_builds', 'restored sources still build', [('build', code(rebuilt), rebuilt['_seconds'])], 'REPORT_ACCEPTED', code(rebuilt))
    MODES.clear()
    better = cli('refresh', ws, extra)
    rebuilt = cli('build', ws)
    carried_after = inspect(rebuilt)['quotes']['latest_available'] if rebuilt.get('_exit') == 0 else None
    record('feat_refresh_fills_gaps', 'second pass fills the gaps, then rebuild', [('refresh', code(better), better['_seconds']), ('build', code(rebuilt), rebuilt['_seconds'])],
           ('SOURCES_REFRESHED', 'REPORT_ACCEPTED', True), (code(better), code(rebuilt), carried_after is not None and carried_after < 10),
           {'open_before': better.get('open_items_before'), 'open_after': better.get('open_items_after')})
    again = cli('refresh', ws, extra)
    record('feat_refresh_not_needed', 'complete edition needs no second pass', [('refresh', code(again), again['_seconds'])],
           True, code(again) in ('REFRESH_NOT_NEEDED', 'REFRESH_NO_IMPROVEMENT'), {'status': code(again)})

    # one command
    target = RUNS / 'feat_start' / 'proj'
    if target.parent.exists():
        shutil.rmtree(target.parent)
    started = cli('start', target, ['--date', '2026-10-21', '--credentials', str(mock)])
    record('feat_start', 'preflight and acquisition in one command', [('start', code(started), started['_seconds'])], 'READY_FOR_NEWS_SUMMARIES', code(started))
    blocked = cli('start', RUNS / 'feat_start' / 'none', ['--date', '2026-10-21'])
    record('feat_start_blocked', 'start stops at a failed preflight', [('start', code(blocked), blocked['_seconds'])],
           ('stop_and_report_environment', False), (blocked.get('next_action'), (RUNS / 'feat_start' / 'none').exists()))

    # number tracing in a real build (today, live news)
    parent = RUNS / 'feat_numbers'
    if parent.exists():
        shutil.rmtree(parent)
    ws = flow('feat_numbers_base', 'today, mock quotes, live news', 'REPORT_ACCEPTED', creds=mock, parent=parent)
    news = load(ws / 'news.json')
    total = len(news['market_news']) + len(news['company_news'])
    victim = (news['market_news'] or news['company_news'])[0]
    victim['text'] = victim['text'][:200] + ' ' + DATA['fake_number_text']
    (ws / 'news.json').write_text(json.dumps(news, ensure_ascii=False), encoding='utf-8')
    built = cli('build', ws)
    detail = inspect(built) if built.get('_exit') == 0 else {}
    shown = sum(int(n) for n in detail.get('news', '0+0').split('+'))
    record('feat_number_rejection', 'a story with an untraceable number is dropped, the rest published', [('build', code(built), built['_seconds'])],
           ('REPORT_ACCEPTED', 1, total - 1), (code(built), detail.get('rejections'), shown), {'rejected': built.get('news_number_rejections')})
    tasks = load(ws / 'summary-tasks.json')
    titles = {re.sub(r'\W', '', a['original_title']).casefold() for k in ('market_news', 'company_news') for a in tasks[k]}
    noisy = sum(re.sub(r'\W', '', line).casefold() in titles for k in ('market_news', 'company_news') for a in tasks[k] for line in a['body'].split('\n'))
    record('feat_body_noise', 'no story body carries another listed headline', [], 0, noisy)

    # health streak and pruning
    parent = RUNS / 'feat_health'
    if parent.exists():
        shutil.rmtree(parent)
    attention = []
    for day in ('2026-10-20', '2026-10-21', '2026-10-22'):
        ws = flow('feat_down_' + day, 'provider down three editions in a row', 'REPORT_ACCEPTED', date=day, creds=mock, modes={'*': 'http500'},
                  parent=parent, proj='edition-' + day, quality='q_incomplete')
        health = load(ws / 'RESULT.json').get('health', {})
        attention.append((health.get('consecutive_degraded_editions'), health.get('operator_attention')))
    record('feat_health_streak', 'third degraded edition raises operator attention', [], [(1, False), (2, False), (3, True)], attention)
    flow('feat_old_edition', 'an edition older than the reference window', 'REPORT_ACCEPTED', date='2026-08-10', creds=mock, parent=parent, proj='edition-2026-08-10')
    preview = cli('prune', parent)
    kept_before = (parent / 'edition-2026-08-10').is_dir()
    applied = cli('prune', parent, ['--apply'])
    record('feat_prune', 'preview lists the old edition only; apply removes it and keeps recent ones', [('prune', code(preview), preview['_seconds']), ('prune', code(applied), applied['_seconds'])],
           ('PRUNE_PREVIEW', True, 'PRUNE_APPLIED', False, True),
           (code(preview), kept_before, code(applied), (parent / 'edition-2026-08-10').exists(), (parent / 'edition-2026-10-22' / 'RESULT.json').is_file()),
           {'entries': preview.get('entries'), 'sample': preview.get('sample')})
    # chat commands: read-only replies
    seen = cli('health', parent, ['--days', '5'])
    record('cmd_health', 'health reply lists the three degraded editions', [('health', code(seen), seen['_seconds'])],
           ('HEALTH_REPORTED', 3, True, 0), (code(seen), len(seen.get('records') or []), seen.get('operator_attention'), seen.get('external_requests')))
    listed = cli('history', parent / 'edition-2026-10-22')
    record('cmd_history_list', 'history lists kept editions from a project path', [('history', code(listed), listed['_seconds'])],
           ('HISTORY_LISTED', 3), (code(listed), listed.get('edition_count')))
    one = cli('history', parent, ['--date', '2026-10-21'])
    record('cmd_history_edition', 'history shows one archived edition without re-acquiring', [('history', code(one), one['_seconds'])],
           ('HISTORY_EDITION_REPORTED', True), (code(one), '2026-10-21' in (one.get('reply_text') or '')))
    none = cli('history', parent, ['--date', '2026-01-01'])
    record('cmd_history_missing', 'unknown edition is reported plainly', [('history', code(none), none['_seconds'])], 'HISTORY_EDITION_NOT_FOUND', code(none))
    empty = RUNS / 'cmd_empty'
    empty.mkdir(exist_ok=True)
    blank = cli('health', empty)
    record('cmd_health_empty', 'no records yet', [('health', code(blank), blank['_seconds'])], 'HEALTH_NO_RECORDS', code(blank))
    helped = cli('help', empty)
    record('cmd_help', 'command list', [('help', code(helped), helped['_seconds'])], 'COMMANDS_LISTED', code(helped))
    doc_check = cli('doctor', empty / 'ed1')
    record('cmd_reply_texts', 'doctor, prune and refresh all include reply_text', [],
           (True, True, True), (bool(doc_check.get('reply_text')), bool(preview.get('reply_text')), bool(still.get('reply_text'))))
    inside = cli('prune', parent / 'edition-2026-10-22')
    record('feat_prune_guard', 'prune refuses a project directory', [('prune', code(inside), inside['_seconds'])], 'PRUNE_TASK_DIRECTORY_REQUIRED', code(inside))


SCENARIOS = {'features': s_features, 'fixes': s_fixes, 'guards': s_guards, 'real_dates': s_real_dates, 'mock_faults': s_mock_faults, 'degraded': s_degraded,
             'news_variants': s_news_variants, 'sequence': s_sequence, 'webhook': s_webhook}


def main():
    names = sys.argv[1:]
    if not names or names == ['list']:
        print(' '.join(SCENARIOS))
        return
    if names == ['all']:
        names = list(SCENARIOS)
    print('runs directory: %s' % RUNS, flush=True)
    mock = start_mock()
    for name in names:
        if name in REAL_GROUPS and REAL is None:
            print('== %s skipped: needs --credentials' % name, flush=True)
            continue
        print('== ' + name, flush=True)
        try:
            SCENARIOS[name](mock)
        except Exception as exc:  # keep going; a driver crash is itself a finding
            record(name + '_driver', 'driver exception', [], 'no exception', '%s: %s' % (type(exc).__name__, exc))
        out = RUNS / ('_results_' + name + '.json')
        mine = [r for r in RESULTS if r.get('_group') is None]
        for r in mine:
            r['_group'] = name
        out.write_text(json.dumps(mine, ensure_ascii=False, indent=1), encoding='utf-8')
    failed = [r['scenario'] for r in RESULTS if r['verdict'] != 'PASS']
    print('TOTAL %d PASS %d FAIL %d %s' % (len(RESULTS), len(RESULTS) - len(failed), len(failed), failed))
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
