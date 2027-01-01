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
from agent.context_references import format_reference_value
from hermes_constants import get_hermes_home
from persistence_assembly import open_persistence, open_persistence_reader, profile_scope, store_location
from persistence.conversation.messages import NewMessage, ReplaceMode
from persistence.conversation.sessions import MAX_TITLE_LENGTH, SessionQuery, SessionWindow, sanitize_title
from persistence.housekeeping.maintenance import (
    IMPORT_MAX_MESSAGES_PER_SESSION, IMPORT_MAX_SESSION_BYTES, IMPORT_MAX_SESSIONS,
    IMPORT_MAX_TOTAL_BYTES, IMPORT_MAX_TOTAL_MESSAGES,
)

MiB = 1024**2
HOME = Path(get_hermes_home()).resolve()
SOURCES = ('chatgpt', 'claude', 'codex-cloud')
# Imported sessions get a dated id ending in 24 hex digits derived from the platform and
# the original conversation or branch id. That suffix is the identity; the date is cosmetic.
OWN_ID = re.compile(r'\d{8}_\d{6}_([0-9a-f]{24})')
FILE_ID = re.compile(r'[A-Za-z0-9_-]{4,200}')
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
            if p.name != "codex.json" and not official and len(p.parts)==1 and not p.name.startswith('chatgpt-export'):
                continue
            total += f.file_size
            if total > 768*MiB or f.file_size > 384*MiB or f.flag_bits & 1:
                raise ValueError('unsupported archive size or encryption')
            obj = json.loads(z.read(f))
            if p.name == 'codex.json':
                if not isinstance(obj, list):
                    raise ValueError('invalid Codex export')
                for task in obj:
                    yield 'codex-cloud', str(task.get('id') or ''), task
                continue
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


MARK = re.compile('\ue200(\\w+)\ue202(.*?)\ue201', re.S)
PRIVATE = re.compile('[\ue000-\uf8ff]')
TRACKING = re.compile(r'[?&]utm_source=chatgpt\.com')
FOOTNOTE = re.compile(r'\u3010\d+[\u2020:][^\u3011\n]{0,80}\u3011')
LABELS = {'image_asset_pointer':'[Image]', 'audio_asset_pointer':'[Audio]', 'real_time_user_audio_video_asset_pointer':'[Audio]'}


def fenced(text, language=''):
    fence = '````' if '```' in text else '```'
    return fence+language+'\n'+text.strip('\n')+'\n'+fence


def tidy(text, meta):
    """Turn ChatGPT's inline citation and widget markers into ordinary Markdown links or plain names."""
    text = FOOTNOTE.sub('', text)
    if not PRIVATE.search(text):
        return text
    alts = {}
    for ref in meta.get('content_references') or []:
        if not isinstance(ref, dict):
            continue
        for item in ref.get('items') or []:
            if not isinstance(item, dict):
                continue
            link = ref.get('alt') or (f"([{item.get('attribution') or item.get('title') or 'source'}]({item['url']}))" if item.get('url') else '')
            for r in item.get('refs') or []:
                if isinstance(r, dict):
                    alts.setdefault(f"turn{r.get('turn_index')}{r.get('ref_type')}{r.get('ref_index')}", link)
    def swap(found):
        kind, payload = found.group(1), found.group(2)
        ids = []
        if kind=='entity':
            try:
                return str(json.loads(payload)[1])
            except (ValueError, IndexError, TypeError):
                return ''
        if kind=='cite':
            ids = payload.split('\ue202')
        elif kind=='genui':
            try:
                cited = json.loads(payload).get('citation') or {}
                ids = cited.get('refs') or [cited.get('ref')]
            except (ValueError, AttributeError):
                pass
        return ' '.join(dict.fromkeys(alts[i] for i in ids if alts.get(i)))
    return TRACKING.sub('', PRIVATE.sub('', MARK.sub(swap, text)))


def thinking(blocks):
    lines = []
    for block in blocks or []:
        if isinstance(block, dict):
            lines.extend(str(block[k]).strip() for k in ('summary','content','thinking') if isinstance(block.get(k), str) and block[k].strip())
    return '\n\n'.join(lines)


def hidden(m):
    role = m['author']['role']
    return role not in ('user','assistant') or (m.get('metadata') or {}).get('is_visually_hidden_from_conversation') or m.get('recipient') not in (None,'all')


def searched(meta, limit=100):
    """The web pages a reply's search returned, as a Markdown list for its reasoning."""
    pages = {}
    for group in meta.get('search_result_groups') or []:
        for entry in (group.get('entries') if isinstance(group, dict) else None) or []:
            url = isinstance(entry, dict) and entry.get('url')
            if isinstance(url, str) and url.startswith(('http://','https://')):
                url = TRACKING.sub('', url)
                name = entry.get('title') or entry.get('attribution') or group.get('domain') or url
                pages.setdefault(url, re.sub(r'[\[\]\s]+', ' ', PRIVATE.sub('', str(name))).strip()[:160] or url)
    if not pages:
        return ''
    lines = [f'- [{name}]({url})' for url, name in list(pages.items())[:limit]]
    if len(pages)>limit:
        lines.append(f'- and {len(pages)-limit} more')
    return f"Searched {len(pages)} web page{'s' if len(pages)!=1 else ''}:\n"+'\n'.join(lines)


def context(m):
    """Plain text of a hidden message, for the import manifest."""
    value = m.get('content') or {}
    parts = [p for p in value.get('parts') or [] if isinstance(p, str)]
    parts += [value[k] for k in ('text','user_profile','user_instructions') if isinstance(value.get(k), str)]
    return '\n'.join(parts)


