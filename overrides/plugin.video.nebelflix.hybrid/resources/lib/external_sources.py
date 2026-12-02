# -*- coding: utf-8 -*-
"""Read installed Kodi add-ons through their existing routes/functions.
No provider scraper, website parser or remote code downloader lives here.
"""
import json
import os
import re
import time
import unicodedata
import uuid
import threading

_STATUS = threading.local()
from urllib.parse import urlencode, urlsplit, parse_qsl

ADDONS = {
    'XSHIP': 'plugin.video.xship',
    'MOVIESCOUT': 'plugin.video.moviescout',
    'XSTREAM': 'plugin.video.xstream',
}
ACTIVE_ORIGINS = ('XSHIP','MOVIESCOUT')
HYBRID = 'plugin.video.nebelflix.hybrid'


def plugin_url(origin, **params):
    return 'plugin://%s/?%s' % (ADDONS[origin], urlencode(params))


def belongs(origin, url):
    try:
        parsed = urlsplit(str(url or ''))
        return parsed.scheme == 'plugin' and parsed.netloc == ADDONS[origin]
    except (ValueError, KeyError):
        return False


def params_of(url):
    return dict(parse_qsl(urlsplit(url).query))


def plain(value):
    return re.sub(r'\[/?(?:B|I|COLOR|LIGHT|UPPERCASE|LOWERCASE)(?:\s+[^\]]+)?\]', '', str(value or ''), flags=re.I).strip()


def text_key(value):
    value = unicodedata.normalize('NFKD', plain(value).casefold())
    return ''.join(x for x in value if x.isalnum() and not unicodedata.combining(x))


def integer(value):
    try:
        return int(value or 0)
    except (ValueError, TypeError):
        return 0


def titles(meta):
    result = []
    for value in (meta.get('tvshowtitle'), meta.get('title'), meta.get('originaltitle'), meta.get('name')):
        if isinstance(value, str) and value.strip() and value not in result:
            result.append(value)
    return result


def title_matches(row, meta, series=False):
    q = params_of(row['file'])
    target_id = str(meta.get('tmdb_id') or '')
    row_id = q.get('tmdb') or q.get('playbackShowTmdb') or q.get('tmdbID') or ''
    if target_id.isdigit() and str(row_id).isdigit():
        return target_id == str(row_id)
    label = plain(q.get('n') or row.get('title') or row.get('label'))
    year_match = re.search(r'\s*\((19\d{2}|20\d{2})\)\s*$', label)
    row_year = integer(row.get('year') or (year_match.group(1) if year_match else 0))
    if row_year and integer(meta.get('year')) and row_year != integer(meta['year']):
        return False
    label = re.sub(r'\s*\((?:19|20)\d{2}\)\s*$', '', label)
    if series:
        sm = re.search(r'\s*[-–:]?\s*(?:staffel|season)\s*(\d+)\s*$', label, re.I)
        if sm:
            if integer(sm.group(1)) != integer(meta.get('season')):
                return False
            label = label[:sm.start()]
    return text_key(label) in {text_key(t) for t in titles(meta)}


def row_number(row, field):
    q = params_of(row['file'])
    number = integer(q.get('s' if field == 'season' else 'e') or q.get(field) or row.get(field))
    if number:
        return number
    label = plain(row.get('label'))
    combined = re.search(r'(?<![A-Za-z0-9])(?:S(\d+)\s*E(\d+)|(\d+)\s*[xX]\s*(\d+))(?!\d)', label, re.I)
    if combined:
        pair = combined.groups()[:2] if combined.group(1) else combined.groups()[2:]
        return integer(pair[0 if field == 'season' else 1])
    pattern = (r'\b(?:staffel|season|S)\s*0*(\d+)\b' if field == 'season'
               else r'\b(?:folge|episode|E)\s*0*(\d+)\b')
    match = re.search(pattern, label, re.I)
    if not match and field == 'episode':
        match = re.match(r'^\s*0*(\d+)\s*(?:[.\-:)]|$)', label)
    return integer(match.group(1)) if match else 0


