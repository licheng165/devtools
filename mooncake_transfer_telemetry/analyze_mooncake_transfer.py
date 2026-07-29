#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线统计分析工具：Mooncake 分布式传输性能打点事件。

本脚本解析 vllm-ascend ``base_mooncake_perf_v2`` 分支输出的结构化事件日志，
完成事件去重、时延分位数、固定窗口吞吐/IOPS、P2P 单请求关键路径聚合与
P->D handoff 时延计算，并可选生成可视化图表。

事件 schema 与统计口径参见 ``Mooncake分布式传输性能打点详细设计.md``。
日志行格式形如：

    <vllm 日志前缀> MOONCAKE_TRANSFER_METRIC {"schema":"mooncake_transfer.v1",...}

由于部署脚本使用 ``split -b 5M -d -a 5`` 切分日志，单行可能在 5MiB 边界被
切断。本工具按文件后缀顺序把同一进程的分片当作连续字节流拼接后再按行解析，
并按 ``event_id`` 去重。

基本用法
--------
# 单机日志目录（按 glm5_log_* 分片）
python analyze_mooncake_transfer.py /workspace/FalconKV/logs

# 显式 glob
python analyze_mooncake_transfer.py '/workspace/FalconKV/logs/glm5_log_*'

# 合并 P 与 D 多机日志做 handoff 分析
python analyze_mooncake_transfer.py /logs/prefiller /logs/decoder --window 60

# 不画图
python analyze_mooncake_transfer.py /workspace/FalconKV/logs --no-plots

# 用合成数据自测（无需真实日志）
python analyze_mooncake_transfer.py --demo
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

SCHEMA_VERSION = "mooncake_transfer.v1"
DEFAULT_PREFIX = "MOONCAKE_TRANSFER_METRIC"
DEFAULT_FILE_PATTERN = "glm5_log_*"
NS_PER_SECOND = 1_000_000_000
BYTES_PER_MIB = 1024 * 1024
BYTES_PER_GIB = 1024 * 1024 * 1024

_LAT_PCTS = [50, 90, 99]

WINDOW_FIELDS = [
    "window_start", "window_end", "window_start_sec", "component", "operation",
    "outcome", "network_type", "host", "rank", "dp_rank_global",
    "calls", "completed_items_sum", "completed_bytes",
    "avg_latency_ms", "p50_latency_ms", "p90_latency_ms", "p99_latency_ms",
    "max_latency_ms", "aggregate_delivered_goodput_mib_s",
    "attempted_api_call_iops", "successful_api_call_iops",
    "attempted_item_iops", "completed_item_iops",
]

REQUEST_FIELDS = [
    "remote_request_id", "local_engine_id", "peer_engine_id", "occurrence",
    "read_events", "distinct_tp_ranks", "tp_ranks_seen", "expected_tp_ranks",
    "incomplete_call_set", "min_start_time", "max_end_time",
    "request_transfer_latency_ms", "aggregate_completed_bytes",
    "aggregate_completed_mib", "request_aggregate_delivered_goodput_mib_s",
    "outcomes",
]

HANDOFF_FIELDS = [
    "remote_request_id", "p_engine_id", "d_engine_id", "publish_time",
    "first_read_start", "last_read_end", "handoff_latency_ms",
    "num_read_events", "aggregate_completed_bytes",
]

LATENCY_FIELDS = [
    "component", "operation", "outcome", "network_type", "host", "rank",
    "calls", "avg_latency_ms", "p50_latency_ms", "p90_latency_ms",
    "p99_latency_ms", "max_latency_ms",
]


# --------------------------------------------------------------------------- #
# 文件收集
# --------------------------------------------------------------------------- #
def natural_key(path: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(path))]


def collect_files(inputs, pattern: str):
    """收集并按自然顺序排序的输入文件，去重。

    每个输入可以是目录（按 pattern glob）、glob 表达式或单个文件。
    """
    files = []
    for inp in inputs:
        if os.path.isdir(inp):
            files.extend(sorted(glob.glob(os.path.join(inp, pattern))))
        elif os.path.isfile(inp):
            files.append(inp)
        else:
            expanded = sorted(glob.glob(inp))
            if expanded:
                files.extend(expanded)
            else:
                print(f"[warn] 输入无匹配文件: {inp}", file=sys.stderr)
    seen = set()
    unique = []
    for f in files:
        rf = os.path.realpath(f)
        if rf not in seen:
            seen.add(rf)
            unique.append(f)
    unique.sort(key=natural_key)
    return unique


# --------------------------------------------------------------------------- #
# 事件解析（处理 split 边界切断）
# --------------------------------------------------------------------------- #
def _iter_lines_seamless(files):
    """把分片文件按顺序当作连续字节流，按行产出（已解码）。

    处理 ``split -b 5M`` 在 5MiB 边界切断单行/多字节字符的情况：把上一文件
    末尾不完整的字节保留到 pending，与下一文件首字节拼接后继续切分。
    """
    pending = b""
    for path in files:
        with open(path, "rb") as f:
            data = f.read()
        combined = pending + data
        parts = combined.split(b"\n")
        pending = parts[-1]
        for raw in parts[:-1]:
            try:
                yield raw.decode("utf-8", "replace")
            except Exception:
                pass
    if pending:
        try:
            yield pending.decode("utf-8", "replace")
        except Exception:
            pass


_JSON_DECODER = json.JSONDecoder()


def _extract_event(line: str, prefix: str):
    """从一行日志中提取前缀后的 JSON 对象，返回 dict 或 None。"""
    idx = line.find(prefix)
    if idx < 0:
        return None
    rest = line[idx + len(prefix):]
    brace = rest.find("{")
    if brace < 0:
        return None
    try:
        obj, _end = _JSON_DECODER.raw_decode(rest[brace:])
        return obj
    except json.JSONDecodeError:
        return None
    except Exception:
        return None


