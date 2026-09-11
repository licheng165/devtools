# GLM-5.2 四仓 Layerwise Prefill Cache 百万上下文移植详细设计方案

## 0. 文档定位

本文给出在以下四个当前 `glm52-model-port` 分支上，迁移
`origin/layerwise_prefill_cache` 语义并支持 GLM-5.2、四机 2P2D、
`max_model_len=1,000,000` 的详细设计：

| 仓库 | 当前 HEAD | 参考特性 HEAD |
|---|---|---|
| vLLM | `ed07cb71a5c09d37278b3147eb23dd09e433cae5` | `404554c294ab76b9780ed1d1b8440a2782629d25` |
| vLLM-Ascend | `018bbbbae0e52f385238b517e5ee83f725e3759f` | `928730c79735f321cbe824ae77d28c6cc73d20e6` |
| LMCache | `ca6f861f2a060620e5f87dd5eb87cd6864462ce4` | `554d2f427b8ec86e23e9c6d8ed16631e9eb1b899` |
| LMCache-Ascend | `7a4e504cac46458f057c0424e1c8208fb8b52905` | `1c82c04d260f0675be4c1c5d7a2d578c3d6053c5` |

本文只新增设计文档，不修改四仓业务代码。实施时应以函数和类型名为锚点，
不要依赖本文记录的行号。

本文和已有两份 GLM-5.2 文档的关系是：

- `GLM-5.2 固定四仓版本仅模型升级最小改造报告.md` 说明 shared-indexer
  模型升级闭包。
- `GLM-5.2 官方提交回迁与四仓兼容实施方案.md` 说明官方提交来源和
  79:22 基础移植。
- 本文只处理百万上下文所需的 P 节点逐层双 bank cache、D 节点稀疏驻留、
  四仓异步生命周期和部署验收。

## 1. 执行结论

### 1.1 目标可以实现，但不是单独迁移 P-node 开关

`origin/layerwise_prefill_cache` 的核心价值是把 P 节点 NPU KV 从“所有层、
完整上下文常驻”改成“两个逐层复用的物理 bank”。在当前 BF16 KV 几何下，
它可以把单卡支持 1M 所需的 P 侧 KV slab 从约 `103.65 GiB` 降到最低约
`2.626 GiB`。

但是参考分支明确把 D 节点排除在首版之外。D 节点继续 full-resident 时仍需
约 `103.65 GiB/card`，在当前日志显示的 `22.89 GiB` 可用 KV 内存下无法启动。

因此本项目的端到端闭包必须是：

```text
P 节点：layerwise global slab + LATENT/INDEXER 各自双 bank
D 节点：完整 INDEXER 常驻 + LATENT compact scratch + LMCache selected retrieve
CPU/Mooncake：保存 79 LATENT + 22 INDEXER 的完整 1M 前缀
```

只完成第一行不能宣称“四机 2P2D 支持 1M”。

### 1.2 四个特性分支不能直接 cherry-pick

直接合并存在确定性阻断：

1. vLLM 特性分支仍按 LATENT/INDEXER 等长 layer pair 构造 global slab，
   GLM-5.2 的 79:22 会启动失败。
2. vLLM-Ascend 特性分支把 LATENT group 的 bank 复制给 INDEXER metadata。
   execution 6 应为 LATENT bank 0、INDEXER bank 1，复制后会读写错误 bank。
3. LMCache 特性分支的逐层状态使用全局 `current_layer/self.num_layers`，会把
   INDEXER group-local row 3 与 model execution 6 混用，并在 shared-consumer
   层间隙出现停滞或错序。
4. LMCache-Ascend 特性分支的大量 active path 仍使用全局
   `self.num_layers`，不能表达 79/22。
5. 参考设计写出了 `allocation_generation`、`source_done`、`persist_done`，
   但代码没有完整建立 generation owner 和两阶段完成协议。
6. 当前 `glm52-model-port` 已包含 shared-indexer、79:22、staged SFA、
   compact external admission、shared CPU 和 Mooncake 修复。整文件覆盖会丢失这些修复。

正确方式是以当前四个 HEAD 为实现基线，把特性提交作为 reference commits 做
semantic port。

### 1.3 上线边界

首个 1M 版本固定以下边界：

| 项目 | 首版要求 |
|---|---|
| 模型 | GLM-5.2，运行时注册结果预期 79 LATENT / 22 INDEXER |
| KV dtype | BF16；W4A8C8 权重不等于 KV C8 |
| block size | 128，必须由运行时 spec 再校验 |
| P/D | 2P2D，每侧 DP2 × TP8 |
| DCP/PCP/PP | 均为 1，即不启用 DCP、PCP、PP |
| MTP | `num_speculative_tokens=1` |
| P 执行 | 首轮 eager；PIECEWISE 作为后续性能门禁 |
| D 执行 | PIECEWISE + staged SFA graph |
| prefix cache | 关闭 |
| long D request | 必须完整命中 LMCache，禁止在 D 上 dense fallback |
| 1M 并发 | 每个 D replica 首版最多一个 1M 级请求；其他请求排队 |

生产代码不得硬编码 79、22 或 producer 列表。它们只作为当前 artifact 的 golden
和启动日志验收值。

## 2. 当前部署真值

### 2.1 四机角色

| IP | 角色 | DP rank | 执行模式 | 当前可用 KV 证据 |
|---|---|---:|---|---:|
| `7.150.4.174` | P | 0 | eager | P 日志约 `20.78 GiB` |
| `7.150.5.55` | P | 1 | eager | 需现场复测 |
| `7.150.5.81` | D | 0 | PIECEWISE + staged SFA | D 日志约 `22.89 GiB` |
| `7.150.1.46` | D | 1 | PIECEWISE + staged SFA | 需现场复测 |

四个脚本当前都使用：

```text
max_model_len=179840
max_num_batched_tokens=4096
max_num_seqs=32
tensor_parallel_size=8
data_parallel_size=2
pipeline_parallel_size=1
VLLM_ASCEND_DSA_UNBUNDLE=1
VLLM_ASCEND_DSA_TWO_GROUPS=1
VLLM_ASCEND_DSA_SHRINK_LATENT=2
VLLM_ASCEND_DSA_DISABLE_INDEX_LMCACHE=0
```

P 侧 `gpu_memory_utilization=0.93`，D 侧为 `0.9`。D 侧还设置：

```text
VLLM_ASCEND_SFA_STAGED_GRAPH=1
VLLM_ASCEND_SFA_STAGED_GRAPH_CAPTURE_SIZES=10,20,25,32
LMCACHE_ENABLE_DSA_COLD_COMPACT_LOAD=true
```

### 2.2 LMCache/Mooncake 配置风险

当前四份 YAML 不一致：

| IP | `max_local_cpu_size` | `global_segment_size` | page-first |
|---|---:|---:|---:|
| `7.150.4.174` | 90 GiB | 100,000,000,000 B | true |
| `7.150.5.55` | 90 GiB | 100,000,000,000 B | true |
| `7.150.5.81` | 120 GiB | 100,000,000,000 B | true |
| `7.150.1.46` | 90 GiB | 100,000,000,000 B | true |

1M 数据按 chunk 256 向上取整后的 KV payload 已约为 `90.020 GiB`，因此 90 GiB
必然不足。`100,000,000,000 B` 只有约 `93.132 GiB`，虽理论上能放一个裸 payload，
但不足以同时覆盖 allocator 元数据、对齐、在途 D2H、重试对象和安全余量。

四机首版应统一为至少：

```yaml
max_local_cpu_size: 120
extra_config:
  global_segment_size: 137438953472  # 128 GiB
```

前提是每台 host 的 NUMA/共享内存可用物理内存实测满足要求。若实现会同时保留
两个完整请求或双份序列化对象，120/128 GiB 仍不够，不能靠 overcommit 上线。

## 3. GLM-5.2 拓扑真值

### 3.1 运行时层集合

当前 MTP1 artifact 的预期注册结果为：

```text
LATENT rows:  0..78，共 79 行
INDEXER rows: 0..21，共 22 行
```

INDEXER 对应的 model execution 为：

```text
0, 1, 2, 6, 10, 14, 18, 22, 26, 30, 34,
38, 42, 46, 50, 54, 58, 62, 66, 70, 74, 78(MTP)
```

57 个 shared consumer 没有 INDEXER cache，不允许制造 dummy row。

### 3.2 统一 topology ABI

四仓必须共享同一个不可变 descriptor。建议在 vLLM 的 runtime
`KVCacheConfig` 中携带，LMCache connector 构造时直接接收，不允许缓存两仓重新
解析 `indexer_types` 或依赖字符串 fallback。

概念结构如下：

```python
@dataclass(frozen=True)
class DSAKVRow:
    layer_name: str
    execution_ordinal: int
    kv_group: int
    row_ordinal: int
    bank: int

@dataclass(frozen=True)
class DSAExecutionRow:
    execution_ordinal: int
    latent: DSAKVRow
    indexer: DSAKVRow | None

@dataclass(frozen=True)
class DSAKVTopology:
    executions: tuple[DSAExecutionRow, ...]
    rows_by_group: tuple[tuple[DSAKVRow, ...], ...]
    signature: str
```

字段语义：

| 字段 | 语义 |
|---|---|
| `execution_ordinal` | 模型实际执行顺序；用于验证 callback 属于哪个 execution |
| `kv_group` | 0 为 LATENT，1 为 INDEXER |
| `row_ordinal` | 当前 group 内稠密行号；用于 generator、CPU object、pointer row |
| `bank` | `row_ordinal % 2`，必须按 group 独立计算 |
| `layer_name` | vLLM 注册的唯一 cache layer name |
| `signature` | 层名、execution、group、row、shape、dtype、block size 的稳定摘要 |

### 3.3 为什么 bank 不能使用 model layer 奇偶

双 bank 是每个 KV group 自己的传输流水线，不是两个 group 共享一个 bank cursor。

