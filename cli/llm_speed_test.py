#!/usr/bin/env python3
"""Portable, standard-library LLM prefill/decode benchmark CLI."""

import argparse
import json
import os
from pathlib import Path
import random
import re
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

METRIC_NAMES = (
    "prompt_tokens_total",
    "generation_tokens_total",
    "request_prefill_time_seconds_sum",
    "request_decode_time_seconds_sum",
    "request_queue_time_seconds_sum",
    "prefix_cache_hits_total",
    "prefix_cache_queries_total",
    "num_requests_running",
)
WORDS = (
    "the quick brown fox jumps over a lazy dog while sailors measure distant "
    "harbors and engineers calibrate quiet turbines beneath a steady sky "
    "coffee cups gather warm condensation on wooden tables and afternoon "
    "trains rattle through small towns where maples turn amber early "
    "library lamps glow softly behind rows of patient encyclopedias and "
    "morning gulls trace slow circles above the fishing pier again"
).split()


class StreamError(Exception):
    pass


def finite_number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def http_get(url, api_key=None, timeout=10):
    request = urllib.request.Request(url)
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read().decode("utf-8", "replace")


def basalt_metrics(payload):
    """Map a Basalt /metrics JSON document onto the shared counter schema.

    Basalt reports cumulative engine truth under "totals"; queue time is not
    exposed. Token-reuse counters are mapped so the cache-hit ratio reads as
    reused prompt tokens over total prompt tokens."""
    totals = payload.get("totals") if isinstance(payload, dict) else None
    if not isinstance(totals, dict) or not isinstance(totals.get("prompt"), (int, float)):
        return None

    def to_seconds(ms):
        return ms / 1000.0 if isinstance(ms, (int, float)) else None

    slots = ((payload.get("live") or {}).get("slots") or {}).get("active")
    return {
        "prompt_tokens_total": totals.get("prompt"),
        "generation_tokens_total": totals.get("written"),
        "request_prefill_time_seconds_sum": to_seconds(totals.get("prompt_ms")),
        "request_decode_time_seconds_sum": to_seconds(totals.get("decode_ms")),
        "request_queue_time_seconds_sum": None,
        "prefix_cache_hits_total": totals.get("reused"),
        "prefix_cache_queries_total": totals.get("prompt"),
        "num_requests_running": slots if isinstance(slots, (int, float)) else None,
    }


def scrape_metrics(base_url, api_key, timeout=10):
    try:
        status, text = http_get(base_url + "/metrics", api_key, timeout)
    except Exception:
        return None
    if status != 200 or not text:
        return None
    if text.lstrip().startswith("{"):
        try:
            return basalt_metrics(json.loads(text))
        except ValueError:
            return None
    if not re.search(r"^(?:vllm|tensorfold):", text, re.MULTILINE):
        return None
    metrics = {}
    for name in METRIC_NAMES:
        values = re.findall(
            rf"^(?:vllm|tensorfold):{name}(?:\{{[^}}]*\}})?\s+([0-9.eE+-]+)\s*$",
            text,
            re.MULTILINE,
        )
        metrics[name] = sum(float(value) for value in values) if values else None
    return metrics


def metric_delta(before, after):
    if before is None or after is None:
        return None
    return {
        name: None if before.get(name) is None or after.get(name) is None
        else after[name] - before[name]
        for name in METRIC_NAMES
    }


def _parts_from_fields(fields):
    reasoning = finite_number(len(fields.get("reasoning") or "")) + finite_number(len(fields.get("reasoning_content") or ""))
    content = finite_number(len(fields.get("content") or ""))
    if fields.get("text") is not None:
        content += len(fields["text"])
    return int(reasoning), int(content)


def _first_output(fields):
    if fields.get("text"):
        return "text"
    for name in ("reasoning", "reasoning_content", "content"):
        if fields.get(name):
            return name
    return None