def parse_events(files, prefix: str, start_ns: int | None, end_ns: int | None,
                 verbose: bool = False):
    """解析全部事件，按 event_id 去重，按时间范围过滤。返回事件列表。"""
    events = []
    seen_ids = set()
    total_lines = 0
    matched_lines = 0
    schema_mismatch = 0
    dup_count = 0
    filtered_out = 0
    parse_fail = 0
    for line in _iter_lines_seamless(files):
        total_lines += 1
        if prefix not in line:
            continue
        obj = _extract_event(line, prefix)
        if obj is None:
            parse_fail += 1
            continue
        matched_lines += 1
        if obj.get("schema") != SCHEMA_VERSION:
            schema_mismatch += 1
            continue
        eid = obj.get("event_id")
        if not eid:
            parse_fail += 1
            continue
        if eid in seen_ids:
            dup_count += 1
            continue
        seen_ids.add(eid)
        end_ns_val = obj.get("end_wall_time_ns")
        if isinstance(end_ns_val, (int, float)):
            if start_ns is not None and end_ns_val < start_ns:
                filtered_out += 1
                continue
            if end_ns is not None and end_ns_val > end_ns:
                filtered_out += 1
                continue
        events.append(obj)
    if verbose:
        print(
            f"[parse] 文件数={len(files)} 扫描行={total_lines} "
            f"匹配前缀={matched_lines} 去重丢弃={dup_count} "
            f"schema不符={schema_mismatch} 解析失败={parse_fail} "
            f"时间过滤丢弃={filtered_out} 保留事件={len(events)}",
            file=sys.stderr,
        )
    return events


# --------------------------------------------------------------------------- #
# 统计辅助
# --------------------------------------------------------------------------- #
def percentile(sorted_vals, p: float):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[int(f)] * (c - k) + sorted_vals[int(c)] * (k - f)


def percentiles(values, plist=_LAT_PCTS):
    s = sorted(values)
    return {f"p{int(p)}": percentile(s, p) for p in plist}


def ns_to_ms(x):
    return None if x is None else x / 1e6


def ns_to_sec(x):
    return None if x is None else x / NS_PER_SECOND


def bytes_to_mib(x):
    return None if x is None else x / BYTES_PER_MIB