| execution | LATENT row/bank | INDEXER row/bank |
|---:|---:|---:|
| 0 | 0 / 0 | 0 / 0 |
| 1 | 1 / 1 | 1 / 1 |
| 2 | 2 / 0 | 2 / 0 |
| 3 | 3 / 1 | 无 |
| 4 | 4 / 0 | 无 |
| 5 | 5 / 1 | 无 |
| 6 | 6 / 0 | 3 / 1 |
| 10 | 10 / 0 | 4 / 0 |
| 78 | 78 / 0 | 21 / 1 |

如果 execution 6 把 LATENT bank 0 复制给 INDEXER，INDEXER 会覆盖 row 2 仍可能
在保存的 bank 0。正确选择是 INDEXER group 自己的 row 3/bank 1。

### 3.4 ABI 不变量

启动时必须验证：

1. group 0 非空，每个 execution 恰有一个 LATENT row。
2. group 1 非空，每个 INDEXER row 有唯一 exact LATENT sibling。
3. 每组 `row_ordinal` 从 0 开始连续，无重复和 hole。
4. `bank == row_ordinal % 2`。
5. shared consumer 的 `indexer is None`。
6. MTP execution 独立于 backbone consumer-producer reuse map。
7. 四仓打印的 topology signature 完全一致。
8. 运行中 descriptor 不可变；变化必须重启并使用新 cache namespace。

任何 heterogeneous topology 下的 layer-name parse fallback、positional `zip()`、
“找不到就使用 execution ordinal”都必须 fail closed。

## 4. 参考特性的实际机制

### 4.1 vLLM allocator/control plane

参考提交：

| 提交 | 可复用语义 |
|---|---|
| `46721d93b3` | connector block lease、异步 save completion 聚合 |
| `b9f25ec632` | `PrefillLayerBundlePool`、parent reservation、bank metadata |
| `9a9903ab52` | 跨 rank slab reconciliation |
| `957d10f6fe` | 两 bank 和 transfer-window connector API |
| `404554c294` | 容量与 maximum context 日志 |

核心类型和路径：

```text
vllm/v1/core/dsa_shared_pool.py
  DSASharedBlockOwner.PREFILL_RESERVED
  DSABlockAllocationMode
  PrefillLayerBundlePool

vllm/v1/core/block_pool.py
  BlockPool.pin_blocks
  DSASharedLogicalBlockPool.get_new_blocks/free_blocks/pin_blocks

vllm/v1/core/kv_cache_utils.py
  KVCacheBlock.bank_block_ids
  KVCacheBlock.allocation_mode
  get_kv_cache_config_from_groups
  get_kv_cache_configs

vllm/v1/core/kv_cache_coordinator.py
  acquire_connector_block_lease
  release_connector_block_lease

vllm/v1/core/sched/output.py
vllm/v1/worker/gpu_model_runner.py
  block_ids_by_bank 和 allocation_mode 传播
```

参考设计把 parent bundle 展开成 `L` 个 layer-agnostic child：

```text
child_bundle_id = physical_slot * C + parent_bundle_id
physical_slot   in [0, L)
parent_bundle_id in [1, C]
child capacity K = L * C
```

`child_bundle_id=0` 是 global null。P 节点所有 layer 绑定同一个 global raw slab，
运行时仅通过 block table/slot mapping 选择当前 bank 的 child IDs。

### 4.2 vLLM-Ascend data plane

参考提交：

| 提交 | 可复用语义 |
|---|---|
| `1bd33d809` | model runner bank table、请求 bank state |
| `0cac6f0dd` | save/load 与 output projection/HCOM 重叠 |
| `c6d560b82` | transfer submit 移到 SFA 完成之后 |
| `928730c79` | profile 时 idle DP worker 处理 |

正确窗口顺序以最终参考代码为准：

```text
SFA 完成
-> 提交 save(current group rows)
-> 提交 load(next group rows)
-> _v_up_proj
-> o_proj / HCOM
-> finish save publication
```

`enable_dsa_cp_with_o_proj_tp` 与该窗口不兼容，首版必须 fail closed，不能插入
全局 synchronize 伪造支持。

### 4.3 LMCache control plane

参考提交：

| 提交 | 可复用语义 |
|---|---|
| `423974d8` | layerwise bank API |
| `63a204c6` | 延迟 layer store |
| `433ff914` | load/save window pipeline |
| `76d02919` | producer windowed save |
| `1cba93f8` | save phase completion 校验 |
| `554d2f42` | shared cache 初始化后容量校验 |

参考分支的 `LayerwiseSaveKey`、全局 `current_layer` 和全局 required-groups barrier
不能照搬。当前 GLM-5.2 分支的以下提交必须保留：

```text
11072ff6  registered group cardinality
a4ea7f3f  active path per-group layer count
c6698647  Mooncake per-group sampled/completeness
ca6f861f  runtime KVCacheConfig 传递
```

### 4.4 LMCache-Ascend event/data plane

参考提交：

| 提交 | 可复用语义 |
|---|---|
| `70a94a0` | 动态 layerwise slot mapping |
| `3388595` | layer compute 与 store overlap |
| `e875cc7` | 两 bank transfer events |
| `1c82c04` | pre-HCOM/post-HCOM save phase |

当前 GLM-5.2 分支的以下基础必须保留：

```text
e2e749e  _GroupLayout authoritative cardinality
3f7ed0e  layerwise store per-group
c8b2c29  retrieve/shared passive per-group
fdb1a4f  connector transfer/handle per-group
7a4e504  wrapper 与最终 cardinality 修复
```

## 5. 内存模型与容量结论

### 5.1 运行时几何

以下数字来自当前 1M 启动日志的 BF16 spec，实施代码必须从 spec 动态推导：

```text
block_size = 128 tokens
LATENT width = 576
INDEXER width = 128
dtype bytes = 2

LATENT page  P_l = 128 * 576 * 2 = 147,456 B
INDEXER page P_i = 128 * 128 * 2 = 32,768 B
bundle page  B   = lcm(P_l, P_i) = 294,912 B

latent blocks per bundle  r_l = B / P_l = 2
indexer blocks per bundle r_i = B / P_i = 9
```

若实际 Ascend runtime 注册出 132-byte record、C8 key+scale 或其他 shape/dtype，
必须重新计算，并让旧 topology/layout signature cache miss。不能继续套用本节数字。

### 5.2 full-resident 为什么需要 103.65 GiB

对 `T=1,000,000`：

```text
n_blocks = ceil(T / 128) = 7,813
q_latent = ceil(7,813 / 2) = 3,907 bundles
q_index  = ceil(7,813 / 9) =   869 bundles
q_full   = 4,776 bundles
```

当前 DSA shared pool 是 79 个矩形 raw tensor，每个 tensor 都含自己的 null bundle：

```text
full_bytes = 79 * (4,776 + 1) * 294,912
           = 103.651 GiB/card
```

这与以下日志一致：

```text
0831-1-prefiller.txt: need 103.65 GiB, available 20.78 GiB
0831-1-decoder.txt:   need 103.65 GiB, available 22.89 GiB
```

### 5.3 P 节点双 bank global slab

P 节点每个 bank 需要完整可见前缀的 LATENT 和 INDEXER child bundles：

```text
required_children(T)
  = 2 * (ceil(ceil(T / block_size) / r_l)
       + ceil(ceil(T / block_size) / r_i))
```

1M 时：

```text
required_children = 2 * (3,907 + 869) = 9,552
L = 79
C_min = ceil(9,552 / 79) = 121 parent bundles
K = L * C_min = 9,559 child bundles
```

global slab 只有一个 null child：

```text
P_slab_min = (79 * 121 + 1) * 294,912
           = 2.626 GiB/card
```

建议首轮 P 节点使用 `C=138`：

```text
K = 79 * 138 = 10,902 children
P_slab = (10,902 + 1) * 294,912 = 2.995 GiB/card
理论单请求上限 = 8,919 blocks * 128 = 1,141,632 tokens
```

这提供约 14% token headroom，但不代表可以同时运行两个 1M 请求。scheduler 必须
按每个请求的实际 `required_children(T)` 做 admission，不能用 `max_num_seqs=32`
推导长请求并发。

### 5.4 D 节点 sparse-managed 预算

D 节点不能使用 P 的 layerwise execution cache直接替代 decode cache，因为 lightning
indexer 每步要扫描完整历史 INDEXER。首版沿用当前 compact external 设计：

```text
INDEXER：完整上下文常驻
LATENT：只保留 top-k × decode rows 的 compact scratch
历史 LATENT：按当前层 top-k 从 LMCache 选取并装入 scratch
```

当前 `index_topk=2048`、MTP1，所以：

```text
sparse_rows = num_speculative_tokens + 1 = 2
scratch_blocks = 2048 * 2 / 128 = 32
scratch_latent_bundles = ceil(32 / 2) = 16
indexer_bundles = 869
D_required_bundles = 885
```

保持当前 79 个 per-layer raw tensor 时：

```text
D_sparse_bytes = 79 * (885 + 1) * 294,912
               = 19.224 GiB/card
```

该值低于日志中的 `22.89 GiB`，但只剩约 3.67 GiB 余量，必须在真实 staged graph、
adapter reservation、allocator fragmentation 下复测。任何 worker 可用 KV 小于该值时
都是 No-Go。

D 侧单个 1M 请求仅 INDEXER 就消耗 869 bundles。当前内存不支持每个 D replica
并行多个 1M 请求；首版 admission 必须把第二个 1M 请求排队，而不是 OOM 或回退到
dense LATENT。

### 5.5 CPU 和 Mooncake payload

BF16 原始 KV 每 token：

```text
79 * 576 * 2 + 22 * 128 * 2 = 96,640 B/token
```

LMCache chunk size 为 256：

```text
rounded_tokens = ceil(1,000,000 / 256) * 256 = 1,000,192
payload = 1,000,192 * 96,640 = 90.020 GiB
```

这是一个请求的一份裸 payload，不含：

- MemoryObj/bitmap/key 元数据。
- shared CPU allocator 对齐和碎片。
- D2H 正在写入但尚未持久化的对象。
- Mooncake 序列化、重试和网络在途对象。
- 第二个并发请求。

因此 120 GiB 只是“一份 1M 请求 + 有界在途窗口”的首版目标，不是任意并发承诺。

## 6. 统一生命周期设计

### 6.1 请求 arena

每个 P 请求拥有：

