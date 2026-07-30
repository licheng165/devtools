# GLM-5.1 DSA 提示词/上下文长度阈值分流详细设计

##### 此为第二版详设方案，上下文带有其他内容、较冗长，且经过压缩。第三版详设方案文档已完成。
##### vllm：https://github.com/licheng165/vllm/tree/short_prompt_enhanced
##### vllm-ascend：https://github.com/licheng165/vllm-ascend/tree/short_prompt_enhanced
##### LMCache：https://github.com/licheng165/LMCache/tree/short_prompt_enhanced
##### LMCache-Ascend：https://github.com/licheng165/LMCache-Ascend/tree/short_prompt_enhanced

## 1. 需求重述

新增一个长度阈值环境变量，实现以下行为：

```text
请求有效长度 >= 阈值
  -> 走 DSA two-groups + latent offload + sparse LMCache load 特性路线

请求有效长度 < 阈值
  -> 走基线式 resident 路线
```

同时必须满足：

1. 单机部署可用。
2. 四机 PD 部署可用。
3. PD 短请求仍要执行 P -> LMCache/Mooncake -> D 的 KV 交接。
4. 一个 batch 内可以同时有短请求、长请求、Prefill 和 Decode。
5. 初始短请求在生成过程中越过阈值时，可以安全切换为特性路线。
6. MTP speculative token 不得错误触发阈值。
7. 存储或传输失败时不能释放尚无可靠副本的 latent。
8. preemption、request ID 复用和流式追加 prompt 不得使用陈旧状态。

## 2. 核心设计结论

### 2.1 环境变量名称

建议使用：

```text
VLLM_ASCEND_DSA_CONTEXT_LENGTH_THRESHOLD
```

需求称为“提示词长度阈值”，但为了支持“初始短、生成后变长”，运行时判定量必须是当前已接受上下文长度，而不能永远使用固定的初始 `prompt_len`。

初始时：

```text
accepted_context_len == prompt_len
```

生成后：

```text
accepted_context_len == prompt_len + accepted_output_tokens
```

因此变量名明确使用 `CONTEXT_LENGTH`，避免代码和运维误以为生成 token 永远不参与阈值。

### 2.2 “走基线”必须定义为请求级行为等价

KV cache 的 group 数量、shared pool 布局和 NPU tensor shape 在服务启动时确定。一个进程不能让短请求使用基线单组 layout，同时让同 batch 的长请求使用特性双组 layout。

所以本设计中的“短请求走基线”定义为：

1. latent 和 indexer 都完整驻留在 NPU。
2. top-k position 保持绝对索引。
3. `split_boundary=0`，不把 position 重映射到 scratch。
4. 不执行 sparse selected-token LMCache load。
5. 不释放 latent block。
6. 普通 LMCache dense prefix save/load 可以继续存在，尤其 PD 必须保留。

进程级基础设施仍然是 two-groups + shared pool。这样才能在同一 batch 内按请求分流。

### 2.3 稀疏执行和 PD 传输是两个正交维度

不能用一个 `use_feature` 布尔值同时表示两件事。

维度一是 NPU 执行模式：

```text
RESIDENT
PROMOTING
SPARSE
RECOVERING
```

维度二不是单选 role，而是一组可同时成立的传输义务：

```text
must_import_prefix
must_export_prefill
must_persist_decode_windows
remote_handoff_required
```

典型组合：

| 场景 | 执行模式 | 传输义务 |
|---|---|---|
| 单机短请求 | `RESIDENT` | 普通 local cache 可选。 |
| 单机长请求 | `PROMOTING/SPARSE` | 必须持久化 promotion/window，remote 可选。 |
| PD Prefill 短请求 | `RESIDENT` | `must_export_prefill=true`、`remote_handoff_required=true`。 |
| PD Decode 短请求 | `RESIDENT` | `must_import_prefix=true`。 |
| PD Decode 长请求 | `PROMOTING/SPARSE` | 先 import，同时 `must_persist_decode_windows=true`；不能只标 import。 |

这样才不会因为“短请求不用 sparse”而错误跳过 P/D KV 传输。

## 3. 环境变量语义

### 3.1 值定义

| 值 | 行为 |
|---|---|
| 未设置或 `0` | 不启用阈值状态机，保持当前请求分类/metadata；通用 false-ready、quorum 和 failure-cleanup 安全修复仍生效。 |
| 正整数 `N` | 启用阈值路由，`accepted_context_len >= N` 时进入特性迁移流程。 |
| `N > max_model_len` | 所有合法请求都保持 resident，可用于强制关闭请求级 sparse。启动时打印 warning。 |
| 负数或非整数 | 启动失败。 |

### 3.2 与 scratch 安全下限的关系

当前脚本：

```text
num_speculative_tokens = 1
query_width = 1 + 1 = 2
```

若在线模型 `index_topk=2048`：

```text
scratch_capacity = query_width * index_topk = 4096 token
```

当前 LMCache 对 `LoadSpec.dsa_committed_end` 的赋值只在 `committed_end > scratch_capacity` 时输出正 boundary，所以该路径当前运行行为的第一个正 frontier 是 4352：

```text
first_current_positive_frontier
  = align_up(scratch_capacity + 1, chunk_size)
  = align_up(4097, 256)
  = 4352
```

现有 SFA scratch-validation helper 只拒绝 `0 < boundary < scratch_capacity`，因此 `boundary == scratch_capacity` 在结构上合法，只是释放 0 个 block、没有实际内存收益。该 helper 当前尚未覆盖部署使用的 native 路径，第 11.1 节要求补齐。应区分：

```text
minimum_valid_boundary = scratch_capacity
first_reclaiming_frontier = align_up(scratch_capacity + 1, chunk_size)
```

阈值只决定何时进入 `PROMOTING`，source/release frontier 独立决定何时能进入有收益的 `SPARSE`。因此不应强制 threshold 大于 scratch；低阈值合法，但启动时必须 warning，且请求会保持 PROMOTING，直到 rolling source frontier 至少达到合法 boundary。这样不会静默改变用户阈值，也不会过早释放。

### 3.3 阈值不要求必须按 chunk 对齐

例如阈值 5000 可以合法：

```text
accepted_context_len >= 5000
  -> 进入 PROMOTING

实际可提交/释放 frontier
  -> 按 256 token chunk 和 128 token block 向下对齐
```

阈值决定何时开始迁移，frontier 对齐决定何时能安全进入 SPARSE，两者不要混为一个数字。

### 3.4 推荐初始值

建议先以：

```text
VLLM_ASCEND_DSA_CONTEXT_LENGTH_THRESHOLD=8192
```

做功能和性能验证。

原因：

1. 明显高于 Q2 scratch 的 4096。
2. 是 256 的整数倍，便于首轮分析。
3. 低于单机脚本 `max_model_len=10000`。
4. 远低于四机 `max_model_len=179840`。

8192 只是安全的起始实验值，不是通用性能最优值。最终阈值要通过第 17 节的方法标定。

## 4. 配置的唯一权威来源

### 4.1 不能四个仓库各自读取环境变量

错误设计：

```text
vLLM 读一次 threshold
vLLM-Ascend 再读一次
LMCache 再读一次
LMCache-Ascend 再读一次
```

不同进程可能继承不同环境、使用不同默认值或不同对齐规则，最终出现：

```text
Scheduler 认为 resident
SFA 认为 sparse
LMCache 没有准备 retriever
```

### 4.2 推荐加载流程

1. 在 `vllm-ascend/vllm_ascend/envs.py` 注册并解析环境变量。
2. 在 Ascend platform 配置初始化阶段校验依赖并写入 `VllmConfig.additional_config`。
3. vLLM Scheduler 只读规范化后的 config，成为唯一请求路由权威。
4. engine/worker 初始化后通过 capability handshake 回报实际 chunk/window/layout/participant/storage 能力。
5. Scheduler 验证本 engine participant 的 data compatibility 相同、instance capability 满足角色矩阵，再接收正阈值请求。
6. Scheduler 把每个请求的 route snapshot 传给 worker/connector。
7. LMCache、vLLM-Ascend SFA 和 LMCache-Ascend 只消费 snapshot，不再自行按长度推断。

启动日志必须输出：

```text
raw_threshold
normalized_threshold
max_model_len
block_size
chunk_size
window_size
index_topk
query_width
scratch_capacity
minimum_valid_boundary
first_reclaiming_frontier
data_compatibility_fingerprint
instance_capability_digest
```

PD 四台机器必须配置相同阈值和数据格式参数。Router 启动前检查四个 `/health/config`：data compatibility fingerprint 必须相同；role、participant topology、storage/lease policy 必然可能不同，按 P/D 角色矩阵验证，不能要求整个 capability object hash 相等。

建议新增不可变 capability：

```python
@dataclass(frozen=True)
class DSADataCompatibility:
    model_weight_content_digest: str
    model_config_digest: str
    quantization_schema: str
    kv_layout_schema: str
    kv_dtype: str
    execution_kv_abi_version: str
    block_size: int
    chunk_size: int
    window_size: int
    index_topk: int
    query_width: int
    scratch_capacity: int
    kv_groups: tuple[int, ...]
    required_layers: tuple[int, ...]
    token_hash_schema: str
    cache_salt_schema: str
    cache_namespace_version: str


@dataclass(frozen=True)
class DSAInstanceCapabilities:
    participant_ids: tuple[ParticipantIdentity, ...]
    authoritative_writer: ParticipantIdentity | None
    storage_tiers: tuple[str, ...]
    deployment_mode: str
    node_role: str
    remote_guarantees: tuple[str, ...]
    lease_policy: str
    native_boundary_validation: bool
```

这些值当前分散在 vLLM config、Ascend runtime 和 LMCache adapter 中，不能仅靠 Scheduler 猜测。`data_compatibility_fingerprint` 由第一类对象计算并进入 v2 cache namespace；`instance_capability_digest` 只标识本实例。所有 `SchedulerOutput` 构造路径，包括默认 Scheduler、`make_empty()`、Ascend dynamic-batch、recompute 和 balance-schedule patch，都必须携带两者；暂不支持的 Scheduler 在正阈值启动时 fail closed。

weight 标识必须是不可变内容 digest，不是可移动路径/tag。请求级 LoRA/adapter revision、实际 cache salt 和任何影响 KV 的 model variant 进入 source manifest/v2 cache key；否则相同 base fingerprint 仍可能误命中。

## 5. 启动前置条件

当配置可达的正阈值时，以下条件必须 fail fast：

| 条件 | 当前脚本期望值 |
|---|---|
| `VLLM_ASCEND_DSA_UNBUNDLE` | `1` |
| `VLLM_ASCEND_DSA_TWO_GROUPS` | `1` |
| `VLLM_ASCEND_DSA_SHRINK_LATENT` | `2` |
| `LMCACHE_ENABLE_SPARSE_ATTENTION` | `true` |
| `LMCACHE_USE_LAYERWISE` | `true` |
| `LMCACHE_DSA_TWO_GROUPS` | `true` |
| `LMCACHE_SAVE_UNFULL_CHUNK` | `true` |
| `LMCACHE_DECODE_WINDOW_SAVE_WINDOW_SIZE` | 大于 0，当前 256 |
| vLLM prefix cache | 关闭 |
| `chunk_size % block_size` | `0` |
| `window_size % chunk_size` | `0` |
| `index_topk % block_size` | `0` |
| `query_width` | 当前实现只资格化 1 或 2 |
| threshold | 正整数即可；低于 scratch 时 warning，是否可释放由 source frontier 单独控制 |
| async scheduling | 只要 shrink-latent 可能 release，第一版都必须为 `false`，包括 threshold=0 legacy |
| native SFA boundary validation | 必须启用和 staged 路径相同的 fail-closed 校验 |
| capability handshake | data compatibility 相同，instance capability 满足角色矩阵 |

此外必须校验 vLLM、vLLM-Ascend 和 LMCache 的 two-groups 开关一致。当前 vLLM Core 只看 `TWO_GROUPS`，Ascend 还要求 `UNBUNDLE`，两边不一致可能导致 tensor 解释错误。

表中的 async 禁用、false-ready/quorum 修复属于 shrink-latent 的全局前置条件，不受“可达正阈值”限定。

当前 vLLM 会在兼容条件满足时默认开启 async scheduling，脚本没有显式关闭。`request.num_computed_tokens` 又在 forward 提交后、完成前乐观增加；异步队列还会加入 output placeholder。只要任何 LEGACY/SPARSE 路径可能释放 latent，第一版都必须 fail fast 拒绝 async；threshold=0 不能保留已知 release 竞态。未来支持 async 时，需要 execution-sequence barrier 和 worker-confirmed materialization frontier，不能只删除这项启动校验。

## 6. 请求级状态机

### 6.1 状态定义

| 状态 | NPU 数据状态 | 允许执行的 attention | 含义 |
|---|---|---|---|
| `LEGACY` | 按当前 feature classifier | 按当前 metadata | threshold=0，仅旁路阈值路由；completion safety state 仍存在。 |
| `RESIDENT` | latent/indexer 全量真实驻留 | 绝对索引 | 阈值以下或明确 resident。 |
| `PROMOTING` | 仍然全量驻留 | 绝对索引 | 已越阈，正在保存/验证 sparse source。 |
| `SPARSE` | scratch + null holes + live tail；indexer 全量驻留 | sparse remap 必须开启 | 已经释放 latent。 |
| `RECOVERING` | 正在恢复被 scratch 覆写的前缀和 null holes | 禁止普通 forward | 为流式追加/显式回退恢复 dense layout。 |
| `FALLBACK_RESIDENT` | 全量驻留 | 绝对索引 | promotion 在释放前失败，本请求不再重试。 |
| `FINISHED` | 已释放 | 无 | 正常结束、取消或失败。 |