def render(m, source):
    """One export message as (role, readable text, reasoning). Empty text means nothing to show.

    The transcript holds what the person saw: prose, links, code that was run and its output.
    Internal records (search calls, page dumps, memory writes, raw metadata) are left out.
    """
    if source == 'claude':
        role = 'user' if m['sender']=='human' else 'assistant'
        parts = [v for v in m.get('content') or [] if isinstance(v, dict)]
        chunks = [v['text'] for v in parts if v.get('type')=='text' and isinstance(v.get('text'), str) and v['text'].strip()]
        if m.get('text') and m['text'] not in '\n'.join(chunks):
            chunks.insert(0, m['text'])
        for k in ('attachments','files','files_v2'):
            for item in m.get(k) or []:
                name = isinstance(item, dict) and (item.get('file_name') or item.get('name'))
                if name:
                    chunks.append(f'[Attachment: {name}]')
        return role, '\n\n'.join(chunks), thinking(v for v in parts if v.get('type')=='thinking')
    role = m['author']['role']
    value = m.get('content') if isinstance(m.get('content'), dict) else {}
    kind = value.get('content_type')
    meta = m.get('metadata') or {}
    target = m.get('recipient')
    text = value.get('text') if isinstance(value.get('text'), str) else ''
    if kind=='thoughts':
        return 'assistant', '', '\n\n'.join(x for x in (thinking(value.get('thoughts')), searched(meta)) if x)
    if role=='assistant' and target=='python' and text.strip():
        return 'assistant', fenced(text, 'python'), ''
    if role=='assistant' and target=='bio':
        note = ' '.join((text or ''.join(p for p in value.get('parts') or [] if isinstance(p, str))).split())
        return 'assistant', ('> Saved to memory: '+(note if len(note)<=400 else note[:400]+'…')) if note else '', ''
    if role=='assistant' and isinstance(target, str) and target.startswith('dalle'):
        try:
            asked = json.loads(text or ''.join(p for p in value.get('parts') or [] if isinstance(p, str)))
            prompts = [p for p in [asked.get('prompt')]+list(asked.get('prompts') or []) if isinstance(p, str) and p.strip()]
        except (ValueError, AttributeError, TypeError):
            prompts = []
        return 'assistant', '', '\n\n'.join('Image prompt: '+p.strip() for p in prompts)
    if role=='assistant' and target=='canmore.create_textdoc':
        try:
            doc = json.loads(''.join(p for p in value.get('parts') or [] if isinstance(p, str)) or text)
            body = str(doc['content'])
            form = str(doc.get('type') or '')
            return 'assistant', f"**{doc.get('name') or 'Document'}**\n\n"+(fenced(body, form.split('/',1)[1]) if form.startswith('code/') else body), ''
        except (ValueError, KeyError, TypeError):
            return 'assistant', '', ''
    if role=='tool' and kind=='execution_output' and text.strip():
        return 'assistant', fenced(text if len(text)<=20000 else text[:20000]+'\n… (output shortened)'), ''
    chunks = []
    if role=='tool' and kind=='multimodal_text':
        # Generated pictures arrive as tool messages. Keep the picture, not the tool's notes.
        chunks = [LABELS[p['content_type']] for p in value.get('parts') or [] if isinstance(p, dict) and p.get('content_type') in LABELS][:1]
        return 'assistant', '\n\n'.join(chunks), ''
    if hidden(m) or kind not in (None,'text','multimodal_text'):
        return ('assistant' if role!='user' else 'user'), '', (searched(meta) if role=='assistant' else '')
    label = ''
    for part in value.get('parts') or []:
        if isinstance(part, str):
            if part.strip():
                chunks.append(tidy(part, meta))
        elif isinstance(part, dict):
            if part.get('content_type')=='audio_transcription' and isinstance(part.get('text'), str) and part['text'].strip():
                chunks.append(part['text'])
            else:
                label = label or LABELS.get(part.get('content_type'), '')
    if not chunks and (label or meta.get('attachments')):
        chunks.append(label or '[File]')
    return role, '\n\n'.join(chunks).encode("utf8", "backslashreplace").decode(), (searched(meta) if role=='assistant' else '')


def assets(m):
    """File ids a ChatGPT message points at, with the original name when the export has one."""
    found = {}
    def walk(x):
        if isinstance(x, dict):
            pointer = x.get('asset_pointer')
            if isinstance(pointer, str) and '://' in pointer:
                found.setdefault(pointer.split('://', 1)[1], None)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    value = m.get('content')
    walk(value.get('parts') if isinstance(value, dict) else None)
    for a in (m.get('metadata') or {}).get('attachments') or []:
        if isinstance(a, dict) and isinstance(a.get('id'), str):
            found[a['id']] = a.get('name') if isinstance(a.get('name'), str) else found.get(a['id'])
    return [[k, v] for k, v in found.items() if FILE_ID.fullmatch(k)]


# Undocumented Codex format. A UUID version alone is not evidence of a date.
CLOUD_HEX = r'[0-9a-f]{12}8[0-9a-f]{3}[89ab][0-9a-f]{15}'


def cloud_dates(cid, task, turns):
    def supplied(obj):
        for key in ('created_at', 'create_time'):
            try:
                value = epoch(obj.get(key))
                if value and 0 < value <= now:
                    return value
            except (TypeError, ValueError, OverflowError):
                pass

    now = time.time()
    explicit = [supplied(t) for t in turns]
    supplied_start = supplied(task) or explicit[0]
    start = supplied_start
    # Require parent binding, matching roles and a corroborating first turn.
    inferred = []
    if re.fullmatch('task_e_'+CLOUD_HEX, cid):
        candidate = int(cid[7:15], 16)
        prev = candidate
        for turn, date in zip(turns, explicit):
            prefix = cid + ('~usertrn_e_' if turn['role']=='user' else '~assttrn_e_')
            if not re.fullmatch(prefix+CLOUD_HEX, turn['id']):
                break
            when = int(turn['id'][-32:-24], 16)
            if not 1747353600 <= prev <= when <= now or (date and abs(date-when)>60):
                break
            inferred.append(when)
            prev = when
        if (len(inferred)!=len(turns) or inferred[0]-candidate>300
                or (start and (abs(start-candidate)>300 or start>inferred[0]))):
            inferred = []
        if inferred and not start:
            start = candidate
    # A later dated turn is an upper bound, not an explicit creation date.
    if not start:
        start = next((d for d in explicit if d), None)
    source = 'export' if supplied_start else 'inferred' if inferred else 'turn' if start else 'undated'
    stamp = start or now
    dates = []
    for i, value in enumerate(explicit):
        if value and value < stamp:
            raise ValueError('conflicting Codex dates')
        if value:
            stamp, kind = value, 'export'
        elif inferred and inferred[i]>=stamp:
            stamp, kind = inferred[i], 'inferred'
        else:
            kind = 'carried' if start else 'undated'
        dates.append((stamp,kind))
    return start, source, dates