```text
RequestPrefillArena
  request_id
  allocation_generation
  group[0].bank[0/1]
  group[1].bank[0/1]
  allocated_child_ids
  source_leases
  pending_persist_jobs
```

四个 allocation leg 必须在同一个 allocator transaction 中完成：

```text
LATENT bank 0
LATENT bank 1
INDEXER bank 0
INDEXER bank 1
```

任一步失败，全部回滚。chunked prefill 增长时只分配 delta，但仍须四路原子。

### 6.2 generation owner

`allocation_generation` 必须由 vLLM core/scheduler 生成，而不是 connector 猜测：

- 新请求 arena 分配时递增。
- 同一 arena 的 chunk extension 不变。
- preemption/cancel 后重新调度必须产生新 generation，并从 execution 0 重算。
- request ID 重用仍必须得到不同 generation。
- 64-bit 单调计数到溢出时 fail closed，不允许 wrap 后继续运行。

### 6.3 完成 key

建议统一 key：

```text
(request_id,
 allocation_generation,
 execution_ordinal,
 kv_group,
 row_ordinal,
 bank,
 chunk_start,
 chunk_end,
 save_job_id)
```

现有 `LayerwiseSaveKey=(req_id, kind, group, start, end)` 不足以防 request ID reuse、
preemption 和迟到回调 ABA，必须扩展。

### 6.4 两阶段完成

每个 save job 状态：

```text
ALLOCATED
-> COMPUTING
-> SAVE_SUBMITTED
-> SOURCE_DONE
-> PERSIST_DONE
```

语义：

| 状态 | 保证 | 允许动作 |
|---|---|---|
| `SAVE_SUBMITTED` | store stream 已接收 D2H | 保持 source lease |
| `SOURCE_DONE` | D2H 完成，CPU MemoryObj 已独立持有数据 | 对应 NPU bank/child 可覆盖或释放 |
| `PERSIST_DONE` | 所有要求 completion 的 backend 已成功 commit | 该 layer/range 可计入 P 请求最终完成 |

P 节点只有所有必需 LATENT/INDEXER row、所有 chunk 都 `PERSIST_DONE` 后，才能向
PD router 宣告 KV 可供 D 节点使用。

stale generation completion 可以清理自己持有的旧 event/host object，但不得：

- 修改当前 arena bank 状态。
- 释放当前 generation 的 child。
- 推进当前请求 committed frontier。
- 把当前请求标记完成。

### 6.5 parent 回收

parent 可回收条件：

```text
all child allocator_refcount == 0
AND all child source_lease_count == 0
```

不必等待 `PERSIST_DONE`，因为 `SOURCE_DONE` 后 CPU MemoryObj 已独立拥有数据。
但是请求成功仍必须等待 `PERSIST_DONE`。

### 6.6 有界 backpressure

必须同时限制：

```text
pending_host_save_jobs
pending_host_save_bytes
pending_backend_futures
```

达到任一上限时，阻塞后续 bank 复用或 layer submit，不能无限占用 CPU 内存，也不能
丢弃 save。限制值必须进入启动日志和 metrics。

## 7. P 节点逐层执行设计

### 7.1 global slab

P 节点最终 `KVCacheConfig` 应包含一个 global raw tensor，而不是 79 个 per-layer
raw tensors：

```text
size = (L * C + 1) * bundle_page
shared_by = 全部 79 LATENT names + 全部 22 INDEXER names
```

要求：

1. 分配 aligned `uint8 global_raw`，保持 backing allocation 和 aligned view 强引用。
2. 对 global raw 只做一次 DSA reshape。
3. 生成 global LATENT nope/rope view 和 global INDEXER view。
4. 禁止每层 reshape 后 `cat`，否则 INDEXER NOPE/PE 全局 offset 会错误。
5. 所有 layer 绑定稳定 base pointer，但各层 callback 仍由 topology descriptor 区分。
6. LMCache 注册重复 base pointer 时按 `(base, span, layout_signature)` 去重物理范围，
   不能丢失逻辑 layer registration。
7. null child 只有 global 0，不为 79 个 execution 各留一个 null。

### 7.2 parent/child allocator

`PrefillLayerBundlePool` 的 parent 状态：

```text
FREE
FULL_LATENT
FULL_INDEXER
PREFILL_RESERVED
```

child 状态至少包含：

```text
owner = FREE | LATENT | INDEXER
allocator_refcount
source_lease_count
allocation_generation
owner_request_id
```

分配优先填满已有 `PREFILL_RESERVED` parent，再 reserve 新 parent，以降低内部碎片。
allocator 不得通过 block ID 数值范围猜测 `FULL_PARENT/PREFILL_CHILD`，必须显式传播
`DSABlockAllocationMode`。

### 7.3 block table 与 slot mapping lowering

scheduler 输出携带每个 group 的 `block_ids_by_bank` 和 allocation mode。worker 为
每个 group 预分配两个固定地址 scratch table：

```text
block_table_scratch[group][bank]
slot_mapping_scratch[group][bank]
```

每个 callback 根据 descriptor 独立选择 bank：

```text
latent_bank  = topology[execution].latent.bank
indexer_bank = topology[execution].indexer.bank  # producer only
```

同一 producer execution 中 LATENT 和 INDEXER 可以使用不同 bank。block table 与
slot mapping 必须来自同一个 `(group, bank, allocation_mode, generation)`，不能一个
更新 bank、另一个仍指向旧 bank。

hot path 只批量更新固定 tensor 内容：

- 不新建 tensor。
- 不更换 storage。
- 不逐 block `.item()`。
- 不做逐层 KV D2D gather/copy。
- graph capture 后地址保持不变。

### 7.4 per-group pipeline

每组独立维护：

```text
load_cursor[group]
save_cursor[group]
bank_source_done[group][bank]
bank_load_done[group][bank]
```

对某个 execution：

1. 等待当前 LATENT row 的 `load_done`；如果是 producer，再等待当前 INDEXER row。
2. 使用各自 group-local bank lowering metadata。
3. 执行当前层 SFA。
4. 为存在的 rows 提交 D2H save。
5. 等待目标 bank 的旧 `source_done` 后，为各组分别预取下一 row。
6. 提交 `_v_up_proj` 和 `o_proj/HCOM`。
7. 完成 post-HCOM publication。

shared consumer 只产生 LATENT callback，不允许提交虚假 INDEXER load/save/wait。

## 8. D 节点 sparse-managed 设计

### 8.1 显式节点模式

参考特性只有 P-node bool，不足以安全改变 D 的启动容量检查。建议增加显式、默认
关闭的 D 节点模式：

```text
VLLM_ASCEND_DSA_SPARSE_DECODE_D_NODE=true
```

与 `VLLM_ASCEND_LAYERWISE_PREFILL_P_NODE=true` 互斥。两者都为 false 时完整保留
当前 full-resident 行为。

D 模式启动条件：

```text
DSA_UNBUNDLE=1
DSA_TWO_GROUPS=1
DSA_SHARED_POOL=1
DSA_SHRINK_LATENT=2
LMCache layerwise=true
LMCache sparse_attention=true
connector supports_dsa_compact_external_load=true
prefix caching=false
PP=PCP=DCP=1
```

缺任一条件立即启动失败，不能静默回到 full resident。

### 8.2 role-aware 启动容量检查

当前 `_max_memory_usage_bytes_from_groups()` 无条件按 full context 计算，所以在实际
compact admission 之前就以 103.65 GiB 拒绝启动。应增加 residency mode：

```text
FULL_RESIDENT
PREFILL_LAYERWISE
DECODE_SPARSE_EXTERNAL
```

容量公式分别为：

```text
FULL_RESIDENT:
  L * (q_latent + q_indexer + 1) * B

PREFILL_LAYERWISE:
  (L * C + 1) * B
  且 L*C >= 2*(q_latent + q_indexer)

DECODE_SPARSE_EXTERNAL:
  L * (q_scratch_latent + q_indexer + 1) * B
```

`estimate_max_model_len`、启动检查、capacity report、scheduler admission 必须调用同一
helper，禁止三套公式漂移。

### 8.3 long-request admission

D 收到大于 `LMCACHE_DSA_KV_POLICY_THRESHOLD` 的请求时：

1. 必须由 LMCache exact lookup 证明完整公共前缀存在。
2. group 0 必须有 79 rows，group 1 必须有 22 rows。
3. P 的最终 `PERSIST_DONE` frontier 必须覆盖该 prompt。
4. scheduler 只为 LATENT 分配 compact scratch，为 INDEXER 分配完整 context blocks。
5. cold compact bootstrap 将完整 INDEXER materialize 到 NPU，同时把完整 LATENT
   封装为 CPU prepared/shared source；decode 再按当前 layer 的 selected rows 把
   LATENT 装入 compact scratch，不能把完整 LATENT 搬回 NPU。
6. 任一组 miss、signature mismatch 或 partial page 时，请求失败或重新路由 P，不能
   在 D 上 dense prefill 1M。

短于 policy threshold 的请求可继续 full-resident，但启动容量和 runtime admission
必须证明短请求最坏用量与 long sparse 请求不会共同超过 bundle pool。

### 8.4 D staged graph

保持当前顺序：

```text
graph A / SFA pre
-> INDEXER 对完整 resident key 计算 top-k
-> LMCache selective LATENT retrieve 到固定 compact scratch
-> graph B / sparse attention + o_proj
```

需要保留当前：

- producer/shared top-k buffer binding。
- selected/count/target-slot row alignment。
- resident-state generation。
- DP padding过滤。
- MTP1 两行 scratch。
- compact external null holes。
- native launch 前 bounds/pointer/coverage 校验。

P 的逐层 transfer-window callbacks 不得进入 D staged graph。

## 9. 四仓修改清单

### 9.1 vLLM

#### `vllm/v1/kv_cache_interface.py`

- 手工迁移严格解析的 `VLLM_ASCEND_LAYERWISE_PREFILL_P_NODE` 语义。
- 增加 D sparse node mode 的统一查询。
- 两种模式互斥；feature-off 保持当前行为。
- 不从 `kv_role`、IP、端口或模型名猜节点身份。

#### `vllm/v1/core/dsa_shared_pool.py`

