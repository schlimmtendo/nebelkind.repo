"""Short-lived private result cache; contains data, never provider code."""
import hashlib,json,os,time,uuid
from pathlib import Path
TTL=180
MAX_BYTES=20*1024*1024

def key(origin,meta,fingerprint):
    fields={k:meta.get(k) for k in ('tmdb_id','imdb_id','mediatype','season','episode','title','year')}
    return hashlib.sha256(json.dumps([origin,fields,fingerprint],sort_keys=True,default=str).encode('utf-8')).hexdigest()

def read(root,identity,now=None):
    try:
        data=json.loads((Path(root)/(identity+'.json')).read_text(encoding='utf-8'))
        age=(time.time() if now is None else now)-float(data['at'])
        rows=data['rows']
        return rows if 0<=age<TTL and isinstance(rows,list) and rows else None
    except (OSError,ValueError,TypeError,KeyError):return None

def write(root,identity,rows,now=None):
    if not rows:return
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    target=root/(identity+'.json');tmp=root/(identity+'.'+uuid.uuid4().hex+'.tmp')
    try:
        tmp.write_text(json.dumps(dict(at=time.time() if now is None else now,rows=rows),ensure_ascii=False),encoding='utf-8')
        os.replace(tmp,target)
        files=sorted(root.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)
        total=0
        for i,p in enumerate(files):
            total+=p.stat().st_size
            if i>=50 or total>MAX_BYTES:p.unlink()
    finally:
        try:tmp.unlink()
        except FileNotFoundError:pass


def clear(root):
    import re
    root=Path(root)
    if not root.is_dir():return
    raw=root/'raw'
    if raw.is_dir():clear(raw)
    for p in root.iterdir():
        if p.is_file() and re.fullmatch(r'[0-9a-f]{64}\.(?:json|(?:[0-9a-f]{32}\.)?tmp)',p.name):p.unlink()
