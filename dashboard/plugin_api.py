"""Stage untrusted export data separately from the profile. No archive extraction."""
import base64
import hashlib
import http.client
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from hermes_constants import get_hermes_home
from hermes_cli import __version__ as HOST_VERSION
from persistence_assembly import open_persistence, profile_scope


# Only this adapter may use the version-specific SQLite import machinery.
def private_writer():
    if HOST_VERSION != '1.1.1':
        raise RuntimeError('Writer disabled: untested Hermes version')
    from persistence.sqlite.housekeeping._portability import (
        _validate_import_payload, _import_session_row, new_session_id,
    )
    return _validate_import_payload, _import_session_row, new_session_id

MiB = 1024**2
HOME = Path(get_hermes_home()).resolve()
router = APIRouter()


def dump(x):
    return json.dumps(x, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode("utf8", "backslashreplace").decode()


def digest(x):
    return hashlib.sha256(dump(x).encode()).hexdigest()


def epoch(x):
    if not x:
        return None
    if isinstance(x, str) and 'T' in x:
        dt = datetime.fromisoformat(x.replace('Z', '+00:00'))
        if not dt.tzinfo:
            raise ValueError('timezone missing')
        return dt.timestamp()
    v = float(x)
    if not math.isfinite(v) or not 0 < v < 32503680000:
        raise ValueError('invalid date')
    return v


def records(path):
    total = 0
    with zipfile.ZipFile(path) as z:
        if len(z.infolist()) > 100000:
            raise ValueError('too many entries')
        for f in z.infolist():
            p = PurePosixPath(f.filename.replace('\\', '/'))
            if p.is_absolute() or '..' in p.parts or ':' in str(p)[:2]:
                raise ValueError('unsafe entry')
            if '__MACOSX' in p.parts or p.name.startswith('._') or p.suffix.lower() != '.json':
                continue
            official = re.fullmatch(r'conversations(?:[-_]\d+)?\.json',p.name,re.I)
            if not official and len(p.parts)==1 and not p.name.startswith('chatgpt-export'):
                continue
            total += f.file_size
            if total > 768*MiB or f.file_size > 384*MiB or f.flag_bits & 1:
                raise ValueError('unsupported archive size or encryption')
            obj = json.loads(z.read(f))
            if isinstance(obj, dict) and 'conversations' in obj:
                rows = obj['conversations']
            elif isinstance(obj, dict) and 'mapping' in obj:
                rows = [obj]
            elif official:
                rows = obj
            else:
                continue
            if not isinstance(rows,list):
                raise ValueError('expected conversations list')
            for row in rows:
                c = row.get('conversation') or row
                if 'mapping' in c:
                    yield 'chatgpt', str(c.get('conversation_id') or c.get('id') or row.get('id') or ''), c
                elif 'chat_messages' in c:
                    yield 'claude', str(c.get('uuid') or ''), c
                else:
                    raise ValueError('unknown format')
            del obj, rows


def render(m, source):
    if source == 'claude':
        role = 'user' if m['sender']=='human' else 'assistant'
        parts = m.get('content') or []
        chunks = [v['text'] if v.get('type')=='text' else '[Historical block] '+dump(v) for v in parts]
        if m.get('text') and m['text'] not in '\n'.join(chunks):
            chunks.insert(0, m['text'])
        for k in ('attachments','files','files_v2'):
            if m.get(k):
                chunks.append('[Historical '+k+'] '+dump(m[k]))
    else:
        role = m['author']['role']
        value = m.get('content') or {}
        parts = value.get('parts') if isinstance(value,dict) else None
        chunks = [x if isinstance(x,str) else dump(x) for x in parts] if parts else [dump(value)]
        meta = m.get('metadata') or {}
        for k in ('attachments','citations','content_references'):
            if meta.get(k):
                chunks.append('[Historical '+k+'] '+dump(meta[k]))
        if role not in ('user','assistant') or meta.get('is_visually_hidden_from_conversation') or m.get('recipient') not in (None,'all'):
            # Keep this text inert: no system role, tool call or tool result objects.
            chunks.insert(0,'[Historical context: '+role+']')
            role = 'assistant'
    return role, ('\n'.join(chunks) or '[Empty message]').encode("utf8", "backslashreplace").decode()


def branches(source, cid, c):
    if source=='claude':
        nodes = {m['uuid']:(m.get('parent_message_uuid'),m) for m in c['chat_messages']}
        main = next(reversed(nodes),None)
    else:
        nodes = {k:(v.get('parent'),v.get('message')) for k,v in c['mapping'].items()}
        main = c.get('current_node')
    leaves = set(nodes)-{p for p,_ in nodes.values()}
    covered = set()
    base = epoch(c.get('create_time') or c.get('created_at'))
    title = (c.get('title') or c.get('name') or 'Untitled').strip() or 'Untitled'
    visits = 0
    for number, leaf in enumerate(sorted(leaves,key=lambda k:(k!=main,k))):
        chain, seen, k = [], set(), leaf
        while k in nodes:
            visits += 1
            if k in seen or visits>150000:
                raise ValueError('invalid branch graph')
            seen.add(k)
            parent,m = nodes[k]
            if m:
                chain.append((k,m))
            k = parent
        covered.update(seen)
        if not chain:
            continue
        messages, stamps, lineage, preamble = [], [], [], []
        stamp = base
        for mid,m in reversed(chain):
            stamp = epoch(m.get('create_time') or m.get('created_at')) or stamp
            if stamp is None:
                raise ValueError('undated thread')
            role,text = render(m,source)
            stamps.append([mid,stamp])
            if source=="chatgpt" and m["author"]["role"] in ("user","assistant") and not (m.get("metadata") or {}).get("is_visually_hidden_from_conversation"):
                lineage.append(digest([m.get("id") or mid, role, m.get("content")]))
            if not messages and source=='chatgpt' and (m['author']['role']=='system' or (m.get('metadata') or {}).get('is_visually_hidden_from_conversation')):
                preamble.append([mid,stamp,text])
                continue
            if not messages and role=='assistant':
                messages.append(dict(role='user',content='[Imported conversation begins with context]',timestamp=stamp))
            if messages and messages[-1]['role']==role:
                messages[-1]['content'] += '\n\n'+text
            else:
                messages.append(dict(role=role,content=text,timestamp=stamp))
        if not messages:
            continue
        key = cid if not number else cid+':branch:'+leaf
        origin = dict(tool=source,foreign_session_id=source+':'+key,
                      original_id=key,leaf=leaf,stamps=stamps,preamble=preamble,fingerprint=digest([messages,preamble]))
        yield dict(lineage=lineage,source=source,title=title+(f' [branch {number}]' if number else ''),
                   started_at=base or messages[0]['timestamp'],ended_at=max(t for _,t in stamps),
                   end_reason='imported',messages=messages,origin=origin)
    if covered!=set(nodes):
        raise ValueError('cycle in graph')


def known(conn):
    table = {}
    for source,raw in conn.execute("select source,origin_json from sessions where source in ('claude','chatgpt') and origin_json is not null"):
        item = (json.loads(raw) or {}).get('imported_from') or {}
        if item.get('foreign_session_id'):
            table[source,item['foreign_session_id']] = item.get('fingerprint')
    return table


def state(table,o):
    key = o['tool'],o['foreign_session_id']
    if key in table:
        return 'existing' if table[key]==o['fingerprint'] else 'changed'
    if (o['tool'],o['original_id']) in table:
        return 'legacy'
    return 'new'


def family(source, cid, c):
    if source=='chatgpt':
        visible = [m for node in c['mapping'].values() if (m:=node.get('message'))
                   and m['author']['role']=='user' and not (m.get('metadata') or {}).get('is_visually_hidden_from_conversation')]
        if visible:
            first = min(visible,key=lambda m:m.get('create_time') or 0)
            if first.get('id') and first.get('create_time'):
                return digest([first['id'],epoch(first['create_time']),first['content']])
    return cid


def candidates(stage, source, group, counts):
    rows = []
    seen = set()
    total = 0
    for cid,body in stage.execute('select cid,body from raw where source=? and family=? order by score desc,cid',(source,group)):
        for row in branches(source,cid,json.loads(body)):
            chain = tuple(row.pop('lineage'))
            if source=='chatgpt' and chain and chain in seen:
                counts['repeat_paths']+=1
                continue
            total += sum(len(m['content']) for m in row['messages'])
            if total>128*MiB:
                raise ValueError('thread too large')
            if chain:
                seen.add(chain)
            rows.append((cid,chain,row))
    primary = rows[0][0] if rows else None
    for cid,chain,row in rows:
        o = row['origin']
        if source=='chatgpt':
            if cid!=primary and chain and any(len(other)>len(chain) and other[:len(chain)]==chain for _,other,_ in rows):
                counts['repeat_paths']+=1
                continue
            o['foreign_session_id'] = source+':'+group+('' if ':branch:' not in o['original_id'] else ':branch:'+o['leaf'])
            if cid!=primary:
                o['hold'] = True
            o['family'] = group
        yield row

def plan(path, stage, table):
    counts = Counter()
    stage.executescript('create table raw(source,cid,score,body,family,primary key(source,cid)); create index families on raw(source,family); create table batch(status,title,body)')
    for source,cid,c in records(path):
        if not cid or len(cid)>200 or ':branch:' in cid:
            raise ValueError('missing or invalid id')
        counts['records']+=1
        score = len(c.get('mapping') or c.get('chat_messages') or [])
        stage.execute('insert into raw values(?,?,?,?,?) on conflict(source,cid) do update set score=excluded.score,body=excluded.body,family=excluded.family where excluded.score>=raw.score',(source,cid,score,dump(c),family(source,cid,c)))
    if not counts['records']:
        raise ValueError('no conversations')
    size = 0
    counts['unique_ids']=stage.execute('select count(*) from raw').fetchone()[0]
    for source,group in stage.execute('select distinct source,family from raw order by source,family'):
        counts[source]+=1
        n = 0
        for row in candidates(stage,source,group,counts):
            status = 'review' if row['origin'].get('hold') else state(table,row['origin'])
            data = dump(row)
            size += len(data.encode())
            if size>2048*MiB or len(data)>32*MiB:
                raise ValueError('expanded history exceeds limit')
            stage.execute('insert into batch values(?,?,?)',(status,row['title'],data))
            counts[status]+=1
            if status!='review':
                n+=1
                counts['messages']+=len(row['messages'])
        counts['empty']+=int(n==0)
        counts['branches']+=max(n-1,0)
    counts['overlap']=counts['records']-counts['claude']-counts['chatgpt']
    stage.commit()
    return dict(counts)


def snapshot(home, directory):
    db = home/'state.db'
    if db.is_symlink() or not db.is_file():
        raise ValueError('not a local profile')
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if directory.resolve()!=directory or directory.stat().st_mode & 0o077:
        raise ValueError('unsafe backup folder')
    target = directory/(time.strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(8)+'.sqlite')
    target.touch(mode=0o600,exist_ok=False)
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(target)) as dest:
        src.backup(dest,pages=2048)
        if dest.execute('pragma quick_check').fetchone()!=('ok',):
            raise ValueError('invalid backup')
    return target