- 迁移 `DSABlockAllocationMode`、`PREFILL_RESERVED`、bank count 2。
- 迁移并改造 `PrefillLayerBundlePool`。
- `L` 使用 LATENT execution count，不使用 INDEXER count或 equal pair count。
- 增加 generation、source lease、事务式四 leg allocation。
- 保留当前 full parent allocator，D 和 feature-off 路径不变。

#### `vllm/v1/core/kv_cache_utils.py`

- 在当前 79:22 exact sibling grouping 上增加 P global slab 分支。
- P 的 physical slots 为 LATENT count 79，logical registrations 为 79+22。
- P 只构造一个 `KVCacheTensor`，不能构造 79 个 global aliases 后重复计费。
- 重写跨 rank reconciliation：按 `(L*C+1)*B` 缩放，删除 equal-pair 断言。
- 引入统一 residency capacity helper，支持 P/D/full 三种公式。
- D sparse 启动检查使用完整 INDEXER + compact LATENT，不再用 full LATENT。
- 所有 role/count/page/ratio 动态推导并打印。

#### `vllm/v1/core/block_pool.py`

- 迁移 `bank_block_ids` 初始化、pin/free 和 allocation mode。
- block 0 在两个 bank 都映射 global 0。
- child free 必须先验证 generation、owner 和 source lease。

#### `vllm/v1/core/kv_cache_coordinator.py`

- P 节点选择 child allocator；D 继续 full parent allocator。
- 对 LATENT/INDEXER × bank0/bank1 做原子 allocation/rollback。
- generation 由 coordinator 分配并随 request arena 生命周期递增。
- 修正 telemetry 中仍使用 `dsa_shared_num_layer_pairs` 的路径，改为明确
  physical tensor count 或 global slab bytes。
- 保留当前 compact external admission 和 decode-window release 逻辑。

#### `vllm/v1/core/kv_cache_manager.py`

- 提供 `get_block_ids_by_bank(group, bank)` 和 allocation mode。
- P child block table按 bank 输出。
- D compact external 仍只对 `DSALatentManager` 使用 scratch/null hole。

#### `vllm/v1/core/sched/output.py` 和 scheduler

- 输出 bank-major、group-aware block IDs、generation、residency mode。
- cached request delta 不能与普通 FULL_PARENT delta 混用。
- preemption 新 generation，从 execution 0 重算。
- D long request 只在 exact full remote hit 时设置 compact external admission。
- 一个 1M D request 占用后，第二个不满足 bundle admission时排队。

#### connector ABI

涉及：

```text
vllm/distributed/kv_transfer/kv_connector/v1/base.py
vllm/distributed/kv_transfer/kv_connector/v1/multi_connector.py
vllm/distributed/kv_transfer/kv_connector/v1/lmcache_connector.py
vllm/distributed/kv_transfer/kv_connector/utils.py
vllm/v1/outputs.py
```

要求：

- 迁移 layerwise transfer-window capability 和方法。
- 标准 LMCache wrapper 必须显式委托 capability，不能继承默认 false。
- `MultiConnector` 必须要求同一个 leaf 同时支持 layerwise 和 DSA index；不能由
  两个不同 child 分别提供能力。
- 保留当前 `kv_cache_config` 构造参数和 multi-group fail-closed。
- 增加 layerwise source/persist completion，不把 decode-save completion 偷换成
  P-request persistence completion。

### 9.2 vLLM-Ascend

#### `vllm_ascend/envs.py` 和 `platform.py`

- 集中定义 P layerwise 和 D sparse node 配置。
- P 模式要求 PP=1、DCP=1、PCP=1、prefix cache off。
- D 模式要求 staged-compatible compact external prerequisites。
- P 模式拒绝 FULL/FULL_DECODE_ONLY graph 和 cross-layer staged SFA。
- 首轮 P eager 合法；后续 P PIECEWISE 必须通过固定地址门禁。

#### `vllm_ascend/worker/model_runner_v1.py`

- P 模式增加 aligned global raw slab 专用分配和唯一 reshape。
- backing allocation 和 aligned slice 都保持强引用。
- 建立 `layer_name -> DSAKVRow` lookup。
- `NPUInputBatch` 为每组保留两个固定 bank table。
- `_get_block_table_and_slot_mapping` 增加 group 和 bank 参数。
- producer metadata 分别使用 LATENT bank 和 INDEXER bank，禁止复制。
- shared consumer 的 indexer table/slot 必须为 `None`。
- feature-off 和 D 路径保持当前 per-layer raw tensor allocation。
- `kv_cache_memory_bytes` 若作为容量入口，`determine_available_memory()` 必须遵守；
  否则只能使用有清晰语义并经过字节校验的 parent bundle override。

#### `vllm_ascend/attention/utils.py`

- 增加 capability-safe wrapper：submit load、pre-HCOM save、post-HCOM finish。
- capability 在初始化后不可变化；运行中变化直接报错。
- callback 必须携带 topology row、bank、generation，不能只传 layer name。

#### `vllm_ascend/attention/sfa_v1.py`

- 在当前 `has_indexer`/shared top-k 分支上局部嵌入 transfer window。
- shared consumer 只提交 LATENT operation。
- producer 分别提交 LATENT/INDEXER operation，允许两个 operation bank不同。
- 保持 SFA 完成后 submit，`_v_up_proj/o_proj/HCOM` 后 finish。
- 保留当前 selected sparse retrieve、resident cache、staged graph 和 MTP1 逻辑。
- `enable_dsa_cp_with_o_proj_tp` 同时开启时 fail closed。

#### `vllm_ascend/worker/worker.py`

- 当前函数只按 `gpu_memory_utilization` profile，并未显式处理
  `kv_cache_memory_bytes`。若 P 配置依赖后者，先补齐 override 语义。
- staged graph、latent offload、adapter cache reservation 只能扣一次。
- P global slab 由 KV config 计费，worker 不重复 reservation。
- 启动打印 requested、profiled、reserved、KV available、target slab 五项字节数。

### 9.3 LMCache

#### `lmcache/integration/vllm/lmcache_connector_v1.py`

- 保留 `kv_cache_config` 向 implementation 转发。
- 委托 layerwise 和 compact-external capability。
- `MultiConnector` 三参数构造路径必须有测试。

#### `lmcache/integration/vllm/vllm_v1_adapter.py`

- 从 `KVCacheConfig` 构建 immutable topology descriptor 和 signature。
- 删除 P transfer-window 中把 group-local row 与全局 `current_layer` 比较的逻辑。
- load/save cursor、submitted/completed/drained 全部 per-group。
- model execution barrier 只验证该 execution 实际拥有的 group，不要求 consumer
  等待 INDEXER callback。
- group 0 generator精确推进79次，group 1精确推进22次。
- P save key加入 generation、job、execution、row、bank。
- P 请求最终完成等待所有 required `persist_done`。
- D cold compact exact lookup 和 page completeness 使用 79/22 各自 cardinality。
- long D miss 返回明确不可在 D dense fallback 的状态。

建议状态：

```text
next_load_row = {0: 0, 1: 0}
next_save_row = {0: 0, 1: 0}
seen_groups_by_execution = {}
completed_rows = {0: bitmap(79), 1: bitmap(22)}
persisted_rows = {0: bitmap(79), 1: bitmap(22)}
```

#### `lmcache/v1/cache_engine.py`

- 延迟 store 的所有 key split、MemoryObj rows、future owner 使用 group count。
- Mooncake `requires_put_completion()` 为 true 时，future 成功前不得产生 committed
  end 或 `persist_done`。
- generic LMCache 和 Ascend override 使用同一 persistence 语义。
- pending save queue 同时按 job 和 byte 有界。
- 失败重试从 CPU MemoryObj 进行，不重新占用 NPU child。
- namespace 至少包含 model/config checksum、topology signature、group、shape、dtype、
  block size、TP topology。

### 9.4 LMCache-Ascend

#### `lmcache_ascend/integration/vllm/*`

- 保留当前 dynamic wrapper 的 `kv_cache_config` 构造链。
- 暴露并冻结 transfer-window capability。
- pre/post HCOM API 接受完整 row descriptor 和 generation。

#### `lmcache_ascend/v1/cache_engine.py`

- 把参考分支 deferred store 与当前 `_num_layers_for_kv_group()` 合并。
- 所有 P pre/post-HCOM、key split、sentinel、shared CPU、Mooncake batch 使用调用 group
  的 cardinality。
- persisted rows 分组追踪，最终 barrier 是 79 AND 22，不是两组各79。
- key/future/storer map 使用完整 save key。
- 行级错误处理按 §17 方案 A 修订：transfer-window 行路径零逐行 ACK，错误经
  error envelope 对称广播 + 本地归一化上抛；仅保留五个每步门控
  （window_bind/bind/device_finish/finish/commit）。

#### `lmcache_ascend/v1/npu_connector/npu_connectors.py`

- 保留当前 `_GroupLayout.num_layers/layer_indices/layout_signature`。
- 合并参考分支每组 bank count、generation、save_done/load_done event。
- `_layerwise_prefill_bank(row_ordinal, kv_group)` 使用 group-local row。
- active generator 循环使用 `layout.num_layers`，不读取可变全局
  `self.num_layers`。
- direct D2H 可以使用两个 source bank；非 direct 路径若只有一个 staging tensor，
  必须强制 source bank count 1 或增加真实双 staging，不能虚报双 bank。
- load stream 覆盖 bank 前等待旧 `source_done`。
- compute stream 消费前等待 `load_done`。
- pre-HCOM 只提交 D2H/H2D，post-HCOM 才发布完成和 backend future。
- native launch 前校验 row count、pointer table、target slots、coverage、generation、
  layout signature。

## 10. 配置方案

### 10.1 两台 P

两台 P 脚本都应显式设置：

```bash
export VLLM_ASCEND_LAYERWISE_PREFILL_P_NODE=true
export VLLM_ASCEND_DSA_SPARSE_DECODE_D_NODE=false
export VLLM_ASCEND_DSA_UNBUNDLE=1
export VLLM_ASCEND_DSA_TWO_GROUPS=1
export VLLM_ASCEND_DSA_SHARED_POOL=1
export VLLM_ASCEND_DSA_SHRINK_LATENT=0
```

