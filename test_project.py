import json
import os
import unittest
from unittest.mock import patch
import index
import rostelecom
import common
import push_config
from tempfile import TemporaryDirectory

class ProjectTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'YANDEX_USER_ID': 'test', 'DRY_RUN': '1', 'METER_TEST_MODE': '0'})
        env.start()
        self.addCleanup(env.stop)
        flat = patch.object(rostelecom, "get_flat_id", return_value=1)
        flat.start()
        self.addCleanup(flat.stop)
        self.server_devices = [{'id': 42, 'name': 'Домофон', 'code': True}]
        for module in (index, rostelecom):
            mock = patch.object(module, 'get_intercoms', side_effect=lambda **kwargs: self.server_devices)
            mock.start()
            self.addCleanup(mock.stop)
        self.devices = {'rt-intercom-42': {'id': 42, 'name': 'Домофон'}}

    def test_door_state_five_seconds(self):
        with TemporaryDirectory() as state_dir, patch.dict(os.environ, {"STATE_DIR": state_dir}):
            with patch.object(common, "time", return_value=100):
                common.mark_door_open(42)
            for now, expected in [(100, True), (104.999, True), (105, False), (110, False)]:
                with patch.object(common, "time", return_value=now):
                    self.assertEqual(common.is_door_open(42), expected)

    def test_discovery(self):
        door, = index.discovery_payload(self.devices)['devices']
        self.assertEqual(door['type'], 'devices.types.openable.intercom')
        self.assertEqual([x['type'] for x in door['capabilities']], [index.ON_OFF_CAPABILITY])
        self.assertEqual([x['parameters']['instance'] for x in door['properties']], ['button', 'meter'])

    def test_meter(self):
        with patch.object(index, 'get_or_create_temporary_code', return_value='12345'):
            self.assertEqual(index.read_meter_value(), 12345)
        self.assertEqual(index.read_meter_value(), 0)

    def test_meter_diagnostic(self):
        with patch.dict(os.environ, {'METER_TEST_MODE': '1'}):
            with patch.object(index, 'get_or_create_temporary_code') as read:
                self.assertEqual(index.read_meter_value(), 12345)
                read.assert_not_called()

    def test_query_once_for_all_doors(self):
        self.server_devices.append({'id': 43, 'name': 'Калитка'})
        request = {'request_type': 'query', 'payload': {'devices': [
            {'id': 'rt-intercom-42'}, {'id': 'rt-intercom-43'}, {'id': 'rt-temporary-code'}]}}
        with patch.object(index, 'is_authorized', return_value=True), patch.object(index, 'get_or_create_temporary_code', return_value='54321') as read:
            states = index.handle_smart_home(request)['payload']['devices']
            read.assert_called_once()
            self.assertEqual([d['properties'][0]['state']['value'] for d in states[:2]], [54321, 54321])
            self.assertEqual(states[2]['error_code'], 'DEVICE_NOT_FOUND')

    def test_read_temporary_codes(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        def item(code, flat, start, end):
            return {"type": "temporary", "code": code, "flat": {"id": flat},
                    "begin_at": (now + timedelta(hours=start)).isoformat(),
                    "expires_at": (now + timedelta(hours=end)).isoformat()}
        items = [item("11111", 1, -3, -1), item("22222", 2, -1, 1),
                 item("33333", 1, 1, 2), item("44444", 1, -2, 1),
                 item("12345", 1, -1, 1)]
        with patch.dict(os.environ, {"DRY_RUN": "0"}):
            with patch.object(rostelecom, "rt_request", return_value={"data": {"items": items}}) as request:
                self.assertEqual(rostelecom.read_temporary_code(), "12345")
                request.assert_called_once_with("/api/v3/app/devices/codes?types=temporary")
            with patch.object(rostelecom, "rt_request", return_value={"data": {"items": items[:3]}}):
                self.assertEqual(rostelecom.read_temporary_code(), "")
            with patch.object(rostelecom, "rt_request", return_value={"data": {"items": []}}):
                self.assertEqual(rostelecom.read_temporary_code(), "")

    def test_existing_code_is_preserved(self):
        with patch.dict(os.environ, {"DRY_RUN": "0"}), patch.object(rostelecom, "read_temporary_code", return_value="12345"), patch.object(rostelecom, "generate_code") as generate:
            self.assertEqual(rostelecom.get_or_create_temporary_code(), "12345")
            generate.assert_not_called()

    def test_missing_code_is_created_without_delete(self):
        with patch.dict(os.environ, {"DRY_RUN": "0"}), patch.object(rostelecom, "rt_request", side_effect=[{"data": {"items": []}}, {"data": {"code": "54321"}}]) as request:
            self.assertEqual(rostelecom.get_or_create_temporary_code(), "54321")
            self.assertEqual(request.call_count, 2)
            request.assert_called_with("/api/v3/app/devices/codes/generate", "POST", {"flat_id": 1, "devices_ids": [42]})

    def test_read_failure_does_not_create_code(self):
        with patch.dict(os.environ, {"DRY_RUN": "0"}), patch.object(rostelecom, "read_temporary_code", side_effect=ValueError("API error")), patch.object(rostelecom, "generate_code") as generate:
            with self.assertRaises(ValueError):
                rostelecom.get_or_create_temporary_code()
            generate.assert_not_called()

    def test_meter_error(self):
        with patch.object(index, 'get_or_create_temporary_code', side_effect=ValueError('API error')):
            state = index.device_state('rt-intercom-42', self.devices['rt-intercom-42'], index.read_meter_value())
            self.assertNotIn('properties', state)
            self.assertEqual(state['capabilities'][0]['type'], index.ON_OFF_CAPABILITY)

    def test_removed_sensor_action(self):
        result = index.run_actions([{'id': 'rt-temporary-code'}], self.devices)
        self.assertEqual(result[0]['action_result']['error_code'], 'DEVICE_NOT_FOUND')

    def test_open(self):
        request = {'id': 'rt-intercom-42', 'capabilities': [{'type': index.ON_OFF_CAPABILITY, 'state': {'instance': 'on', 'value': True}}]}
        with patch.object(index, 'open_door') as open_door:
            index.run_actions([request], self.devices)
            open_door.assert_called_once_with(42)

    def test_push(self):
        from time import time
        from uuid import uuid4
        payload = {'data': {'push_type': 'wss', 'device_id': 42, 'request_id': str(uuid4()), 'call_created_at': int(time()*1000)}}
        with patch.object(index, 'send_button_click') as callback:
            self.assertEqual(index.process_rt_push(payload), 'ok')
            self.assertEqual(index.process_rt_push(payload), 'duplicate')
            callback.assert_called_once_with(42)

    def test_voice_removed(self):
        self.assertEqual(index.handler({'session': {}}, None), {'error': 'Unsupported request'})

    def test_auth_required(self):
        with patch.object(index, 'is_authorized', return_value=False):
            self.assertEqual(index.handle_smart_home({'request_type': 'action'})['payload']['error_code'], 'ACCOUNT_LINKING_ERROR')

    def test_camera_discovery(self):
        device = dict(self.devices['rt-intercom-42'], camera_uid='12345678-1234-1234-1234-123456789abc')
        door, = index.discovery_payload({'rt-intercom-42': device})['devices']
        self.assertEqual(door['capabilities'][1]['type'], index.VIDEO_STREAM_CAPABILITY)
        self.assertEqual(door['capabilities'][1]['parameters'], {'protocols': ['hls']})

    def test_camera_action(self):
        device = dict(self.devices['rt-intercom-42'], camera_uid='12345678-1234-1234-1234-123456789abc')
        request = {'id': 'rt-intercom-42', 'capabilities': [{'type': index.VIDEO_STREAM_CAPABILITY, 'state': {'instance': 'get_stream', 'value': {'protocols': ['hls']}}}]}
        with patch.object(index, 'camera_stream_url', return_value='https://test.camera.rt.ru/stream') as stream, patch.object(index, 'open_door') as open_door:
            result = index.run_actions([request], {'rt-intercom-42': device})
            self.assertEqual(result[0]['capabilities'][0]['state']['value']['protocol'], 'hls')
            stream.assert_called_once_with(device['camera_uid'])
            open_door.assert_not_called()
            result = index.run_actions([request], self.devices)
            self.assertEqual(result[0]['action_result']['error_code'], 'INVALID_ACTION')

    def test_camera_url(self):
        uid = '12345678-1234-1234-1234-123456789abc'
        camera = {'uid': uid, 'streamerUrl': 'https://test.camera.rt.ru', 'streamerToken': 'test-token'}
        with patch.object(rostelecom, 'rt_headers', return_value={}), patch.object(rostelecom, 'fetch_json', return_value={'data': [camera]}):
            self.assertIn('/stream/' + uid + '/live.mp4?', rostelecom.camera_stream_url(uid))
            camera['streamerUrl'] = 'https://example.org'
            with self.assertRaises(ValueError):
                rostelecom.camera_stream_url(uid)

class DynamicDiscoveryTests(unittest.TestCase):
    def setUp(self):
        rostelecom.intercom_cache = None
        self.addCleanup(setattr, rostelecom, 'intercom_cache', None)
        self.raw = {'id': '42', 'device_type': 'intercom', 'is_active': True,
                    'name_by_company': 'Door', 'name_by_user': 'My door',
                    'camera_id': '12345678-1234-1234-1234-123456789abc',
                    'capabilities': [{'name': 'open_door', 'setup': True},
                                     {'name': 'temporary_key', 'setup': True}]}

    def test_dynamic_list_and_cache(self):
        inactive = dict(self.raw, id='43', is_active=False)
        with patch.object(rostelecom, 'rt_request', return_value={'data': {'devices': [self.raw, inactive]}}) as request:
            result = rostelecom.get_intercoms()
            self.assertEqual(result, [{'id': 42, 'name': 'My door', 'camera_uid': self.raw['camera_id'], 'code': True}])
            self.assertEqual(rostelecom.get_intercoms(), result)
            request.assert_called_once_with('/api/v2/app/devices/intercom')
            rostelecom.get_intercoms(force_refresh=True)
            self.assertEqual(request.call_count, 2)

    def test_discovery_error_not_empty_success(self):
        with patch.object(index, 'is_authorized', return_value=True), patch.object(index, 'get_intercoms', side_effect=ValueError('bad response')):
            result = index.handle_smart_home({'request_type': 'discovery'})
            self.assertEqual(result['payload'], {'error_code': 'INTERNAL_ERROR'})

class FlatAndCredentialsTests(unittest.TestCase):
    def setUp(self):
        rostelecom.flat_cache = None
        self.addCleanup(setattr, rostelecom, 'flat_cache', None)

    def profile(self, ids):
        return {'data': {'buildings': [{'entrances': [{'floors': [
            {'flats': [{'id': flat_id} for flat_id in ids]}
        ]}]}]}}

    def test_flat_id_and_cache(self):
        with patch.object(rostelecom, 'rt_request', return_value=self.profile([1, 1])) as request:
            self.assertEqual(rostelecom.get_flat_id(), 1)
            self.assertEqual(rostelecom.get_flat_id(), 1)
            request.assert_called_once_with('/api/v3/app/users/current')

    def test_flat_cache_expiry(self):
        with patch.object(rostelecom, 'rt_request', side_effect=[self.profile([1]), self.profile([2])]):
            self.assertEqual(rostelecom.get_flat_id(), 1)
            rostelecom.flat_cache_time -= rostelecom.FLAT_CACHE_SECONDS
            self.assertEqual(rostelecom.get_flat_id(), 2)

    def test_ambiguous_or_missing_flat(self):
        for ids in ([], [1, 2], [0]):
            with patch.object(rostelecom, 'rt_request', return_value=self.profile(ids)):
                with self.assertRaises(ValueError):
                    rostelecom.get_flat_id()
                self.assertIsNone(rostelecom.flat_cache)

    def test_profile_failure(self):
        with patch.object(rostelecom, 'rt_request', side_effect=ValueError('API error')):
            with self.assertRaises(ValueError):
                rostelecom.get_flat_id()
            self.assertIsNone(rostelecom.flat_cache)

    def test_push_credentials_json(self):
        credentials = {'endpoint': 'https://example.test/?push_secret=test', 'webpush': {'auth': 'test'}}
        raw = json.dumps(credentials)
        with patch.dict(os.environ, {'RT_PUSH_CREDENTIALS': raw}):
            self.assertEqual(push_config.load_credentials(), credentials)

    def test_invalid_credentials(self):
        for value in ('base64:e30=', 'invalid JSON', '[]'):
            with patch.dict(os.environ, {'RT_PUSH_CREDENTIALS': value}):
                with self.assertRaises(ValueError):
                    push_config.load_credentials()

if __name__ == '__main__':
    unittest.main()