def cloud_task(cid, task):
    turns = task['turns']
    if not isinstance(turns, list):
        raise ValueError('invalid turns')
    if not turns:
        return
    base, source, dates = cloud_dates(cid, task, turns)
    start = base or dates[0][0]
    messages, stamps = [], []
    for turn, (stamp, _) in zip(turns, dates):
        stamps.append([turn['id'],stamp])
        role = turn['role']
        if role not in ('user','assistant') or (not messages and role!='user'):
            raise ValueError('unsupported Cloud role order')
        blocks = turn.get('input_items' if role=='user' else 'output_items') or []
        lines, notes = [], []
        for item in blocks:
            if not isinstance(item, dict):
                continue
            parts = item.get('content')
            if isinstance(parts,list) and item.get('role')==role:
                lines.extend(p['text'] for p in parts if isinstance(p,dict) and isinstance(p.get('text'),str) and p['text'].strip())
            elif item.get('type')=='pr':
                change = item.get('output_diff') if isinstance(item.get('output_diff'), dict) else {}
                head = '**Pull request: '+str(item.get('pr_title') or change.get('commit_message') or 'changes')+'**'
                stats = [f"{change[k]} {label}" for k,label in (('files_modified','files changed'),('lines_added','lines added'),('lines_removed','lines removed')) if isinstance(change.get(k), int)]
                diff = change.get('diff') if isinstance(change.get('diff'), str) else ''
                lines.extend(x for x in (head, str(item.get('pr_message') or '').strip(), ', '.join(stats),
                                         fenced(diff if len(diff)<=60000 else diff[:60000]+'\n… (diff shortened)', 'diff') if diff.strip() else '') if x)
            elif item.get('type')=='partial_repo_snapshot':
                paths = [f['path'] for f in item.get('files') or [] if isinstance(f, dict) and isinstance(f.get('path'), str)]
                if paths:
                    notes.append('Files read:\n'+'\n'.join('- '+p for p in dict.fromkeys(paths)))
        if role=='assistant':
            notes[:0] = [f'{label}: {turn[k]}' for k,label in (('branch','Branch'),('pull_request_status','Pull request status')) if isinstance(turn.get(k), str) and turn[k].strip()]
        text = '\n\n'.join(lines) or '[No text in this turn]'
        if messages and messages[-1]['role']==role:
            messages[-1]['content']+='\n\n'+text
        else:
            messages.append(dict(role=role,timestamp=stamp,content=text))
        if notes:
            messages[-1]['reasoning'] = '\n\n'.join(x for x in (messages[-1].get('reasoning'), *notes) if x)
    origin = dict(tool='codex-cloud',original_id=cid,foreign_session_id='codex-cloud:'+cid,
                  fingerprint=digest([task,'cloud-dates-v1' if source in ('inferred','turn') or any(k=='inferred' for _,k in dates) else 'readable']),
                  date_source=source, turn_sources=[k for _,k in dates], stamps=stamps,undated=not base)
    title = ('' if base else '[Undated] ')+(task.get('title') or 'Codex Cloud task')
    yield dict(source='codex-cloud',title=title,origin=origin,started_at=start,
               ended_at=max(t for _,t in stamps),end_reason='imported',messages=messages,lineage=[],files=[])


def visible(m):
    role = m['author']['role']
    if role not in ('user','assistant') or (m.get('metadata') or {}).get('is_visually_hidden_from_conversation') or m.get('recipient') not in (None,'all'):
        return None
    v = m.get('content') or {}
    text = '\n'.join(p for p in v.get('parts',[]) if isinstance(p,str)) or v.get('text')
    if isinstance(text,str) and text.strip():
        return role,text


def signature(m):
    """Digest of what a reader would see in one ChatGPT message: its text and attached files."""
    role = m['author']['role']
    if role not in ('user','assistant') or (m.get('metadata') or {}).get('is_visually_hidden_from_conversation') or m.get('recipient') not in (None,'all'):
        return None
    fact = visible(m)
    files = sorted(k for k, _ in assets(m))
    if fact or files:
        return digest([role, fact[1] if fact else '', files])


def branches(source, cid, c):
    if source=='codex-cloud':
        yield from cloud_task(cid,c)
        return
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
        messages, stamps, lineage, preamble, files = [], [], [], [], []
        thought = ''
        model = None
        stamp = base
        for mid,m in reversed(chain):
            stamp = epoch(m.get('create_time') or m.get('created_at')) or stamp
            if stamp is None:
                raise ValueError('undated thread')
            role,text,reason = render(m,source)
            stamps.append([mid,stamp])
            slug = source=='chatgpt' and m['author']['role']=='assistant' and (m.get('metadata') or {}).get('model_slug')
            if slug and text and slug!=model and isinstance(slug, str):
                # Noted on the first reply and wherever the model changes, not on every reply.
                reason = '\n\n'.join(x for x in ('Model: '+slug, reason) if x)
                model = slug
            if source=="chatgpt" and m["author"]["role"] in ("user","assistant") and not (m.get("metadata") or {}).get("is_visually_hidden_from_conversation"):
                lineage.append(digest([m.get("id") or mid, role, m.get("content")]))
            if not messages and source=='chatgpt' and (m['author']['role']=='system' or (m.get('metadata') or {}).get('is_visually_hidden_from_conversation')):
                preamble.append([mid,stamp,context(m)])
                continue
            thought = '\n\n'.join(x for x in (thought, reason) if x) if role=='assistant' else ''
            if not text:
                continue
            if not messages and role=='assistant':
                messages.append(dict(role='user',content='[Imported conversation begins with context]',timestamp=stamp))
            if messages and messages[-1]['role']==role:
                messages[-1]['content'] += '\n\n'+text
            else:
                messages.append(dict(role=role,content=text,timestamp=stamp))
            if thought and role=='assistant':
                messages[-1]['reasoning'] = '\n\n'.join(x for x in (messages[-1].get('reasoning'), thought) if x)
                thought = ''
            if source=='chatgpt':
                files.extend([len(messages)-1, k, name] for k, name in assets(m))
        if not messages:
            continue
        key = cid if not number else cid+':branch:'+leaf
        origin = dict(tool=source,foreign_session_id=source+':'+key,
                      original_id=key,leaf=leaf,stamps=stamps,preamble=preamble,fingerprint=digest([messages,preamble]))
        yield dict(lineage=lineage,source=source,title=title+(f' [branch {number}]' if number else ''),
                   started_at=base or messages[0]['timestamp'],ended_at=max(t for _,t in stamps),
                   end_reason='imported',messages=messages,origin=origin,files=files)
    if covered!=set(nodes):
        raise ValueError('cycle in graph')