CLI 目标：

```text
--max-model-len 1000000
--num-gpu-blocks-override 138
--max-num-batched-tokens 4096
--max-num-seqs 32
--enforce-eager
--no-enable-prefix-caching
```

`num_gpu_blocks_override=138` 在 P 模式中必须明确定义为 parent capacity `C`，并在
分配前验证：

```text
(79 * 138 + 1) * B <= available_memory
required_children(1,000,000) <= 79 * 138
```

如果不接受复用 `num_gpu_blocks_override` 的语义，则增加专用配置字段，但不能让
“138”在某些路径表示 parent、另一些路径表示 child。

### 10.2 两台 D

两台 D 脚本都应显式设置：

```bash
export VLLM_ASCEND_LAYERWISE_PREFILL_P_NODE=false
export VLLM_ASCEND_DSA_SPARSE_DECODE_D_NODE=true
export VLLM_ASCEND_DSA_UNBUNDLE=1
export VLLM_ASCEND_DSA_TWO_GROUPS=1
export VLLM_ASCEND_DSA_SHARED_POOL=1
export VLLM_ASCEND_DSA_SHRINK_LATENT=2
export VLLM_ASCEND_SFA_STAGED_GRAPH=1
export LMCACHE_ENABLE_DSA_COLD_COMPACT_LOAD=true
```

CLI 目标：

```text
--max-model-len 1000000
--max-num-batched-tokens 4096
--max-num-seqs 32
--compilation-config '{"cudagraph_mode":"PIECEWISE"}'
--no-enable-prefix-caching
```

D 不使用 P 的 `138` parent override。D 必须获得至少 885 可分配 bundles；实际
natural capacity 由每个 worker profile 后取跨 rank 最小值。

### 10.3 四份 YAML

首版统一：

```yaml
chunk_size: 256
local_cpu: true
max_local_cpu_size: 120
use_layerwise: true
enable_sparse_attention: true
dsa_two_groups: true
enable_shared_cpu_cache: true
shared_cpu_cache_strict: true
shared_cpu_cache_numa_policy: interleave
store_async: false
experimental_sampled_layerwise_lookup: true
extra_config:
  global_segment_size: 137438953472
  protocol: ascend
  mooncake_page_first_multi_buffer: true
```

page-first 已在当前四份 YAML 中实际开启，所以不是 dormant path。上线前必须完成
per-group page namespace/completeness，并验证：

```text
group 0 page rows = 79
group 1 page rows = 22
```

`save_only_first_rank` 的四机差异也必须收敛。若目标是 TP 内只由 rank0 发布，配置
必须在两个 P replica 和两个 D replica 语义一致，并通过 object count 证明没有重复
或缺失。

## 11. 原子实施顺序

### Stage 0：冻结环境

记录：

```text
四仓 HEAD
editable install 模块 __file__
模型 config/quant/weight index checksum
torch/torch_npu/CANN/driver/Transformers 版本
四份 YAML checksum
每个 worker 的实际 KV spec 和 available memory
```

退出门禁：真实 artifact 注册为 79/22，BF16 page 为 147456/32768；若不同，先更新
容量设计和 namespace。

### Stage 1：只引入 topology ABI

- vLLM 生成 descriptor 并传给 connector。
- LMCache 和 LMCache-Ascend 只读取 descriptor，不改变传输。
- 四仓打印相同 signature。

退出门禁：execution 6 和 78 的双 group row/bank golden 正确。

### Stage 2：vLLM P allocator

- 迁移 child pool、allocation mode、两 bank metadata、generation。
- 重写 79:22 global slab sizing 和跨 rank reconciliation。
- 暂不打开真实 transfer window。

退出门禁：C=120 拒绝 1M，C=121 接受，C=138 报告 2.995 GiB 和 1,141,632 token。

### Stage 3：vLLM-Ascend P data plane

- global raw allocation/reshape/bind。
- per-group bank lowering。
- eager callback 接线，先使用同步 mock connector 验证 KV。

退出门禁：与现有 full-resident P 在短 prompt 下 token、top-k、逐层 KV 一致。

### Stage 4：缓存两仓异步协议

- per-group cursor 和 immutable layout。
- source/persist completion、generation、bounded queue。
- pre/post-HCOM split。

退出门禁：79/22 generator 次数正确，乱序和 stale completion 不提前释放或完成。

### Stage 5：单 P 1M

- P eager，C=138。
- LocalCPU 后 Mooncake。
- 从 200K、500K、750K 逐级升到 1M。

退出门禁：P 成功后所有 79/22 rows 的 1M frontier 均 `PERSIST_DONE`，NPU KV slab
峰值符合约 3 GiB 设计。

### Stage 6：单 D 1M sparse-managed

- role-aware startup capacity。
- exact full hit cold compact bootstrap：INDEXER 入 NPU、LATENT 只封装 CPU source。
- 完整 INDEXER resident + LATENT selected retrieve。
- 先 eager，再 staged graph。

退出门禁：D 启动不再按 103.65 GiB 拒绝；实际 pool 至少 885 bundles；1M 逐 token
与 reference 一致；long miss 明确拒绝或回路由。

### Stage 7：四机 2P2D

- 两个 P DP replica 和两个 D DP replica 全部部署同一四仓协议版本。
- 检查 proxy 确实向两个 external DP rank 发流量。
- 验证 `save_only_first_rank`、shared CPU、Mooncake remote lookup。

退出门禁：完整请求经过 P persist barrier 后由 D sparse decode，四个 replica 无
signature/cardinality/generation mismatch。

### Stage 8：性能与 P PIECEWISE

- P 从 eager 切 PIECEWISE，保持固定 metadata 地址。
- 验证 D2H/H2D 与 o_proj/HCOM overlap。
- 不改变 D staged graph。

退出门禁：feature-off 无可测回退；feature-on TTFT/吞吐门槛由正式 benchmark 冻结。

## 12. 测试矩阵

### 12.1 vLLM 单测

目标文件：

```text
tests/v1/core/test_kv_cache_utils.py
tests/v1/core/test_dsa_prefill_layer_pool.py
tests/v1/core/test_connector_block_lease.py
tests/v1/worker/test_gpu_model_runner.py
tests/model_executor/test_glm52_shared_indexer.py
```

必须覆盖：

- 79/22，22 exact sibling，57 latent-only。
- P global tensor 恰好一个，logical registrations 恰好101个。
- global null 恰好一个。
- child ID `[1, L*C]` 稠密、可逆、无重叠。
- C=120/121/138 边界。
- 四 leg allocation 每一步故障都完整回滚。
- source lease 未结束时 parent 不回收。
- stale generation、double free、wrong owner fail closed。
- D sparse capacity 885 bundle 与 full capacity 4776 bundle 分离。

### 12.2 vLLM-Ascend 单测

目标文件：

```text
tests/ut/worker/test_model_runner_v1.py
tests/ut/worker/test_npu_input_batch_layerwise_prefill.py
tests/ut/worker/test_worker_v1.py
tests/ut/attention/test_sfa_v1.py
```

必须覆盖：

- execution 6：LATENT bank0、INDEXER bank1。
- execution 78：LATENT bank0、INDEXER bank1。
- consumer 3/4/5 不产生 group1 metadata/callback。
- block table 和 slot mapping 使用相同 group/bank/generation。
- global slab base、offset、page stride、2 MiB 对齐和 backing owner。
- PIECEWISE capture/replay storage 地址不变。
- submit -> v_up -> o_proj/HCOM -> finish 顺序。
- P callback 不进入 D staged graph。
- available memory 和 KV override 不重复计费。

### 12.3 LMCache 单测

目标文件：

```text
tests/v1/test_vllm_kv_cache_config_cardinality.py
tests/v1/test_worker_retrieve_state.py
tests/v1/test_vllm_layerwise_wait_for_save.py
tests/v1/test_cache_engine.py
tests/v1/test_shared_cpu_cache.py
```

必须覆盖：

- topology signature 79/22。
- LATENT cursor完整走0..78，INDEXER cursor完整走0..21。
- model execution 3/4/5 不等待 group1。
- execution 6 映射 indexer row3，不与 model ID 6 比较。
- 两组完成条件分别使用自身 cardinality。
- Mooncake sampled first/last 为0/78和0/21。
- page-first group1 缺 row21 时 miss，不生成 layer78 key。
- persistence future 延迟/失败时不发布 `persist_done`。
- request ID reuse、preemption、stale storer key 不碰撞。
- host queue job/byte backpressure。

### 12.4 LMCache-Ascend 单测

目标文件：

```text
tests/v1/test_glm52_group_cardinality.py
tests/v1/test_compute_d2h_overlap.py
tests/v1/test_hccl_layerwise_transfer_overlap.py
tests/v1/test_npu_connector.py
tests/v1/test_single_layer_save_dispatch.py
```

必须覆盖：

- `_GroupLayout` 79/22 和 layout signature 重绑失效。
- 每组独立 bank event/generation。
- pre-HCOM source submit 与 post-HCOM publication。
- bank 覆盖前等待旧 D2H event。
- load_done 前 compute 不消费。
- direct 两 source bank；non-direct 单 staging fail closed。
- pointer rows、MemoryObj rows、sentinel 分别79/22。
- native launch 前拒绝 OOB、partial pointer、wrong generation。

### 12.5 故障注入

至少覆盖：

```text
LATENT row缺失
INDEXER producer row缺失
Mooncake partial page
shared CPU handle半发布
D2H失败
H2D失败
persist future失败/超时
source_done与persist_done乱序
同一completion重复到达
旧generation迟到
请求取消/抢占
一个TP worker completion缺失
D long request remote miss
第二个1M请求资源不足
```

所有故障必须在错误 native access、bank overwrite、parent free 或 D dense fallback
之前 fail closed。

### 12.6 硬件 E2E

按以下长度逐级测试：

```text
8K, 32K, 179840, 200K, 500K, 750K, 1M
```

每档覆盖：

```text
P LocalCPU store
P Mooncake store
D cold exact hit
D eager sparse decode
D staged graph sparse decode
2P2D greedy token parity
取消/超时/重试
连续请求和request ID不复用/复用测试
```