def quality(value):
    val = str(value or '').casefold()
    for pattern, result in ((r'\b(?:4k|uhd|2160p?)\b','4K'), (r'\b1440p?\b','1440p'),
                            (r'\b(?:1080p?|fhd)\b','1080p'),(r'\b(?:720p?|hd)\b','720p'),
                            (r'\b(?:sd|480p?|576p?|360p?)\b','SD'),(r'\bcam\b','CAM'),(r'\bscr\b','SCR')):
        if re.search(pattern, val):
            return result
    return 'UNKNOWN'


def language(value):
    val = str(value or '').strip().casefold()
    if re.search(r'\b(?:de|deu|ger|german|deutsch)\b', val):
        return 'de'
    if re.search(r'\b(?:en|eng|english|englisch)\b', val):
        return 'en'
    for tag in ('fr','es','it','tr','ru','ja','ko','pl','pt','nl'):
        if val == tag: return tag
    return ''


def source(origin, url, host, site='', quality_value='', language_value='', info='', payload=None):
    row = {'provider': origin + (' · ' + plain(site) if site else ''),
           'addon_origin': origin, 'addon_id': ADDONS[origin], 'source': plain(host) or 'Unbekannt',
           'url': str(url or ''), 'quality': quality(quality_value), 'language': language(language_value),
           'info': plain(info), 'direct': False, 'priority': 100, 'prioHoster': 100}
    if payload is not None:
        row['_external_payload'] = payload
    return row


def directory(origin, url, cancelled=lambda: False):
    """Use Kodi's public directory interface. Never execute a foreign add-on ID."""
    import xbmc
    if cancelled() or not belongs(origin, url):
        return []
    request = {'jsonrpc': '2.0', 'id': 1, 'method': 'Files.GetDirectory', 'params': {
        'directory': url, 'media': 'files', 'properties': ['title', 'year', 'season', 'episode']}}
    reply = json.loads(xbmc.executeJSONRPC(json.dumps(request)))
    # Some Kodi versions expose fewer file properties; retry with the minimal schema.
    if 'error' in reply and not cancelled():
        request['params'].pop('properties')
        reply = json.loads(xbmc.executeJSONRPC(json.dumps(request)))
    if 'error' in reply:
        raise RuntimeError('Kodi directory request failed')
    return [r for r in reply.get('result', {}).get('files', []) if belongs(origin, r.get('file'))]


