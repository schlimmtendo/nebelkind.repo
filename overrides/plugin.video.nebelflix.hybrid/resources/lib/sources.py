

# edit 2026-04-08

import sys
import xbmc
import xbmcgui
import re,json,random,time,threading,traceback
from resources.lib.search_workers import SearchExecutor
from resources.lib import external_sources
from resources.lib import load_timing
from resources.lib import log_utils, control
from resources.lib.control import py2_decode, py2_encode, quote_plus, parse_qsl
# from functools import reduce
from resources.lib.control import getKodiVersion

if int(getKodiVersion()) >= 20: from resources.lib.listitem import ListItemInfoTag

# für self.sysmeta - zur späteren verwendung als meta
_params = dict(parse_qsl(sys.argv[2].lstrip('?'))) if len(sys.argv) > 2 else {}


class _NextProgress:
    """Small Kodi notification while the next episode's sources are resolved."""
    def __init__(self):
        self.dialog = None

    def create(self, *args, **kwargs):
        self.dialog = xbmcgui.DialogProgressBG()
        self.dialog.create('Nebelflix · Nächste Folge', 'Suche Abspielquelle …')

    def update(self, percent, message=''):
        if self.dialog is not None:
            try:
                self.dialog.update(max(0, min(100, int(percent))),
                                   'Nebelflix · Nächste Folge', str(message)[:180])
            except Exception:
                pass

    def close(self):
        if self.dialog is not None:
            try:
                self.dialog.close()
            except Exception:
                pass
            self.dialog = None

    def iscanceled(self):
        return False


class _SilentProgress:
    def create(self, *args, **kwargs): pass
    def update(self, *args, **kwargs): pass
    def close(self, *args, **kwargs): pass
    def iscanceled(self): return False


def _bold(text):
    # Alias auf den zentralen Helper (control.bold) -- selbe Toggle-Logik fuer alle Dateien.
    return control.bold(text)


class sources:
    def __init__(self):
        self.getConstants()
        self.sources = []
        self.current = int(time.time())
        if 'sysmeta' in _params: self.sysmeta = _params['sysmeta'] # string zur späteren verwendung als meta
        self.watcher = False
        self.executor = SearchExecutor(max_workers=2 if control.condVisibility('System.Platform.Android') else 3)
        self.resolve_executor = SearchExecutor(max_workers=2)
        self._cancelled = threading.Event()
        self._collecting = True
        self.url = None
        self._series_next_autoplay = False
        self.scraper_stats = {}
        self.scraper_stats_lock = threading.Lock()

    def get(self, params):
        self.sysmeta = params['sysmeta']
        data = json.loads(self.sysmeta)
        self.mediatype = data.get('mediatype')
        self.aliases = data.get('aliases') if 'aliases' in data else []
        self._series_next_autoplay = bool(data.get('_series_next_autoplay')) and data.get('mediatype') != 'movie'

        title = py2_encode(data.get('title'))
        originaltitle = py2_encode(data.get('originaltitle')) if 'originaltitle' in data else title
        year = data.get('year') if 'year' in data else None
        imdb = data.get('imdb_id') if 'imdb_id' in data else data.get('imdbnumber') if 'imdbnumber' in data else None
        if not imdb and 'imdb' in data: imdb = data.get('imdb')
        tmdb = data.get('tmdb_id') if 'tmdb_id' in data else None
        #if tmdb and not imdb: print 'hallo' #TODO
        season = data.get('season') if 'season' in data else 0
        episode = data.get('episode') if 'episode' in data else 0
        premiered = data.get('premiered') if 'premiered' in data else None
        meta = params['sysmeta']
        select = data.get('select') if 'select' in data else None
        return title, year, imdb, season, episode, originaltitle, premiered, meta, select

    def play(self, params):
        title, year, imdb, season, episode, originaltitle, premiered, meta, select = self.get(params)
        try:
            url = None
            # Select playback mode BEFORE scraping so we can keep the entire
            # search + media-probe progress in the background for autoplay.
            if select is None:
                override_key = 'series.play.mode' if season not in (0, '0', '', None) else 'movie.play.mode'
                override = control.getSetting(override_key)
                select = {'1': '0', '2': '1', '3': '2'}.get(override, control.getSetting('hosts.mode'))
            self._autoplay_active = str(select) == '2'
            if self._autoplay_active:
                from resources.lib.source_progress import ContinuousProgress
                self._autoplay_progress=ContinuousProgress(json.loads(self.sysmeta))
            #Liste der gefundenen Streams
            items = self.getSources(title, year, imdb, season, episode, originaltitle, premiered)
            if getattr(self,'_autoplay_progress',None) and self._autoplay_progress.iscanceled():return
            ## unnötig
            #select = '1' if control.getSetting('downloads') == 'true' and not (control.getSetting('download.movie.path') == '' or control.getSetting('download.tv.path') == '') else select

            # # TODO überprüfen wofür mal gedacht
            # if control.window.getProperty('PseudoTVRunning') == 'True':
            #     return control.resolveUrl(int(sys.argv[1]), True, control.item(path=str(self.sourcesDirect(items))))

            if len(items) > 0:
                if select == '1':
                    from resources.lib.quality_policy import order_sources
                    list_mode = control.getSetting('source.list.sort') or '0'
                    policy = {'0': '0', '1': '3', '2': '2'}.get(str(list_mode), '0')
                    items = order_sources(items, policy)
                    for position, source in enumerate(items):
                        source['label'] = self._build_label(position, source)
                # Optional legacy Kodi directory, otherwise use the redesigned
                # list window even when invoked from external skins/plugins.
                if (select == '1' and control.getSetting('source.list.view', '0') == '1'
                        and 'plugin' in control.infoLabel('Container.PluginName')):
                    control.window.clearProperty(self.itemsProperty)
                    control.window.setProperty(self.itemsProperty, json.dumps(items))
                    
                    control.window.clearProperty(self.metaProperty)
                    control.window.setProperty(self.metaProperty, meta)
                    control.sleep(2)
                    return control.execute('Container.Update(%s?action=addItem&title=%s)' % (sys.argv[0], quote_plus(title)))
                elif select in ('0','1'):
                    return self._play_manual_sources(items,title,meta,custom=str(select)=='1')
                # Autoplay
                else:
                    try:autoplay_meta=json.loads(meta) if isinstance(meta,str) else meta
                    except (ValueError,TypeError):autoplay_meta={}
                    autoplay_meta=dict(autoplay_meta,_autoplay_queue=True)
                    return self.autoplay_sources(items,title,autoplay_meta)

            if url == None: return self.errorForSources()

            try: meta = json.loads(meta)
            except: pass

            from resources.lib.player import player
            player().run(title, url, meta,
                         cancel_start=self._manual_start_cancelled,
                         startup_finished=self._finish_manual_progress)
        except Exception as e:
            log_utils.log('Error %s' % str(e), log_utils.LOGERROR)
        finally:
            progress=getattr(self,'_autoplay_progress',None)
            if progress:progress.finish()
            self._finish_manual_progress()
            self._cancelled.set()
            self.executor.shutdown(wait=False)
            self.resolve_executor.shutdown(wait=False)