正确性不能只看文本可读，至少比较：

- greedy token IDs。
- producer top-k 和 consumer reuse。
- 抽样 LATENT/INDEXER KV bytes。
- block table/slot mapping checksum。
- persisted frontier 和 topology signature。

## 13. 可观测性

### 13.1 启动日志

每个 worker 打印一次：

```text
node residency mode
topology signature
latent/indexer layer count
producer execution map
page bytes / bundle bytes / blocks-per-bundle
available KV bytes
P parent C / child K / slab bytes / max tokens
D indexer bundles / scratch bundles / sparse capacity
CPU cache bytes / Mooncake segment bytes
connector capabilities
graph mode and rejection reasons
```

### 13.2 运行 metrics

至少增加：

```text
prefill_parent_total/free/reserved
prefill_child_total/free/latent/indexer
prefill_arena_children{group,bank}
prefill_allocation_generation
layerwise_load_wait_seconds{group}
layerwise_source_done_seconds{group}
layerwise_persist_done_seconds{group}
layerwise_pending_save_jobs/bytes
layerwise_backpressure_total
layerwise_stale_completion_total
d_sparse_indexer_bundles
d_sparse_scratch_bundles
d_long_request_rejected_total{reason}
topology_signature_mismatch_total
```

诊断日志不得在热路径无条件执行 NPU tensor `.item()` 或 D2H summary。

## 14. Go/No-Go 验收标准

### 14.1 Go

全部满足才允许标记 1M 可用：

1. 四仓运行时 SHA、topology signature、YAML checksum 已冻结。
2. 79/22、producer map、BF16 geometry 与目标 artifact 一致。
3. P C=138 slab 实际约 2.995 GiB，1M admission 成功。
4. P 返回成功前 79/22 所有 required ranges 均 `PERSIST_DONE`。
5. D 启动使用 sparse residency 公式，实际至少885 bundles。
6. D 对 long miss 不执行 dense 1M prefill。
7. execution 6/78 的跨组 bank 映射通过硬件 trace。
8. eager/staged、single-node/2P2D greedy token parity 通过。
9. 取消、persist失败、stale generation 无 bank overwrite、UAF、double free。
10. CPU/Mooncake 峰值低于物理和配置上限，连续运行无 SIGBUS/OOM。
11. 每个 D replica 同时只 admission 一个 1M 级请求，超量请求正常排队。

### 14.2 No-Go

出现任一项立即停止上线：

- D 仍打印 103.65 GiB full-resident required 并依赖绕过异常启动。
- 任一代码路径把两组都当79层。
- execution bank 使用 model layer parity 代替 group row parity。
- shared consumer 产生 INDEXER callback或dummy cache。
- P 在 `source_done` 前覆盖 bank。
- P 在 `persist_done` 前通知 D。
- Mooncake/shared CPU 使用90 GiB上限承载1M。
- page-first group1 仍使用 layer78 completeness key。
- long D miss 静默 dense fallback。
- native launch 后才发现 pointer/coverage/generation 错误。

## 15. 回滚策略

feature 开关默认必须保持关闭。回滚顺序：

| 故障层 | 回滚动作 |
|---|---|
| P allocator/data plane | 关闭 P layerwise flag，恢复原 max length |
| transfer overlap | 保留双 bank correctness，临时关闭 overlap并同步完成 |
| Mooncake | 关闭 remote，只保留 LocalCPU短长度验证 |
| D staged graph | 回到 D eager sparse-managed，不回 full 1M resident |
| D sparse-managed | 将 max length 恢复到 full-resident可承载值，不允许保留1M声明 |
| 四仓协议不一致 | 整组回滚四仓部署 SHA，不做单仓混搭 |

禁止通过以下方式回滚：

- 为57个 consumer制造 dummy INDEXER。
- 删除断言但保留 positional `zip()`。
- 强制 group1 layer count为79。
- 忽略 persistence future。
- 让 D 在1M miss后执行 dense fallback。
- 关闭错误检查后继续 native kernel。

## 16. 最终实施建议

本功能应按两个可独立证明、最终原子部署的子系统实施：

```text
子系统 A：P layerwise producer
  79:22 topology ABI
  one global slab
  per-group two banks
  generation + source/persist completion

子系统 B：D sparse consumer
  role-aware startup capacity
  full INDEXER resident
  compact LATENT selected retrieve
  long-request exact-hit-only admission
```

四仓源码提交可以按职责拆分，但部署必须记录一个四仓 SHA manifest。任何只包含
部分 capability、旧 constructor ABI、旧 cardinality 或旧 completion key 的组合只
允许单元测试，不能进入四机验收。

最终交付描述应为：

```text
在当前四个 glm52-model-port HEAD 上，对 origin/layerwise_prefill_cache 做可追溯的
semantic port；以 runtime registration 生成 79:22 topology ABI，在 P 侧使用
global slab 和 per-group 双 bank，在 D 侧使用完整 INDEXER 与 compact LATENT 稀疏
驻留，并以 generation、source_done、persist_done 保证 1M PD 生命周期正确性。
```

## 17. P 节点行级错误处理与 TP 确认协议修订（0910）

### 17.1 背景与问题定位

移植初期（Stage 4，LMCache-Ascend `344f7d8`/`e37f2ea`）为 transfer-window 行路径的
每个阶段引入了 TP 全体一致性 ACK：每步 712 次逻辑确认，全部走 gloo CPU 组集合通信，
同步执行在模型线程的行回调内。

0910 前后 profile 对比证明该设计与 NPU 计算无关，是 2 倍 TTFT 的全部来源：

- 移植前后所有 NPU 算子计数与耗时完全一致（aclnnSparseFlashAttention 79×~77µs、
  quant/matmul/HCCL 计数不变），AICore 均值 146.6µs 不变。
- 移植后每个 `mla_forward` 携带 ~970 行 host 侧 prelude：每前向 716 次
  `gloo:all_gather`（移植前为 0，恰等于 ACK 数）、~620 次 H2D memcpy 与大量
  aten 索引操作；设备空闲 74.3%。
- 0910-1 将 712 次 ACK 批量化为 308 次门控 flush 后，步时 3.5→3.0s、
  mla_forward 均值 37.7→32.2ms，方向正确但仍 2 倍；剩余 312 次 gloo 仍全是逐行
  门控，且发布后 save flush 每步吸收 ~622ms 跨 rank 发布偏斜。

对照 `origin/layerwise_prefill_cache` 原版：其 deferred layerwise put 路径每层
零 CPU 集合通信，错误 = 本地 raise + 复用 shared-handle error envelope 广播 +
vLLM worker 异常传播。结论：行级 TP 全体确认不是数据面正确性必需，属于过重的
异常处理机制。

### 17.2 候选方案对比

| 方案 | 内容 | 每步集合通信 | 预期干净步 | 错误语义 | 改动量 | 状态 |
|---|---|---|---|---|---|---|
| **A（已采用）** | 删除全部逐行 ACK，仅保留 5 个每步门控 | ~5 | ~1.6-2.0s | 本地归一化上抛 + envelope + worker 传播 | 小（净 -62 行） | **0910-2 已实施** |
| **B（已采用）** | 专用协议/发布线程：envelope 广播、门控与 publish（mooncake put/句柄注册）全部移至每 rank 专职线程，有界流水线与计算重叠 | ~5（全部移出模型线程） | 逼近基线 ~1.5s | 同 A，门控为有界等待 | 大（线程安全队列、finish join、abort 重设计） | **0910-4 已实施**（`VLLM_ASCEND_LAYERWISE_PROTOCOL_THREAD`，默认 off=A 行为） |
| C（未采用，正交） | GC 治理：零代码可用 LMCache 既有 `py_enable_gc=false`（init 时 collect 后 disable）；更稳妥的 `freeze` 模式需新增开关（详见 §17.5） | 0 | 消除 GC 尖峰 | 不变 | 0（纯配置）或小（`_StepGC` 扩展） | 建议与 A/B 并行独立验证 |
| D（未采用，已被 A 取代） | 每行 3 次 flush 合并为 1 次 | ~206 | ~200-300ms 改善 | 保留旧 gate 契约 | 小 | 仅作为不采用 A 时的过渡 |

方案取舍依据：0910-2 日志中干净步剩余构成为 save flush 622ms、
load_ready+source_done 254ms、publish 848ms、prepare_save 267ms、prepare_load
90ms。方案 A 覆盖前三项中的 ACK 部分（~880ms + 偏斜吸收）；publish/prepare 的
~1.1s 只能靠方案 B 移出关键路径；GC 放大（每请求约 6 次 1-2.2s gen2 停顿被
集合通信放大为 4.5-12s 步）只能靠方案 C。

### 17.3 方案 A 详细设计（已采用，0910-2 实施）

#### 17.3.1 目标与边界

transfer-window 行路径每行零 CPU 集合通信；每步仅保留五个门控。数据面正确性
（页提交、PERSIST_DONE、D 节点可见性、设备排空一致性）完全保留，被删除的只是
"每个 rank 在每个行阶段对其它 rank 的身份/错误一致性确认"。sync 后端
（`layerwise_prefill_transfer_window=false` 的回退路径）不在本方案范围内，
行为不变。

#### 17.3.2 触达文件与修改点

`lmcache_ascend/v1/layerwise_prefill_sync.py`：

- `_validate()` 改为返回 `(group, ordinal, bank, name, error)` 五元组且永不
  上抛半初始化返回：行身份解析（`metadata.row` → key）提前到验证 try 块之外，
  即使验证失败也能推导出 row，供调用方继续该行的 envelope 广播序列。
- 新增类属性 `_VALIDATE_ACK_ENABLED`：sync 后端为 True（保留 flush 型 validate
  ACK），async 后端为 False（完全不 ACK）。原 `_VALIDATE_ACK_FLUSH` 删除。

`lmcache_ascend/v1/layerwise_prefill_async.py`：

