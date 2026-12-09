# Checkpoints

Akash providers can restart or preempt a container at any time. Barge gives
training scripts a single environment variable, `$BARGE_CKPT`, and an atomic
`manifest.json` contract so checkpoints survive restarts, migrations across
providers, and split-brain retries.

## Environment variables

| Variable | Meaning |
|---|---|
| `BARGE_CKPT` | Directory inside the container where checkpoints are written |
| `BARGE_EPOCH` | Monotonic attempt epoch (0, 1, 2, ...), incremented on every restart |
| `BARGE_RUN_ID` | Run identifier (`INSTALL:TOKEN`) used for epoch-scoped object keys |

## Atomic `manifest.json` contract

A checkpoint snapshot is valid only when every file listed in `manifest.json`
is present, matches its recorded byte size, and matches its SHA-256 digest:

1. Stage or write each checkpoint file into `$BARGE_CKPT` (using temp files and
   `os.fsync` + `os.replace`).
2. Compute per-file sizes and SHA-256 checksums.
3. Write `manifest.json` LAST via a temp file, `fsync`, and `os.replace`.

Because `manifest.json` is always committed last, a sync loop that sees
`manifest.json` never observes a half-written weight file. `latest_checkpoint()`
returns `None` whenever `manifest.json` is missing or any referenced file fails
size or SHA-256 verification.

## Epoch fencing and zero-key sync

Every manifest carries `(epoch, step)`:

- **Split-brain fencing:** `can_accept_manifest(current_epoch, current_step, candidate)`
  rejects any manifest from a zombie epoch (`candidate.epoch < current_epoch`)
  or a non-advancing step in the same epoch.
- **Local pull sync:** When total checkpoint bytes fit under
  `SyncPolicy.local_max_bytes` (default 500 MiB), `pull_checkpoint_local`
  fetches files from the box agent into `<local_store>/epoch_<N>/step_<K>/` and
  atomically updates `<local_store>/latest.json`. `restore_checkpoint_local`
  uploads the verified local snapshot to a new box with `manifest.json` last.
- **Presigned S3/R2 sync:** For larger checkpoints, the coordinator issues
  short-lived, epoch-scoped presigned URLs under
  `runs/<run_id>/epoch_<N>/step_<K>/`. The box agent never holds
  `AWS_SECRET_ACCESS_KEY`, `R2_SECRET`, or `boto3`. `push_checkpoint_presigned`
  verifies grant epoch and expiry, checks local SHA-256 digests, uploads data
  files with `x-amz-content-sha256`, and uploads `manifest.json` last.

## PyTorch loop example

```python
import os
import torch
from pathlib import Path
from barge.surfaces.sdk.checkpoint import CKPT_ENV, checkpoint, latest_checkpoint

ckpt_dir = Path(os.environ.get(CKPT_ENV, "./ckpt"))
ckpt_dir.mkdir(parents=True, exist_ok=True)

start_step = 0
latest = latest_checkpoint(ckpt_dir)
if latest is not None:
    state = torch.load(ckpt_dir / "model.pt", map_location="cpu", weights_only=True)
    model.load_state_dict(state["model"])
    optimizer.load_state_dict(state["optimizer"])
    start_step = latest.step + 1

for step in range(start_step, total_steps):
    loss = train_step(model, optimizer)
    if step > 0 and step % 500 == 0:
        tmp_pt = ckpt_dir / ".model.pt.staging"
        torch.save({"model": model.state_dict(), "optimizer": optimizer.state_dict()}, tmp_pt)
        os.replace(tmp_pt, ckpt_dir / "model.pt")
        checkpoint(step, {"model.pt": ckpt_dir / "model.pt"}, extra={"loss": float(loss)})
```

## Hugging Face `Trainer`

Point `output_dir` at `$BARGE_CKPT`, resume when a verified checkpoint exists,
and call `checkpoint(...)` from a `TrainerCallback` on save:

```python
import os
from pathlib import Path
from transformers import Trainer, TrainerCallback, TrainingArguments
from barge.surfaces.sdk.checkpoint import CKPT_ENV, checkpoint, latest_checkpoint

ckpt_dir = Path(os.environ.get(CKPT_ENV, "./ckpt"))


class BargeManifestCallback(TrainerCallback):
    def on_save(self, args, state, control, **kwargs):
        step_dir = ckpt_dir / f"checkpoint-{state.global_step}"
        files = {
            p.relative_to(ckpt_dir).as_posix(): p
            for p in step_dir.rglob("*")
            if p.is_file()
        }
        if files:
            checkpoint(state.global_step, files, ckpt_dir=ckpt_dir)


args = TrainingArguments(
    output_dir=str(ckpt_dir),
    save_strategy="steps",
    save_steps=500,
    save_total_limit=2,
)
trainer = Trainer(model=model, args=args, train_dataset=ds, callbacks=[BargeManifestCallback()])

latest = latest_checkpoint(ckpt_dir)
resume_path = str(ckpt_dir / f"checkpoint-{latest.step}") if latest is not None else None
trainer.train(resume_from_checkpoint=resume_path)
```

## PyTorch Lightning

Configure `ModelCheckpoint` to save into `$BARGE_CKPT` with `save_last=True`,
update `manifest.json` on checkpoint save, and pass `ckpt_path="last"` to
`trainer.fit`:

```python
import os
from pathlib import Path
import lightning as L
from lightning.pytorch.callbacks import Callback, ModelCheckpoint
from barge.surfaces.sdk.checkpoint import CKPT_ENV, checkpoint, latest_checkpoint

ckpt_dir = Path(os.environ.get(CKPT_ENV, "./ckpt"))


class BargeManifestCallback(Callback):
    def on_save_checkpoint(self, trainer, pl_module, ckpt_dict):
        last_ckpt = ckpt_dir / "last.ckpt"
        if last_ckpt.is_file():
            checkpoint(trainer.global_step, {"last.ckpt": last_ckpt}, ckpt_dir=ckpt_dir)


ckpt_cb = ModelCheckpoint(dirpath=str(ckpt_dir), save_last=True, every_n_train_steps=500)
trainer = L.Trainer(callbacks=[ckpt_cb, BargeManifestCallback()])

resume = "last" if latest_checkpoint(ckpt_dir) is not None else None
trainer.fit(model, datamodule=dm, ckpt_path=resume)
```
