"""作者：wangkai49-d。按日报任务保存候选来源和实际发布记录。"""
import datetime as dt
import os
from pathlib import Path

from common import Failure, digest, load, save


def directory(project):
    return Path(os.environ.get('ENERGY_DAILY_NEWS_HISTORY') or project.parent / '.energy-daily-news')


def entries(project, publication, kind, warnings):
    day = dt.date.fromisoformat(publication)
    for back in range(1, 8):
        folder = directory(project) / (day - dt.timedelta(days=back)).isoformat()
        for entry in sorted(folder.glob(kind + '-*.json')):
            try:
                record = load(entry)
                if kind == 'published':
                    valid = isinstance(record, dict) and isinstance(record.get('urls'), list) and all(isinstance(u,str) and u for u in record['urls'])
                else:
                    valid = isinstance(record, dict) and all(isinstance(record.get(k),str) and record[k] for k in ('project','catalog_sha256'))
                if not valid:
                    raise ValueError('invalid index')
                yield record
            except (ValueError, OSError, TypeError, Failure):
                warnings.append({'code': 'NEWS_INDEX_UNREADABLE', 'kind':kind, 'file':str(entry.relative_to(directory(project)))})


def remember(project, catalog):
    key = digest(str(project).encode())[:20]
    file = directory(project) / catalog['publication_date'] / ('candidates-' + key + '.json')
    save(file, {'project': str(project), 'catalog_sha256': digest((project / 'research.json').read_bytes())})


def record_published(project, receipt, report):
    key = digest(str(project).encode())[:20]
    urls = sorted({item['url'] for name in ('market_news', 'company_news') for item in report[name]})
    file = directory(project) / report['publication_date'] / ('published-' + key + '-' + receipt['outputs_generation'] + '.json')
    save(file, {'urls': urls})


def used_urls(project, publication, warnings):
    return {url for record in entries(project, publication, 'published', warnings) for url in record['urls']}


def recover(project, catalog, parse_time):
    cutoff = dt.datetime.fromisoformat(catalog['news_as_of'])
    warnings = catalog.setdefault('history_warnings', [])
    used = used_urls(project, catalog['publication_date'], warnings)
    if any(w['kind']=='published' for w in warnings):
        catalog['articles'] = []
        return catalog
    found = {}
    for item in catalog['articles']:
        url = item.get('url')
        stamp = parse_time(item.get('published_at'))
        if url and url not in used and stamp is not None and cutoff - dt.timedelta(days=7) <= stamp <= cutoff:
            found.setdefault(url, item)
    for entry in entries(project, catalog['publication_date'], 'candidates', warnings):
        source = Path(entry['project'])
        file = source / 'research.json'
        if not file.is_file() or digest(file.read_bytes()) != entry['catalog_sha256']:
            continue
        for item in load(file)['articles']:
            url = item['url']
            stamp = parse_time(item['published_at'])
            if url in used or url in found or stamp is None or not cutoff - dt.timedelta(days=7) <= stamp <= cutoff:
                continue
            evidence = (source / item['evidence'][0]).resolve()
            if source.resolve() not in evidence.parents or not evidence.is_file():
                continue
            raw = evidence.read_bytes()
            sha = digest(raw)
            if sha != item['evidence_sha256']:
                continue
            relative = 'sources/prior-' + sha + '.html'
            (project / 'sources').mkdir(exist_ok=True)
            (project / relative).write_bytes(raw)
            found[url] = dict(item, id='prior-' + digest(url.encode()), evidence=[relative])
    catalog['articles'] = sorted(found.values(), key=lambda item: parse_time(item['published_at']), reverse=True)
    return catalog
