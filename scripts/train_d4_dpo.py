"""Run gated D.4 QLoRA DPO from a frozen D.3 SFT reference.

Example:
    python scripts/train_d4_dpo.py --release DPO_RELEASE --sft-run D3_RUN \
      --output D4_OUTPUT --seed 41 --beta 0.1 --epochs 2

Use ``--check-only`` to validate hashes, split isolation, provenance, and SFT
identity without importing torch, Transformers, PEFT, or bitsandbytes.
"""
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.d4_dpo import main


if __name__ == "__main__":
    main()