route state 之外还要增加 Scheduler 等待状态 `WAITING_FOR_PD_EXPORT`、`WAITING_FOR_PD_IMPORT`、`WAITING_FOR_SOURCE_ACTIVATION`、`WAITING_FOR_DSA_RECOVERY`、`WAITING_FOR_PREEMPTION_QUIESCE` 和未来 async 所需的 `WAITING_FOR_ROUTE_DRAIN`。处于这些状态的请求不能进入普通 model forward；它们不是只用于日志的名字，必须加入 `RequestStatus`、waiting queue 判定和取消/超时处理。

### 6.2 状态迁移图

```text
RESIDENT -- accepted_context_len >= threshold --> PROMOTING
PROMOTING -- exact source receipts + safe release --> SPARSE
PROMOTING -- failure before any release --> FALLBACK_RESIDENT
SPARSE -- supported streaming append / dense reset --> RECOVERING
RECOVERING -- scratch + holes restored, append done --> PROMOTING
SPARSE -- active source revoked before forward --> RECOVERING or FINISHED

preemption: old RequestKey -- quiesce + free --> FINISHED/PREEMPTED
            new RequestKey -- full dense rebuild --> RESIDENT or PROMOTING

LEGACY / RESIDENT / PROMOTING / SPARSE / RECOVERING / FALLBACK_RESIDENT
  -- finish / abort / unrecoverable failure --> FINISHED
```

任何状态都可以因 finish/abort 进入 `FINISHED`。

### 6.3 sticky 规则

请求一旦越阈，`eligible=true` 在该 logical request scope 内保持 true。上下文长度只增不减时不应反复切换。

发生 preemption、流式 token 历史变更或 request ID 复用时创建新 `RequestKey`。切换前先让旧 key 停止调度并完成 quiesce。preemption 走全量重建；仅支持原位 streaming recovery 时，新 key 的 command 才显式引用旧 source receipt。不能只增加一个裸 `scope_id` 后继续复用旧状态。

## 7. authoritative length 和多个 frontier

### 7.1 触发阈值的长度

使用：

```python
accepted_context_len = request.num_tokens
# 等价于当前 request scope 中 len(request.all_token_ids)
```

只统计：

```text
完整 prompt token
已被目标模型接受并加入历史的 output token
```

不统计：

```text
尚未接受的 spec_token_ids
被拒绝的 draft token
padding
output placeholder
本轮仅计划但尚未执行的 token
```

阈值迁移只能在一次 target/MTP forward 完成、accepted token 已更新之后决定，并在下一个 Scheduler step 生效。不能在一次 forward 中途切换同一请求的 block 语义。

### 7.2 必须分开的 frontier

建议维护：

| 名称 | 符号 | 含义 |
|---|---:|---|
| accepted end | `A` | 已接受上下文长度。 |
| completed canonical end | `C` | model execution receipt 或 connector-only materialization receipt 已证明 NPU KV 对应 canonical token history 的末端；不是乐观调度计数。 |
| raw source coverage | `S` | 当前 transfer plan 要求的 group/tier 已有连续 dense coverage；可包含不满 chunk 的尾部。 |
| sparse source end | `Q` | exact receipt 证明 group 0 全部 required participant/layer 已 seal 为 selected-load source，且 group 1 已按该阶段要求 materialize 的对齐边界。 |
| resident tail start | `L` | 当前不能释放的活动窗口起点。 |
| remap end | `M` | SFA 把其之前位置视为 offloaded 的边界。 |
| release end | `R` | Scheduler 实际已释放 latent 的边界。 |

`initial_prefill_complete` 由最后 Prefill execution receipt 或全量 connector-only import materialization receipt 更新，不能由 admission 时已知的 prompt 长度推断。计算原则：

```text
if not initial_prefill_complete:
    M = 0
else:
    W = candidate_Q_for_first_activation or window_anchor
    L = W + align_down(
        min_position_of_next_target_rows - W,
        window_size,
    )
Q = align_down(verified_sparse_source_coverage, chunk_size)
M = align_down(min(Q, C, L), block_size)
R <= M
```

安全不变量：

```text
0 <= R <= M <= min(Q, C, L) <= A
0 <= Q <= S <= A_at_seal <= A
M == 0 or M >= scratch_capacity
R、M、Q 在同一 RequestKey 生命周期内单调不减
所有 release 边界按 block 对齐
Q 按 chunk 对齐；S 可因 save_unfull_chunk 或 PD dense 尾块而不对齐
active source generation 的 token-prefix digest 与 canonical [0,S) 完全一致
[M,C) 的 group 0 和 [0,C) 的 group 1 仍有有效 NPU block ownership
```

不能假设 `S <= C` 或 `S == C`。例如 LMCache 完整命中 N 个 token 时，source coverage 可以是 N，但 vLLM 为重新计算最后一个 token，只把 N-1 视为 external computed；不满 chunk 的 513-token prompt 也可以完整 dense 传输为 `S=513`。只有用于 sparse release 的 `Q/M/R` 才要求相应对齐和 completed canonical coverage。

第一版禁用 async 后，下一轮最早 target row 的位置可由已完成输出推导，常见为 `C`；MTP 有多行时必须取所有尚未完成 target row 的最小 position，不能取最后一行。未来开启 async 时，`C` 必须由 `(execution_seq, route_epoch)` 的 worker completion 推进，并先 drain 所有旧 resident epoch；绝不能直接赋值为 `request.num_computed_tokens`。

当前代码直接把 `committed_end` 传给 release manager。阈值状态机落地时，应把可释放边界改为 Scheduler 由 `Q/C/L` 校验后的 `R`，避免把 raw dense coverage 或当前 live tail 错当成可释放范围。

### 7.3 SPARSE 状态的物理布局

```text
[0, scratch_capacity)      固定真实 scratch blocks
[scratch_capacity, R)      null holes，真实 latent 已释放
[R, current_context)       真实 resident live tail
```

group 1 indexer 始终全量真实驻留。

## 8. 数据结构和跨进程协议

### 8.1 vLLM Request 新状态

在 `vllm/vllm/v1/request.py` 增加：

```python
class DSARouteState(str, Enum):
    LEGACY = "legacy"
    RESIDENT = "resident"
    PROMOTING = "promoting"
    SPARSE = "sparse"
    RECOVERING = "recovering"
    FALLBACK_RESIDENT = "fallback_resident"
    FINISHED = "finished"


@dataclass(frozen=True)
class RequestKey:
    process_instance_id: str
    request_id: str
    scope_id: int


@dataclass(frozen=True)
class ParticipantIdentity:
    engine_id: str
    process_instance_id: str
    worker_rank: int
    dp_rank: int
    pp_rank: int
    tp_rank: int


@dataclass(frozen=True)
class DSATransferPlan:
    must_import_prefix: bool = False
    must_export_prefill: bool = False
    must_persist_decode_windows: bool = False
    remote_handoff_required: bool = False


@dataclass(frozen=True)
class PDTransferIdentity:
    transfer_id: str
    trace_id: str
    data_compatibility_fingerprint: str


@dataclass(frozen=True)
class HandoffLeaseDescriptor:
    lease_id: str
    manifest_key_set_digest: str
    expires_at_ms: int
    policy: Literal["hard", "qualified_soft_ttl"]
    lease_owner: str
    renew_handle_id: str
    release_handle_id: str


@dataclass(frozen=True)
class ProducerAttemptBinding:
    source_epoch: int
    prefill_endpoint: str
    attempt_id: str
    deadline_ms: int


@dataclass(frozen=True)
class ProducerSourceBinding:
    producer_request_key: RequestKey
    attempt: ProducerAttemptBinding
    source_manifest_id: str
    source_generation_id: str
    receipt_bundle_id: str
    lease: HandoffLeaseDescriptor


@dataclass(frozen=True)
class ConsumerBinding:
    consumer_request_key: RequestKey
    dispatch_epoch: int
    import_operation_id: str


@dataclass(frozen=True)
class DSATransferContext:
    identity: PDTransferIdentity
    producer_attempt: ProducerAttemptBinding | None = None
    producer: ProducerSourceBinding | None = None
    consumer: ConsumerBinding | None = None


@dataclass(frozen=True)
class DSAOperationRef:
    operation_id: str
    parent_operation_id: str | None
    kind: Literal[
        "store", "import", "source_activation", "recovery",
        "preemption_quiesce",
    ]
    obligations: frozenset[Literal[
        "promotion", "window", "prefill_export", "import",
        "source_activation", "recovery", "preemption_quiesce",
    ]]
    range_start: int
    range_end: int
    input_generation_id: str | None
    output_generation_id: str | None
    route_epoch: int


@dataclass(frozen=True)
class DSASourceLease:
    source_lease_id: str
    request_key: RequestKey
    execution_seq: int
    route_epoch: int
    source_generation_id: str


@dataclass
class DSARequestState:
    request_key: RequestKey
    route_state: DSARouteState
    route_epoch: int
    threshold: int
    threshold_crossed_at: int | None = None
    completed_canonical_end: int = 0
    external_computed_end: int = 0
    initial_prefill_complete: bool = False
    raw_source_end: int = 0
    sparse_source_end: int = 0
    remap_end: int = 0
    release_end: int = 0
    promotion_desired_end: int = 0
    promotion_inflight: DSAOperationRef | None = None
    export_inflight: DSAOperationRef | None = None
    import_inflight: DSAOperationRef | None = None
    source_activation_inflight: DSAOperationRef | None = None
    window_inflight: DSAOperationRef | None = None
    recovery_inflight: DSAOperationRef | None = None
    preemption_inflight: DSAOperationRef | None = None
    latest_sealed_generation_id: str | None = None
    latest_sealed_receipt_bundle_id: str | None = None
    latest_sealed_raw_source_end: int = 0
    latest_sealed_sparse_source_end: int = 0
    active_source_generation_id: str | None = None
    active_source_receipt_bundle_id: str | None = None
    active_token_prefix_digest: str | None = None
    window_anchor: int = 0
    next_window_start: int = 0
    recovery_target_end: int = 0
    transfer_plan: DSATransferPlan = field(default_factory=DSATransferPlan)
    transfer_context: DSATransferContext | None = None
    fallback_reason: str | None = None
```

`process_instance_id` 在 Scheduler 进程启动时生成，`scope_id` 在该进程内递增。只有完整 `RequestKey` 能标识本地生命周期，不能依赖用户 request ID 唯一。

`DSAOperationRef` 区分 physical task `kind` 和 logical `obligations`。长 P 的一个 store 可以同时有 `{"promotion", "prefill_export"}`，同一个 ref 放入两个 lane；operation record 为每个 obligation 维护 consumer terminal/refcount，全部消费者终结且 execution/DMA lease 归零后才能清 bundle/candidate。失败必须 fan-out 到所有 obligations。

### 8.2 Scheduler route snapshot

新增不可变 snapshot：

```python
@dataclass(frozen=True)
class DSARouteSnapshot:
    request_key: RequestKey
    execution_seq: int
    route_epoch: int
    route_state: DSARouteState
    accepted_end: int
    completed_canonical_end: int
    external_computed_end: int
    initial_prefill_complete: bool
    raw_source_end: int
    sparse_source_end: int
    remap_end: int
    release_end: int
    promotion_desired_end: int
    active_source_generation_id: str | None
    active_source_receipt_bundle_id: str | None
    active_token_prefix_digest: str | None
    source_lease: DSASourceLease | None
    window_anchor: int
    next_window_start: int
    transfer_plan: DSATransferPlan
    transfer_context: DSATransferContext | None
```

在 `SchedulerOutput` 增加：

```python
dsa_routes: dict[RequestKey, DSARouteSnapshot]
```

实际序列化 map 应以 `RequestKey` 或和请求条目同位置的 typed field 表达，而不是仅靠字符串 key。`NewRequestData`、`CachedRequestData`、finish、abort 和 preemption action 都要携带 `RequestKey`。否则旧 finish/preemption 仍可能删除复用 ID 的新状态。

Scheduler 在 connector metadata 构造之前生成 snapshot。`route_epoch` 在 mode、boundary、source generation 或传输义务变化时递增；每次实际 model execution 另分配 `execution_seq`。SPARSE snapshot 必须带唯一 `DSASourceLease`，worker 在真实 stream fence 后释放。LMCache 和 worker 只能按 snapshot 执行，不能再用自己的 `prompt_len` 条件重算 mode。只传数值 boundary 无法证明 pointer 属于哪个 sealed generation。

### 8.3 RequestKey-aware connector event

不要继续只使用：

```text
dict[request_id, committed_end]
```

operation ID、range、expected set 和 generation 必须由 Scheduler-issued command 决定，而不是让各 worker 自行生成：

