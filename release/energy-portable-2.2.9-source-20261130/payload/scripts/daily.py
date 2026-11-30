"""Standalone Energy Daily CLI: prepare sources once, summarize once, build once."""
from __future__ import annotations

from contextlib import contextmanager
import argparse
import concurrent.futures
import datetime as dt
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import BEIJING, RELEASES, VERSION, Failure, credentials, digest, load, now, save, since
import market
import research
import news_history
from capture import capture_page
from report_renderer import render as render_template, price_text, change_text
from browser_runtime import observe_runtime, runtime_browser
from delivery_text import host_conversation_context, report_text, require_same_conversation, html_report_url

# Delivery composition does not invalidate previously prepared evidence.
PROJECT_VERSIONS = since(RELEASES[0])
# Sources prepared from 2.1.13 on share the current quote projection rules.
CURRENT_PROJECTION = since('2.1.13')
PROGRAMMATIC_BASIS = 'PROGRAMMATIC_FIXED_TEMPLATE_CHECKS'
SCREENSHOT_NEWS_STYLE = '.news .ext{display:none}'
TEXT_CLIPPED_COUNT = '''() => [...document.querySelectorAll('main.report *')].filter(node => {
    if (node instanceof SVGElement) return false;
    const style = getComputedStyle(node);
    const clips = style.overflowX !== 'visible' || style.overflowY !== 'visible' || style.textOverflow === 'ellipsis'
        || (style.webkitLineClamp && style.webkitLineClamp !== 'none');
    return clips && (node.scrollWidth > node.clientWidth + 1 || node.scrollHeight > node.clientHeight + 1);
}).length'''
# Image only: a story longer than five lines (including its standalone title) loses
# whole trailing sentences, never part of one, and its first sentence always stays.
SCREENSHOT_NEWS_TRIM = '''() => {
    let hidden = 0;
    for (const story of document.querySelectorAll('.news p')) {
        const limit = parseFloat(getComputedStyle(story).lineHeight) * 5 + 2;
        const parts = [...story.querySelectorAll('span.s')];
        for (let i = parts.length - 1; i >= 1 && story.getBoundingClientRect().height > limit; i--) {
            parts[i].style.display = 'none';
            hidden++;
        }
    }
    return hidden;
}'''
# A larger one-edition move is shown with its value and a review mark, never hidden.
REVIEW_LIMITS = {'oil': 25, 'gas': 40, 'freight': 50, 'stocks': 21, 'fx': 5}
# Market and finance windows reach back three months; older editions are unreferenced.
PRUNE_AFTER_DAYS = 100
REPORT_SECTIONS = ('原油市场', '天然气市场', '航运运费', '石油公司与股市', '汇率与美元', '油气市场重要新闻', '石油公司动态')


def verify_png_structure(path):
    """Validate the screenshot stream without OCR or another model/browser turn."""
    require(path.is_file() and 1000 < path.stat().st_size <= 64 * 1024 * 1024, 'PNG_INVALID')
    raw = path.read_bytes()
    require(raw.startswith(b'\x89PNG\r\n\x1a\n'), 'PNG_INVALID')
    offset, header, compressed, ended = 8, None, bytearray(), False
    while offset < len(raw):
        require(offset + 12 <= len(raw), 'PNG_CHUNK_INVALID')
        size = struct.unpack('>I', raw[offset:offset + 4])[0]
        kind = raw[offset + 4:offset + 8]
        end = offset + 12 + size
        require(end <= len(raw), 'PNG_CHUNK_INVALID')
        payload = raw[offset + 8:end - 4]
        require(zlib.crc32(kind + payload) & 0xffffffff == struct.unpack('>I', raw[end - 4:end])[0], 'PNG_CHUNK_CRC_INVALID')
        if header is None:
            require(kind == b'IHDR' and size == 13, 'PNG_HEADER_INVALID')
            header = struct.unpack('>IIBBBBB', payload)
        elif kind == b'IHDR':
            raise Failure('PNG_HEADER_INVALID')
        if kind == b'IDAT':
            compressed.extend(payload)
        if kind == b'IEND':
            require(size == 0 and end == len(raw), 'PNG_TRAILING_DATA_INVALID')
            ended = True
        offset = end
    require(ended and header is not None and compressed, 'PNG_STREAM_INCOMPLETE')
    width, height, depth, color, compression, filtering, interlace = header
    require(width == 780 and 1000 <= height <= 50000, 'PNG_DIMENSIONS_INVALID')
    require(depth == 8 and color in (2, 6) and (compression, filtering, interlace) == (0, 0, 0), 'PNG_ENCODING_UNSUPPORTED')
    row_bytes = 1 + width * (3 if color == 2 else 4)
    expected = row_bytes * height
    require(expected <= 128 * 1024 * 1024, 'PNG_DECODE_BOUND')
    decoder = zlib.decompressobj()
    try:
        decoded = decoder.decompress(compressed, expected + 1)
    except zlib.error:
        raise Failure('PNG_STREAM_INVALID') from None
    require(len(decoded) == expected and decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail,
            'PNG_STREAM_INVALID')
    require(all(decoded[index] <= 4 for index in range(0, expected, row_bytes)), 'PNG_FILTER_INVALID')
    return {'width': width, 'height': height, 'structure_verified': True}


def inspect_report_dom(page, data):
    """Check the fixed template's actual loaded DOM; no OCR or semantic judgment."""
    facts = [value for key in ('market_news', 'company_news') for item in data[key] for value in (item['title'], item['text'])]
    expected_titles = list(REPORT_SECTIONS[:5]) + (['油气市场重要新闻'] if data['market_news'] else []) + (['石油公司动态'] if data['company_news'] else [])
    observed = page.evaluate('''facts => {
        const clean = value => value.replace(/\\s+/g, ' ').trim();
        const body = clean(document.body.innerText);
        const sections = [...document.querySelectorAll('main.report > section')];
        const visible = element => {
            const box = element.getBoundingClientRect(), style = getComputedStyle(element);
            return box.width > 0 && box.height > 0 && style.display !== 'none' && style.visibility !== 'hidden';
        };
        const countByTitle = title => {
            const sec = sections.find(s => s.querySelector('h2')?.textContent.trim() === title);
            return sec ? sec.querySelectorAll('.news article').length : 0;
        };
        return {
            titles: sections.map(s => s.querySelector('h2')?.textContent.trim()),
            news_counts: [countByTitle('油气市场重要新闻'), countByTitle('石油公司动态')],
            quote_count: document.querySelectorAll('.quote').length,
            freight_rows: document.querySelectorAll('.freight-table tbody tr').length,
            all_sections_visible: sections.every(visible),
            fonts_loaded: document.fonts.status === 'loaded',
            news_text_present: facts.every(text => body.includes(clean(text))),
            replacement_character_present: body.includes('\\ufffd'),
            incomplete_banner: [...document.querySelectorAll('main.report > aside')].some(n => n.textContent.includes('数据不完整')),
            hidden_screenshot_banners: [...document.querySelectorAll('main.report > aside[data-energy-screenshot-quality-note="true"]')]
                .filter(n => getComputedStyle(n).display === 'none').length
        };
    }''', facts)
    require(observed.get('titles') == expected_titles, 'REPORT_SECTION_SET_INVALID')
    require(observed.get('news_counts') == [len(data['market_news']), len(data['company_news'])]
            and observed.get('news_text_present') is True, 'REPORT_NEWS_CONTENT_INVALID')
    require(observed.get('quote_count') == sum(len(data[k]) for k in ('oil', 'gas', 'stocks', 'fx'))
            and type(observed.get('freight_rows')) is int
            and observed['freight_rows'] * 2 == len(data['freight']), 'REPORT_QUOTE_SET_INVALID')
    require(observed.get('all_sections_visible') is True and observed.get('fonts_loaded') is True
            and observed.get('replacement_character_present') is False, 'REPORT_LAYOUT_CONTENT_INVALID')
    require(observed.get('incomplete_banner') is (not data['formal_report_ready']), 'REPORT_MISSING_DATA_LABEL_INVALID')
    require(observed.get('hidden_screenshot_banners') == (0 if data['formal_report_ready'] else 1), 'REPORT_SCREENSHOT_MODE_INVALID')
    return {'basis': PROGRAMMATIC_BASIS, 'dom_sections_verified': len(expected_titles), 'news_content_verified': True,
            'quote_set_verified': True, 'missing_data_label_verified': True, 'fonts_loaded': True,
            'model_visual_review_used': False, 'ocr_used': False}


def configure_screenshot_mode(page, data):
    # HTML already hides this exact global warning. Screenshot validation
    # preserves that choice; JSON/TXT quality and per-quote dates stay intact.
    count = page.evaluate('''() => {
        const banners = [...document.querySelectorAll('main.report > aside')];
        if (banners.length === 0) return 0;
        if (banners.length !== 1 || !banners[0].textContent.startsWith('数据不完整 · 本期含取数缺口')
            || !banners[0].textContent.includes('完整性与原因见随附 JSON。')) return -1;
        if (!banners[0].hidden || getComputedStyle(banners[0]).display !== 'none') return -1;
        banners[0].setAttribute('data-energy-screenshot-quality-note', 'true');
        return 1;
    }''')
    require(count == (0 if data['formal_report_ready'] else 1), 'REPORT_GLOBAL_WARNING_IDENTITY_INVALID')
    page.add_style_tag(content='main.report > aside[data-energy-screenshot-quality-note="true"] { display:none!important; }')
    return count == 1


def render(data):
    """Hide only the fixed global warning in both delivered HTML and PNG."""
    html = render_template(data)
    if not data.get('formal_report_ready', True):
        prefix = '<aside style="background:#fff0df;'
        require(html.count(prefix) == 1, 'REPORT_GLOBAL_WARNING_IDENTITY_INVALID')
        html = html.replace(prefix, '<aside hidden style="display:none;background:#fff0df;', 1)
    return html


def require(ok, code, **details):
    if not ok:
        raise Failure(code, **details)


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def command(action, project, extra=None):
    parts = [sys.executable, str(Path(__file__).resolve()), action, '--workspace', str(project)]
    parts.extend(extra or [])
    return subprocess.list2cmdline(parts) if os.name == 'nt' else shlex.join(parts)


def news_stage_receipt(project, compact, ready_status):
    """Expose the next editorial step without treating candidate counts as completion."""
    minimums = {'market_news': 3, 'company_news': 5}
    counts = {section: len(compact[section]) for section in minimums}
    deficits = {section: max(0, minimums[section] - counts[section]) for section in minimums}
    return {'status': ready_status,
            'news_candidate_counts': counts, 'news_minimum_counts': minimums, 'news_deficits': deficits,
            'news_supplement_required': False, 'completion_confirmed': False, 'publication_allowed': False,
            'required_action': 'write_news_summaries' if any(counts.values()) else 'build',
            'next_action': 'write_news_summaries_then_build' if any(counts.values()) else 'build',
            'next_command': command('build', project),
            'next_command_requires_news_file': True,
            'evidence_protocol': str(Path(__file__).resolve().parent.parent / 'references/evidence.md')}


