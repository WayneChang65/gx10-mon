#!/usr/bin/env python3
"""Tests for the standalone benchmark CLI, using only the standard library."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
SOURCE = PROJECT / "cli" / "llm_speed_test.py"
spec = __import__("importlib.util").util.spec_from_file_location("llm_speed_test", SOURCE)
bench = __import__("importlib.util").util.module_from_spec(spec)
spec.loader.exec_module(bench)


class StreamParsingTests(unittest.TestCase):
    def response(self, events, content_type="text/event-stream"):
        body = "".join(events).encode()
        headers = {"content-type": content_type}
        return FakeResponse(body, headers)

    def test_reasoning_content_and_answer_are_separate(self):
        events = [
            'data: {"choices":[{"delta":{"reasoning":"think"}}]}\n\n',
            'data: {"choices":[{"delta":{"reasoning_content":" more","content":" answer"}}]}\n\n',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":20,"completion_tokens":3}}\n\n',
            "data: [DONE]\n\n",
        ]
        with mock.patch.object(bench.urllib.request, "urlopen", return_value=self.response(events)), \
             mock.patch.object(bench.time, "perf_counter", side_effect=[10.0, 10.05, 10.1, 10.2, 10.3, 10.4]):
            result = bench.stream_request("http://model", None, "/v1/chat/completions", {}, 5)
        self.assertEqual(result["reasoning_chars"], 10)
        self.assertEqual(result["content_chars"], 7)
        self.assertEqual(result["usage"]["completion_tokens"], 3)
        self.assertEqual(result["first_output_field"], "reasoning")
        self.assertEqual(result["t_first"], 10.1)
        self.assertEqual(result["t_last"], 10.2)

    def test_finish_only_stream_preserves_prefill_ttft_without_output(self):
        events = [
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":20,"completion_tokens":1}}\n\n',
            "data: [DONE]\n\n",
        ]
        with mock.patch.object(bench.urllib.request, "urlopen", return_value=self.response(events)), \
             mock.patch.object(bench.time, "perf_counter", side_effect=[10.0, 10.2, 10.3]):
            result = bench.stream_request("http://model", None, "/v1/chat/completions", {}, 5)
        self.assertEqual(result["first_output_field"], "finish-only-chunk")
        self.assertAlmostEqual(result["t_first"] - result["t0"], 0.2)
        self.assertEqual(result["reasoning_chars"], 0)
        self.assertEqual(result["content_chars"], 0)

    def test_non_stream_json_uses_reported_usage(self):
        event = json.dumps({
            "choices": [{"message": {"content": "answer", "reasoning": "think"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 3},
        })
        with mock.patch.object(bench.urllib.request, "urlopen", return_value=self.response([event], "application/json")), \
             mock.patch.object(bench.time, "perf_counter", side_effect=[10.0, 10.1, 10.2, 10.3]):
            result = bench.stream_request("http://model", None, "/v1/chat/completions", {}, 5)
        self.assertTrue(result["non_stream"])
        self.assertEqual(result["content_chars"], 6)
        self.assertEqual(result["usage"]["completion_tokens"], 3)

    def test_malformed_event_is_recorded_not_silently_accepted(self):
        events = [
            "data: {broken}\n\n",
            'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
        ]
        with mock.patch.object(bench.urllib.request, "urlopen", return_value=self.response(events)):
            result = bench.stream_request("http://model", None, "/v1/chat/completions", {}, 5)
        self.assertEqual(result["malformed_events"], 1)


class MetricTests(unittest.TestCase):
    def test_missing_time_counters_produce_no_engine_speed(self):
        delta = {
            "prompt_tokens_total": 100,
            "generation_tokens_total": 20,
            "request_prefill_time_seconds_sum": None,
            "request_decode_time_seconds_sum": None,
        }
        self.assertEqual(bench.engine_speeds(delta, "prefill")[:2], (100, None))
        self.assertIsNotNone(bench.engine_speeds(delta, "prefill")[2])
        self.assertEqual(bench.engine_speeds(delta, "decode")[:2], (20, None))
        self.assertIsNotNone(bench.engine_speeds(delta, "decode")[2])

    def test_negative_counter_invalidates_engine_speed(self):
        delta = {"prompt_tokens_total": -1}
        _, speed, note = bench.engine_speeds(delta, "prefill")
        self.assertIsNone(speed)
        self.assertIn("negative", note)


class SummaryTests(unittest.TestCase):
    def test_summary_keeps_success_and_failure_rounds(self):
        rows = [
            {"round": 1, "measured": True, "status": "ok", "ttft_s": 1.0, "client_decode_tps": 10.0},
            {"round": 2, "measured": True, "status": "err", "error": "timeout"},
            {"round": 3, "measured": True, "status": "ok", "ttft_s": 3.0, "client_decode_tps": 20.0},
        ]
        summary = bench.summarize_rounds(rows)
        self.assertEqual(summary["successes"], 2)
        self.assertEqual(summary["failures"], 1)
        self.assertEqual(summary["ttft_s"]["mean"], 2.0)
        self.assertEqual(summary["client_decode_tps"]["median"], 15.0)


class FakeResponse:
    def __init__(self, body, headers):
        self.body = body
        self.headers = headers
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body

    def __iter__(self):
        return iter(self.body.splitlines(keepends=True))


class ThinkingClassificationTests(unittest.TestCase):
    """thinking_actual must separate the normal Think=off path from states
    that genuinely deserve a warning or remain ambiguous."""

    def test_think_off_without_reasoning_is_confirmed_off(self):
        rows = [{"status": "ok", "reasoning_tokens": 0}, {"status": "ok", "reasoning_tokens": 0}]
        self.assertEqual(bench.classify_thinking(False, rows), "off-confirmed")

    def test_think_off_with_observed_reasoning_is_unexpected_on(self):
        rows = [{"status": "ok", "reasoning_tokens": 0}, {"status": "ok", "reasoning_tokens": 42}]
        self.assertEqual(bench.classify_thinking(False, rows), "unexpected-on")

    def test_think_on_with_observed_reasoning_is_confirmed_on(self):
        rows = [{"status": "ok", "reasoning_tokens": 7}]
        self.assertEqual(bench.classify_thinking(True, rows), "on-confirmed")

    def test_think_on_without_reasoning_is_unconfirmed(self):
        rows = [{"status": "ok", "reasoning_tokens": 0}]
        self.assertEqual(bench.classify_thinking(True, rows), "unconfirmed")

    def test_error_rounds_do_not_count_as_observed(self):
        rows = [{"status": "err", "reasoning_tokens": 9}, {"status": "ok", "reasoning_tokens": 0}]
        self.assertEqual(bench.classify_thinking(True, rows), "unconfirmed")

    def test_missing_reasoning_field_treated_as_zero(self):
        rows = [{"status": "ok"}]
        self.assertEqual(bench.classify_thinking(False, rows), "off-confirmed")


class PruneResultsTests(unittest.TestCase):
    def make_file(self, d, name, mtime):
        p = d / name
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (mtime, mtime))
        return p

    def test_keeps_newest_and_deletes_oldest(self):
        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path
            d = Path(tmp)
            base = 1_000_000
            for i in range(5):
                self.make_file(d, f"bench-{1000000+i}-abcd1234.json", base + i)
            removed = bench.prune_results(d, keep=2)
            self.assertEqual(len(removed), 3)
            left = sorted(p.name for p in d.iterdir())
            # newest two by mtime survive
            self.assertEqual(left, ["bench-1000003-abcd1234.json", "bench-1000004-abcd1234.json"])

    def test_leaves_non_matching_files_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path
            d = Path(tmp)
            base = 1_000_000
            for i in range(4):
                self.make_file(d, f"bench-{1000000+i}-abcd1234.json", base + i)
            keep_out = self.make_file(d, "notes.json", base - 50)
            rogue = self.make_file(d, "bench-hack-notjson", base - 60)
            short = self.make_file(d, "bench-99-abcd1234.json", base - 70)
            removed = bench.prune_results(d, keep=1)
            self.assertEqual(len(removed), 3)
            self.assertTrue(keep_out.exists(), "non-bench file must survive")
            self.assertTrue(rogue.exists(), "malformed name must survive")
            self.assertTrue(short.exists(), "too-short ts segment must survive")
            self.assertTrue(any(p.name.startswith("bench-1000003") for p in d.iterdir()))

    def test_keep_zero_or_negative_disables(self):
        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path
            d = Path(tmp)
            for i in range(3):
                self.make_file(d, f"bench-{1000000+i}-abcd1234.json", 1_000_000 + i)
            self.assertEqual(bench.prune_results(d, keep=0), [])
            self.assertEqual(bench.prune_results(d, keep=-1), [])
            self.assertEqual(len(list(d.iterdir())), 3, "nothing deleted when disabled")


class BasaltMetricsTests(unittest.TestCase):
    """Basalt /metrics is JSON, not Prometheus; the adapter maps "totals" into
    the shared counter schema so engine_speeds deltas work unchanged."""

    def snapshot(self, prompt=1000, written=200, prompt_ms=500.0, decode_ms=4000.0,
                 reused=800, active=1):
        return {
            "totals": {"prompt": prompt, "written": written, "reused": reused,
                       "prompt_ms": prompt_ms, "decode_ms": decode_ms},
            "live": {"slots": {"active": active}},
        }

    def test_json_totals_map_to_shared_counter_names(self):
        m = bench.basalt_metrics(self.snapshot())
        self.assertIsNotNone(m)
        self.assertEqual(m["prompt_tokens_total"], 1000)
        self.assertEqual(m["generation_tokens_total"], 200)
        self.assertAlmostEqual(m["request_prefill_time_seconds_sum"], 0.5)
        self.assertAlmostEqual(m["request_decode_time_seconds_sum"], 4.0)
        self.assertEqual(m["prefix_cache_hits_total"], 800)
        self.assertIsNone(m["request_queue_time_seconds_sum"])

    def test_engine_speeds_survive_a_delta(self):
        before = bench.basalt_metrics(self.snapshot())
        after = bench.basalt_metrics(self.snapshot(
            prompt=3000, written=400, prompt_ms=1250.0, decode_ms=8000.0, reused=2600))
        delta = bench.metric_delta(before, after)
        tokens, speed, note = bench.engine_speeds(delta, "prefill")
        self.assertIsNone(note)
        self.assertEqual(tokens, 2000)
        self.assertAlmostEqual(speed, 2000 / 0.75, places=6)
        tokens, speed, note = bench.engine_speeds(delta, "decode")
        self.assertIsNone(note)
        self.assertEqual(tokens, 200)
        self.assertAlmostEqual(speed, 50.0, places=6)

    def test_scrape_accepts_json_body(self):
        body = json.dumps(self.snapshot())
        with mock.patch.object(bench, "http_get", return_value=(200, body)):
            m = bench.scrape_metrics("http://x", "", 5)
        self.assertIsNotNone(m)
        self.assertEqual(m["generation_tokens_total"], 200)

    def test_garbage_json_and_prometheus_passthrough(self):
        with mock.patch.object(bench, "http_get", return_value=(200, "{not json")):
            self.assertIsNone(bench.scrape_metrics("http://x", "", 5))
        with mock.patch.object(bench, "http_get", return_value=(200, "unrelated text")):
            self.assertIsNone(bench.scrape_metrics("http://x", "", 5))
        prom = "vllm:prompt_tokens_total 7\nvllm:request_prefill_time_seconds_sum 0.5\n"
        with mock.patch.object(bench, "http_get", return_value=(200, prom)):
            m = bench.scrape_metrics("http://x", "", 5)
        self.assertEqual(m["prompt_tokens_total"], 7.0)


if __name__ == "__main__":
    unittest.main()