def suffix(origin):
    return digest([origin['tool'], origin['foreign_session_id']])[:24]


def session_id(origin, started_at):
    return time.strftime('%Y%m%d_%H%M%S', time.gmtime(started_at))+'_'+suffix(origin)


def manifest_file(home):
    return home/'conversation-importer'/'manifest.jsonl'


def manifest(home):
    """Provenance this plugin recorded for its own imports. A torn final line is ignored."""
    path = manifest_file(home)
    if not path.is_file():
        return
    with path.open(encoding='utf8') as lines:
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get('schema')==1:
                yield item


def record(home, entries):
    """Append provenance and flush it to disk. Raises if it cannot be written."""
    if not entries:
        return
    path = manifest_file(home)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError('unsafe manifest')
    fd = os.open(path, os.O_WRONLY|os.O_APPEND|os.O_CREAT, 0o600)
    with os.fdopen(fd, 'a', encoding='utf8') as out:
        for item in entries:
            out.write(dump(dict(schema=1, **item))+'\n')
        out.flush()
        os.fsync(out.fileno())


def latest(item):
    """When the last message of a recorded or planned import was written, or None."""
    try:
        return max(float(t) for _,t in item.get('stamps') or [])
    except (TypeError, ValueError):
        return None


def known(home):
    """What this profile already holds, read through the storage interface.

    Returns (table, own): table maps (platform, foreign id) to the recorded fingerprint and
    session, from Hermes's own origin field or from the manifest; own maps an id suffix
    to every session carrying one of this plugin's ids, which still identifies an import when
    the manifest is missing.
    """
    table, own, present = {}, {}, set()
    if not (home/'state.db').is_file():
        return table, own
    # Every source is listed: Hermes relabels an imported chat with the app it was opened in.
    query = SessionQuery(include_archived=True, include_hidden=True, min_message_count=0)
    with open_persistence_reader(home) as store:
        offset = 0
        while True:
            page = store.sessions.list_sessions(query, SessionWindow(limit=500, offset=offset), compact_rows=True, include_preview=False)
            if not page:
                break
            offset += len(page)
            for entry in page:
                row = entry.session
                present.add(row.session_id)
                item = (row.origin or {}).get('imported_from') or {}
                tool = item.get('tool') if item.get('tool') in SOURCES else row.source
                if item.get('foreign_session_id') and tool in SOURCES:
                    table[tool, item['foreign_session_id']] = dict(fingerprint=item.get('fingerprint'), session=row.session_id, latest=latest(item))
                match = OWN_ID.fullmatch(row.session_id)
                if match:
                    own[match[1]] = row.session_id
    for item in manifest(home):
        if item.get('kind')=='session' and item.get('session') in present:
            table[item['tool'], item['foreign_session_id']] = dict(fingerprint=item.get('fingerprint'), session=item['session'], recorded=True, latest=latest(item), undated=item.get('undated'), title=item.get('title'), date_source=item.get('date_source'))
    return table, own


def state(found, o):
    table, own = found
    hit = table.get((o['tool'], o['foreign_session_id']))
    if hit:
        if o['tool']=='codex-cloud' and hit.get('recorded'):
            if hit.get('undated') and not o.get('undated'):
                return 'changed'
            if not hit.get('undated') and o.get('undated'):
                return 'older'
        if hit['fingerprint']==o['fingerprint']:
            return 'existing'
        # An export older than the copy in Hermes must not roll a conversation back.
        mine, theirs = hit.get('latest'), latest(o)
        return 'older' if mine is not None and theirs is not None and theirs<mine and not o.get('undated') else 'changed'
    if suffix(o) in own:
        return 'unrecorded'
    if (o['tool'], o['original_id']) in table:
        return 'legacy'
    return 'new'


def located(found, o):
    table, own = found
    return (table.get((o['tool'], o['foreign_session_id'])) or {}).get('session') or own.get(suffix(o))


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
    texts = {}
    total = 0
    for cid,body in stage.execute('select cid,body from raw where source=? and family=? order by score desc,cid',(source,group)):
        raw = json.loads(body)
        if source=='chatgpt':
            texts[cid] = {k:v for k,node in raw['mapping'].items()
                          if node.get('message') and (v:=signature(node['message']))}
        for row in branches(source,cid,raw):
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
    covered = set()
    used = set()
    for cid,chain,row in rows:
        o = row['origin']
        if source=='chatgpt':
            if cid!=primary and chain and any(len(other)>len(chain) and other[:len(chain)]==chain for _,other,_ in rows):
                counts['repeat_paths']+=1
                continue
            o['foreign_session_id'] = source+':'+group+('' if ':branch:' not in o['original_id'] else ':branch:'+o['leaf'])
            content = {texts[cid][k] for k,_ in o['stamps'] if k in texts[cid]}
            if cid!=primary:
                key = source+':'+group+':branch:'+o['leaf']
                if key in used:
                    key += ':'+digest(cid)[:12]
                if content-covered:
                    o['foreign_session_id'] = key
                    row['title'] += ' [alternate branch]'
                else:
                    o['hold'] = True
            if not o.get('hold'):
                used.add(o['foreign_session_id'])
                covered.update(content)
            o['family'] = group
        yield row

def fits(row):
    """Hermes's import limits for one session, with room left for file references."""
    payload = {k: row[k] for k in ('source','title','started_at','ended_at','end_reason','messages')}
    return len(row['messages'])<=IMPORT_MAX_MESSAGES_PER_SESSION and len(dump(payload).encode())<=IMPORT_MAX_SESSION_BYTES-256*1024