# Liste gefundene Streams Indexseite|Hoster
    def addItem(self, title):
        control.playlist.clear()

        items = control.window.getProperty(self.itemsProperty)
        items = json.loads(items)
        if items == None or len(items) == 0: control.idle() ; sys.exit()

        sysaddon = sys.argv[0]
        syshandle = int(sys.argv[1])
        systitle = sysname = quote_plus(title)

        meta = control.window.getProperty(self.metaProperty)
        meta = json.loads(meta)
#TODO
        if meta['mediatype'] == 'movie':
            # downloads = True if control.getSetting('downloads') == 'true' and control.exists(control.translatePath(control.getSetting('download.movie.path'))) else False
            downloads = True if control.getSetting('downloads') == 'true' and control.getSetting('download.movie.path') else False
        else:
            # downloads = True if control.getSetting('downloads') == 'true' and control.exists(control.translatePath(control.getSetting('download.tv.path'))) else False
            downloads = True if control.getSetting('downloads') == 'true' and control.getSetting('download.tv.path') else False

        addonPoster, addonBanner = control.addonPoster(), control.addonBanner()
        addonFanart, settingFanart = control.addonFanart(), control.getSetting('fanart')

        if 'backdrop_url' in meta and 'http' in meta['backdrop_url']: fanart = meta['backdrop_url']
        elif 'fanart' in meta and 'http' in meta['fanart']: fanart = meta['fanart']
        else: fanart = addonFanart

        if 'cover_url' in meta and 'http' in meta['cover_url']: poster = meta['cover_url']
        elif 'poster' in meta and 'http' in meta['poster']: poster = meta['poster']
        else:  poster = addonPoster
        sysimage = poster

        if 'season' in meta and 'episode' in meta:
            sysname += quote_plus(' S%02dE%02d' % (int(meta['season']), int(meta['episode'])))
        elif 'year' in meta:
            sysname += quote_plus(' (%s)' % meta['year'])

        for i in range(len(items)):
            try:
                label = items[i]['label']
                syssource = quote_plus(json.dumps([items[i]]))

                item = control.item(label=label, offscreen=True)
                item.setProperty('IsPlayable', 'true')
                item.setArt({'poster': poster, 'banner': addonBanner})
                if settingFanart == 'true': item.setProperty('Fanart_Image', fanart)

                cm = []
                cm.append(("Medien-Info", 'RunPlugin(%s?action=mediaInfo&source=%s)' % (sysaddon, syssource)))
                cm.append(('Einstellungen Plugin', 'RunPlugin(%s?action=addonSettings)' % sysaddon))
                cm.append(('Einstellungen ResolveURL', 'RunPlugin(%s?action=resolverSettings)' % sysaddon))
                item.addContextMenuItems(cm)

                url = "%s?action=playItem&title=%s&source=%s" % (sysaddon, systitle, syssource)

                ## https://codedocs.xyz/AlwinEsch/kodi/group__python__xbmcgui__listitem.html  # ga0b71166869bda87ad744942888fb5f14
                name = '%s%sStaffel: %s   Episode: %s' % (title, "\n", meta['season'], meta['episode']) if 'season' in meta else title
                plot = meta['plot'] if 'plot' in meta and len(meta['plot'].strip()) >= 1 else ''
                plot = '[COLOR blue]%s[/COLOR]%s%s' % (name, "\n\n", py2_encode(plot))

                if 'duration' in meta:
                    infolable = {'plot': plot,'duration': meta['duration']}
                else:
                    infolable = {'plot': plot}

                # TODO
                # if 'cast' in meta and meta['cast']: item.setCast(meta['cast'])
                # # # remove unsupported InfoLabels
                meta.pop('cast', None)  # ersetzt durch item.setCast(i['cast'])
                meta.pop('number_of_seasons', None)
                meta.pop('imdb_id', None)
                meta.pop('tvdb_id', None)
                meta.pop('tmdb_id', None)

                video_streaminfo = {}
                audio_streaminfo = {}
                if "4k" in items[i]['quality'].lower():
                    video_streaminfo.update({'width': 3840, 'height': 2160})
                elif "1080p" in items[i]['quality'].lower():
                    video_streaminfo.update({'width': 1920, 'height': 1080})
                elif "hd" in items[i]['quality'].lower() or "720p" in items[i]['quality'].lower():
                    video_streaminfo.update({'width': 1280, 'height': 720})
                else:
                    # video_streaminfo.update({"width": 720, "height": 576})
                    video_streaminfo.update({})
                probe = items[i].get('_probe')
                if probe:
                    if probe.get('width') > 5: video_streaminfo.update({'width': probe.get('width'), 'height': probe.get('height')})
                    video_streaminfo.update({'codec': probe.get('video_codec')})
                    if probe.get('has_audio')and probe.get('audio_codec'):
                        audio_streaminfo.update({'codec': probe.get('audio_codec').split(',')[0]})
                    else:
                        audio_streaminfo.update({'codec': ''})

                    if probe.get('duration'):
                        dp = probe['duration'].split(':')
                        try:
                            if len(dp) == 3:
                                dur_secs = int(dp[0]) * 3600 + int(dp[1]) * 60 + int(dp[2])
                            elif len(dp) == 2:
                                dur_secs = int(dp[0]) * 60 + int(dp[1])
                            else:
                                dur_secs = 0
                            if dur_secs > 0:
                                infolable['duration'] = dur_secs
                        except (ValueError, IndexError):
                            pass
                else:
                    ## Quality Video Stream from source.append quality - items[i]['quality']
                    # video_streaminfo ={}
                    # if "4k" in items[i]['quality'].lower():
                    #     video_streaminfo.update({'width': 3840, 'height': 2160})
                    # elif "1080p" in items[i]['quality'].lower():
                    #     video_streaminfo.update({'width': 1920, 'height': 1080})
                    # elif "hd" in items[i]['quality'].lower() or "720p" in items[i]['quality'].lower():
                    #     video_streaminfo.update({'width': 1280,'height': 720})
                    # else:
                    #     # video_streaminfo.update({"width": 720, "height": 576})
                    #     video_streaminfo.update({})

                    ## Codec for Video Stream from extra info - items[i]['info']
                    if 'hevc' in items[i]['label'].lower():
                        video_streaminfo.update({'codec': 'hevc'})
                    elif '265' in items[i]['label'].lower():
                        video_streaminfo.update({'codec': 'h265'})
                    elif 'mkv' in items[i]['label'].lower():
                        video_streaminfo.update({'codec': 'mkv'})
                    elif 'mp4' in items[i]['label'].lower():
                        video_streaminfo.update({'codec': 'mp4'})
                    else:
                        # video_streaminfo.update({'codec': 'h264'})
                        video_streaminfo.update({'codec': ''})

                    ## Quality & Channels Audio Stream from extra info - items[i]['info']
                    # audio_streaminfo = {}
                    if 'dts' in items[i]['label'].lower():
                        audio_streaminfo.update({'codec': 'dts'})
                    elif 'plus' in items[i]['label'].lower() or 'e-ac3' in items[i]['label'].lower():
                        audio_streaminfo.update({'codec': 'eac3'})
                    elif 'dolby' in items[i]['label'].lower() or 'ac3' in items[i]['label'].lower():
                        audio_streaminfo.update({'codec': 'ac3'})
                    else:
                        # audio_streaminfo.update({'codec': 'aac'})
                        audio_streaminfo.update({'codec': ''})

                    ## Channel update ##
                    if '7.1' in items[i].get('info','').lower():
                        audio_streaminfo.update({'channels': 8})
                    elif '5.1' in items[i].get('info','').lower():
                        audio_streaminfo.update({'channels': 6})
                    else:
                        # audio_streaminfo.update({'channels': 2})
                        audio_streaminfo.update({'channels': ''})

                if int(getKodiVersion()) <= 19:
                    item.setInfo(type='Video', infoLabels=infolable)
                    item.addStreamInfo('video', video_streaminfo)
                    item.addStreamInfo('audio', audio_streaminfo)
                else:
                    info_tag = ListItemInfoTag(item, 'video')
                    info_tag.set_info(infolable)
                    stream_details = {
                        'video': [video_streaminfo],
                        'audio': [audio_streaminfo]}
                    info_tag.set_stream_details(stream_details)
                    # info_tag.set_cast(aActors)

                control.addItem(handle=syshandle, url=url, listitem=item, isFolder=False)
            except:
                pass

        control.idle()  # ok
        control.content(syshandle, 'videos')
        control.plugincategory(syshandle, control.addonVersion)
        control.endofdirectory(syshandle, cacheToDisc=True)


    def playItem(self, title, source):
        isDebug = False
        if isDebug: log_utils.log('start playItem', log_utils.LOGWARNING)
        try:
            meta = control.window.getProperty(self.metaProperty)
            meta = json.loads(meta)
            item = json.loads(source)[0]
            if item['source'] == None: raise Exception()
            # control.idle() #ok
            header = control.addonInfo('name')
            progressDialog = control.progressDialog if control.getSetting('progress.dialog') == '0' else control.progressDialogBG
            progressDialog.create(header, '')
            progressDialog.update(0)

            future = self.resolve_executor.submit(self.sourcesResolve, item)

            waiting_time = start_time = 30
            hard_deadline=time.monotonic()+start_time
            while waiting_time > 0 and time.monotonic()<hard_deadline:
                try:
                    if control.abortRequested or getattr(progressDialog,'iscanceled',lambda:False)():
                        self._cancelled.set();future.cancel();progressDialog.close();return None
                except:
                    pass
                if future.done(): break
                control.sleep(1)
                waiting_time = waiting_time - 1
                progressDialog.update(int(100 - 100. / start_time * waiting_time), str(item['label']))
                if control.condVisibility('Window.IsActive(virtualkeyboard)') or \
                        control.condVisibility('Window.IsActive(yesnoDialog)'):
                        # or control.condVisibility('Window.IsActive(PopupRecapInfoWindow)'):
                    waiting_time = waiting_time + 1  # dont count down while dialog is presented
                if future.done(): break

            try: progressDialog.close()
            except: pass

            control.execute('Dialog.Close(virtualkeyboard)')
            control.execute('Dialog.Close(yesnoDialog)')

            if not future.done():
                self._cancelled.set();future.cancel()
            resolved_url = future.result() if future.done() and not future.cancelled() else None
            if not resolved_url:
                return
            from resources.lib.player import player
            player().run(title, resolved_url, meta)
            return resolved_url
        except Exception as e:
            log_utils.log('Error %s' % str(e), log_utils.LOGERROR)
        finally:
            self._cancelled.set()
            self.executor.shutdown(wait=False)
            self.resolve_executor.shutdown(wait=False)


    def getSources(self, title, year, imdb, season, episode, originaltitle, premiered, quality='HD', timeout=60):
        started = time.monotonic()
        self.sources = []
        self._collecting = True
        control.idle()
        from resources.lib.source_progress import ContinuousProgress, format_source_summary
        try:
            meta = json.loads(getattr(self, 'sysmeta', '{}'))
        except (ValueError, TypeError):
            meta = {}
        meta.update(title=title, originaltitle=originaltitle or title, year=year,
                    imdb_id=imdb, season=external_sources.integer(season),
                    episode=external_sources.integer(episode), premiered=premiered)
        meta.setdefault('mediatype', 'tvshow' if meta['episode'] else 'movie')
        self._search_progress = None
        if getattr(self, '_autoplay_active', False):
            dialog = self._autoplay_progress
        elif self._series_next_autoplay:
            dialog = _NextProgress()
        else:
            dialog = self._search_progress = ContinuousProgress(meta)
        search_completed = False
        early_results = False
        dialog.create(control.addonInfo('name'), '')
        dialog.update(0, format_source_summary([])+'[CR]Installierte Add-ons werden geprüft')
        self._bridge_status = {}
        self._bridge_partial = {}
        received = {}
        origins = external_sources.enabled_origins()
        try: timeout = max(15,min(120,int(control.getSetting('external.timeout') or 60)))
        except (ValueError, TypeError): timeout = 60
        deadline = time.monotonic() + timeout
        limit_after_first = control.getSetting('external.fast_results') != 'false'
        try: after_first_seconds = max(1,min(60,int(float(control.getSetting('external.after_first_timeout') or 10))))
        except (ValueError,TypeError): after_first_seconds = 10
        first_result_at = None
        futures = {}
        monitor = xbmc.Monitor()
        def cancelled():
            return self._cancelled.is_set() or not self._collecting or monitor.abortRequested() or time.monotonic() >= deadline
        try:
            for origin in origins:
                futures[self.executor.submit(self._getSource, origin, meta, deadline, cancelled)] = origin
            pending = set(futures)
            while pending and time.monotonic() < deadline:
                if monitor.abortRequested() or getattr(dialog,'iscanceled',lambda:False)():
                    self._cancelled.set()
                    self.sources = []
                    return []
                done = {f for f in pending if f.done()}
                pending -= done
                for f in done:
                    try:
                        received[futures[f]]=f.result() or []
                    except Exception as exc:
                        log_utils.log('[Hybrid external] %s: %s' % (futures[f], type(exc).__name__), log_utils.LOGWARNING)
                self.sources=[row for origin in origins for row in received.get(origin,self._bridge_partial.get(origin,[]))]
                if self.sources and first_result_at is None:first_result_at=time.monotonic()
                summary = format_source_summary(self.sources)
                active = ', '.join(futures[f] for f in futures if f in pending)
                completed = len(futures) - len(pending)
                elapsed = time.monotonic() - started
                progress = min(99, max(int(100 * completed / max(1, len(futures))), int(90 * elapsed / max(1, timeout))))
                detail = 'Rückmeldungen: %d/%d · Suchzeit: %d Sekunden' % (completed, len(futures), elapsed)
                if active:
                    detail += ' · Ausstehend: ' + active
                if limit_after_first and first_result_at is not None:
                    remaining=max(0,after_first_seconds-(time.monotonic()-first_result_at))
                    detail += ' · Nachsuche: noch %d Sekunden' % int(remaining+.999)
                states = list(self._bridge_status.items())
                if states:detail += '[CR]' + ' · '.join('%s: %s' % (o,v) for o,v in states)
                dialog.update(progress, summary + '[CR]' + detail)
                if self.sources and limit_after_first:
                    fast_origins=[o for o in origins if o in ('XSHIP','MOVIESCOUT')]
                    cached_ready=bool(fast_origins) and all(self._bridge_status.get(o,'').startswith('Zwischenspeicher') for o in fast_origins)
                    if time.monotonic()-first_result_at >= after_first_seconds or (elapsed >= 2 and cached_ready):
                        early_results=True
                        break
                if pending: monitor.waitForAbort(.2)
            for f in pending:
                if f.done():
                    try: received[futures[f]]=f.result() or []
                    except Exception: pass
                else:
                    self._record_scraper_stat(futures[f], 'DEFERRED' if early_results else 'TIMEOUT', len(self._bridge_partial.get(futures[f],[])), time.monotonic()-started)
            self.sources=[row for origin in origins for row in received.get(origin,self._bridge_partial.get(origin,[]))]
            if origins:
                dialog.update(100, format_source_summary(self.sources) + '[CR]Suche beendet · Ergebnisse werden gefiltert')
            if not origins:
                control.infoDialog('Keine aktivierten externen Add-ons gefunden.', sound=False, icon='INFO')
            search_completed = True
        finally:
            self._collecting = False
            for f in futures: f.cancel()
            try:
                if self._search_progress is not None:
                    if not search_completed:
                        self._search_progress.finish()
                        self._search_progress = None
                else:
                    dialog.close()
            except Exception:
                pass
            load_timing.record('hybrid','source.search',started,count=len(self.sources))
        received_count = len(self.sources)
        try:
            self.sourcesFilter()
            if self._search_progress is not None and not dialog.iscanceled():
                dialog.update(100, format_source_summary(self.sources)
                              + '[CR]%d gefunden · %d nach Filterung' %
                              (received_count, len(self.sources)))
                # Allow Kodi to render the final count before switching windows.
                monitor.waitForAbort(0.15)
            if self._search_progress is not None and dialog.iscanceled():
                self.sources = []
            return self.sources
        finally:
            if self._search_progress is not None:
                self._search_progress.finish()
                self._search_progress = None

    def _getSource(self, origin, meta, deadline, cancelled):
        if cancelled(): return []
        started = time.monotonic()
        self._record_scraper_stat(origin,'RUNNING',0,0)
        try:
            def status(operation,count,rows=None):
                labels={'sources':'Quellensuche','direct_sources':'Direkte Anbietersuche','search_directory':'Inhaltssuche','hoster_directory':'Hoster prüfen','listing_directory':'Staffel/Folgen prüfen','cache':'Zwischenspeicher','pending':'Abfrage läuft bereits'}
                text=labels.get(operation,'Suche')
                if count:text+=' · %d Treffer' % count
                self._bridge_status[origin]=text
                if rows is not None and operation == 'direct_sources':
                    self._bridge_partial[origin]=external_sources.normalized_direct(origin,rows)
                elif rows is not None and origin == 'XSTREAM' and operation == 'hoster_directory':
                    current=self._bridge_partial.get(origin,[])
                    merged={item['url']:item for item in current+external_sources.normalized_xstream_hosters(rows)}
                    self._bridge_partial[origin]=list(merged.values())
            found = external_sources.search(origin, meta, cancelled, max(1,deadline-time.monotonic()-2),status=status)
            if cancelled(): return []
            unique = {}
            for row in found:
                key=(row.get('provider'),row.get('source'),row.get('url'))
                unique.setdefault(key,row)
            result=list(unique.values())
            self._record_scraper_stat(origin,'OK' if result else 'DEFERRED' if self._bridge_status.get(origin,'').startswith('Abfrage läuft bereits') else 'EMPTY',len(result),time.monotonic()-started)
            log_utils.log('[Hybrid external] %s: %d Quellen' % (origin,len(result)), log_utils.LOGINFO)
            return result
        except Exception as exc:
            self._record_scraper_stat(origin,'ERROR',0,time.monotonic()-started,type(exc).__name__)
            log_utils.log('[Hybrid external] %s: %s' % (origin,type(exc).__name__), log_utils.LOGWARNING)
            return []


    def _record_scraper_stat(self, provider, status, count, duration, error=''):
        if status != 'RUNNING':
            load_timing.record('hybrid','source.provider',time.monotonic()-float(duration or 0),
                               provider=str(provider),status=status,count=int(count or 0))
        stat = {
            'provider': str(provider),
            'status': str(status),
            'count': int(count or 0),
            'duration_seconds': round(float(duration or 0), 3),
            'error': str(error or '')[:1000],
            'timestamp': time.strftime('%Y-%m-%d %H:%M:%S')
        }
        with self.scraper_stats_lock:
            # Ein später TIMEOUT-Eintrag darf ein bereits abgeschlossenes Ergebnis nicht überschreiben.
            old = self.scraper_stats.get(str(provider))
            if old and status == 'TIMEOUT' and old.get('status') != 'RUNNING':
                return
            self.scraper_stats[str(provider)] = stat

    def _write_scraper_report(self, title, year, season, episode, total_duration):
        # Diagnose-Datei und Vollprotokoll wurden aus der Produktionsversion entfernt.
        return

    def sourcesFilter(self):
        # # only german
        _de = ('de', 'deu', 'ger', 'deutsch', 'german', 'german dub', 'ger-sub')
        allow_unknown = control.getSetting('external.unknown.language') != 'false'
        self.sources = [i for i in self.sources if i.get('language','').strip().lower() in _de or (allow_unknown and not i.get('language'))]
        if not self.sources:
            return
        quality = (('0' if control.getSetting('mscout.autoplay.allow4k') != 'false'
                    else control.getSetting('hosts.quality'))
                   if getattr(self, '_autoplay_active', False)
                   else control.getSetting('hosts.quality'))
        if quality == '': quality = '0'
        for i in range(len(self.sources)):
            q = self.sources[i]['quality']
            if q.lower() == 'hd': self.sources[i].update({'quality': '720p'})

        random.shuffle(self.sources)
        #self.sources = sorted(self.sources, key=lambda k: k['prioHoster'], reverse=False)

        filter = []
        if quality in ['0']: filter += [i for i in self.sources if i['quality'] == '4K']
        if quality in ['0', '1']: filter += [i for i in self.sources if i['quality'] == '1440p']
        if quality in ['0', '1', '2']: filter += [i for i in self.sources if i['quality'] == '1080p']
        if quality in ['0', '1', '2', '3']: filter += [i for i in self.sources if i['quality'] == '720p']
        #filter += [i for i in self.sources if i['quality'] in ['SD', 'SCR', 'CAM']]
        filter += [i for i in self.sources if i['quality'] not in ['4K', '4k', '1440p', '1080p', '720p']]
        self.sources = filter

        # Deduplizieren: nur 1 Quelle pro (provider, hoster, quality, info) behalten
        # Scraper liefern oft mehrere CDN-Mirrors fuer den gleichen Hoster
        if control.getSetting('deduped') == 'true':
            seen_keys = set()
            deduped = []
            for s in self.sources:
                key = (s.get('addon_origin', ''), s.get('provider', ''), s.get('source', ''), s.get('quality', ''), s.get('info', ''))
                if key not in seen_keys:
                    seen_keys.add(key)
                    deduped.append(s)
            self.sources = deduped
        # Hybrid: keep all valid provider results, even if a remote media probe
        # times out or returns HTTP 403. Kodi resolves the URL fresh on click.
        probe_mode = control.getSetting('hybrid.probe.mode') or '0'
        total_sources = len(self.sources)
        if probe_mode == '1' and total_sources:
            from concurrent.futures import wait, FIRST_COMPLETED
            selected = list(self.sources[:8])
            from resources.lib.source_progress import SourceProgress, format_source_summary
            dialog = (self._autoplay_progress if getattr(self,'_autoplay_active',False)
                      else getattr(self, '_search_progress', None)
                      or SourceProgress(json.loads(self.sysmeta)))
            dialog.create(control.addonInfo('name'), format_source_summary(self.sources)+'[CR]Ermittle Auflösung und Bitrate …')
            pool = SearchExecutor(max_workers=2)
            pending = set(pool.submit(self._get_resolution, src) for src in selected)
            deadline = time.monotonic() + 4.0
            try:
                while pending and time.monotonic() < deadline:
                    if control.abortRequested:
                        break
                    try:
                        if dialog.iscanceled():
                            self.sources = []
                            return
                    except Exception:
                        pass
                    finished, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                    for future in finished:
                        try:
                            future.result()
                        except Exception:
                            pass
                    dialog.update(int(100 * (len(selected) - len(pending)) / len(selected)),
                                  format_source_summary(self.sources)+'[CR]Medienprüfung: %d/%d' % (len(selected)-len(pending),len(selected)))
            finally:
                for future in pending:
                    future.cancel()
                pool.shutdown(wait=False)
                try:
                    dialog.close()
                except Exception:
                    pass
        # Probe metadata is optional. No sources are dropped if a video CDN
        # denies the preliminary request (403), lacks bitrate or is too slow.
        self.sources.sort(key=lambda k: (
            (k.get('_probe') or {}).get('height', 0),
            (k.get('_probe') or {}).get('width', 0),
        ), reverse=True)
        try:
            sort_type = int(control.getSetting('hosts.sort') or 0)
        except (TypeError, ValueError):
            sort_type = 0
        if getattr(self, '_autoplay_active', False):
            sort_type = 0  # Autoplay ranks quality later, across BOTH engines.
        if sort_type == 1:
            self.sources.sort(key=lambda k: k.get('provider', ''))
        elif sort_type == 2:
            self.sources.sort(key=lambda k: int(k.get('priority', 100)))
        elif sort_type == 3:
            self.sources.sort(key=lambda k: int(k.get('prioHoster', 100)))

        if control.getSetting('hosts.limit') == 'true':
            try:
                from resources.lib.quality_policy import order_sources
                self.sources = order_sources(self.sources, '0')[:max(1,int(control.getSetting('hosts.limit.num') or 15))]
            except (TypeError, ValueError):
                pass
        for idx, source in enumerate(self.sources):
            source['label'] = self._build_label(idx, source)
        return self.sources


    def _get_resolution(self, source):
        # # _getmediainfo
        import time
        from resources.lib import mediainfo
        class _NullDialog:
            def update(self, *a, **kw): pass
            def iscanceled(self): return False
            def close(self): pass

        try:
            if not str(source.get('url') or '').lower().startswith(('http://', 'https://')) or not source.get('direct'):
                return
            source_name = source.get('source')
            provider = source.get('provider')
            quality = source.get('quality', '')
            prioHoster = source.get('prioHoster')
            info = source.get('info', '')
            #if provider == 'kinokiste':
            #    import pydevd
            #    pydevd.settrace('localhost', port=12345, stdoutToServer=True, stderrToServer=True)

            resolution = 0
            if quality == '720p': resolution = 1
            elif quality == '1080p': resolution = 2
            info_str = mediainfo.getMediaInfo(source['url'], _NullDialog(), time.time() + 5)
            probe = self._parse_probe_info(info_str)
            if probe:   #  and probe.get('file_size_gb'):
                if not probe.get('height') or not probe['height'] > 0:
                    probe.setdefault('width', resolution)
                    probe.setdefault('height', resolution)

            elif 'Keine Auflösungsinfo' in info_str or 'Stream-Typ konnte nicht erkannt werden' in info_str:
                probe = {}
                probe.setdefault('width', resolution)
                probe.setdefault('height', resolution)
                if prioHoster != 999:
                    info =  source.get('info', '')+ '| ' +'Keine Auflösung'
            else:
                log_utils.log('[BG-Probe] Keine MediaInfo: %s / %s' % (provider, source_name), log_utils.LOGWARNING)
                return
            source.update({'info': info})
        except:
            return
        source.update({'_probe': probe})
        return source


    @staticmethod
    def _build_label(idx, item):
        """Baut Label fuer eine Source — einzige Methode fuer Foreground, BG-Probe und Cache."""
        p = item.get('provider', '?')
        s = item.get('source', '?') # .split('.', 1)[0] # Hoster vollständig anzeigen !!!
        q = item.get('quality', 'SD')
        l = item.get('language', '')
        lang_tag = ''
        _de = ('de', 'deu', 'ger', 'deutsch', 'german', 'german dub', 'ger-sub')
        if l and l.strip().lower() not in _de: lang_tag = l.strip().upper()

        probe = item.get('_probe')

        if probe and probe.get('height') and probe['height'] > 5:   # kasi 0-5 für 720p und so
            # Probe-Daten: echte Aufloesung/Bitrate
            q_display = '%d x %d' % (probe.get('width', 0), probe['height'])
            parts = [_bold(q_display)]
            if probe.get('bitrate'): parts.append(probe['bitrate'])
            # Audio
            has_audio = probe.get('has_audio', True)
            audio = probe.get('audio_lang', '')
            # if not has_audio: # kasi
            #     parts.append('[KEIN AUDIO]')
            if audio and 'DE' not in audio.upper():
                parts.append('[%s]' % audio)
            # Sprache: erst language-Feld, dann Fallback auf info-Feld
            if not lang_tag:
                src_info = item.get('info', '')
                if src_info:
                    lang_part = src_info.rsplit('|', 1)[-1].strip().lower()
                    if lang_part and lang_part not in _de:
                        lang_tag = lang_part.upper()
            if lang_tag:
                parts.append('[%s]' % lang_tag)
            label = '%02d | %s | %s | %s' % (idx+1, _bold(p.upper()), s.upper(), ' | '.join(parts))
        else:
            # Keine Probe: deklarierte Qualitaet + info
            try: f = (' | '.join(['[I]%s [/I]' % info.strip() for info in item.get('info', '').split('|')]))
            except: f = ''
            label = '%02d | %s | ' % (idx+1, _bold(p))
            if q == 'UNKNOWN': label += '%s | UNGEPRÜFT' % s
            elif q in ('4K', '1440p', '1080p', '720p'): label += '%s | %s' % (s, _bold('[I]%s [/I]' % q))
            elif 'x' in q: label += '%s | %s' % (s, _bold('[I]%s [/I]' % q))
            else:  label += '%s' % s
            if f: label += ' | %s' % f
            if lang_tag: label += ' | %s' % lang_tag
            label = label.replace('| 0 |', '|').replace(' | [I]0 [/I]', '')
            label = re.sub(r'\[I\]\s+\[/I\]', ' ', label)
            label = re.sub(r'\|\s+\|', '|', label)
            label = re.sub(r'\|(?:\s+|)$', '', label)
            label = label.upper()

        if item.get('addon_origin') and not item.get('language'):
            label += ' | SPRACHE OFFEN'
        if item.get('prioHoster', 0) >= 999:
            label += ' | [COLOR red]CAPTCHA[/COLOR]'
        return label


    @staticmethod
    def _parse_probe_info(info_str):
        """Parst getMediaInfo()-Ergebnis in strukturierte Daten."""
        result = {}
        if not info_str:
            return result
        for line in info_str.split('\n'):
            if 'sung:' in line:  # Auflösung / Aufloesung
                m = re.search(r'(\d+)x(\d+)', line)
                if m:
                    result['width'] = int(m.group(1))
                    result['height'] = int(m.group(2))
            elif 'Video-Codec:' in line:
                result['video_codec'] = line.split(':', 1)[1].strip()
            elif 'Bitrate:' in line:
                result['bitrate'] = line.split(':', 1)[1].strip()
            elif 'Dauer:' in line:
                # "Dauer:  1:32:45" oder "Dauer:  45:30 (geschätzt)"
                m = re.search(r'(\d+:\d{2}(?::\d{2})?)', line)
                if m:
                    result['duration'] = m.group(1)
            elif 'Dateigr' in line:  # Dateigröße / Dateigroesse
                m = re.search(r'([\d.]+)\s*(GB|MB)', line)
                if m:
                    val = float(m.group(1))
                    if m.group(2) == 'MB':
                        val /= 1024.0
                    result['file_size_gb'] = val
            elif 'Audio:' in line:
                audio = line.split(':', 1)[1].strip()
                if '!! Kein Audio' in audio:
                    result['has_audio'] = False
                else:
                    result['has_audio'] = True
                    # Sprache extrahieren (z.B. "AAC, Stereo -- Deutsch" -> "DE")
                    # Multi-Track: alle Sprachen sammeln (z.B. "DE/EN")
                    # Manche Streams nutzen englische Sprachnamen (German statt Deutsch)
                    _LANG_NORMALIZE = {
                        'GE': 'DE', 'SP': 'ES', 'JA': 'JA', 'CH': 'ZH',
                        'DU': 'NL', 'CZ': 'CS', 'GR': 'EL',
                    }
                    if ' -- ' in audio:
                        lang_part = audio.split(' -- ', 1)[1].strip()
                        lang_code = lang_part[:2].upper()
                        lang_code = _LANG_NORMALIZE.get(lang_code, lang_code)
                        if 'audio_lang' in result:
                            if lang_code not in result['audio_lang']:
                                result['audio_lang'] += '/%s' % lang_code
                        else:
                            result['audio_lang'] = lang_code
                    else:
                        result['audio_codec'] = audio
        return result




    def sourcesResolve(self, item, info=False):
        if self._cancelled.is_set(): return None
        self.url = None
        try:
            from urllib.parse import urlsplit
            url = external_sources.resolve(item, self._cancelled.is_set)
            if self._cancelled.is_set() or not isinstance(url,str): return None
            if not external_sources.belongs(item.get('addon_origin'),url):
                if urlsplit(url.split('|',1)[0]).scheme not in ('http','https','file','special','smb','nfs'):
                    return None
            if not info:
                from resources.lib.stream_validation import available
                if not available(url) or self._cancelled.is_set():return None
            self.url = url
            log_utils.log('[HybridPlayback] Addon=%s Provider=%s Hoster=%s' % (
                item.get('addon_origin',''),item.get('provider',''),item.get('source','')),log_utils.LOGINFO)
            return url
        except Exception as exc:
            log_utils.log('[Hybrid external] Auflösung: '+type(exc).__name__, log_utils.LOGWARNING)
            if info: self.errorForSources()
            return None


    def _finish_manual_progress(self):
        dialog = getattr(self, '_manual_progress', None)
        self._manual_progress = None
        if dialog is not None:
            try:
                dialog.close()
            except Exception:
                pass

    def _manual_start_cancelled(self):
        dialog = getattr(self, '_manual_progress', None)
        return self._cancelled.is_set() or (dialog is not None and dialog.iscanceled())

    def _dismiss_failed_start(self):
        """Only dismiss Kodi's OK error during our confirmed failed start."""
        monitor=xbmc.Monitor()
        for _ in range(5):
            if xbmc.getCondVisibility('Window.IsActive(okdialog)'):
                control.execute('Dialog.Close(okdialog,true)')
            if monitor.waitForAbort(.1):break

    def _play_manual_sources(self,items,title,meta,custom=True):
        from resources.lib.player import player
        try:metadata=json.loads(meta) if isinstance(meta,str) else dict(meta)
        except (ValueError,TypeError):metadata={}
        selected=0
        while not self._cancelled.is_set():
            if custom:
                try:
                    from resources.lib.source_list_window import choose_source
                    selected=choose_source(items,metadata,start_at=selected)
                except Exception as exc:
                    log_utils.log('Quellenliste: '+type(exc).__name__,log_utils.LOGWARNING)
                    selected=control.selectDialog([row['label'] for row in items])
            else:selected=control.selectDialog([row['label'] for row in items])
            if selected<0:return
            url=self.sourcesDialog(items,start_at=selected)
            if url=='close://' or self._cancelled.is_set():return
            if url:
                current=player()
                current.run(title,url,dict(metadata),direct=True,
                            cancel_start=self._manual_start_cancelled,
                            startup_finished=self._finish_manual_progress)
                if current._ever_started or current._user_stopped:return
                self._dismiss_failed_start()
            self._finish_manual_progress()
            control.infoDialog('Quelle nicht verfügbar. Bitte eine andere wählen.',sound=False,icon='INFO')
            # Keep the existing list and selected position; never scrape again
            # or silently choose another source in manual mode.

    def sourcesDialog(self, items, start_at=None):
        if start_at is None:
            select = control.selectDialog([i['label'] for i in items])
        else:
            select = int(start_at)
        if select < 0 or select >= len(items):
            return 'close://'

        item = items[select]
        from resources.lib.source_progress import SourceProgress, format_source_summary
        try:
            meta = json.loads(getattr(self, 'sysmeta', '{}'))
        except (ValueError, TypeError):
            meta = {}
        dialog = SourceProgress(meta)
        self._manual_progress = dialog
        origin = str(item.get('addon_origin') or item.get('provider') or '')
        host = str(item.get('source') or '')
        quality = str(item.get('quality') or '')
        details = ' · '.join(v for v in (origin, host, quality) if v)
        future = None
        handoff = False
        monitor = xbmc.Monitor()
        try:
            control.idle()
            dialog.create(control.addonInfo('name'), '%d Quellen gefunden · Quelle %d gewählt[CR]%s' % (len(items), select+1, details))
            future = self.resolve_executor.submit(self.sourcesResolve, item)
            started = time.monotonic()
            deadline = started + 30
            while not future.done():
                if self._manual_start_cancelled() or monitor.abortRequested():
                    self._cancelled.set()
                    future.cancel()
                    return 'close://'
                if time.monotonic() >= deadline:
                    self._cancelled.set()
                    future.cancel()
                    return None
                elapsed = time.monotonic() - started
                dialog.update(min(90, int(elapsed * 3)), '%d Quellen gefunden · Quelle %d wird geprüft[CR]%s' % (len(items), select+1, details))
                if monitor.waitForAbort(0.2):
                    self._cancelled.set()
                    future.cancel()
                    return 'close://'
            if self._manual_start_cancelled():
                self._cancelled.set()
                return 'close://'
            resolved_url = future.result()
            if not resolved_url:
                return None
            self.selectedSource = item['label']
            dialog.update(95, '%d Quellen gefunden · Wiedergabe wird gestartet …[CR]%s' % (len(items), details))
            handoff = True
            return resolved_url
        except Exception as exc:
            log_utils.log('Quellenvorbereitung: ' + type(exc).__name__, log_utils.LOGWARNING)
            return None
        finally:
            if not handoff:
                self._finish_manual_progress()


    def autoplay_sources(self,items,title,meta):
        from resources.lib.autoplay_queue import run
        from resources.lib.player import player
        monitor=xbmc.Monitor()
        dialog=getattr(self,'_autoplay_progress',None)
        if dialog is None:
            from resources.lib.source_progress import ContinuousProgress
            dialog=ContinuousProgress(meta)
            self._autoplay_progress=dialog
        opened=[True]
        dialog.create('Hybrid Autoplay','%d Quellen gefunden · Autoplay wird vorbereitet …' % len(items))
        def cancelled():
            check=getattr(dialog,'iscanceled',None)
            return self._cancelled.is_set() or monitor.abortRequested() or (opened[0] and callable(check) and check())
        def report(index,total,status):
            log_utils.log('Autoplay: %s %d/%d' % (status,index,total),log_utils.LOGINFO)
            if status=='resolve':
                dialog.update(int((index-1)*100/max(1,total)),'%d Quellen gefunden · Quelle %d von %d wird geprüft[CR]Autoplay startet mit der besten verfügbaren Qualität' % (total,index,total))
        def resolve(source):
            future=self.resolve_executor.submit(self.sourcesResolve,source)
            deadline=time.monotonic()+30
            while not future.done():
                if cancelled():self._cancelled.set();future.cancel();return None
                if time.monotonic()>=deadline:
                    self._cancelled.set();future.cancel();raise TimeoutError('Resolver deadline')
                if monitor.waitForAbort(0.25):self._cancelled.set();future.cancel();return None
            return future.result()
        def start(url,index):
            dialog.update(95,'Quelle %d von %d · Wiedergabe wird gestartet …' % (index,len(items)))
            current=player()
            current.run(title,url,dict(meta),direct=True,cancel_start=cancelled)
            if current._startup_failed and not current._ever_started and not current._user_stopped:
                self._dismiss_failed_start()
            log_utils.log('Autoplay Player-Status: gestartet=%s, stopp=%s, fehler=%s' % (current._ever_started, current._user_stopped, current._startup_failed), log_utils.LOGINFO)
            return dict(started=current._ever_started,stopped=current._user_stopped,failed=current._startup_failed)
        try:
            result=run(items,resolve,start,cancelled,report)
            log_utils.log('Autoplay beendet: '+result,log_utils.LOGINFO)
            if result=='exhausted':control.infoDialog('Quellen gefunden, aber keine davon konnte gestartet werden.',sound=False,icon='INFO')
            elif result=='timeout':control.infoDialog('Quellenprüfung wegen Zeitüberschreitung beendet. Bitte erneut versuchen.',sound=False,icon='INFO')
            elif result=='player_error':control.infoDialog('Wiedergabe wurde wegen eines Playerfehlers beendet.',sound=False,icon='INFO')
        finally:
            dialog.finish()

    def sourcesDirect(self, items):
        from resources.lib.quality_policy import order_sources
        items = order_sources(items, '0')
        # TODO - OK
        # filter = [i for i in items if i['source'].lower() in self.hostcapDict and i['debrid'] == '']
        # items = [i for i in items if not i in filter]
        # items = [i for i in items if ('autoplay' in i and i['autoplay'] == True) or not 'autoplay' in i]

        u = None

        header = control.addonInfo('name')
        header2 = header.upper()

        try:
            progressDialog = control.progressDialogBG
            progressDialog.create(header, '')
            progressDialog.update(0)
        except:
            pass

        for i in range(len(items)):
            try:
                if getattr(progressDialog,'iscanceled',lambda:False)(): break
                progressDialog.update(int((100 / float(len(items))) * i), str(items[i]['label']))
            except:
                progressDialog.update(int((100 / float(len(items))) * i), str(header2) + str(items[i]['label']))

            try:
                if control.abortRequested: return sys.exit()

                future=self.resolve_executor.submit(self.sourcesResolve,items[i])
                deadline=time.monotonic()+30
                monitor=xbmc.Monitor()
                while not future.done() and time.monotonic()<deadline:
                    if self._cancelled.is_set() or control.abortRequested or getattr(progressDialog,'iscanceled',lambda:False)():
                        self._cancelled.set();future.cancel();break
                    if monitor.waitForAbort(0.25):
                        self._cancelled.set();future.cancel();break
                if self._cancelled.is_set():break
                if not future.done():
                    self._cancelled.set();future.cancel();break
                url=future.result()
                if u == None: u = url
                if not url == None: break
            except:
                pass

        try: progressDialog.close()
        except: pass

        return u

    def errorForSources(self):
        control.idle()
        control.infoDialog("Keine Streams verfügbar oder ausgewählt", sound=False, icon='INFO')
  
    # def getTitle(self, title):
    #     title = utils.normalize(title)
    #     return title

    def getConstants(self):
        self.itemsProperty = '%s.container.items' % control.Addon.getAddonInfo('id')
        self.metaProperty = '%s.container.meta' % control.Addon.getAddonInfo('id')

    def mediaInfo(self, source, dialog=None):
        import xbmcgui
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except: pass
        try:
            item = json.loads(source)[0]
            if item['source'] is None:
                raise Exception()

            import time as _time
            from resources.lib.mediainfo import TOTAL_TIMEOUT
            deadline = _time.time() + TOTAL_TIMEOUT

            if dialog is None:
                dialog = xbmcgui.DialogProgress()
                dialog.create('Medien-Info', 'Löse Stream-URL auf... (%d Sek.)' % TOTAL_TIMEOUT)
                dialog.update(0)

            future = self.resolve_executor.submit(self.sourcesResolve, item)

            # Wait for resolve with responsive cancel (check every 250ms)
            for i in range(120):  # 120 * 250ms = 30s max
                remaining = int(deadline - _time.time())
                if remaining > 0:
                    dialog.update(int(50.0 * i / 120), 'Löse Stream-URL auf... (%d Sek.)' % remaining)
                else:
                    dialog.update(int(50.0 * i / 120), 'Löse Stream-URL auf...')
                try:
                    if dialog.iscanceled():
                        try: dialog.close()
                        except: pass
                        return
                except: pass
                if future.done():
                    break
                control.sleep(0.25)
                # Don't count down while resolver shows interactive dialogs
                if control.condVisibility('Window.IsActive(virtualkeyboard)') or \
                        control.condVisibility('Window.IsActive(yesnoDialog)'):
                    continue

            url = self.url if future.done() else None
            control.execute('Dialog.Close(virtualkeyboard)')
            control.execute('Dialog.Close(yesnoDialog)')

            try:
                if dialog.iscanceled():
                    try: dialog.close()
                    except: pass
                    return
            except: pass

            if url is None:
                try: dialog.close()
                except: pass
                control.infoDialog("Stream-URL konnte nicht aufgelöst werden", sound=False, icon='INFO')
                return

            if url.startswith('plugin://'):
                dialog.close()
                xbmcgui.Dialog().ok('Medien-Info', 'Das Original-Add-on liefert die tatsächliche Stream-URL erst bei der Wiedergabe. Auflösung und Bitrate können vorab nicht geprüft werden.')
                return
            dialog.update(50, 'Analysiere Stream...')

            from resources.lib import mediainfo
            info = mediainfo.getMediaInfo(url, dialog, deadline)

            try: dialog.close()
            except: pass

            if info:
                xbmcgui.Dialog().textviewer('Medien-Info', info)
            else:
                control.infoDialog("Auflösung konnte nicht ermittelt werden", sound=False, icon='INFO')

        except Exception as e:
            try:
                if dialog: dialog.close()
            except: pass
            log_utils.log('mediaInfo Error: %s' % str(e), log_utils.LOGERROR)
            control.infoDialog("Auflösung konnte nicht ermittelt werden", sound=False, icon='INFO')