def stream_request(base_url, api_key, path, payload, timeout):
    """Measure one response; never persist prompts, responses, or credentials."""
    request = urllib.request.Request(
        base_url + path,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    started = time.perf_counter()
    first = last = None
    first_field = None
    reasoning_chars = content_chars = chunks = malformed = 0
    usage = None
    non_stream = False
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content_type = response.headers.get("content-type", "")
            non_stream = "text/event-stream" not in content_type
            first_chunk_at = None
            if non_stream:
                document = json.loads(response.read().decode("utf-8", "replace"))
                events = [document]
            else:
                events = response
            for raw in events:
                if non_stream:
                    document = raw
                else:
                    if first_chunk_at is None:
                        first_chunk_at = time.perf_counter()
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        document = json.loads(data)
                    except json.JSONDecodeError:
                        malformed += 1
                        continue
                if isinstance(document.get("usage"), dict):
                    usage = document["usage"]
                choices = document.get("choices") or []
                for choice in choices:
                    if non_stream:
                        fields = choice.get("message") or {}
                    else:
                        fields = choice.get("delta") or {}
                        if fields and not any(fields.get(name) for name in ("text", "reasoning", "reasoning_content", "content")):
                            fields = choice
                    reasoning, content = _parts_from_fields(fields)
                    reasoning_chars += reasoning
                    content_chars += content
                    field = _first_output(fields)
                    if field:
                        observed = time.perf_counter()
                        if first is None:
                            first = observed
                            first_field = field
                        last = observed
                        chunks += 1
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:400]
        raise StreamError(f"HTTP {error.code}: {detail}") from None
    except urllib.error.URLError as error:
        raise StreamError(f"connection error: {error.reason}") from None
    except (TimeoutError, json.JSONDecodeError) as error:
        raise StreamError(f"invalid or timed out response: {error}") from None
    finished = time.perf_counter()
    if first is None or last is None:
        if first_chunk_at is not None and chunks == 0 and not non_stream:
            first = last = first_chunk_at
            first_field = "finish-only-chunk"
            chunks = 1
        else:
            raise StreamError("stream returned no output tokens or finish-only chunk")
    reported_completion = finite_number((usage or {}).get("completion_tokens"))
    return {
        "t0": started,
        "t_first": first,
        "t_last": last,
        "http_wall": finished - started,
        "first_output_field": first_field,
        "reasoning_chars": reasoning_chars,
        "content_chars": content_chars,
        "n_chunks": chunks,
        "usage": usage,
        "usage_source": "server" if usage else "estimated",
        "reported_completion_tokens": reported_completion,
        "malformed_events": malformed,
        "non_stream": non_stream,
    }


def build_prompt(target_words, rng):
    filler = " ".join(rng.choice(WORDS) for _ in range(target_words))
    return (
        f"Benchmark passage {uuid.uuid4().hex[:12]}: {filler}\n"
        "Question: Write a detailed summary of the passage above in about 200 words."
    )


def run_phase(base_url, api_key, model, endpoint, prompt, max_tokens, capabilities, timeout, notes):
    path = "/v1/chat/completions" if endpoint == "chat" else "/v1/completions"
    attempts = []
    for _ in range(3):
        payload = {
            "model": model,
            "stream": True,
            "max_tokens": max_tokens,
            "temperature": 0.0,
        }
        if endpoint == "chat":
            payload["messages"] = [{"role": "user", "content": prompt}]
            if capabilities["template_kwargs"]:
                payload["chat_template_kwargs"] = {"enable_thinking": False}
        else:
            payload["prompt"] = prompt
        if capabilities["stream_options"]:
            payload["stream_options"] = {"include_usage": True}
        try:
            result = stream_request(base_url, api_key, path, payload, timeout)
            result["request_attempts"] = len(attempts) + 1
            result["request_payload_options"] = {
                "stream_options": capabilities["stream_options"],
                "chat_template_kwargs": capabilities.get("template_kwargs", False),
            }
            return result
        except StreamError as error:
            attempts.append(str(error))
            message = str(error).lower()
            if capabilities["stream_options"] and "stream_options" in message:
                capabilities["stream_options"] = False
                notes.append("stream_options rejected; token counts are estimated when usage is absent")
                continue
            if capabilities["template_kwargs"] and any(
                phrase in message
                for phrase in ("chat_template_kwargs", "enable_thinking", "extra inputs", "field required")
            ):
                capabilities["template_kwargs"] = False
                notes.append("chat_template_kwargs rejected; actual thinking state is reported from returned fields")
                continue
            raise
    raise StreamError("capability fallback exhausted: " + "; ".join(attempts))