def archive_files(z):
    """File id -> archive member for attachment files, matched by the id at the start of the name."""
    index = {}
    for member in z.infolist():
        p = PurePosixPath(member.filename.replace('\\', '/'))
        if member.is_dir() or '__MACOSX' in p.parts or p.name.startswith('.') or p.suffix.lower() in ('.json','.html'):
            continue
        match = re.match(r'file[-_][A-Za-z0-9]+', p.name)
        for key in {match[0] if match else None, p.stem}:
            if key and FILE_ID.fullmatch(key):
                index.setdefault(key, member)
    return index


def plan(path, stage, found, report=None):
    report = report or (lambda *a: None)
    counts = Counter()
    span = []
    stage.executescript('create table raw(source,cid,score,body,family,primary key(source,cid)); create index families on raw(source,family); create table batch(status,title,body)')
    for source,cid,c in records(path):
        if not cid or len(cid)>200 or ':branch:' in cid:
            raise ValueError('missing or invalid id')
        counts['records']+=1
        report('read', counts['records'], None)
        score = len(c.get('mapping') or c.get('chat_messages') or c.get('turns') or [])
        stage.execute('insert into raw values(?,?,?,?,?) on conflict(source,cid) do update set score=excluded.score,body=excluded.body,family=excluded.family where excluded.score>=raw.score',(source,cid,score,dump(c),family(source,cid,c)))
    with zipfile.ZipFile(path) as z:
        available = archive_files(z)
        for m in z.infolist():
            if PurePosixPath(m.filename).name=='group_chats.json' and m.file_size<=64*MiB and not m.flag_bits & 1:
                groups = json.loads(z.read(m))
                counts['group_chats'] += len(groups.get('chats') or []) if isinstance(groups, dict) else 0
    if not counts['records']:
        raise ValueError('no conversations')
    size = 0
    wanted = set()
    counts['unique_ids']=stage.execute('select count(*) from raw').fetchone()[0]
    groups = stage.execute('select distinct source,family from raw order by source,family').fetchall()
    for number,(source,group) in enumerate(groups):
        report('compare', number, len(groups))
        counts[source]+=1
        n = 0
        for row in candidates(stage,source,group,counts):
            status = 'duplicate' if row['origin'].get('hold') else state(found,row['origin'])
            if status=='new' and not fits(row):
                status = 'oversized'
            if source=='codex-cloud':
                counts['cloud_'+row['origin']['date_source']] += 1
                counts['undated'] += int(row['origin']['undated'])
                if status=='changed' and found[0][source,row['origin']['foreign_session_id']].get('undated') and not row['origin']['undated']:
                    counts['repairs'] += 1
            data = dump(row)
            size += len(data.encode())
            if size>2048*MiB or len(data)>32*MiB:
                raise ValueError('expanded history exceeds limit')
            stage.execute('insert into batch values(?,?,?)',(status,row['title'],data))
            counts[status]+=1
            if status=='new':
                counts['new_'+source] += 1
                counts['new_branches'] += int(':branch:' in row['origin']['original_id'])
                if not row['origin'].get('undated'):
                    span.append(row['started_at'])
            if status not in ('duplicate','oversized'):
                n+=1
                counts['messages']+=len(row['messages'])
                if status in ('new','unrecorded','existing','changed'):
                    wanted.update(k for _,k,_ in row['files'])
        counts['empty']+=int(n==0)
        counts['branches']+=max(n-1,0)
    counts['overlap']=counts['records']-counts['claude']-counts['chatgpt']-counts['codex-cloud']
    present = wanted & set(available)
    counts.update(files=len(wanted), files_present=len(present), files_missing=len(wanted-present),
                  files_bytes=sum(available[k].file_size for k in present),
                  files_unreferenced=len({m.filename for m in available.values()}-{available[k].filename for k in present}))
    if span:
        counts.update(first=min(span), last=max(span))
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


KINDS = ((b'\x89PNG\r\n\x1a\n','.png'),(b'\xff\xd8\xff','.jpg'),(b'GIF8','.gif'),(b'BM','.bmp'),(b'%PDF','.pdf'),(b'PK\x03\x04','.zip'),(b'OggS','.ogg'),(b'ID3','.mp3'))
# Raster types Hermes serves to its apps as pictures. SVG can carry script and stays a plain file.
PICTURES = {'.png':'.png', '.jpg':'.jpg', '.jpeg':'.jpg', '.gif':'.gif', '.webp':'.webp', '.bmp':'.bmp'}


def sniff(head):
    kind = next((ext for magic,ext in KINDS if head.startswith(magic)), '')
    if not kind and head[:4]==b'RIFF':
        kind = {b'WEBP':'.webp', b'WAVE':'.wav'}.get(head[8:12], '')
    if not kind and head[4:8]==b'ftyp':
        kind = '.mp4'
    return kind


def safe_name(name, key, head):
    """A plain file name for an attachment and whether its bytes are a picture. Never a path, never hidden."""
    kind = sniff(head)
    name = PurePosixPath(str(name or '').replace('\\','/')).name
    name = re.sub(r'[\x00-\x1f\x7f`"\'\\]', '_', name).strip().lstrip('.')[:120] or key+(kind or '.bin')
    picture = kind in PICTURES
    if picture and PICTURES.get(PurePosixPath(name).suffix.lower())!=PICTURES[kind]:
        name += kind
    if not picture and PurePosixPath(name).suffix.lower() in PICTURES:
        name += '.bin'
    return name, picture


def reference(entry, role):
    """The line Hermes's apps read to show a stored file with a message."""
    if entry['picture'] and role=='user':
        return '@image:'+format_reference_value(entry['path'])
    return 'MEDIA:'+entry['path']


