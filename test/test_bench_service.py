import argparse
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cli"))
from http.server import ThreadingHTTPServer

import llm_speed_test as bench


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.args = bench.build_parser().parse_args([
            "--serve", "--listen", "127.0.0.1:0", "--output-dir", self.temp.name,
        ])
        self.service = bench.BenchmarkService(self.args)

    def tearDown(self):
        self.temp.cleanup()

    def test_models_endpoint_is_delegated_to_cli(self):
        response = mock.Mock()
        response.read.return_value = json.dumps({"data": [{"id": "model-a"}]}).encode()
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *args: False
        with mock.patch.object(bench.urllib.request, "urlopen", return_value=response) as request:
            models = self.service.models("http://model", "")
        self.assertEqual(models, ["model-a"])
        self.assertIn("/v1/models", request.call_args.args[0].full_url)

    def test_models_endpoint_uses_post_body_without_api_key_in_url(self):
        response = mock.Mock()
        response.read.return_value = json.dumps({"data": [{"id": "model-a"}]}).encode()
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *args: False
        with mock.patch.object(bench.urllib.request, "urlopen", return_value=response) as request:
            models = self.service.models("http://model", "secret-value")
        self.assertEqual(models, ["model-a"])
        self.assertEqual(request.call_args.args[0].full_url, "http://model/v1/models")
        self.assertNotIn("secret", request.call_args.args[0].full_url)

    def test_run_uses_cli_and_does_not_calculate_speed(self):
        result = {"config": {}, "rounds": [], "summary": {"failures": 0}}
        with mock.patch.object(bench, "run_benchmark", return_value=result) as run, \
             mock.patch.object(bench, "write_result", return_value=None), \
             mock.patch.object(bench, "http_get", return_value=(200, '{"data":[{"id":"model-a"}]}')):
            response = self.service.run({
                "endpoint": "http://model", "model": "model-a", "maxTokens": 16,
                "promptWords": 50, "rounds": 1, "warmup": 0,
            })
        self.assertIs(response, result)
        args = run.call_args.args[0]
        self.assertEqual(args.rounds, 1)
        self.assertEqual(args.warmup, 0)
        self.assertEqual(args.max_tokens, 16)
        self.assertFalse(hasattr(self.service, "client_decode_tps"))

    def test_models_route_accepts_post_body(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), bench.make_handler(self.service))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps({"endpoint": "http://model", "apiKey": "secret-value"}).encode()
            request = bench.urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/models",
                data=body, method="POST", headers={"Content-Type": "application/json"},
            )
            with mock.patch.object(self.service, "models", return_value=["model-a"]) as models:
                with bench.urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(json.loads(response.read()), {"models": ["model-a"]})
            models.assert_called_once_with("http://model", "secret-value")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_zero_warmup_is_preserved(self):
        with mock.patch.object(bench, "run_benchmark", return_value={"summary": {"failures": 0}}), \
             mock.patch.object(bench, "write_result", return_value=None), \
             mock.patch.object(bench, "http_get", return_value=(200, '{"data":[{"id":"model-a"}]}')):
            self.service.run({"endpoint": "http://model", "model": "model-a", "warmup": 0, "rounds": 1})
        self.assertEqual(self.service.args.warmup, 1)


if __name__ == "__main__":
    unittest.main()
