import base64
import io
import json
import sqlite3
import tempfile
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from persistence.conversation.sessions import NewSession
from dashboard import plugin_api as api


def node(mid,role,text,parent=None,when=None,parts=None,attachments=None):
    message = dict(id=mid,author=dict(role=role),content=dict(parts=parts or [text]),create_time=when or 1700000000+len(text))
    if attachments:
        message['metadata'] = dict(attachments=attachments)
    return dict(parent=parent,message=message)


def archive(members):
    output = io.BytesIO()
    with zipfile.ZipFile(output,'w') as z:
        for name,data in members.items():
            z.writestr(name,data if isinstance(data,(bytes,str)) else json.dumps(data))
    return output.getvalue()


def fixture():
    graph = {'a':node('a','user','Test'), 'b':node('b','assistant','Reply','a'), 'c':node('c','assistant','Alternate','a')}
    chat = dict(id='one',mapping=graph,current_node='b',create_time=1700000000,title='Example')
    claude = dict(uuid='two',name='Example',created_at='2024-01-01T00:00:00Z',chat_messages=[
        dict(uuid='first',sender='human',text='Another test',created_at='2024-01-01T00:00:00Z')])
    return archive({'conversations-000.json':[chat,chat,{**chat,'id':'copy'},claude]})


PNG = b'\x89PNG\r\n\x1a\n'+b'synthetic image bytes'


def with_files():
    """Two copies of one conversation. The second differs only by a message that is an image with no text."""
    image = dict(content_type='image_asset_pointer',asset_pointer='sediment://file_abc123')
    graph = {'a':node('a','user','Look',parts=['Look',image],attachments=[dict(id='file_abc123',name='../photo.png'),dict(id='file_gone999',name='lost.pdf')]),
             'b':node('b','assistant','Seen','a')}
    words = {**graph,'y':node('y','user','Thanks','b',when=1700000400)}
    picture = {**graph,'x':node('x','user','',parent='b',when=1700000500,parts=[dict(content_type='image_asset_pointer',asset_pointer='sediment://file_only777')])}
    return archive({'conversations.json':[dict(id='pics',mapping=words,current_node='y',create_time=1700000000,title='Pictures'),
                                           dict(id='pics-later',mapping=picture,current_node='x',create_time=1700000000,title='Pictures')],
                    'file_abc123.dat':PNG,'file_only777.dat':b'\xff\xd8\xffsynthetic','file_unused000.dat':b'unused'})