```python
@dataclass(frozen=True)
class DSAReceiptExpectation:
    participant: ParticipantIdentity
    receipt_kind: Literal[
        "storage", "source_seal", "npu_materialization",
        "route_epoch_complete", "quiesce_complete"
    ]
    kv_group: int
    layers: tuple[int, ...]
    chunks: tuple[tuple[int, int], ...]
    storage_tier: Literal["npu", "local_cpu", "mooncake"]
    minimum_guarantee: str


@dataclass(frozen=True)
class DSAOperationCommand:
    request_key: RequestKey
    operation: DSAOperationRef
    accepted_end_at_issue: int
    token_prefix_digest: str
    cache_namespace_fingerprint: str
    expected_receipts: tuple[DSAReceiptExpectation, ...]


@dataclass(frozen=True)
class DSAOperationReceipt:
    receipt_id: str
    request_key: RequestKey
    operation_id: str
    receipt_kind: Literal[
        "storage", "source_seal", "npu_materialization",
        "route_epoch_complete", "quiesce_complete"
    ]
    route_epoch: int
    input_generation_id: str | None
    output_generation_id: str | None
    accepted_end_at_seal: int
    token_prefix_digest: str
    cache_namespace_fingerprint: str
    range_start: int
    range_end: int
    kv_group: int
    participant: ParticipantIdentity
    covered_layers: tuple[int, ...]
    covered_chunks: tuple[tuple[int, int], ...]
    storage_tier: Literal["npu", "local_cpu", "mooncake"]
    status: Literal["complete", "failed"]
    lease_descriptor_id: str | None
    guarantee: Literal[
        "npu_materialized",
        "local_cpu_pinned",
        "remote_put_fenced",
        "remote_handoff_leased",
        "qualified_soft_ttl",
        "fault_domain_replicated",
    ]


@dataclass(frozen=True)
class DSAReceiptBundle:
    bundle_id: str
    request_key: RequestKey
    operation_id: str
    route_epoch: int
    input_generation_id: str | None
    output_generation_id: str | None
    source_manifest_id: str | None
    token_prefix_digest: str
    data_compatibility_fingerprint: str
    receipt_ids: tuple[str, ...]
    aggregate_status: Literal["complete", "failed"]
    raw_source_end: int
    sparse_source_end: int
    materialized_end: int
    lease_descriptor_id: str | None


@dataclass
class DSAOperationRecord:
    command: DSAOperationCommand
    receipts_by_expectation: dict[tuple, DSAOperationReceipt]
    status: Literal[
        "issued", "collecting", "ready", "activating",
        "committed", "failed", "superseded"
    ]
    deadline_ms: int
    consumer_status: dict[str, Literal["pending", "committed", "failed"]]
    bundle_id: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class DSAControlEvent:
    request_key: RequestKey
    operation_id: str
    route_epoch: int
    input_generation_id: str | None
    output_generation_id: str | None
    kind: Literal[
        "promotion_ready",
        "window_ready",
        "export_ready",
        "import_ready",
        "source_activation_ready",
        "store_failed",
        "source_revoked",
        "recovery_ready",
        "preemption_quiesce_ready",
    ]
    range_start: int = 0
    range_end: int = 0
    raw_source_end: int = 0
    sparse_source_end: int = 0
    receipt_bundle_id: str | None = None
    error_code: str | None = None
```

`KVConnectorOutput` 同时增加不可变 `dsa_receipts`、`dsa_bundles` 和 `dsa_events`。individual worker 只产生 receipt；executor 按 command exact-set 聚合后产生 bundle 和 canonical ready/frontier event。不能让单个 worker adapter宣告全局 publish。executor 根据真实 engine/rank/process incarnation 填充或验证 participant identity。expected obligation matrix 来自 command/capability，不能接受单个 emitter 自报 `required_groups` 就宣告 ready。

command builder 必须先把多 group/tier 需求展开为单 `kv_group` 的原子 expectation；一条 receipt 只能满足一个 expectation key。不能让 group 0 receipt 覆盖 `(0,1)` 的集合项。

Scheduler 维护 `dsa_operations[(RequestKey, operation_id)] -> DSAOperationRecord`，允许 receipts 跨多个 worker output 累积。完全相同 duplicate 幂等忽略，冲突 duplicate fail closed。finish/preemption/failure 会先把 record 标为 failed/superseded、保留有界 tombstone 拒绝迟到 ready，再清理 candidate generation/pin；不能只靠 request state 中一个 end 数字表示 operation 生命周期。

兼容模式 threshold=0 使用 `LEGACY` route，worker 继续执行当前 classifier/metadata；但仍创建 `RequestKey/DSARequestState`，供 operation registry、final-fence/quorum、stale-event 和 failure cleanup 使用。不能返回 `None` 后又声称这些安全修复生效。正阈值专属的 request routing/generation handoff 才按配置启用。

### 8.4 多 worker 聚合

完成聚合不能无条件取 `max`。

规则：

```text
任一 required worker/group 失败
  -> FAILED

全部 required worker/group 都成功
  -> READY

聚合 source coverage
  -> required participants、groups、layers 和 storage tier 的最小连续共同 frontier
```

不能只比较 layer 数量；必须验证 `covered_layers` 和 `covered_chunks` 恰好覆盖 command 的 expected set/range，拒绝重复项伪造完整计数。如果 `save_only_first_rank=true`，必须明确指定 authoritative writer，并验证只有该 participant 发布 storage receipt；其他 rank 仍报告 shared-handle/view 和 NPU materialization readiness。聚合键至少包含 `(RequestKey, operation_id, route_epoch, generation, range, kv_group, participant, storage_tier)`。

### 8.5 LMCache 元数据

在 `RequestTracker` 和 `ReqMeta` 增加：

```python
request_key: RequestKey
route_epoch: int
route_state: DSARouteState
transfer_plan: DSATransferPlan
transfer_context: DSATransferContext | None
completed_canonical_end: int
external_computed_end: int
initial_prefill_complete: bool
promotion_desired_end: int
raw_source_end: int
sparse_source_end: int
remap_end: int
active_source_generation_id: str | None
active_source_receipt_bundle_id: str | None
window_anchor: int
next_window_start: int
```

worker-owned map 从：

```text
dict[req_id, WorkerRetrieveState]
```

改为：

```text
dict[RequestKey, WorkerRetrieveState]
```

lookup pin、prepared sparse source、pending store、decode window、finish/preemption 和 completion 都使用相同 `RequestKey`。worker 对每个 `(execution_seq, route_epoch, source_generation_id)` 取得唯一 source lease，所有 layer load 和 NPU stream fence 完成后才释放；新 generation 接管且旧 lease refcount 归零后，旧 MemoryObj 才能 unpin。

lease registry 以 `(RequestKey, execution_seq, participant)` exact-set 记账。Scheduler/worker 重复 release 必须幂等，未知 lease fail closed；request finish 也要先 quiesce execution lease，不能直接清 source map。日志无需每 token 输出完整 lease payload，但功能协议必须逐 execution 持有。

P 和 D 的本地 `RequestKey` 不相同。Router 在发送 P 请求前先持久化 `ProducerAttemptBinding/source_epoch`；P admission 时 context 有 identity+attempt，export ready 后才补 `ProducerSourceBinding`，D dispatch 后再补 `ConsumerBinding`。跨机不能比较两个 Scheduler-local scope counter，也不能在 source manifest 尚未产生时构造假 binding。

## 9. Scheduler 判定算法

### 9.1 新请求

伪代码：

```python
def initialize_dsa_state(request, config, transfer_plan, transfer_context=None):
    threshold = config.dsa_context_length_threshold
    accepted = request.num_tokens

    if threshold == 0:
        return DSARequestState(
            request_key=new_request_key(request.request_id),
            route_state=DSARouteState.LEGACY,
            route_epoch=0,
            threshold=0,
            transfer_plan=transfer_plan,
            transfer_context=transfer_context,
        )

    if accepted >= threshold:
        state = DSARouteState.PROMOTING
        crossed_at = accepted
    else:
        state = DSARouteState.RESIDENT
        crossed_at = None

    return DSARequestState(
        request_key=new_request_key(request.request_id),
        route_state=state,
        route_epoch=0,
        threshold=threshold,
        threshold_crossed_at=crossed_at,
        transfer_plan=transfer_plan,
        transfer_context=transfer_context,
    )
```

长 prompt 在第一轮就是 `PROMOTING`，但初始 `promotion_desired_end` 不能凭完整 prompt 长度直接设为未来值；它从 worker-confirmed `C` 开始滚动。Prefill 期间 latent 仍全量 resident。中间 chunk 可以保存并 seal source，但 `initial_prefill_complete=false` 时强制 `M=R=0`。

每次 Scheduler 消费成功的 model output 后刷新；不能在 `_update_after_schedule()` 的乐观计数处调用：

```python
def consume_completed_execution(request, execution_receipt, chunk_size):
    state = request.dsa_state
    validate_execution_seq_and_canonical_digest(execution_receipt)
    state.completed_canonical_end = max(
        state.completed_canonical_end,
        execution_receipt.completed_canonical_end,
    )
    state.external_computed_end = max(
        state.external_computed_end,
        execution_receipt.external_computed_end,
    )
    state.initial_prefill_complete |= execution_receipt.initial_prefill_complete
    if state.route_state == DSARouteState.PROMOTING:
        state.promotion_desired_end = max(
            state.promotion_desired_end,
            align_down(state.completed_canonical_end, chunk_size),
        )
```

因此 chunked Prefill、低阈值和 promotion pending 时都会继续推进 desired end，但不会把未完成 target row、placeholder 或 rejected draft 当成 source。

第一版每个请求最多允许一个 promotion operation in flight：

```python
def maybe_submit_promotion(state):
    if state.route_state != DSARouteState.PROMOTING:
        return
    if (
        state.promotion_inflight is not None
        or state.source_activation_inflight is not None
    ):
        return  # desired end 可继续增长，但不并发提交第二个 operation
    if state.promotion_desired_end <= state.latest_sealed_sparse_source_end:
        return

    save_start = align_down(state.latest_sealed_raw_source_end, chunk_size)
    # S 若落在 partial chunk 中，必须重写该 chunk，而不是从 S 直接 append。
    state.promotion_inflight = issue_store_command(
        range_start=save_start,
        range_end=state.promotion_desired_end,
        input_generation_id=state.latest_sealed_generation_id,
        new_source_generation=True,
    )


def maybe_advance_promotion(request):
    state = request.dsa_state
    if state.route_state != DSARouteState.PROMOTING:
        return
    if (
        state.initial_prefill_complete
        and state.latest_sealed_generation_id is not None
        and state.source_activation_inflight is None
    ):
        remap = safe_remap_end(
            request,
            sparse_source_end=state.latest_sealed_sparse_source_end,
            completed_canonical_end=state.completed_canonical_end,
            initial_prefill_complete=True,
        )
        if remap > scratch_capacity:
            begin_source_activation_from_latest_sealed(request, remap)
            return
    maybe_submit_promotion(state)
```

这避免第一个 ready 切到 SPARSE 后，第二个合法 `promotion_ready` 被当成状态错误。重复 receipt 按 `(RequestKey, operation_id, receipt_id)` 幂等忽略；未知 operation fail closed。

### 9.2 Decode 输出接受后

在 speculative acceptance 已结算、`all_token_ids` 已追加，且对应 model output completion 已消费之后：

```python
def update_after_completed_output(request, execution_receipt):
    state = request.dsa_state
    consume_completed_execution(request, execution_receipt, lmcache_chunk_size)

    if (
        state.route_state == DSARouteState.RESIDENT
        and request.num_tokens >= state.threshold
    ):
        state.transfer_plan = derive_transfer_plan_for_promotion(
            previous=state.transfer_plan,
            deployment_role=instance_capability.node_role,
        )
        state.route_state = DSARouteState.PROMOTING
        state.threshold_crossed_at = request.num_tokens
        state.promotion_desired_end = max(
            state.promotion_desired_end,
            align_down(state.completed_canonical_end, lmcache_chunk_size),
        )
        state.route_epoch += 1

    maybe_advance_promotion(request)
```

`derive_transfer_plan_for_promotion()` 返回新的 frozen plan。PD Decoder 至少把 `must_persist_decode_windows` 置为 true，并保留已绑定的 transfer context；不能只改 route enum 后继续使用 admission 时的 import-only plan。

本轮 forward 仍按旧 snapshot 完成。下一轮才提交 promotion save。当前 vLLM 常见时序是 sampled token 已加入 `A`，而最新 token 的 KV 要到后续 forward 才进入连续 `C`，所以越阈瞬间通常是 `C=A-1`，不能在示例中假定二者相等。

### 9.3 收到 promotion ready

```python
def consume_promotion_ready(request, event):
    state = request.dsa_state

    if event.request_key != state.request_key:
        log_and_ignore_stale_event(event)
        return

    if is_duplicate_completed_operation(event):
        return
    if state.promotion_inflight is None or not event_matches_operation(event):
        fail_closed("unknown_or_mismatched_operation")
    if state.route_state != DSARouteState.PROMOTING:
        fail_closed("unexpected_state")

    bundle = operation_registry.consume_ready_bundle(event.receipt_bundle_id)
    validate_bundle_generation_digest_namespace_and_manifest(bundle)

    source_end = validate_monotonic_raw_source_coverage(
        event.raw_source_end,
        previous=state.latest_sealed_raw_source_end,
    )
    sparse_source = validate_aligned_sparse_coverage(
        event.sparse_source_end,
        source_end,
        previous=state.latest_sealed_sparse_source_end,
    )
    remap = safe_remap_end(
        request,
        sparse_source_end=sparse_source,
        completed_canonical_end=state.completed_canonical_end,
        initial_prefill_complete=state.initial_prefill_complete,
    )

    state.promotion_inflight = None
    state.latest_sealed_generation_id = event.output_generation_id
    state.latest_sealed_receipt_bundle_id = bundle.bundle_id
    state.latest_sealed_raw_source_end = source_end
    state.latest_sealed_sparse_source_end = sparse_source

    # Equality is structurally legal but reclaims no post-scratch block.
    # Keep promoting until a later rolling goal creates actual benefit.
    if remap <= scratch_capacity:
        maybe_advance_promotion(request)
        return

    begin_source_activation(
        request,
        candidate_generation_id=event.output_generation_id,
        candidate_bundle_id=bundle.bundle_id,
        proposed_remap_end=remap,
        transition_kind="promotion",
    )
```

