# -*- coding: utf-8 -*-
"""Standalone Kodi invoker: run an installed add-on's existing Python entrypoint.
No installed add-on files are edited. Only the separate invoker's imports and
progress objects are scoped to the target, then discarded on exit.
"""
import json
import os
import re
import sys
import traceback
import time
import threading
import xml.etree.ElementTree as ET

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

HYBRID = 'plugin.video.nebelflix.hybrid'
TARGETS = {'XSHIP': 'plugin.video.xship', 'XSTREAM': 'plugin.video.xstream', 'MOVIESCOUT': 'plugin.video.moviescout'}


def pin_resources(path):
    """The target may use a namespace package; Hybrid's regular package must not win."""
    import types
    from importlib.machinery import ModuleSpec
    resource_path = os.path.join(path, 'resources')
    if not os.path.isdir(resource_path):
        raise RuntimeError('missing installed resources directory')
    package = types.ModuleType('resources')
    package.__path__ = [resource_path]
    package.__package__ = 'resources'
    package.__spec__ = ModuleSpec('resources', loader=None, is_package=True)
    package.__spec__.submodule_search_locations = package.__path__
    sys.modules['resources'] = package


def xstream_listing_query(route, target, operation):
    from urllib.parse import urlsplit, parse_qsl
    parsed = urlsplit(route)
    q = dict(parse_qsl(parsed.query))
    site, function = q.get('site', ''), q.get('function', '')
    if parsed.scheme != 'plugin' or parsed.netloc != target:
        raise ValueError('unsupported xStream listing origin')
    # xStream marks showHosters folders as playable (playMode=play).
    # We call only the original listing function, never its playback dispatcher.
    if q.pop('playMode', '') not in ('', 'play'):
        raise ValueError('unsupported xStream listing mode')
    if operation == 'search_directory':
        if site or function != 'searchTMDB':
            raise ValueError('unsupported xStream search route')
    elif operation == 'listing_directory':
        if not re.fullmatch(r'[A-Za-z0-9_-]+', site) or not re.fullmatch(r'(?:show|list|load)[A-Za-z0-9_]*', function) or q.get('isHoster') == 'true':
            raise ValueError('unsupported xStream folder route')
    elif operation != 'hoster_directory' or not re.fullmatch(r'[A-Za-z0-9_-]+', site) or function not in ('showHosters', 'showHostersUnJson'):
        raise ValueError('unsupported xStream hoster route')
    return q