def engine_speeds(delta, phase):
    if delta is None:
        return None, None, "engine metrics unavailable"
    if any(value is not None and value < -1e-9 for value in delta.values()):
        return None, None, "negative counter delta; engine speed invalidated"
    token_name = "prompt_tokens_total" if phase == "prefill" else "generation_tokens_total"
    seconds_name = f"request_{phase}_time_seconds_sum"
    tokens = delta.get(token_name)
    seconds = delta.get(seconds_name)
    speed = tokens / seconds if tokens is not None and seconds is not None and tokens > 0 and seconds > 0 else None
    note = None if speed is not None else f"engine {phase} speed unavailable: missing or invalid counters"
    return tokens, speed, note


def classify_thinking(keep_think, rows):
    """Four-state thinking verdict combining the request intent with stream-observed
    reasoning (reasoning_tokens is derived from observed reasoning characters):
    - off-confirmed : Think=off and no reasoning observed anywhere (the normal path)
    - unexpected-on : Think=off but reasoning appeared anyway (decode includes it)
    - on-confirmed  : Think=on and reasoning observed
    - unconfirmed   : Think=on but the backend reported no reasoning at all
    """
    observed = any((row.get("reasoning_tokens") or 0) > 0
                   for row in rows if row.get("status") == "ok")
    if keep_think:
        return "on-confirmed" if observed else "unconfirmed"
    return "unexpected-on" if observed else "off-confirmed"


def summarize_rounds(rows):
    measured = [row for row in rows if row.get("measured")]
    successful = [row for row in measured if row.get("status") == "ok"]
    summary = {
        "requested_measured_rounds": len(measured),
        "successes": len(successful),
        "failures": len(measured) - len(successful),
        "success_rate": len(successful) / len(measured) if measured else 0.0,
    }
    fields = (
        "ttft_s", "client_prefill_tps", "engine_prefill_tps", "client_decode_tps",
        "engine_decode_tps", "reasoning_tokens", "content_tokens", "completion_tokens",
    )
    for field in fields:
        values = [finite_number(row.get(field)) for row in successful]
        values = [value for value in values if value is not None]
        summary[field] = {
            "count": len(values),
            "mean": statistics.fmean(values) if values else None,
            "median": statistics.median(values) if values else None,
            "stddev": statistics.stdev(values) if len(values) > 1 else (0.0 if values else None),
            "min": min(values) if values else None,
            "max": max(values) if values else None,
        }
    return summary


def clamp_int(value, default, low, high):
    try:
        number = round(float(value))
    except (TypeError, ValueError):
        return default
    return min(high, max(low, number)) if number > 0 else default


def validate_config(config):
    if config["rounds"] < 1 or config["warmup"] < 0:
        raise ValueError("rounds must be at least 1 and warmup cannot be negative")
    if config["prompt_words"] < 1 or config["max_tokens"] < 1:
        raise ValueError("prompt words and max tokens must be positive")
    if config["timeout"] <= 0:
        raise ValueError("timeout must be positive")