`begin_source_activation()` 创建并保存 `source_activation_inflight`/operation record，把请求置为 `WAITING_FOR_SOURCE_ACTIVATION`，向全部 required participant 发带 next route epoch 的 activation command；此时不修改 active generation、M/R 或 block table。worker 建立新 pointer/source view 后返回 `route_epoch_complete` receipt。

收到 `source_activation_ready` 后才执行：

```python
def consume_source_activation_ready(request, event):
    state = request.dsa_state
    activation = validate_activation_operation_and_exact_bundle(event)
    candidate = load_latest_sealed_candidate(state, activation)

    # Build and validate everything before the no-fail commit section.
    next_epoch = state.route_epoch + 1
    proposed_remap = safe_remap_end(request, candidate.sparse_source_end)
    release_txn = kv_cache_manager.prepare_dsa_release(
        request_key=state.request_key,
        proposed_end=proposed_remap,
        source_generation_id=candidate.generation_id,
    )
    next_snapshot = build_next_route_snapshot(
        state, candidate, proposed_remap, next_epoch
    )

    committed_release = release_txn.commit_no_fail()
    commit_state_no_fail(
        state,
        active_candidate=candidate,
        remap_end=proposed_remap,
        release_end=committed_release,
        route_epoch=next_epoch,
        route_state=DSARouteState.SPARSE,
        snapshot=next_snapshot,
        operation_terminal="committed",
        terminal_bundle_digest=activation.bundle_digest,
        install_tombstone_if_all_consumers_terminal=True,
        clear_lane="source_activation_inflight",
        commit_parent_obligation=activation.transition_kind,
        request_status=RequestStatus.RUNNING,
    )
```

promotion 首次切换时同一 commit 初始化 `window_anchor/next_window_start=candidate.sparse_source_end`；window activation 时推进到该 command 的 `range_end`。旧 generation 只有在其所有 execution lease 归零后才 retire。activation 失败时零 block 修改：promotion 可进入 `FALLBACK_RESIDENT`，window 保持旧 active generation/frontier/cursor。commit 后出现任何不确定状态都视为 engine fatal。

同一 no-fail commit 还必须把 activation record 和对应 parent obligation 标成 `committed`、保存 bundle digest并清 lane。activation record 可立即 tombstone；共享 parent physical record 只有所有 consumers 终结后才 tombstone。之后针对 committed consumer 的 timeout/failure 只能作为 stale event 拒绝，绝不能再 unpin 已成为 active 的 generation。

release API 必须先完整验证 range、RequestKey、block ownership、null 状态、shared-bundle refcount 和 source generation，再以不可失败的 commit 修改 block table/refcount。worker 不能自行释放。

### 9.4 SPARSE 窗口推进

```python
def consume_window_ready(request, event):
    state = request.dsa_state
    assert state.route_state == DSARouteState.SPARSE
    validate_request_epoch_generation_and_window_operation(event)
    bundle = operation_registry.consume_ready_bundle(event.receipt_bundle_id)
    validate_bundle_generation_digest_namespace_and_manifest(bundle)

    new_source = validate_monotonic_raw_source_coverage(
        event.raw_source_end,
        previous=max(state.raw_source_end, state.latest_sealed_raw_source_end),
    )
    new_sparse_source = validate_aligned_sparse_coverage(
        event.sparse_source_end,
        new_source,
        previous=max(
            state.sparse_source_end,
            state.latest_sealed_sparse_source_end,
        ),
    )
    new_remap = safe_remap_end(
        request,
        sparse_source_end=new_sparse_source,
        completed_canonical_end=state.completed_canonical_end,
        initial_prefill_complete=True,
    )

    state.window_inflight = None
    state.latest_sealed_generation_id = event.output_generation_id
    state.latest_sealed_receipt_bundle_id = bundle.bundle_id
    state.latest_sealed_raw_source_end = new_source
    state.latest_sealed_sparse_source_end = new_sparse_source
    begin_source_activation(
        request,
        candidate_generation_id=event.output_generation_id,
        candidate_bundle_id=bundle.bundle_id,
        proposed_remap_end=new_remap,
        transition_kind="window",
        next_window_start=event.range_end,
    )
```

窗口 command 严格从 `next_window_start` 沿 `window_anchor + k*window_size` 提交，且同一请求最多一个 `window_inflight`。PROMOTING -> SPARSE 时由 Scheduler 原子初始化 cursor，LMCache 不再从旧 `prompt_len` 自行推导 anchor。窗口 store 或 activation 失败时保留旧 active generation/frontier/cursor 和新 live tail，不能倒退，也不能释放失败窗口。

### 9.5 operation 失败、超时和迟到事件

```python
def consume_operation_failed(request, event):
    record = operation_registry.match(event)
    if record.status in ("ready", "committed"):
        reject_late_failure_for_terminal_physical_operation(event)
        return
    cancel_and_fence_all_participant_work(record)
    rollback = prepare_failure_rollback(record, request)

    for obligation in record.command.operation.obligations:
        if obligation == "promotion":
            rollback.clear_lane("promotion_inflight")
            rollback.to_fallback_resident_and_running()
        elif obligation == "window":
            rollback.clear_lane("window_inflight")
            rollback.keep_old_active_source_and_cursor()
        elif obligation == "source_activation":
            rollback.clear_lane("source_activation_inflight")
            rollback.restore_pre_activation_status_and_source()
        elif obligation in ("prefill_export", "import"):
            rollback.clear_matching_transfer_lane(obligation)
            rollback.notify_router_failed_and_finish_or_retry()
        elif obligation == "recovery":
            rollback.clear_lane("recovery_inflight")
            rollback.finish_request()
        elif obligation == "preemption_quiesce":
            execution_fatal_without_freeing_blocks()

    rollback.clear_latest_candidate_if_owned_by(record)
    rollback.commit_no_fail_with_failed_tombstone()
    unpin_candidate_only_if_not_active_and_all_leases_dma_quiesced(record)
```

失败 consumer 必须按 RequestKey/operation/epoch/input-output generation 匹配并清除所有引用该 physical task 的 lanes；不能只清一个 end。重试创建新 operation ID/generation。相同迟到 receipt 被 tombstone 幂等忽略，和已记录内容冲突的迟到 receipt 触发 invariant violation。active generation 永远不能由失败 cleanup unpin；任何 candidate 在 store/DMA 未 quiesce 前也不能 unpin 或复用。

## 10. LMCache 行为改造

### 10.1 删除当前本地 sparse 分类

当前代码在：

```text
LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:7840-7842
```

使用：

```python
is_sparse_decode = self.enable_sparse_attention and (
    request.num_computed_tokens >= request_tracker.prompt_len
)
```

它只能判断“是否已经结束初始 Prefill”，不能表达 resident、promoting、sparse，也无法处理阈值。

改为：

```python
route = scheduler_output.dsa_routes[request_key]
if route.route_state == DSARouteState.LEGACY:
    is_sparse_decode = legacy_sparse_classifier(request)
else:
    is_sparse_decode = route.route_state == DSARouteState.SPARSE
```

### 10.2 RESIDENT

行为：

1. `ReqMeta.is_sparse_decode=False`。
2. 普通 dense prefix load/save 按基线 connector 逻辑执行。
3. PD export/import 不能因 resident 被跳过。
4. 不创建 sparse selected-token retriever。
5. 不发布可导致 latent release 的 DSA completion。
6. Decode window 的 DSA 特殊保存不启用。

### 10.3 PROMOTING

行为：

1. forward 仍使用 resident absolute indices。
2. 强制生成 transition save，即使 `save_decode_cache=false`。
3. 每轮读取最新 rolling `promotion_desired_end`；若已有 operation in flight，只更新 desired，不并发提交。
4. 提交时从 `align_down(S, chunk_size)` 重写 partial tail 到 desired；若 coverage 有洞，则 catch-up 保存完整连续范围，不能用两个不连续范围的最大 end 冒充覆盖。
5. 所有 required layer/group 都要返回 exact coverage receipt。
6. PD remote handoff 下还要等 Mooncake put fence 和 handoff lease receipt。
7. worker prepared sparse source 必须 sealed，证明 group 0 每层、每 chunk 的 pointer/MemoryObj 完整且不会被淘汰。
8. 只在上述条件全部满足后发布 `promotion_ready`。
9. promotion 期间请求可以继续 resident Decode；新增已完成 canonical token 只推动 desired。当前 operation 完成后，若 frontier 仍无释放收益再提交下一次 promotion；已经切入 SPARSE 则由 window cursor 接管。

现有 `num_saved_tokens` 在部分路径中会在 store 完成前乐观前移，见 `vllm_v1_adapter.py:1089-1098`。正阈值路线必须拆成：

```text
planned_source_end
submitted_source_end
raw_source_end
sparse_source_end
```

只有 receipt 成功才能更新 `raw_source_end`；只有 sealed sparse source receipt 成功才能更新按 chunk 对齐的 `sparse_source_end`。

正阈值路线不能复用当前 Prefill completion map 作为安全 receipt。当前 `_mark_prefill_committed()` 会在 final `_finish_save_batch()` fence 前直接写 `_completed_decode_window_saves`，且 unhealthy/passive/空 store result 也可能走到 mark；failure abort 没有形成可证明的 candidate 原子撤销。必须先改为 operation-local candidate；participant final fence 成功后才生成 individual receipt 进入 `KVConnectorOutput`，executor exact-set 聚合后才发布 bundle/frontier。这是实施步骤 1 的上线阻断项。

 10.3.1 sparse source seal

当前 `PreparedSparseSource` 已有 frozen 对象和 layer/pointer/chunk 结构校验，这是弱 seal；但它仍按裸 request ID 管理，缺少 operation、RequestKey、generation、token digest、跨 participant receipt 和 lease。“dense load/save 完成”本身不等于本设计要求的 sparse source 已准备好。强化 seal 至少要：

1. 以 `(RequestKey, operation_id, route_epoch, cache namespace fingerprint, canonical token-prefix digest, range)` 创建不可变 source generation。
2. 验证 group 0 的全部 required layers 和 `[0,Q)` chunks 都有可读 `MemoryObj`/pointer；group 1 的 transfer receipt 另行证明 indexer 已在 NPU materialize。
3. pin 该 generation，禁止 LocalCPU eviction、覆盖或 request ID 复用改变其指针。
4. 记录每层 chunk bitmap，而不是只记录最大 token end。
5. 等所有 required participant ack 后才发布 candidate `Q`；新 generation 激活后，旧 generation 还要等所有引用它的 execution lease 和 NPU stream fence 归零才能 unpin。

这里的 seal ack 只证明 candidate source 完整；它不等于 worker 已把下一 route epoch 绑定到该 generation。首次 release 和每次 window handoff 仍要经过第 9.3 节独立的 source activation barrier。

滚动扩展的新 generation 可以不可变地引用旧 generation 的完整 chunks，并为 partial tail/new chunks建立新对象，但最终 manifest 必须覆盖完整 `[0,Q)`；不能把只含 delta 的 pointer table 标为完整 source。

PD dense bootstrap 同样必须执行 seal。不能因为 Mooncake get 成功或 NPU dense load 成功，就假定后续 selected-token loader 已拥有完整、稳定的 CPU source。

### 10.4 SPARSE

行为：

1. `ReqMeta.is_sparse_decode=True`。
2. 正阈值新增 `LoadSpec.dsa_remap_end`，使用 Scheduler snapshot 的 `remap_end`；不要继续把不同语义塞进 `dsa_committed_end`。threshold=0 兼容路径保留旧字段。
3. 只读取 selected position `< remap_end` 的 latent。
4. `>= remap_end` 的 top-k position 保持绝对位置，从 live tail 读取。
5. 按当前 256-token window 保存新 live tail。
6. 新 window source 可读后发布 `window_ready`。
7. 每次 load 同时校验 `route_epoch + active_source_generation_id + token digest`，不能只传数值 boundary。

### 10.5 PD 强制传输

判断是否必须普通 dense save/load，不应只看 `kv_role`。Scheduler 根据部署角色和请求方向生成 `DSATransferPlan`；四个布尔义务可同时为 true。建议 connector extra config 明确：

```json
{
  "dsa_deployment_mode": "standalone|pd",
  "dsa_node_role": "standalone|prefill|decode"
}
```

同时接受 request-scoped `disagg_spec` 作为更强证据。

规则：

```text
dsa_deployment_mode=pd + dsa_node_role=prefill
  -> 短长请求 must_export_prefill=true
  -> remote_handoff_required=true

dsa_deployment_mode=pd + dsa_node_role=decode
  -> must_import_prefix=true
  -> 长请求或动态越阈后 must_persist_decode_windows=true
```

