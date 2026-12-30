"""Exercise the patched official bridge against a deterministic HTTP upstream."""
import http.client
import http.server
import importlib.util
import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch


class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ports, cls.payloads = [], []
        cls.finish, cls.finished = threading.Event(), threading.Event()
        cls.fail_models = set()
        cls.failure_status = {}
        cls.response_models = {}
        cls.disconnect_streams = set()
        class Clock:
            now = 0.0
            def __call__(self):
                return self.now
        cls.clock = Clock()
        from model_fallback import ModelRouter
        class FixedRouter(ModelRouter):
            def __init__(self, *args, **kwargs):
                kwargs['clock'] = cls.clock
                super().__init__(*args, **kwargs)
                cls.router = self
        cls.model_router_patch = patch('model_fallback.ModelRouter', FixedRouter)
        cls.model_router_patch.start()
        from admission import AdmissionGate
        class FixedGate(AdmissionGate):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                cls.gate = self
        cls.admission_patch = patch('admission.AdmissionGate', FixedGate)
        cls.admission_patch.start()
        class Upstream(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *args):
                pass
            def do_GET(self):
                if self.path not in ('/v1/models', '/models'):
                    self.send_error(404)
                    return
                models = [{'id': model, 'type': 'chat'} for model in
                          ('Index-Translate-35B-A3B', 'Index-Translate-9B', 'Index-Translate-2B')]
                body = json.dumps({'object': 'list', 'data': models}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                cls.ports.append(self.client_address[1]); cls.payloads.append(body)
                status = {'error':429, 'unavailable':503, 'timeout':504}.get(body.get('model'),200)
                if body.get('model') in cls.fail_models:
                    status = cls.failure_status.get(body.get('model'), 504)
                error, stream = status != 200, body.get('stream', False)
                actual_model = cls.response_models.get(body.get('model'), body.get('model'))
                chunks = [{'id':'chatcmpl-test','object':'chat.completion.chunk','created':1,'model':actual_model,
                           'choices':[{'index':0,'delta':delta,'finish_reason':finish}]}
                          for delta,finish in [({'role':'assistant','content':'ok'},None),({},'stop')]]
                sse = b''.join(('data: '+json.dumps(chunk)+'\n\n').encode() for chunk in chunks)+b'data: [DONE]\n\n'
                if body.get('model') == 'incomplete':sse = ('data: '+json.dumps(chunks[0])+'\n\ndata: [DONE]\n\n').encode()
                content = (b'{"error":"limited"}' if error else sse if stream else
                           json.dumps({'model':actual_model,'choices':[{'message':{'content':'ok'}}]}).encode())
                self.send_response(status)
                self.send_header('Content-Type', 'text/event-stream' if stream else 'application/json')
                self.send_header('Content-Length', str(len(content)))
                if status == 429:
                    self.send_header('Retry-After', cls.retry_after)
                self.end_headers()
                if stream and not error:
                    first, last = content.split(b'data: [DONE]')
                    self.wfile.write(first); self.wfile.flush()
                    if body.get('model') == 'slow-stream':cls.finish.wait(timeout=3)
                    if body.get('model') in cls.disconnect_streams:
                        self.close_connection = True
                        return
                    self.wfile.write(b'data: [DONE]' + last)
                    if body.get('model') == 'slow-stream':cls.finished.set()
                else:
                    self.wfile.write(content)
        cls.upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        spec = importlib.util.spec_from_file_location('index_bridge', os.environ['INDEX_BRIDGE_SCRIPT'])
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        ready, servers = threading.Event(), []
        original = http.server.ThreadingHTTPServer
        class Capture(original):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs); servers.append(self); ready.set()
        cls.patcher = patch.object(module.http.server, 'ThreadingHTTPServer', Capture)
        cls.patcher.start()
        cls.thread = threading.Thread(target=module.run_proxy_server, args=(0, 'http://127.0.0.1:'+str(cls.upstream.server_port)), daemon=True)
        cls.thread.start()
        if not ready.wait(timeout=3):
            raise RuntimeError('Bridge did not start')
        cls.bridge = servers[0]
        cls.url = 'http://127.0.0.1:'+str(cls.bridge.server_port)+'/v1/chat/completions'

    @classmethod
    def tearDownClass(cls):
        cls.finish.set(); cls.bridge.shutdown(); cls.thread.join(timeout=3)
        cls.patcher.stop(); cls.model_router_patch.stop(); cls.admission_patch.stop(); cls.upstream.shutdown(); cls.upstream.server_close()

    def setUp(self):
        deadline = time.monotonic() + 3
        while self.gate.snapshot()["active"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.gate.snapshot()["active"], 0)
        self.clock.now += 10000
        with self.gate.condition:
            self.gate.blocked_until = 0
            self.gate.next_start = 0
            self.gate.limit = self.gate.maximum
            self.gate.failures = 0
            self.gate.successes = 0
        with self.router._lock:
            self.router._successes.clear()
        for model in self.router.snapshot()["models"] + ['test', 'legacy', 'incomplete', 'slow-stream', 'unavailable', 'timeout', 'error']:
            self.router.record_success(model)
        self.__class__.retry_after = '0'
        self.__class__.response_models.clear()
        self.__class__.disconnect_streams.clear()
        self.__class__.finished.clear()
        self.__class__.finish.clear()
        self.__class__.payloads.clear()
        deadline = time.monotonic() + 3
        while self.router.snapshot()["probing"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.router.snapshot()["probing"], [])

    def request(self, **body):
        body.setdefault('messages',[{'role':'user','content':'test'}])
        return urllib.request.urlopen(urllib.request.Request(self.url, json.dumps(body).encode(), {'Content-Type':'application/json'}), timeout=5)

    def test_json_collected_from_upstream_sse(self):
        for _ in range(2):
            with self.request(model='test') as r:
                self.assertEqual(json.load(r)['choices'][0]['message']['content'], 'ok')
        self.assertIs(self.payloads[-1]['chat_template_kwargs']['enable_thinking'], False)
        self.assertEqual(self.payloads[-1]['temperature'], 0)
        self.assertIs(self.payloads[-1]['stream'], True)

    def test_streaming_passthrough_reuses_upstream_connection(self):
        for _ in range(2):
            with self.request(model='test',stream=True) as response:
                self.assertIn(b'data: [DONE]',response.read())
        self.assertEqual(self.ports[-2],self.ports[-1])

    def test_incomplete_stream_is_not_successful_json(self):
        self.clock.now += 1000
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(model='incomplete', messages=[{'role': 'user', 'content': [
                {'type': 'text', 'text': 'test'}, {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AA=='}}]}])
        self.assertEqual(error.exception.code, 502)
        self.assertIn(b'finish reason',error.exception.read())
        error.exception.close()

    def test_z_error_status_retry_after_and_body_pass_through(self):
        self.__class__.retry_after = '7'
        before = len(self.payloads)
        for model, code in [('unavailable',503),('timeout',504),('error',429)]:
            self.clock.now += 1000
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request(model=model)
            with error.exception as r:
                self.assertEqual(r.code, code)
                if code == 429:self.assertEqual(r.headers['Retry-After'], '7')
                self.assertEqual(r.read(), b'{"error":"limited"}')
        self.assertEqual(len(self.payloads), before + 3)

    def test_sse_arrives_before_upstream_finishes(self):
        with self.request(model='slow-stream', stream=True) as r:
            self.assertTrue(r.readline().startswith(b'data: '))
            self.assertFalse(self.finished.is_set())
            self.finish.set()
            self.assertIn(b'data: [DONE]', r.read())

    def test_success_credits_actual_response_model(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.clock.now += 1000
                self.__class__.response_models['test'] = 'Index-Translate-9B'
                before = self.router.snapshot()
                try:
                    with patch.dict(os.environ, {'INDEX_TRANSLATE_STREAM_UPSTREAM': '0' if stream else '1'}):
                        with self.request(model='test', stream=stream) as response:
                            response.read()
                    state = self.router.snapshot()
                    self.assertEqual(state['successes']['test'], 0)
                    self.assertEqual(state['circuits']['test']['failures'],
                                     before['circuits'].get('test', {}).get('failures', 0) + 1)
                    self.assertGreater(state['successes']['Index-Translate-9B'],
                                       before['successes'].get('Index-Translate-9B', 0))
                finally:
                    self.__class__.response_models.pop('test', None)

    def test_unobserved_response_model_is_not_recovery_evidence(self):
        self.__class__.response_models['test'] = None
        try:
            with self.request(model='test') as response:
                self.assertEqual(response.status, 200)
                response.read()
            state = self.router.snapshot()
            self.assertEqual(state['successes']['test'], 0)
            self.assertEqual(state['circuits']['test']['failures'], 1)
        finally:
            self.__class__.response_models.pop('test', None)

    def test_model_catalog_comes_from_upstream(self):
        with urllib.request.urlopen(self.url.replace('/chat/completions', '/models'), timeout=5) as response:
            models = json.load(response)['data']
        self.assertEqual([item['id'] for item in models], [
            'Index-Translate-35B-A3B', 'Index-Translate-9B', 'Index-Translate-2B'])

    def test_fallback_uses_smaller_model_then_recovers_primary(self):
        self.clock.now += 1000
        primary = 'Index-Translate-35B-A3B'
        self.__class__.fail_models.add(primary)
        try:
            before = len(self.payloads)
            with self.request(model=primary) as response:
                result = json.load(response)
            self.assertEqual(result['choices'][0]['message']['content'], 'ok')
            self.assertEqual([item['model'] for item in self.payloads[before:]],
                             [primary, 'Index-Translate-9B'])
            self.clock.now += 1
            before = len(self.payloads)
            with self.request(model=primary) as response:
                json.load(response)
            self.assertEqual([item['model'] for item in self.payloads[before:]], ['Index-Translate-9B'])
        finally:
            self.__class__.fail_models.remove(primary)
        self.clock.now += 60
        before = len(self.payloads)
        with self.request(model=primary) as response:
            json.load(response)
        self.assertEqual([item['model'] for item in self.payloads[before:]], [primary])

    def test_streaming_failure_falls_back_before_response_headers(self):
        self.clock.now += 1000
        primary = 'Index-Translate-35B-A3B'
        self.__class__.fail_models.add(primary)
        try:
            before = len(self.payloads)
            with self.request(model=primary, stream=True) as response:
                self.assertIn(b'data: [DONE]', response.read())
            self.assertEqual([item['model'] for item in self.payloads[before:]], [primary, 'Index-Translate-9B'])
        finally:
            self.__class__.fail_models.remove(primary)

    def test_all_models_cooling_down_returns_retryable_response(self):
        self.clock.now += 1000
        primary = 'Index-Translate-35B-A3B'
        models = [primary, 'Index-Translate-9B', 'Index-Translate-2B']
        self.__class__.fail_models.update(models)
        try:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request(model=primary)
            self.assertEqual(error.exception.code, 504)
            error.exception.close()
            before = len(self.payloads)
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request(model=primary)
            self.assertEqual(error.exception.code, 503)
            self.assertIn(b'No fallback model available', error.exception.read())
            error.exception.close()
            self.assertEqual(len(self.payloads), before)
        finally:
            self.__class__.fail_models.difference_update(models)

    def test_server_error_falls_back_but_quota_does_not(self):
        self.clock.now += 1000
        primary = 'Index-Translate-35B-A3B'
        self.__class__.fail_models.add(primary)
        self.__class__.failure_status[primary] = 500
        try:
            before = len(self.payloads)
            with self.request(model=primary) as response:
                json.load(response)
            self.assertEqual([item['model'] for item in self.payloads[before:]], [primary, 'Index-Translate-9B'])
        finally:
            self.__class__.fail_models.remove(primary)
            self.__class__.failure_status.pop(primary, None)
        self.__class__.retry_after = '7'
        self.clock.now += 1000
        before = len(self.payloads)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(model='error')
        self.assertEqual(error.exception.code, 429)
        self.assertEqual(error.exception.headers['Retry-After'], '7')
        error.exception.close()
        self.assertEqual([item['model'] for item in self.payloads[before:]], ['error'])

    def test_nonchat_endpoint_keeps_request_defaults(self):
        payload = {'model': 'legacy', 'prompt': 'test'}
        request = urllib.request.Request(self.url.replace('/chat/completions', '/completions'),
                                         json.dumps(payload).encode(), {'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(json.load(response)['choices'][0]['message']['content'], 'ok')
        self.assertEqual(self.payloads[-1]['temperature'], 0)
        self.assertIs(self.payloads[-1]['chat_template_kwargs']['enable_thinking'], False)

    def test_midstream_disconnect_does_not_replay_or_fallback(self):
        self.__class__.disconnect_streams.add('Index-Translate-35B-A3B')
        before = len(self.payloads)
        data = b''
        with self.request(model='Index-Translate-35B-A3B', stream=True) as response:
            try:
                data = response.read()
            except (http.client.IncompleteRead, ConnectionResetError):
                pass
        self.assertNotIn(b'data: [DONE]', data)
        self.assertEqual([item['model'] for item in self.payloads[before:]], ['Index-Translate-35B-A3B'])

    def test_client_disconnect_releases_recovery_probe(self):
        primary = 'Index-Translate-35B-A3B'
        self.clock.now += 1000
        self.__class__.fail_models.add(primary)
        try:
            with self.request(model=primary) as response:
                json.load(response)
        finally:
            self.__class__.fail_models.remove(primary)
        self.clock.now += 60
        self.__class__.disconnect_streams.add(primary)
        request = urllib.request.Request(self.url, json.dumps({
            'model': primary, 'messages': [{'role': 'user', 'content': 'test'}], 'stream': True,
        }).encode(), {'Content-Type': 'application/json'})
        response = urllib.request.urlopen(request, timeout=5)
        response.close()
        for _ in range(100):
            if primary not in self.router.snapshot()['probing']:
                break
            time.sleep(0.01)
        self.assertNotIn(primary, self.router.snapshot()['probing'])
        self.assertTrue(self.router.reserve_probe(primary))
        self.router.release_probe(primary)

    def test_vision_request_never_uses_text_only_fallback(self):
        self.clock.now += 1000
        before = len(self.payloads)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(model='timeout', messages=[{'role': 'user', 'content': [
                {'type': 'text', 'text': 'translate'}, {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AA=='}}]}])
        self.assertEqual(error.exception.code, 504)
        error.exception.close()
        self.assertEqual([item['model'] for item in self.payloads[before:]], ['timeout'])


if __name__ == '__main__':
    unittest.main()
