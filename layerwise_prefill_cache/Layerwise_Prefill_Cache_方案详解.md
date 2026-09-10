# Layerwise Prefill Cache（逐层 Prefill 缓存）方案详解

> 适用读者：没有 AI 背景、没有接触过 vLLM / LMCache 代码仓的程序员。
>
> 分析对象：四仓 `origin/layerwise_prefill_cache` 分支相对 FalconKV 主干基线的全部变更。
>
> | 仓库 | FalconKV 主干基线 | 分支 |
> |---|---|---|
> | vllm | `fbef3c46` | `origin/layerwise_prefill_cache`（+14 commits，29 文件，+3489/-96） |
> | vllm-ascend | `b8c6980c` | `origin/layerwise_prefill_cache`（+47 commits，38 文件，+7826/-1959） |
> | LMCache | `ec8c8a5c` | `origin/layerwise_prefill_cache`（+14 commits，13 文件，+4653/-263） |
> | LMCache-Ascend | `82331727` | `origin/layerwise_prefill_cache`（+23 commits，13 文件，+4264/-198） |
>
> 分支内设计文档：`vllm:docs/design/prefill_layer_block_pool.md`、`vllm:docs/requirements/dsa_kv_cache_indexer_bundle_pool_requirements.md`、`LMCache:docs/requirements/decode_offload_window_requirements.md`、`vllm_ascend:.../sparse_offload/DESIGN.md`。

---

## 一、先补背景知识（不需要 AI 基础）

### 1. 大模型推理的两个阶段

大语言模型（LLM）处理请求分两个阶段：

- **Prefill（预填充）**：把你输入的整段长文本（比如 100 万个字）一次性"读完"，理解全文。计算量大，但可以并行处理所有输入 token——这就是 P 节点（Prefill 节点）干的事。
- **Decode（解码）**：读完输入后，一个字一个字往外"吐"生成内容。每步只算 1 个 token——这是 D 节点（Decode 节点）干的事。

**PD 分离**就是把这两种负载部署到不同的机器集群上，各自优化。本方案运行在四台 A2 机器（每台 8 张 NPU 卡、每卡 64GB 显存）上，P 节点和 D 节点分开部署。

### 2. KV Cache：为什么显存会爆

Transformer 模型读文本时有一种"注意力"机制：每读一个新字，都要回看前面所有字。如果每个字都重新计算一遍对全部历史的表示，太浪费——所以模型会把**每一层**读过的每个字的中间结果缓存下来，这就是 **KV Cache**。

关键点：模型是**分层**的（比如 GLM-5.1 有 78 层注意力层），**每一层都会为每个 token 留下一份 KV 缓存**。所以显存占用是：

```text
KV Cache 总量 = 层数 L × 上下文长度 × 每层每 token 的字节数
```

在 64GB 的 NPU 卡上，一旦上下文到几十万 token，所有层的 KV Cache 总和就会**远超显存**——这就是"显存墙"。基线方案（full-resident，全量常驻）在 66K 上下文时就到顶了。

### 3. 这个模型还有两类 Cache（DSA 稀疏注意力）

GLM-5.1/5.2 用的是 DSA（DeepSeek Sparse Attention）架构，注意力分两步：

1. **Lightning Indexer**：用一个很小的"索引键"给全部历史 token 打分，选出最重要的 Top-K 个；
2. **Sparse Flash Attention（SFA）**：只读取这 Top-K token 的大块 **latent KV** 做真正的注意力。

所以同时存在两类生命周期不同的缓存：**indexer cache**（小，但要覆盖全历史）和 **latent KV cache**（大）。物理上按 "bundle" 统一打包管理：`1 bundle = 2 个 latent block = 9 个 indexer block`。

### 4. 四个仓库分别是什么

| 仓库 | 角色（类比） |
|---|---|
| **vllm** | 推理引擎主体：调度器、KV 内存分配器、对外协议接口（通用框架层） |
| **vllm-ascend** | vllm 的华为 NPU 适配层：NPU 上的算子执行、显存布局、与 NPU 图模式（类似 CUDA Graph）的兼容 |
| **LMCache** | KV Cache 的"存储中间件"：把 KV 存到 CPU 内存/远端存储（如 Mooncake），在节点间搬运，让 P 节点算好的 KV 能交给 D 节点复用 |
| **LMCache-Ascend** | LMCache 的 NPU 适配层：实现 NPU 显存与主机内存之间的实际搬运内核（H2D/D2H） |