def execute_round(base_url, api_key, model, endpoint, prompt_words, max_tokens,
                  keep_think, seed, round_number, measured, capabilities, timeout):
    rng = random.Random(seed + round_number)
    notes = []
    prefill_prompt = build_prompt(prompt_words, rng)
    before = scrape_metrics(base_url, api_key, min(timeout, 10))
    prefill = run_phase(
        base_url, api_key, model, endpoint, prefill_prompt, 1,
        capabilities, timeout, notes,
    )
    after = scrape_metrics(base_url, api_key, min(timeout, 10))
    prefill_delta = metric_delta(before, after)
    decode_prompt = build_prompt(prompt_words, rng)
    before = scrape_metrics(base_url, api_key, min(timeout, 10))
    decode = run_phase(
        base_url, api_key, model, endpoint, decode_prompt, max_tokens,
        capabilities, timeout, notes,
    )
    after = scrape_metrics(base_url, api_key, min(timeout, 10))
    decode_delta = metric_delta(before, after)
    usage = decode.get("usage") or {}
    prompt_tokens = finite_number((prefill.get("usage") or {}).get("prompt_tokens"))
    if prompt_tokens is None:
        prompt_tokens = finite_number((prefill_delta or {}).get("prompt_tokens_total"))
    completion_tokens = decode.get("reported_completion_tokens")
    token_source = "server" if completion_tokens is not None else "estimated"
    if completion_tokens is None:
        completion_tokens = decode["reasoning_chars"] + decode["content_chars"]
    reasoning_tokens = completion_tokens if decode["reasoning_chars"] else 0
    content_tokens = completion_tokens if decode["content_chars"] else 0
    if decode["reasoning_chars"] and decode["content_chars"]:
        total_chars = decode["reasoning_chars"] + decode["content_chars"]
        reasoning_tokens = round(completion_tokens * decode["reasoning_chars"] / total_chars)
        content_tokens = completion_tokens - reasoning_tokens
    decode_window = decode["t_last"] - decode["t_first"]
    client_decode = ((completion_tokens - 1) / decode_window) if completion_tokens > 1 and decode_window > 0 else None
    engine_prompt_tokens, engine_prefill, prefill_note = engine_speeds(prefill_delta, "prefill")
    engine_generation_tokens, engine_decode, decode_note = engine_speeds(decode_delta, "decode")
    notes.extend(note for note in (prefill_note, decode_note) if note)
    running = (prefill_delta or {}).get("num_requests_running")
    if running is not None and running > 0:
        notes.append("other requests may have contaminated engine counters")
    cache_hits = sum(
        value for value in (
            (prefill_delta or {}).get("prefix_cache_hits_total"),
            (decode_delta or {}).get("prefix_cache_hits_total"),
        ) if value is not None
    ) or None
    return {
        "round": round_number,
        "measured": measured,
        "status": "ok",
        "prompt_tokens": prompt_tokens,
        "prompt_token_source": "server" if (prefill.get("usage") or {}).get("prompt_tokens") is not None else "engine-estimate",
        "completion_tokens": completion_tokens,
        "completion_token_source": token_source,
        "reasoning_tokens": reasoning_tokens,
        "content_tokens": content_tokens,
        "thinking_state": "reported-fields" if decode["reasoning_chars"] else "not-confirmed",
        "ttft_s": prefill["t_first"] - prefill["t0"],
        "ttft_source": "first-" + str(prefill["first_output_field"]),
        "client_prefill_tps": prompt_tokens / (prefill["t_first"] - prefill["t0"]) if prompt_tokens and prefill["t_first"] > prefill["t0"] else None,
        "engine_prefill_tps": engine_prefill,
        "engine_prompt_tokens": engine_prompt_tokens,
        "decode_window_s": decode_window,
        "client_decode_tps": client_decode,
        "client_decode_scope": "reasoning-and-content" if decode["reasoning_chars"] else "content",
        "engine_decode_tps": engine_decode,
        "engine_generation_tokens": engine_generation_tokens,
        "prefix_cache_hit_delta": cache_hits,
        "malformed_events": prefill["malformed_events"] + decode["malformed_events"],
        "request_attempts": prefill["request_attempts"] + decode["request_attempts"],
        "notes": notes,
    }


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("cannot be negative")
    return number


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="run the internal Compose service")
    parser.add_argument("--listen", default="0.0.0.0:8080")
    parser.add_argument("--base-url", default="http://127.0.0.1:8888")
    parser.add_argument("--model")
    parser.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY"))
    parser.add_argument("--endpoint", choices=("chat", "completions"), default="chat")
    parser.add_argument("--rounds", type=positive_int, default=3)
    parser.add_argument("--warmup", type=nonnegative_int, default=1)
    parser.add_argument("--prompt-words", type=positive_int, default=2000)
    parser.add_argument("--max-tokens", type=positive_int, default=512)
    parser.add_argument("--keep-think", action="store_true")
    parser.add_argument("--seed", type=int, default=0xC0FFEE)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--no-engine-metrics", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    return parser