def browser_candidates():
    paths = []
    explicit = os.environ.get('REPORT_BROWSER_EXECUTABLE')
    if explicit:
        paths.append(explicit)
    caches = [os.environ.get('PLAYWRIGHT_BROWSERS_PATH'), '/opt/ms-playwright']
    try:
        home = Path.home()
        caches.extend((home / '.cache/ms-playwright', home / 'AppData/Local/ms-playwright', home / 'Library/Caches/ms-playwright'))
    except (OSError, RuntimeError):
        pass
    for key in ('XDG_CACHE_HOME', 'LOCALAPPDATA'):
        if os.environ.get(key):
            caches.append(Path(os.environ[key]) / 'ms-playwright')
    for cache in filter(None, caches):
        if str(cache) == '0':  # Playwright's hermetic-install sentinel is not a directory.
            continue
        base = Path(cache)
        try:
            if not base.is_dir():
                continue
            for pattern in ('chromium_headless_shell-*/chrome-*/headless_shell*', 'chromium_headless_shell-*/chrome-*/chrome-headless-shell*'):
                paths.extend(str(p) for p in sorted(base.glob(pattern), reverse=True))
        except OSError:
            # Other users' caches can exist but be unsearchable. Discovery must
            # not prevent an accessible system browser from being attempted.
            continue
    paths.extend(filter(None, (shutil.which(name) for name in ('chromium', 'chromium-browser', 'google-chrome'))))
    paths.extend(('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge'))
    paths.extend(('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe', 'C:/Program Files/Google/Chrome/Application/chrome.exe'))
    accepted, seen = [], set()
    for name in paths:
        try:
            path = Path(name)
            if not path.is_file() or not os.access(path, os.R_OK | os.X_OK):
                continue
            identity = os.path.normcase(str(path.resolve(strict=True)))
        except OSError:
            continue
        if identity not in seen:
            seen.add(identity)
            accepted.append(str(path))
    return accepted


def doctor(credential_path=None, workspace=None, edition_date=None, news_as_of=None):
    credential_error = None
    try:
        credentials(credential_path)
        configured = True
    except Failure as exc:
        configured, credential_error = False, exc.code
    except (OSError, ValueError, TypeError):
        configured, credential_error = False, 'CREDENTIAL_FORMAT_INVALID'
    observed = observe_runtime()
    python_ok = sys.version_info >= (3, 10)
    playwright_ok = importlib.util.find_spec('playwright') is not None
    binding = observed.get('operator_binding_present') is True
    applicable = observed.get('operator_binding_applicable', binding) is True
    runtime_ok = not (binding and applicable) or observed.get('operator_runtime_ready') is True
    ready = python_ok and playwright_ok and configured and runtime_ok
    errors = []
    if not runtime_ok:
        errors.append(observed.get('error_code') or 'BROWSER_RUNTIME_UNAVAILABLE')
    if not python_ok:
        errors.append('PYTHON_310_REQUIRED')
    if not playwright_ok:
        errors.append('PLAYWRIGHT_REQUIRED')
    if not configured:
        errors.append('CREDENTIALS_NOT_CONFIGURED')
    result = {'status': 'ENVIRONMENT_OBSERVED', 'python': platform.python_version(), 'architecture': platform.machine(),
            'python_supported': python_ok, 'playwright_installed': playwright_ok,
            'browser_candidate_count': len(browser_candidates()), 'credentials_configured': configured,
            'operator_browser_runtime_binding_present': binding, 'runtime_observation': observed,
            'proxy_configured': any(os.getenv(key) for key in ('ENERGY_DAILY_HTTP_PROXY', 'HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy')),
            'credential_values_exported': False, 'external_requests': 0,
            'ready_for_report': ready, 'readiness_basis': 'READ_ONLY_PREREQUISITES',
            'delivery_requires_host_conversation_context': True, 'conversation_context_checked': False,
            'next_action': 'prepare' if ready else 'stop_and_report_environment',
            'network_and_browser_launch_not_yet_tested': True}
    if credential_error:
        # Only the defect class is reported, never a configured value.
        result['credential_error_code'] = credential_error
    if errors:
        result.update(readiness_error_codes=errors, recovery_scope='operator', retry_allowed=False,
                      dependency_installation_can_repair=False)
    if ready and workspace:
        extra = []
        if credential_path:
            extra += ['--credentials', str(Path(credential_path).expanduser().resolve())]
        if edition_date:
            extra += ['--date', edition_date]
        if news_as_of:
            extra += ['--news-as-of', news_as_of]
        result['next_command'] = command('prepare', Path(workspace).expanduser().resolve(), extra)
    reply_lines = ['环境检查：' + ('就绪' if ready else '未就绪'),
                   'Python %s｜Playwright %s｜浏览器候选 %d｜凭据 %s' % (
                       result['python'], '已安装' if playwright_ok else '缺失', result['browser_candidate_count'],
                       '已配置' if configured else ('异常（%s）' % credential_error if credential_error else '未配置'))]
    if errors:
        reply_lines.append('阻塞错误码：' + '、'.join(errors))
    result['reply_text'] = '\n'.join(reply_lines) + '\n'
    return result


def begin(args):
    try:
        publication = dt.date.fromisoformat(args.date) if args.date else now().date()
        cutoff = dt.datetime.fromisoformat(args.news_as_of) if args.news_as_of else min(now(), dt.datetime.combine(publication, dt.time.max, BEIJING))
    except ValueError:
        raise Failure('EDITION_DATE_OR_CUTOFF_INVALID') from None
    require(publication <= now().date(), 'FUTURE_EDITION_NOT_AVAILABLE')
    require(cutoff.tzinfo is not None and cutoff <= now() and cutoff.astimezone(BEIJING).date() <= publication, 'NEWS_CUTOFF_INVALID')
    project = Path(args.workspace).expanduser().resolve() if args.workspace else (Path.cwd() / ('energy-daily-' + publication.isoformat() + '-' + uuid.uuid4().hex[:8])).resolve()
    project.mkdir(parents=True, exist_ok=True)
    with project_lock(project):
        return prepare_locked(args, project, publication, cutoff)


def prepare_locked(args, project, publication, cutoff):
    state_path = project / 'PROJECT.json'
    if state_path.is_file():
        state = load(state_path)
        require(state.get('version') in PROJECT_VERSIONS, 'PROJECT_VERSION_MISMATCH')
        if args.date:
            require(state['publication_date'] == args.date, 'PROJECT_DATE_MISMATCH')
        if args.news_as_of:
            require(dt.datetime.fromisoformat(state['news_as_of']) == cutoff, 'PROJECT_CUTOFF_MISMATCH')
        for name in ('market', 'financial', 'research'):
            source = project / (name + '.json')
            require(source.is_file() and digest(source.read_bytes()) == state['input_hashes'][name], 'PREPARED_SOURCE_CHANGED', input=name)
        if not (project / 'summary-tasks.json').is_file():
            require(digest((project / 'research.json').read_bytes()) == state['input_hashes']['research'], 'PREPARED_SOURCE_CHANGED')
            research.write_summary_tasks(project, load(project / 'research.json'))
        compact = load(project / 'summary-tasks.json')
        return {'project': str(project), 'publication_date': state['publication_date'],
                'data_date': state['data_date'], 'requested_data_date': state.get('requested_data_date', state['data_date']),
                'prepared_at': state.get('prepared_at'),
                'market_news_candidates': len(compact['market_news']), 'company_news_candidates': len(compact['company_news']),
                'research_file': str(project / 'summary-tasks.json'), 'news_file': str(project / 'news.json'),
                'collection_restarted': False,
                'quotes_not_refreshed': True, 'reuse_reason': 'PROJECT_ALREADY_PREPARED',
                **news_stage_receipt(project, compact, 'SOURCES_ALREADY_PREPARED')}
    started = time.monotonic()
    print(json.dumps({'phase': 'ACQUIRE_PARALLEL', 'stages': ['market', 'finance', 'news']}), file=sys.stderr, flush=True)
    # No shell state, server deployment, cluster service or platform SDK needed.
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        tasks = {name: pool.submit(acquisition_job, name, project, publication, cutoff, args) for name in ('market', 'finance', 'news')}
        names = {future: name for name, future in tasks.items()}
        results = {}
        for future in concurrent.futures.as_completed(names):
            name = names[future]
            results[name] = future.result()
            print(json.dumps({'phase': 'SOURCE_STAGE_FINISHED', 'stage': name}), file=sys.stderr, flush=True)
    requested_target = market.previous_weekday(publication).isoformat()
    effective_target = results['market']['data_date']
    require(effective_target == requested_target, 'MARKET_TARGET_DATE_MISMATCH')
    catalog = news_history.recover(project, results['news'], research.timestamp)
    save(project / 'research.json', catalog)
    research.write_summary_tasks(project, catalog)
    news_history.remember(project, catalog)
    state = {'version': VERSION, 'publication_date': publication.isoformat(), 'data_date': effective_target,
             'requested_data_date': requested_target,
             'news_as_of': cutoff.isoformat(), 'prepared_at': now().isoformat(), 'prepare_seconds': round(time.monotonic() - started, 3),
             'input_hashes': {name: digest((project / file).read_bytes()) for name, file in (('market', 'market.json'), ('financial', 'financial.json'), ('research', 'research.json'))}}
    # A compact template prevents the model from re-authoring source identities.
    articles = results['news']['articles']
    compact = load(project / 'summary-tasks.json')
    template = {'publication_date': publication.isoformat(), 'news_as_of': cutoff.isoformat(), 'market_news': [], 'company_news': []}
    save(project / 'news.json', template)
    save(state_path, state)
    return {'project': str(project), 'news_history_warnings':catalog.get('history_warnings', []), **state,
            'market_news_candidates': len(compact['market_news']), 'company_news_candidates': len(compact['company_news']),
            'market_data_complete': results['market']['market_complete'],
            'market_reference_count': results['market'].get('market_reference_count', 0),
            'freight_reference_count': results['market'].get('freight_reference_count', 0),
            'freight_reference_dates': sorted({q['date'] for q in results['market']['freight'] if q.get('status') == 'latest_available'}),
            'freight_reference_search_complete': results['market'].get('freight_reference_search_complete', False),
            'financial_quotes_available': sum(q['value'] is not None for key in ('stocks', 'fx') for q in results['finance'][key]),
            'news_articles_with_original_pages': len(articles), 'research_file': str(project / 'summary-tasks.json'),
            'news_file': str(project / 'news.json'),
            'credential_values_exported': False, 'collection_restarted': False,
            **news_stage_receipt(project, compact, 'READY_FOR_NEWS_SUMMARIES')}


