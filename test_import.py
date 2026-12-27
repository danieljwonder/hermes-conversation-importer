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
from dashboard import plugin_api as api


def fixture():
    def node(mid,role,text,parent=None):
        return dict(parent=parent,message=dict(id=mid,author=dict(role=role),content=dict(parts=[text]),create_time=1700000000+len(text)))
    graph = {'a':node('a','user','Test'), 'b':node('b','assistant','Reply','a'), 'c':node('c','assistant','Alternate','a')}
    chat = dict(id='one',mapping=graph,current_node='b',create_time=1700000000,title='Example')
    claude = dict(uuid='two',name='Example',created_at='2024-01-01T00:00:00Z',chat_messages=[
        dict(uuid='first',sender='human',text='Another test',created_at='2024-01-01T00:00:00Z')])
    output = io.BytesIO()
    with zipfile.ZipFile(output,'w') as z:
        z.writestr('conversations-000.json',json.dumps([chat,chat,{**chat,'id':'copy'},claude]))
    return output.getvalue()


class TestImport(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        for key,value in [('HOME',self.home),('get_hermes_home',lambda:self.home)]:
            p = patch.object(api,key,value)
            p.start()
            self.addCleanup(p.stop)
        with api.open_persistence(api.profile_scope(home=self.home),eager=True):
            pass
        app = FastAPI()
        app.include_router(api.router)
        self.client = TestClient(app)
        self.key = ''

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

    def preview(self):
        raw=fixture()
        self.key=self.call('start',size=len(raw))['key']
        self.call('chunk',409,offset=1,data='YQ==')
        self.call('chunk',offset=0,data=base64.b64encode(raw).decode())
        self.call('preview')
        return self.check()

    def test_flow(self):
        ready=self.preview()
        self.assertEqual(ready['counts']['new'],3)
        self.assertEqual(ready['counts']['branches'],1)
        self.call('commit',409,confirm='IMPORT',approval='wrong')
        self.call('commit',409,confirm='IMPORT',approval=ready['approval'],memory=True)
        with patch.object(api,'retain',side_effect=AssertionError) as memory:
            self.call('commit',confirm='IMPORT',approval=ready['approval'])
            done=self.check()
            memory.assert_not_called()
        self.assertEqual(done['result']['added'],3)
        db=self.home/'conversation-importer'/'backups'/done['result']['backup']
        with closing(sqlite3.connect(db)) as backup:
            self.assertEqual(backup.execute('select count(*) from sessions').fetchone()[0],0)
        self.call('discard')
        self.assertEqual(self.preview()['counts']['existing'],3)
        self.call('discard')
        self.assertEqual(self.preview()['counts']['existing'],3)
        self.call('discard')

    def test_rollback(self):
        info=self.preview()
        insert=api.private_writer()[1]
        def fault(*args):
            insert(*args)
            raise ValueError('test failure')
        with patch('persistence.sqlite.housekeeping._portability._import_session_row',fault):
            self.call('commit',confirm='IMPORT',approval=info['approval'])
            self.assertEqual(self.check()['state'],'check')
        with closing(sqlite3.connect(self.home/'state.db')) as db:
            self.assertEqual(db.execute('select count(*) from sessions').fetchone()[0],0)
        self.call('discard')

    def test_reject(self):
        with patch.object(api,'get_hermes_home',lambda:self.home/'elsewhere'):
            self.call('start',403,size=10,label='sample')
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
        self.assertEqual(api.state({('chatgpt',o['foreign_session_id']):'old'},o),'changed')
        self.assertEqual(api.state({('chatgpt','sample'):None},o),'legacy')

    def test_backup_failure(self):
        info=self.preview()
        with patch.object(api,'snapshot',side_effect=OSError), patch('persistence.sqlite.housekeeping._portability._import_session_row') as insert:
            self.call('commit',confirm='IMPORT',approval=info['approval'])
            self.assertEqual(self.check()['state'],'check')
            insert.assert_not_called()
        self.call('discard')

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
    def test_unknown_host_is_preview_only(self):
        with patch.object(api,'HOST_VERSION','99.0.0'), patch.object(api,'snapshot') as backup:
            ready=self.preview()
            self.assertFalse(ready['can_write'])
            self.call('commit',409,confirm='IMPORT',approval=ready['approval'])
            with self.assertRaises(RuntimeError):
                api.apply_batch(self.home,None)
            backup.assert_not_called()
            self.call('discard')
