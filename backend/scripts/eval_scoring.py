"""Compare scorers against manually verified labels (Objective 2: P and R >= 0.75).

    python -m scripts.eval_scoring --threshold 0.6

Reports precision, recall, F1 and ROC-AUC for the LLM score (`score`) and the
heuristic baseline (`baseline_score`). Uses scikit-learn when installed,
otherwise the small pure-Python implementation below.
"""

from __future__ import annotations

import argparse

from app.db import get_db


def prf(y: list[int], yhat: list[int]) -> tuple[float, float, float]:
    tp = sum(1 for a, b in zip(y, yhat) if a and b)
    fp = sum(1 for a, b in zip(y, yhat) if not a and b)
    fn = sum(1 for a, b in zip(y, yhat) if a and not b)
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return p, r, f


def roc_auc(y: list[int], s: list[float]) -> float | None:
    pos = [v for v, t in zip(s, y) if t]
    neg = [v for v, t in zip(s, y) if not t]
    if not pos or not neg:
        return None
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0 for p in pos for n in neg)
    return wins / (len(pos) * len(neg))


def evaluate(rows: list[dict], field: str, threshold: float) -> dict | None:
    pairs = [(int(r["label"]["value"]), r[field]["value"]) for r in rows if r.get(field)]
    if not pairs:
        return None
    y, s = [p[0] for p in pairs], [p[1] for p in pairs]
    p, r, f = prf(y, [int(v >= threshold) for v in s])
    return {"n": len(pairs), "positives": sum(y), "precision": p, "recall": r, "f1": f, "roc_auc": roc_auc(y, s)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=float, default=0.6)
    a = ap.parse_args()
    rows = list(get_db().leads.find({"label": {"$ne": None}}, {"label": 1, "score": 1, "baseline_score": 1}))
    print(f"labelled leads: {len(rows)}")
    for name, field in (("LLM / primary", "score"), ("Heuristic baseline", "baseline_score")):
        m = evaluate(rows, field, a.threshold)
        if not m:
            print(f"{name:20s}: no scored+labelled leads")
            continue
        auc = f"{m['roc_auc']:.3f}" if m["roc_auc"] is not None else "n/a"
        print(f"{name:20s}: n={m['n']} pos={m['positives']}  P={m['precision']:.3f} "
              f"R={m['recall']:.3f} F1={m['f1']:.3f} AUC={auc}")


if __name__ == "__main__":
    main()