def run_worker(task, project, publication, cutoff, args):
    """One bounded acquisition subprocess; False when it failed or overran."""
    budget = {'market': args.market_budget, 'finance': args.finance_budget, 'news': args.news_budget}[task]
    argv = [sys.executable, str(Path(__file__).resolve()), '_acquire', '--task', task, '--workspace', str(project),
            '--date', publication.isoformat(), '--news-as-of', cutoff.isoformat(), '--market-budget', str(args.market_budget),
            '--finance-budget', str(args.finance_budget), '--news-budget', str(args.news_budget)]
    if args.credentials:
        argv += ['--credentials', args.credentials]
    if args.cache:
        argv += ['--cache', args.cache]
    try:
        # A parent-enforced subprocess timeout also bounds DNS/slow-drip reads.
        # Worker programs spawn no further children and publish files atomically.
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=budget + 15, check=False)
        return (not result.returncode and len(result.stdout) <= 16384 and len(result.stderr) <= 65536
                and json.loads(result.stdout).get('status') == 'ACQUISITION_FINISHED')
    except Exception:
        return False


def acquisition_job(task, project, publication, cutoff, args):
    try:
        if not run_worker(task, project, publication, cutoff, args):
            raise Failure('ACQUISITION_WORKER_FAILED')
        return load(project / {'market': 'market.json', 'finance': 'financial.json', 'news': 'research.json'}[task])
    except Exception:
        target = market.previous_weekday(publication).isoformat()
        if task == 'market':
            value = market.build(market.previous_months(dt.date.fromisoformat(target)).isoformat(), target, [], {target: 'ACQUISITION_DEADLINE_OR_WORKER_FAILURE'})
            save(project / 'market.json', value)
        elif task == 'finance':
            quotes = []
            for name, code, symbol, unit in research.STOCKS + research.FX:
                proof = {'retrieved_at': now().isoformat(), 'file': 'sources/financial-worker-failure.json'}
                quotes.append(research.financial_quote(name, code, unit, target, [], '固定来源未取得', 'https://gu.qq.com/' + symbol, proof))
            save(project / 'sources/financial-worker-failure.json', {'status': 'missing', 'reason': 'ACQUISITION_DEADLINE_OR_WORKER_FAILURE'})
            value = {'data_date': target, 'stocks': quotes[:5], 'fx': quotes[5:]}
            save(project / 'financial.json', value)
        else:
            value = {'publication_date': publication.isoformat(), 'news_as_of': cutoff.isoformat(), 'articles': [],
                     'source_failures': [{'error_code': 'ACQUISITION_DEADLINE_OR_WORKER_FAILURE'}]}
            save(project / 'research.json', value)
            research.write_summary_tasks(project, value)
        return value


def worker(args):
    project, publication = Path(args.workspace).resolve(), dt.date.fromisoformat(args.date)
    if args.task == 'market':
        market.acquire(project, publication, args.credentials, args.cache, args.market_budget)
    elif args.task == 'finance':
        research.acquire_finance(project, publication, args.finance_budget)
    elif args.task == 'news':
        research.acquire_news(project, publication, dt.datetime.fromisoformat(args.news_as_of), args.news_budget)
    else:
        raise Failure('ACQUISITION_TASK_INVALID')
    return {'status': 'ACQUISITION_FINISHED', 'task': args.task}


def start(args):
    """Preflight and acquisition in one command; stops at the preflight when it fails."""
    observed = doctor(args.credentials, args.workspace, args.date, args.news_as_of)
    if not observed['ready_for_report']:
        return observed
    return dict(begin(args), preflight='READ_ONLY_PREREQUISITES_PASSED')


def open_items(project):
    energy, finance = load(project / 'market.json'), load(project / 'financial.json')
    quotes = [q for kind in ('oil', 'gas', 'freight') for q in energy[kind]] + [q for kind in ('stocks', 'fx') for q in finance[kind]]
    return sum(q.get('status') in ('missing', 'latest_available') for q in quotes)


def refresh(args):
    """Second pass for an edition that went out with gaps: quotes only, news untouched.

    The prepared sources are replaced only when the new pass leaves fewer quotes
    missing or carried forward; otherwise every file is put back byte for byte.
    """
    project = Path(args.workspace).expanduser().resolve()
    require((project / 'PROJECT.json').is_file(), 'WORKSPACE_REQUIRED')
    with project_lock(project):
        state = load(project / 'PROJECT.json')
        require(state.get('version') in CURRENT_PROJECTION, 'PROJECT_VERSION_MISMATCH')
        for name, file in (('market', 'market.json'), ('financial', 'financial.json')):
            require(digest((project / file).read_bytes()) == state['input_hashes'][name], 'PREPARED_SOURCE_CHANGED', input=name)
        before = open_items(project)
        if not before:
            return {'status': 'REFRESH_NOT_NEEDED', 'open_items': 0, 'next_command': command('build', project),
                    'reply_text': '补刊检查：%s 这一期已无缺值或沿用报价，无需补刊。\n' % state['publication_date']}
        publication, cutoff = dt.date.fromisoformat(state['publication_date']), dt.datetime.fromisoformat(state['news_as_of'])
        kept = {path: path.read_bytes() for path in (project / 'market.json', project / 'financial.json', *sorted((project / 'sources').glob('finance-*')))}
        after = None
        if all(run_worker(task, project, publication, cutoff, args) for task in ('market', 'finance')):
            try:
                if load(project / 'market.json')['data_date'] == load(project / 'financial.json')['data_date'] == state['data_date']:
                    after = open_items(project)
            except (OSError, ValueError, KeyError, TypeError, Failure):
                after = None
        if after is None or after >= before:
            for path in (project / 'sources').glob('finance-*'):
                if path not in kept:
                    path.unlink()
            for path, raw in kept.items():
                path.write_bytes(raw)
            return {'status': 'REFRESH_NO_IMPROVEMENT', 'open_items': before, 'prepared_sources_restored': True,
                    'next_command': command('build', project),
                    'reply_text': '补刊检查：%s 这一期重取行情后缺值与沿用项未减少（仍为 %d 项），已保持原样。\n' % (state['publication_date'], before)}
        state['input_hashes'].update(market=digest((project / 'market.json').read_bytes()), financial=digest((project / 'financial.json').read_bytes()))
        state.setdefault('refreshes', []).append({'at': now().isoformat(), 'open_items_before': before, 'open_items_after': after})
        save(project / 'PROJECT.json', state)
        return {'status': 'SOURCES_REFRESHED', 'open_items_before': before, 'open_items_after': after, 'news_unchanged': True,
                'next_action': 'build', 'next_command': command('build', project),
                'reply_text': '补刊取数完成：%s 缺值与沿用项由 %d 项降至 %d 项，新闻未变动，可继续构建重出。\n' % (state['publication_date'], before, after)}


def prune(args):
    """List (and with --apply remove) editions and dated history older than the reference window."""
    parent = Path(args.workspace).expanduser().resolve()
    require(parent.is_dir() and not (parent / 'PROJECT.json').exists(), 'PRUNE_TASK_DIRECTORY_REQUIRED')
    limit = (now().date() - dt.timedelta(days=PRUNE_AFTER_DAYS)).isoformat()
    dated = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
    expired = []
    for child in sorted(parent.iterdir()):
        if child.is_symlink() or not child.is_dir() or child.name.startswith('.'):
            continue
        try:
            state = load(child / 'PROJECT.json')
        except (OSError, ValueError, Failure):
            continue
        day = state.get('publication_date') if isinstance(state, dict) else None
        if state.get('version') in PROJECT_VERSIONS and isinstance(day, str) and dated.fullmatch(day) and day < limit:
            expired.append(child)
    for folder in ('.energy-daily-quotes', '.energy-daily-quotes/market', '.energy-daily-news', '.energy-daily-health'):
        base = parent / folder
        if base.is_dir() and not base.is_symlink():
            expired.extend(entry for entry in sorted(base.iterdir())
                           if not entry.is_symlink() and dated.fullmatch(entry.name[:10]) and entry.name[:10] < limit
                           and (entry.is_dir() or entry.name[10:] == '.json'))
    removed = 0
    if args.apply:
        for entry in expired:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
    sample = [str(entry.relative_to(parent)).replace('\\', '/') for entry in expired[:20]]
    if args.apply:
        reply = '旧数据清理完成：已删除早于 %s 的 %d 项过期记录。\n' % (limit, removed)
    elif expired:
        reply = '旧数据清理预览：共有 %d 项早于 %s 的过期记录可清理（未删除；如需执行请明确确认删除）。\n样例：%s\n' % (len(expired), limit, '、'.join(sample[:5]))
    else:
        reply = '旧数据清理预览：没有早于 %s 的过期记录。\n' % limit
    return {'status': 'PRUNE_APPLIED' if args.apply else 'PRUNE_PREVIEW', 'older_than': limit, 'entries': len(expired),
            'removed': removed, 'sample': sample, 'reply_text': reply}


def task_directory(path):
    """The directory holding one task's editions; a project path resolves to its parent."""
    folder = Path(path).expanduser().resolve()
    require(folder.is_dir(), 'TASK_DIRECTORY_REQUIRED')
    return folder.parent if (folder / 'PROJECT.json').is_file() else folder


def health(args):
    """Recent health records as a ready reply; reads files only."""
    task = task_directory(args.workspace)
    folder = Path(os.environ.get('ENERGY_DAILY_HEALTH') or task / '.energy-daily-health')
    records = []
    for entry in sorted(folder.glob('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].json'), reverse=True)[:args.days] if folder.is_dir() else []:
        try:
            record = load(entry)
            if isinstance(record, dict) and record.get('publication_date') == entry.stem:
                records.append(record)
        except (OSError, ValueError, Failure):
            continue
    if not records:
        return {'status': 'HEALTH_NO_RECORDS', 'task_directory': str(task), 'external_requests': 0,
                'reply_text': '日报健康记录：本任务目录下还没有记录。完成一期日报构建后会自动生成。\n'}
    latest = records[0]
    degraded = sum(bool(r.get('degraded')) for r in records)
    lines = ['日报健康记录（最近 %d 期）' % len(records),
             '最新一期：%s，报告状态：%s' % (latest['publication_date'], latest.get('quality')),
             '连续降级：%d 期；需要运维关注：%s' % (latest.get('consecutive_degraded_editions', 0), '是' if latest.get('operator_attention') else '否'),
             '期内降级 %d 期，正常 %d 期' % (degraded, len(records) - degraded), '']
    for r in records:
        notes = [text % r[key] for key, text in (('missing_quotes', '缺值%d项'), ('carried_quotes', '沿用%d项'), ('backup_source_quotes', '备用来源%d项'),
                                                  ('review_flags', '波动异常%d项'), ('acquisition_failures', '取数失败%d日'),
                                                  ('news_number_rejections', '新闻剔除%d条')) if r.get(key)]
        lines.append('%s｜%s｜新闻%d条｜%s' % (r['publication_date'], r.get('quality'), r.get('news_published', 0), '、'.join(notes) or '无异常'))
    return {'status': 'HEALTH_REPORTED', 'task_directory': str(task), 'records': records, 'latest': latest,
            'operator_attention': bool(latest.get('operator_attention')), 'external_requests': 0, 'reply_text': '\n'.join(lines) + '\n'}


