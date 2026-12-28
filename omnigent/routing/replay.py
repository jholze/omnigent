"""Offline replay of routing decisions against the learned router.

Feeds a fixed set of recorded routing decisions and their outcomes to the
learned router and reports which model the router would select for each,
without calling any live model provider.

Usage::

    python -m omnigent.routing.replay --input decisions.jsonl --output results.jsonl

Each input line is a JSON object with:

``decision_id``
    The routing decision identifier.
``harness``
    The harness the decision was made for.
``model``
    The model that actually ran.
``quality``
    ``"pass"``, ``"fail"``, or ``"unknown"``.
``candidates``
    List of candidate model ids in cost order (cheapest first).

Each output line adds ``selected_model`` (or ``null``) and ``rationale``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from typing import Any

from omnigent.routing.learned import (
    DEFAULT_MAX_QUALITY_DROP,
    MIN_LABELLED_EXAMPLES,
    _build_stats,
    select_cheapest_comparable,
)

_logger = logging.getLogger(__name__)


@dataclass
class ReplayRecord:
    """One row in the replay input."""

    decision_id: str
    harness: str
    model: str
    quality: str
    candidates: list[str]


@dataclass
class ReplayResult:
    """One row in the replay output."""

    decision_id: str
    harness: str
    model: str
    quality: str
    candidates: list[str]
    selected_model: str | None
    rationale: str | None


def replay_decisions(
    records: list[dict[str, Any]],
    *,
    max_quality_drop: float = DEFAULT_MAX_QUALITY_DROP,
    min_labelled: int = MIN_LABELLED_EXAMPLES,
) -> list[ReplayResult]:
    """Run the learned selection over a fixed set of recorded decisions.

    Builds per-harness model statistics from *records* and applies
    :func:`~omnigent.routing.learned.select_cheapest_comparable` to each
    record's candidate list.  Makes no live provider calls.

    :param records: Recorded routing decision + outcome rows (see module docs).
    :param max_quality_drop: Quality-drop threshold (default 0.02).
    :param min_labelled: Minimum labelled examples for a model to be comparable.
    :returns: One :class:`ReplayResult` per record.
    """
    # Build stats grouped by harness.
    harness_outcomes: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        h = rec.get("harness", "unknown")
        harness_outcomes.setdefault(h, []).append(
            {"model": rec.get("model", "unknown"), "quality": rec.get("quality", "unknown")}
        )

    results: list[ReplayResult] = []
    for rec in records:
        decision_id = rec.get("decision_id", "")
        harness = rec.get("harness", "unknown")
        model = rec.get("model", "unknown")
        quality = rec.get("quality", "unknown")
        candidates = rec.get("candidates") or []

        outcomes = harness_outcomes.get(harness, [])
        stats = _build_stats(outcomes)

        # Apply min_labelled override for replay.

        filtered_stats = {k: v for k, v in stats.items() if v.total_count >= min_labelled}

        selection = select_cheapest_comparable(
            candidates, filtered_stats, max_quality_drop=max_quality_drop
        )
        selected_model, rationale = selection if selection else (None, None)

        results.append(
            ReplayResult(
                decision_id=decision_id,
                harness=harness,
                model=model,
                quality=quality,
                candidates=candidates,
                selected_model=selected_model,
                rationale=rationale,
            )
        )
    return results


def replay_from_file(
    input_path: str,
    output_path: str,
    *,
    max_quality_drop: float = DEFAULT_MAX_QUALITY_DROP,
) -> list[ReplayResult]:
    """Read JSONL decisions from *input_path*, write results to *output_path*.

    :param input_path: Path to newline-delimited JSON file of routing records.
    :param output_path: Path where replay results are written (JSONL).
    :returns: The replay results list.
    """
    records: list[dict[str, Any]] = []
    with open(input_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))

    results = replay_decisions(records, max_quality_drop=max_quality_drop)

    with open(output_path, "w", encoding="utf-8") as fh:
        for r in results:
            fh.write(json.dumps(asdict(r)) + "\n")

    _logger.info("replay: processed %d records → %s", len(results), output_path)
    return results


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Offline routing replay")
    parser.add_argument("--input", required=True, help="Input JSONL file")
    parser.add_argument("--output", required=True, help="Output JSONL file")
    parser.add_argument(
        "--max-quality-drop",
        type=float,
        default=DEFAULT_MAX_QUALITY_DROP,
        help="Quality drop threshold (default %(default)s)",
    )
    args = parser.parse_args()
    replay_from_file(args.input, args.output, max_quality_drop=args.max_quality_drop)
