"""Summarize one system log export locally without loading private exchanges."""

import argparse
import json
from collections import Counter

MARKER = "[work_decision] stage=intake_v1 "
CUTOFFS = (0.50, 0.60, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95, 0.99)
MATERIAL = {"proposed", "note", "resolution", "followup"}
OUTCOMES = MATERIAL | {"quiet", "irrelevant", "unverified", "skipped"}


def report(lines):
    """Count potential skipped reviews after reserving the permanent audit sample."""
    predictions, baseline, audits = Counter(), Counter(), Counter()
    simulated = {t: Counter() for t in CUTOFFS}
    live_skips = malformed = 0
    for line in lines:
        if MARKER not in line:
            continue
        parts = line.partition(MARKER)[2].split()[:7]
        fields = dict(part.split("=", 1) for part in parts if "=" in part)
        outcome = fields.get("outcome")
        prediction = fields.get("prediction")
        sample = fields.get("audit_sample")
        if (outcome not in OUTCOMES or prediction not in {"skip", "review", "uncertain", "unresolved"}
                or sample not in {"0", "1"} or not fields.get("mode")):
            malformed += 1
            continue
        if fields["mode"] != "shadow":
            if outcome == "skipped":
                live_skips += 1
            elif fields.get("reason") == "quiet_audit":
                audits[outcome] += 1
            continue
        baseline[outcome] += 1
        predictions[prediction] += 1
        if prediction != "skip" or sample == "1" or fields.get("reason") != "shadow":
            continue
        try:
            score = float(fields["score"])
        except (KeyError, ValueError):
            malformed += 1
            continue
        if not 0 <= score <= 1:
            malformed += 1
            continue
        for threshold, counts in simulated.items():
            if score >= threshold:
                counts[outcome] += 1

    return {
        "shadow_reviews": sum(baseline.values()),
        "predictions": predictions,
        "review_outcomes": baseline,
        "shadow_thresholds": [
            {
                "threshold": t,
                "would_skip": sum(counts.values()),
                "potential_misses": sum(counts[k] for k in MATERIAL),
                "unverified": counts["unverified"],
                "outcomes": counts,
            }
            for t, counts in simulated.items()
        ],
        "live_skips": live_skips,
        "live_audit_outcomes": audits,
        "malformed": malformed,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=argparse.FileType("r", encoding="utf-8"))
    print(json.dumps(report(parser.parse_args().export), indent=2))