def worker(origin, operation, data, timeout, cancelled=lambda: False):
    """Isolate legacy Python imports in a separate Kodi RunScript invocation."""
    import xbmc
    import xbmcaddon
    import xbmcvfs
    addon = xbmcaddon.Addon(HYBRID)
    raw_identity = None
    if operation not in ('resolve','direct_resolve'):
        import hashlib
        from resources.lib import source_cache,provider_registry
        native=xbmcaddon.Addon(ADDONS[origin])
        try:
            with open(os.path.join(xbmcvfs.translatePath(native.getAddonInfo('profile')),'settings.xml'),'rb') as f:fingerprint=hashlib.sha256(f.read()).hexdigest()
        except OSError:fingerprint=''
        raw_identity=source_cache.key(origin,{'title':json.dumps([operation,data],sort_keys=True,default=str)},['direct-v1',addon.getSetting('external.fast_results') != 'false',native.getAddonInfo('version'),fingerprint,provider_registry.inventory(origin,xbmcvfs.translatePath(native.getAddonInfo('path')),xbmcvfs.translatePath(native.getAddonInfo('profile')))['fingerprint']])
        raw_root=os.path.join(xbmcvfs.translatePath(addon.getAddonInfo('profile')),'source-results','raw')
        cached=source_cache.read(raw_root,raw_identity)
        if cached:
            callback=getattr(_STATUS,'callback',None)
            if callable(callback):
                if origin == 'XSTREAM' and operation == 'hoster_directory':callback(operation,len(cached),cached)
                else:callback('cache',len(cached))
            return cached
    root = os.path.join(xbmcvfs.translatePath(addon.getAddonInfo('profile')), 'external_bridge')
    os.makedirs(root, exist_ok=True)
    gate_token=None
    if operation == 'direct_sources' and raw_identity:
        from resources.lib import search_gate
        search_gate.prune(root)
        gate_token=search_gate.acquire(root,raw_identity)
        if not gate_token:
            callback=getattr(_STATUS,'callback',None)
            if callable(callback):callback('pending',0)
            return None
    for name in os.listdir(root):
        if re.fullmatch(r'[0-9a-f]{32}\.json(?:\.out|\.tmp|\.partial(?:\.tmp)?)?', name):
            p = os.path.join(root, name)
            try:
                if time.time() - os.path.getmtime(p) > 3600:
                    os.unlink(p)
            except OSError:
                pass
    req = os.path.join(root, uuid.uuid4().hex + '.json')
    out = req + '.out'
    partial = req + '.partial'
    latest = None
    last_stamp = None
    notify = getattr(_STATUS,'callback',None)
    if callable(notify):notify(operation,0)
    script = os.path.join(xbmcvfs.translatePath(addon.getAddonInfo('path')), 'external_worker.py')
    with open(req, 'w', encoding='utf-8') as f:
        json.dump({'origin': origin, 'operation': operation, 'data': data, 'timeout': timeout, 'raw_cache_key': raw_identity, 'gate_token':gate_token}, f, ensure_ascii=False)
    try:
        if cancelled():
            return None
        xbmc.executebuiltin('RunScript("%s","%s")' % (script.replace('"',''), req.replace('"','')))
        deadline = time.monotonic() + timeout
        monitor = xbmc.Monitor()
        next_cache_check = 0
        while not cancelled() and not monitor.abortRequested() and time.monotonic() < deadline:
            if raw_identity and time.monotonic() >= next_cache_check:
                next_cache_check = time.monotonic() + 1
                cached = source_cache.read(raw_root,raw_identity)
                if cached:
                    # A cache written by this running worker is a partial result,
                    # not a reason to cancel all remaining provider jobs.
                    latest=cached
                    if callable(notify):notify(operation,len(cached),cached)
            if os.path.isfile(out):
                with open(out, encoding='utf-8') as f:
                    result = json.load(f)
                if result.get('error'):
                    raise RuntimeError(origin + ': ' + str(result['error']))
                return result.get('result')
            try:
                stamp=os.stat(partial).st_mtime_ns
                if stamp!=last_stamp:
                    with open(partial,encoding='utf-8') as f:latest=json.load(f).get('result')
                    last_stamp=stamp
                    if callable(notify) and isinstance(latest,list):notify(operation,len(latest),latest)
            except (OSError,ValueError,TypeError):pass
            monitor.waitForAbort(.15)
        if latest and not cancelled() and not monitor.abortRequested():
            xbmc.log('[Hybrid external] %s/%s: Zwischenergebnisse am Zeitlimit übernommen' % (origin,operation),xbmc.LOGINFO)
            return latest
        if not cancelled() and not monitor.abortRequested():
            xbmc.log('[Hybrid external] %s/%s: Zeitlimit erreicht' % (origin, operation), xbmc.LOGWARNING)
        return None
    finally:
        if gate_token:search_gate.release_unstarted(root,raw_identity,gate_token)
        for path in (req, out, partial, req+'.partial.tmp'):
            try:
                os.unlink(path)
            except OSError:
                pass


