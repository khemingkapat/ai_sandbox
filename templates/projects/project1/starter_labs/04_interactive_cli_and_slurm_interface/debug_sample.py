"""Sample script for interactive CLI debugging with cProfile and tracemalloc."""

import math
import time


def compute_heavy_features(n: int = 20000) -> list[float]:
    """Compute a list of feature values with intentional allocation overhead."""
    results = []
    for i in range(1, n + 1):
        val = math.sin(i * 0.01) * math.sqrt(i)
        results.append(round(val, 6))
    return results


def summarize_features(values: list[float]) -> dict[str, float]:
    """Return basic summary statistics for a list of floats."""
    if not values:
        return {"count": 0, "mean": 0.0, "max": 0.0}
    total = sum(values)
    return {
        "count": float(len(values)),
        "mean": total / len(values),
        "max": max(values),
    }


def main() -> None:
    t0 = time.perf_counter()
    features = compute_heavy_features(20000)
    summary = summarize_features(features)
    elapsed = time.perf_counter() - t0
    print(f"Processed {int(summary['count'])} items in {elapsed:.4f}s (mean={summary['mean']:.4f})")


if __name__ == "__main__":
    main()