def copy_files(home, archive, names, report=None):
    """Copy referenced attachment files out of the export into the profile's media folders.

    Pictures go under ``images/`` and everything else under ``attachments/``, the folders Hermes
    keeps chat media in and serves to its apps. Files are stored once per content hash, so
    branches of one conversation share a copy.
    Returns file id -> {path, name, sha256, size, picture}; ids absent from the archive are left out.
    """
    roots = {True: home/'images'/'conversation-importer', False: home/'attachments'/'conversation-importer'}
    for root in roots.values():
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.resolve()!=root:
            raise ValueError('unsafe media folder')
    root = roots[False]
    copied = {}
    with zipfile.ZipFile(archive) as z:
        available = archive_files(z)
        for number, key in enumerate(sorted(names)):
            if report:
                report('files', number, len(names))
            member = available.get(key)
            if not member or member.flag_bits & 1 or member.file_size>1024*MiB:
                continue
            sha = hashlib.sha256()
            head = b''
            written = 0
            fd, temp = tempfile.mkstemp(prefix='.part-', dir=root)
            try:
                with os.fdopen(fd, 'wb') as out, z.open(member) as data:
                    while chunk := data.read(MiB):
                        written += len(chunk)
                        if written>member.file_size:
                            raise ValueError('attachment larger than declared')
                        head = head or chunk[:16]
                        sha.update(chunk)
                        out.write(chunk)
                name, picture = safe_name(names[key], key, head)
                folder = roots[picture]/sha.hexdigest()[:32]
                folder.mkdir(mode=0o700, exist_ok=True)
                target = folder/name
                if target.is_symlink():
                    raise ValueError('unsafe attachment target')
                if not (target.is_file() and target.stat().st_size==written):
                    os.replace(temp, target)
                    os.chmod(target, 0o600)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
            copied[key] = dict(id=key, path=str(target), name=target.name, sha256=sha.hexdigest(), size=written, picture=picture)
    return copied


def attach(store, sid, planned, files, counts):
    """Add file reference lines to a session that is already in Hermes.

    Only appends lines to the messages that carried the files. A message is touched only if it
    still reads exactly as it was imported, apart from lines this function added earlier.
    Replies can only be rewritten together with the whole transcript, so that happens only when
    the session is otherwise untouched since import; in a session that was continued in Hermes,
    files on replies are left out and counted.
    """
    stored = list(store.messages.read_transcript(sid))
    def ours(row, index):
        if index>=len(planned) or row.role!=planned[index]['role'] or not isinstance(row.content, str):
            return False
        base = planned[index]['content']
        rest = row.content[len(base):]
        return row.content.startswith(base) and all(line.startswith(('@image:','MEDIA:')) for line in rest.split('\n')[1:]) and rest[:1] in ('','\n')
    wanted = {}
    for index, entry in files:
        if index<len(stored) and ours(stored[index], index):
            line = reference(entry, stored[index].role)
            if line not in stored[index].content.split('\n') and line not in wanted.setdefault(index, []):
                wanted[index].append(line)
        else:
            counts['unattached'] += 1
    wanted = {index: lines for index, lines in wanted.items() if lines}
    if not wanted:
        return
    text = lambda index: stored[index].content+''.join('\n'+line for line in wanted.get(index, []))
    replies = [index for index in wanted if stored[index].role!='user']
    untouched = len(stored)==len(planned) and all(ours(row, index) and not row.tool_calls for index, row in enumerate(stored))
    if replies and untouched:
        store.messages.replace_transcript(sid, [NewMessage(role=row.role, content=text(index), timestamp=row.timestamp, reasoning=row.reasoning)
                                                for index, row in enumerate(stored)], ReplaceMode.PRESERVE_EXISTING_ARCHIVE)
        done = set(wanted)
    else:
        done = {index for index in wanted if index not in replies and store.messages.set_user_message_content(sid, stored[index].id, text(index))}
    after = list(store.messages.read_transcript(sid))
    if len(after)!=len(stored) or any((a.role, a.timestamp, a.content)!=(b.role, b.timestamp, text(i) if i in done else b.content)
                                      for i,(a,b) in enumerate(zip(after, stored))):
        raise ValueError('attachment verification failed')
    counts['attached'] += sum(len(wanted[index]) for index in done)
    counts['unattached'] += sum(len(lines) for index, lines in wanted.items() if index not in done)