- `LayerwisePrefillAsyncBackend` 类契约重写为方案 A 语义（类 docstring 即规范）。
- `wait_for_load`：挂 `@_gc_diagnostics(on_error_only=True)`；验证失败先写入
  `_pending_error`（根因优先），但仍然执行完整广播序列——`_prepare_load(row)`
  （含 envelope）、`prepare_save`（pending 非空时跳过本地分配）、lookahead
  `_prepare_load(row+1)`（无条件执行，保证对端广播序列可配对）、wait tickets；
  回调末尾 `failure = self._pending_error or error`，非空则
  `raise self._callback_failure(failure)`（SFA 前本地失败点）。
- `_prepare_load`：删除 prepare_load/load_prepared 两个 ACK 与 summary 构造；
  两个错误捕获点均汇入 `_pending_error`，由所属 `wait_for_load` 末尾统一上抛。
- `finish_save`：挂 `@_gc_diagnostics(on_error_only=True)`；删除发布前
  source_done 门控与逐源 save ACK；发布循环把 `error or failure` 携带进
  `resolve_layerwise_prefill_row(error=...)`（根错误经 error envelope 对称到达
  被动 rank）；仅 `error is None` 的源才提交 `_prefixes`、释放前驱、累计
  `published_handles`；回调末尾统一 `raise self._callback_failure(failure)`
  （HCOM 后本地失败点），失败时 `record.finished` 保持 False、所有权留给 abort。
- 新增 `_callback_failure(error)`：ValueError / LayerwisePrefillFenceError
  直通，其余异常归一化为 `ValueError(f"{type(error).__name__}: {error}")`，
  保持"普通失败=干净中止、未知设备状态=隔离"的模型线程二分契约。
- 删除 `_prepared_ack` 包装（无调用方）。
- 保留不动：`bind_step` 的 window_bind ACK、sync `bind_step` 的 bind ACK、
  `finish_step` 的 device_finish ACK 与 sync finish/commit ACK、`abort_step` 的
  abort_devices 握手、`_fail_ack` 的 `failed_step_drained` 公共失败排水握手。

`lmcache_ascend/v1/cache_engine.py`：不改动。`layerwise_prefill_ack(identity,
error, *, flush=True)` 及 pending 批机制保留（sync 路径与引擎级单测仍使用；
async 生产路径只剩 5 个 flush=True 调用，批机制自然空转）。

#### 17.3.3 每行调用序列（现行）

```text
wait_for_load(row N)          # 模型线程, SFA 前
  _validate(N)                # 无 ACK
  _prepare_load(N)            # envelope 广播; 错误→_pending_error
  prepare_save(N)             # 本地槽位分配; pending 时跳过
  _prepare_load(N+1)          # lookahead envelope, 无条件执行
  wait tickets                # compute-event 等待, 非 host fence
  [失败→ 末尾本地 raise]
submit_save(N)/submit_load(N) # pre-HCOM 仅入队; 错误→_pending_error
finish_save(N)                # post-HCOM
  complete tickets
  发布循环: put → resolve(error envelope) → 提交/保留
  [失败→ 末尾本地 raise]
finish_step                   # 步末, 全 rank
  drain → device_finish ACK → finish ACK → commit ACK(PERSIST_DONE/页提交)
```

#### 17.3.4 错误流转

| 故障位置 | 传播路径 | 浮现点 |
|---|---|---|
| 本地校验/计划/分配失败 | `_pending_error` | 本 rank 的 `wait_for_load`/`finish_save` 末尾，归一化 ValueError |
| 根 rank 行准备/发布失败 | `resolve_layerwise_prefill_row(error=...)` error envelope | 根本地 raise + 被动 rank 同行回调内收到 envelope 后 raise |
| 连接器 native/event 失败 | submit 捕获 → `_pending_error` → drain 归并 | `finish_save` 末尾（或 drain 判定为 unknown 时 FenceError） |
| 未知设备 fence | `_drain_devices` 二次探测 | LayerwisePrefillFenceError，隔离实例保留 owner |
| 非对称本地失败（仅一 rank） | vLLM worker 异常传播（引擎回收） | 引擎级；与原版分支一致 |

#### 17.3.5 测试契约（重写后钉死）

1. 本地 raise 类：单 rank 或对称双 rank 断言 `wait_for_load`/`finish_save`
   末尾抛出归一化错误（`test_row_preparation_errors_raise_locally_before_sfa`、
   `test_previous_step_same_generation_callback_never_consumes_current_row`、
   `test_errors_deferred_until_post_hcom_all_tp`）。
2. envelope 传播类：根 rank 注入失败，被动 rank 在同一回调收到并 raise
   （`test_root_row_preparation_error_reaches_passive_ranks_via_envelope`）。
3. abort/释放顺序类：abort_devices 握手配对、release-after-drain、lookahead
   恰好一次 drain、`_release` 仅在 `_abort_drained` 后释放
   （`test_abort_drains_lookahead_once_before_any_release`、
   `test_real_gloo_async_factory_adapter_shared_slab[abort-finish-drain]`）。
4. 计数类：每步 ACK 恰为五个门控
   （`test_actual_async_two_steps_packet_counts`、
   `test_two_tp_steps_keep_five_gate_acks_...`、
   `test_warm_load_uses_retained_lists_without_row_acknowledgements`）。

#### 17.3.6 验收与已知残留

- 回归：LMCache-Ascend layerwise 目标套件 895 passed / 4 real-NPU skipped；
  ruff / py_compile / `git diff --check` 通过；净变化约 -62 行。
- 观测：`window_stats['ack']['calls']` 每步 = 5；profile 每前向
  `gloo:all_gather` ~5-7 次（其余为 envelope 功能性广播）。
- 引入提交：`344f7d8`（stage4 逐阶段 ACK）→ `e37f2ea`（fast packet）→
  0910-1 批量化 → 0910-2 方案 A（以仓库状态为准）。

#### 17.3.7 方案 A 部署实测（0910-3，120k 单请求 33 步）

部署后 profile（enhanced2 vs 部署前 enhanced）与 prefiller 日志逐项核对，
方案 A **达到全部步级设计预期**：

| 指标 | 预期（§17.3.2/17.3.6） | 0910-3 实测 | 判定 |
|---|---|---|---|
| gloo / 前向 | ~5-7 | **9**（且除最后 1 层外全为 0，其余在 warmup） | 符合 |
| 每步 ACK 集合通信 | 5 | **5**（fast=3 + slow=2，save_parts ack=0.0） | 符合 |
| mla_forward 均值 | ~20ms | **21.9ms**（pass1）/ 20.8ms（pass2），-32% | 符合 |
| publish | 偏斜吸收消失 | 848 → **~225ms** | 符合 |
| 干净步 | ~1.6-2.0s | 早期 **1.79-1.87s**，中晚期 2.3-3.0s（增长项） | 早期达标 |
| NPU 算子/HCCL | 不变 | 计数完全不变；aten::select -64% | 符合 |

profile 佐证：4 层周期峰值削平（大层 46ms → 27-33ms）；设备空闲/前向
2.75s → ~1.05s；`aclrtSynchronizeEvent` 总量 6.5 倍（55.9→364ms，单次最大
19.6ms）为 gloo 消除后设备等待显式化的预期代价，非回归。

**但 TTFT 160 → 140s（基线 66s，容许 ≤99s）未达标**——33 步合计 114.5s，
差距不在方案 A 本身，经日志核算分解为三块（B/C 的启动依据）：

1. **GC gen2 尖峰 ~+32s**：8 个尖峰步（6.1/10.7/3.8/3.8/11.5/4.2/8.4/3.6s，
   步 10/17/22/23/27/30/31/32），单 rank 0.9-2.9s 停顿经 complete_save/bind
   门控放大（方案 C 领地）。
2. **步内线性增长 ~+12-15s**：bind 门控 60→473ms（payload 16KB→621KB 走
   object fallback）、prepare_load 91→474ms（load ticket 前缀列表随步增长）
   ——增量 bind/ticket 修复项。
3. **固定 host ~1.1s/步**：publish 225 + prepare_save 302 + submit/complete
   ~350 + remote_submit 173ms 等（方案 B 领地，0910-4 已实施）。

关键洞察：早期干净步（1.79s）已达到甚至优于移植前每步墙钟（~2.0s）；若
消除 GC 尖峰与增长项，无需方案 B 即可逼近 1.5x 容差边界（该结论直接触发了
B/C 的实施顺序调整）。


### 17.4 方案 B 详细设计（专用协议/发布线程，0910-4 已实施）

#### 17.4.1 目标与动机

方案 A 之后模型线程仍串行承担 publish（0910-2 日志 ~850ms/步；0910-3 实测
降至 ~225ms，见 §17.3.7）与 prepare（~360ms/步）。方案 B 把所有 lmcache
CPU 组集合通信与发布 I/O 移出模型线程，与逐层计算重叠，目标干净步逼近
~1.5s 基线。

#### 17.4.2 架构

每 rank 一个专职 `LayerwisePrefillProtocolThread`（建议新文件
`lmcache_ascend/v1/layerwise_prefill_protocol.py`），是本 rank 唯一的 lmcache
CPU 组集合通信发射者，消除 0910-1 发现的"多发射点导致 gloo 调用序错配死锁"
问题（单线程发射天然保序，无需再依赖"回调完成广播序列后才 raise"纪律）。

线程职责：

1. envelope 广播：`_broadcast_shared_envelope` / `_receive_shared_envelope`
   （替代模型线程内的 `resolve_layerwise_prefill_row` 同步调用）。
2. 发布流水线：`batched_put_sync_required`（LocalCPU put）、共享句柄构造与
   注册、`_release` 前驱、`_prefixes` 提交。
3. 五个每步门控与 abort_devices 握手（在队列排空后执行）。

模型线程职责（保留）：`_validate` 本地校验、`_plan`、`prepare_save` 槽位分配
（必须先于 D2H submit）、D2H/H2D enqueue、gate 等待。

#### 17.4.3 数据平面与同步

- 描述符队列：`queue.Queue`（或 `SimpleQueue` + 计数信号量），元素为冻结的行
  描述符（`_AsyncRow` 标识 + `_SaveSource` 不可变快照）。深度与字节上限直接
  复用现有窗口限额（jobs=8 / bytes=64MiB / futures=8）：`finish_save` 在入队
  前检查，超限则阻塞——即把现有 managed window 的"准入限制"语义从 admit
  迁移到 publish。