def run_benchmark(args):
    validate_config(vars(args) | {"rounds": args.rounds, "warmup": args.warmup})
    base_url = args.base_url.rstrip("/")
    status, body = http_get(base_url + "/v1/models", args.api_key, min(args.timeout, 15))
    model_ids = [item["id"] for item in json.loads(body)["data"]]
    model = args.model or model_ids[0]
    if model not in model_ids:
        raise ValueError(f"model {model!r} is not available; available models: {model_ids}")
    metrics_enabled = not args.no_engine_metrics and scrape_metrics(base_url, args.api_key, min(args.timeout, 10)) is not None
    capabilities = {"stream_options": True, "template_kwargs": not args.keep_think}
    rows = []
    for index in range(args.warmup + args.rounds):
        measured = index >= args.warmup
        try:
            row = execute_round(
                base_url, args.api_key, model, args.endpoint, args.prompt_words,
                args.max_tokens, args.keep_think, args.seed, index + 1, measured,
                capabilities, args.timeout,
            )
        except Exception as error:
            row = {
                "round": index + 1,
                "measured": measured,
                "status": "err",
                "error": str(error)[:500],
            }
        rows.append(row)
        if not args.json:
            print(f"round {index + 1}: {row['status']}", file=sys.stderr)
    summary = summarize_rounds(rows)
    summary.update({
        "model": model,
        "base_url": base_url,
        "endpoint": args.endpoint,
        "requested_rounds": args.rounds,
        "warmup": args.warmup,
        "prompt_words": args.prompt_words,
        "max_tokens": args.max_tokens,
        "seed": args.seed,
        "thinking_requested": "on" if args.keep_think else "off",
        "thinking_actual": classify_thinking(args.keep_think, rows),
        "engine_metrics_available": metrics_enabled,
        "schema_version": 3,
    })
    return {"config": summary, "rounds": rows, "summary": summary}


RESULTS_KEEP_DEFAULT = 200
_RESULT_NAME_RE = re.compile(r"^bench-\d{6,}-[0-9a-f]{8}\.json$")


def prune_results(output_dir, keep=RESULTS_KEEP_DEFAULT):
    """Delete oldest bench result files beyond `keep` (they accumulate forever otherwise).

    Only files matching the exact bench-<ts>-<hex8>.json pattern are eligible;
    the just-written file is the newest and always survives. keep <= 0 disables.
    """
    if keep <= 0:
        return []
    candidates = []
    for entry in output_dir.iterdir():
        if entry.is_file() and _RESULT_NAME_RE.match(entry.name):
            try:
                candidates.append((entry.stat().st_mtime, entry))
            except OSError:
                continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    removed = []
    for _, stale in candidates[keep:]:
        try:
            stale.unlink()
            removed.append(stale.name)
        except OSError:
            pass  # racing with a concurrent writer: leave it for the next run
    return removed


def write_result(result, output_dir):
    if output_dir is None:
        return None
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"bench-{int(time.time())}-{uuid.uuid4().hex[:8]}.json"
    path.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    keep = int(os.environ.get("BENCH_RESULTS_KEEP", RESULTS_KEEP_DEFAULT))
    prune_results(output_dir, keep)
    return str(path)