---

## 二、方案要解决的核心问题

P 节点做超长上下文（26 万～100 万 token）的 prefill 时，如果按老办法把**所有 78 层的完整 KV Cache 常驻显存**，显存必然爆掉。

但观察一个事实：**prefill 是一层一层顺序执行的**——算第 `l` 层时，只需要第 `l` 层自己的输入（历史 KV + 当前层新算的 KV），**其他 77 层的 KV 此刻完全用不到**。

于是核心思想诞生了（类比显卡编程里的**双缓冲 double buffering / 流水线**）：

> **NPU 上只保留 2 份"单层大小"的缓冲区（称为两个 bank），其余全部层的历史 KV 放在 LMCache（CPU 内存/远端存储）里。算第 l 层时：当前 bank 用于本层计算，算完立刻把本层新 KV 异步存出去（D2H），同时把第 l+1 层要的历史 KV 从 LMCache 异步预取进另一个 bank（H2D）。**

显存账本从 `78 层 × 全上下文` 变成 `2 个 bank`。效果（分支里的实测脚本 `benchmarks/layerwise_prefill_cache/run_prefill_p.sh` 注释）：**26 万 token 的上下文，每张卡只需约 1 GiB KV cache**——基线只能装 66K，新方案 264K 轻松装下，这就是"百万上下文"的入口。

---

## 三、方案具体怎么做（四个关键子问题）

### 1. 显存布局：一块全局大 slab + parent/child 分配器（vllm 仓）

- P 节点用环境变量 `VLLM_ASCEND_LAYERWISE_PREFILL_P_NODE=true` 严格开启（其他值直接启动报错）。
- 开启后，原来"每层一个独立 tensor"的布局，变成**一整块 2MiB 对齐的全局 slab**，按公式 `child_bundle_id = physical_slot × C + parent_bundle_id` 稠密编号，容量为 `K = 层数 L × parent 数 C`。**物理槽位（physical_slot）不绑定逻辑层**——同一个物理槽这一毫秒当第 3 层用，下一毫秒可以当第 50 层用。
- 新增 `PrefillLayerBundlePool`（`vllm/v1/core/dsa_shared_pool.py:292`）：旧的"parent bundle"分配器之上做一个子池。reserve 一个 parent 就在全局 slab 里物化出 L 个可独立分配的 child bundle；多个请求可共用同一 parent 的不同 child（优先填满已 reserve 的 parent，减少碎片）。
- **双 bank 计费**：每个请求的逻辑 KV 需求按 2 倍收费（`allocate_banks` 一次发 `2 × 逻辑量` 个 child，按 bank 切成两份）。容量公式：`所需 = 2 × (ceil(latent块数/2) + ceil(indexer块数/9))`，且每个 bank 必须装下**完整可见前缀**（不能只装当前 chunk）。
- **类型化身份**：每个 block 显式标注 `FULL_PARENT`（老路径）或 `PREFILL_CHILD`（P 节点新路径），这个标签随调度器输出一路传到 worker，禁止靠数字范围猜。
- 事务性：latent 和 indexer 两组、两个 bank 的分配要么全成功要么全部回滚（`vllm/v1/core/kv_cache_coordinator.py:568`）。

### 2. 执行时序：与"集合通信"抢时间（vllm-ascend 仓，性能核心）

每层 attention 结束后、下一层开始前，模型有一段**固定的通信时间**——8 卡 TP（张量并行）时每层的 o_proj 输出要做一次 **all-reduce**（八张卡互相同步数据，英文缩写 HCOM/HCCL），这段时间 NPU 计算单元基本在等。方案就把 KV 的存/取**塞进这段通信窗口里并行执行**：

```text
第 l 层单层流水线（稳态）：
┌────────────────────────────────────────────────────┐
│ SFA 稀疏注意力(第l层, 用 bank[l%2])                   │
│   ↓ 算完，在"o_proj 本地矩阵乘 之后、all-reduce 之前"提交：│
│      ├─ save(l): 本层新KV 从 NPU → CPU (D2H, 独立store流) │
│      └─ load(l+1): 下一层历史KV 从 CPU → NPU (H2D, 独立load流)│
│   ↓ 随后提交 all-reduce（通信）                        │
│      ← 三者并行！传输被通信时间完全掩盖 →                │
│   ↓ all-reduce 提交完后：finish_save（CPU侧落盘收尾）    │
└────────────────────────────────────────────────────┘
```