不能从 `kv_both` 推断节点角色。当前四个主脚本和 `81_decoder_start_dump.sh` 都是 `kv_both`。Decoder 长请求不能用单一 “import role” 表达，因为它先 import P prefix，随后还要 export/persist 自己生成的 Decode windows。

当前 `_should_decode_window_save()` 会在存在 `disagg_spec` 时直接跳过，layerwise 路径也留有不兼容 TODO。实施时必须让权威 `must_persist_decode_windows` 替换这项 legacy guard；否则恰好是 PD Decoder 的 window save 被禁用。

## 11. vLLM-Ascend SFA 混合行设计

### 11.1 每请求 boundary

对每个 Decode row：

```python
if route_state == DSARouteState.LEGACY:
    split_boundary[row] = legacy_dsa_boundary(row)
elif route_state == DSARouteState.SPARSE:
    split_boundary[row] = route.remap_end
else:
    split_boundary[row] = 0
```

`boundary=0` 的含义：

1. `prepare_sparse_indices()` 不选出 offloaded position。
2. selected count 为 0。
3. top-k 保持绝对 position。
4. resident request 使用完整真实 block table。

当前 `_validate_dsa_scratch_capacity()` 只在 staged boundary helper 中调用，部署使用的 native `_update_dsa_split_boundary_in_place()` 未执行同等校验。第一版必须在 native CPU metadata 构造或 kernel binding 前复用同一 fail-closed validation，不能把“runtime 会拒绝非法 boundary”描述为当前所有路径已经具备。

### 11.2 同一 batch 示例

```text
Request A: prompt 512，RESIDENT，1 decode row
Request B: context 20000，SPARSE，2 MTP rows
Request C: chunked Prefill，1024 input rows
```

metadata：

```text
A row boundary = 0
B row boundaries = committed/remap end
C rows request index = -1, boundary = 0
```

结果：

```text
A top-k 绝对读 NPU resident latent
B 历史 top-k remap 到 scratch，live tail 绝对读
C 不参与 Decode remap
```

### 11.3 sparse payload 只服务 SPARSE 请求

推荐保留所有 Decode row 的 attention metadata，但 connector payload 使用显式 request-row map：

```text
SPARSE rows -> selected_tokens + target slots
RESIDENT/PROMOTING rows -> selected_count=0，不创建 retriever
```

当前 `wait_for_layer_load()` 已经能按 `request_ids` 构造 `rows_of_req` 并处理 sparse request 子集，见 LMCache adapter `:5963-5995`。改造重点是让该子集只由 route snapshot 定义，并校验 RequestKey/generation，而不是再次按本地 phase 推断。

### 11.4 graph 规则

当前脚本未开启 staged SFA graph，native 路径适合第一版混合模式。

若 staged graph 不能表达 resident+sparse 混合，应回退 native SFA，而不能把整个 batch 回退 dense。只要 batch 中有一个 SPARSE 请求存在 null hole，整批无条件 dense fallback 就会读无效 KV。

### 11.5 shared pool 准入

短请求全量 resident 会持续占 latent bundle；长请求 Prefill 在 promotion 前也全量 resident。混合 batch 的准入仍必须同时计算两组和所有请求，不能因为长请求最终会释放就提前超卖。

## 12. 动态越阈流程

### 12.1 初始短请求生成后越阈

假设：

```text
threshold = 8192
initial prompt = 7000
```

流程：

```text
7000 .. 8191
  state=RESIDENT
  latent/indexer 全量 resident
  绝对索引 Decode

accepted_context_len becomes 8192
  当前 forward 正常结束
  Scheduler 标记 state=PROMOTING
  此时常见 A=8192、C=8191

next step
  promotion_desired_end=align_down(C,256)=7936
  LMCache 计划补齐连续 source；以后 C 前进时 desired 继续滚动
  attention 仍然 resident

all group/layer/remote receipts complete
  worker seals group-0 sparse source
  executor emits promotion_ready(RequestKey, S, Q, receipt_bundle_id)

Scheduler consumes event
  校验 RequestKey、participants、range、S/Q/C/L
  请求进入 WAITING_FOR_SOURCE_ACTIVATION
  all participants ack next route epoch/generation
  Scheduler 原子提交 active generation + remap/release + route snapshot
  state=SPARSE

following step
  SFA boundary > 0
  top-k 历史位置 sparse load 到 scratch
```

切换不是“长度刚等于 8192 的那一行 kernel 中途切换”，而是至少跨一个 Scheduler step 的事务。

### 12.2 promotion 存储较慢

如果第一次 operation 保存期间又生成了 100 个 token：

```text
first submitted source end = 7936
current accepted A = 8292
completed canonical C 通常至少为 8291
rolling promotion desired end = align_down(C, 256) = 8192
```

第一次 receipt bundle 到达前只更新 desired，不提交第二个 promotion operation。bundle 到达后先做 participant activation；ack 完成才可释放 `[scratch, safe_end<=7936)`。较新的 `[7936,C)` 保持 resident live tail，并由初始化为 7936 的 window cursor 接管。这样不需要等待 source 追平 `A`，也不会产生切换后的迟到 promotion event。

### 12.3 promotion 失败

在尚未释放任何 latent 前失败：

```text
PROMOTING -> FALLBACK_RESIDENT
```

本请求继续 resident，记录原因，并默认不反复重试，避免每个 Decode step 重复冲击故障 backend。可以提供有界重试策略，但不能默认无限重试。

### 12.4 MTP 不得提前触发

当前配置 `num_speculative_tokens=1`。若已接受长度为 8191，一枚 draft 尚未被 target 验收：

```text
accepted_context_len = 8191
state remains RESIDENT
```

只有 target output 返回并追加到 `all_token_ids` 后才重新判断。需要注意，“draft 全拒绝”只表示 draft contribution 为 0；target fallback sampled token 仍通常使 `A` 增加 1，因此可以把 8191 推到 8192。若 draft 被接受，返回列表还可能包含 accepted draft 加 bonus token，测试必须按实际 `len(generated_token_ids)` 更新 `A`，不能按 accepted draft 数更新。

## 13. 单机流程

### 13.1 单机短请求

```text
request admitted
  -> state=RESIDENT
  -> two groups allocate full blocks
  -> Prefill normal dense/resident
  -> generic LMCache dense save/load remains configurable
  -> Decode top-k uses absolute positions
  -> no sparse retriever
  -> no DSA completion capable of releasing latent
  -> finish frees all real blocks
```

当前单机脚本 `--max-num-seqs=1`，所以它不能实际形成长短混合 batch。代码必须支持 mixed；验证 mixed 时需要测试脚本把 `--max-num-seqs` 调大，生产配置是否调整由容量测试决定。

### 13.2 单机长请求

```text
prompt_len >= threshold
  -> state=PROMOTING from admission
  -> chunked/full Prefill remains resident
  -> LMCache LocalCPU stores both groups
  -> final exact receipt
  -> Scheduler release
  -> state=SPARSE
  -> per-layer selected latent LocalCPU->NPU
  -> decode window continues rolling save/release
```

### 13.3 单机已有 LMCache prefix hit

短请求：

```text
dense load both groups -> RESIDENT
```

长请求第一版推荐：

```text
dense load/compute to establish full resident layout
  -> seal complete sparse source
  -> release
  -> SPARSE
```

不要第一版就尝试“Scheduler 只分 scratch、完全不物化 latent 的 direct sparse bootstrap”。当前 shared pool、external hit allocation、indexer 冷启动和 failure recovery 都按完整逻辑 layout 假设，直接优化会扩大正确性风险。

## 14. PD 流程

### 14.1 PD 短请求

Prefill 节点：

```text
state=RESIDENT
  -> dense Prefill computes latent + indexer
  -> must_export_prefill + remote_handoff_required 覆盖 resident 的 sparse bypass
  -> final Prefill execution receipt 后发 prefill_export command
  -> Scheduler status=WAITING_FOR_PD_EXPORT
  -> both groups stored through LMCache RemoteBackend
  -> Mooncake put fenced，handoff lease 生效，export_ready quorum
  -> P emits cache-ready to Router
```

`RESIDENT` 不等于“无需 operation”。Prefill export 使用独立 `prefill_export` lane：`export_inflight` 未完成时，P 请求不能 cleanup/free source，也不能向 Router 报 ready。`consume_export_ready()` 校验完整 `DSAReceiptBundle` 和 lease descriptor，构造 `ProducerSourceBinding` 后发布 `/kv-ready`；Router 接受 ready 后，P 才可完成本地请求并释放 NPU block，remote lease 仍由 Router 管理。失败走 `/transfer-failed`。长 P 的 export 可以复用同一 store/source bundle，但 P ready 和本地 sparse release 是两个独立决策。

export success 原子清 `export_inflight` 并把 `prefill_export` consumer 标为 committed；若同一 physical record 还有 promotion consumer，bundle/candidate 继续保留，不能安装会拒绝合法 promotion 的全 operation tombstone。只有所有 consumers 终结后 physical record 才进入最终 tombstone。

当长 P 同时有 promotion 与 export obligation，Scheduler/adapter 应把相同 range 合并成一个 command/receipt bundle，由两个状态消费者引用，不能重复 D2H/put；任一消费者仍独立校验自己的 remote/local expectation。

Decode 节点：

```text
same prompt/token IDs
  -> LMCache lookup Mooncake
  -> Scheduler status=WAITING_FOR_PD_IMPORT
  -> connector-only dense import group 0 + group 1 into D NPU
  -> all participant/group/layer materialization receipts
  -> 下一 Scheduler step 才允许 model forward
  -> state=RESIDENT
  -> absolute top-k Decode
  -> no latent release
```

这满足“短请求走基线逻辑，但 PD 仍走 LMCache Mooncake 传输”。

### 14.2 PD 长请求

Prefill 节点：

```text
state=PROMOTING
  -> dense Prefill
  -> both groups LocalCPU + Mooncake handoff-leased
  -> P ready
```

Decode 节点第一版：

```text
Mooncake hit
  -> must_import_prefix=true
  -> WAITING_FOR_PD_IMPORT 下 dense bootstrap both groups
  -> import_ready quorum 后才允许 model forward
  -> verify/seal sparse source
  -> Scheduler release latent
  -> state=SPARSE
  -> must_persist_decode_windows=true
  -> subsequent Decode selected latent from LMCache，并保存新 window
```

这会在 D 初始阶段产生一次 full resident 内存峰值，但正确性边界清楚。待基础状态机和故障恢复资格化后，再设计 direct sparse bootstrap 优化。

#### 14.2.1 connector-only import 协议

新增 SchedulerOutput 字段：

```python
@dataclass(frozen=True)
class DSAConnectorOnlyImport:
    command: DSAOperationCommand
    transfer_context: DSATransferContext
    token_count: int
    external_computed_end: int
    latent_block_table: tuple[int, ...]
    indexer_block_table: tuple[int, ...]
    latent_slot_mapping: tuple[int, ...]
    indexer_slot_mapping: tuple[int, ...]

connector_only_imports: tuple[DSAConnectorOnlyImport, ...]
```

Scheduler 先为两组分配完整目标 blocks，再发 connector-only command。worker 调用独立的全层 dense import API，不依赖 `attn_metadata` 或 forward context；全部 get、D2H/H2D stream fence 和 participant materialization receipt 完成后，executor 才聚合 `import_ready`。

```python
def consume_import_ready(request, event):
    bundle = validate_import_bundle_manifest_digest_and_targets(event)
    imported_end = bundle.materialized_end
    external_end = max(0, imported_end - 1)

    txn = kv_cache_manager.prepare_connector_only_import_commit(
        request_key=state.request_key,
        latent_targets=bundle.latent_targets,
        indexer_targets=bundle.indexer_targets,
        materialized_end=imported_end,
        external_computed_end=external_end,
    )
    txn.commit_no_fail(
        request_num_computed_tokens=external_end,
        request_num_external_computed_tokens=external_end,
        dsa_completed_canonical_end=imported_end,
        dsa_external_computed_end=external_end,
        initial_prefill_complete=True,
        output_generation_id=bundle.output_generation_id,
        receipt_bundle_id=bundle.bundle_id,
        latest_sealed_raw_source_end=bundle.raw_source_end,
        latest_sealed_sparse_source_end=bundle.sparse_source_end,
        operation_terminal="committed",
    )

    if state.route_state == DSARouteState.PROMOTING:
        begin_source_activation_for_first_sparse_route(request, bundle)
    else:
        request.status = RequestStatus.WAITING  # 下一 step 才运行 last-token recompute
```

该 no-fail transaction 同时提交两组 block ownership/computed 标记、vLLM Core Request 字段、DSA state、import operation tombstone 和 waiting status；不能只更新旁路 dataclass。receipt/bundle 同时携带 P `input_generation_id` 和 D-local `output_generation_id`，后续 activation 只能绑定后者。全命中 N token 时，NPU materialized coverage 可以是 N，但 vLLM external-computed frontier仍为 N-1。import partial/failure 时请求保持 waiting 或失败，不能进入 model forward。

### 14.3 PD Decode 期间动态越阈

短 P prompt 到 D 后先 resident，初始 plan 只有 `must_import_prefix`。D 生成使上下文越阈时，Scheduler 在新 snapshot 中同时设置 `must_persist_decode_windows` 和所需 handoff/storage guarantee，D 自己执行 promotion catch-up save，把新增历史写到 D LocalCPU/Mooncake，再进入 SPARSE。

