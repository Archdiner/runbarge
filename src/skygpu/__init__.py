"""skygpu: cheap, restart-tolerant GPU boxes on Akash.

    import skygpu

    with skygpu.Box(gpu=["a100", "h100"], max_usd_hr=1.0, hours=3,
                    persist="50Gi") as box:
        box.put("data.tgz")
        job = box.run("train", "python train.py", resume=True)
        job.wait(get=["out/"])

    result = skygpu.run("python train.py", gpu="a100", put=["train.py"],
                        get=["out/"], max_usd_hr=1.0)

Everything is HTTPS on 443 through the provider ingress. No wallet mnemonic,
no provider ports, no WebSockets.
"""

from .backends.akash import AkashBackend
from .backends.base import Backend, BoxSpec, BoxStatus, Handle, Offer
from .backends.fake import FakeBackend
from .box.client import BoxClient
from .config import Config, load_config
from .core.job import Box, Job, Result, run
from .core.ledger import provider_stats, read as read_ledger

__all__ = [
    "Box",
    "Job",
    "Result",
    "run",
    "BoxSpec",
    "Offer",
    "Handle",
    "BoxStatus",
    "Backend",
    "AkashBackend",
    "FakeBackend",
    "BoxClient",
    "Config",
    "load_config",
    "read_ledger",
    "provider_stats",
]

__version__ = "0.1.0"
