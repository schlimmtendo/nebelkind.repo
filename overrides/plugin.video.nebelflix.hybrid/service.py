"""Hybrid startup: no external scrapers or provider settings are managed here."""
import xbmc

if __name__ == '__main__':
    try:
        from resources.lib.provider_registry import refresh_installed
        refresh_installed()
    except Exception as exc:
        xbmc.log('[Hybrid] Provider inventory: '+type(exc).__name__,xbmc.LOGWARNING)
    if not xbmc.getCondVisibility('System.HasAddon(inputstream.adaptive)'):
        xbmc.log('[Hybrid] InputStream Adaptive nicht installiert', xbmc.LOGWARNING)
    try:
        from resources.lib.nebelkind_update_status import run_startup_check
        run_startup_check()
    except Exception:
        pass
