"""Small startup check; never decode/download media or cache signed URLs."""
from urllib.request import Request, urlopen
from urllib.parse import parse_qsl, urlsplit
from urllib.error import HTTPError


def available(url, timeout=4):
    """Reject explicit HTTP errors/HTML, leave uncertain transports to Kodi."""
    address, _, options=url.partition('|')
    if urlsplit(address).scheme not in ('http','https'):return True
    headers=dict(parse_qsl(options,keep_blank_values=True))
    headers.setdefault('User-Agent','Kodi/21.0')
    try:
        # GET headers, then immediately close. HEAD is rejected by many CDNs.
        with urlopen(Request(address,headers=headers),timeout=timeout) as response:
            kind=response.headers.get('Content-Type','').split(';',1)[0].strip().lower()
            return kind not in ('text/html','application/xhtml+xml','application/json')
    except HTTPError as exc:
        exc.close()
        return False
    except (OSError,ValueError):
        return True  # A probe timeout/TLS difference is not proof of dead media.
