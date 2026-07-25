#!/usr/bin/env python3
"""Analyze KV selection reuse from mixed DSA-TOPK inference logs.

For each worker/layer/request/row stream, this script reports two metrics:

1. Previous-step hit rate:

       |current selection intersect previous selection| / |current selection|

   This models a cache that retains only the previous decode step's selected KV.

2. Cumulative hit rate:

       |current selection intersect all earlier selections| / |current selection|

   This models an ideal cache with no eviction. Its total includes the cold first
   step, which has zero hits.

The current sfa_v1.py log uses ``pos_head=valid[:32]``. Such a log contains only
32 of the normally selected 2048 positions, so its result is a top-of-ranking
reuse sample, not the exact full-top-k cache hit rate. The script detects this
and prints a warning. It also accepts a future ``positions=[...]`` full-list
field without any command-line changes.

This script measures inter-step selection reuse. It does not measure the
LMCache/offload residency ratio, which additionally requires the per-row cache
split boundary.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence


MARKER = "[DSA-TOPK]"
TOPK_RE = re.compile(
    r"\[DSA-TOPK\]\s+"
    r"layer=(?P<layer>\S+)\s+"
    r"row=(?P<row>-?\d+)\s+"
    r"req=(?P<request>\S+)\s+"
    r"n_valid=(?P<n_valid>\d+)\s+"
    r"(?P<field>pos_head|positions)=\[(?P<positions>[^\]]*)\]"
)
INTEGER_RE = re.compile(r"-?\d+")
PID_RE = re.compile(r"\bpid\s*[=:]\s*(?P<pid>\d+)\b", re.IGNORECASE)
WORKER_RE = re.compile(
    r"\b(?P<worker>(?:Worker|EngineCore)(?:_[A-Za-z0-9]+)+)\b",
    re.IGNORECASE,
)
RANK_RE = re.compile(
    r"\b(?P<kind>tp[_ -]?rank|local[_ -]?rank|rank)\s*[=:]?\s*(?P<rank>\d+)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Record:
    line_number: int
    source: str
    layer: str
    row: int
    request_id: str
    n_valid: int
    field: str
    positions: frozenset[int]
    raw_position_count: int


@dataclass(frozen=True)
class ParseResult:
    records: list[Record]
    marker_lines: int
    malformed_lines: list[int]


@dataclass
class Aggregate:
    records: int = 0
    comparisons: int = 0
    declared_positions: int = 0
    logged_positions: int = 0
    duplicate_positions: int = 0
    previous_hits: int = 0
    previous_total: int = 0
    cumulative_hits: int = 0
    cumulative_total: int = 0

    def add_record(self, record: Record) -> None:
        self.records += 1
        self.declared_positions += record.n_valid
        self.logged_positions += len(record.positions)
        self.duplicate_positions += max(
            0, record.raw_position_count - len(record.positions)
        )

    def add_previous(self, hits: int, total: int) -> None:
        self.comparisons += 1
        self.previous_hits += hits
        self.previous_total += total

    def add_cumulative(self, hits: int, total: int) -> None:
        self.cumulative_hits += hits
        self.cumulative_total += total

    def merge(self, other: "Aggregate") -> None:
        self.records += other.records
        self.comparisons += other.comparisons
        self.declared_positions += other.declared_positions
        self.logged_positions += other.logged_positions
        self.duplicate_positions += other.duplicate_positions
        self.previous_hits += other.previous_hits
        self.previous_total += other.previous_total
        self.cumulative_hits += other.cumulative_hits
        self.cumulative_total += other.cumulative_total


@dataclass(frozen=True)
class RecordMetric:
    source: str
    layer: str
    row: int
    request_id: str
    line_number: int
    previous_line_number: int | None
    n_valid: int
    logged_positions: int
    previous_hits: int | None
    previous_total: int | None
    cumulative_hits: int
    cumulative_total: int


@dataclass(frozen=True)
class AnalysisResult:
    overall: Aggregate
    by_layer: dict[str, Aggregate]
    metrics: list[RecordMetric]
    skipped_unknown_requests: int


def extract_source(prefix: str) -> str:
    """Extract a stable worker identity from a log prefix when possible."""
    worker_match = WORKER_RE.search(prefix)
    pid_match = PID_RE.search(prefix)
    rank_match = RANK_RE.search(prefix)

    parts: list[str] = []
    if worker_match is not None:
        parts.append(worker_match.group("worker"))
    elif rank_match is not None:
        rank_kind = re.sub(r"[ _-]+", "_", rank_match.group("kind").lower())
        parts.append(f"{rank_kind}={rank_match.group('rank')}")

    if pid_match is not None:
        parts.append(f"pid={pid_match.group('pid')}")

    return "/".join(parts) if parts else "unknown"


def parse_log(lines: Iterable[str]) -> ParseResult:
    records: list[Record] = []
    malformed_lines: list[int] = []
    marker_lines = 0

    for line_number, line in enumerate(lines, start=1):
        marker_index = line.find(MARKER)
        if marker_index < 0:
            continue

        marker_lines += 1
        match = TOPK_RE.search(line, marker_index)
        if match is None:
            malformed_lines.append(line_number)
            continue

        raw_positions = [
            int(value) for value in INTEGER_RE.findall(match.group("positions"))
        ]
        records.append(
            Record(
                line_number=line_number,
                source=extract_source(line[:marker_index]),
                layer=match.group("layer"),
                row=int(match.group("row")),
                request_id=match.group("request"),
                n_valid=int(match.group("n_valid")),
                field=match.group("field"),
                positions=frozenset(value for value in raw_positions if value >= 0),
                raw_position_count=len(raw_positions),
            )
        )

    return ParseResult(records, marker_lines, malformed_lines)


def record_key(record: Record, *, ignore_row: bool) -> tuple[object, ...]:
    key: tuple[object, ...] = (
        record.source,
        record.layer,
        record.request_id,
    )
    return key if ignore_row else (*key, record.row)


def analyze(records: Sequence[Record], *, ignore_row: bool) -> AnalysisResult:
    previous: dict[tuple[object, ...], Record] = {}
    seen: dict[tuple[object, ...], set[int]] = defaultdict(set)
    by_layer: dict[str, Aggregate] = defaultdict(Aggregate)
    metrics: list[RecordMetric] = []
    skipped_unknown_requests = 0

    for record in records:
        if record.request_id == "?":
            skipped_unknown_requests += 1
            continue

        key = record_key(record, ignore_row=ignore_row)
        layer_stats = by_layer[record.layer]
        layer_stats.add_record(record)

        previous_record = previous.get(key)
        previous_hits: int | None = None
        previous_total: int | None = None
        if previous_record is not None:
            previous_hits = len(record.positions & previous_record.positions)
            previous_total = len(record.positions)
            layer_stats.add_previous(previous_hits, previous_total)

        cumulative_hits = len(record.positions & seen[key])
        cumulative_total = len(record.positions)
        layer_stats.add_cumulative(cumulative_hits, cumulative_total)

        metrics.append(
            RecordMetric(
                source=record.source,
                layer=record.layer,
                row=record.row,
                request_id=record.request_id,
                line_number=record.line_number,
                previous_line_number=(
                    previous_record.line_number if previous_record is not None else None
                ),
                n_valid=record.n_valid,
                logged_positions=len(record.positions),
                previous_hits=previous_hits,
                previous_total=previous_total,
                cumulative_hits=cumulative_hits,
                cumulative_total=cumulative_total,
            )
        )

        previous[key] = record
        seen[key].update(record.positions)

    overall = Aggregate()
    for layer_stats in by_layer.values():
        overall.merge(layer_stats)

    return AnalysisResult(
        overall=overall,
        by_layer=dict(by_layer),
        metrics=metrics,
        skipped_unknown_requests=skipped_unknown_requests,
    )


def rate(hits: int, total: int) -> float | None:
    return hits / total if total else None


def format_rate(value: float | None) -> str:
    return "N/A" if value is None else f"{value * 100:.4f}%"


def natural_sort_key(value: str) -> tuple[object, ...]:
    return tuple(
        int(part) if part.isdigit() else part for part in re.split(r"(\d+)", value)
    )


def print_summary(
    log_path: Path,
    parsed: ParseResult,
    filtered_records: Sequence[Record],
    analysis: AnalysisResult,
    *,
    ignore_row: bool,
    show_per_layer: bool,
) -> None:
    stats = analysis.overall
    coverage = rate(stats.logged_positions, stats.declared_positions)
    previous_rate = rate(stats.previous_hits, stats.previous_total)
    cumulative_rate = rate(stats.cumulative_hits, stats.cumulative_total)

    print(f"Log file: {log_path}")
    print(f"DSA-TOPK marker lines: {parsed.marker_lines}")
    print(f"Parsed records: {len(parsed.records)}")
    print(f"Filtered records: {len(filtered_records)}")
    print(f"Analyzed records: {stats.records}")
    print(f"Malformed marker lines: {len(parsed.malformed_lines)}")
    print(f"Skipped req=? records: {analysis.skipped_unknown_requests}")
    print(f"Grouping includes row: {'no' if ignore_row else 'yes'}")
    print(
        "Logged selection coverage: "
        f"{format_rate(coverage)} "
        f"({stats.logged_positions}/{stats.declared_positions})"
    )

    complete_records = sum(
        1
        for record in filtered_records
        if len(record.positions) == record.n_valid
        and record.raw_position_count == record.n_valid
    )
    if complete_records != len(filtered_records):
        print(
            "WARNING: the log does not contain every selected position for "
            f"{len(filtered_records) - complete_records}/{len(filtered_records)} records."
        )
        print(
            "Reported rates apply only to the logged pos_head subset and are not "
            "the exact full-top-k cache hit rate. Do not extrapolate a top-ranked "
            "prefix as if it were a random sample."
        )
        print(
            "For an exact result, collect positions=valid (or change valid[:32] "
            "to valid) so the logged count equals n_valid."
        )

    if stats.duplicate_positions:
        print(
            "WARNING: ignored duplicate/negative logged values: "
            f"{stats.duplicate_positions}"
        )

    unknown_sources = sum(
        1 for record in filtered_records if record.source == "unknown"
    )
    if unknown_sources:
        print(
            "WARNING: worker/rank identity was unavailable for "
            f"{unknown_sources}/{len(filtered_records)} records. If multiple workers "
            "are interleaved, their streams may be compared incorrectly."
        )

    print("\nOverall weighted cache metrics (logged positions):")
    print(
        "  previous-step hit rate: "
        f"{format_rate(previous_rate)} "
        f"({stats.previous_hits}/{stats.previous_total}, "
        f"comparisons={stats.comparisons})"
    )
    previous_misses = stats.previous_total - stats.previous_hits
    avg_previous_loads = (
        previous_misses / stats.comparisons if stats.comparisons else None
    )
    print(
        "  average new KV loads per compared step: "
        + ("N/A" if avg_previous_loads is None else f"{avg_previous_loads:.4f}")
    )
    print(
        "  cumulative no-eviction hit rate (cold start included): "
        f"{format_rate(cumulative_rate)} "
        f"({stats.cumulative_hits}/{stats.cumulative_total})"
    )
    print(
        "  NOTE: these are inter-step selection-reuse metrics, not the "
        "LMCache boundary/residency hit ratio."
    )

    if not show_per_layer:
        return

    rows: list[tuple[str, str, str, str, str, str]] = []
    for layer in sorted(analysis.by_layer, key=natural_sort_key):
        layer_stats = analysis.by_layer[layer]
        layer_coverage = rate(
            layer_stats.logged_positions, layer_stats.declared_positions
        )
        rows.append(
            (
                layer,
                str(layer_stats.records),
                str(layer_stats.comparisons),
                format_rate(layer_coverage),
                format_rate(
                    rate(layer_stats.previous_hits, layer_stats.previous_total)
                ),
                format_rate(
                    rate(layer_stats.cumulative_hits, layer_stats.cumulative_total)
                ),
            )
        )

    headers = (
        "layer",
        "records",
        "pairs",
        "coverage",
        "prev_step_hit",
        "cumulative_hit",
    )
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))

    print("\nPer-layer weighted metrics:")
    print("  ".join(header.ljust(widths[i]) for i, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(value.ljust(widths[i]) for i, value in enumerate(row)))


def write_csv(path: Path, metrics: Sequence[RecordMetric]) -> None:
    fieldnames = [
        "source",
        "layer",
        "row",
        "request_id",
        "line_number",
        "previous_line_number",
        "n_valid",
        "logged_positions",
        "previous_hits",
        "previous_total",
        "previous_hit_rate",
        "cumulative_hits",
        "cumulative_total",
        "cumulative_hit_rate",
    ]
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        for metric in metrics:
            previous_rate = (
                rate(metric.previous_hits, metric.previous_total)
                if metric.previous_hits is not None
                and metric.previous_total is not None
                else None
            )
            cumulative_rate = rate(metric.cumulative_hits, metric.cumulative_total)
            writer.writerow(
                {
                    "source": metric.source,
                    "layer": metric.layer,
                    "row": metric.row,
                    "request_id": metric.request_id,
                    "line_number": metric.line_number,
                    "previous_line_number": metric.previous_line_number or "",
                    "n_valid": metric.n_valid,
                    "logged_positions": metric.logged_positions,
                    "previous_hits": (
                        "" if metric.previous_hits is None else metric.previous_hits
                    ),
                    "previous_total": (
                        "" if metric.previous_total is None else metric.previous_total
                    ),
                    "previous_hit_rate": (
                        "" if previous_rate is None else f"{previous_rate:.10f}"
                    ),
                    "cumulative_hits": metric.cumulative_hits,
                    "cumulative_total": metric.cumulative_total,
                    "cumulative_hit_rate": (
                        "" if cumulative_rate is None else f"{cumulative_rate:.10f}"
                    ),
                }
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Calculate DSA indexer selection-reuse cache rates from a mixed log."
    )
    parser.add_argument("log_file", type=Path, help="Text log file to analyze")
    parser.add_argument(
        "--request-id",
        help="Analyze only this exact request ID",
    )
    parser.add_argument(
        "--layer-regex",
        help="Analyze only layer names matching this regular expression",
    )
    parser.add_argument(
        "--ignore-row",
        action="store_true",
        help=(
            "Group by worker/layer/request while ignoring batch row changes. "
            "Do not use this for MTP logs with multiple rows for one request per step."
        ),
    )
    parser.add_argument(
        "--csv",
        type=Path,
        help="Optional output path for per-record metric details",
    )
    parser.add_argument(
        "--no-per-layer",
        action="store_true",
        help="Do not print the per-layer table",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        with args.log_file.open("r", encoding="utf-8", errors="replace") as log_file:
            parsed = parse_log(log_file)
    except OSError as exc:
        print(f"error: cannot read {args.log_file}: {exc}", file=sys.stderr)
        return 2

    if not parsed.records:
        print(
            f"error: no parseable {MARKER} records found in {args.log_file}",
            file=sys.stderr,
        )
        if parsed.malformed_lines:
            shown = ", ".join(str(line) for line in parsed.malformed_lines[:20])
            print(f"malformed marker lines: {shown}", file=sys.stderr)
        return 1

    layer_pattern: re.Pattern[str] | None = None
    if args.layer_regex:
        try:
            layer_pattern = re.compile(args.layer_regex)
        except re.error as exc:
            print(f"error: invalid --layer-regex: {exc}", file=sys.stderr)
            return 2

    filtered_records = [
        record
        for record in parsed.records
        if (args.request_id is None or record.request_id == args.request_id)
        and (layer_pattern is None or layer_pattern.search(record.layer) is not None)
    ]
    if not filtered_records:
        print("error: no records remain after applying filters", file=sys.stderr)
        return 1

    analysis = analyze(filtered_records, ignore_row=args.ignore_row)
    if not analysis.metrics:
        print(
            "error: no active request records remain (all request IDs are '?')",
            file=sys.stderr,
        )
        return 1

    print_summary(
        args.log_file,
        parsed,
        filtered_records,
        analysis,
        ignore_row=args.ignore_row,
        show_per_layer=not args.no_per_layer,
    )

    if args.csv is not None:
        try:
            write_csv(args.csv, analysis.metrics)
        except OSError as exc:
            print(f"error: cannot write {args.csv}: {exc}", file=sys.stderr)
            return 2
        print(f"\nPer-record metrics written to: {args.csv}")

    if parsed.malformed_lines:
        shown = ", ".join(str(line) for line in parsed.malformed_lines[:20])
        suffix = " ..." if len(parsed.malformed_lines) > 20 else ""
        print(
            f"Malformed DSA-TOPK line numbers: {shown}{suffix}",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