代码上的锚点：`vllm_ascend/attention/sfa_v1.py:2893`（SFA 结束点统一提交 save+load），`sfa_v1.py:2917`（o_proj 后 finish）。vllm 仓的 connector 基类为此新增了三个协议方法：

- `save_kv_layer_in_layerwise_prefill_transfer_window(layer)`：pre-HCOM 窗口内提交设备侧 D2H（**只入队 kernel，立刻返回**，不做任何 host 侧耗时操作）；
- `submit_layerwise_prefill_load(layer)`：同一窗口提交下一层 H2D；
- `finish_layerwise_prefill_save(layer)`：all-reduce 提交后再做 host 侧发布（把 D2H 完成的 CPU 缓冲真正写入存储后端）。

配套约束：必须关闭 matmul-allreduce 融合（`VLLM_ASCEND_ENABLE_MATMUL_ALLREDUCE=0`），否则没有独立的通信窗口可重叠。

### 3. 数据搬运：直通内核 + 事件驱动的双 bank 轮转（LMCache-Ascend 仓）

- **无中转拷贝**：C++ 内核 `dense_mla_dsa_batched_direct_kv_transfer_fast`（`csrc/mem_kernels.cpp:974`）直接在 pinned 主机内存与 NPU 分页 KV 池之间搬数据，**没有 staging buffer、没有多余一次设备内拷贝**；每次换层只需换 `slot_mapping` 指针（这就是"动态逐层 slot mapping"的意义）。
- **三条流 + 事件字典**：计算流 / load 流 / store 流相互独立；用 `save_done[(组, bank)]` 和 `load_done[(组, 层)]` 两本事件账本做精确依赖：
  - 层 l 消费数据前，计算流 `wait` 该层 `load_done`（`npu_connectors.py:1741` 的 `wait_for_layerwise_prefill_load`）；
  - **load 覆盖某个 bank 前必须等该 bank 上一次 save 完成**——因为层 l 和层 l-2 用同一个 bank（`bank = layer % 2`），存 l-2 和取 l 抢同一块物理内存；
  - 带 **generation 代际号**：请求被取消/抢占后旧事件全部作废，防止迟到的回调错误释放资源（ABA 问题）。
- **拷贝核让路**：dense 逐层保存的 D2H 内核默认最多用 8 个 AIV（向量核，commit `d33cc72`），避免搬运内核抢占同窗口并行计算的算力，得不偿失。
- 专门的硬件测试 `test_hccl_layerwise_transfer_overlap.py`（727 行，双卡 torchrun）验证了前提：三路并发时总耗时接近 `max(通信, 存, 取)` 而不是三者之和，且数据逐位正确。

### 4. 生命周期与正确性：两阶段完成协议（LMCache 仓）

保存一个层的 KV 分两步确认，语义严格分开：

1. **source_done**：D2H 拷贝完成，数据已安全到 CPU 的 `MemoryObj` 里 → **NPU 上的 bank 立即可以复用**（不用等写盘）；
2. **persist_done**：存储后端（本地/Mooncake）真正落盘完成 → 只有**全部层都 persist_done，P 节点才向外部宣告请求成功**，D 节点此后才被允许加载这份 KV 继续解码。持久化失败则整个 P 请求失败，绝不"静默丢数据"。

LMCache 引擎用 Python **generator（生成器）的 yield/send 协议**实现这个两阶段挂起：`store_layer` 每层 yield 两次（pre-HCOM 提交点 + post-HCOM 发布点，`lmcache/v1/cache_engine.py` 主循环），配合 host 侧所有指针表、层状态在 priming 阶段一次性预构建，热路径零准备开销。失败路径宁可保留（泄漏）pinned 内存并打 critical 日志，也不冒险造成设备侧 use-after-free。

另外两个正确性细节：

- **Graph 兼容**：NPU 的图模式（ACL Graph，类似 CUDA Graph，把整段计算录下来重放以减少 Python 开销）重放时不能改 tensor 地址。方案要求 P 节点用标准 PIECEWISE 图，以 `vllm::mla_forward` 为逐层边界，每层把逻辑 block 表"下降（lowering）"到**固定地址的 scratch 表**，只改内容不改地址；会绕过逐层回调的 FULL graph 直接启动报错。
- **抢占/取消**：从头重算第 0 层，不从半成品恢复。