def history(args):
    """Editions kept in the task directory, or the figures of one edition; reads files only."""
    task = task_directory(args.workspace)
    editions = []
    for child in sorted(task.iterdir()):
        if child.is_symlink() or not child.is_dir() or child.name.startswith('.'):
            continue
        try:
            state, receipt = load(child / 'PROJECT.json'), load(child / 'RESULT.json')
            report = next(Path(item['path']) for item in receipt['files'] if item['path'].endswith('.json'))
            if receipt.get('status') == 'REPORT_ACCEPTED' and report.is_file():
                editions.append({'publication_date': state['publication_date'], 'data_date': state['data_date'], 'quality': receipt.get('quality'),
                                 'accepted_at': receipt.get('accepted_at'), 'project': str(child), 'report_json': str(report),
                                 'files': [item['path'] for item in receipt['files']]})
        except (OSError, ValueError, KeyError, TypeError, StopIteration, Failure):
            continue
    editions.sort(key=lambda item: (item['publication_date'], item.get('accepted_at') or ''), reverse=True)
    if args.date:
        match = next((item for item in editions if item['publication_date'] == args.date), None)
        if match is None:
            return {'status': 'HISTORY_EDITION_NOT_FOUND', 'task_directory': str(task), 'publication_date': args.date, 'external_requests': 0,
                    'reply_text': '历史日报：本任务目录下没有 %s 这一期。\n' % args.date}
        data = load(match['report_json'])
        return {'status': 'HISTORY_EDITION_REPORTED', 'task_directory': str(task), 'edition': match, 'external_requests': 0,
                'reply_text': '历史日报（已存档原文，未重新取数）\n' + reply_text(data)}
    if not editions:
        return {'status': 'HISTORY_NO_EDITIONS', 'task_directory': str(task), 'external_requests': 0,
                'reply_text': '历史日报：本任务目录下还没有已完成的期次。\n'}
    shown, seen = [], set()
    for item in editions:
        if item['publication_date'] not in seen:
            seen.add(item['publication_date'])
            shown.append(item)
    shown = shown[:args.days]
    lines = ['历史日报（最近 %d 期，共 %d 期）' % (len(shown), len(seen))]
    lines += ['%s｜行情日 %s｜%s' % (item['publication_date'], item['data_date'], item['quality']) for item in shown]
    lines.append('查看某一期的数据：查看历史数据 加日期，例如 %s。' % shown[0]['publication_date'])
    return {'status': 'HISTORY_LISTED', 'task_directory': str(task), 'editions': shown, 'edition_count': len(seen),
            'external_requests': 0, 'reply_text': '\n'.join(lines) + '\n'}


def commands():
    return {'status': 'COMMANDS_LISTED', 'version': VERSION, 'external_requests': 0, 'reply_text': '\n'.join((
        '油气与金融市场日报 可用指令（%s）' % VERSION.split('-')[0],
        '生成今天的油气日报：采集行情和新闻，生成长图、网页、数据和文字四件',
        '生成某日日报 加日期：按指定发布日期生成',
        '查看健康信号：最近各期的报告状态、缺值与沿用、连续降级期数',
        '查看历史数据：已存档的期次清单；加日期查看那一期的行情与新闻',
        '补刊 加日期：对带缺值或沿用报价的一期重取行情，有改善才重出',
        '环境检查：只读检查运行条件，不联网',
        '清理预览：列出超过 100 天、已不被引用的旧期次（删除须运维确认后执行）')) + '\n'}


def health_record(project, data):
    """One status line per edition for whoever watches the unattended task."""
    quotes = [q for kind in ('oil', 'gas', 'freight', 'stocks', 'fx') for q in data[kind]]
    record = {'publication_date': data['publication_date'], 'data_date': data['data_date'], 'quality': data['quality'],
              'market_complete': data['formal_report_ready'],
              'missing_quotes': sum(q.get('status') == 'missing' for q in quotes),
              'carried_quotes': sum(q.get('status') == 'latest_available' for q in quotes),
              'backup_source_quotes': sum(q.get('source_role') == 'backup' for q in quotes),
              'review_flags': sum(bool(q.get('review_flag')) for q in quotes),
              'acquisition_failures': len(data.get('acquisition_failures') or {}),
              'news_published': len(data['market_news']) + len(data['company_news']),
              'news_number_rejections': len(data.get('news_number_rejections') or []),
              'news_history_warnings': len(data.get('news_history_warnings') or []), 'recorded_at': now().isoformat()}
    record['degraded'] = not record['market_complete'] or record['missing_quotes'] > 0
    folder = Path(os.environ.get('ENERGY_DAILY_HEALTH') or project.parent / '.energy-daily-health')
    streak = 0
    if record['degraded'] and folder.is_dir():
        cur_day = dt.date.fromisoformat(data['publication_date'])
        for entry in sorted(folder.glob('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].json'), reverse=True):
            if streak >= 60:
                break
            try:
                entry_day = dt.date.fromisoformat(entry.stem)
            except ValueError:
                continue
            if entry_day >= cur_day:
                continue
            if (cur_day - entry_day).days > 7:
                break
            try:
                prev = load(entry)
                if not isinstance(prev, dict) or not prev.get('degraded'):
                    break
            except (OSError, ValueError, AttributeError, Failure):
                break
            streak += 1
            cur_day = entry_day
    record['consecutive_degraded_editions'] = streak + 1 if record['degraded'] else 0
    record['operator_attention'] = record['consecutive_degraded_editions'] >= 3
    try:
        save(folder / (data['publication_date'] + '.json'), record)
        record['record_file'] = str(folder / (data['publication_date'] + '.json'))
    except OSError:
        record['record_file'] = None
    return record


def select_news(args):
    project = Path(args.workspace).resolve()
    sources = load(project / 'research.json')
    catalog = {article['id']: article for article in sources['articles']}
    if not args.market_ids and not args.company_ids:
        chosen = research.write_summary_tasks(project, sources)
    else:
        selected = {'market_news': list(filter(None, (args.market_ids or '').split(','))), 'company_news': list(filter(None, (args.company_ids or '').split(',')))}
        require(len(selected['market_news']) <= 5 and len(selected['company_news']) <= 8, 'NEWS_SELECTION_COUNT_INVALID')
        ids = selected['market_news'] + selected['company_news']
        require(len(ids) == len(set(ids)) and all(key in catalog for key in ids), 'NEWS_SELECTION_ID_INVALID')
        chosen = {'publication_date': sources['publication_date'], 'news_as_of': sources['news_as_of'],
                  **{section: [dict(catalog[key], body=catalog[key]['body'][:4500]) for key in values] for section, values in selected.items()}}
        save(project / 'summary-tasks.json', chosen)
    return {'status': 'SUMMARY_BATCH_READY', 'file': str(project / 'summary-tasks.json'),
            'market_count': len(chosen['market_news']), 'company_count': len(chosen['company_news']),
            'research_file': str(project / 'summary-tasks.json'), 'news_file': str(project / 'news.json'),
            'publication_date': chosen['publication_date'], 'news_as_of': chosen['news_as_of'],
            'next_command': command('build', project)}


def import_news(args):
    project = Path(args.workspace).resolve()
    state, catalog = load(project / 'PROJECT.json'), load(project / 'research.json')
    additions = load(args.sources)
    require(isinstance(additions, list) and 0 < len(additions) <= 10, 'NEWS_ADDITIONS_COUNT_INVALID')
    cutoff = dt.datetime.fromisoformat(state['news_as_of'])
    existing = {item['url'] for item in catalog['articles']}
    added = 0
    for item in additions:
        require(isinstance(item.get('url'), str) and re.match(r'^https://[^/@\s]+/', item['url']), 'NEWS_SOURCE_URL_INVALID')
        require(isinstance(item.get('source'), str) and 1 <= len(item['source']) <= 100, 'NEWS_SOURCE_NAME_REQUIRED')
        if item['url'] in existing:
            continue
        published = research.timestamp(item.get('published_at'))
        require(published is not None and cutoff - dt.timedelta(days=7) <= published <= cutoff, 'NEWS_TIME_INVALID')
        path = (project / item.get('evidence', '')).resolve()
        require(project in path.parents and path.suffix.lower() in ('.html', '.txt', '.md') and path.is_file() and path.stat().st_size <= 2 * 1024 * 1024, 'EVIDENCE_PATH_INVALID')
        raw = path.read_bytes()
        page = research.Page()
        body = raw.decode('utf-8', 'replace')
        page.feed(body)
        if path.suffix.lower() == '.html':
            paragraphs = page.paragraphs
        else:
            paragraphs = [paragraph.strip() for paragraph in re.split(r'\n\s*\n', body) if len(paragraph.strip()) >= 45]
        require(bool(paragraphs), 'NEWS_ORIGINAL_BODY_UNAVAILABLE')
        title = item.get('original_title') or ' '.join(page.title_parts)
        require(isinstance(title, str) and len(title) >= 8, 'NEWS_ORIGINAL_TITLE_REQUIRED')
        if page.published:
            parsed = research.timestamp(page.published)
            require(parsed is not None and parsed.astimezone(BEIJING).date() == published.astimezone(BEIJING).date() and parsed <= cutoff, 'NEWS_PAGE_DATE_CONFLICT')
        catalog['articles'].append({'id': 'extra-' + digest(item['url'].encode())[:12], 'url': item['url'], 'source': item['source'],
                                    'original_title': title, 'published_at': published.isoformat(), 'published': published.astimezone(BEIJING).date().isoformat(),
                                    'retrieved_at': now().isoformat(), 'evidence': [str(path.relative_to(project)).replace('\\', '/')], 'evidence_sha256': digest(raw),
                                    'body': '\n'.join(paragraphs[:14])[:10000], 'suggested_section': item.get('section') if item.get('section') in ('market_news', 'company_news') else 'company_news',
                                    'editor_verified_source_date_required': not bool(page.published)})
        existing.add(item['url'])
        added += 1
    save(project / 'research.json', catalog)
    state['input_hashes']['research'] = digest((project / 'research.json').read_bytes())
    save(project / 'PROJECT.json', state)
    news_history.remember(project, catalog)
    chosen = research.write_summary_tasks(project, catalog)
    return {'added': added, 'article_count': len(catalog['articles']), 'file': str(project / 'summary-tasks.json'),
            'research_file': str(project / 'summary-tasks.json'), 'news_file': str(project / 'news.json'),
            'publication_date': chosen['publication_date'], 'news_as_of': chosen['news_as_of'],
            **news_stage_receipt(project, chosen, 'VERIFIED_SOURCE_EVIDENCE_IMPORTED')}