def xstream(meta, cancelled, timeout):
    origin = 'XSTREAM'
    deadline = time.monotonic() + max(1, timeout - 1.5)
    parent_cancelled = cancelled
    cancelled = lambda: parent_cancelled() or time.monotonic() >= deadline
    def remaining(limit):
        return max(.5, min(limit, deadline - time.monotonic()))
    def listing(operation, route, limit):
        if cancelled():return []
        try:
            return worker(origin, operation, {'route':route}, remaining(limit), cancelled) or []
        except Exception as exc:
            import xbmc
            xbmc.log('[Hybrid external] XSTREAM/%s: %s; andere Anbieter werden weiter geprüft' % (operation,type(exc).__name__),xbmc.LOGWARNING)
            return []
    if not titles(meta):
        return []
    s,e = integer(meta.get('season')),integer(meta.get('episode'))
    search_route = plugin_url(origin, function='searchTMDB', searchTitle=titles(meta)[0],
                              searchYear=meta.get('year') or '', searchImdbID=meta.get('imdb_id') or '')
    # The original TMDb search opens modal dialogs when called via JSON-RPC.
    # Run that same search in Hybrid's isolated listing worker instead.
    rows = worker(origin, 'search_directory', {'route':search_route}, remaining(min(30, timeout * .5)), cancelled) or []
    rows = [r for r in rows if belongs(origin, r.get('file'))]
    result = []
    seen = set()
    budget = [12]

    def walk(r, depth=0, season_confirmed=False, episode_confirmed=False):
        if cancelled() or depth > 3 or budget[0] <= 0 or r['file'] in seen:
            return
        seen.add(r['file'])
        q = params_of(r['file'])
        site = q.get('site') or ''
        if not site or site in ('globalSearch','xStream','settings','resolver','devUpdates'):
            return
        row_s,row_e = row_number(r,'season'),row_number(r,'episode')
        if e and ((row_s and row_s != s) or (row_e and row_e != e)):
            return
        season_confirmed = season_confirmed or bool(row_s and row_s == s)
        episode_confirmed = episode_confirmed or bool(row_e and row_e == e)
        if not e and q.get('mediaType') in ('tvshow','season','episode'):
            return
        is_hoster = q.get('isHoster') == 'true'
        if is_hoster and (not e or (season_confirmed and episode_confirmed)):
            label = r.get('label','')
            native_url = r['file'] + ('&manual=true' if 'manual' not in q else '')
            result.append(source(origin, native_url, label, site, r.get('quality') or label, r.get('language') or label, 'Original-Add-on'))
            return
        if q.get('function') in ('showHosters','showHostersUnJson') and (not e or (season_confirmed and episode_confirmed)):
            # A listing bridge works regardless of xStream's Dialog/Auto/List setting.
            # It invokes the original list routine, never the playback action.
            budget[0] -= 1
            for child in listing('hoster_directory', r['file'], 20):
                if belongs(origin,child.get('file')):
                    walk(child,depth+1,season_confirmed,episode_confirmed)
            return
        if r.get('filetype') != 'directory':
            return
        # Never execute an explicit playback command while collecting folders.
        if q.get('playMode'):
            return
        budget[0] -= 1
        for child in listing('listing_directory', r['file'], 15):
            walk(child, depth+1, season_confirmed, episode_confirmed)

    for r in rows:
        if title_matches(r, meta, bool(e)):
            walk(r)
    return result


def available(origin):
    import xbmc
    import xbmcaddon
    try:
        return bool(xbmc.getCondVisibility('System.HasAddon(%s)' % ADDONS[origin]) and xbmcaddon.Addon(ADDONS[origin]))
    except Exception:
        return False


def enabled_origins():
    from resources.lib import control
    return [o for o in ACTIVE_ORIGINS if available(o) and control.getSetting('external.'+o.lower()) != 'false']


def normalized_xstream_hosters(rows):
    out=[]
    for row in rows:
        if not isinstance(row,dict):continue
        url=row.get('file','')
        if not belongs('XSTREAM',url):continue
        params=params_of(url)
        if params.get('isHoster') != 'true':continue
        label=row.get('label','')
        native_url=url+('&manual=true' if 'manual' not in params else '')
        out.append(source('XSTREAM',native_url,label,params.get('site',''),row.get('quality') or label,row.get('language') or label,'Original-Add-on'))
    return out


