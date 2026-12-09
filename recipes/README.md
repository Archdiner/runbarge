# barge recipes

Self-contained Python SDK examples using `barge.Box`, `barge.BoxSpec`, `barge.run`, and `barge.kernel.presets`.

Every recipe supports `--dry-run` so you can inspect the resolved `BoxSpec` and job commands before spending anything on Akash.

## Index

| Recipe | Purpose | Key features |
|---|---|---|
| [`lora.py`](lora.py) | LoRA fine-tuning | `--persist` storage, `$BARGE_CKPT` resume, `pytorch` preset |
| [`eval.py`](eval.py) | Batch evaluation | One-shot `barge.run`, checksum-verified `--get` outputs |
| [`whisper.py`](whisper.py) | Batch audio transcription | `whisper` preset (`faster-whisper`), verified transcript download |
| [`sweep.py`](sweep.py) | Hyperparameter sweep | Multiple jobs on a single `Box`, shared upload, single teardown |
| [`serve.py`](serve.py) | LLM serving + client job | `vllm` preset on `localhost:8081` (port 8000 is reserved for the box agent), `kill` + `close` |

## Usage

```bash
python recipes/lora.py --dry-run
python recipes/eval.py --dry-run
python recipes/whisper.py --dry-run
python recipes/sweep.py --dry-run
python recipes/serve.py --dry-run
```