def _json_response(handler, status, payload):
    body = json.dumps(payload, allow_nan=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


class BenchmarkService:
    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.current = None
        self.started = 0.0

    def status(self):
        if self.current is None:
            return {"busy": False, "stage": "", "elapsedS": 0}
        return {
            "busy": True,
            "stage": self.current,
            "elapsedS": round(time.monotonic() - self.started, 3),
        }

    def models(self, endpoint, api_key=""):
        base = endpoint.rstrip("/")
        if not re.match(r"^https?://[^\s/]+(?:/[^\s?]*)?$", base):
            raise ValueError("endpoint must be an HTTP(S) URL without a query or credentials")
        status, body = http_get(base + "/v1/models", api_key, 15)
        return [item["id"] for item in json.loads(body)["data"]]

    def run(self, request):
        if not self.lock.acquire(blocking=False):
            raise ValueError("a bench run is already in progress")
        try:
            self.current = "starting"
            self.started = time.monotonic()
            values = dict(vars(self.args))
            values.update({
                "base_url": str(request.get("endpoint") or self.args.base_url).rstrip("/"),
                "model": str(request.get("model") or self.args.model or ""),
                "api_key": str(request.get("apiKey") or self.args.api_key or ""),
                "max_tokens": clamp_int(request.get("maxTokens"), self.args.max_tokens, 16, 1024),
                "prompt_words": clamp_int(request.get("promptWords"), self.args.prompt_words, 50, 4000),
                "keep_think": bool(request.get("think", False)),
                "rounds": clamp_int(request.get("rounds"), self.args.rounds, 1, 10),
                "warmup": int(request.get("warmup", self.args.warmup)),
                "seed": int(request.get("seed", self.args.seed)),
                "timeout": min(max(float(request.get("timeout", self.args.timeout)), 1), 600),
                "json": True,
                "output_dir": Path("/results"),
                "label": str(request.get("label") or "")[:120],
            })
            values["serve"] = False
            namespace = argparse.Namespace(**values)
            validate_config(vars(namespace))
            self.current = "models"
            status, body = http_get(
                values["base_url"] + "/v1/models", values["api_key"], min(values["timeout"], 15)
            )
            model_ids = [item["id"] for item in json.loads(body)["data"]]
            if values["model"] not in model_ids:
                raise ValueError(f"model {values['model']!r} is not available")
            self.current = "benchmark"
            result = run_benchmark(namespace)
            output_path = write_result(result, namespace.output_dir)
            if output_path:
                result["output_path"] = output_path
            return result
        finally:
            self.current = None
            self.lock.release()


def make_handler(service):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *values):
            print("bench service request completed", file=sys.stderr)

        def do_GET(self):
            if self.path == "/healthz":
                _json_response(self, 200, {"ok": True})
            elif self.path == "/status":
                _json_response(self, 200, service.status())
            else:
                _json_response(self, 404, {"error": "not found"})

        def do_POST(self):
            if self.path not in ("/run", "/models"):
                _json_response(self, 404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 16_384:
                    raise ValueError("invalid request size")
                request = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(request, dict):
                    raise ValueError("request must be an object")
                if self.path == "/models":
                    models = service.models(str(request.get("endpoint", "")), str(request.get("apiKey", "")))
                    _json_response(self, 200, {"models": models})
                    return
                result = service.run(request)
                _json_response(self, 200 if result["summary"]["failures"] == 0 else 502, result)
            except ValueError as error:
                _json_response(self, 409 if "already in progress" in str(error) else 400, {"error": str(error)})
            except Exception as error:
                _json_response(self, 502, {"error": str(error)[:500]})

    return Handler


def serve(args):
    from http.server import ThreadingHTTPServer

    service = BenchmarkService(args)
    host, port = args.listen.rsplit(":", 1)
    server = ThreadingHTTPServer((host, int(port)), make_handler(service))
    print(f"llm-speed-test listening on {host}:{port}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.serve:
        return serve(args)
    try:
        result = run_benchmark(args)
        output_path = write_result(result, args.output_dir)
        if output_path:
            result["output_path"] = output_path
        if args.json:
            print(json.dumps(result, indent=2, allow_nan=False))
        else:
            summary = result["summary"]
            print(f"model={summary['model']} rounds={summary['successes']}/{summary['requested_measured_rounds']}")
            for name in ("ttft_s", "client_prefill_tps", "engine_prefill_tps", "client_decode_tps", "engine_decode_tps"):
                stats = summary[name]
                value = "n/a" if stats["mean"] is None else f"{stats['mean']:.3f}"
                print(f"{name}: mean={value} median={stats['median']} count={stats['count']}")
            if output_path:
                print(f"output={output_path}")
        return 0 if result["summary"]["failures"] == 0 else 2
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