def evidence_valid(project, quote):
    files = quote.get('evidence', [])
    files = [files] if isinstance(files, str) else files
    require(isinstance(files, list) and bool(files), 'EVIDENCE_REQUIRED')
    for file in files:
        path = (project / file).resolve()
        require(project in path.parents and path.is_file(), 'EVIDENCE_PATH_INVALID')
        if quote.get('evidence_sha256'):
            require(digest(path.read_bytes()) == quote['evidence_sha256'], 'EVIDENCE_CHANGED')
    require(isinstance(quote.get('retrieved_at'), str), 'RETRIEVAL_TIME_REQUIRED')
    try:
        require(dt.datetime.fromisoformat(quote['retrieved_at']).tzinfo is not None, 'RETRIEVAL_TIME_INVALID')
    except ValueError:
        raise Failure('RETRIEVAL_TIME_INVALID') from None


def snapshot(project):
    state = load(project / 'PROJECT.json')
    require(state.get('version') in PROJECT_VERSIONS, 'PROJECT_VERSION_MISMATCH')
    for name, file in (('market', 'market.json'), ('financial', 'financial.json'), ('research', 'research.json')):
        require(digest((project / file).read_bytes()) == state['input_hashes'][name], 'PREPARED_SOURCE_CHANGED', input=name)
    energy, finance, sources, news = (load(project / file) for file in ('market.json', 'financial.json', 'research.json', 'news.json'))
    publication, target = state['publication_date'], state['data_date']
    requested_target = state.get('requested_data_date', target)
    require(energy['data_date'] == finance['data_date'] == target, 'SNAPSHOT_DATE_MISMATCH')
    observations = energy.get('observations')
    if observations is not None:
        require(isinstance(observations, list) and energy.get('start') == market.previous_months(dt.date.fromisoformat(requested_target)).isoformat()
                and energy.get('end') == requested_target, 'MARKET_OBSERVATION_WINDOW_INVALID')
        seen = set()
        for row in observations:
            require(isinstance(row, dict) and row.get('code') in set(market.SPECS) | set(market.FREIGHT)
                    and isinstance(row.get('date'), str) and energy['start'] <= row['date'] <= requested_target
                    and isinstance(row.get('unit'), str) and row['unit'] and isinstance(row.get('item'), str), 'MARKET_OBSERVATION_INVALID')
            try:
                require(dt.date.fromisoformat(row['date']).isoformat() == row['date'], 'MARKET_OBSERVATION_INVALID')
            except ValueError:
                raise Failure('MARKET_OBSERVATION_INVALID') from None
            require((row['code'], row['date']) not in seen, 'MARKET_OBSERVATION_DUPLICATE')
            seen.add((row['code'], row['date']))
            require(market.valid_quote(row) or row.get('status') in ('missing', 'non_trading') and row.get('value') is None,
                    'MARKET_OBSERVATION_INVALID')
        projected = market.build(energy['start'], requested_target, observations, energy['acquisition_failures'], legacy_calendar=state['version'] not in since('2.1.11'), row_issues=energy.get('provider_row_issues'))
        legacy = market.build(energy['start'], requested_target, observations, energy['acquisition_failures'], reference_freight=False, reference_market=False, same_unit_history=False)
        require(len(energy['freight']) == len(market.FREIGHT), 'MARKET_IDENTITY_MISMATCH')
        old = market.build(energy['start'], requested_target, observations, energy['acquisition_failures'], same_unit_history=False, legacy_calendar=True) if state['version'] not in CURRENT_PROJECTION else projected
        for supplied, expected, prior, old_quote in zip(energy['freight'], projected['freight'], legacy['freight'], old['freight']):
            keys = set(expected) | set(prior)
            matches = all(supplied.get(k) == expected.get(k) for k in keys)
            legacy_matches = state['version'] not in CURRENT_PROJECTION and all(supplied.get(k) == prior.get(k) for k in keys)
            require(matches or legacy_matches or (state['version'] not in CURRENT_PROJECTION and supplied == old_quote), 'FREIGHT_SOURCE_PROJECTION_MISMATCH')
        if state['version'] in CURRENT_PROJECTION:
            prior_no_fail = (market.build(energy['start'], requested_target, observations, energy['acquisition_failures'],
                                          legacy_calendar=False, row_issues=energy.get('provider_row_issues'), carry_on_failure=False)
                             if state['version'] not in since('2.2.7') else projected)
            for kind in ('oil', 'gas'):
                require(len(energy[kind]) == len(projected[kind]), 'MARKET_IDENTITY_MISMATCH')
                for supplied, expected, prior_item in zip(energy[kind], projected[kind], prior_no_fail[kind]):
                    matches_new = all(supplied.get(k) == expected.get(k) for k in set(expected))
                    matches_prior = state['version'] not in since('2.2.7') and all(supplied.get(k) == prior_item.get(k) for k in set(prior_item))
                    require(matches_new or matches_prior, 'MARKET_SOURCE_PROJECTION_MISMATCH')
        # Upgrade a prepared project from its hashed observations in memory only.
        # Its original market evidence and PROJECT input hashes remain unchanged.
        energy = dict(energy, oil=projected['oil'], gas=projected['gas'], freight=projected['freight'],
                      market_complete=projected['market_complete'],
                      market_reference_count=projected.get('market_reference_count', 0),
                      freight_reference_count=projected['freight_reference_count'])
    for kind, codes in (('oil', list(market.SPECS)[:3]), ('gas', list(market.SPECS)[3:]), ('freight', market.FREIGHT)):
        require([q['code'] for q in energy[kind]] == codes, 'MARKET_IDENTITY_MISMATCH')
        for quote in energy[kind]:
            reference = quote.get('status') == 'latest_available'
            require((reference and observations is not None and quote['date'] < target and quote.get('target_date') == target
                     or not reference and quote['date'] == target)
                    and (numeric(quote['value']) or quote['value'] is None and quote['status'] in ('non_trading', 'missing')), 'MARKET_QUOTE_INVALID')
            if quote['change'] is not None:
                require(numeric(quote.get('previous_value')) and quote.get('previous_date', '9999') < quote['date'] and
                        math.isclose(quote['change'], (quote['value'] / quote['previous_value'] - 1) * 100, abs_tol=1e-9), 'MARKET_CHANGE_INVALID')
    contract_rows = {(row['code'], row['date']): row.get('item') for row in (observations or [])}
    for quote in energy['oil'] + energy['gas']:
        prior = contract_rows.get((quote['code'], quote.get('previous_date')))
        if prior and quote.get('contract') and prior != quote['contract']:
            quote['contract_change_note'] = f"合约变化：{prior} → {quote['contract']}，涨跌按连续报价计算"
    if state['version'] not in CURRENT_PROJECTION:
        for quote in finance['stocks'] + finance['fx']:
            if quote.get('target_missing_reason', '').startswith('目标日休市或日线未更新'):
                quote.update(target_status='missing', target_missing_reason='未取得目标日有效收盘')
    for kind, specs in (('stocks', research.STOCKS), ('fx', research.FX)):
        require(len(finance[kind]) == len(specs), 'FINANCIAL_SET_INVALID')
        for quote, (_, code, symbol, unit) in zip(finance[kind], specs):
            fin_ref = quote.get('status') == 'latest_available'
            old_index = (code == '000001.SH' and state['version'] not in since('2.2.5')
                         and quote['code'] in ('000002.SH', 'sh000002'))
            require((quote['code'] in (code, symbol) or old_index) and quote['unit'] == unit
                    and (fin_ref and quote['date'] < target and quote.get('target_date') == target
                         or not fin_ref and quote['date'] == target), 'FINANCIAL_IDENTITY_INVALID')
            evidence_valid(project, quote)
            if state['version'] in CURRENT_PROJECTION and fin_ref:
                age = (dt.date.fromisoformat(target) - dt.date.fromisoformat(quote['date'])).days
                require(market.previous_months(dt.date.fromisoformat(target)).isoformat() <= quote['date']
                        and quote.get('quote_age_days') == age, 'FINANCIAL_REFERENCE_WINDOW_INVALID')
                if quote.get('reference_source') == 'previous_verified_response':
                    proof = quote['current_response']
                    evidence_valid(project, {'evidence':[proof['file']], 'evidence_sha256':proof['sha256'],
                                             'retrieved_at':proof['retrieved_at']})
            if quote['value'] is None:
                require(quote['status'] in ('missing', 'non_trading') and quote['change'] is None and quote.get('missing_reason'), 'FINANCIAL_MISSING_UNEXPLAINED')
            else:
                require(numeric(quote['value']), 'FINANCIAL_NUMBER_INVALID')
                if quote['change'] is None:
                    require(quote.get('change_method') == 'missing_previous', 'FINANCIAL_CHANGE_UNEXPLAINED')
                else:
                    require(numeric(quote.get('previous_value')) and quote.get('previous_date', '9999') < quote['date'] and
                            math.isclose(quote['change'], (quote['value'] / quote['previous_value'] - 1) * 100, abs_tol=1e-9), 'FINANCIAL_CHANGE_INVALID')
    require(news.get('publication_date') == publication and news.get('news_as_of') == state['news_as_of'], 'NEWS_EDITION_MISMATCH')
    require(0 <= len(news.get('market_news', [])) <= 5 and 0 <= len(news.get('company_news', [])) <= 8, 'NEWS_COUNT_INSUFFICIENT',
            market_count=len(news.get('market_news', [])), company_count=len(news.get('company_news', [])))
    articles = {item['id']: item for item in sources['articles']}
    used = set()
    warnings = list(sources.get('history_warnings', []))
    urls = news_history.used_urls(project, publication, warnings)
    publication_unknown = any(w['kind'] == 'published' for w in warnings)
    accepted = {'market_news': [], 'company_news': []}
    rejected = []
    for section in accepted:
        for item in ([] if publication_unknown else news[section]):
            article = articles.get(item.get('article_id'))
            require(article is not None and article['id'] not in used, 'NEWS_SOURCE_OR_DUPLICATE_INVALID')
            require(article['url'] not in urls, 'NEWS_SOURCE_OR_DUPLICATE_INVALID')
            urls.add(article['url'])
            used.add(article['id'])
            require(isinstance(item.get('title'), str) and 4 <= len(item['title']) <= 100 and isinstance(item.get('text'), str) and 30 <= len(item['text']) <= 1500, 'NEWS_SUMMARY_INVALID')
            # A summary number that the collected original does not contain removes
            # that story only; the rest of the edition is published as usual.
            unsupported = research.unsupported_numbers(item['title'] + '\n' + item['text'],
                                                       article['original_title'] + '\n' + article['body'],
                                                       int(publication[:4]), published_date=article.get('published'))
            if unsupported:
                rejected.append({'article_id': article['id'], 'section': section, 'unsupported_numbers': unsupported[:8]})
                continue
            # Source URL/date/evidence are copied from the collected original,
            # never accepted from model-authored fields.
            evidence_valid(project, article)
            require(digest((project / article['evidence'][0]).read_bytes()) == article['evidence_sha256'], 'NEWS_EVIDENCE_CHANGED')
            published = research.timestamp(article['published_at'])
            cutoff = dt.datetime.fromisoformat(state['news_as_of'])
            require(published is not None and cutoff - dt.timedelta(days=7) <= published <= cutoff, 'NEWS_TIME_INVALID')
            accepted[section].append({key: article[key] for key in ('url', 'source', 'published', 'published_at', 'retrieved_at', 'evidence', 'original_title')} | {'title': item['title'], 'text': item['text']})
    for kind, limit in REVIEW_LIMITS.items():
        for quote in (energy if kind in ('oil', 'gas', 'freight') else finance)[kind]:
            if quote.get('change') is not None and abs(quote['change']) > limit:
                quote['review_flag'] = 'ABNORMAL_MOVE_REVIEW'
    financial_missing = sum(q.get('status') == 'missing' for kind in ('stocks', 'fx') for q in finance[kind])
    holiday_count = sum(q.get('status') == 'non_trading' for kind in ('oil', 'gas', 'freight') for q in energy[kind])
    market_reference_count = sum(q.get('status') == 'latest_available' for kind in ('oil', 'gas') for q in energy[kind])
    finance_reference_count = sum(q.get('status') == 'latest_available' for kind in ('stocks', 'fx') for q in finance[kind])
    rolled_holiday = requested_target != target
    quality = ('数据不完整' if not energy['market_complete']
               else '金融缺值标注版' if financial_missing
               else '历史报价沿用版' if (market_reference_count or finance_reference_count or energy.get('freight_reference_count') or rolled_holiday)
               else '休市标注版' if holiday_count
               else '完整报告')
    monitored = energy['oil'] + energy['gas'] + energy['freight']
    counts = dict(today=sum(q['status']=='available' and q['date']==requested_target for q in monitored),
                  reference=sum(q['value'] is not None and q['date']<requested_target for q in monitored),
                  missing=sum(q['value'] is None for q in monitored))
    return dict(news_number_rejections=rejected, news_history_warnings=warnings, provider_row_issues=energy.get('provider_row_issues', {}), energy_quote_counts=counts, publication_date=publication, data_date=target, requested_data_date=requested_target,
                holiday_roll_reason=energy.get('holiday_roll_reason', ''),
                oil=energy['oil'], gas=energy['gas'], freight=energy['freight'],
                stocks=finance['stocks'], fx=finance['fx'], history=energy['history'], **accepted, news_as_of=state['news_as_of'],
                gas_source='金凯讯', api_energy=True, formal_report_ready=energy['market_complete'],
                quality=quality, financial_missing_count=financial_missing, supplier_holiday_count=holiday_count,
                market_reference_count=market_reference_count, finance_reference_count=finance_reference_count,
                acquisition_failures=energy['acquisition_failures'],
                freight_reference_count=sum(q.get('status') == 'latest_available' for q in energy['freight']),
                freight_reference_search_complete=energy.get('freight_reference_search_complete', False),
                freight_cache_recheck_failures=energy.get('freight_cache_recheck_failures', {}),
                sources=[{'file': name, 'sha256': digest((project / name).read_bytes())} for name in ('market.json', 'financial.json', 'research.json', 'news.json')])


