"""Hybrid's scheduler for installed provider APIs. No scraper copies or downloads.

Loaded in the existing isolated invoker, whose resources namespace belongs to
the selected original add-on. Website parsing remains entirely in that add-on.
"""
import importlib.util
import json
import os
import re
import threading
import time
from pathlib import Path


def load_file(name, path):
    import sys
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def title_variants(meta):
    values = [meta.get('tvshowtitle'), meta.get('title'), meta.get('originaltitle')]
    aliases = meta.get('aliases') or []
    values += aliases if isinstance(aliases, list) else []
    result = []
    for value in values:
        value = value.get('title') if isinstance(value, dict) else value
        if not isinstance(value, str) or not value.strip():
            continue
        for title in (value.strip(), value.strip().casefold()):
            if title not in result:
                result.append(title)
    return result[:8]


def xship_files(path, enabled):
    """Use the installed loader's enabled policy; discover only local providers."""
    root = Path(path) / 'scrapers'
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.name.startswith('_') or folder.name == 'modules':
            continue
        for file in sorted(folder.rglob('*.py')):
            if file.stem.startswith('_') or not enabled(file.stem):
                continue
            yield file.stem, file


def scout_names(profile, remote):
    """Use the existing local manifest; never trigger a manifest/module download."""
    if not remote._remote_enabled():
        return []
    root = Path(profile) / 'remote_cache'
    try:
        manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return []
    names = []
    for entry in manifest.get('scrapers', []):
        name = entry.get('name', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name) or name in ('evil', 'vavootv', 'livetv'):
            continue
        if not (root / 'scrapers' / (name + '.py')).is_file():
            continue
        if remote._get_cached_setting('scraper.%s.disabled' % name) == 'true':
            continue
        if remote.get_scraper_type_override(name) == 'browse':
            continue
        names.append(name)
    return list(dict.fromkeys(names))


def prioritize(jobs, series=False):
    # These installed providers returned early in the measured Kodi logs.
    # All other enabled providers remain queued; this is scheduling, not filtering.
    early = ('serienstream','vavoo','streamcloud','kinoger','filmpalast') if series else ('vavoo','streamcloud','filmpalast','kinoger','filmpro')
    ranks={name:i for i,name in enumerate(early)}
    return sorted(jobs,key=lambda job:(ranks.get(job[0] if isinstance(job,tuple) else job,len(ranks)),job[0] if isinstance(job,tuple) else job))


def invoke_xship(name, file, meta):
    module = load_file('_hybrid_installed_xship_' + name, file)
    provider = module.source()
    args = (title_variants(meta), meta.get('year'), int(meta.get('season') or 0),
            int(meta.get('episode') or 0), meta.get('imdb_id') or meta.get('imdbnumber'))
    if name == 'kinokiste' and args[2] and args[3]:
        rows = provider.run(*args, originaltitle=meta.get('originaltitle') or '')
    else:
        rows = provider.run(*args)
    result = []
    for raw in rows or []:
        if not isinstance(raw, dict) or not isinstance(raw.get('url'), str):
            continue
        row = dict(raw)
        row['provider'] = name
        row['_native_provider'] = name
        result.append(row)
    return result


def invoke_scout(name, remote, meta):
    # This native loader retains its own access/type/domain policy. We checked
    # that the file exists first, so its missing-file download path is unused.
    module = remote._load_module(name)
    if not module or not callable(getattr(module, 'get_hosters', None)):
        return []
    result = []
    seen = set()
    blocked=set()
    try:
        data=json.loads(Path(remote._BLOCKED_FILE).read_text(encoding='utf-8'))
        if isinstance(data,list):blocked={str(value).strip().casefold() for value in data}
    except (AttributeError,OSError,ValueError,TypeError):pass
    german_only=remote._get_cached_setting('general.german_only') == 'true'
    variants = title_variants(meta)
    # One request per distinct title, not a second request for capitalization.
    unique = list({title.casefold(): title for title in reversed(variants)}.values())[:3]
    for title in unique:
        rows = module.get_hosters(title=title, year=str(meta.get('year') or ''),
                                  season=int(meta.get('season') or 0),
                                  episode=int(meta.get('episode') or 0),
                                  imdb=meta.get('imdb_id') or '', tmdb=str(meta.get('tmdb_id') or ''))
        for host in rows or []:
            if not isinstance(host, (tuple, list)) or len(host) < 2 or not isinstance(host[1], str):
                continue
            from urllib.parse import urlsplit
            lang=str(host[4] or '').casefold() if len(host)>4 else ''
            if str(host[0]).casefold() in blocked or urlsplit(host[1]).netloc.casefold() in blocked:continue
            if german_only and lang and not any(tag in lang for tag in ('de','ger','deutsch')):continue
            if host[1] in seen:
                continue
            seen.add(host[1])
            flag = host[2] if len(host) > 2 else False
            result.append(dict(provider=name, source=str(host[0]), url=host[1],
                               quality=str(host[3] or '') if len(host) > 3 else '',
                               language=str(host[4] or '') if len(host) > 4 else '',
                               direct=bool(flag), drm=flag if isinstance(flag, dict) else {},
                               _native_provider=name, info='', tmdb_id=str(meta.get('tmdb_id') or ''),
                               season=int(meta.get('season') or 0),episode=int(meta.get('episode') or 0),
                               title=meta.get('title') or ''))
    return result


