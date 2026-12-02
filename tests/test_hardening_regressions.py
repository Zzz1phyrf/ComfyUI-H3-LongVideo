"""Regression tests for portability, symmetric RH recovery, retries, and edge cases."""
import copy
import importlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

import requests

from test_talking_rh import remote


def _load(name):
    return importlib.import_module('h3talk_test.' + name)


class HardeningRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_portable_relocation_for_moved_project_and_final_paths(self):
        core = _load('core')
        storage = _load('storage')
        pid = 'a' * 32
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / 'output'
            project_dir = base / 'H3LongVideo' / 'MV' / 'projects' / pid
            take = project_dir / 'takes' / 'seg_0000.mp4'
            take.parent.mkdir(parents=True, exist_ok=True)
            take.write_bytes(b'video')
            final_dir = base / 'H3LongVideo' / 'MV' / 'final_videos'
            final_dir.mkdir(parents=True, exist_ok=True)
            final = final_dir / f'20261203_singing_{pid[:8]}.mp4'
            final.write_bytes(b'final')

            moved_take = Path('Z:/OldComfy/output/H3LongVideo/MV/projects') / pid / 'takes' / 'seg_0000.mp4'
            self.assertEqual(core.inside(project_dir, moved_take), take.resolve())
            preview = core.output_preview(base, moved_take)
            self.assertIsNotNone(preview)
            self.assertEqual(preview['filename'], 'seg_0000.mp4')

            moved_final = Path('Z:/OldComfy/output/H3LongVideo/MV/final_videos') / final.name
            self.assertEqual(storage.final_file(base / 'H3LongVideo' / 'MV' / 'projects', moved_final), final.resolve())

            # Traversal and unrelated external paths remain strictly rejected.
            with self.assertRaises(ValueError):
                core.inside(project_dir, Path('Z:/OldComfy/output/H3LongVideo/MV/projects') / pid / '..' / 'other.mp4')
            with self.assertRaises(ValueError):
                core.inside(project_dir, Path(temp) / 'outside.mp4')
            with self.assertRaises(ValueError):
                storage.final_file(base / 'H3LongVideo' / 'MV' / 'projects', Path('Z:/OldComfy/other_dir') / final.name)

    async def test_talking_recover_can_clear_confirmed_unknown_creation(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        routes = _load('talking_rh.routes')
        project = _load('talking_rh.project')
        pid = 'b' * 32
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'H3LongVideo' / '口播' / 'projects'
            directory = root / pid
            (directory / 'state').mkdir(parents=True, exist_ok=True)
            plan = {
                'id': pid, 'kind': 'talking_rh', 'created': 100.0, 'duration': 5.0,
                'samples': 120000, 'sample_rate': 24000, 'approved': True,
                'assets': [], 'segments_clock': [], 'source_sha256': '',
                'run_status': 'failed', 'error': 'timeout',
                'config': {'backend': 'runninghub', 'base_url': 'https://www.runninghub.ai',
                           'workflow_id': '123', 'instance_type': 'plus', 'seed': 1, 'megapixels': 1.0},
                'segments': [{'index': 0, 'start_sample': 0, 'end_sample': 120000,
                              'edit_frames': 120, 'generation_frames': 120,
                              'job': {'backend': 'runninghub', 'status': 'creating_unknown',
                                      'created': 1234.5, 'directory': str(directory / 'takes' / '0000')}}],
            }
            project.write_plan(root, plan)
            host = types.SimpleNamespace(routes=web.RouteTableDef())
            with patch.dict(sys.modules, {
                'server': types.SimpleNamespace(PromptServer=types.SimpleNamespace(instance=host)),
                'folder_paths': types.SimpleNamespace(get_output_directory=lambda: temp),
            }):
                routes.register()
                app = web.Application()
                app.add_routes(host.routes)
                async with TestClient(TestServer(app)) as client:
                    bad = await client.post(f'/h3talk/project/{pid}/recover',
                                            json={'index': 0, 'confirmed_no_task': True, 'expected_created': 999.0})
                    self.assertEqual(bad.status, 400)
                    ok = await client.post(f'/h3talk/project/{pid}/recover',
                                           json={'index': 0, 'confirmed_no_task': True, 'expected_created': 1234.5})
                    self.assertEqual(ok.status, 200)
                    updated = await ok.json()
                    self.assertEqual(updated['segments'][0]['job']['status'], 'failed')
                    self.assertEqual(updated['segments'][0]['job']['provider_status'], 'UNKNOWN_CLEARED')
                    # Invalid pid on /panel returns 400 rather than unhandled 500.
                    panel_bad = await client.get('/h3talk/project/not-a-valid-id/panel')
                    self.assertEqual(panel_bad.status, 400)

    def test_mv_rh_accepts_vae_decode_tiled_display_inputs_and_aux_load_image(self):
        mv = _load('mv_rh')
        nodes = _load('nodes')
        progress = _load('progress')
        import numpy as np
        graph = {
            '1': {'class_type': 'VAELoader', 'inputs': {'vae_name': 'video.safetensors'}},
            '2': {'class_type': 'VAELoader', 'inputs': {'vae_name': 'audio.safetensors'}},
            '10': {'class_type': 'LoadAudio', 'inputs': {'audio': 'orig.wav', 'audioUI': 'ui'}},
            '11': {'class_type': 'LoadAudio', 'inputs': {'audio': 'voc.wav'}},
            '12': {'class_type': 'LTXVAudioVAEEncode', 'inputs': {'audio': ['11', 0], 'audio_vae': ['2', 0]}},
            '13': {'class_type': 'SolidMask', 'inputs': {'value': 0, 'width': 64, 'height': 64}},
            '14': {'class_type': 'SetLatentNoiseMask', 'inputs': {'samples': ['12', 0], 'mask': ['13', 0]}},
            '15': {'class_type': 'LTXVSeparateAVLatent', 'inputs': {'av_latent': ['20', 1]}},
            '16': {'class_type': 'LTXVConcatAVLatent', 'inputs': {'video_latent': ['15', 0], 'audio_latent': ['14', 0]}},
            '17': {'class_type': 'ConditioningZeroOut', 'inputs': {'conditioning': ['20', 0]}},
            '18': {'class_type': 'LoadImage', 'inputs': {'image': 'old_ref.png'}},
            '19': {'class_type': 'LoadImage', 'inputs': {'image': 'watermark.png'}},
            '20': {'class_type': 'MiniMaxH3ReferenceToVideo', 'inputs': {
                'vae': ['1', 0], 'audio_vae': ['2', 0], 'ref_images.ref_image_0': ['18', 0],
                'ref_audios.ref_audio_0': ['11', 0], 'prompt': '', 'length': 107}},
            '21': {'class_type': 'SelfLiftAvatarH3Sampler', 'inputs': {
                'positive': ['20', 0], 'negative': ['17', 0], 'vae': ['1', 0], 'latent_image': ['16', 0],
                'seed': 7, 'selflift_tiling_plan': 'auto'}},
            '22': {'class_type': 'LTXVSeparateAVLatent', 'inputs': {'av_latent': ['21', 0]}},
            '23': {'class_type': 'VAEDecodeTiled', 'inputs': {'samples': ['22', 0], 'vae': ['1', 0], 'tile_size': 512}},
            '24': {'class_type': 'OverlayWatermark', 'inputs': {'images': ['23', 0], 'overlay': ['19', 0]}},
            '25': {'class_type': 'CreateVideo', 'inputs': {'images': ['23', 0], 'audio': ['10', 0], 'fps': 24}},
            '26': {'class_type': 'SaveVideo', 'inputs': {'video': ['25', 0], 'filename_prefix': 'orig', 'video-preview': 'x'}},
        }
        mapping = mv.binding(graph)
        self.assertEqual(mapping['sampler'], '21')
        audio = {'waveform': [types.SimpleNamespace(numpy=lambda: np.zeros((1, 1000), dtype=np.float32))], 'sample_rate': 24000}
        loaded = [audio, audio, 107, 'prefix', {'visual_type': 'performance', 'paths': []}] + [None] * 6 + ['']
        snapshot = {'remote_graph': graph, 'binding': mapping, 'prompt_source': {'kind': 'literal', 'text': 'hello'}}
        with tempfile.TemporaryDirectory() as temp, patch.object(nodes.LoadSegment, 'load', return_value=loaded), patch.object(progress, 'report'):
            built, _ = mv.build_segment(Path(temp), 'c' * 32, 0, snapshot, Mock(upload=Mock(return_value='up.wav')), Path(temp))
        self.assertNotIn('18', built)
        self.assertIn('19', built)  # Auxiliary LoadImage preserved.

        # validate_output ignores display-only inputs and filename_prefix rewrites.
        actual = copy.deepcopy(built)
        actual['10']['inputs'].pop('audioUI', None)
        actual['21']['inputs']['selflift_tiling_plan'] = '2x1'
        actual['26']['inputs']['filename_prefix'] = 'rewritten'
        actual['26']['inputs'].pop('video-preview', None)
        controller = _load('controller')
        with tempfile.TemporaryDirectory() as temp:
            mp4 = Path(temp) / 'raw.mp4'
            mp4.write_bytes(b'fake-mp4')
            with patch.object(controller, 'probe_video', return_value={'width': 1280, 'height': 720, 'r_frame_rate': '24/1', 'nb_read_frames': '107'}), \
                 patch.object(controller, 'command', return_value=json.dumps({'format': {'tags': {'prompt': json.dumps(actual)}}})):
                audit = mv.validate_output(mp4, built, {'generation_frames': 107}, mapping)
        self.assertTrue(audit['graph_verified'])

    def test_rh_upload_retries_transient_5xx_and_surfaces_4xx_status(self):
        with patch.object(remote, 'api_key', return_value='secret-key'):
            client = remote.Client({'base_url': 'https://www.runninghub.ai', 'workflow_id': '123', 'instance_type': 'plus', 'seed': 1})
        with tempfile.TemporaryDirectory() as temp:
            sample = Path(temp) / 'audio.wav'
            sample.write_bytes(b'RIFF')
            transient = Mock(status_code=502)
            transient.json.return_value = {'msg': 'bad gateway'}
            transient.raise_for_status.side_effect = requests.HTTPError(response=transient)
            ok = Mock(status_code=200)
            ok.raise_for_status.return_value = None
            ok.json.return_value = {'code': 0, 'data': {'fileName': 'ok.wav'}}
            with patch.object(remote.requests, 'post', side_effect=[transient, ok]) as post, \
                 patch.object(remote.time, 'sleep'):
                self.assertEqual(client.upload(sample), 'ok.wav')
            self.assertEqual(post.call_count, 2)

            too_large = Mock(status_code=413)
            too_large.json.return_value = {'msg': 'payload too large'}
            too_large.raise_for_status.side_effect = requests.HTTPError(response=too_large)
            with patch.object(remote.requests, 'post', return_value=too_large) as post, \
                 patch.object(remote.time, 'sleep'):
                with self.assertRaises(remote.RemoteError) as caught:
                    client.upload(sample)
            post.assert_called_once()
            self.assertIn('HTTP 413', str(caught.exception))

    def test_flat_prompt_preserves_trigger_prefix_and_handles_case_insensitively(self):
        flat = _load('talking_rh.flat')
        result = flat.prompt('lockstab.\nIntegrated_multimodal_description:\n[Shot 1] The person speaks.', 141)
        self.assertEqual(result.lower().count('integrated_multimodal_description:'), 1)
        self.assertIn('[Shot 1] lockstab. The person speaks.', result)

    def test_canvas_updates_compatible_allows_seed_change_and_random_noise_reroll(self):
        updates = _load('talking_rh.canvas_updates')
        seeds = _load('segment_seeds')
        prev = {'backend': 'local', 'canvas': {'prompt': {'1': {}}}, 'seed': 101, 'width': 768, 'height': 1376}
        curr = {'backend': 'local', 'canvas': {'prompt': {'1': {}}}, 'seed': 202, 'width': 768, 'height': 1376}
        self.assertTrue(updates.compatible(prev, curr))
        graph = {'9': {'class_type': 'RandomNoise', 'inputs': {'noise_seed': 123}}}
        row = {'reroll_pending': True}
        changed = seeds.apply_seed_overrides(graph, row)
        self.assertIn('9', changed)
        self.assertNotEqual(changed['9'], 123)

    def test_expansion_rejects_link_local_metadata_and_malformed_port_cleanly(self):
        expansion = _load('expansion')
        self.assertFalse(expansion.internal_http_host('169.254.169.254'))
        with self.assertRaisesRegex(ValueError, 'API 主机或端口无效'):
            expansion.save_settings('http://127.0.0.1:notaport/v1', 'k')

    def test_requirements_does_not_force_legacy_mediapipe(self):
        root = Path(__file__).resolve().parents[1]
        lines = [line.strip().lower() for line in (root / 'requirements.txt').read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertFalse(any(line.startswith('mediapipe') for line in lines))


if __name__ == '__main__':
    unittest.main()