- gate 语义：门控变为线程返回的 `Future`/`Event` 的有界等待（生产中门控等待
  上界=对端最慢发布者，且不再占用模型线程的集合通信栈）。
- happens-before：`_prefixes` 由协议线程写、下一 step 的模型线程读，通过
  commit 门控的 Event 建立先行发生关系；步内只读不可变快照。
- `finish_step`：join 语义——等待队列排空 + device_finish/finish/commit 门控
  由协议线程执行并回置结果；`wait_for_save`/PERSIST_DONE 接口不变。
- PERSIST_DONE / D 节点可见性：仍由 commit 门控界定，只是执行者变为协议线程；
  D 节点读取不早于 commit 的约束不变。

#### 17.4.4 生命周期与错误处理

- 启动：backend 构造时按 feature flag 启动线程；worker 退出时入队哨兵并 join。
- 错误：沿用方案 A 语义——线程内失败写入共享 `_pending_error`（加锁或改
  Concurrent 结构），模型线程在下一个回调入口或 gate 等待处发现并本地 raise；
  根错误仍走 error envelope（由线程广播，天然对称）。
- abort：模型线程置 poison 标志并取消未处理描述符；协议线程对在飞发布完成
  drain 后进入 abort_devices 握手；`_unsafe_transfer` 隔离语义不变。
- 线程内不捕获的异常 = 该 rank worker 异常（引擎回收），与方案 A 一致。

#### 17.4.5 开关、测试与回滚

- 开关：`vllm_ascend/envs.py` 新增 `VLLM_ASCEND_LAYERWISE_PROTOCOL_THREAD`
  （默认 off = 方案 A 行为），便于 A/B 对比与回滚。
- 测试：现有 895 用例在开关 on/off 双跑；新增三类——发布滞后压力（store 门控
  下队列有界回压）、abort 撞在飞发布、`_prefixes` 跨线程快照一致性
  （线程 sanitizer 或事件交错注入）。
- 风险：模型线程与协议线程对 connector/storage 的并发访问需要逐点审计
  （pin/pin monitor 为进程级锁，天然串行；mooncake 句柄注册需确认线程安全性）。
- 启动判据：方案 A 部署后干净步仍 >2s 且 profile 证实剩余瓶颈为 publish/prepare。

#### 17.4.6 实施记录（0910-4）

新文件 `lmcache_ascend/v1/layerwise_prefill_protocol.py`：
`LayerwisePrefillProtocolThread` 持有 FIFO `SimpleQueue` + 容量条件变量，
以 weakref 引用 backend（被丢弃的 backend 可回收，不阻塞线程生命周期）。
描述符四类：`publish`（携带 record 与已捕获 failure）、`resolve`（bootstrap
行解析）、`finish_step`（device_finish 门控 + 同步 finish_step 尾部：校验、
finish/commit 门控、root 远端提交与 drain、步骤 Future）、`abort`。失败协议：
publish 失败"返回"（根因已随 error envelope 对称到达），其它描述符失败沿
方案 A 同形上抛；两者都记录首个 failure、取消未开始描述符，且 abort 描述符
在取消态仍被派发（对端线程在同一序列位置截断，abort_devices 仍配对）。

`layerwise_prefill_async.py` 集成要点（相对 §17.4.2 的两处收敛）：

1. **window_bind/bind 门控留在模型线程**：sync `bind_step` 内联了
   `initialize_layerwise_prefill_layout`/`prepare_layerwise_prefill_slots` 等
   connector（设备域）调用，整体搬线程违反模型线程职责划分；而上一步的
   finish join 保证 bind 时队列必空，bind 入口以 `queued == 0` 显式断言
   单发射者不变量。因此"五门控中三上线程、二留模型线程（空队列态）"。
2. **lookahead 解析延迟的冲刷点在 `wait_for_load` 末尾**（而非
   `submit_load`）：保持与方案 A 完全一致的回调边界——错误仍在当行回调
   末上抛、回调内事件序列不变，重叠窗口为当前行自身的 host 工作。

其余按设计落地：`finish_save` 仅做设备 fence + 容量准入 + 入队（失败经
envelope 传递、本地 raise 移至下一入口，并立即卸下 GC 步回调）；`_prepare_save`
仅保留不可分行超限错误（跨行预算改为入队准入 `await_publication_capacity`，
jobs/bytes 上限语义不变，`pending_*` 观测口径随之从 admit 移到 publish）；
`_protocol_publish` 失败时保留 sources 归属（与内联路径 raise-before-cleanup
一致，abort 释放 fresh）；`window_stats['protocol']` 暴露队列观测。

验收：LMCache-Ascend 单仓 `tests/v1`（排除 NPU-only 目录）开关 off/on 双跑，
失败集合与改动前基线逐条相同（658 条环境失败不变），layerwise 相关
250(off)/258(on) 用例全绿；新增
`tests/v1/test_layerwise_prefill_protocol.py` 7 例（模型线程卸载证明、队列序、
容量回压、error envelope 跨 rank + 队列截断、门控失败 drain 握手、close join、
开关 off 无线程）；两进程真 gloo 工厂适配用例 on 态通过。ruff/py_compile 干净。


### 17.5 方案 C 详细设计（GC 治理，未实施，与 A/B 正交）

#### 17.5.1 目标与依据

0910-2 日志：每请求约 6 次 gen2 停顿（单 rank 1-2.2s，`window_stats['gc']`
gen2 total/max 可见），经门控集合通信放大为 4.5-12s 的步，累计约 45s/请求。
LMCache 仓已有引擎级开关 `py_enable_gc`（默认 True；置 false 时引擎初始化
collect 一次后 `gc.disable()`），可直接用于纯配置实验；更稳妥的 freeze/步末
有界回收模式需要按 §17.5.2 新增。

#### 17.5.2 设计

两个层级，可先纯配置实验、再按需固化：

C0（零代码，立即可试）：LMCache 既有开关 `py_enable_gc`（`lmcache/v1/config.py`
extra_config，默认 True；`lmcache/v1/cache_engine.py` 引擎初始化处
`gc.collect()` 后按开关 `gc.disable()`）。P 节点 YAML/env 设
`py_enable_gc=false` 即完全关闭分代回收。风险：无周期回收，循环引用垃圾
（异常 traceback、互引用元数据；tensor 由 refcount 管理不受影响）无界堆积，
只适合短周期验证实验。

C1（小改动，固化方案）：`vllm_ascend/envs.py` 新增

```text
VLLM_ASCEND_LAYERWISE_GC_MODE = default | freeze | stepwise   (默认 default)
```

实现锚点：扩展现有 `_StepGC`（`layerwise_prefill_async.py`，已挂
`gc.callbacks` 诊断与步界快照）：

- `freeze`：backend 构造（worker 初始化完成、长生命周期对象已建立）后执行
  `gc.collect()` + `gc.freeze()`，并将阈值调整为大 gen0（如
  `gc.set_threshold(700_000, 25, 25)`）——冷对象移出分代，使运行期只做廉价的
  gen0 回收。
- `stepwise`：保留 C0 的 `gc.disable()`，并在每步 commit 门控后（该点本已全
  rank 同步、且不在 kernel 发射路径）由 `_StepGC` 执行一次有界的手动
  `gc.collect(0)`，消除循环引用垃圾无界堆积的风险。
- 诊断：`window_stats['gc']` 增加 mode 字段；`[PREFILL_ASYNC_GC]` 告警保留，
  用作 C 前后对比的直接证据。

#### 17.5.3 验证与风险

- 验证：同一 120k 请求 A/B 对照——总步数、尖峰步数量、`gc` 计数器、TTFT；
  长稳观测 worker RSS（禁用或 gen0-only 后引用环泄漏的最大风险面是 Python 元
  数据环而非 tensor——tensor 由 refcount 管理，不受 GC 开关影响）。
- 风险与回退：C0 只作实验；RSS 持续增长或长稳回退则改 `freeze` 或回 `default`；
  均为配置/单开关回滚，无协议回滚面。
- 决策：独立于方案 A/B 验证，若消除全部尖峰步，可将 `freeze` 固化为 P 节点
  默认并在详设 §10 配置方案中登记。

### 17.6 方案 D 详细设计（门控合并，未实施，已被 A 取代）

#### 17.6.1 设计

在 0910-1 批量化基础上进一步合并：每行仅保留发布后末源 save flush（携带
validate/prepare_load/load_prepared/prepare_save/source_done 全部批状态），
删除 load_ready 与 source_done 两个门控；集合通信 308→~206 次/步，预期收益
~200-300ms。错误浮现点后移到"下一回调的 flush"；并发 abort 与发布广播的
错配窗口依赖步级 abort 约定或 gloo 超时兜底。

#### 17.6.2 为何被 A 取代

- 收益上限仅 ~0.3s，且保留逐行身份一致性确认的全部复杂契约（批比较、
  广播序列纪律、错误搭乘规则、abort 配对特例）；
- A 以更小代码量（净 -62 行）删除整个机制类别，错误语义回到原版分支量级；
- D 仅在"必须保留全 rank 同回调点浮现契约"的前提下才值得实现，该前提已被
  0910 决策否决。保留本节仅作决策记录。

### 17.7 观测与验收（合并）

- 方案 A 验收与部署实测数据见 §17.3.6 / §17.3.7；启动 B/C 的判据见
  §17.4.5 / §17.5.3。
- 通用观测面不变：`[PREFILL_SYNC_STEP]` 行、`window_stats`（ack/gc/async_host）、
  CANN profile 的 `gloo:all_gather` 计数与设备空闲占比。

### 17.8 回滚

- 方案 A：单仓（LMCache-Ascend）回退到 0910-1 批量化版本即可，无需其它三仓
  配合；错误语义回退为"同一回调点全体 rank 经门控 mismatch 浮现"。
- 方案 B：`VLLM_ASCEND_LAYERWISE_PROTOCOL_THREAD=0` 回退到 A 行为，无部署面
  变化。
- 方案 C：`py_enable_gc` / `VLLM_ASCEND_LAYERWISE_GC_MODE` 回默认值即可，纯
  配置回滚，无协议回滚面。
- 方案 D：不适用（未实施）。
