"""MS-SWIFT SFT with pre-encoded local text/tool samples."""
import argparse
from pathlib import Path
from .encoded_dataset import EncodedDataset, SPLITS, STAGES


def pipeline():
    from swift.pipelines.train.sft import SwiftSft

    if not callable(getattr(SwiftSft, "_prepare_dataset", None)):
        raise RuntimeError("Incompatible SwiftSft dataset hook")

    class EncodedSft(SwiftSft):
        def _prepare_dataset(self):
            data = [EncodedDataset(self.cache, split, self.stage) for split in SPLITS]
            print("Encoded train/dev", *(len(d) for d in data), flush=True)
            return data

    return EncodedSft


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--encoded", type=Path, required=True)
    parser.add_argument("--stage", choices=["full", *STAGES], required=True)
    opts, swift_args = parser.parse_known_args()
    job = pipeline()(swift_args)
    job.cache, job.stage = opts.encoded, opts.stage
    job.main()


if __name__ == "__main__":
    main()