def main():
    native_addon = xbmcaddon.Addon
    root = os.path.realpath(os.path.join(xbmcvfs.translatePath(native_addon(HYBRID).getAddonInfo('profile')), 'external_bridge'))
    req = os.path.realpath(sys.argv[1]) if len(sys.argv)>1 else ''
    if os.path.dirname(req) != root or not re.fullmatch(r'[0-9a-f]{32}\.json', os.path.basename(req)):
        return
    lifecycle={'busy':False}
    release_search=lambda:None
    try:
        with open(req, encoding='utf-8') as f:
            job = json.load(f)
        import importlib.util
        own_path=xbmcvfs.translatePath(native_addon(HYBRID).getAddonInfo('path'))
        def own_module(name):
            spec=importlib.util.spec_from_file_location('hybrid_'+name,os.path.join(own_path,'resources','lib',name+'.py'))
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            return module
        cache_key=job.get('raw_cache_key')
        token=job.get('gate_token')
        if isinstance(cache_key,str) and re.fullmatch(r'[0-9a-f]{64}',cache_key) and isinstance(token,str) and re.fullmatch(r'[0-9a-f]{32}',token):
            gate=own_module('search_gate')
            gate.mark_started(root,cache_key,token)
            release_search=lambda:gate.release(root,cache_key,token)
        cache=own_module('source_cache')
        cache_root=os.path.join(os.path.dirname(root),'source-results','raw')
        def persist_rows(rows):
            if not rows or not isinstance(cache_key,str) or not re.fullmatch(r'[0-9a-f]{64}',cache_key):return
            existing=cache.read(cache_root,cache_key) or []
            merged={(row.get('provider'),row.get('url')):row for row in existing+rows if isinstance(row,dict)}
            cache.write(cache_root,cache_key,list(merged.values())[:500])
        job_deadline = time.monotonic() + max(1, float(job.get('timeout',30)) - max(0,time.time()-os.path.getmtime(req)) - 2)
        origin = job['origin']
        target = TARGETS[origin]
        operation = job['operation']
        if operation not in {'XSHIP': {'direct_sources','direct_resolve'}, 'XSTREAM': {'search_directory', 'hoster_directory', 'listing_directory'}, 'MOVIESCOUT': {'direct_sources','direct_resolve'}}[origin]:
            raise ValueError('unsupported operation')
        addon = native_addon(target)
        path = xbmcvfs.translatePath(addon.getAddonInfo('path'))
        # Never import Hybrid's identically named resources package here.
        if any(name == 'resources' or name.startswith('resources.') or name == 'scrapers' for name in sys.modules):
            raise RuntimeError('Kodi did not provide an isolated Python invoker')
        dep_paths = []
        seen = set()
        def deps(addon_id):
            if addon_id in seen:
                return
            seen.add(addon_id)
            try:
                p = xbmcvfs.translatePath(native_addon(addon_id).getAddonInfo('path'))
                tree = ET.parse(os.path.join(p, 'addon.xml'))
                for ext in tree.findall('extension'):
                    if ext.get('point') == 'xbmc.python.module' and ext.get('library'):
                        dep_paths.append(os.path.join(p, ext.get('library')))
                for imp in tree.findall('./requires/import'):
                    aid = imp.get('addon','')
                    if not aid.startswith('xbmc.'):
                        if imp.get('optional') == 'true' and not xbmc.getCondVisibility('System.HasAddon(%s)' % aid):
                            continue
                        deps(aid)
            except Exception:
                pass
        deps(target)
        sys.path[:0] = [path] + dep_paths
        pin_resources(path)
        # Kodi 21 on Windows/iOS can embed Python 3.8; adapt only this invoker.
        if sys.version_info < (3,9):
            import concurrent.futures
            from queue import Empty
            native_executor=concurrent.futures.ThreadPoolExecutor
            class CompatibleExecutor(native_executor):
                def shutdown(self, wait=True, *, cancel_futures=False):
                    if cancel_futures:
                        while True:
                            try:item=self._work_queue.get_nowait()
                            except Empty:break
                            if item is not None:item.future.cancel()
                    return super().shutdown(wait=wait)
            concurrent.futures.ThreadPoolExecutor=CompatibleExecutor
        def scoped_addon(id=None):
            return native_addon(id or target)
        xbmcaddon.Addon = scoped_addon
        if not os.path.exists(req) or time.monotonic() >= job_deadline:return
        deadline = job_deadline
        snapshot = lambda: []
        last_snapshot = [0, -1]
        snapshot_lock=threading.Lock()
        def publish(rows=None):
            with snapshot_lock:
                if not os.path.exists(req):return
                rows = snapshot() if rows is None else rows
                if not isinstance(rows,list) or not rows:return
                now=time.monotonic()
                if len(rows)==last_snapshot[1] or now-last_snapshot[0]<.4:return
                temp=req+'.partial.tmp'
                try:
                    with open(temp,'w',encoding='utf-8') as f:json.dump({'result':rows},f,ensure_ascii=False)
                    if os.path.exists(req):os.replace(temp,req+'.partial')
                    else:os.unlink(temp)
                    last_snapshot[:]=[now,len(rows)]
                except (OSError,TypeError,ValueError):pass
        class QuietProgress:
            def create(self,*a,**kw): pass
            def update(self,*a,**kw): publish()
            def close(self,*a,**kw): pass
            def iscanceled(self): return not os.path.exists(req) or time.monotonic() >= deadline or xbmc.Monitor().abortRequested()
            def isFinished(self): return self.iscanceled()
        xbmcgui.DialogProgress = QuietProgress
        xbmcgui.DialogProgressBG = QuietProgress
        sys.argv = ['plugin://'+target+'/', '-1', '?']
        data = job['data']
        if operation in ('direct_sources','direct_resolve') and origin in ('XSHIP','MOVIESCOUT'):
            import importlib.util
            own_path=xbmcvfs.translatePath(native_addon(HYBRID).getAddonInfo('path'))
            spec=importlib.util.spec_from_file_location('hybrid_installed_runner',os.path.join(own_path,'resources','lib','installed_runner.py'))
            runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
            if operation == 'direct_sources':
                workers=4 if xbmc.getCondVisibility('System.Platform.Android') else 6
                fast_window=None  # Hybrid's global first-hoster timer owns the search window.
                result=runner.search(origin,path,xbmcvfs.translatePath(addon.getAddonInfo('profile')),data,
                                     job_deadline,lambda:not os.path.exists(req) or xbmc.Monitor().abortRequested(),publish,workers,fast_window,
                                     persist=persist_rows,on_idle=release_search,lifecycle=lifecycle)
            else:
                result=runner.resolve(origin,path,data)
        elif origin == 'XSTREAM':
            import importlib
            import xbmcplugin
            from urllib.parse import urlsplit, parse_qsl
            # Suppress only non-interactive network messages from the original
            # request handler, in this isolated search/listing invoker. Keep
            # all actual decisions, login/CAPTCHA and access-block prompts.
            native_dialog = xbmcgui.Dialog
            class SearchDialog:
                def __init__(self, *args, **kwargs):
                    self._native = native_dialog(*args, **kwargs)
                def __getattr__(self, name):
                    return getattr(self._native, name)
                def ok(self, *args, **kwargs):
                    frame = sys._getframe(1)
                    module = frame.f_globals.get('__name__', '')
                    heading = args[0] if args else kwargs.get('heading', '')
                    if (module in ('resources.lib.handler.requestHandler', 'requestHandler')
                            and frame.f_code.co_name != 'redirect_request'
                            and str(heading).casefold() == 'xstream'):
                        xbmc.log('[Hybrid XSTREAM] Network error dialog logged by request handler', xbmc.LOGWARNING)
                        return True
                    return self._native.ok(*args, **kwargs)
                def notification(self, *args, **kwargs):
                    frame = sys._getframe(1)
                    module = frame.f_globals.get('__name__', '')
                    heading = args[0] if args else kwargs.get('heading', '')
                    if (module in ('resources.lib.handler.requestHandler', 'requestHandler')
                            and 'cloudflare' in str(heading).casefold()):
                        xbmc.log('[Hybrid XSTREAM] Cloudflare warning (no access retry or bypass added)', xbmc.LOGWARNING)
                        return None
                    return self._native.notification(*args, **kwargs)
            xbmcgui.Dialog = SearchDialog
            from urllib.parse import urlencode
            q = xstream_listing_query(data['route'], target, operation)
            site, function = q.get('site', ''), q.get('function', '')
            site_path = os.path.join(path,'sites')
            if operation != 'search_directory' and not os.path.isfile(os.path.join(site_path,site+'.py')):
                raise ValueError('missing installed site module')
            sys.path[:0] = [site_path,os.path.join(path,'resources','lib'),os.path.join(path,'resources','lib','gui'),os.path.join(path,'resources','lib','handler')]
            sys.argv[2] = '?'+urlencode(q)
            captured=[]
            hoster_details={}
            def capture(handle, url, listitem, isFolder=False, *a, **kw):
                row = {'file':url,'label':listitem.getLabel(),'filetype':'directory' if isFolder else 'file'}
                # Preserve the metadata previously returned by Files.GetDirectory.
                try:
                    tag = listitem.getVideoInfoTag()
                    for field, getter in (('title','getTitle'),('year','getYear'),('season','getSeason'),('episode','getEpisode')):
                        try:
                            value = getattr(tag,getter)()
                            if value and (not isinstance(value,int) or value > 0):
                                row[field] = value
                        except Exception:
                            pass
                except Exception:
                    pass
                native_host=hoster_details.get(dict(parse_qsl(urlsplit(url).query)).get('url',''),{})
                if native_host:
                    row['quality']=native_host.get('quality','')
                    row['language']=native_host.get('languageCode','')
                captured.append(row)
                publish(list(captured))
                return True
            xbmcplugin.addDirectoryItem = capture
            def capture_many(handle, items, *args, **kwargs):
                for url, item, folder in items:
                    capture(handle,url,item,folder)
                return True
            xbmcplugin.addDirectoryItems = capture_many
            for name in ('endOfDirectory','setPluginCategory','setContent','addSortMethod'):
                setattr(xbmcplugin,name,lambda *a,**kw: None)
            try:
                if operation == 'search_directory':
                    # xStream owns its search and uses the existing quiet
                    # progress objects; no global Kodi dialog is closed.
                    from xstream import searchTMDB
                    from resources.lib.handler.ParameterHandler import ParameterHandler
                    from resources.lib.gui.gui import cGui
                    import copy
                    native_add_folder = cGui.addFolder
                    def collect_folder(gui, element, params='', bIsFolder=True, iTotal=0, isHoster=False):
                        # Keep completed search results even if another installed
                        # provider exhausts the search budget. No scraper code here.
                        if gui._collectMode:
                            values = copy.deepcopy(params) if params else ParameterHandler()
                            url = gui._cGui__createItemUrl(element, bIsFolder, values)
                            item = xbmcgui.ListItem(label=element.getTitle())
                            capture(-1, url, item, bIsFolder)
                        return native_add_folder(gui, element, params, bIsFolder, iTotal, isHoster)
                    cGui.addFolder = collect_folder
                    try:
                        searchTMDB(ParameterHandler())
                    finally:
                        cGui.addFolder = native_add_folder
                else:
                    mod = importlib.import_module(site)
                    if os.path.realpath(mod.__file__) != os.path.realpath(os.path.join(site_path,site+'.py')):
                        raise RuntimeError('unexpected module path')
                    entries = getattr(mod,function)()
                    if operation == 'hoster_directory' and isinstance(entries,list) and len(entries)>1 and isinstance(entries[-1],str):
                        hosters = [x for x in entries[:-1] if isinstance(x,dict) and x.get('name') and x.get('link')]
                        if hosters:
                            hoster_details.update({h['link']:h for h in hosters})
                            from resources.lib.gui.hoster import cHosterGui
                            cHosterGui().showHosterFolder(hosters,site,entries[-1])
                result = captured
            finally:
                xbmcgui.Dialog = native_dialog
        answer = {'result':result}
        if operation not in ('resolve','direct_resolve') and isinstance(result,list) and result:
            try:persist_rows(result)
            except (OSError,ValueError,TypeError):pass
    except BaseException as exc:
        if isinstance(exc,FileNotFoundError) and not os.path.exists(req):return
        answer = {'error':type(exc).__name__}
        # Diagnostic only: do not log arguments, URLs, credentials or full paths.
        frames = traceback.extract_tb(exc.__traceback__)
        location = ' > '.join('%s:%d:%s' % (os.path.basename(f.filename), f.lineno, f.name) for f in frames[-5:])
        missing = getattr(exc, 'name', '') if isinstance(exc, ModuleNotFoundError) else ''
        if not isinstance(missing, str) or not re.fullmatch(r'[A-Za-z0-9_.]+', missing):
            missing = ''
        xbmc.log('[Hybrid external worker] %s/%s: %s%s | %s' % (
            locals().get('origin', '?'), locals().get('operation', '?'), type(exc).__name__,
            (' missing='+missing) if missing else '', location), xbmc.LOGWARNING)
    finally:
        if not lifecycle['busy']:release_search()
    if os.path.isfile(req):
        tmp = req+'.tmp'
        try:
            with open(tmp,'w',encoding='utf-8') as f:
                json.dump(answer,f,ensure_ascii=False)
            if os.path.isfile(req):
                os.replace(tmp,req+'.out')
            else:
                os.unlink(tmp)
        except (OSError,TypeError,ValueError):
            try: os.unlink(tmp)
            except OSError: pass

if __name__ == '__main__':
    main()