因此 Decoder 需要保存能力，当前 `kv_both` 可以保留。不要简单改成 `kv_consumer`，否则现有 adapter 会在 `wait_for_save()` 早退，无法完成动态越阈和 Decode window save。

### 14.4 Router ready 协议

当前仓库没有 Router、ready API 或 acknowledgement 实现；四台主机上的 engine 启动入口本身不能构成完整 PD 控制面。Router 必须作为第五个正式交付组件。它先生成 identity，再单调分配/持久化 producer source epoch 和 attempt，随后才向 P dispatch；source manifest 尚未产生时，不能伪造 `ProducerSourceBinding`。

P ready 不能等同于“Prefill forward 返回”。协议分阶段绑定：

```text
PDTransferIdentity
  = transfer_id + trace_id + data_compatibility_fingerprint

ProducerAttemptBinding（Router -> P，Prefill 开始前）
  = source_epoch + prefill endpoint + attempt_id + deadline

POST /kv-ready
  = identity + exact ProducerAttemptBinding + producer RequestKey
  + source manifest/generation + canonical digest
  + exact DSAReceiptBundle payload + handoff lease descriptor

POST /decode-dispatch
  = identity + ProducerSourceBinding + dispatch_epoch
  + DSATransferPlan + deadline

POST /decode-materialized
  = identity + source_epoch + dispatch_epoch
  + consumer RequestKey + import operation/bundle ID
```

Router 只有在 P 的 required remote receipts fenced 且 handoff lease 生效后才创建 `ProducerSourceBinding` 并 dispatch。D 创建自己的 `ConsumerBinding`，本地 Scheduler 校验 data compatibility 后构造完整 context。P 的 `source_epoch` 与 D 的 `dispatch_epoch` 分开；D 重试只增加后者，不能使仍有效的 P source 看起来陈旧。receipt bundle 必须随消息传输或存入双方都能验证的持久 registry，不能只给不可解析的 ID。

D 在 latent 和 indexer required source 均 ready、dense materialization quorum 完成前不能开始 Decode。当前 layerwise load 在模型层内逐层等待，较晚层失败时较早层已经执行，不能满足“partial get 时完全不 forward”。正阈值 PD 第一版必须增加 connector-only import step、`import_ready` event 和 `WAITING_FOR_PD_IMPORT` 门禁。D 进入长请求模式后，`must_import_prefix` 与 `must_persist_decode_windows` 同时成立，Router/connector 不能用互斥 producer/consumer 枚举覆盖前者。

Router 至少实现并持久化以下幂等状态机/API：

```text
POST /kv-ready             P -> Router
POST /prefill-dispatch     Router -> P
POST /decode-dispatch      Router -> D
POST /decode-materialized  D -> Router
POST /decode-quiesced      D -> Router
POST /transfer-failed      P/D -> Router
POST /lease-renew          Router -> lease owner
POST /lease-release        Router -> lease owner
GET  /health/config        Router 检查 data compatibility + role capability

CREATED -> P_DISPATCHED -> P_READY -> D_DISPATCHED -> D_MATERIALIZED -> RELEASED
                         \-> QUIESCING -> FAILED / EXPIRED -> RELEASED
```

每个状态有 deadline、source/dispatch epoch 和终态幂等规则。`/kv-ready` 只接受当前持久 attempt 完全匹配的 producer key/source epoch。`D_MATERIALIZED` 后正常释放 hard lease；失败先进入 `QUIESCING`，`/decode-quiesced` 必须绑定 source epoch、dispatch epoch、consumer key 和 import operation，所有 active attempt quiesce 后再 release。D 不可达时停止续租并等待资格化 TTL，不能主动回收仍可能被读取的对象。迟到旧 epoch completion 只能记录为 superseded。

### 14.5 Mooncake handoff 的保证边界

当前 Mooncake connector 固定 `replica_num=1`，prefer-local 时唯一 replica 可能就在 P segment；RemoteBackend pin 也不能提供跨进程 handoff lease。因此 `batch_put` 返回只能称为 `remote_put_fenced`，不能自动称为节点故障后持久可用。

PD 验收至少要求：

1. 实现按 manifest/transfer/source-epoch 和 active dispatch attempt 引用计数、可 acquire/renew/release 的 hard handoff lease；所有 attempt 为零后才释放。
2. receipt 明确 guarantee 是 `remote_put_fenced`、`remote_handoff_leased` 还是 `fault_domain_replicated`。
3. 如果业务要求 P 节点故障后仍可取，配置跨故障域副本和对应 quorum；单副本不满足。
4. 正阈值协议使用 versioned v2 cache namespace，纳入 weight revision、KV layout/quantization、token hash schema 和 model config fingerprint；只在 Router 比较当前 P/D config，无法隔离历史旧对象。threshold=0 默认继续生成字节级一致的 v1 key，除非显式执行 cache namespace 迁移。
5. 四份 YAML 显式设置基于最大对象大小和 SLO 标定的 `extra_config.transfer_timeout`；当前默认 1 秒。shield 后迟到 put 必须保留原 operation/epoch，不能为已失败重试发布 ready。

如果首版只能使用 soft pin，必须配置并资格化 `allow_evict_soft_pinned_objects=false`、明确最大 TTL 和 Router 续租；此时 guarantee 只能叫 `qualified_soft_ttl`，不能承诺精确 hard lease。lease descriptor 的 renew/release token 属于敏感信息，不进入普通日志。

这些能力未实现前，文档只能把 PD 标为设计目标，不能宣称现有四个主 engine 脚本已达到可靠 handoff。

### 14.6 当前脚本需要补充节点角色

保留 `kv_role=kv_both`，在 connector extra config 增加显式部署信息：

Prefiller 示例：

```json
{
  "kv_connector": "LMCacheAscendConnectorV1Dynamic",
  "kv_role": "kv_both",
  "kv_connector_module_path": "lmcache_ascend.integration.vllm.lmcache_ascend_connector_v1",
  "kv_connector_extra_config": {
    "dsa_deployment_mode": "pd",
    "dsa_node_role": "prefill"
  }
}
```

Decoder 示例：

```json
{
  "kv_connector": "LMCacheAscendConnectorV1Dynamic",
  "kv_role": "kv_both",
  "kv_connector_module_path": "lmcache_ascend.integration.vllm.lmcache_ascend_connector_v1",
  "kv_connector_extra_config": {
    "dsa_deployment_mode": "pd",
    "dsa_node_role": "decode"
  }
}
```

唯一 owner 定为 vLLM scheduler-side LMCache connector：它从 `kv_connector_extra_config` 解析并校验 `dsa_deployment_mode/dsa_node_role`，写入 instance capability 和 request transfer plan，然后在构造 LMCache config 前移除这两个键。不要交给当前 `_apply_extra_config()`，因为 `LMCacheEngineConfig` 没有这些字段。单机对应 `standalone/standalone`。

## 15. chunked Prefill、流式追加和 preemption

### 15.1 chunked Prefill

长 prompt 的完整长度在请求进入时已经已知。即使 Scheduler 每轮只 Prefill 4096 token，也应从 admission 起标记 `PROMOTING`。

每个 chunk：

```text
继续 resident 计算
按连续可保存范围提交 store
不因某个局部 chunk 小于 threshold 而走短路线
中间 chunk 的 store receipt 只推进 latest sealed candidate S/Q，不改 active route，不允许 release
```

只有最后一个 Prefill chunk 的 execution receipt 明确设置 `initial_prefill_complete=true`，且 source readiness 满足条件后，下一 Scheduler step 才能进入 SPARSE。仅凭 `C > scratch` 或某个中间 `promotion_ready` 不得释放；否则后续 Prefill row 使用 boundary=0 时会读取 null hole。

### 15.2 resident 状态下追加 prompt

如果请求仍为 `RESIDENT`，没有 null hole，可以按普通 Prefill 处理追加 token。追加后有效长度越阈，进入正常 PROMOTING。

### 15.3 sparse 状态下追加 prompt

已经 SPARSE 的 block table 中间有 null hole，不能把 boundary 改为 0 后直接运行 dense Prefill。

完整支持方案：

```text
SPARSE
  -> 当前 forward 完成后停止调度，取消旧 key 的异步 operation
  -> 创建新 RequestKey，route=RECOVERING
  -> Scheduler status=WAITING_FOR_DSA_RECOVERY
  -> 为 [scratch_capacity,R) 的每个 null latent logical block 分配真实 block
  -> dense restore [0,R) 到原始逻辑 slot
  -> 验证 scratch 原值已恢复、没有 null hole、participant/layer quorum 完整
  -> 执行 appended Prefill
  -> PROMOTING
  -> 重新保存/校验
  -> SPARSE
```

必须恢复 `[0,scratch_capacity)`，不能只填 null hole。SPARSE attention 已把 selected 历史 KV gather 到 scratch，这些物理 block 不再保存 token 0..scratch 的原始 dense KV；切回 absolute index 前必须用 source 覆写回原值。`[R,C)` live tail 原则上仍真实驻留，但也要验证 block ownership 和连续性。

建议增加明确协议：

```python
@dataclass(frozen=True)
class DSARecoveryCommand:
    operation_id: str
    source_request_key: RequestKey
    target_request_key: RequestKey
    restore_start: int          # 当前为 0
    restore_end: int            # 至少为旧 R
    source_generation_id: str
    token_prefix_digest: str
    source_receipt_bundle_id: str


@dataclass(frozen=True)
class DSARecoveryReceipt:
    operation_id: str
    target_request_key: RequestKey
    participant: ParticipantIdentity
    kv_group: int
    covered_layers: tuple[int, ...]
    covered_chunks: tuple[tuple[int, int], ...]
    restored_range: tuple[int, int]
    status: Literal["complete", "failed"]
```

worker 必须走 dense restore slot mapping，不得复用 selected-token scratch mapping。旧 block ownership 到新 `RequestKey` 的 handoff 必须在 Scheduler 中原子完成，旧 finish/preemption action 不能再释放新 key 的 block。Scheduler 收齐可信配置要求的所有 participant/group/layer/chunk receipt，并重新检查 `[0,C)` 的 latent block table 无 null、scratch 内容 generation/digest 匹配后，才解除 `WAITING_FOR_DSA_RECOVERY`。分配、source 或 restore 任一失败都终止请求，不能宣告 `FALLBACK_RESIDENT`。

如果第一版不实现原位 rehydrate，必须明确拒绝 sparse request 的 streaming append，并让上层以完整 token 历史创建新请求。不能静默继续并产生错误结果。

### 15.4 preemption

当前 `_preempt_request()` 会释放所有 KV group block 并把 `num_computed_tokens` 清零，所以不能复用第 15.3 节“scratch/live tail 仍在”的原位 recovery。

第一版采用与 vLLM preemption 一致的全量重建语义：

```python
@dataclass(frozen=True)
class DSAPreemptionAction:
    old_request_key: RequestKey
    preemption_seq: int
    rebuild_mode: Literal["dense_recompute", "pd_dense_import"]
    operation: DSAOperationRef
    expected_receipts: tuple[DSAReceiptExpectation, ...]
```

```text
停止旧 RequestKey 调度，status=WAITING_FOR_PREEMPTION_QUIESCE
  -> 发送 typed DSAPreemptionAction，不再只发裸 request ID
  -> Ascend runner/connector 停止旧 retrieve/store/DMA 并等待 stream fence
  -> 收齐所有 required participant quiesce receipt
  -> free 两组旧 block，清理 retriever/pin/lease
  -> 创建新 RequestKey，C=Q=M=R=0
  -> eligible 请求 route=PROMOTING，否则 RESIDENT
  -> initial_prefill_complete=false
  -> 用完整 canonical token history 重新执行 dense chunked Prefill
  -> 最终 Prefill completion + exact source receipt
  -> 再进入 SPARSE
```

PD Decoder 也可选择重新执行第 14 节的全量 dense import，但必须恢复 group 0 和 group 1，并经过 `WAITING_FOR_PD_IMPORT`；不能只恢复 `[0,R)` latent。未来若做快速 restore，必须为两组重新分配完整 `[0,C)` layout，并证明 group 0/group 1 都有满足故障模型的 storage-backed/pinned source；未保存 live tail 则重算。

finish/preemption action 必须携带旧 key，所有旧 completion 因 key 不匹配被忽略。Ascend runner 必须在 `_update_states` 和任何可能覆盖/释放 block 的动作前同步调用 handler；只有所有旧 operation 不再访问 block/pointer 时才 ack。quiesce 失败按 execution fatal 处理，Scheduler 不能先 free。当前 dynamic connector 和 NPU runner 的转发不完整，应作为前置修复。

executor 收齐 `quiesce_complete` exact bundle 后发 `preemption_quiesce_ready`。Scheduler success consumer 在同一 no-fail transaction 中：终结/tombstone quiesce record、释放旧两组 blocks、把旧 key 标为 preempted、创建新 key 和初始 rebuild state，再解除 waiting。任一 participant 失败或 deadline 到期均 execution fatal 且零 free；不能绕过 ready event。

## 16. 失败策略

### 16.1 promotion store 失败

此时没有释放：

```text
PROMOTING -> FALLBACK_RESIDENT
```

可以继续正确推理，只损失内存优化。

### 16.2 SPARSE window store 失败

保持：

```text
old S/Q/remap/release frontier
new unsaved live tail resident
```

不能发布失败窗口，不能释放新 tail。可以稍后重试。