def apply_batch(home, stage):
    validate, insert, mint = private_writer()
    if not stage.execute("select 1 from batch where status='new'").fetchone():
        raise ValueError('no new history')
    backup = snapshot(home,home/'conversation-importer'/'backups')
    scope = profile_scope(home=home)
    with open_persistence(scope,eager=True) as store:
        holder = store._store.holder()
        def write(conn):
            if Path(conn.execute('pragma database_list').fetchone()[2]).resolve()!=home/'state.db':
                raise ValueError('profile mismatch')
            previous = known(conn)
            titles = {r[0] for r in conn.execute('select title from sessions')}
            added = 0
            for body, in stage.execute("select body from batch where status='new'"):
                row = json.loads(body)
                origin = row.pop('origin')
                if state(previous,origin)!='new':
                    raise ValueError('preview expired')
                sid = mint(datetime.fromtimestamp(row['started_at']),hex_len=12)
                row['id'] = sid
                if row['title'] in titles:
                    row['title'] += ' ('+sid[-12:]+')'
                titles.add(row['title'])
                normalized, errors = validate([row])
                if errors:
                    raise ValueError('unsupported Hermes payload: '+errors[0]['error'][:80])
                item = normalized[0]
                insert(holder,conn,item['session'],item['messages'],sid)
                provenance = dump({'imported_from':origin})
                conn.execute('update sessions set origin_json=?,profile_name=? where id=?',(provenance,scope.name,sid))
                check = tuple(conn.execute('select source,title,started_at,origin_json from sessions where id=?',(sid,)).fetchone())
                if check!=(row['source'],row['title'],row['started_at'],provenance):
                    raise ValueError('session verification failed')
                saved = conn.execute('select role,timestamp,content from messages where session_id=? order by id',(sid,))
                for actual, expected in zip(saved,row['messages'],strict=True):
                    if tuple(actual)!=(expected['role'],expected['timestamp'],expected['content']):
                        raise ValueError('message verification failed')
                previous[origin['tool'],origin['foreign_session_id']] = origin['fingerprint']
                added+=1
            return added
        return dict(added=holder._execute_write(write),backup=backup.name)