class TestImport(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(api, 'jobs', {}))
        self.addCleanup(lambda: [j['dir'].cleanup() for j in api.jobs.values()])
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        for key,value in [('HOME',self.home),('get_hermes_home',lambda:self.home)]:
            p = patch.object(api,key,value)
            p.start()
            self.addCleanup(p.stop)
        with self.store():
            pass
        app = FastAPI()
        app.include_router(api.router)
        self.client = TestClient(app)
        self.key = ''

    def store(self):
        return api.open_persistence(api.profile_scope(home=self.home),eager=True)

    def rows(self,query='select id,source,title,started_at,origin_json from sessions order by id'):
        with closing(sqlite3.connect(self.home/'state.db')) as db:
            return db.execute(query).fetchall()

    def call(self,action,code=200,**args):
        r=self.client.post('/batch',json=dict(key=self.key,action=action,**args))
        self.assertEqual(r.status_code,code)
        if code==200:
            self.assertIn('no-store',r.headers['cache-control'])
        return r.json()

    def check(self):
        for _ in range(300):
            info=self.call('status')
            if info['state'] not in ('scanning','writing'):
                return info
            time.sleep(.02)
        self.fail('timeout')

    def preview(self,raw=None):
        raw=raw or fixture()
        self.key=self.call('start',size=len(raw))['key']
        self.call('chunk',409,offset=1,data='YQ==')
        self.call('chunk',offset=0,data=base64.b64encode(raw).decode())
        self.call('preview')
        return self.check()

    def commit(self,info,**args):
        self.call('commit',confirm='IMPORT',approval=info['approval'],**args)
        return self.check()

    def planned(self,raw,found=({},{})):
        stage = sqlite3.connect(':memory:')
        self.addCleanup(stage.close)
        path = self.home/'planned.zip'
        path.write_bytes(raw)
        return stage, api.plan(path,stage,found)

    def test_flow(self):
        ready=self.preview()
        self.assertEqual(ready['counts']['new'],3)
        self.assertEqual(ready['counts']['branches'],1)
        self.call('commit',409,confirm='IMPORT',approval='wrong')
        with patch.object(api,'retain',side_effect=AssertionError) as memory:
            done=self.commit(ready)
            memory.assert_not_called()
        self.assertEqual(done['result']['added'],3)
        db=self.home/'conversation-importer'/'backups'/done['result']['backup']
        with closing(sqlite3.connect(db)) as backup:
            self.assertEqual(backup.execute('select count(*) from sessions').fetchone()[0],0)
        saved=self.rows()
        self.assertEqual({r[1] for r in saved},{'chatgpt','claude'})
        self.assertTrue(all(api.OWN_ID.fullmatch(r[0]) for r in saved))
        self.assertEqual(sorted(r[3] for r in saved),[1700000000,1700000000,1704067200])
        self.assertEqual(self.rows("select role,timestamp,content from messages m join sessions s on s.id=m.session_id where s.title='Example [branch 1]' order by m.id"),
                         [('user',1700000004,'Test'),('assistant',1700000009,'Alternate')])
        notes=list(api.manifest(self.home))
        self.assertEqual({n['session'] for n in notes},{r[0] for r in saved})
        self.assertEqual({(n['tool'],n['original_id']) for n in notes},{('chatgpt','copy'),('chatgpt','copy:branch:c'),('claude','two')})
        self.assertFalse(api.manifest_file(self.home).stat().st_mode & 0o077)
        self.call('discard')
        for _ in range(2):
            again=self.preview()
            self.assertEqual((again['counts']['existing'],again['counts'].get('new')),(3,None))
            self.call('commit',409,confirm='IMPORT',approval=again['approval'])
            self.call('discard')

    def test_lost_manifest(self):
        self.commit(self.preview())
        self.call('discard')
        api.manifest_file(self.home).unlink()
        again=self.preview()
        self.assertEqual((again['counts']['unrecorded'],again['counts'].get('new')),(3,None))
        with patch.object(api,'snapshot',side_effect=AssertionError):
            done=self.commit(again)
        self.assertEqual((done['result']['added'],done['result']['recorded']),(0,3))
        self.assertEqual(len(self.rows()),3)
        self.call('discard')
        self.assertEqual(self.preview()['counts']['existing'],3)
        self.call('discard')

    def test_existing_origin_and_titles(self):
        stage,_ = self.planned(fixture())
        origins=[json.loads(b)['origin'] for b, in stage.execute('select body from batch')]
        main=next(o for o in origins if o['original_id']=='copy')
        with self.store() as store:
            store.sessions.create(NewSession(session_id='20240101_000000_abcdef012345',source='chatgpt',origin={'imported_from':main}))
            store.sessions.create(NewSession(session_id='20240101_000001_abcdef012345',source='desktop'))
            store.sessions.set_title('20240101_000001_abcdef012345','Example')
        ready=self.preview()
        self.assertEqual((ready['counts']['existing'],ready['counts']['new']),(1,2))
        done=self.commit(ready)
        self.assertEqual((done['result']['added'],done['result']['refused']),(2,0))
        titles=[r[2] for r in self.rows() if r[2]]
        self.assertEqual(len(titles),len(set(titles)))
        self.assertIn('Example',titles)
        self.assertTrue(any(t.startswith('Example (') for t in titles))
        self.assertEqual({n['title'] for n in api.manifest(self.home)},{'Example','Example [branch 1]'})
        self.call('discard')
        self.assertEqual(self.preview()['counts']['existing'],3)
        self.call('discard')

    def test_long_title(self):
        chat = dict(id='long',create_time=1700000000,title='T'*300,mapping={'a':node('a','user','Test')})
        stage,_ = self.planned(archive({'conversations.json':[chat]}))
        self.assertEqual(api.apply_batch(self.home,stage)['added'],1)
        self.assertEqual(len(self.rows()[0][2]),api.MAX_TITLE_LENGTH)
        self.assertEqual(next(api.manifest(self.home))['title'],'T'*300)

    def test_limits(self):
        with patch.object(api,'IMPORT_MAX_SESSION_BYTES',256*1024+100):
            ready=self.preview()
        self.assertEqual(ready['counts']['oversized'],3)
        self.call('commit',409,confirm='IMPORT',approval=ready['approval'])
        self.call('discard')
        with patch.object(api,'IMPORT_MAX_TOTAL_MESSAGES',2):
            self.assertEqual(self.commit(self.preview())['result']['added'],3)
        self.call('discard')

    def test_refused_session_does_not_block_others(self):
        ready=self.preview()
        real=api.open_persistence
        class Maintenance:
            def __init__(self,inner):
                self.inner=inner
            def import_sessions(self,sessions):
                if any(s['source']=='claude' for s in sessions):
                    raise RuntimeError('refused')
                return self.inner.import_sessions(sessions)
        class Store:
            def __init__(self,inner):
                self.inner=inner
                self.maintenance=Maintenance(inner.maintenance)
            def __getattr__(self,name):
                return getattr(self.inner,name)
            def __enter__(self):
                self.inner.__enter__()
                return self
            def __exit__(self,*args):
                return self.inner.__exit__(*args)
        with patch.object(api,'open_persistence',lambda *a,**k:Store(real(*a,**k))):
            done=self.commit(ready)
        self.assertEqual((done['result']['added'],done['result']['refused']),(2,1))
        self.assertEqual({r[1] for r in self.rows()},{'chatgpt'})
        self.call('discard')
        again=self.preview()
        self.assertEqual((again['counts']['existing'],again['counts']['new']),(2,1))
        self.call('discard')

    def test_backup_failure(self):
        info=self.preview()
        with patch.object(api,'snapshot',side_effect=OSError):
            self.assertEqual(self.commit(info)['state'],'check')
        self.assertEqual(self.rows(),[])
        self.assertEqual(list(api.manifest(self.home)),[])
        self.call('discard')

    def test_manifest_failure_is_reported(self):
        info=self.preview()
        with patch.object(api,'record',side_effect=OSError):
            self.assertEqual(self.commit(info)['state'],'check')
        self.call('discard')
        self.assertEqual(self.preview()['counts']['unrecorded'],len(self.rows()))
        self.call('discard')

    def test_reject(self):
        with patch.object(api,'get_hermes_home',lambda:self.home/'elsewhere'):
            self.call('start',403,size=10)
        self.call('start',400,size=1,label='../invalid')
        with zipfile.ZipFile(self.home/'bad.zip','w') as z:
            z.writestr('../conversations.json','[]')
        with self.assertRaises(ValueError):
            list(api.records(self.home/'bad.zip'))

    def test_metadata(self):
        c = dict(title='Example',create_time=1700000000,mapping={
            's':dict(parent=None,message=dict(author=dict(role='system'),content=dict(parts=['Injected']))),
            'u':dict(parent='s',message=dict(author=dict(role='user'),content=dict(parts=['Hello']),create_time=1700000001))})
        row, = api.branches('chatgpt','sample',c)
        self.assertEqual(row['messages'],[dict(role='user',timestamp=1700000001,content='Hello')])
        self.assertNotIn('account',row['origin'])
        self.assertIn('Injected',row['origin']['preamble'][0][2])
        o=row['origin']
        self.assertEqual(api.state(({('chatgpt',o['foreign_session_id']):dict(fingerprint='old',session='x')},{}),o),'changed')
        self.assertEqual(api.state(({('chatgpt','sample'):dict(fingerprint=None,session='x')},{}),o),'legacy')
        self.assertEqual(api.state(({},{api.suffix(o):'x'}),o),'unrecorded')
        self.assertEqual(api.session_id(o,1700000000),'20231114_221320_'+api.suffix(o))
        self.assertEqual(api.session_id(o,1700000000)[-24:],api.session_id(o,5)[-24:])

    def test_local_receipt(self):
        from http.server import HTTPServer, BaseHTTPRequestHandler
        import threading
        seen=[]
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"success":true,"operation_id":"synthetic"}')
            def log_message(self,*args):
                pass
        with HTTPServer(('127.0.0.1',0),Handler) as server:
            worker=threading.Thread(target=server.serve_forever,daemon=True)
            worker.start()
            try:
                info=self.preview()
                connection=api.http.client.HTTPConnection
                def local(host,port,timeout):
                    self.assertEqual((host,port),('127.0.0.1',8888))
                    return connection('127.0.0.1',server.server_port,timeout=timeout)
                with patch.object(api.http.client,'HTTPConnection',local):
                    self.call('commit',approval=info['approval'],confirm='IMPORT',memory=True,retain='SEND')
                    receipt=self.check()['result']
                    self.assertEqual(receipt['submitted'],3)
                    self.assertEqual(len({r['items'][0]['document_id'] for r in seen}),3)
                self.call('discard')
            finally:
                server.shutdown()

    def cloud_fixture(self):
        def uid(n):
            return f'{n:08x}'+'000080008000000000000000'
        cid = 'task_e_'+uid(1750000000)
        return dict(id=cid,title='Task',turns=[
            dict(id=cid+'~usertrn_e_'+uid(1750000002),role='user'),
            dict(id=cid+'~assttrn_e_'+uid(1750000010),role='assistant')])

    def test_cloud_date_sources(self):
        task = self.cloud_fixture()
        def row():
            return next(api.cloud_task(task['id'],task))
        self.assertEqual(row()['started_at'],1750000000)
        self.assertEqual(row()['origin']['turn_sources'],['inferred','inferred'])
        task['created_at']=1750001000
        self.assertEqual(row()['origin']['date_source'],'export')
        self.assertEqual(row()['ended_at'],1750001000)
        task.pop('created_at')
        task['turns'][0]['create_time']=1750000002
        self.assertEqual(row()['started_at'],1750000002)
        self.assertEqual(row()['origin']['turn_sources'],['export','inferred'])

    def test_cloud_bad_dates(self):
        for bad in ('wrong', 'ffffffff','00000000','684ee181'):
            task = self.cloud_fixture()
            turn = task['turns'][1]
            turn['id'] = turn['id'][:-32]+bad+turn['id'][-24:]
            self.assertTrue(next(api.cloud_task(task['id'],task))['origin']['undated'])
        task=self.cloud_fixture()
        task['turns'][1]['id']='other'+task['turns'][1]['id']
        self.assertTrue(next(api.cloud_task(task['id'],task))['origin']['undated'])

    def test_cloud_partial_date(self):
        task = self.cloud_fixture()
        task['turns'][1].update(id='unknown',create_time=1750000011)
        row = next(api.cloud_task(task['id'],task))
        self.assertEqual(row['origin']['date_source'],'turn')
        self.assertEqual(row['origin']['turn_sources'],['carried','export'])

    def test_cloud_repair_is_atomic(self):
        raw=self.legacy_cloud()
        stage,_=self.planned(raw,api.known(self.home))
        before=self.rows()
        with closing(sqlite3.connect(self.home/'state.db')) as db, db:
            db.execute("CREATE TRIGGER refuse_date BEFORE UPDATE OF timestamp ON messages BEGIN SELECT RAISE(ABORT,'forced'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            api.apply_batch(self.home,stage,update=True)
        self.assertEqual(self.rows(),before)
        self.assertEqual(self.preview(raw)['counts']['repairs'],1)

    def test_cloud_edit_is_kept(self):
        raw=self.legacy_cloud()
        ready=self.preview(raw)
        with closing(sqlite3.connect(self.home/'state.db')) as db, db:
            db.execute("update messages set content='Edited locally' where role='assistant'")
        before=self.rows()
        self.assertEqual(self.commit(ready,update=True)['result']['repair_skipped'],1)
        self.assertEqual(self.rows(),before)

    def legacy_cloud(self):
        raw = archive({'codex.json':[self.cloud_fixture()]})
        with patch.object(api,'CLOUD_HEX',r'never'):
            ready=self.preview(raw)
            self.assertEqual(self.commit(ready)['result']['cloud_undated'],1)
        self.call('discard')
        return raw

    def test_cloud_repair(self):
        raw=self.legacy_cloud()
        ready=self.preview(raw)
        self.assertEqual(ready['counts']['repairs'],1)
        ids=self.rows('select id,session_id from messages order by id')
        self.assertEqual(self.commit(ready,update=True)['result']['repaired'],1)
        self.call('discard')
        self.assertEqual(self.rows('select id,session_id from messages order by id'),ids)
        self.assertEqual(self.rows('select title,started_at,ended_at from sessions'),[('Task',1750000000,1750000010)])
        self.assertEqual(self.rows('select timestamp from messages order by id'),[(1750000002,),(1750000010,)])
        self.assertEqual(self.preview(raw)['counts']['existing'],1)

    def test_cloud_protect_continued(self):
        raw=self.legacy_cloud()
        ready=self.preview(raw)
        with closing(sqlite3.connect(self.home/'state.db')) as db, db:
            db.execute("update sessions set end_reason='continued'")
        before=self.rows()
        self.assertEqual(self.commit(ready,update=True)['result']['repair_skipped'],1)
        self.assertEqual(self.rows(),before)

    def test_cloud_tasks_and_group_chats(self):
        task = dict(id='sample-task', title='Example', turns=[
            dict(id='a',role='user',input_items=[dict(role='user',content=[dict(text='Test')])]),
            dict(id='b',role='assistant',previous_turn_id='a',branch='fix/sample',custom_instructions='private rules',output_items=[
                dict(type='message',role='assistant',content=[dict(content_type='text',text='Summary of the change')]),
                dict(type='partial_repo_snapshot',files=[dict(path='src/app.py',line_range_contents=[dict(secret='file body')])]),
                dict(type='pr',pr_title='Fix sample',pr_message='Why it changed',output_diff={'diff':'sample patch','files_modified':1,'lines_added':2,'lines_removed':0,'repo_id':'r'})])])
        raw = archive({'codex.json':[task],'group_chats.json':{'chats':[{},{}]}})
        stage,_ = self.planned(raw)
        self.assertEqual(list(api.memory_items(stage)),[])
        ready = self.preview(raw)
        self.assertEqual((ready['counts']['new'],ready['counts']['undated'],ready['counts']['group_chats']),(1,1,2))
        self.assertEqual(self.commit(ready)['result']['added'],1)
        self.call('discard')
        (sid,source,title,_,origin), = self.rows()
        self.assertEqual((source,title,origin),('codex-cloud','[Undated] Example',None))
        (body,notes), = self.rows("select content,reasoning from messages where role='assistant'")
        self.assertEqual(body,'Summary of the change\n\n**Pull request: Fix sample**\n\nWhy it changed\n\n1 files changed, 2 lines added, 0 lines removed\n\n```diff\nsample patch\n```')
        self.assertEqual(notes,'Branch: fix/sample\n\nFiles read:\n- src/app.py')
        self.assertEqual(self.rows("select count(*) from messages where content like '%file body%' or content like '%private rules%' or content like '%Archived%' or content like '%repo_id%'"),[(0,)])
        time.sleep(1.1)
        self.assertEqual(self.preview(raw)['counts']['existing'],1)
        self.call('discard')
        stamps = self.rows('select timestamp from messages order by id')
        lines = (self.home/'conversation-importer'/'manifest.jsonl').read_text().splitlines()
        (self.home/'conversation-importer'/'manifest.jsonl').write_text('\n'.join(json.dumps({**json.loads(l),'fingerprint':'older'}) for l in lines)+'\n')
        again = self.preview(raw)
        self.assertEqual(again['counts']['changed'],1)
        self.assertEqual(self.commit(again,update=True)['result']['updated'],1)
        self.call('discard')
        self.assertEqual(self.rows('select timestamp from messages where active=1 order by id'),stamps)
        self.assertEqual(self.preview(raw)['counts']['existing'],1)
        self.call('discard')

    def test_dated_divergence(self):
        def chat(cid,answer):
            return dict(id=cid,create_time=1700000000,mapping={
                'shared':node('shared','user','Shared question',when=1700000000),
                cid:node(cid,'assistant',answer,'shared',when=1700090000)})
        stage,counts = self.planned(archive({'conversations.json':[chat('a','Alpha'),chat('b','Beta'),chat('c','Alpha')]}))
        self.assertEqual((counts['new'],counts['branches'],counts['duplicate']),(2,1,1))
        docs = list(api.memory_items(stage))
        self.assertEqual(len(docs),3)
        text = ''.join(d['content'] for d in docs)
        self.assertEqual(text.count('Shared question'),1)
        self.assertIn('Beta',text)
        self.assertEqual(len({d['timestamp'][:10] for d in docs}),2)
        self.assertEqual(api.apply_batch(self.home,stage)['added'],2)

    def test_files_are_optional(self):
        raw = with_files()
        ready = self.preview(raw)
        c = ready['counts']
        self.assertEqual((c['new'],c.get('duplicate'),c['files'],c['files_present'],c['files_missing'],c['files_unreferenced']),(2,None,3,2,1,1))
        done = self.commit(ready)
        self.assertEqual((done['result']['added'],done['result']['files']),(2,0))
        self.assertFalse((self.home/'attachments').exists() or (self.home/'images').exists())
        before = self.rows('select content from messages order by id')
        self.assertFalse(any('@image:' in t or 'MEDIA:' in t for t, in before))
        self.call('discard')
        again = self.preview(raw)
        self.assertEqual(again['counts']['existing'],2)
        stamps = self.rows('select session_id,role,timestamp from messages order by session_id,timestamp')
        done = self.commit(again,files=True)
        r = done['result']
        self.assertEqual((r['added'],r['files'],r['files_missing'],r['attached'],r['unattached']),(0,3,1,3,0))
        self.assertTrue(r['backup'])
        after = self.rows('select content from messages order by id')
        self.assertEqual([a.split('\n@image:')[0] for a, in after],[b for b, in before])
        self.assertEqual(sum(a.count('\n@image:') for a, in after),3)
        self.assertEqual(self.rows('select session_id,role,timestamp from messages order by session_id,timestamp'),stamps)
        notes = [n for n in api.manifest(self.home) if n['kind']=='files']
        self.assertEqual(sorted(len(n['files']) for n in notes),[1,2])
        self.call('discard')
        done = self.commit(self.preview(raw),files=True)
        self.assertEqual((done['result']['files'],done['result']['attached'],done['result']['unattached']),(0,0,0))
        self.assertEqual(self.rows('select content from messages order by id'),after)
        self.call('discard')
        self.assertEqual(self.preview(raw)['counts']['existing'],2)
        self.call('discard')

    def test_files_on_replies_and_continued_sessions(self):
        picture = dict(content_type='image_asset_pointer',asset_pointer='file-service://file-made111')
        def chat(cid):
            return dict(id=cid,create_time=1700000000,title=cid,mapping={
                'a'+cid:node('a'+cid,'user','Draw '+cid,when=1700000000,attachments=[dict(id='file-doc222',name='brief.pdf')]),
                'b'+cid:node('b'+cid,'assistant','Here',parent='a'+cid,when=1700000100,parts=['Here',picture])})
        raw = archive({'conversations.json':[chat('one'),chat('two')],'file-made111-image.png':PNG,'file-doc222-brief.pdf':b'%PDF-1.4 synthetic'})
        self.commit(self.preview(raw))
        self.call('discard')
        ids = {title:sid for sid,_,title,_,_ in self.rows()}
        with self.store() as store:
            store.sessions.reopen(ids['two'])
            store.messages.append(ids['two'],api.NewMessage(role='user',content='A later question',timestamp=1800000000))
        r = self.commit(self.preview(raw),files=True)['result']
        self.assertEqual((r['added'],r['files'],r['attached'],r['unattached']),(0,4,3,1))
        text = lambda title: [c for c, in self.rows("select content from messages m join sessions s on s.id=m.session_id where s.title='%s' order by m.timestamp"%title)]
        pdf = next(p for p in (self.home/'attachments').rglob('*') if p.is_file())
        png = next(p for p in (self.home/'images').rglob('*') if p.is_file())
        self.assertEqual((pdf.name,png.name),('brief.pdf','file-made111.png'))
        self.assertEqual(text('one')[0].split('\n')[-1],'MEDIA:'+str(pdf))
        self.assertEqual(text('one')[1].split('\n')[-1],'MEDIA:'+str(png))
        self.assertEqual(text('two')[0].split('\n')[-1],'MEDIA:'+str(pdf))
        self.assertNotIn('MEDIA:',text('two')[1])
        self.assertEqual(text('two')[2],'A later question')
        self.assertEqual(self.rows("select m.role,m.timestamp from messages m join sessions s on s.id=m.session_id where s.title='one' order by m.timestamp"),
                         [('user',1700000000),('assistant',1700000100)])
        self.call('discard')

    def test_files_with_new_sessions(self):
        done = self.commit(self.preview(with_files()),files=True)
        self.assertEqual((done['result']['added'],done['result']['files'],done['result']['files_missing']),(2,3,1))
        root = self.home/'images'/'conversation-importer'
        stored = sorted(p for p in root.rglob('*') if p.is_file())
        self.assertEqual(sorted(p.name for p in stored),['file_only777.jpg','photo.png'])
        photo = next(p for p in stored if p.name=='photo.png')
        self.assertEqual(photo.read_bytes(),PNG)
        self.assertFalse(photo.stat().st_mode & 0o077)
        self.assertTrue(all(p.resolve().is_relative_to(root) for p in stored))
        self.assertEqual([p for p in (self.home/'attachments').rglob('*') if p.is_file()],[])
        texts = [t for t, in self.rows("select content from messages where role='user' order by id")]
        self.assertEqual(sum(t.endswith('\n@image:'+str(photo)) for t in texts),2)
        self.assertEqual(sum(t.endswith('file_only777.jpg') and '\n@image:' in t for t in texts),1)
        recorded = {f['id']:f for n in api.manifest(self.home) for f in n.get('files') or []}
        self.assertEqual(set(recorded),{'file_abc123','file_only777'})
        self.assertEqual(recorded['file_abc123']['size'],len(PNG))
        self.call('discard')
    def test_file_kinds_and_references(self):
        self.assertEqual(api.safe_name('../../notes.pdf','k',b'%PDF-1.7'),('notes.pdf',False))
        self.assertEqual(api.safe_name('shot.dat','k',PNG),('shot.dat.png',True))
        self.assertEqual(api.safe_name('fake.png','k',b'#!/bin/sh'),('fake.png.bin',False))
        self.assertEqual(api.safe_name(None,'file_x',b'RIFF0000WAVE'),('file_x.wav',False))
        self.assertEqual(api.safe_name('.hidden`"name.jpeg','k',b'\xff\xd8\xff'),('hidden__name.jpeg',True))
        picture = dict(path='/data/images/a b.png',picture=True)
        self.assertEqual(api.reference(picture,'user'),'@image:`/data/images/a b.png`')
        self.assertEqual(api.reference(picture,'assistant'),'MEDIA:/data/images/a b.png')
        self.assertEqual(api.reference(dict(path='/data/attachments/n.pdf',picture=False),'user'),'MEDIA:/data/attachments/n.pdf')
    def test_transcript_is_readable(self):
        E = lambda kind,*payload: '\ue200'+kind+'\ue202'+'\ue202'.join(payload)+'\ue201'
        refs = [dict(type='grouped_webpages',alt='([example.org](https://example.org/a?utm_source=chatgpt.com))',
                     items=[dict(url='https://example.org/a',refs=[dict(turn_index=7,ref_type='view',ref_index=0)])]),
                dict(type='sources_footnote',sources=[dict(title='x',url='https://example.org/a')])]
        def message(mid,role,content,parent,when,recipient='all',**meta):
            if role=='assistant':
                meta.setdefault('model_slug','model-a' if when<1700000007 else 'model-b')
            return dict(parent=parent,message=dict(id=mid,author=dict(role=role),content=content,create_time=when,recipient=recipient,metadata=meta))
        text = lambda *parts: dict(content_type='text',parts=list(parts))
        graph = {
            'a':message('a','user',text('Find a shelf'),None,1700000000),
            'b':message('b','assistant',dict(content_type='thoughts',thoughts=[dict(summary='Comparing sizes',content='Depth matters.')]),'a',1700000001),
            'c':message('c','assistant',dict(content_type='code',language='unknown',text='search("shelf")'),'b',1700000002,recipient='web'),
            'd':message('d','tool',dict(content_type='tether_quote',url='https://example.org',text='page dump'),'c',1700000003),
            'e':message('e','assistant',dict(content_type='reasoning_recap',content='Worked for 5s'),'d',1700000004),
            'f':message('f','assistant',text('Try '+E('entity','["product","Billy","a shelf"]')+'. '+E('cite','turn7view0')+E('genui','{"citation":{"ref":"turn7view0"}}')+E('filecite','turn1file0')),
                        'e',1700000005,content_references=refs,citations=[dict(x=1)],search_result_groups=[dict(domain='example.org',entries=[
                            dict(url='https://example.org/a?utm_source=chatgpt.com',title='Shelf [guide]',snippet='page text'),
                            dict(url='https://example.org/a',title='Duplicate'),dict(url='javascript:alert(1)',title='Bad'),dict(url='https://example.org/b',attribution='example.org')])]),
            'g':message('g','user',dict(content_type='multimodal_text',parts=[dict(content_type='audio_transcription',text='And in oak?',direction='in'),
                        dict(content_type='real_time_user_audio_video_asset_pointer',audio_asset_pointer=dict(asset_pointer='sediment://file_voice1'))]),'f',1700000006),
            'h':message('h','assistant',dict(content_type='code',language='unknown',text='print(2+2)'),'g',1700000007,recipient='python'),
            'i':message('i','tool',dict(content_type='execution_output',text='4'),'h',1700000008),
            'j':message('j','assistant',text('{"name":"plan","type":"document","content":"# Plan"}'),'i',1700000009,recipient='canmore.create_textdoc'),
            'j2':message('j2','assistant',text('User prefers   oak shelves.'),'j',1700000009.2,recipient='bio'),
            'j3':message('j3','assistant',dict(content_type='code',language='json',text='{"prompt":"An oak shelf, studio light","size":"1024x1024"}'),'j2',1700000009.4,recipient='dalle.text2im'),
            'k':message('k','tool',dict(content_type='multimodal_text',parts=[dict(content_type='image_asset_pointer',asset_pointer='file-service://file-drawn1')]),'j3',1700000010),
            'l':message('l','assistant',text('Done'),'k',1700000011)}
        row, = api.branches('chatgpt','tidy',dict(title='Tidy',create_time=1700000000,mapping=graph,current_node='l'))
        user, reply, voice, last = row['messages']
        self.assertEqual((user['content'],voice['content']),('Find a shelf','And in oak?'))
        self.assertEqual(reply['content'],'Try Billy. ([example.org](https://example.org/a))([example.org](https://example.org/a))')
        self.assertEqual(reply['reasoning'],'Comparing sizes\n\nDepth matters.\n\nModel: model-a\n\nSearched 2 web pages:\n- [Shelf guide](https://example.org/a)\n- [example.org](https://example.org/b)')
        self.assertEqual(last['content'],'```python\nprint(2+2)\n```\n\n```\n4\n```\n\n**plan**\n\n# Plan\n\n> Saved to memory: User prefers oak shelves.\n\n[Image]\n\nDone')
        self.assertEqual(last['reasoning'],'Model: model-b\n\nImage prompt: An oak shelf, studio light')
        self.assertEqual(sorted(k for _,k,_ in row['files']),['file-drawn1','file_voice1'])
        self.assertEqual(len(row['origin']['stamps']),14)
        blob = json.dumps(row['messages'])
        for junk in ('content_type','Historical','page dump','page text','javascript:','search(','Worked for','\\ue2','turn7','utm_source'):
            self.assertNotIn(junk,blob)
        claude = dict(uuid='c1',name='C',created_at='2024-01-01T00:00:00Z',chat_messages=[
            dict(uuid='m1',sender='human',text='Hi',created_at='2024-01-01T00:00:00Z',attachments=[dict(file_name='notes.txt',extracted_content='secret body')]),
            dict(uuid='m2',sender='assistant',parent_message_uuid='m1',created_at='2024-01-01T00:00:05Z',text='Hello',
                 content=[dict(type='thinking',thinking='Greeting.'),dict(type='tool_use',name='search',input={}),dict(type='text',text='Hello')])])
        row, = api.branches('claude','c1',claude)
        self.assertEqual([(m['role'],m['content'],m.get('reasoning')) for m in row['messages']],[('user','Hi\n\n[Attachment: notes.txt]',None),('assistant','Hello','Greeting.')])
        raw = archive({'conversations.json':[dict(id='tidy',title='Tidy',create_time=1700000000,mapping=graph,current_node='l')]})
        self.commit(self.preview(raw))
        self.call('discard')
        self.assertEqual(self.rows("select substr(reasoning,1,31) from messages where reasoning is not null order by timestamp"),[('Comparing sizes\n\nDepth matters.',),('Model: model-b\n\nImage prompt: A',)])
    def test_changed_conversations_can_be_updated(self):
        def export(extra=False):
            def chat(cid):
                graph = {'a':node('a'+cid,'user','First '+cid,when=1700000000),'b':node('b'+cid,'assistant','Reply','a',when=1700000100)}
                if extra:
                    graph['c'] = node('c'+cid,'user','A later question','b',when=1700000200)
                return dict(id=cid,create_time=1700000000,title=cid,mapping=graph,current_node='c' if extra else 'b')
            return archive({'conversations.json':[chat('one'),chat('two')]})
        self.commit(self.preview(export()))
        self.call('discard')
        ids = {title:sid for sid,_,title,_,_ in self.rows()}
        with self.store() as store:
            store.sessions.reopen(ids['two'])
            store.messages.append(ids['two'],api.NewMessage(role='user',content='Continued in Hermes',timestamp=1800000000))
        info = self.preview(export(True))
        self.assertEqual((info['counts'].get('new'),info['counts']['changed']),(None,2))
        self.call('commit',409,confirm='IMPORT',approval=info['approval'])
        r = self.commit(info,update=True)['result']
        self.assertEqual((r['added'],r['updated'],r['kept']),(0,1,1))
        self.assertTrue(r['backup'])
        text = lambda sid: [c for c, in self.rows("select content from messages where session_id='%s' and active=1 order by timestamp"%sid)]
        self.assertEqual(text(ids['one']),['First one','Reply','A later question'])
        self.assertEqual(text(ids['two']),['First two','Reply','Continued in Hermes'])
        self.assertEqual({sid for sid,_,_,_,_ in self.rows()},set(ids.values()))
        self.call('discard')
        again = self.preview(export(True))['counts']
        self.assertEqual((again.get('existing'),again.get('changed')),(1,1))
        self.call('discard')
        with closing(sqlite3.connect(self.home/'state.db')) as db:
            db.execute("update sessions set source='desktop' where id=?",(ids['one'],))
            db.commit()
        relabelled = self.preview(export(True))['counts']
        self.assertEqual((relabelled.get('new'),relabelled.get('existing'),relabelled.get('changed')),(None,1,1))
        self.call('discard')
        stale = self.preview(export())
        self.assertEqual((stale['counts'].get('older'),stale['counts'].get('existing'),stale['counts'].get('changed'),stale['counts'].get('new')),(1,1,None,None))
        self.call('commit',409,confirm='IMPORT',approval=stale['approval'],update=True)
        self.assertEqual(text(ids['one']),['First one','Reply','A later question'])
        self.call('discard')