---

## 四、附属特性：异步 Decode 保存（Async Decode Save）

分支还带了第二个能力，解决 **D 节点 decode 期间的显存回收**：

- decode 每生成若干 token（一个"窗口 window"，大小是 block 的整数倍）就把这段新 KV **旁路备份**到 LMCache——注意只是备份，attention 仍读 NPU 原数据，行为完全不变；
- 用一个 `committed_end` 状态机管理进度：`issued_end`（已发出）→ 物理完成（可乱序）→ `ordered_committed_end`（按序连续完成的前缀）→ `published_committed_end`（发布给调度器、允许释放本地 KV block 的水位）；
- vllm 仓配套了 **block lease（块租约）+ 按 job 身份聚合的完成上报协议**：一个保存任务由多个 TP 卡各自执行，executor 聚齐所有卡的完成事件后，调度器才精确释放那一窗口对应的块；
- 每请求最多 2 个、每 worker 最多 32 个在途任务，超限就暂停发新任务（背压），绝不丢窗口。

---

## 五、四仓分工一览

| 仓库 | 基线 → 分支 | 职责 |
|---|---|---|
| **vllm** | `fbef3c46` → `origin/layerwise_prefill_cache`（+14 commits） | parent/child bundle 分配器、双 bank 计费、类型化 block 身份、容量公式与跨卡对齐、connector 传输窗口协议、block lease/完成聚合、prefill 全链路 TTFT 打点工具 |
| **vllm-ascend** | `b8c6980c` → `origin/layerwise_prefill_cache`（+47 commits） | P 节点开关与三层启动校验、全局 slab 分配与 reshape、逐层 block 表/slot mapping 下降到 bank、SFA 层的 save/load 提交点与 HCOM 重叠、graph 准入、TP8/TP4×DP2 部署与基准脚本 |
| **LMCache** | `ec8c8a5c` → `origin/layerwise_prefill_cache`（+14 commits） | 逐层 store/load 的 generator 双挂起协议、source_done/persist_done 两阶段、storer 预建、`AsyncDecodeSaveState` 状态机与窗口调度 |
| **LMCache-Ascend** | `82331727` → `origin/layerwise_prefill_cache`（+23 commits） | direct H2D/D2H 内核、三流事件驱动、双 bank 事件账本、动态逐层 slot mapping、8-AIV 让路、pre/post-HCOM 拆相、HCCL 重叠硬件验证 |

---

## 六、部署形态、性能目标与已知边界

**部署形态**（分支自带脚本）：单机 8 卡 NPU、TP8（或 TP4×DP2）、PP=1、`kv_role=kv_producer` 的纯 P 节点，接 LMCacheAscendConnectorV1Dynamic（持久化到 CPU/Mooncake），chunked prefill + PIECEWISE 图，长请求单发。P 节点只负责 prefill 并把 KV 存好；D 节点完全不改，用原有路径从 LMCache 取 KV 继续解码。

**性能验收**：相对原 layerwise 路径，TTFT（首 token 延迟）回退 ≤5%、吞吐回退 ≤3%；profile 必须证明 load/save 与 all-reduce 真实重叠（combined < strict-serial）；关闭开关时行为零变化。

**已知边界**（首版有意不做）：

- 不支持 PP>1；
- P 节点不支持 prefix caching；
- latent 与 indexer 两组共用同一 bank 序号，**仅对两组层数相等的模型严格成立**（GLM-5.2 的 79:22 非等长拓扑需要额外改造——这正是《GLM-5.2 四仓 Layerwise Prefill Cache 百万上下文移植详细设计方案.md》要处理的问题）；
- 默认 `max_num_seqs=1` 单长请求。

---

## 七、一句话总结

`layerwise_prefill_cache` 是把 PD 分离中 P 节点的 KV 显存策略从"全部层全量常驻"改为"**双 bank 逐层轮转 + KV 进出 LMCache 的流水线**"——用 2 份单层缓冲区替代 78 份全量缓存，并把每层的存/取传输藏进 TP all-reduce 的通信等待时间里，从而在 64GB NPU 卡上支撑 26 万乃至百万 token 的超长上下文 prefill，同时用严格的两阶段完成协议（source_done/persist_done）和代际校验保证数据不丢、不错、不悬空。