# Explicit opt-in only. A local memory server may itself call external providers.
def retain(stage, receipt):
    accepted = 0
    with receipt.open('x',encoding='utf8') as log:
        for body, in stage.execute("select body from batch where status='new'"):
            row = json.loads(body)
            origin = row['origin']
            doc = 'history-'+digest([origin['tool'],origin['foreign_session_id']])
            text = '\n\n'.join(m['role']+': '+m['content'] for m in row['messages'])
            item = dict(document_id=doc,content=text,update_mode='replace',
                        tags=['source:'+origin['tool']],timestamp=datetime.fromtimestamp(row['started_at'],timezone.utc).isoformat())
            client = http.client.HTTPConnection('127.0.0.1',8888,timeout=60)
            try:
                client.request('POST','/v1/default/banks/hermes/memories',dump({'items':[item],'async':True}).encode(),{'Content-Type':'application/json'})
                response = client.getresponse()
                result = json.loads(response.read(MiB))
                if response.status!=200 or not result.get('success') or not result.get('operation_id'):
                    raise ValueError('submission not confirmed')
                log.write(dump(dict(document=doc,operation=result['operation_id']))+'\n')
                log.flush()
                accepted+=1
            finally:
                client.close()
    return accepted


lock = threading.RLock()
jobs = {}


