"""Frozen stage-one decision logic for offline ablation only."""


def sequential(outside, original, train_ids, candidate, safe, best, unlocked):
    import numpy as np

    ratio = (outside[train_ids] + 0.1) / (original[train_ids] + 0.1)
    gain, high, medium, _ = np.median(ratio, axis=0)
    if (
        unlocked
        or min(np.median(original[train_ids, 0]), np.median(outside[train_ids, 0])) >= 6
    ):
        if (
            unlocked
            or 0.5 <= gain <= 2
            and abs(gain - 1) >= 0.12
            and abs(high / gain - 1) < 0.16
        ):
            item = candidate(int(np.clip(round(float(100 * (gain - 1))), -100, 100)), 0)
            if (
                safe(item)
                and item["contrast"] < 0.85 * best["contrast"]
                and item["detail"] <= best["detail"] + 0.04
            ):
                best = item
        if (
            unlocked
            or 0.45 < high / medium < 2.5
            and abs(high / gain - 1) > 0.13
            and np.median(original[train_ids, 2]) > 1.5
        ):
            c = best["params"]["contrast"]
            sharp = int(
                np.clip(
                    round(75 * (high / (1 + c / 100) - 1)),
                    *(-100, 100) if unlocked else (-24, 32)
                )
            )
            item = candidate(c, sharp)
            if (
                safe(item)
                and item["detail"] < 0.8 * best["detail"]
                and item["contrast"] <= best["contrast"] + 0.04
            ):
                best = item
    return best