### 16.3 SPARSE retrieve 失败

已经释放的 latent 不在 NPU，不能简单切回 resident attention。

首版必须：

```text
sparse_retrieve_failure_policy=fatal_execution
-> 当前 model batch/execution 失败
-> 该 batch 所有请求都不发布 output/accepted token
-> engine 按 fatal execution policy 终止或重启
-> 不在 forward 中途改变 route state
```

这是新增的 DSA executor policy（第一版也可固定为唯一行为），不是现有 `kv_load_failure_policy`。后者只处理 connector 返回的 `invalid_block_ids`，不能捕获 layerwise model forward 中途抛错。

当前 selected load/wait 是 layerwise 的；某层抛错会让整个 model forward 异常，Scheduler 收不到能只失败某个请求的结构化 output。更早的模型层也可能已执行。因此第一版不能承诺“只终止当前请求”。只有未来实现 request-aware execution error、隔离/重放其余 batch rows和整步事务回滚，能够丢弃本轮输出、恢复 query-token KV writes、speculative acceptance/RNG/runner 状态，并在任何新 forward 前执行第 15.3 节的完整 dense restore，才可以把运行时 retrieve failure 改为请求级 `RECOVERING`。

如果 `source_revoked` 在提交任何模型层之前被 control plane 发现，Scheduler 先把请求置为 `WAITING_FOR_DSA_RECOVERY`、递增 route epoch 并停止发布 snapshot；确认没有已发出的旧 epoch 后，才能切换到完整 LocalCPU generation、执行第 15.3 节 recovery 或失败。不能只切枚举值。第一版已禁用 async，因此该 drain 条件可执行；未来 async 必须有 route-epoch completion barrier。

当前两组 invalid block recovery 仍按单组 tuple unpack，需要先修复为 `(kv_group, block_id)` 或 request-level reset。

### 16.4 remote cache miss

PD Decoder 短请求可选择完整 Prefill 重算，然后保持 resident。PD Decoder 长请求若尚未 release，也可重算并重新 promotion。

已经 SPARSE 的请求遇到 remote source 丢失时，只有 sealed、leased 且 coverage/digest 完整的 LocalCPU generation 可在 worker ack 激活后继续服务；否则首版必须失败。所谓“恢复重算”只有在拥有完整 token history、能够建立新 RequestKey/block layout 并从头执行时才成立。

### 16.5 exact receipt

promotion/window ready 必须证明：

```text
RequestKey 匹配
route epoch、operation、generation、range 匹配且连续无洞
canonical token-prefix digest 和 cache namespace fingerprint 匹配
kv_group 匹配
token range 完整
required participant、exact layer set 和 exact chunk set 完整
每层 MemoryObj/chunk pointer coverage 完整
NPU->CPU store fence 完成
需要 remote 时 Mooncake put fenced，所需 handoff lease/replica guarantee 成立
source generation 已 seal/pin，且旧 generation 的 lease 尚未提前释放
无错误状态
```

generator 正常结束本身不是 storage/handoff receipt。

## 17. 性能阈值标定

### 17.1 不能只看单请求 latency

记录：

| 指标 | 目的 |
|---|---|
| TTFT | Prefill 和初始 store 成本。 |
| TPOT | 每层 sparse H2D 对 Decode 的影响。 |
| output throughput | 高并发是否因释放 latent 而提升。 |
| NPU KV resident bytes | 实际节省。 |
| host cache bytes | CPU 成本。 |
| H2D bytes/step | sparse 回载成本。 |
| Mooncake bytes/latency | PD 成本。 |
| preemption/queue time | shared pool 容量改善。 |

### 17.2 建议数据点

```text
prompt/context: 2K, 4K, 4352, 6K, 8K, 12K, 16K, 32K, 64K
batch:          1, 2, 4, 8, 16, 32
output:         128, 512, 2K, 8K
mode:           resident-only, current feature, threshold routing
deployment:     single, PD warm, PD cold
```

### 17.3 选择标准

阈值应选择为：

```text
最小的一个 context length，使得：
  吞吐/可承载并发收益
  > store + lookup + sparse H2D + 同步成本
并且 P99 TPOT 满足业务 SLO
```

单机和 PD 的经济阈值可能不同。需求只要求一个环境变量，因此可以在不同部署脚本中给它不同值，但同一 PD 集群的 P/D 节点必须一致。

## 18. 各仓库具体修改清单

### 18.1 vLLM

| 文件 | 修改 |
|---|---|
| `vllm/v1/request.py` | 增加 route state、等待状态、`RequestKey`、transfer context/plan 和 frontiers。 |
| `vllm/v1/core/sched/output.py` | 增加 route、operation、connector-only import、source activation、typed preemption action 和双 fingerprint。 |
| 默认及 Ascend 全部 `SchedulerOutput` constructors | default/make_empty/dynamic-batch/recompute/balance-schedule 都填充新字段，unsupported 时 fail closed。 |
| `vllm/v1/outputs.py`、executor 聚合 | 传 individual receipt 与 `DSAReceiptBundle`，使用可信 participant identity 和 exact-set 聚合。 |
| `vllm/v1/core/sched/scheduler.py` | operation registry、completed execution、Prefill gate、PD export/import、source activation、quiesce waiting 和状态迁移。 |
| `vllm/v1/core/sched/async_scheduler.py` | 第一版正阈值拒绝；未来支持时实现 route-epoch drain 和 canonical completion。 |
| `vllm/distributed/kv_transfer/kv_connector/v1/lmcache_connector.py` | 唯一解析/校验 `dsa_deployment_mode/dsa_node_role`，不转交未知 LMCache config。 |
| `vllm/v1/core/kv_cache_manager.py` | RequestKey-aware prepare/no-fail-commit release transaction 和 recovery API。 |
| `vllm/v1/core/kv_cache_coordinator.py` | 两组恢复和 mixed resident/sparse 准入。 |
| `vllm/v1/core/single_type_kv_cache_manager.py` | release 接受安全 `release_end`；增加 hole rehydrate 支持。 |
| Scheduler invalid block 路径 | 改为 group-aware 或 request-level 恢复。 |

不要只采用兄弟分支 `2639ca0b` 中在旧 `remove_skipped_blocks()` 增加阈值判断的做法。当前 HEAD 的 `remove_skipped_blocks()` 已经是 no-op，且单点判断无法处理 PD、mixed batch、动态越阈和存储状态。

### 18.2 vLLM-Ascend

| 文件 | 修改 |
|---|---|
| `vllm_ascend/envs.py` | 定义唯一阈值环境变量。 |
| Ascend platform 配置逻辑 | 规范化阈值、校验依赖、写入 `VllmConfig`。 |
| `worker/model_runner_v1.py` | 传 route/execution lease，回报 canonical/external frontier，执行 connector-only import 和 preemption quiesce。 |
| `attention/sfa_v1.py` | boundary 按请求 route state 生成，支持 mixed rows；native 路径补 scratch validation。 |
| `attention/utils.py` | connector sparse wait 只覆盖 SPARSE request rows。 |
| staged graph route | mixed 模式明确回退 native，不允许错误 dense fallback。 |

### 18.3 LMCache

| 文件 | 修改 |
|---|---|
| `integration/vllm/vllm_v1_adapter.py` dataclass 区 | Tracker/ReqMeta 加 RequestKey、epoch、generation、transfer context 和 frontier。 |
| 同文件 `get_num_new_matched_tokens()` | lookup 不自行决定最终 sparse mode。 |
| 同文件 `build_connector_meta()` | 消费 `dsa_routes`，删除 prompt-phase 布尔推断。 |
| 同文件 `_build_request_meta()` | resident、promoting、sparse 三条显式路径。 |
| 同文件 decode-window helpers | 使用 Scheduler cursor；`must_persist_decode_windows` 替换 disagg legacy skip。 |
| 同文件 completion helpers | candidate 只暂存，final fence 后生成 individual receipt；由 executor 聚合 bundle。 |
| `integration/vllm/lmcache_connector_v1.py` | 暴露 export/import/activation/quiesce command、receipt 和 dedicated connector-only API。 |
| `v1/gpu_connector/sparse.py` | 现有 `PreparedSparseSource` 增加 generation/digest/lease。 |
| `lmcache/utils.py::CacheEngineKey` | 增加 versioned v2 fingerprint namespace；threshold=0 默认保留字节级一致 v1 key。 |
| storage manager/Mooncake connector | exact tier receipt、hard/qualified lease API、显式 timeout 和迟到 operation reconciliation。 |

### 18.4 LMCache-Ascend

| 文件 | 修改 |
|---|---|
| `integration/vllm/vllm_v1_adapter.py` | 转发 route/RequestKey，完善 preemption。 |
| `integration/vllm/lmcache_ascend_connector_v1.py` | dynamic connector 转发 `handle_preemptions` 和新 completion。 |
| `v1/cache_engine.py` | prepared source 强 seal/lease；实现全层 connector-only dense import。 |
| `v1/npu_connector/npu_connectors.py` | required layer 无 CPU tensor 时 fatal，不得静默 `continue`。 |
| native kernels 调用前 | selected source/target 做范围检查。 |

Mooncake 数据面不需要理解阈值，但必须暴露可验证的 put fence、handoff lease/replica guarantee。阈值和请求状态仍留在 vLLM/LMCache 控制面。

### 18.5 Router/部署控制面

新增正式 Router 组件，负责第 14.4 节 staged binding、source/dispatch epoch、transfer persistence、deadline/retry、D materialized ack、lease acquire/renew/release、quiesced failure cleanup 和 `/health/config` 角色矩阵。这不是上述四个仓库任一现有脚本可替代的能力，必须单独实现、部署和测试。

## 19. 部署脚本修改示例

### 19.1 单机

在 `deploy_1node/run_1node_8npu_glm51_feature.sh` 的环境变量区增加：

```bash
VLLM_ASCEND_DSA_CONTEXT_LENGTH_THRESHOLD=8192 \
```

`kv-transfer-config` 增加：

```json
"kv_connector_extra_config": {
  "dsa_deployment_mode": "standalone",
  "dsa_node_role": "standalone"
}
```

`vllm serve` 参数增加：

```bash
--no-async-scheduling
```

### 19.2 四机

五个启动入口，包括 `81_decoder_start_dump.sh`，都必须通过共享 include 增加：

```bash
export VLLM_ASCEND_DSA_CONTEXT_LENGTH_THRESHOLD=8192
```

同时增加 `--no-async-scheduling`。Prefiller 配置 `dsa_node_role=prefill`，Decoder 配置 `dsa_node_role=decode`；dump 启动方式不得绕过这些安全参数。

阈值不要重复写入四份 LMCache YAML，避免两个配置源冲突。

### 19.3 配置路径修正

四机脚本还应显式使用各自主机 YAML：

```text
174 -> 174_prefiller_lmcache_config.yaml
55  -> 55_prefiller_lmcache_config.yaml
81  -> 81_decoder_lmcache_config.yaml
46  -> 46_decoder_lmcache_config.yaml
```

启动前 `unset MOONCAKE_CONFIG_PATH` 或明确检查它不会覆盖 YAML。

四份主机 YAML 还要显式配置 `extra_config.transfer_timeout`，并完成第 14.5 节 lease/replica 资格化。最后增加 Router 启动、P/D endpoint 注册、data fingerprint equality 和 instance role-matrix 检查；只启动四个 vLLM engine 不算 PD 验收完成。

## 20. 测试矩阵

### 20.1 配置测试

| 用例 | 期望 |
|---|---|
| unset/0 | 旁路阈值状态机并保留 classifier/metadata/v1 cache key；共享 false-ready/quorum 修复仍启用。 |
| 负数/字符串 | 启动失败。 |
| threshold 小于 scratch | 合法且 warning；可进入 PROMOTING，但 source frontier 足够前不得 release。 |
| threshold 等于 scratch | 合法；threshold 本身不冒充 boundary。 |
| 大于 max model length | 所有请求 resident，warning。 |
| four-repo flags 不一致 | 启动失败。 |
| chunk/block/window 不对齐 | 启动失败。 |
| shrink-latent + async scheduling（含 threshold=0） | 第一版启动失败。 |
| data fingerprint 不一致或 instance role capability 不满足 | 启动失败。 |
| native boundary validation 未启用 | 启动失败。 |
| P/D role/topology 不同但 data fingerprint 相同 | 按角色矩阵通过，不能比较整个 instance hash。 |
| threshold=0 | 继续生成字节级一致的 v1 cache key；正阈值使用隔离的 v2 namespace。 |

### 20.2 边界测试

对 threshold `T`：

```text
T - 1 -> RESIDENT
T     -> PROMOTING
T + 1 -> PROMOTING
```

只有 receipt 完成后才进入 SPARSE。

同时测试：

```text
scratch_capacity
scratch_capacity + 1
first aligned sparse frontier
window boundary - 1
window boundary
window boundary + 1
```

另构造：

1. 完整 prefix lookup 时先有 `A=N,S=N,C=0`，import 后为 `C=N,external_computed_end=N-1`；验证 release 始终受 C 限制且不混淆 E/C。
2. `S=513` 的 unfull dense coverage，扩展时从 512 重写 partial chunk，并只把 `Q=512` 用于 sparse frontier。
3. SFA 直接校验 `boundary==scratch_capacity` 合法，但 Scheduler 因无回收收益仍发布 0，直到 frontier `> scratch_capacity`。
4. receipt 的 `S>A_at_seal`、token digest 或 cache namespace 不匹配时 fail closed。
5. `Q` 只按 chunk 对齐但不按 window 对齐时，`L` 使用 `window_anchor` 相对 lattice。