def png(path, data=None):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise Failure('PLAYWRIGHT_REQUIRED') from None
    with runtime_browser() as managed, sync_playwright() as tool:
        found = browser_candidates()
        # An explicit operator choice or accessible headless shell avoids a
        # known-inaccessible default cache. Keep the default as a fallback for
        # hermetic Playwright installations not exposed through these paths.
        preferred = [p for p in found if p == os.environ.get('REPORT_BROWSER_EXECUTABLE') or 'headless_shell' in p or 'chrome-headless-shell' in p]
        candidates = ([managed] if managed else []) + preferred + [None] + [p for p in found if p not in preferred]
        errors, stages = [], []
        # A busy host can time out every launch once; the same candidates get one
        # second round before the edition is reported as blocked by its environment.
        for executable in candidates[:8] * 2:
            browser = None
            stage = 'launch'
            try:
                browser = tool.chromium.launch(headless=True, args=['--disable-gpu'], timeout=12000, **({'executable_path': executable} if executable else {}))
                stage = 'new_page'
                page = browser.new_page(viewport={'width': 390, 'height': 844}, device_scale_factor=2)
                # Rendering is self-contained and must not load source pages.
                page.route('http://**/*', lambda route: route.abort())
                page.route('https://**/*', lambda route: route.abort())
                stage = 'load_local_report'
                page.goto(path.resolve().as_uri(), wait_until='load', timeout=15000)
                page.evaluate('document.fonts.ready')
                report = data if data is not None else load(path.with_suffix('.json'))
                hidden = configure_screenshot_mode(page, report)
                checks = inspect_report_dom(page, report)
                for width in (320, 390, 430):
                    page.set_viewport_size({'width': width, 'height': 844})
                    layout_ok = page.evaluate("""() => {
                        if (document.documentElement.scrollWidth > innerWidth) return false;
                        for (const node of document.querySelectorAll('.quote strong,.quote .change,.freight-table td b,.freight-table td small,svg text')) {
                            const outer = node.closest('.quote,td,svg').getBoundingClientRect();
                            const range = document.createRange();
                            range.selectNodeContents(node);
                            for (const box of range.getClientRects())
                                if (box.left < outer.left-1 || box.right > outer.right+1) return false;
                        }
                        return true;
                    }""")
                    require(layout_ok, 'REPORT_HORIZONTAL_OVERFLOW', width=width)
                page.set_viewport_size({'width': 390, 'height': 844})
                # Image only: no link arrow, and long stories end on a sentence boundary.
                # The DOM checks above ran on the full text; the HTML file keeps it all.
                page.add_style_tag(content=SCREENSHOT_NEWS_STYLE)
                checks['image_news_sentences_hidden'] = page.evaluate(SCREENSHOT_NEWS_TRIM)
                # No text in the image may be cut by a box: no clipped line, no ellipsis.
                clipped = page.evaluate(TEXT_CLIPPED_COUNT)
                require(clipped == 0, 'REPORT_TEXT_CLIPPED', elements=clipped)
                checks['text_clipped_elements'] = clipped
                page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
                stage = 'screenshot'
                capture_page(page, path.with_suffix('.png'))
                checks['viewport_widths_without_overflow'] = [320, 390, 430]
                checks['png_structure_verified'] = True
                checks['global_warning_hidden_in_html_and_png'] = hidden
                return {**verify_png_structure(path.with_suffix('.png')), 'browser_fallback_count': len(errors),
                        'programmatic_checks': checks}
            except Exception as exc:
                if isinstance(exc, Failure) and exc.code.startswith(('REPORT_', 'PNG_')):
                    raise  # A rejected report must not trigger more browser trials.
                errors.append(exc.code if isinstance(exc, Failure) else type(exc).__name__)
                stages.append(stage)
            finally:
                if browser:
                    try:
                        browser.close()
                    except Exception:
                        pass  # A crashed process must not mask the next candidate.
        raise Failure('NO_USABLE_BROWSER', attempts=len(errors), categories=sorted(set(errors)), failed_stages=stages,
                      prepared_sources_preserved=True, recovery='PROVISION_ACCESSIBLE_BROWSER_THEN_RETRY_SAME_BUILD')


def historical_reply_text(data, legacy=False):
    header_date = '发布日期：' + data['publication_date'] + '；行情日期：' + data['data_date']
    if not legacy and data.get('holiday_roll_reason'):
        header_date += '（' + data['holiday_roll_reason'] + '）'
    sections = ['油气与金融市场日报', header_date, '报告状态：' + data['quality']]
    for title, kind in (('原油市场', 'oil'), ('天然气市场', 'gas'), ('航运运费', 'freight'), ('石油公司与股市', 'stocks'), ('汇率与美元', 'fx')):
        sections += ['', title]
        for quote in data[kind]:
            value = '—' if quote['value'] is None else price_text(quote['value'], quote.get('decimals', 2))
            change = '休市' if quote.get('status') == 'non_trading' else quote.get('missing_reason', '前值待补') if quote['change'] is None else change_text(quote['change'], quote['value'])
            if legacy and quote['value'] is not None:
                value = format(quote['value'], ',.' + str(quote.get('decimals', 2)) + 'f')
            if legacy and quote['change'] is not None and quote.get('status') != 'non_trading':
                change = '%+.2f%%' % quote['change']
            if quote.get('review_flag') and not legacy:
                change += '；波动异常待核实'
            if not legacy and kind != 'freight' and quote.get('status') == 'latest_available':
                tag = '休市沿用 ' if quote.get('target_status') == 'non_trading' else '沿用 '
                change = '%s；%s%s 价' % (change, tag, quote['date'])
            sections.append('%s：%s %s（%s）' % (quote['name'], value, quote['unit'], change))
            if quote.get('contract_change_note') and not legacy:
                sections.append('  ' + quote['contract_change_note'])
            if kind == 'freight' and quote.get('status') == 'latest_available':
                sections.append('  ' + market.freight_reference_note(quote) + '；涨跌按该报价日与此前同口径有效报价比较。')
        if kind == 'freight' and any(q.get('status') == 'latest_available' for q in data[kind]):
            sections.append('运费参考说明：以上逐项标注实际报价日期，未用历史报价冒充目标日报价；查找范围为目标日前三个月。'
                            + ('' if data.get('freight_reference_search_complete') else '部分日期未完成重新核查，以上为当前已取得的最近报价。'))
    if not legacy and any(w['kind'] == 'published' for w in data.get('news_history_warnings', [])):
        sections.append('已刊新闻记录暂不可核验，本期仅刊行情。')
    for title, key in (('油气市场重要新闻', 'market_news'), ('石油公司动态', 'company_news')):
        if not legacy and not data.get(key):
            continue
        sections += ['', title]
        for index, item in enumerate(data[key], 1):
            label = re.sub(r'([\\\[\]*_`])', r'\\\1', item['title'])
            target = item['url'].replace('(', '%28').replace(')', '%29')
            sections.append('%d. [%s](%s)\n%s\n来源：%s %s' % (index, label, target, item['text'], item['source'], item['published']))
    return '\n'.join(sections) + '\n'