def fmt_time_ns(ns):
    if ns is None:
        return "-"
    try:
        return datetime.fromtimestamp(ns / NS_PER_SECOND, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
    except (OverflowError, OSError, ValueError):
        return str(ns)


def gval(e, key, default="all"):
    v = e.get(key)
    if v is None or v == "":
        return default
    return v


def is_data_plane(e):
    return e.get("phase") == "data_plane"


def goodput_outcome(e):
    """该事件是否计入数据面吞吐（success/partial 的 data_plane 事件）。"""
    return is_data_plane(e) and e.get("outcome") in ("success", "partial")


def completed_bytes_of(e):
    v = e.get("completed_bytes")
    return 0 if v is None else int(v)


def attempted_items_of(e):
    v = e.get("attempted_items")
    return 0 if v is None else int(v)


def completed_items_of(e):
    v = e.get("completed_items")
    return 0 if v is None else int(v)


# --------------------------------------------------------------------------- #
# 总览时延统计（按设计 §13.1 维度分组）
# --------------------------------------------------------------------------- #
def latency_summary(events):
    groups = defaultdict(list)
    for e in events:
        if e.get("event") != "api_call_end":
            continue
        d = e.get("duration_ns")
        if d is None or d < 0:
            continue
        key = (
            gval(e, "component"),
            gval(e, "operation"),
            gval(e, "outcome"),
            gval(e, "network_type"),
            gval(e, "local_host", "unknown"),
            gval(e, "rank"),
        )
        groups[key].append(d)
    rows = []
    for key, vals in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        s = sorted(vals)
        p = percentiles(s)
        rows.append({
            "component": key[0], "operation": key[1], "outcome": key[2],
            "network_type": key[3], "host": key[4], "rank": key[5],
            "calls": len(vals), "avg_latency_ms": (sum(vals) / len(vals)) / 1e6,
            "p50_latency_ms": ns_to_ms(p["p50"]),
            "p90_latency_ms": ns_to_ms(p["p90"]),
            "p99_latency_ms": ns_to_ms(p["p99"]),
            "max_latency_ms": ns_to_ms(s[-1]),
        })
    return rows


# --------------------------------------------------------------------------- #
# 固定窗口统计（设计 §13.2/§13.3/§13.4, CSV 口径见 §16.2）
# --------------------------------------------------------------------------- #
def window_summary(events, window_s: float):
    """按设计 §16.2 的详细口径：window 内再按 component/operation/outcome/
    network_type/host/rank/dp_rank_global 分组，输出逐行统计。"""
    if not events:
        return [], {}
    window_ns = int(window_s * NS_PER_SECOND)
    # 粗粒度（component+operation+outcome 合并）用于时序画图与总吞吐。
    coarse = defaultdict(lambda: {
        "calls": 0, "success_calls": 0, "bytes": 0,
        "att_items": 0, "comp_items": 0, "durations": [],
    })
    detail = defaultdict(lambda: {
        "calls": 0, "success_calls": 0, "bytes": 0,
        "comp_items": 0, "att_items": 0, "durations": [],
    })
    for e in events:
        if e.get("event") != "api_call_end":
            continue
        end = e.get("end_wall_time_ns")
        if not isinstance(end, (int, float)):
            continue
        bucket = int(end // window_ns)
        comp = gval(e, "component")
        op = gval(e, "operation")
        outcome = gval(e, "outcome")
        dkey = (
            bucket, comp, op, outcome, gval(e, "network_type"),
            gval(e, "local_host", "unknown"), gval(e, "rank"),
            gval(e, "dp_rank_global"),
        )
        ckey = (bucket, comp, op, outcome)
        d = detail[dkey]
        d["calls"] += 1
        if outcome == "success":
            d["success_calls"] += 1
        d["att_items"] += attempted_items_of(e)
        d["comp_items"] += completed_items_of(e)
        if goodput_outcome(e):
            d["bytes"] += completed_bytes_of(e)
        if isinstance(e.get("duration_ns"), (int, float)) and e["duration_ns"] >= 0:
            d["durations"].append(e["duration_ns"])
        c = coarse[ckey]
        c["calls"] += 1
        if outcome == "success":
            c["success_calls"] += 1
        c["att_items"] += attempted_items_of(e)
        c["comp_items"] += completed_items_of(e)
        if goodput_outcome(e):
            c["bytes"] += completed_bytes_of(e)
        if isinstance(e.get("duration_ns"), (int, float)) and e["duration_ns"] >= 0:
            c["durations"].append(e["duration_ns"])

    rows = []
    for key, agg in sorted(detail.items()):
        bucket = key[0]
        start_ns = bucket * window_ns
        end_ns = start_ns + window_ns
        s = sorted(agg["durations"]) if agg["durations"] else []
        p = percentiles(s)
        ws = window_s
        rows.append({
            "window_start": fmt_time_ns(start_ns),
            "window_end": fmt_time_ns(end_ns),
            "window_start_sec": start_ns / NS_PER_SECOND,
            "component": key[1], "operation": key[2], "outcome": key[3],
            "network_type": key[4], "host": key[5], "rank": key[6],
            "dp_rank_global": key[7],
            "calls": agg["calls"], "completed_items_sum": agg["comp_items"],
            "completed_bytes": agg["bytes"],
            "avg_latency_ms": (sum(s) / len(s) / 1e6) if s else None,
            "p50_latency_ms": ns_to_ms(p["p50"]),
            "p90_latency_ms": ns_to_ms(p["p90"]),
            "p99_latency_ms": ns_to_ms(p["p99"]),
            "max_latency_ms": ns_to_ms(s[-1]) if s else None,
            "aggregate_delivered_goodput_mib_s": agg["bytes"] / ws / BYTES_PER_MIB,
            "attempted_api_call_iops": agg["calls"] / ws,
            "successful_api_call_iops": agg["success_calls"] / ws,
            "attempted_item_iops": agg["att_items"] / ws,
            "completed_item_iops": agg["comp_items"] / ws,
        })

    # 粗粒度：按 component+operation 聚合 outcome/host/rank（用于总吞吐时序）。
    series = defaultdict(lambda: defaultdict(lambda: {
        "bytes": 0, "calls": 0, "success": 0, "att_items": 0, "comp_items": 0,
    }))
    for (bucket, comp, op, outcome), agg in coarse.items():
        start_ns = bucket * window_ns
        key = (comp, op)
        cell = series[key][start_ns]
        cell["bytes"] += agg["bytes"]
        cell["calls"] += agg["calls"]
        cell["success"] += agg["success_calls"]
        cell["att_items"] += agg["att_items"]
        cell["comp_items"] += agg["comp_items"]
    return rows, series


# --------------------------------------------------------------------------- #
# P2P 单请求关键路径（设计 §13.5）
# --------------------------------------------------------------------------- #
def p2p_request_summary(events, expected_tp: int, gap_s: float):
    reads = [
        e for e in events
        if e.get("component") == "p2p" and e.get("operation") == "read"
        and e.get("event") == "api_call_end"
    ]
    by_req = defaultdict(list)
    for e in reads:
        rid = e.get("remote_request_id")
        if rid is None:
            continue
        key = (rid, gval(e, "local_engine_id", "?"), gval(e, "peer_engine_id", "?"))
        by_req[key].append(e)

    rows = []
    for key, evs in sorted(by_req.items()):
        evs.sort(key=lambda e: e.get("start_wall_time_ns") or 0)
        # 用时间间隔切分 occurrence，处理 request id 复用（设计 §9.3/§13.6）。
        gap_ns = int(gap_s * NS_PER_SECOND)
        occurrences = []
        cur = []
        prev_start = None
        for e in evs:
            s = e.get("start_wall_time_ns") or 0
            if prev_start is not None and (s - prev_start) > gap_ns:
                occurrences.append(cur)
                cur = []
            cur.append(e)
            prev_start = s
        if cur:
            occurrences.append(cur)
        for occ_idx, grp in enumerate(occurrences):
            starts = [g.get("start_wall_time_ns") for g in grp
                      if isinstance(g.get("start_wall_time_ns"), (int, float))]
            ends = [g.get("end_wall_time_ns") for g in grp
                    if isinstance(g.get("end_wall_time_ns"), (int, float))]
            if not starts or not ends:
                continue
            tmin, tmax = min(starts), max(ends)
            lat_ns = tmax - tmin
            lat_s = lat_ns / NS_PER_SECOND if lat_ns > 0 else 0
            tp_ranks = sorted({g.get("tp_rank") for g in grp
                               if g.get("tp_rank") is not None})
            agg_bytes = sum(completed_bytes_of(g) for g in grp
                            if goodput_outcome(g))
            outcomes = Counter(g.get("outcome", "?") for g in grp)
            n = len(grp)
            rows.append({
                "remote_request_id": key[0],
                "local_engine_id": key[1], "peer_engine_id": key[2],
                "occurrence": occ_idx, "read_events": n,
                "distinct_tp_ranks": len(tp_ranks),
                "tp_ranks_seen": ",".join(str(t) for t in tp_ranks),
                "expected_tp_ranks": expected_tp,
                "incomplete_call_set": n < expected_tp,
                "min_start_time": fmt_time_ns(tmin),
                "max_end_time": fmt_time_ns(tmax),
                "request_transfer_latency_ms": lat_ns / 1e6,
                "aggregate_completed_bytes": agg_bytes,
                "aggregate_completed_mib": agg_bytes / BYTES_PER_MIB,
                "request_aggregate_delivered_goodput_mib_s":
                    (agg_bytes / lat_s / BYTES_PER_MIB) if lat_s > 0 else None,
                "outcomes": ";".join(f"{k}={v}" for k, v in sorted(outcomes.items())),
            })
    rows.sort(key=lambda r: -r["request_transfer_latency_ms"])
    return rows


# --------------------------------------------------------------------------- #
# P->D handoff 时延（设计 §13.6）
# --------------------------------------------------------------------------- #
def handoff_summary(events, gap_s: float):
    publishes = [e for e in events if e.get("event") == "publish_ready"]
    reads = [
        e for e in events
        if e.get("component") == "p2p" and e.get("operation") == "read"
        and e.get("event") == "api_call_end"
    ]
    # 按 (remote_request_id, P engine) 索引 publish 时刻。
    pub_idx = defaultdict(list)
    for p in publishes:
        rid = p.get("remote_request_id")
        eng = p.get("local_engine_id")
        t = p.get("end_wall_time_ns")
        if rid is not None and eng is not None and isinstance(t, (int, float)):
            pub_idx[(rid, eng)].append(t)
    for k in pub_idx:
        pub_idx[k].sort()

    # 每个 read 关联到 start 前最近一次 publish（设计 §13.6 occurrence 规则）。
    read_occ = defaultdict(list)  # (rid, p_eng, d_eng) -> list of reads
    read_pub_time = {}
    for r in reads:
        rid = r.get("remote_request_id")
        d_eng = r.get("local_engine_id")
        p_eng = r.get("peer_engine_id")
        s = r.get("start_wall_time_ns")
        if rid is None or p_eng is None or not isinstance(s, (int, float)):
            continue
        pts = pub_idx.get((rid, p_eng))
        if not pts:
            continue
        chosen = None
        for t in pts:
            if t <= s:
                chosen = t
            else:
                break
        if chosen is None:
            continue
        read_pub_time[id(r)] = chosen
        read_occ[(rid, p_eng, d_eng)].append((chosen, r))

    rows = []
    for (rid, p_eng, d_eng), lst in read_occ.items():
        by_pub = defaultdict(list)
        for chosen, r in lst:
            by_pub[chosen].append(r)
        for pub_time, grp in sorted(by_pub.items()):
            ends = [g.get("end_wall_time_ns") for g in grp
                    if isinstance(g.get("end_wall_time_ns"), (int, float))]
            starts = [g.get("start_wall_time_ns") for g in grp
                      if isinstance(g.get("start_wall_time_ns"), (int, float))]
            if not ends:
                continue
            handoff_ns = max(ends) - pub_time
            agg_bytes = sum(completed_bytes_of(g) for g in grp if goodput_outcome(g))
            rows.append({
                "remote_request_id": rid, "p_engine_id": p_eng,
                "d_engine_id": d_eng if d_eng is not None else "?",
                "publish_time": fmt_time_ns(pub_time),
                "first_read_start": fmt_time_ns(min(starts)) if starts else "-",
                "last_read_end": fmt_time_ns(max(ends)),
                "handoff_latency_ms": handoff_ns / 1e6,
                "num_read_events": len(grp),
                "aggregate_completed_bytes": agg_bytes,
            })
    rows.sort(key=lambda r: -r["handoff_latency_ms"])
    return rows


# --------------------------------------------------------------------------- #
# CSV 写出
# --------------------------------------------------------------------------- #
def write_csv(path, rows, fieldnames):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
    return path


# --------------------------------------------------------------------------- #
# 控制台报告
# --------------------------------------------------------------------------- #
def print_console_report(events, lat_rows, win_rows, req_rows, handoff_rows,
                         window_s, out_dir):
    print("=" * 78)
    print("Mooncake 传输性能事件离线统计报告")
    print("=" * 78)

    def count(ev_filter):
        return sum(1 for e in events if ev_filter(e))

    total = len(events)
    api_count = count(lambda e: e.get("event") == "api_call_end")
    pub_count = count(lambda e: e.get("event") == "publish_ready")
    times = [e.get("end_wall_time_ns") for e in events
             if isinstance(e.get("end_wall_time_ns"), (int, float))]
    print(f"事件总数(去重后)      : {total}")
    print(f"  api_call_end        : {api_count}")
    print(f"  publish_ready       : {pub_count}")
    if times:
        print(f"时间范围(UTC)         : {fmt_time_ns(min(times))}  ~  {fmt_time_ns(max(times))}")
    print(f"组件/操作分布:")
    co = Counter((e.get("component"), e.get("operation")) for e in events
                 if e.get("event") == "api_call_end")
    for (comp, op), n in sorted(co.items(), key=lambda kv: -kv[1]):
        print(f"  {comp}/{op:<8}        : {n}")
    outcomes = Counter(e.get("outcome") for e in events if e.get("event") == "api_call_end")
    print(f"结果分布(outcome)     : {dict(outcomes)}")

    print("-" * 78)
    print(f"API 调用时延分位数（按 component+operation+outcome 聚合，单位 ms）")
    print(f"{'component':<11}{'operation':<11}{'outcome':<10}{'calls':>8}"
          f"{'avg':>12}{'p50':>12}{'p90':>12}{'p99':>12}{'max':>12}")
    agg = defaultdict(list)
    for r in lat_rows:
        agg[(r["component"], r["operation"], r["outcome"])].append(r)
    summary = {}
    for key, rs in agg.items():
        calls = sum(r["calls"] for r in rs)
        all_dur = []
        for r in rs:
            all_dur.extend([r["avg_latency_ms"]] * 0)
        summary[key] = calls
    for key, calls in sorted(summary.items(), key=lambda kv: -kv[1]):
        rs = agg[key]
        comp, op, outcome = key
        avg = sum((r["avg_latency_ms"] or 0) * r["calls"] for r in rs) / max(calls, 1)
        p50 = max((r["p50_latency_ms"] or 0) for r in rs)
        p90 = max((r["p90_latency_ms"] or 0) for r in rs)
        p99 = max((r["p99_latency_ms"] or 0) for r in rs)
        mx = max((r["max_latency_ms"] or 0) for r in rs)
        print(f"{comp:<11}{op:<11}{outcome:<10}{calls:>8}{avg:>12.3f}"
              f"{(p50 or 0):>12.3f}{(p90 or 0):>12.3f}{(p99 or 0):>12.3f}"
              f"{(mx or 0):>12.3f}")

    print("-" * 78)
    goodput = defaultdict(float)
    for w in win_rows:
        goodput[(w["component"], w["operation"])] += \
            w["aggregate_delivered_goodput_mib_s"] * window_s
    span_s = 0
    if win_rows:
        starts = [w["window_start_sec"] for w in win_rows]
        span_s = max(starts) - min(starts) + window_s if len(set(starts)) > 1 else window_s
    print(f"数据面 aggregate delivered goodput（跨窗口汇总，单位 MiB/s）")
    if goodput:
        for (comp, op), val in sorted(goodput.items()):
            print(f"  {comp}/{op:<8}: 平均约 {val / max(span_s, window_s):>10.2f} MiB/s"
                  f"  （窗口累计 {val:>14.1f} MiB）")
    else:
        print("  （无数据面事件）")

    print("-" * 78)
    if req_rows:
        lats = [r["request_transfer_latency_ms"] for r in req_rows]
        lats_sorted = sorted(lats)
        bytes_list = [r["aggregate_completed_bytes"] for r in req_rows]
        n = len(req_rows)
        incomplete = sum(1 for r in req_rows if r["incomplete_call_set"])
        print(f"P2P 单请求关键路径（共 {n} 个请求，incomplete={incomplete}）")
        print(f"  request_transfer_latency(ms): "
              f"avg={sum(lats)/n:.3f} p50={percentile(lats_sorted,50):.3f} "
              f"p90={percentile(lats_sorted,90):.3f} p99={percentile(lats_sorted,99):.3f} "
              f"max={lats_sorted[-1]:.3f}")
        gp = [r["request_aggregate_delivered_goodput_mib_s"] for r in req_rows
              if r["request_aggregate_delivered_goodput_mib_s"] is not None]
        if gp:
            print(f"  request_aggregate_delivered_goodput(MiB/s): "
                  f"avg={sum(gp)/len(gp):.2f} max={max(gp):.2f}")
        print(f"  aggregate_completed_bytes 总和: {sum(bytes_list)} "
              f"({sum(bytes_list)/BYTES_PER_GIB:.2f} GiB)")
        top = req_rows[:5]
        print(f"  时延最高的 5 个请求:")
        for r in top:
            print(f"    {r['remote_request_id']} lat={r['request_transfer_latency_ms']:.3f}ms "
                  f"n={r['read_events']} tp={r['tp_ranks_seen']} "
                  f"incomplete={r['incomplete_call_set']} "
                  f"bytes={r['aggregate_completed_mib']:.2f}MiB")
    else:
        print("P2P 单请求关键路径: （本批日志无 D 侧 read 事件，可能是 P 节点日志）")

    print("-" * 78)
    if handoff_rows:
        hs = sorted(r["handoff_latency_ms"] for r in handoff_rows)
        n = len(hs)
        print(f"P->D handoff 时延（共 {n} 条匹配）")
        print(f"  handoff_latency(ms): avg={sum(hs)/n:.3f} "
              f"p50={percentile(hs,50):.3f} p90={percentile(hs,90):.3f} "
              f"p99={percentile(hs,99):.3f} max={hs[-1]:.3f}")
        print(f"  注意：handoff 跨节点，依赖 P/D 时钟同步（NTP/PTP）。")
    else:
        print("P->D handoff 时延: （需要同时提供 P 与 D 节点日志且时钟同步）")

    print("-" * 78)
    print(f"详细 CSV 与图表已写入: {out_dir}")
    print("=" * 78)


# --------------------------------------------------------------------------- #
# 可视化（matplotlib 可选）
# --------------------------------------------------------------------------- #
def _import_plt():
    try:
        import warnings
        import matplotlib
        matplotlib.use("Agg")
        # Best-effort: pick a CJK-capable font if available so Chinese labels
        # render; otherwise plot text stays ASCII to avoid missing-glyph boxes.
        try:
            from matplotlib import font_manager
            cjk_candidates = [
                "Noto Sans CJK SC", "Noto Sans CJK", "WenQuanYi Zen Hei",
                "WenQuanYi Micro Hei", "Source Han Sans SC", "Source Han Sans CN",
                "SimHei", "Microsoft YaHei", "AR PL UMing CN", "AR PL UKai CN",
            ]
            available = {f.name for f in font_manager.fontManager.ttflist}
            for name in cjk_candidates:
                if name in available:
                    matplotlib.rcParams["font.sans-serif"] = [name]
                    matplotlib.rcParams["axes.unicode_minus"] = False
                    break
        except Exception:
            pass
        warnings.filterwarnings(
            "ignore", message="Glyph .* missing from font", category=UserWarning)
        import matplotlib.pyplot as plt
        return plt
    except Exception as exc:
        print(f"[warn] 无法加载 matplotlib，跳过可视化: {exc}", file=sys.stderr)
        return None


def _cdf_axes(values):
    s = sorted(values)
    if len(s) <= 1:
        xs, ys = s, ([100.0] if s else [])
    else:
        xs = s
        ys = [100.0 * i / (len(s) - 1) for i in range(len(s))]
    return xs, ys


def render_plots(out_dir, events, lat_rows, win_rows, series, req_rows,
                 handoff_rows, window_s):
    plt = _import_plt()
    if plt is None:
        return
    plots = []

    # 1. API 时延 CDF（按 component+operation）
    fig, ax = plt.subplots(figsize=(9, 6))
    groups = defaultdict(list)
    for e in events:
        if e.get("event") != "api_call_end":
            continue
        d = e.get("duration_ns")
        if isinstance(d, (int, float)) and d >= 0:
            groups[(e.get("component"), e.get("operation"))].append(d / 1e6)
    for key, vals in sorted(groups.items()):
        xs, ys = _cdf_axes(vals)
        if xs:
            ax.plot(xs, ys, label=f"{key[0]}/{key[1]} (n={len(vals)})")
    if ax.get_legend_handles_labels()[1]:
        ax.set_xlabel("API call latency (ms)")
        ax.set_ylabel("Cumulative percentile (%)")
        ax.set_title("API Call Latency CDF")
        ax.set_xscale("log")
        ax.grid(True, alpha=0.3)
        ax.legend()
        p = os.path.join(out_dir, "latency_cdf.png")
        fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
    plt.close(fig)

    # 2. 时延分位数柱状对比（按 component+operation+outcome）
    fig, ax = plt.subplots(figsize=(10, 6))
    labels = []
    p50 = []; p90 = []; p99 = []
    for r in lat_rows:
        labels.append(f"{r['component']}/{r['operation']}/{r['outcome']}")
        p50.append(r["p50_latency_ms"] or 0)
        p90.append(r["p90_latency_ms"] or 0)
        p99.append(r["p99_latency_ms"] or 0)
    if labels:
        import numpy as np
        x = np.arange(len(labels))
        w = 0.27
        ax.bar(x - w, p50, w, label="p50")
        ax.bar(x, p90, w, label="p90")
        ax.bar(x + w, p99, w, label="p99")
        ax.set_xticks(x); ax.set_xticklabels(labels, rotation=30, ha="right")
        ax.set_ylabel("Latency (ms)")
        ax.set_title("Latency Percentiles by Group")
        ax.set_yscale("log")
        ax.legend(); ax.grid(True, alpha=0.3, axis="y")
        p = os.path.join(out_dir, "latency_percentiles.png")
        fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
    plt.close(fig)

    # 3. 数据面 goodput 时序（粗粒度 component+operation）
    if series:
        import numpy as np
        all_starts = sorted({st for cell in series.values() for st in cell})
        fig, ax = plt.subplots(figsize=(11, 6))
        for (comp, op), cells in sorted(series.items()):
            xs = sorted(cells)
            ys = [cells[st]["bytes"] / window_s / BYTES_PER_MIB for st in xs]
            rel = [(st - all_starts[0]) / NS_PER_SECOND for st in xs] if xs else []
            ax.plot(rel, ys, marker="o", markersize=3,
                    label=f"{comp}/{op} goodput")
        ax.set_xlabel(f"Time since start (s), window={window_s}s")
        ax.set_ylabel("aggregate delivered goodput (MiB/s)")
        ax.set_title("Data-plane Goodput Time Series")
        ax.grid(True, alpha=0.3); ax.legend()
        p = os.path.join(out_dir, "goodput_timeseries.png")
        fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
        plt.close(fig)

        # 4. API-call IOPS 与 item IOPS 时序（按 component+operation 合并 outcome）
        iops_series = defaultdict(lambda: defaultdict(lambda: {
            "calls": 0, "success": 0, "att_items": 0, "comp_items": 0}))
        for e in events:
            if e.get("event") != "api_call_end":
                continue
            end = e.get("end_wall_time_ns")
            if not isinstance(end, (int, float)):
                continue
            bucket = int(end // int(window_s * NS_PER_SECOND))
            start_ns = bucket * int(window_s * NS_PER_SECOND)
            key = (e.get("component"), e.get("operation"))
            cell = iops_series[key][start_ns]
            cell["calls"] += 1
            if e.get("outcome") == "success":
                cell["success"] += 1
            cell["att_items"] += attempted_items_of(e)
            cell["comp_items"] += completed_items_of(e)
        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 9), sharex=True)
        for key, cells in sorted(iops_series.items()):
            xs = sorted(cells)
            rel = [(st - all_starts[0]) / NS_PER_SECOND for st in xs]
            calls = [cells[st]["calls"] / window_s for st in xs]
            items = [cells[st]["comp_items"] / window_s for st in xs]
            label = f"{key[0]}/{key[1]}"
            ax1.plot(rel, calls, marker=".", markersize=3, label=f"{label} attempted")
            ax2.plot(rel, items, marker=".", markersize=3, label=f"{label} completed")
        ax1.set_ylabel("API-call IOPS"); ax1.set_title("Python API-call IOPS Time Series")
        ax1.grid(True, alpha=0.3); ax1.legend(fontsize=8)
        ax2.set_xlabel(f"Time since start (s), window={window_s}s")
        ax2.set_ylabel("completed item IOPS"); ax2.grid(True, alpha=0.3)
        ax2.legend(fontsize=8)
        p = os.path.join(out_dir, "iops_timeseries.png")
        fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
        plt.close(fig)

    # 5. 结果分布柱状
    fig, ax = plt.subplots(figsize=(9, 5))
    oc = defaultdict(lambda: defaultdict(int))
    for e in events:
        if e.get("event") == "api_call_end":
            oc[(e.get("component"), e.get("operation"))][e.get("outcome", "?")] += 1
    if oc:
        import numpy as np
        keys = sorted(oc)
        outcomes_all = sorted({o for c in oc.values() for o in c})
        x = np.arange(len(keys))
        bottom = np.zeros(len(keys))
        for oc_name in outcomes_all:
            vals = np.array([oc[k].get(oc_name, 0) for k in keys])
            ax.bar(x, vals, bottom=bottom, label=oc_name)
            bottom += vals
        ax.set_xticks(x)
        ax.set_xticklabels([f"{k[0]}/{k[1]}" for k in keys], rotation=20, ha="right")
        ax.set_ylabel("Call count"); ax.set_title("Outcome Breakdown")
        ax.legend(); ax.grid(True, alpha=0.3, axis="y")
        p = os.path.join(out_dir, "outcome_breakdown.png")
        fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
    plt.close(fig)

    # 6. P2P 单请求时延 CDF
    if req_rows:
        fig, ax = plt.subplots(figsize=(9, 6))
        lats = sorted(r["request_transfer_latency_ms"] for r in req_rows)
        xs, ys = _cdf_axes(lats)
        ax.plot(xs, ys, label=f"request transfer latency (n={len(lats)})")
        ax.set_xlabel("Per-request critical-path latency (ms)")
        ax.set_ylabel("Cumulative percentile (%)")
        ax.set_title("P2P Per-request Transfer Latency CDF")
        ax.grid(True, alpha=0.3); ax.legend()
        p = os.path.join(out_dir, "p2p_request_latency_cdf.png")
        fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
        plt.close(fig)

        # 7. 单请求 bytes vs latency 散点
        fig, ax = plt.subplots(figsize=(9, 6))
        bx = [r["aggregate_completed_mib"] for r in req_rows]
        by = [r["request_transfer_latency_ms"] for r in req_rows]
        ax.scatter(bx, by, s=10, alpha=0.6)
        ax.set_xlabel("Request aggregate completed bytes (MiB)")
        ax.set_ylabel("Request critical-path latency (ms)")
        ax.set_title("P2P Per-request: Delivered Bytes vs Latency")
        ax.grid(True, alpha=0.3)
        p = os.path.join(out_dir, "p2p_request_bytes_vs_latency.png")
        fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
        plt.close(fig)

        # 8. 按 tp_rank 的完成字节分布（D 侧 read）
        per_rank = defaultdict(list)
        for e in events:
            if (e.get("component") == "p2p" and e.get("operation") == "read"
                    and e.get("event") == "api_call_end" and goodput_outcome(e)):
                r = e.get("tp_rank")
                if r is not None:
                    per_rank[r].append(completed_bytes_of(e) / BYTES_PER_MIB)
        if per_rank:
            import numpy as np
            ranks = sorted(per_rank)
            fig, ax = plt.subplots(figsize=(9, 5))
            means = [np.mean(per_rank[r]) for r in ranks]
            ax.bar(ranks, means)
            ax.set_xlabel("tp_rank"); ax.set_ylabel("Avg completed bytes (MiB)")
            ax.set_title("P2P read: Avg delivered bytes per tp_rank")
            ax.grid(True, alpha=0.3, axis="y")
            p = os.path.join(out_dir, "p2p_bytes_per_rank.png")
            fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
            plt.close(fig)

    # 9. handoff 时延 CDF
    if handoff_rows:
        fig, ax = plt.subplots(figsize=(9, 6))
        hs = sorted(r["handoff_latency_ms"] for r in handoff_rows)
        xs, ys = _cdf_axes(hs)
        ax.plot(xs, ys, label=f"handoff latency (n={len(hs)})")
        ax.set_xlabel("P->D handoff latency (ms)")
        ax.set_ylabel("Cumulative percentile (%)")
        ax.set_title("P->D Handoff Latency CDF")
        ax.grid(True, alpha=0.3); ax.legend()
        p = os.path.join(out_dir, "handoff_latency_cdf.png")
        fig.tight_layout(); fig.savefig(p, dpi=120); plots.append(p)
    plt.close(fig)

    for p in plots:
        print(f"  [plot] {p}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# 合成数据自测（--demo）：写真实分片文件，走完整流水线
# --------------------------------------------------------------------------- #
def run_demo(out_dir, window_s, chunk_bytes=1024):
    import random
    import tempfile
    random.seed(42)
    base_ns = int(datetime(2025, 7, 29, 10, 0, 0, tzinfo=timezone.utc).timestamp()
                  * NS_PER_SECOND)
    p_host = "10.0.0.1"
    d_host = "10.0.0.3"
    p_engine = "prefill-engine-dp0"
    d_engine = "decode-engine-dp0"
    p_pid = 1001
    d_pid = 2003
    lines = []
    # vllm 风格前缀
    def vllm_prefix(host, pid, role, line_no):
        return (f"({role} pid={pid}) {fmt_time_ns(base_ns)} "
                f"INFO mooncake_connector.py:{line_no} ")

    n_req = 220
    for i in range(n_req):
        rid = f"prefill-req-{i:05d}"
        t_pub = base_ns + i * int(window_s * 0.6 * NS_PER_SECOND) + random.randint(0, 5)
        pub = {
            "schema": SCHEMA_VERSION, "event": "publish_ready",
            "phase": "control_plane", "component": "p2p",
            "connector": "MooncakeConnectorV1", "backend": "transfer_engine",
            "operation": "read", "outcome": None, "duration_ns": None,
            "start_wall_time_ns": None, "end_wall_time_ns": t_pub,
            "remote_request_id": rid, "local_engine_id": p_engine,
            "peer_engine_id": None, "kv_role": "kv_producer",
            "num_blocks": random.randint(8, 200),
            "pid": p_pid, "thread": "MainThread", "thread_id": p_pid,
            "local_host": p_host,
            "event_id": f"{p_host}:{p_pid}:publish_ready:{rid}:{t_pub}",
        }
        lines.append(vllm_prefix(p_host, p_pid, "PrefillWorker", 1190)
                     + DEFAULT_PREFIX + " " + json.dumps(pub, sort_keys=True))
        # D 侧 8 个 tp_rank read
        nblocks = random.choice([8] * 20 + [random.randint(4, 40)])
        fail = (i % 40 == 0)
        for tp in range(8):
            start = t_pub + random.randint(3_000_000, 25_000_000)
            dur = random.randint(2_000_000, 40_000_000) + (
                200_000_000 if (i % 30 == 0 and tp == 7) else 0)
            length = nblocks * random.randint(4096, 8192)
            end = start + dur
            completed = None if fail else length
            outcome = "error" if fail else "success"
            ret = None if fail else 0
            rd = {
                "schema": SCHEMA_VERSION, "event": "api_call_end",
                "phase": "data_plane", "component": "p2p",
                "connector": "MooncakeConnectorV1", "backend": "transfer_engine",
                "operation": "read", "outcome": outcome,
                "start_wall_time_ns": start, "end_wall_time_ns": end,
                "duration_ns": dur, "attempted_bytes": length,
                "buffer_capacity_bytes": None, "completed_bytes": completed,
                "bytes_semantics": "logical_payload",
                "attempted_items": nblocks, "completed_items": (None if fail else nblocks),
                "item_unit": "descriptor", "descriptor_count": nblocks,
                "return_code_counts": (None if ret is None else {str(ret): 1}),
                "exception_type": ("RuntimeError" if fail else None),
                "request_id": f"decode-req-{i:05d}", "remote_request_id": rid,
                "local_engine_id": d_engine, "peer_engine_id": p_engine,
                "dp_rank_global": 0, "dp_rank_local": 0, "tp_rank": tp,
                "rank": tp, "kv_role": "kv_consumer", "pull_offset": 0,
                "remote_host": p_host, "same_host": False,
                "session_id": f"{p_host}:12345", "num_blocks": nblocks,
                "num_groups": random.randint(1, nblocks),
                "network_type": "npu_side",
                "network_type_source": "connector_inference",
                "local_memory_type": "npu", "remote_memory_type": "npu_inferred",
                "configured_protocol": None, "fabric_mem_enabled": None,
                "pid": d_pid, "thread": "KVCacheRecvingThread",
                "thread_id": 300 + tp, "local_host": d_host,
                "event_id": f"{d_host}:{d_pid}:{300+tp}:{start}",
            }
            lines.append(vllm_prefix(d_host, d_pid, "DecodeWorker", 755)
                         + DEFAULT_PREFIX + " " + json.dumps(rd, sort_keys=True))
        # P 侧 store put（偶发）
        if i % 5 == 0:
            start = t_pub + 1_000_000
            dur = random.randint(1_000_000, 8_000_000)
            keys_n = random.randint(1, 4)
            obj_bytes = random.randint(1024, 32768)
            ok = random.randint(0, keys_n)
            res = [0] * ok + ([-704] * (keys_n - ok) if keys_n > ok else [])
            random.shuffle(res)
            outcome = "success" if ok == keys_n else ("error" if ok == 0 else "partial")
            st = {
                "schema": SCHEMA_VERSION, "event": "api_call_end",
                "phase": "data_plane", "component": "store",
                "connector": "AscendStoreConnector", "backend": "distributed_store",
                "operation": "put", "outcome": outcome,
                "start_wall_time_ns": start, "end_wall_time_ns": start + dur,
                "duration_ns": dur, "attempted_bytes": obj_bytes * keys_n,
                "buffer_capacity_bytes": None,
                "completed_bytes": (obj_bytes * ok),
                "bytes_semantics": "accepted_logical_payload",
                "attempted_items": keys_n, "completed_items": ok,
                "item_unit": "object", "object_count": keys_n,
                "slice_count": keys_n, "success_count": ok,
                "failure_count": keys_n - ok,
                "return_code_counts": dict(Counter(res)),
                "configured_protocol": "ascend", "fabric_mem_enabled": False,
                "rank": 0, "dp_rank_global": 0, "dp_rank_local": 0, "tp_rank": 0,
                "kv_role": None, "local_host": p_host, "pid": p_pid,
                "network_type": "unknown",
                "network_type_source": "not_exposed_by_python_api",
                "local_memory_type": "npu_inferred",
                "remote_memory_type": "mooncake_managed",
                "event_id": f"{p_host}:{p_pid}:put:{start}",
            }
            lines.append(vllm_prefix(p_host, p_pid, "PrefillWorker", 159)
                         + DEFAULT_PREFIX + " " + json.dumps(st, sort_keys=True))
        # store exists（控制面）
        if i % 7 == 0:
            start = t_pub + 500_000
            dur = random.randint(100_000, 900_000)
            keys_n = random.randint(2, 6)
            hits = random.randint(0, keys_n)
            res = [1] * hits + [0] * (keys_n - hits)
            random.shuffle(res)
            ex = {
                "schema": SCHEMA_VERSION, "event": "api_call_end",
                "phase": "control_plane", "component": "store",
                "connector": "AscendStoreConnector", "backend": "distributed_store",
                "operation": "exists", "outcome": "success",
                "start_wall_time_ns": start, "end_wall_time_ns": start + dur,
                "duration_ns": dur, "attempted_bytes": 0,
                "buffer_capacity_bytes": None, "completed_bytes": 0,
                "bytes_semantics": "control_plane_no_payload",
                "attempted_items": keys_n, "completed_items": keys_n,
                "item_unit": "key", "object_count": keys_n,
                "hit_count": hits, "miss_count": keys_n - hits, "error_count": 0,
                "success_count": keys_n, "failure_count": 0,
                "return_code_counts": dict(Counter(res)),
                "configured_protocol": "ascend", "fabric_mem_enabled": False,
                "rank": 0, "dp_rank_global": 0, "dp_rank_local": 0, "tp_rank": 0,
                "local_host": p_host, "pid": p_pid,
                "network_type": "host_side",
                "network_type_source": "control_plane_semantics",
                "local_memory_type": "npu_inferred",
                "remote_memory_type": "mooncake_managed",
                "event_id": f"{p_host}:{p_pid}:exists:{start}",
            }
            lines.append(vllm_prefix(p_host, p_pid, "PrefillWorker", 120)
                         + DEFAULT_PREFIX + " " + json.dumps(ex, sort_keys=True))

    blob = ("\n".join(lines) + "\n").encode("utf-8")
    tmp = tempfile.mkdtemp(prefix="mooncake_demo_")
    n_files = max(1, (len(blob) + chunk_bytes - 1) // chunk_bytes)
    for fi in range(n_files):
        chunk = blob[fi * chunk_bytes:(fi + 1) * chunk_bytes]
        fname = os.path.join(tmp, f"{DEFAULT_FILE_PATTERN}{fi:05d}")
        with open(fname, "wb") as f:
            f.write(chunk)
    print(f"[demo] 已生成 {n_files} 个分片文件于 {tmp}（含边界切断），"
          f"共 {len(lines)} 条事件行", file=sys.stderr)
    return [os.path.join(tmp, p) for p in sorted(os.listdir(tmp))]


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def parse_time_arg(s):
    if s is None:
        return None
    s = s.strip()
    if s.isdigit():
        return int(s)
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * NS_PER_SECOND)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return int(dt.timestamp() * NS_PER_SECOND)
    except ValueError:
        raise argparse.ArgumentTypeError(f"无法解析时间: {s}")


def build_argparser():
    ap = argparse.ArgumentParser(
        description="离线分析 vllm-ascend Mooncake 传输性能打点日志"
                    "（MOONCAKE_TRANSFER_METRIC 事件）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
               "  python analyze_mooncake_transfer.py /workspace/FalconKV/logs\n"
               "  python analyze_mooncake_transfer.py 'logs/glm5_log_*' --window 60\n"
               "  python analyze_mooncake_transfer.py /p/logs /d/logs --window 10\n"
               "  python analyze_mooncake_transfer.py --demo",
    )
    ap.add_argument("inputs", nargs="*", help="日志目录/glob/文件（可多个）；"
                    "目录下按 --pattern 匹配分片")
    ap.add_argument("--pattern", default=DEFAULT_FILE_PATTERN,
                    help=f"目录内分片文件 glob（默认 {DEFAULT_FILE_PATTERN}）")
    ap.add_argument("-o", "--output-dir", default="mooncake_report",
                    help="输出目录（CSV + 图表），默认 mooncake_report")
    ap.add_argument("--prefix", default=DEFAULT_PREFIX,
                    help=f"结构化事件日志前缀（默认 {DEFAULT_PREFIX}）")
    ap.add_argument("--window", type=float, default=10.0,
                    help="固定窗口秒数（默认 10）")
    ap.add_argument("--start-time", dest="start_time", default=None,
                    help="起始时间过滤（epoch ns 或 ISO 字符串）")
    ap.add_argument("--end-time", dest="end_time", default=None,
                    help="结束时间过滤（epoch ns 或 ISO 字符串）")
    ap.add_argument("--expected-tp-ranks", type=int, default=8,
                    help="P2P 单请求期望的 TP rank 读事件数（默认 8）")
    ap.add_argument("--occurrence-gap", type=float, default=60.0,
                    help="切分 request id 复用的最小时间间隔秒（默认 60）")
    ap.add_argument("--no-plots", action="store_true", help="不生成图表")
    ap.add_argument("--demo", action="store_true",
                    help="用合成数据自测（无需真实日志）")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印解析细节")
    return ap


def main(argv=None):
    args = build_argparser().parse_args(argv)

    if args.demo:
        files = run_demo(args.output_dir, args.window)
    else:
        if not args.inputs:
            build_argparser().print_help()
            return 1
        files = collect_files(args.inputs, args.pattern)
        if not files:
            print("[error] 未找到任何输入文件。", file=sys.stderr)
            return 1
        if args.verbose:
            print(f"[collect] 共 {len(files)} 个文件，"
                  f"首={os.path.basename(files[0])} 末={os.path.basename(files[-1])}",
                  file=sys.stderr)

    start_ns = parse_time_arg(args.start_time)
    end_ns = parse_time_arg(args.end_time)
    t0 = time.time()
    events = parse_events(files, args.prefix, start_ns, end_ns, verbose=args.verbose)
    parse_secs = time.time() - t0
    if args.verbose:
        print(f"[parse] 耗时 {parse_secs:.2f}s", file=sys.stderr)

    if not events:
        print("[warn] 未解析到任何有效事件。检查开关 "
              "VLLM_ASCEND_MOONCAKE_TRANSFER_METRICS=1 是否开启，"
              "或 --prefix/--pattern 是否正确。", file=sys.stderr)
        return 1

    os.makedirs(args.output_dir, exist_ok=True)

    lat_rows = latency_summary(events)
    win_rows, series = window_summary(events, args.window)
    req_rows = p2p_request_summary(events, args.expected_tp_ranks, args.occurrence_gap)
    handoff_rows = handoff_summary(events, args.occurrence_gap)

    write_csv(os.path.join(args.output_dir, "latency_summary.csv"),
              lat_rows, LATENCY_FIELDS)
    write_csv(os.path.join(args.output_dir, "window_summary.csv"),
              win_rows, WINDOW_FIELDS)
    if req_rows:
        write_csv(os.path.join(args.output_dir, "p2p_request_summary.csv"),
                  req_rows, REQUEST_FIELDS)
    if handoff_rows:
        write_csv(os.path.join(args.output_dir, "handoff_summary.csv"),
                  handoff_rows, HANDOFF_FIELDS)

    print_console_report(events, lat_rows, win_rows, req_rows, handoff_rows,
                         args.window, args.output_dir)

    if not args.no_plots:
        try:
            render_plots(args.output_dir, events, lat_rows, win_rows, series,
                         req_rows, handoff_rows, args.window)
        except Exception as exc:
            print(f"[warn] 可视化失败（可加 --no-plots 跳过）: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