def collect(jobs, execute, deadline, cancelled, publish, workers=4, fast_window=24,
            report=None, persist=None, on_idle=None, lifecycle=None):
    """UI waits are bounded; already-running results can still fill the data cache."""
    pool_module=load_file('_hybrid_provider_pool',Path(__file__).with_name('search_workers.py'))
    pool=pool_module.SearchExecutor(max_workers=workers)
    lock=threading.RLock()
    result=[];seen=set();pending={};finished=set()
    state={'outstanding':0,'submitted':False,'idle':False}
    started=time.monotonic()
    if lifecycle is not None:lifecycle['busy']=True
    def idle_if_finished():
        if state['submitted'] and state['outstanding']==0 and not state['idle']:
            state['idle']=True
            if lifecycle is not None:lifecycle['busy']=False
            if on_idle:on_idle()
    def completed(name,future):
        try:
            rows=future.result() or []
            if report:report(name,'OK' if rows else 'EMPTY',len(rows))
        except BaseException as exc:
            rows=[]
            if report and not future.cancelled():report(name,type(exc).__name__,0)
        with lock:
            for row in rows:
                key=(row.get('provider'),row.get('url'))
                if key not in seen and len(result)<500:
                    seen.add(key);result.append(row)
            if rows and persist:
                try:persist(list(result))
                except Exception:pass
            state['outstanding']-=1
            finished.add(future)
            idle_if_finished()
    try:
        for job in jobs:
            if cancelled() or time.monotonic()>=deadline:break
            name=job[0] if isinstance(job,tuple) else job
            with lock:state['outstanding']+=1
            try:future=pool.submit(execute,job)
            except BaseException:
                with lock:state['outstanding']-=1
                raise
            pending[future]=name
            future.add_done_callback(lambda future,name=name:completed(name,future))
        with lock:
            state['submitted']=True;idle_if_finished()
        shown=0
        while pending and not cancelled() and time.monotonic()<deadline:
            with lock:
                pending={future:name for future,name in pending.items() if future not in finished}
                snapshot=list(result)
            if len(snapshot)!=shown:
                publish(snapshot);shown=len(snapshot)
            if snapshot and fast_window is not None and time.monotonic()-started>=fast_window:break
            if pending:time.sleep(.1)
        with lock:return list(result)
    finally:
        with lock:
            state['submitted']=True;idle_if_finished()
        # Cancels queued work. Running calls receive no further jobs or UI work.
        pool.shutdown(wait=False)


def search(origin, path, profile, meta, deadline, cancelled, publish, workers=4, fast_window=24, persist=None, on_idle=None, lifecycle=None):
    import xbmc
    def report(name,state,count):
        xbmc.log('[Hybrid direct] %s/%s: %s (%d)' % (origin,name,state,count),xbmc.LOGINFO)
    if origin == 'XSHIP':
        import scrapers
        jobs = prioritize(list(xship_files(path, scrapers.enabledCheck)),bool(meta.get('episode')))
        return collect(jobs, lambda job: invoke_xship(job[0], job[1], meta),
                       deadline, cancelled, publish, workers, fast_window, report, persist, on_idle, lifecycle)
    if origin == 'MOVIESCOUT':
        from resources.lib import remote
        jobs = prioritize(scout_names(profile, remote),bool(meta.get('episode')))
        return collect(jobs, lambda name: invoke_scout(name, remote, meta),
                       deadline, cancelled, publish, workers, fast_window, report, persist, on_idle, lifecycle)
    return []


def resolve(origin, path, payload):
    url = payload.get('url')
    if not isinstance(url, str):
        return None
    if origin == 'MOVIESCOUT':
        from resources.lib import multiquest
        session=multiquest.Session
        if not hasattr(session,'headers'):
            session.headers=property(lambda self:self._base_headers)
        if payload.get('direct'):
            return url
        from resources.lib.nav.scout import _resolve_url
        return _resolve_url(url)
    if origin == 'XSHIP':
        import scrapers
        name = payload.get('_native_provider') or payload.get('provider')
        candidates = dict(xship_files(path, scrapers.enabledCheck))
        if name not in candidates:
            return None
        module = load_file('_hybrid_installed_resolver_' + name, candidates[name])
        url = module.source().resolve(url)
        if url:
            import resolveurl
            resolver = resolveurl.HostedMediaFile(url=url, include_disabled=True,
                                                 include_universal=False, include_popups=False)
            if resolver.valid_url():return resolver.resolve()
            if not payload.get('direct'):return None
        return url
    return None