def normalized_direct(origin, rows):
    out=[]
    for row in rows:
        if not isinstance(row,dict) or not row.get('url'):continue
        item=source(origin,row['url'],row.get('source'),row.get('provider'),
                    row.get('quality'),row.get('language'),row.get('info'),row)
        for field in ('direct','local','priority','prioHoster','_probe'):
            if field in row:item[field]=row[field]
        out.append(item)
    return out


def _search_uncached(origin, meta, cancelled, timeout):
    if not available(origin) or cancelled():
        return []
    if origin in ('XSHIP','MOVIESCOUT'):
        found = worker(origin, 'direct_sources', meta, timeout, cancelled) or []
        return normalized_direct(origin,found)
    if origin == 'XSTREAM':
        return xstream(meta, cancelled, timeout)
    return []


def search(origin, meta, cancelled, timeout, status=None):
    """Reuse a successful lookup briefly; settings/version changes invalidate it."""
    if origin not in ACTIVE_ORIGINS:return []
    import hashlib
    import xbmcaddon,xbmcvfs
    from resources.lib import source_cache,provider_registry
    if origin not in ACTIVE_ORIGINS or cancelled() or not available(origin):return []
    addon=xbmcaddon.Addon(ADDONS[origin])
    settings=os.path.join(xbmcvfs.translatePath(addon.getAddonInfo('profile')),'settings.xml')
    try:
        with open(settings,'rb') as f:digest=hashlib.sha256(f.read()).hexdigest()
    except OSError:digest=''
    fingerprint=['direct-v1',xbmcaddon.Addon(HYBRID).getSetting('external.fast_results') != 'false',addon.getAddonInfo('version'),digest,provider_registry.inventory(origin,xbmcvfs.translatePath(addon.getAddonInfo('path')),xbmcvfs.translatePath(addon.getAddonInfo('profile')))['fingerprint']]
    identity=source_cache.key(origin,meta,fingerprint)
    root=os.path.join(xbmcvfs.translatePath(xbmcaddon.Addon(HYBRID).getAddonInfo('profile')),'source-results')
    cached=source_cache.read(root,identity)
    if cached:
        raw_key=source_cache.key(origin,{'title':json.dumps(['direct_sources',meta],sort_keys=True,default=str)},fingerprint)
        fresh=source_cache.read(os.path.join(root,'raw'),raw_key)
        if fresh:
            merged={(row.get('provider'),row.get('source'),row.get('url')):row for row in cached+normalized_direct(origin,fresh)}
            cached=list(merged.values())[:500]
        if callable(status):status('cache',len(cached))
        return cached
    _STATUS.callback=status
    try:
        rows=_search_uncached(origin,meta,cancelled,timeout)
        if rows and not cancelled():
            try:source_cache.write(root,identity,rows)
            except OSError:pass
        return rows
    finally:_STATUS.callback=None


def resolve(item, cancelled=lambda: False):
    origin = item.get('addon_origin')
    if origin not in ACTIVE_ORIGINS or not available(origin) or cancelled():
        return None
    if origin in ('XSHIP','MOVIESCOUT') and isinstance(item.get('_external_payload'),dict):
        payload=item['_external_payload']
        if origin == 'MOVIESCOUT' and payload.get('drm'):
            return plugin_url(origin,action='scoutPlay',url=payload['url'],drm=json.dumps(payload['drm']),title=payload.get('title',''),tmdb_id=payload.get('tmdb_id',''),season=payload.get('season',0),episode=payload.get('episode',0),mt='tv' if payload.get('episode') else 'movie')
        return worker(origin,'direct_resolve',payload,25,cancelled)
    url = item.get('url')
    return url if belongs(origin, url) else None