def sweep():
    with lock:
        for key,job in list(jobs.items()):
            if job['state'] not in ('scanning','writing') and time.monotonic()-job['last']>3600:
                jobs.pop(key)['dir'].cleanup()
        if jobs:
            timer = threading.Timer(3601,sweep)
            timer.daemon = True
            timer.start()


def work(j, commit, memory):
    try:
        with closing(sqlite3.connect(j['path']/'plan.sqlite')) as stage:
            if not commit:
                with closing(sqlite3.connect((HOME/'state.db').as_uri()+'?mode=ro',uri=True)) as db:
                    table = known(db)
                counts = plan(j['path']/'upload',stage,table)
                j.update(counts=counts,approval=secrets.token_hex(16),state='ready')
            else:
                result = apply_batch(HOME,stage)
                if memory:
                    try:
                        result['submitted'] = retain(stage,HOME/'conversation-importer'/'backups'/(result['backup']+'.receipts'))
                    except Exception:
                        result['memory_error'] = True
                j.update(result=result,state='done')
    except Exception:
        j.update(state='check' if commit else 'invalid')
    finally:
        j['last'] = time.monotonic()


def result(data):
    return JSONResponse(data,headers={'Cache-Control':'private, no-store'})


@router.post('/batch')
def batch(body: dict):
    if Path(get_hermes_home()).resolve()!=HOME:
        raise HTTPException(403)
    op = body.get('action')
    with lock:
        if op=='start':
            size = body.get('size')
            if 'label' in body or type(size)!=int or not 0<size<=4096*MiB:
                raise HTTPException(400)
            if len(jobs)>=3:
                raise HTTPException(429)
            directory = tempfile.TemporaryDirectory(prefix='history-')
            key = secrets.token_hex(24)
            first = not jobs
            jobs[key] = dict(dir=directory,path=Path(directory.name),size=size,offset=0,state='upload',last=time.monotonic())
            if first:
                sweep()
            return result(dict(key=key))
        j = jobs.get(str(body.get('key')))
        if not j:
            raise HTTPException(404)
        j['last'] = time.monotonic()
        phase = j['state']
        if op=='discard' and phase not in ('scanning','writing'):
            jobs.pop(body['key'])['dir'].cleanup()
            return result(dict(discarded=True))
        if op=='chunk' and phase=='upload':
            try:
                data = base64.b64decode(body['data'],validate=True)
            except (KeyError,ValueError,TypeError):
                raise HTTPException(400) from None
            if not 0<len(data)<=512*1024 or body.get('offset')!=j['offset'] or j['offset']+len(data)>j['size']:
                raise HTTPException(409)
            with (j['path']/'upload').open('ab') as file:
                file.write(data)
            j['offset']+=len(data)
            return result(dict(offset=j['offset']))
        if op in ('preview','commit'):
            commit = op=='commit'
            memory = body.get('memory') is True
            if commit:
                if HOST_VERSION!='1.1.1':
                    raise HTTPException(409)
                if phase!='ready' or body.get('approval')!=j['approval'] or not j['counts'].get('new') or body.get('confirm')!='IMPORT':
                    raise HTTPException(409)
                if memory and body.get('retain')!='SEND':
                    raise HTTPException(409)
            elif phase!='upload' or j['offset']!=j['size']:
                raise HTTPException(409)
            if any(v['state'] in ('scanning','writing') for v in jobs.values()):
                raise HTTPException(409)
            j['state'] = 'writing' if commit else 'scanning'
            threading.Thread(target=work,args=(j,commit,memory),daemon=True).start()
            return result(dict(started=True))
        if op=='status':
            info = {k:j[k] for k in ('state','counts','result') if k in j}
            if phase=='ready':
                page = body.get('page',0)
                if type(page)!=int or not 0<=page<=100000:
                    raise HTTPException(400)
                info['approval'] = j['approval']
                info['can_write'] = HOST_VERSION=='1.1.1'
                with closing(sqlite3.connect(j['path']/'plan.sqlite')) as db:
                    rows = db.execute('select status,substr(title,1,140),json_extract(body,\'$.source\'),json_extract(body,\'$.started_at\') from batch order by rowid limit 21 offset ?', (page*20,)).fetchall()
                    info.update(rows=rows[:20],more=len(rows)>20)
            return result(info)
        raise HTTPException(409)