### 20.3 动态越阈

1. 初始 7000，threshold 8192，逐步生成到 8191、8192、8193。
2. 检查 8192 所在 forward 仍使用 resident snapshot。
3. promotion pending 时继续生成，结果与全 resident 基线一致。
4. receipt bundle 到达前 `freed_blocks=0`；bundle 到达但 activation quorum 未齐时仍为 0。
5. activation ack 完成并原子 commit 后，下一 step 才出现 positive boundary。
6. SPARSE 后输出与 resident 基线逐 token 一致。
7. 每次 worker-confirmed `C` 前进都刷新 rolling desired end，不读取乐观 `num_computed_tokens`。
8. promotion pending 时始终只有一个 operation in flight；重复/迟到 receipt 幂等处理。
9. 切入 SPARSE 时 window anchor/cursor 从 active `Q` 原子初始化。
10. source seal 完成但 activation ack 未齐时 `freed_blocks=0`、不发布新 route。
11. activation 失败保持旧 active generation；commit 后故障按 engine fatal。
12. 越阈时 PD Decoder frozen transfer plan 被替换为包含 window persistence 的新 plan。
13. 中间 Prefill ready 先到、final gate 后对齐 desired 不变时，直接激活既有 candidate，不要求多一次 store。

### 20.4 MTP

| 场景 | 断言 |
|---|---|
| draft 全拒绝 | draft contribution 为 0，但 fallback sampled token 仍使 `A` 通常加 1。 |
| draft 接受 | `A` 按实际 generated token list 增长，不按 accepted draft 计数。 |
| 两行选中相同 position | request-level union 只加载一次。 |
| 两行选中不同 position | scratch capacity 不越界。 |
| 两行跨 window | `L` 取尚未完成 target rows 的最小 position。 |

### 20.5 mixed batch

构造：

```text
短 resident Decode
长 sparse Decode
正在 promotion 的 Decode
chunked Prefill
```

断言：

1. resident/promoting row boundary=0。
2. sparse row boundary=remap_end。
3. sparse payload 只包含 SPARSE request，或其他 row selected_count=0。
4. resident top-k 仍为绝对位置。
5. sparse request 的 null hole 不被 dense attention 读取。
6. allocator 准入不超卖。
7. 中间 chunk receipt 到达时 `initial_prefill_complete=false`、`freed_blocks=0`。
8. native 和 staged 路径都拒绝 `0 < boundary < scratch_capacity`。

### 20.6 PD

| 用例 | 断言 |
|---|---|
| 短 P -> D | 两组 Mooncake put/get，D resident，无 release。 |
| 长 P -> D | P handoff lease ready；D import/materialization 后 promotion/sparse。 |
| P group 1 缺失 | D 不 ready。 |
| Mooncake put timeout | Router 不 dispatch 或请求失败。 |
| Mooncake get partial | D 不 forward。 |
| P/D threshold 不一致 | health/config 检查失败。 |
| D 动态越阈 | D catch-up save 后切 sparse。 |
| D 长请求 | 同时满足 import prefix 和 persist decode windows，不被互斥 role 覆盖。 |
| transfer retry | 新 dispatch epoch/consumer key 不接受旧 ready。 |
| D import partial | 请求保持 `WAITING_FOR_PD_IMPORT`，不提交 model forward。 |
| P object eviction | D ack 前 handoff lease 阻止回收，或 transfer fail closed。 |
| P 节点故障 | 只有配置跨故障域 replica 时才宣称可恢复。 |
| 历史旧 cache object | namespace fingerprint 不同，不得命中。 |
| put wait timeout 后迟到 | 旧 operation 标记 superseded，不发布 ready。 |
| Router 重启 | 从持久 transfer state 恢复，幂等处理 ready/ack。 |
| P export pending | P 保持 `WAITING_FOR_PD_EXPORT`，不 cleanup、不发 Router ready。 |
| connector-only import | 两组目标 block/slot 完整；无 attention metadata 也能全层 materialize。 |
| N-token import | `C=N`、external-computed `E=N-1`，下一 step 重算最后 token。 |
| D dispatch retry | 只增加 dispatch epoch，不改变仍有效的 P source epoch。 |
| Prefiller retry/改派 | Router 先分配新 source epoch；旧 attempt 的 ready 被拒绝。 |
| lease expiry/failure | 先 quiesce dispatch/import，再 release；Router 可续租且不泄漏。 |
| qualified soft lease | 禁止 soft-pinned eviction并验证 TTL；否则不能标 handoff guarantee。 |

### 20.7 生命周期和失败

1. request ID 复用或 Scheduler 重启时，旧 process-incarnation RequestKey completion 被忽略。
2. PROMOTING 时 preemption。
3. SPARSE 时 preemption。
4. promotion store partial allocation。
5. 某一 required layer 完全为空。
6. group 0 成功、group 1 失败。
7. operation/receipt 乱序和重复，及旧 source generation lease 延迟释放。
8. window save 失败后保持旧 frontier。
9. sparse retrieve 失败后禁止 resident fallback。
10. SPARSE request 追加 prompt 时进入 RECOVERING 或明确拒绝。
11. 若实现 streaming recovery，则同时恢复 scratch 原值和 null holes，receipt 前 Scheduler 不提交 forward；否则接口明确拒绝。
12. layerwise retrieve 中途失败时整个 execution/batch 无输出被接受，engine 按 fatal policy 处理。
13. preemption 后两组全量 dense 重建，旧 live tail 不被假设仍驻留。
14. release transaction 注入异常时要么零修改，要么请求 fatal，不出现 partial holes + boundary=0。
15. receipts 跨多个 worker output 到达，operation registry exact-set 聚合后才发 bundle。
16. operation 失败清 candidate/pin，迟到相同 receipt 幂等、冲突 receipt fail closed。
17. preemption quiesce receipt 到达前 block 不释放；typed action 不退化成裸 request ID。
18. 每个 execution source lease 在真实 stream fence 后释放，旧 generation refcount 清零前不 unpin。
19. committed activation/import 后迟到 failure 只命中 tombstone，不清 lane、不 unpin active generation。
20. 长 P 单 physical store 同时服务 promotion/export；两个 consumer 独立终结，失败向两者 fan-out。
21. `preemption_quiesce_ready` exact quorum 前零 free；失败/超时 execution fatal。
22. connector-only import 的 core Request、两组 KV manager ownership、DSA state 和 operation terminal 原子更新。

### 20.8 NPU 端到端

至少比较：

```text
resident-only reference
threshold routing
current all-feature compatibility mode
```

比较项：

```text
输出 token 完全一致
logprob 容差
NPU resident KV bytes
latent/indexer block count
TTFT/TPOT/throughput
LocalCPU/Mooncake bytes
frontier/release 顺序
无非法 NPU memory access
```

## 21. 验收标准

1. 正阈值下，`accepted_context_len < threshold` 的请求永不释放 latent。
2. `accepted_context_len >= threshold` 只进入 PROMOTING；没有 exact bundle 和 source activation quorum 时仍不释放。
3. SFA validation 接受 `boundary==scratch_capacity`，但 Scheduler 实际 sparse snapshot 为 0 或大于 scratch capacity，避免无收益切换。
4. `release_end <= remap_end <= min(sparse_source_end, completed_canonical_end, resident_tail_start)` 始终成立。
5. 未验收 draft 不参与阈值；target 返回的 fallback/bonus token按实际 canonical output 在下一 step 生效。
6. mixed batch 中每个请求独立分流，不使用 batch 级全局开关。
7. PD 短请求仍完成 P Mooncake put 和 D dense get。
8. `kv_both` 不再被误当成节点角色。
9. process-incarnation-aware `RequestKey` 防止陈旧 completion、finish、preemption、pin 和 prepared source 复用。
10. promotion 失败前无 release，可以安全 resident fallback。
11. 首版 SPARSE layerwise retrieve 失败会使整个 execution/batch fatal 且不接受本轮输出；没有结构化失败和整步回滚时不承诺只终止一个请求。
12. 若支持 SPARSE streaming append，其 recovery 同时还原 scratch payload 和 null holes；第一版未实现时必须显式拒绝，不能提交 dense attention。
13. 所有 required participant/group/layer/chunk/tier receipt 和 generation/digest 校验成功后才能 publish ready。
14. 单机和 PD 输出与 resident reference 一致。
15. 阈值开启后，短请求 TPOT 不承担 sparse selected-load 开销。
16. `S` 可在 import 前大于 `C`，也可不按 chunk 对齐；external-computed `E` 与 completed canonical `C` 分开，release 仍受 `Q/C/L` 约束。
17. PD Decoder 长请求可以同时 import P prefix 并持久化自己的 Decode windows。
18. threshold 未设置或为 0 时不改变当前请求分类/metadata/v1 cache namespace；通用安全修复允许纠正错误 failure/release 行为。
19. `initial_prefill_complete=false` 时无论 `Q` 多大都不释放。
20. 所有可能释放 latent 的第一版路径都强制 async scheduling 关闭；未来开启前必须完成 execution/route-epoch drain。
21. PD Decode 在 connector-only import quorum 前不进入 model forward；P object 保持 handoff lease 到 D ack。
22. active source generation 被 execution lease 引用期间不能 unpin；activation ack 后新旧 generation 与 release 原子 handoff。
23. 当前仓库未提供 Router/lease，因此现有四机脚本不直接满足本设计的 PD 验收。
24. PD Prefill 不论 resident/promoting，都在 export bundle/lease ready 前保持 waiting，不能提前 cleanup。
25. operation registry 负责 deadline、failure、duplicate 和 superseded tombstone；ready 事件不能绕过它。
26. connector-only import 以一个 no-fail transaction 更新两组 ownership、vLLM computed 字段、C/E 和 operation terminal。
27. preemption 在 quiesce exact quorum 前不释放 block；shared physical task 的全部 logical consumers 终结前不清资源。

## 22. 明确拒绝的简单方案

### 22.1 只在 `DSALatentManager` 加一个 `if prompt_len < threshold`

问题：

1. 当前 `remove_skipped_blocks()` 已是 no-op。
2. 短请求仍执行保存、lookup、sparse metadata 和 connector wait。
3. LMCache/SFA 不知道请求是 resident。
4. 动态越阈没有 catch-up save。
5. PD dense transfer无法表达。

### 22.2 只在请求进入时按初始 prompt 分类

问题：永远无法支持短请求生成后越阈。

### 22.3 整个 batch 只要有长请求就全部 sparse

问题：短请求会付出无收益的传输；若整个 batch 因短请求回退 dense，又会让长请求读取 null hole。

### 22.4 LMCache 和 SFA 各自重新算长度

问题：不同步的 token/frontier 和 speculative 状态会造成分支不一致。

### 22.5 看到 `committed_end` 就立即切换

问题：没有 RequestKey/epoch、group/layer/chunk coverage、source generation、handoff guarantee 和 live-tail 校验。

### 22.6 SPARSE load 失败后直接走基线

问题：基线 dense attention 会读取已经释放的 null hole，属于精度错误，不是性能降级。

### 22.7 把 Prefiller 改成 producer、Decoder 改成 consumer 就结束

问题：Decoder 动态越阈和 Decode window 也需要保存；当前 consumer 路径会在 `wait_for_save()` 早退。节点角色应独立于 capability role 表达。

## 23. 推荐实施顺序

1. 先修复当前 Prefill false-ready、两组 invalid-block recovery、dynamic connector preemption 和 empty-layer fail-open；未修复前禁止生产释放。
2. 增加 Scheduler-issued command、operation registry、individual receipt/bundle、可信 quorum、RequestKey/epoch 和 generation/digest/execution lease。
3. 增加环境变量、data/instance capability handshake、versioned cache namespace，并在正阈值第一版强制关闭 async scheduling。
4. 实现 source seal->activation->atomic release 两阶段事务、completed/external frontier 和 initial-Prefill gate。
5. 在 vLLM 实现 Request state、全部 SchedulerOutput 构造、waiting status、route snapshot 和分 lane 单 in-flight operation。
6. 在 LMCache 删除本地 sparse 推断，按 snapshot 实现 RESIDENT/PROMOTING/SPARSE、authoritative window cursor 和 generation handoff。
7. 在 SFA 实现逐请求 mixed boundary，并补齐 native/staged 相同的 scratch validation。
8. 实现 promotion catch-up save、partial chunk rewrite 和安全 step-boundary 切换。
9. 实现 typed preemption quiesce 后全量重建、request ID reuse、window/activation failure；streaming append 首版可明确拒绝。
10. 实现 Router staged binding、PD Prefill export、hard/qualified Mooncake lease、connector-only import 和显式节点角色，再验收 PD。
11. 接入第二份文档的日志，执行故障注入、NPU E2E 和 Router/Mooncake lease 测试。
12. 最后资格化 async route-epoch pipeline、请求级 retrieve 回滚、原位 RECOVERING 和 direct sparse PD bootstrap。

该顺序先建立不可破坏的正确性边界，再优化首次加载和内存峰值。阈值分流看似只是一个 `if`，实际跨越 Scheduler、block allocator、attention row metadata、LMCache 请求状态、NPU 传输和 PD ready 协议；只有请求级事务状态机才能同时满足混合 batch 和动态越阈。
