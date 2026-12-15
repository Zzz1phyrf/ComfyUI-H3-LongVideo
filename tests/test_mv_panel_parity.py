import asyncio
import copy
import io
import json
import threading
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from test_plugin import core, controller, routes, sample_plan


class PanelParityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.plan = sample_plan()
        self.plan.update(approved=True, run_status='completed', final_video='old-final.mp4')
        self.plan['approved_fingerprint'] = core.fingerprint(self.plan)
        for index, row in enumerate(self.plan['segments']):
            row['job'] = {'backend': 'runninghub', 'status': 'completed', 'task_id': str(100+index), 'video': f'old-{index}.mp4'}
        self.directory = core.project_path(self.root, self.plan['id'])
        self.directory.mkdir()
        core.write_plan(self.root, self.plan)

    async def invoke(self, action, body, *, method="POST", path=None, headers=None, host="localhost:8188", content_type="application/json"):
        handlers = {}
        class Router:
            def get(self, path): return self.capture('GET', path)
            def post(self, path): return self.capture('POST', path)
            def capture(self, method, path):
                def save(fn): handlers[method, path] = fn; return fn
                return save
        server = types.SimpleNamespace(routes=Router())
        folders=types.SimpleNamespace(get_input_directory=lambda:str(self.root),get_output_directory=lambda:str(self.root))
        with patch.dict(sys.modules, folder_paths=folders, server=types.SimpleNamespace(PromptServer=types.SimpleNamespace(instance=server))), \
             patch.object(routes, 'data_root', return_value=self.root), \
             patch.object(routes,'final_root',return_value=self.root/'final'), \
             patch.object(controller, 'queued_ids', return_value=set()), \
             patch.object(routes, 'record_error'), \
             patch.object(controller, 'start', side_effect=AssertionError('Must not submit generation')):
            routes.register_routes()
            request = types.SimpleNamespace(method=method, headers=headers or {}, host=host, content_type=content_type, match_info={'project_id': self.plan['id']}, json=AsyncMock(return_value=body))
            return await handlers[method, path or '/h3lv/project/{project_id}/'+action](request)

    async def test_mark_redo_keeps_old_take_and_other_segments_without_starting(self):
        response = await self.invoke('retry', {'index': 1})
        self.assertEqual(response.status, 200)
        saved = core.read_plan(self.root, self.plan['id'])
        self.assertTrue(saved['segments'][1]['needs_regeneration'])
        self.assertEqual(saved['segments'][1]['job'], self.plan['segments'][1]['job'])
        self.assertEqual(saved['segments'][0], self.plan['segments'][0])
        self.assertEqual(saved['segments'][2], self.plan['segments'][2])
        self.assertTrue(saved['final_stale'])
        self.assertEqual(saved['final_video'], 'old-final.mp4')
        self.assertEqual(saved['approved_fingerprint'], core.fingerprint(saved))

    async def test_pending_task_cannot_be_replaced(self):
        self.plan['segments'][1]['job']['status'] = 'submitted'
        core.write_plan(self.root, self.plan)
        before = (self.directory/'state/segments.json').read_bytes()
        self.assertEqual((await self.invoke('retry', {'index': 1})).status, 400)
        self.assertEqual((self.directory/'state/segments.json').read_bytes(), before)

    async def test_recovery_binds_only_unknown_task_and_does_not_generate(self):
        self.plan['segments'][1]['job'] = {'backend': 'runninghub', 'status': 'creating_unknown'}
        core.write_plan(self.root, self.plan)
        self.assertEqual((await self.invoke('rh-recover', {'index': 1, 'task_id': '123456'})).status, 200)
        saved = core.read_plan(self.root, self.plan['id'])
        self.assertEqual(saved['segments'][1]['job']['task_id'], '123456')
        self.assertEqual(saved['segments'][1]['job']['status'], 'submitted')
        self.assertEqual(saved['segments'][0], self.plan['segments'][0])
        self.assertEqual((await self.invoke('rh-recover', {'index': 0, 'task_id': '999'})).status, 400)

    def test_settings_select_saved_backend_and_never_expose_credentials_or_prompts(self):
        graph = {'1': {'class_type': 'Sampler', 'inputs': {'seed': 123, 'steps': 6, 'api_key': 'SECRET', 'prompt': 'PRIVATE'}}}
        path = self.directory/'state/queue_snapshot.json'
        for remote in (False, True):
            snapshot = {'backend': 'runninghub' if remote else 'local', 'prompt': graph,
                        'remote_graph': {'2': {'class_type': 'RH-Sampler', 'inputs': {'seed': 456}}},
                        'remote': {'workflow_id': '789', 'api_key': 'SECRET'}}
            path.write_text(json.dumps(snapshot), encoding='utf-8')
            before = path.read_bytes()
            value = routes.generation_settings(self.root, self.plan['id'])
            self.assertEqual(value['nodes'][0]['values']['seed'], 456 if remote else 123)
            self.assertEqual(value['backend'], 'RunningHub' if remote else '本地')
            self.assertNotIn('SECRET', json.dumps(value))
            self.assertNotIn('PRIVATE', json.dumps(value))
            self.assertEqual(path.read_bytes(), before)

    def test_settings_without_snapshot_is_explicit(self):
        value = routes.generation_settings(self.root, self.plan['id'])
        self.assertFalse(value['recorded'])
        self.assertEqual(value['nodes'], [])

    async def test_optional_name_roundtrip_preserves_legacy_state_and_final(self):
        listing = lambda: self.invoke('', {}, method='GET', path='/h3lv/projects')
        self.assertEqual(json.loads((await listing()).text)[0]['name'], '')
        self.assertEqual((await self.invoke('rename', {'name':'  第一辑  '})).status, 200)
        state = core.read_plan(self.root, self.plan['id'])
        self.assertEqual(state.pop('name'), '第一辑')
        self.assertEqual(state, self.plan)
        self.assertEqual(json.loads((await listing()).text)[0]['name'], '第一辑')
        self.assertEqual((await self.invoke('rename', {'name':'x'*81})).status, 400)
        self.assertEqual((await self.invoke('rename', {'name':''})).status, 200)

    async def test_write_guard_runs_before_a_project_mutation(self):
        before = (self.directory/'state/segments.json').read_bytes()
        for options in ({'headers':{'Origin':'https://elsewhere.test'}}, {'content_type':'text/plain'}):
            self.assertEqual((await self.invoke('rename', {'name':'draft'}, **options)).status, 400)
        self.assertEqual((self.directory/'state/segments.json').read_bytes(), before)
        self.assertEqual((await self.invoke('rename', {'name':'draft'},headers={'Origin':'http://localhost:8188'})).status,200)

    async def test_proxy_authority_and_default_ports_allow_same_site_writes(self):
        for origin, host, forwarded in (
            ('https://studio.example', 'STUDIO.example:443', ''),
            ('https://studio.example:443', 'studio.example', ''),
            ('http://studio.example:80', 'studio.example', ''),
            ('https://studio.example', '127.0.0.1:8188', 'studio.example:443'),
            ('https://studio.example:9443', '127.0.0.1:8188', 'studio.example:9443, proxy.internal'),
            ('http://[::1]', '[::1]:80', ''),
        ):
            with self.subTest(origin=origin, host=host, forwarded=forwarded):
                response = await self.invoke('rename', {'name':'studio'}, host=host,
                    headers={'Origin':origin, 'X-Forwarded-Host':forwarded})
                self.assertEqual(response.status, 200, response.body)
        self.assertEqual(core.read_plan(self.root, self.plan['id'])['name'], 'studio')

    async def test_proxy_rejects_wrong_authority_port_or_content_type_before_write(self):
        before = (self.directory/'state/segments.json').read_bytes()
        for origin, forwarded, content_type in (
            ('https://other.example', 'studio.example, other.example', 'application/json'),
            ('https://studio.example:8443', 'studio.example', 'application/json'),
            ('https://studio.example', 'studio.example:8443', 'application/json'),
            ('https://studio.example', 'studio.example', 'multipart/form-data'),
            ('null', 'studio.example', 'application/json'),
            ('https://studio.example:invalid', 'studio.example', 'application/json'),
        ):
            with self.subTest(origin=origin, forwarded=forwarded, content_type=content_type):
                response = await self.invoke('rename', {'name':'other'}, host='127.0.0.1:8188',
                    headers={'Origin':origin, 'X-Forwarded-Host':forwarded}, content_type=content_type)
                self.assertEqual(response.status, 400)
        self.assertEqual((self.directory/'state/segments.json').read_bytes(), before)
        request = types.SimpleNamespace(method='POST', host='127.0.0.1:8188', content_type='multipart/form-data',
            headers={'Origin':'https://studio.example', 'X-Forwarded-Host':'studio.example'})
        routes.validate_write_request(request, multipart=True)
        request.headers['Origin'] = 'https://elsewhere.example'
        with self.assertRaises(ValueError):
            routes.validate_write_request(request, multipart=True)

    async def test_reference_upload_saves_multipart_image(self):
        from aiohttp import FormData, web
        from aiohttp.test_utils import TestClient, TestServer
        from PIL import Image

        host = types.SimpleNamespace(routes=web.RouteTableDef())
        server = types.SimpleNamespace(PromptServer=types.SimpleNamespace(instance=host))
        with patch.dict(sys.modules, server=server):
            routes.register_routes()
        app = web.Application()
        app.add_routes(host.routes)
        with patch.object(routes, 'data_root', return_value=self.root), patch.object(routes, 'record_error'):
            async with TestClient(TestServer(app)) as client:
                # Cover a small default image and a per-segment image spanning multiple 64 KiB chunks.
                for index, size in enumerate((16, 160)):
                    with self.subTest(index=index):
                        image = io.BytesIO()
                        Image.new('RGB', (size, size)).save(image, format='PNG', compress_level=0)
                        form = FormData()
                        form.add_field('index', str(index))
                        form.add_field('image', image.getvalue(), filename='ref.png', content_type='image/png')
                        response = await client.post(f"/h3lv/project/{self.plan['id']}/refs", data=form)
                        result = await response.json()
                        self.assertEqual(response.status, 200, result)
                        self.assertEqual(result['index'], index)
                        self.assertEqual((self.directory/'refs'/result['name']).read_bytes(), image.getvalue())

    async def test_assemble_reports_missing_media_tool_and_distinguishes_missing_project_files(self):
        for tool in ('ffprobe', 'ffmpeg'):
            with self.subTest(tool=tool), patch.object(controller, 'assemble',
                    side_effect=lambda *_: controller.command([tool.upper()+'.EXE', '-version'])), \
                    patch.object(controller.subprocess, 'run', side_effect=FileNotFoundError):
                response = await self.invoke('assemble', {})
                self.assertEqual(response.status, 400)
                message = json.loads(response.body)['error']
                self.assertIn(tool, message)
                self.assertIn('PATH', message)
                self.assertNotIn('音频分析', message)
        with patch.object(controller, 'assemble', side_effect=FileNotFoundError('segments.json')):
            response = await self.invoke('assemble', {})
        self.assertIn('项目文件不完整', json.loads(response.body)['error'])

    async def test_clear_unknown_requires_matching_intent_and_preserves_old_take(self):
        row=self.plan['segments'][1]
        previous=copy.deepcopy(row['job'])
        row['replacement_previous_job']=previous
        row['job']={'backend':'runninghub','status':'creating_unknown','created':42}
        core.write_plan(self.root,self.plan)
        confirm={'index':1,'confirmed_no_task':True}
        self.assertEqual((await self.invoke('rh-recover',confirm)).status,400)
        self.assertEqual((await self.invoke('rh-recover',{**confirm,'expected_created':41})).status,400)
        self.assertEqual((await self.invoke('rh-recover',{**confirm,'expected_created':42})).status,200)
        saved=core.read_plan(self.root,self.plan['id'])['segments']
        self.assertEqual(saved[1]['job'],previous)
        self.assertEqual(saved[1]['failed_attempts'][-1]['status'],'failed')
        self.assertTrue(saved[1]['needs_regeneration'])
        self.assertEqual(saved[0],self.plan['segments'][0])

    async def test_confirmed_missing_legacy_rh_task_clears_old_unknown_error_and_can_retry(self):
        self.plan.update(run_status='running',error='unknown',error_info={'reason':'unknown'})
        self.plan['segments'][0]['job']={'backend':'runninghub','status':'creating_unknown'}
        core.write_plan(self.root,self.plan)
        result=await self.invoke('rh-recover',{'index':0,'confirmed_no_task':True,'expected_created':None})
        self.assertEqual(result.status,200)
        saved=core.read_plan(self.root,self.plan['id'])
        self.assertEqual(saved['run_status'],'failed')
        self.assertNotIn('error_info',saved)
        self.assertEqual(saved['segments'][0]['job']['status'],'failed')
        self.assertEqual((await self.invoke('retry',{'index':0})).status,200)
        self.assertEqual(saved['segments'][1:],self.plan['segments'][1:])

    async def test_manual_merge_owns_project_across_disconnect_and_blocks_conflicting_commands(self):
        pid=self.plan['id']
        entered, release=threading.Event(),threading.Event()
        def assemble(*_):
            entered.set()
            if not release.wait(10):raise AssertionError('test merge timed out')
            return str(self.directory/'new.mp4')
        with patch.object(controller,'assemble',side_effect=assemble):
            request=asyncio.create_task(self.invoke('assemble',{}))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait,5))
                task=controller.TASKS[pid]
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):await request
                self.assertEqual(controller.read_idle_plan(self.root,pid)['run_status'],'merging')
                for action in ('retry','regenerate','restore'):
                    self.assertEqual((await self.invoke(action,{'index':1})).status,400)
                self.assertEqual((await self.invoke('',{'ids':[pid]},path='/h3lv/projects/delete')).status,400)
                self.assertTrue(self.directory.exists())
            finally:
                release.set()
                if pid in controller.TASKS:await controller.TASKS[pid]
        self.assertTrue(task.done())
        self.assertNotIn(pid,controller.TASKS)
        self.assertEqual(core.read_plan(self.root,pid)['run_status'],'completed')

    async def test_legacy_error_is_redacted_on_read_without_rewriting_the_old_project(self):
        path=self.directory/'state/segments.json'
        self.plan['error']='failed Authorization: Bearer synthetic-token'
        self.plan['segments'][0]['job']['error']='see https://private.example/receipt?token=secret'
        self.plan['segments'][0]['shot_request']='keep https://example.test/my-reference'
        raw=json.dumps(self.plan).encode('utf8')
        path.write_bytes(raw)
        saved=core.read_plan(self.root,self.plan['id'])
        self.assertNotIn('private.example',saved['segments'][0]['job']['error'])
        self.assertNotIn('synthetic-token',saved['error'])
        self.assertEqual(saved['segments'][0]['shot_request'],self.plan['segments'][0]['shot_request'])
        self.assertEqual(path.read_bytes(),raw)
        self.assertEqual((await self.invoke('rename',{'name':'new'})).status,200)
        self.assertNotIn(b'private.example',path.read_bytes())

    async def test_restart_releases_only_an_orphaned_merge(self):
        self.plan['run_status']='merging'
        core.write_plan(self.root,self.plan)
        state=controller.read_idle_plan(self.root,self.plan['id'])
        self.assertEqual(state['run_status'],'paused')
        self.assertEqual(state['segments'],self.plan['segments'])
        self.assertEqual(state['final_video'],self.plan['final_video'])
        self.assertEqual((await self.invoke('stop',{})).status,200)

    async def test_audio_change_rejected_before_marking_redo_or_updating_snapshot(self):
        snapshot=self.directory/'state/queue_snapshot.json'
        snapshot.write_bytes(b'{}')
        before=(self.directory/'state/segments.json').read_bytes()
        prompt={'1':{'class_type':'H3LVUnified','inputs':{'audio_processing':'直接使用'}}}
        self.assertEqual((await self.invoke('retry',{'index':1,'audio_processing':'直接使用'})).status,400)
        response=await self.invoke('regenerate',{'index':1,'prompt':prompt})
        self.assertEqual(response.status,400)
        self.assertIn('音频处理',json.loads(response.text)['error'])
        self.assertEqual(snapshot.read_bytes(),b'{}')
        self.assertEqual((self.directory/'state/segments.json').read_bytes(),before)
