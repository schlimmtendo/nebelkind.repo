"""Read-only inventory of provider files owned by installed add-ons."""
import hashlib
import json
import os
from pathlib import Path

ADDONS = {'XSHIP':'plugin.video.xship', 'MOVIESCOUT':'plugin.video.moviescout'}


def inventory(origin, path, profile):
    root = Path(profile) / 'remote_cache' if origin == 'MOVIESCOUT' else Path(path)
    folder = root / ('scrapers' if origin != 'XSTREAM' else 'sites')
    records = []
    if folder.is_dir():
        for file in sorted(folder.rglob('*.py')):
            if file.stem.startswith('_'):
                continue
            try:
                stat = file.stat()
                records.append((str(file.relative_to(root)), stat.st_size, stat.st_mtime_ns))
            except OSError:
                continue
    if origin == 'MOVIESCOUT' and folder.is_dir():
        for file in sorted(folder.glob('*.json')):
            stat=file.stat()
            records.append((str(file.relative_to(root)),stat.st_size,stat.st_mtime_ns))
    manifest = root / 'manifest.json'
    if origin == 'MOVIESCOUT' and manifest.is_file():
        stat = manifest.stat()
        records.append(('manifest.json',stat.st_size,stat.st_mtime_ns))
    stamp = hashlib.sha256(json.dumps(records).encode('utf-8')).hexdigest()
    return {'fingerprint':stamp,'files':len(records)}


def refresh_installed():
    """Startup inventory only: no imports, websites, downloads or notifications."""
    import xbmc, xbmcaddon, xbmcvfs
    result = {}
    for origin, ident in ADDONS.items():
        if not xbmc.getCondVisibility('System.HasAddon(%s)' % ident):
            continue
        try:
            addon = xbmcaddon.Addon(ident)
            row = inventory(origin, xbmcvfs.translatePath(addon.getAddonInfo('path')),
                            xbmcvfs.translatePath(addon.getAddonInfo('profile')))
            row['version'] = addon.getAddonInfo('version')
            result[origin] = row
        except (RuntimeError,OSError):
            continue
    profile = Path(xbmcvfs.translatePath(xbmcaddon.Addon('plugin.video.nebelflix.hybrid').getAddonInfo('profile')))
    profile.mkdir(parents=True,exist_ok=True)
    from resources.lib.search_gate import prune
    prune(profile/'external_bridge')
    temporary = profile / 'provider-inventory.tmp'
    temporary.write_text(json.dumps(result,indent=2),encoding='utf-8')
    os.replace(str(temporary),str(profile / 'provider-inventory.json'))
    return result