def reply_text(data, legacy=False):
    header_date = '发布日期：' + data['publication_date'] + '；行情日期：' + data['data_date']
    if data.get('holiday_roll_reason'):
        header_date += '（' + data['holiday_roll_reason'] + '）'
    sections = ['油气与金融市场日报', header_date, '报告状态：' + data['quality']]
    for title, kind in (('原油市场', 'oil'), ('天然气市场', 'gas'), ('航运运费', 'freight'), ('石油公司与股市', 'stocks'), ('汇率与美元', 'fx')):
        sections += ['', title]
        for quote in data[kind]:
            value = '—' if quote['value'] is None else price_text(quote['value'], quote.get('decimals', 2))
            change = '休市' if quote.get('status') == 'non_trading' else quote.get('missing_reason', '前值待补') if quote['change'] is None else change_text(quote['change'], quote['value'])
            if legacy and quote['value'] is not None:
                value = format(quote['value'], ',.' + str(quote.get('decimals', 2)) + 'f')
            if legacy and quote['change'] is not None and quote.get('status') != 'non_trading':
                change = '%+.2f%%' % quote['change']
            if quote.get('review_flag') and not legacy:
                change += '；波动异常待核实'
            if kind != 'freight' and quote.get('status') == 'latest_available':
                ts = quote.get('target_status')
                tag = '休市沿用 ' if ts == 'non_trading' else '接口异常沿用 ' if ts == 'provider_failed' else '沿用 '
                change = '%s；%s%s 价' % (change, tag, quote['date'])
            sections.append('%s：%s %s（%s）' % (quote['name'], value, quote['unit'], change))
            if quote.get('contract_change_note') and not legacy:
                sections.append('  ' + quote['contract_change_note'])
            if kind == 'freight' and quote.get('status') == 'latest_available':
                sections.append('  ' + market.freight_reference_note(quote) + '；涨跌按该报价日与此前同口径有效报价比较。')
        if kind == 'freight' and any(q.get('status') == 'latest_available' for q in data[kind]):
            sections.append('运费说明：航运运费按数据源发布节奏沿用最近有效报价，已逐项标注实际报价日期；查找范围为目标日前三个月。'
                            + ('' if data.get('freight_reference_search_complete') else '部分历史日期未完成重新核查。'))
    failed_carried = [q for k in ('oil', 'gas', 'stocks', 'fx') for q in data.get(k, [])
                      if q.get('status') == 'latest_available' and (q.get('target_status') == 'provider_failed'
                          or (q.get('target_status') != 'non_trading' and '请求失败' in (q.get('target_missing_reason') or '')))]
    if failed_carried and not legacy:
        ref_dates = sorted({q['date'] for q in failed_carried})
        names_desc = '、'.join(q['name'] for q in failed_carried) if len(ref_dates) == 1 else '、'.join('%s（%s）' % (q['name'], q['date']) for q in failed_carried)
        sep = ' ' if names_desc and names_desc[-1].isascii() else ''
        date_clause = '暂沿用最近有效交易日 %s 报价' % ref_dates[0] if len(ref_dates) == 1 else '暂沿用对应最近有效交易日报价'
        sections += ['', '接口异常说明：%s%s因 %s 行情接口异常未取得新价，%s（涨跌较此前有效交易日计算）。' % (names_desc, sep, data['data_date'], date_clause)]
    if any(w['kind'] == 'published' for w in data.get('news_history_warnings', [])):
        sections.append('已刊新闻记录暂不可核验，本期仅刊行情。')
    for title, key in (('油气市场重要新闻', 'market_news'), ('石油公司动态', 'company_news')):
        if not data.get(key):
            continue
        sections += ['', title]
        for index, item in enumerate(data[key], 1):
            label = re.sub(r'([\\\[\]*_`])', r'\\\1', item['title'])
            target = item['url'].replace('(', '%28').replace(')', '%29')
            sections.append('%d. [%s](%s)\n%s\n来源：%s %s' % (index, label, target, item['text'], item['source'], item['published']))
    return '\n'.join(sections) + '\n'


def publication_handoff(receipt, project):
    result = dict(receipt)
    for old in ('next_command', 'publication_projection_file', 'after_publication_command'):
        result.pop(old, None)
    linked = bool(result.get('conversation_link_available'))
    if result.get('outputs_generation'):
        result['record_publication_command'] = command('record-publication', project, ['--generation', result['outputs_generation']])
    result.update(next_action='publish_files_then_reply_once' if linked else 'publish_files_without_external_send',
                  final_text_file=result['reply_text_file'], reply_text_ready=linked,
                  ready_after_successful_publication=linked, external_delivery_ready=False,
                  delivery_requires_successful_publication=True, final_text_command_required=False,
                  model_publication_receipt_transcription_required=False,
                  delivery_instruction='Publish the four accepted files once; after real publication success, read final_text_file and use its complete content for one reply and any explicitly authorized send.' if linked
                  else 'The four files can be published for local use. Current host conversation context is unavailable; do not send an unlinked robot report or attempt to infer a URL.')
    if linked:
        sender = [sys.executable, str(Path(__file__).with_name('send_webhook.py')), '--workspace', str(project)]
        result.update(explicit_webhook_only_when_user_requested=True,
                      explicit_webhook_request_file=str(project / 'delivery/webhook-request.json'),
                      explicit_webhook_send_command=subprocess.list2cmdline(sender) if os.name == 'nt' else shlex.join(sender),
                      explicit_webhook_protocol=str(Path(__file__).resolve().parent.parent / 'references/webhook.md'))
    return result


def prepare_publication_permissions(files):
    """Let the command user verify Gateway-owned copies of the final artifacts.

    Gateway's present_files uses copy2, preserving the source permission bits
    while becoming the copy's owner. Private state/cache JSON keeps save()'s
    0600; only the four already accepted public report artifacts get 0644.
    Browser reads still require the platform's thread-file authorization.
    """
    require(len(files) == 4 and {path.suffix for path in files} == {'.png', '.html', '.json', '.txt'},
            'PUBLICATION_FILE_SET_INVALID')
    for path in files:
        require(not path.is_symlink() and path.is_file(), 'PUBLICATION_FILE_PATH_INVALID')
        try:
            path.chmod(0o644)
        except OSError as exc:
            raise Failure('PUBLICATION_FILE_PERMISSION_FAILED', error_class=type(exc).__name__,
                          file_extension=path.suffix, recovery_scope='operator', retry_allowed=False) from None


