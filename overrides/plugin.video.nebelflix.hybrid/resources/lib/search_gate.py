"""One active native search per content/provider key, shared across invokers."""
import json
import os
import time
import uuid
from pathlib import Path

MAX_AGE = 180


def acquire(root, identity):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (identity + '.busy')
    token = uuid.uuid4().hex
    for _ in range(2):
        try:
            with path.open('x', encoding='utf-8') as file:
                json.dump({'token': token, 'pid': os.getpid(), 'at': time.time()}, file)
            return token
        except FileExistsError:
            try:
                row = json.loads(path.read_text(encoding='utf-8'))
                stale = row.get('pid') != os.getpid() or time.time() - float(row['at']) > MAX_AGE
                if stale:
                    path.unlink()
                    continue
            except (OSError, ValueError, TypeError, KeyError):
                # A partially written new claim is protected briefly; crashed
                # writers must not leave the provider blocked forever.
                try:
                    if time.time()-path.stat().st_mtime>5:
                        path.unlink()
                        continue
                except OSError:pass
                return None
            return None
    return None


def release(root, identity, token):
    if not identity or not token:
        return
    path = Path(root) / (identity + '.busy')
    try:
        row = json.loads(path.read_text(encoding='utf-8'))
        if row.get('token') == token:
            path.unlink()
    except (OSError, ValueError, TypeError):
        pass


def mark_started(root,identity,token):
    path=Path(root)/(identity+'.busy')
    try:
        row=json.loads(path.read_text(encoding='utf-8'))
        if row.get('token')==token:
            row['started']=True
            temporary=path.with_name(path.name+'.'+token+'.tmp')
            temporary.write_text(json.dumps(row),encoding='utf-8')
            os.replace(str(temporary),str(path))
    except (OSError,ValueError,TypeError):pass


def release_unstarted(root,identity,token):
    try:
        row=json.loads((Path(root)/(identity+'.busy')).read_text(encoding='utf-8'))
        if not row.get('started'):release(root,identity,token)
    except (OSError,ValueError,TypeError):pass


def prune(root):
    import re
    root=Path(root)
    if not root.is_dir():return
    for path in root.glob('*.busy'):
        if not re.fullmatch(r'[0-9a-f]{64}\.busy',path.name):continue
        try:
            row=json.loads(path.read_text(encoding='utf-8'))
            if row.get('pid')!=os.getpid() or time.time()-float(row['at'])>MAX_AGE:path.unlink()
        except (OSError,ValueError,TypeError,KeyError):
            try:
                if time.time()-path.stat().st_mtime>5:path.unlink()
            except OSError:pass
