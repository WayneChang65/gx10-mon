# LLM Speed Test

A portable benchmark CLI for OpenAI-compatible chat and completion APIs.
It uses only the Python standard library and does not require GPU access.

## Run

```bash
python3 llm_speed_test.py \
  --base-url http://127.0.0.1:8888 \
  --model NemoChonk-Nano \
  --prompt-words 2000 \
  --max-tokens 512 \
  --warmup 1 \
  --rounds 3 \
  --keep-think \
  --output-dir ./results
```

The default request settings are 2,000 prompt words, 512 generated tokens,
one warmup round, and three measured rounds. Use `--json` for machine-readable
output. API keys can be supplied with `--api-key` or `OPENAI_API_KEY`.

## Measure sources

- Client timings come from the request stream.
- Engine timings are calculated only when the target exposes the required
  counter names under `vllm:` or `tensorfold:`.
- If an engine timer is missing, the corresponding engine speed is `null`.
- Client prefill throughput is a TTFT-derived estimate, not pure prefill time.
- Reasoning and answer text are counted separately when both fields are present.

Finish-only streaming chunks are treated as prefill completion events. They are
not counted as answer text. The result includes the event source so a one-token
prefill probe is not confused with a normal answer stream.

## Results and privacy

`--output-dir` writes JSON files containing settings, per-round measurements,
token sources, errors, and metric warnings. Prompts, model responses, and API
keys are not written to those files. Existing SQLite history is not changed by
this CLI.

## Test

```bash
python3 -m unittest -v test_llm_speed_test.py
```

## Container

The CLI is included in the `gx10-mon` Docker Compose project as the
`llm-speed-test` service. It has no published port and does not mount the host
root or request GPU access. The dashboard calls it over the Compose network;
the model endpoint remains configurable.