def repair_cloud(home, store, sid, previous, row, origin, taken):
    """Date-only migration. Hermes has no setter for the session bounds.

    Compare under the same write lock as the update. Never replace messages,
    touch inactive history, or trust a title or a source tag as an identity.
    """
    if (not previous.get('recorded') or not OWN_ID.fullmatch(sid) or not sid.endswith(suffix(origin))
            or not store.sessions.owns_session(sid) or not fits(row)):
        return False
    title = unique_title(store, row['title'], taken, sid[-24:])
    start, end = row['started_at'], row['ended_at']
    with closing(sqlite3.connect((home/'state.db').as_uri()+'?mode=rw', uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute("""SELECT title, started_at, ended_at, message_count FROM sessions
            WHERE id=? AND end_reason='imported' AND tool_call_count=0 AND rewind_count=0
            AND NOT EXISTS (SELECT 1 FROM session_turn_leases WHERE conversation_id=? AND expires_at>?)""",
            (sid,sid,time.time())).fetchone()
        if not old or old[0]!=previous['title'] or not old[0].startswith('[Undated] ') or old[1]!=old[2]:
            return False
        def read():
            return db.execute("""SELECT id,role,content,reasoning,timestamp,tool_calls FROM messages
                WHERE session_id=? AND coalesce(active,1)=1 ORDER BY id""", (sid,)).fetchall()
        stored = read()
        planned = row['messages']
        if (len(stored)!=len(planned) or old[3]!=len(stored) or
                any(m[1:]!=(p['role'],p['content'],p.get('reasoning'),old[1],None) for m,p in zip(stored,planned))):
            return False
        expected = [(m[0], *m[1:4], p['timestamp'], None) for m,p in zip(stored,planned)]
        db.execute('UPDATE sessions SET title=?,started_at=?,ended_at=? WHERE id=?',(title,start,end,sid))
        db.executemany('UPDATE messages SET timestamp=? WHERE id=? AND session_id=?',
                       [(m[4],m[0],sid) for m in expected])
        if read()!=expected or db.execute('SELECT title,started_at,ended_at FROM sessions WHERE id=?',(sid,)).fetchone()!=(title,start,end):
            raise ValueError('Codex repair verification failed')
    row['title'] = title
    return True


def refresh(store, sid, row, files, counts, undated=False):
    """Replace a session imported earlier with the version in this export.

    Only when the Hermes copy is still exactly an import: never reopened, no tool activity and
    no message later than the import's end. A chat continued in Hermes is kept as it is.
    """
    saved = store.sessions.get(sid)
    stored = list(store.messages.read_transcript(sid))
    if (saved is None or saved.end_reason!='imported' or not stored or not fits(row)
            or any(m.tool_calls or m.role not in ('user','assistant') or m.timestamp>saved.ended_at for m in stored)):
        counts['kept'] += 1
        return False
    if undated:
        # The export gives no date, so keep the one the session already has.
        for m in row['messages']:
            m['timestamp'] = saved.started_at
    for index, entry in files:
        row['messages'][index]['content'] += '\n'+reference(entry, row['messages'][index]['role'])
    store.messages.replace_transcript(sid, [NewMessage(role=m['role'], content=m['content'], timestamp=m['timestamp'], reasoning=m.get('reasoning'))
                                            for m in row['messages']], ReplaceMode.PRESERVE_EXISTING_ARCHIVE)
    after = [(m.role, m.timestamp, m.content) for m in store.messages.read_transcript(sid)]
    if after!=[(m['role'], m['timestamp'], m['content']) for m in row['messages']]:
        raise ValueError('update verification failed')
    counts['updated'] += 1
    return True


def unique_title(store, wanted, taken, tail):
    """Hermes keeps titles unique per profile and caps their length. The full title stays in the manifest."""
    def shaped(extra=''):
        text = sanitize_title(re.sub(r'\s+',' ',wanted).strip()[:MAX_TITLE_LENGTH]) or 'Untitled'
        if len(text)+len(extra)>MAX_TITLE_LENGTH or len(wanted.strip())>MAX_TITLE_LENGTH:
            text = text[:MAX_TITLE_LENGTH-len(extra)-1].rstrip()+'…'
        return text+extra
    title = shaped()
    for size in (8, 16, 24):
        if title not in taken and store.sessions.get_by_title(title) is None:
            break
        title = shaped(' ('+tail[:size]+')')
    taken.add(title)
    return title


def submit(store, pending, counts):
    """Write one group of sessions through Hermes's importer, then read each one back."""
    try:
        result = store.maintenance.import_sessions([item for item,_ in pending])
        failed = not result.ok
    except Exception:
        failed = True
    if failed:
        if len(pending)>1:
            # Hermes refuses a whole group for one bad entry. Retry singly to isolate it.
            return [entry for one in pending for entry in submit(store,[one],counts)]
        counts['refused'] += 1
        return []
    entries = []
    for item, origin in pending:
        sid = item['id']
        saved = store.sessions.get(sid)
        if sid in result.imported_ids:
            actual = [(m.role, m.timestamp, m.content) for m in store.messages.read_transcript(sid)]
            if (saved is None or (saved.source, saved.title, saved.started_at)!=(item['source'], item['title'], item['started_at'])
                    or actual!=[(m['role'], m['timestamp'], m['content']) for m in item['messages']]):
                raise ValueError('session verification failed')
            counts['added'] += 1
            if origin.get('date_source'):
                counts['cloud_'+origin['date_source']] += 1
        elif saved is None:
            raise ValueError('session missing after import')
        entries.append(dict(kind='session', session=sid, title=origin.pop('title'), started_at=item['started_at'],
                            imported_at=time.time(), **origin))
    return entries


def apply_batch(home, stage, archive=None, report=None, update=False):
    """Import staged sessions. With *archive*, also copy their attachment files into the profile
    and show them with their messages, in new sessions and in sessions imported earlier."""
    wanted = ('new','unrecorded','existing')+(('changed',) if update else ())
    marks = ','.join('?'*len(wanted))
    todo = stage.execute("select count(*) from batch where status in ('new','unrecorded')"+(" or status='changed'" if update else '')).fetchone()[0]
    if not todo and not archive:
        raise ValueError('nothing to import')
    report = report or (lambda *a: None)
    report('backup', 0, None)
    found = known(home)
    counts = Counter()
    names = {}
    if archive:
        for body, in stage.execute(f"select body from batch where status in ({marks})", wanted):
            names.update((k, name) for _,k,name in json.loads(body)['files'])
    backup = snapshot(home,home/'conversation-importer'/'backups') if names or stage.execute("select 1 from batch where status='new'"+(" or status='changed'" if update else '')).fetchone() else None
    copied = copy_files(home, archive, names, report) if names else {}
    filed = {(item.get('session'), entry.get('id')) for item in manifest(home) for entry in item.get('files') or []}
    scope = profile_scope(home=home)
    if Path(store_location(scope)).resolve()!=home/'state.db':
        raise ValueError('profile mismatch')
    with open_persistence(scope,eager=True) as store:
        pending, size, turns, taken = [], 0, 0, set()
        def flush():
            nonlocal pending, size, turns
            record(home, submit(store, pending, counts))
            pending, size, turns = [], 0, 0
        rows = stage.execute(f"select status,body from batch where status in ({marks}) order by rowid", wanted).fetchall()
        for number,(status,body) in enumerate(rows):
            report('sessions', number, len(rows))
            row = json.loads(body)
            origin = row.pop('origin')
            files = [(i, copied[k]) for i,k,_ in row.pop('files') if k in copied]
            row.pop('lineage', None)
            if status=='changed':
                sid = located(found, origin)
                if state(found, origin)!='changed':
                    raise ValueError('preview expired')
                previous = found[0][origin['tool'],origin['foreign_session_id']]
                if origin['tool']=='codex-cloud' and previous.get('undated') and not origin['undated']:
                    if not repair_cloud(home,store,sid,previous,row,origin,taken):
                        counts['repair_skipped'] += 1
                        continue
                    counts['updated'] += 1
                    counts['repaired'] += 1
                elif not refresh(store, sid, row, files, counts, origin.get('undated')):
                    continue
                if origin.get('date_source'):
                    counts['cloud_'+origin['date_source']] += 1
                if origin.get('undated'):
                    row['started_at'] = row['messages'][0]['timestamp']
                    origin['stamps'] = [[k,row['started_at']] for k,_ in origin['stamps']]
                record(home, [dict(kind='session', session=sid, title=row['title'], started_at=row['started_at'],
                                   imported_at=time.time(), files=[entry for _,entry in files], **origin)])
                counts['files'] += len(files)
                continue
            if status!='new':
                sid = located(found, origin)
                if files:
                    attach(store, sid, row['messages'], files, counts)
                extra = [entry for _,entry in files if (sid, entry['id']) not in filed]
                if status=='unrecorded':
                    record(home, [dict(kind='session', session=sid, title=row['title'], started_at=row['started_at'],
                                       imported_at=None, files=extra, **origin)])
                    counts['recorded'] += 1
                elif extra:
                    record(home, [dict(kind='files', session=sid, tool=origin['tool'],
                                       foreign_session_id=origin['foreign_session_id'], files=extra)])
                filed.update((sid, entry['id']) for entry in extra)
                counts['files'] += len(extra)
                continue
            if state(found, origin)!='new':
                raise ValueError('preview expired')
            row['id'] = session_id(origin, row['started_at'])
            origin['title'] = row['title']
            row['title'] = unique_title(store, row['title'], taken, row['id'][-24:])
            plain = dump(row)
            for index, entry in files:
                row['messages'][index]['content'] += '\n'+reference(entry, row['messages'][index]['role'])
            if len(dump(row).encode())>IMPORT_MAX_SESSION_BYTES:
                row = json.loads(plain)
            origin['files'] = [entry for _,entry in files]
            counts['files'] += len(files)
            weight = len(dump(row).encode())
            if pending and (len(pending)>=min(100,IMPORT_MAX_SESSIONS) or size+weight>IMPORT_MAX_TOTAL_BYTES-MiB
                            or turns+len(row['messages'])>IMPORT_MAX_TOTAL_MESSAGES):
                flush()
            pending.append((row, origin))
            size += weight
            turns += len(row['messages'])
        if pending:
            flush()
        report('sessions', len(rows), len(rows))
    return dict(repaired=counts['repaired'], repair_skipped=counts['repair_skipped'],
                **{k:v for k,v in counts.items() if k.startswith('cloud_')}, added=counts['added'], recorded=counts['recorded'], refused=counts['refused'], files=counts['files'],
                attached=counts['attached'], unattached=counts['unattached'], updated=counts['updated'], kept=counts['kept'], files_missing=len(set(names)-set(copied)), backup=backup.name if backup else None)


# Explicit opt-in only. A local memory server may itself call external providers.
def memory_items(stage):
    seen = set()
    for status,body in stage.execute("select status,body from batch where status in ('existing','unrecorded','new') order by status='new',rowid"):
        row = json.loads(body)
        source = row['source']
        if source=='codex-cloud':
            continue
        origin = row['origin']
        cid = origin['original_id'].split(':branch:')[0]
        raw = json.loads(stage.execute('select body from raw where source=? and cid=?',(source,cid)).fetchone()[0])
        nodes = raw['mapping'] if source=='chatgpt' else {m['uuid']:m for m in raw['chat_messages']}
        group = origin.get('family',cid)
        item = None
        for k,t in origin['stamps']:
            if source=='chatgpt':
                m = nodes[k]['message']
                fact = visible(m)
                if not fact:
                    continue
                role,text = fact
            else:
                m = nodes[k]
                role = 'user' if m['sender']=='human' else 'assistant'
                text = m.get('text') or '\n'.join(p.get('text','') for p in m.get('content') or [] if p.get('type')=='text')
                if not text.strip():
                    continue
            key = digest([source,group,m.get('id') or k,role,text])
            if key in seen:
                continue
            seen.add(key)
            if status!='new':
                continue
            stamp = datetime.fromtimestamp(t,timezone.utc).isoformat()
            line = stamp+' '+role+': '+text+'\n\n'
            if item is None or item['timestamp'][:10]!=stamp[:10] or len(item['content'])+len(line)>40000:
                if item:
                    yield item
                item = dict(document_id='history-v2-'+key,content='',update_mode='replace',
                            tags=['source:'+source],timestamp=stamp)
            item['content']+=line
        if item:
            yield item


def retain(stage, receipt, report=None):
    accepted = 0
    with receipt.open('x',encoding='utf8') as log:
        for item in memory_items(stage):
            doc = item['document_id']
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
                if report:
                    report('memory', accepted, None)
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


def work(j, commit, memory, files=False, update=False):
    try:
        with closing(sqlite3.connect(j['path']/'plan.sqlite')) as stage:
            def report(step, done, total):
                j['progress'] = dict(step=step, done=done, total=total)
            if not commit:
                counts = plan(j['path']/'upload',stage,known(HOME),report)
                j.update(counts=counts,approval=secrets.token_hex(16),state='ready')
            else:
                result = apply_batch(HOME,stage,j['path']/'upload' if files else None,report,update)
                if memory and result['added']:
                    try:
                        result['submitted'] = retain(stage,HOME/'conversation-importer'/'backups'/(result['backup']+'.receipts'),report)
                    except Exception:
                        result['memory_error'] = True
                j.update(result=result,state='done')
        if j['state']=='done':
            # The upload and preview are no longer needed once the import is verified.
            j['dir'].cleanup()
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
            files = commit and body.get('files') is True
            update = commit and body.get('update') is True
            if commit:
                c = j.get('counts') or {}
                if phase!='ready' or body.get('approval')!=j['approval']:
                    raise HTTPException(409)
                if not (c.get('new') or c.get('unrecorded') or (files and c.get('files_present')) or (update and c.get('changed'))):
                    raise HTTPException(409)
            elif phase!='upload' or j['offset']!=j['size']:
                raise HTTPException(409)
            if any(v['state'] in ('scanning','writing') for v in jobs.values()):
                raise HTTPException(409)
            j['state'] = 'writing' if commit else 'scanning'
            threading.Thread(target=work,args=(j,commit,memory,files,update),daemon=True).start()
            return result(dict(started=True))
        if op=='status':
            info = {k:j[k] for k in ('state','counts','result','progress') if k in j}
            if phase=='ready':
                page = body.get('page',0)
                if type(page)!=int or not 0<=page<=100000:
                    raise HTTPException(400)
                info['approval'] = j['approval']
                with closing(sqlite3.connect(j['path']/'plan.sqlite')) as db:
                    rows = db.execute('select status,substr(title,1,140),json_extract(body,\'$.source\'),json_extract(body,\'$.started_at\') from batch order by json_extract(body,\'$.started_at\') desc, rowid limit 21 offset ?', (page*20,)).fetchall()
                    info.update(rows=rows[:20],more=len(rows)>20)
            return result(info)
        raise HTTPException(409)