@contextmanager
def project_lock(project):
    import errno
    with (project / '.daily.lock').open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            if handle.seek(0, 2) == 0:
                handle.write(b'0')
                handle.flush()
            end = time.monotonic() + 300
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN) or time.monotonic() >= end:
                        raise Failure('PROJECT_LOCK_UNAVAILABLE') from None
                    time.sleep(.1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def record_publication(args):
    project = Path(args.workspace).resolve()
    with project_lock(project):
        receipt = load(project / 'RESULT.json')
        validate_result(receipt, project)
        require_same_conversation(receipt, host_conversation_context(), exact_url=True)
        require(receipt['status'] == 'REPORT_ACCEPTED' and args.generation == receipt['outputs_generation'], 'PUBLICATION_GENERATION_MISMATCH')
        report = load(next(Path(f['path']) for f in receipt['files'] if f['path'].endswith('.json')))
        news_history.record_published(project, receipt, report)
        return {'status':'PUBLICATION_RECORDED', 'outputs_generation':args.generation}


def build(args):
    project = Path(args.workspace).expanduser().resolve()
    require(project.is_dir(), 'WORKSPACE_REQUIRED')
    with project_lock(project):
        return build_locked(args)


def build_locked(args):
    project = Path(args.workspace).expanduser().resolve()
    data = snapshot(project)
    context = host_conversation_context()
    context.update(html_report_url=html_report_url(context, data['publication_date']))
    context['html_report_link_available'] = bool(context['html_report_url'])
    result_file = project / 'RESULT.json'
    binding_file = project / 'build-binding.json'
    binding = {'project': str(project), 'publication_date': data['publication_date'],
               'conversation_url': context['conversation_url']}
    previous = None
    if result_file.is_file():
        try:
            previous = load(result_file)
        except (ValueError, UnicodeError):
            previous = None
        if not isinstance(previous, dict) or not isinstance(previous.get('files'), list):
            require(binding_file.is_file() and load(binding_file) == binding,
                    'RESULT_RECEIPT_DAMAGED', recovery_scope='operator', retry_allowed=False)
            raw = result_file.read_bytes()
            damaged = project / ('RESULT.damaged-' + digest(raw) + '.json')
            if not damaged.exists():
                damaged.write_bytes(raw)
            previous = None
    if previous is None and binding_file.is_file():
        require(load(binding_file) == binding, 'PROJECT_CONVERSATION_MISMATCH')
    if previous is not None:
        require_same_conversation(previous, context)
        try:
            validate_result(previous, project)
            existing_json = next(Path(item['path']) for item in previous['files'] if item['path'].endswith('.json'))
            if (previous.get('version') == VERSION and previous.get('conversation_url') == context['conversation_url']
                    and existing_json.is_file() and load(existing_json) == data):
                if previous['status'] == 'REPORT_ACCEPTED':
                    prepare_publication_permissions([Path(item['path']) for item in previous['files']])
                result = dict(previous, reused=True, artifacts_ready=True, publication_allowed=previous['status'] == 'REPORT_ACCEPTED')
                return publication_handoff(result, project) if previous['status'] == 'REPORT_ACCEPTED' else result
        except (Failure, KeyError, ValueError, OSError):
            pass
    out = project / 'outputs'
    require(not out.is_symlink() and out.resolve().parent == project, 'OUTPUT_DIRECTORY_INVALID')
    basename = '油气与金融市场日报_' + data['publication_date']
    generation = 'generation-' + uuid.uuid4().hex
    # No newly rendered partial files enter the public outputs tree. A failed
    # PNG leaves the previous accepted generation and receipt byte-for-byte intact.
    with tempfile.TemporaryDirectory(prefix='.energy-build-', dir=project) as temporary:
        staged = Path(temporary)
        html_path = staged / (basename + '.html')
        html_path.write_text(render(data), encoding='utf-8')
        save(staged / (basename + '.json'), data)
        (staged / (basename + '.txt')).write_text(report_text(data, reply_text(data), context, include_html_link=True, link_first=True), encoding='utf-8')
        started = time.monotonic()
        image = png(html_path, data)
        staged_files = [staged / (basename + extension) for extension in ('.png', '.html', '.json', '.txt')]
        require(all(path.is_file() for path in staged_files), 'GENERATED_FILE_SET_INVALID')
        checked_png = verify_png_structure(staged_files[0])
        require(image.get('structure_verified') is True and image.get('width') == checked_png['width']
                and image.get('height') == checked_png['height'], 'REPORT_PROGRAMMATIC_CHECKS_REQUIRED')
        validate_programmatic_checks(image.get('programmatic_checks'))
        require(snapshot(project) == data, 'RENDERED_INPUT_CHANGED')
        prepare_publication_permissions(staged_files)
        hashes = {path.name: {'bytes': path.stat().st_size, 'sha256': digest(path.read_bytes())} for path in staged_files}
        destination = out / generation
        out.mkdir(exist_ok=True)
        require(not destination.exists(), 'OUTPUT_GENERATION_EXISTS')
        os.rename(staged, destination)
    files = [destination / (basename + extension) for extension in ('.png', '.html', '.json', '.txt')]
    text_path = destination / (basename + '.txt')
    receipt = {'status': 'REPORT_ACCEPTED', 'version': VERSION, 'project': str(project),
               'outputs_generation': generation,
               'artifacts_ready': True, 'publication_allowed': True,
               'acceptance_basis': PROGRAMMATIC_BASIS, 'programmatic_checks_passed': True,
               'visual_reviewed': False, 'visual_review_required': False, 'accepted_at': now().isoformat(),
               'publication_date': data['publication_date'], 'data_date': data['data_date'], 'quality': data['quality'], 'news_history_warnings': data.get('news_history_warnings', []),
               'formal_report_ready': data['formal_report_ready'], 'files': [{'path': str(file), **hashes[file.name]} for file in files],
               'reply_text_file': str(text_path), 'png': image, 'render_seconds': round(time.monotonic() - started, 3),
               **context, 'reply_text_ready': bool(context['conversation_url']),
               'ready_after_successful_publication': bool(context['conversation_url']),
               'external_delivery_ready': False, 'delivery_requires_successful_publication': True,
               'final_text_file': str(text_path), 'final_text_command_required': False,
               'credential_values_exported': False}
    validate_result(receipt, project)
    receipt = publication_handoff(receipt, project)
    receipt['news_number_rejections'] = data['news_number_rejections']
    receipt['health'] = health_record(project, data)
    news_history.remember(project, load(project / 'research.json'))
    save(binding_file, binding)
    save(project / 'RESULT.json', receipt)
    return receipt


def validate_programmatic_checks(checks):
    require(isinstance(checks, dict) and checks.get('basis') == PROGRAMMATIC_BASIS
            and checks.get('dom_sections_verified') in (5, 6, 7)
            and checks.get('viewport_widths_without_overflow') == [320, 390, 430]
            and all(checks.get(key) is True for key in ('news_content_verified', 'quote_set_verified',
                'missing_data_label_verified', 'fonts_loaded', 'png_structure_verified'))
            and checks.get('model_visual_review_used') is False and checks.get('ocr_used') is False,
            'REPORT_PROGRAMMATIC_CHECKS_REQUIRED')


def validate_result(receipt, project):
    require(receipt.get('version') in PROJECT_VERSIONS and receipt.get('status') in ('REPORT_GENERATED_VISUAL_REVIEW_REQUIRED', 'REPORT_ACCEPTED')
            and Path(receipt.get('project', '')).resolve() == project, 'RESULT_IDENTITY_INVALID')
    publication = load(project / 'PROJECT.json')['publication_date']
    destination = project / 'outputs'
    generation = receipt.get('outputs_generation')
    if generation is not None:
        require(isinstance(generation, str) and re.fullmatch(r'generation-[0-9a-f]{32}', generation), 'RESULT_IDENTITY_INVALID')
        destination = destination / generation
    expected = {str((destination / ('油气与金融市场日报_' + publication + extension)).resolve()) for extension in ('.png', '.html', '.json', '.txt')}
    files = receipt.get('files')
    require(isinstance(files, list) and len(files) == 4 and {str(Path(file['path']).resolve()) for file in files} == expected, 'RESULT_FILE_SET_INVALID')
    for file in files:
        path = Path(file['path']).resolve()
        require(path.is_file() and path.stat().st_size == file['bytes'] and digest(path.read_bytes()) == file['sha256'], 'OUTPUT_CHANGED')
    image = next(Path(file['path']) for file in files if file['path'].endswith('.png'))
    raw = image.read_bytes()
    require(len(raw) > 1000 and raw.startswith(b'\x89PNG\r\n\x1a\n') and struct.unpack('>II', raw[16:24])[0] == 780, 'PNG_INVALID')
    if receipt.get('version') in since('2.1.2'):
        expected_json = next(Path(file['path']) for file in files if file['path'].endswith('.json'))
        expected_text = next(Path(file['path']) for file in files if file['path'].endswith('.txt'))
        require(Path(receipt.get('reply_text_file', '')).resolve() == expected_text.resolve()
                and Path(receipt.get('final_text_file', '')).resolve() == expected_text.resolve(),
                'RESULT_REPLY_TEXT_IDENTITY')
        if receipt.get('status') == 'REPORT_ACCEPTED':
            if receipt['version'] in since('2.1.3'):
                require(receipt.get('programmatic_checks_passed') is True and receipt.get('publication_allowed') is True
                        and receipt.get('acceptance_basis') == PROGRAMMATIC_BASIS,
                        'RESULT_ACCEPTANCE_INVALID')
                validate_programmatic_checks(receipt.get('png', {}).get('programmatic_checks'))
                checked_png = verify_png_structure(image)
                require(all(receipt['png'].get(key) == value for key, value in checked_png.items()), 'RESULT_PNG_CHECK_MISMATCH')
            else:
                require(receipt.get('visual_reviewed') is True and receipt.get('publication_allowed') is True,
                        'RESULT_ACCEPTANCE_INVALID')
        data = load(expected_json)
        if receipt['version'] in since('2.1.4'):
            require(receipt['png']['programmatic_checks'].get('global_warning_hidden_in_html_and_png')
                    is (not data['formal_report_ready']), 'RESULT_SCREENSHOT_MODE_MISMATCH')
        elif receipt['version'] == '2.1.3-portable':
            require(receipt['png']['programmatic_checks'].get('global_warning_hidden_in_png_only')
                    is (not data['formal_report_ready']), 'RESULT_SCREENSHOT_MODE_MISMATCH')
        context = {'conversation_url': receipt.get('conversation_url')}
        require(expected_text.read_text(encoding='utf-8') == report_text(data, (reply_text if receipt['version'] == VERSION else historical_reply_text)(data, legacy=receipt['version'] not in since('2.1.10')), context,
                include_html_link=receipt['version'] in since('2.1.5'), link_first=receipt['version'] in since('2.1.6')), 'RESULT_REPLY_TEXT_MISMATCH')
        require(receipt.get('conversation_link_available') is bool(receipt.get('conversation_url')),
                'RESULT_CONVERSATION_INVALID')


def accept(args):
    project = Path(args.workspace).resolve()
    receipt = load(project / 'RESULT.json')
    validate_result(receipt, project)
    context = host_conversation_context()
    require_same_conversation(receipt, context, exact_url=True)
    require(receipt.get('version') == VERSION, 'REPORT_REBUILD_FOR_CURRENT_DELIVERY_REQUIRED',
            legacy_report_version=receipt.get('version'), next_action='stop_and_report_legacy_rebuild_required',
            recovery_scope='operator', retry_allowed=False, failed_owner_action='accept',
            resume_command=command('build', project), resume_command_owner='build',
            owner_handoff_required=True, automatic_owner_handoff=False,
            prepared_sources_preserved=True, files_modified=False, visual_review_claim_created=False)
    require(args.visual_reviewed, 'ACTUAL_VISUAL_REVIEW_REQUIRED')
    require(receipt.get('conversation_url') == context['conversation_url'], 'REPORT_REBUILD_FOR_CURRENT_CONVERSATION_REQUIRED')
    # Optional explicit visual review never replaces the programmatic checks.
    data = snapshot(project)
    expected = next(Path(item['path']) for item in receipt['files'] if item['path'].endswith('.json'))
    require(load(expected) == data, 'RENDERED_INPUT_CHANGED')
    receipt.update(status='REPORT_ACCEPTED', visual_reviewed=True, accepted_at=now().isoformat(), artifacts_ready=True, publication_allowed=True)
    receipt = publication_handoff(receipt, project)
    save(project / 'RESULT.json', receipt)
    return receipt


def final_text(args):
    from delivery_text import finalize
    project = Path(args.workspace).resolve()
    return finalize(project, load(project / 'RESULT.json'), validate_result, args.publication_receipt)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--days', type=int, default=14)
    parser.add_argument('action', choices=('health', 'history', 'help', 'start', 'refresh', 'prune', 'doctor', 'prepare', 'select', 'import-news', 'build', 'accept', 'final-text', 'record-publication', '_acquire'))
    parser.add_argument('--task', choices=('market', 'finance', 'news'))
    parser.add_argument('--workspace')
    parser.add_argument('--date')
    parser.add_argument('--news-as-of')
    parser.add_argument('--credentials')
    parser.add_argument('--publication-receipt')
    parser.add_argument('--sources')
    parser.add_argument('--market-ids')
    parser.add_argument('--company-ids')
    parser.add_argument('--generation')
    parser.add_argument('--cache')
    parser.add_argument('--market-budget', type=int, default=120)
    parser.add_argument('--finance-budget', type=int, default=45)
    parser.add_argument('--news-budget', type=int, default=90)
    parser.add_argument('--visual-reviewed', action='store_true')
    args = parser.parse_args(argv)
    result, code = {}, 0
    try:
        require(sys.version_info >= (3, 10), 'PYTHON_310_REQUIRED')
        require(all(5 <= value <= 180 for value in (args.market_budget, args.finance_budget, args.news_budget)), 'ACQUISITION_BUDGET_INVALID')
        require(args.action in ('doctor', 'prepare', 'start', 'help') or bool(args.workspace), 'WORKSPACE_REQUIRED')
        require(1 <= args.days <= 120, 'DAYS_RANGE_INVALID')
        result = {'health': lambda: health(args), 'history': lambda: history(args), 'help': commands, 'start': lambda: start(args), 'refresh': lambda: refresh(args), 'prune': lambda: prune(args), 'doctor': lambda: doctor(args.credentials, args.workspace, args.date, args.news_as_of), 'prepare': lambda: begin(args), 'select': lambda: select_news(args),
                  'import-news': lambda: import_news(args), 'build': lambda: build(args), 'accept': lambda: accept(args), 'final-text': lambda: final_text(args), 'record-publication': lambda: record_publication(args), '_acquire': lambda: worker(args)}[args.action]()
    except Failure as exc:
        result, code = {'status': 'FAILED', 'error_code': exc.code, **exc.details}, 1
    except Exception as exc:
        # No raw exception/stringified request/configuration is exported.
        result, code = {'status': 'FAILED', 'error_code': 'UNEXPECTED_FAILURE', 'error_class': type(exc).__name__}, 1
    if code and args.action == 'build':
        result.update(artifacts_ready=False, publication_allowed=False, files=[], prepared_sources_preserved=True)
        if args.workspace:
            result['resume_command'] = command('build', Path(args.workspace).expanduser().resolve())
        if str(result.get('error_code', '')).startswith(('BROWSER_', 'PNG_', 'REPORT_')) or result.get('error_code') in ('NO_USABLE_BROWSER', 'PLAYWRIGHT_REQUIRED', 'UNEXPECTED_FAILURE'):
            result.update(recovery_scope='operator', retry_allowed=False, dependency_installation_can_repair=False)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
