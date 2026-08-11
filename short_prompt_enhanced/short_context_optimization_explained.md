# 短上下文优化详解（面向无 AI 背景的程序员）

> 本文是对 `short_context_optimization_design.md` 设计方案及当前代码修改的**详细解读**。
> 目标读者：有编程经验但**完全没有 AI / 大模型背景**、且**从未接触过 vllm / LMCache 代码**的工程师。
> 阅读本文后，你应当能理解：这套优化要解决什么问题、为什么这样做、代码具体改了哪里、每处改动的含义。

---

## 目录

- [第一部分：零基础前置知识](#第一部分零基础前置知识)
- [第二部分：FalconKV 特性——本优化的"地基"](#第二部分falconkv-特性本优化的地基)
- [第三部分：问题根因——短上下文为什么慢](#第三部分问题根因短上下文为什么慢)
- [第四部分：核心洞察与总体方案](#第四部分核心洞察与总体方案)
- [第五部分：四个方案逐详解（含代码走读）](#第五部分四个方案逐详解含代码走读)
- [第六部分：D 节点 staged graph 的十四轮修复历程](#第六部分d-节点-staged-graph-的十四轮修复历程)
- [第七部分：部署配置解读](#第七部分部署配置解读)
- [第八部分：验证方案](#第八部分验证方案)
- [附录：术语表与代码位置索引](#附录术语表与代码位置索引)

---

## 第一部分：零基础前置知识

### 1.1 大语言模型（LLM）推理 = 逐词生成文本

你给模型一段输入文字（叫 **prompt**，提示词），模型一个词一个词地"吐"出回答。整个过程分两个阶段：

```mermaid
flowchart LR
    subgraph Prefill["阶段一：Prefill（预填充）"]
        A["输入 prompt\n（例如 1000 个词）"] --> B["一次性并行处理\n全部 1000 个词"]
        B --> C["产出第 1 个输出词"]
    end
    subgraph Decode["阶段二：Decode（解码）"]
        C --> D["读第 2 个词"]
        D --> E["读第 3 个词"]
        E --> F["读第 4 个词"]
        F --> G["... 直到结束"]
    end
    Prefill --> Decode
```

- **Prefill**：把 prompt 里所有词**一次性**喂给模型，算出第一个输出词。计算量大但是并行的。
- **Decode**：之后每次只喂**上一个刚生成的词**，算出下一个词。每步计算量小，但必须**串行**（不能跳着来）。

### 1.2 KV Cache：避免重复计算的关键缓存

模型内部是一种叫 **Transformer** 的网络，核心操作叫 **注意力（Attention）**——每个词要"看"它前面所有词来理解上下文。

问题：decode 第 N 步时，如果从头重新算前面 N-1 个词的中间结果，太浪费了。

解决：把每个词在每一层的中间计算结果缓存下来，叫 **KV Cache**（Key-Value Cache）。decode 时新词只需要和缓存里所有旧词做一次注意力计算。

```mermaid
flowchart TB
    subgraph ["注意力计算（简化版）"]
        direction TB
        Q["Query（查询）\n= 当前新词的向量"] --> Dot["点积匹配"]
        K["Key（键）\n= 所有历史词的向量\n（存在 KV Cache 里）"] --> Dot
        Dot --> Score["注意力分数\n= 当前词对每个历史词的关注度"]
        Score --> Weighted["用分数对 Value 加权求和"]
        V["Value（值）\n= 所有历史词的向量\n（也存在 KV Cache 里）"] --> Weighted
        Weighted --> Out["输出向量"]
    end
```

> **一句话理解 KV Cache**：它是模型推理时产生的"记忆库"，存了每个历史词的中间向量。每生成一个新词，新词和记忆库里所有旧词做一次注意力计算即可。

### 1.3 KV Cache 很大——需要"分页"管理

一个大模型（如本文涉及的 GLM-5.1）有几十层，每层的 KV Cache 对每个词都要存几百维甚至上千维的向量。一个 8192 词的请求，KV Cache 可能占好几个 GB。

vllm 用**分页（Paged）** 方式管理这块显存，类似操作系统的虚拟内存分页：

```mermaid
flowchart LR
    subgraph BlockTable["Block Table（块表）— 类似页表"]
        BT0["slot 0 → 物理 block 7"]
        BT1["slot 1 → 物理 block 3"]
        BT2["slot 2 → 物理 block 12"]
        BT3["..."]
    end
    subgraph PhysBlocks["物理 KV Cache 块池（显存）"]
        P0["block 0: 16 个词的 KV"]
        P3["block 3: 16 个词的 KV"]
        P7["block 7: 16 个词的 KV"]
        P12["block 12: 16 个词的 KV"]
    end
    BT0 -.-> P7
    BT1 -.-> P3
    BT2 -.-> P12
```

每个 block 存固定数量（如 16 个）词的 KV。block table 记录逻辑顺序→物理位置的映射，使物理块可以不连续。

### 1.4 MLA（Multi-head Latent Attention）——GLM-5.1 用的注意力变体

GLM-5.1 使用 DeepSeek 提出的 **MLA** 注意力机制。它的核心优化是：不直接缓存完整的 K 和 V，而是缓存一个**压缩后的低维向量**（叫 **latent**，576 维），需要时再"解压"。这样 KV Cache 小很多。

但 MLA 还需要一个**位置编码向量**（叫 `k_pe`，64 维）来记录每个词的位置信息，这个不能压缩。

所以 MLA 的 KV Cache 实际存两部分：
- **latent**（576 维）：压缩的 K/V
- **k_pe**（64 维）：位置编码

### 1.5 PD 分离（Prefill-Decode Disaggregation）

把 prefill 和 decode 放在**不同的机器**上跑：

```mermaid
flowchart TB
    Client["客户端请求"] --> P1["P 节点 1\n（Prefill 专用）"]
    Client --> P2["P 节点 2\n（Prefill 专用）"]
    P1 -->|"KV Cache 通过网络\n传输给 D 节点"| D1["D 节点 1\n（Decode 专用）"]
    P2 -->|"KV Cache 通过网络\n传输给 D 节点"| D2["D 节点 2\n（Decode 专用）"]
    D1 --> Client
    D2 --> Client
```

**为什么分离？** Prefill 是计算密集型（大批并行算），decode 是访存密集型（每步算很少但频繁读 KV Cache）。混在一起会互相干扰。分开后各自的硬件利用率更高。

本文涉及的部署是 **4 机 PD 分离**：2 台做 Prefill（P 节点），2 台做 Decode（D 节点）。

KV Cache 跨机传输用 **Mooncake**（一个基于 RDMA 的高速 KV 传输组件）。

### 1.6 四个仓库各自干什么

| 仓库 | 角色 | 类比 |
|------|------|------|
| **vllm** | LLM 推理引擎的**核心框架**。负责调度、模型执行、KV Cache 管理等 | 操作系统内核 |
| **vllm-ascend** | vllm 的**华为昇腾 NPU 适配层**。实现 NPU 特有的注意力 kernel、算子等 | 特定硬件的驱动层 |
| **LMCache** | KV Cache 的**分布式缓存系统**。跨节点缓存/传输 KV Cache，减少重复计算 | 分布式 Redis / CDN |
| **LMCache-Ascend** | LMCache 的**昇腾 NPU 适配层**。实现 NPU 特有的 KV 传输 kernel | 特定硬件的网络传输层 |

### 1.7 几个关键性能指标

| 指标 | 全称 | 含义 |
|------|------|------|
| **TTFT** | Time To First Token | 从发请求到收到**第一个词**的延迟。主要受 prefill + KV 传输影响。 |
| **TPOT** | Time Per Output Token | 之后每个输出词的平均间隔。主要受 decode 每步耗时影响。 |

**本优化的目标**：让短上下文请求的 TTFT 和 TPOT 不被稀疏机制拖慢，对齐甚至优于不走任何优化的基线。

---

## 第二部分：FalconKV 特性——本优化的"地基"

本优化是在 **FalconKV** 特性之上做的增量改进。先理解 FalconKV 做了什么，才能理解短上下文为什么出了问题。

### 2.1 核心问题：长上下文的注意力太慢

当上下文很长（如 6 万、13 万词），decode 每一步的新词要和**所有历史词**做注意力计算——历史词越多，计算量越大。

### 2.2 DSA 稀疏注意力（Deep Sparse Attention）——FalconKV 的核心

**核心思想**：不是每个历史词都同样重要。用一个叫 **lightning indexer**（闪电索引器）的小型打分模型，给所有历史词打分，只挑**最相关的 top-k 个**（GLM-5.1 中 `index_topk = 2048`）来做注意力计算。

```mermaid
flowchart TB
    subgraph Dense["密集注意力（Dense Attention）\n— 朴素方法"]
        New1["新词 Query"] --> Att1["和【全部 N 个】历史词做注意力"]
    end
    subgraph Sparse["稀疏注意力（Sparse Attention）\n— FalconKV 方法"]
        New2["新词 Query"] --> Indexer["lightning indexer 打分\n对所有历史词评分"]
        Indexer --> TopK["选出 top-k=2048 个\n最相关的历史词"]
        TopK --> Att2["只和这【2048 个】词做注意力"]
    end
```

当上下文很长（比如 6 万词）时，从 6 万减到 2048，加速非常明显。

**关键**：indexer 本身也要读取一个轻量的 **indexer key cache**（128 维/词），来给历史词打分。

### 2.3 两个 KV Group——拆分存储

MLA 的 latent（576 维）和 indexer key（128 维）被拆成**两组独立的 KV Cache**：

```
kv_cache[0] = latent（576 维）   — 注意力计算用
kv_cache[1] = k_pe（64 维）      — 位置编码用
kv_cache[2] = indexer key（128 维）— lightning indexer 打分用
```

通过环境变量 `VLLM_ASCEND_DSA_UNBUNDLE=1`、`VLLM_ASCEND_DSA_TWO_GROUPS=1`、`VLLM_ASCEND_DSA_SHARED_POOL=1` 开启。

### 2.4 Latent Offload / Shrink——节省显存

Prefill 完成后，**释放 latent 对应的显存块**（`VLLM_ASCEND_DSA_SHRINK_LATENT=2`）。decode 时，根据 indexer 选出的 top-k，从 LMCache **逐层按需拉取**需要的 latent 到一块小的 **scratch（暂存）区域**。

这就像：你把大部分书放仓库（LMCache），桌上只放当前要参考的那几本（scratch），用完换下一批。

### 2.5 LMCache 稀疏传输

P 节点 prefill 完成后，不把全部 KV 传给 D 节点，而是 decode 时**逐层按需、只传 indexer 选中的 token** 的 KV。用 `chunk_size=256`、`use_layerwise=true`、`enable_sparse_attention=true`、`LMCACHE_ASCEND_SPARSE_TRANSFER_TOPK=2048` 配置。

### 2.6 投机解码（Speculative Decoding / MTP）

GLM-5.1 支持 **MTP（Multi-Token Prediction）**：每步不仅猜 1 个词，还**投机地多猜几个**（`num_speculative_tokens=1` 表示多猜 1 个），如果能被验证接受就等于一步出了 2 个词。

### 2.7 Staged SFA Graph——D 节点的加速图

D 节点用 **CUDA Graph（在昇腾上叫 ACL Graph）** 把 decode 每步的计算"录制成一张可回放的图"，避免每步重新启动算子的开销。但稀疏注意力的"从 LMCache 逐层加载"是一个**动态操作**，不能被录进图里。

解决方案是 **PIECEWISE（分段）+ staged SFA graph**：把模型每一层拆成"可录图的固定计算"和"需要动态等待 KV 加载的断点"。图回放时到断点暂停，等 KV 到位后继续。

这是整个系统中最复杂、也最容易出 bug 的部分（后文会详述"十四轮修复"）。

### 2.8 整体请求生命周期

```mermaid
sequenceDiagram
    participant Client as 客户端
    participant P as P 节点 (Prefill)
    participant MC as Mooncake (RDMA 网络)
    participant D as D 节点 (Decode)

    Client->>P: 发送请求 (prompt)
    
    Note over P: 1. Prefill: 处理全部 prompt 词
    Note over P: 2. 生成第一个输出词
    Note over P: 3. 将 KV Cache 存入 LMCache
    Note over P: 4. indexer key 也存入 LMCache
    
    P->>MC: KV Cache 通过 RDMA 传输
    P-->>Client: 第一个词 (TTFT)
    
    MC->>D: KV Cache 到达 D 节点
    
    Note over D: 5. 首个 decode 步: 等待 KV 全部到位
    Note over D: 6. 后续 decode 步:
    Note over D:    a. lightning indexer 打分 → 选 top-k
    Note over D:    b. 逐层从 LMCache 拉取选中的 latent
    Note over D:    c. 稀疏注意力计算
    Note over D:    d. 生成下一个词
    
    D-->>Client: 后续每个词 (TPOT)
```

---

## 第三部分：问题根因——短上下文为什么慢

### 3.1 稀疏机制被"无条件"应用

FalconKV 的代码中，**只要模型配置了 `index_topk`，就一定走稀疏路径**——不管上下文是 100 词还是 10 万词：

```python
# vllm-ascend/vllm_ascend/worker/model_runner_v1.py:463
self.use_sparse = hasattr(vllm_config.model_config, "hf_text_config") and hasattr(
    vllm_config.model_config.hf_text_config, "index_topk"
)
```

同样，LMCache 中判定"是否进入稀疏 decode"也只看"prefill 是否完成"：

```python
# LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:8878 (修改前)
is_sparse_decode = self.enable_sparse_attention and (
    request.num_computed_tokens >= request_tracker.prompt_len  # prefill 完成就开
)
```

**没有任何长度判断。** 100 词的请求也走全套稀疏机制。

### 3.2 短上下文时，稀疏机制全是纯开销

每个 decode 步，稀疏路径固定执行这些操作：

```mermaid
flowchart TB
    A["1. lightning indexer 对【全部历史词】打分\n(weights_proj / wq_b / RoPE / npu_lightning_indexer)"] --> B["2. 选 top-k，构建稀疏索引\nprepare_sparse_indices"]
    B --> C["3. 逐层从 LMCache 拉取选中的 latent\n(staging buffer / chunk_ptrs 机制)"]
    C --> D["4. 稀疏注意力 kernel\nnpu_sparse_flash_attention"]
    D --> E["5. scratch gather（把选中的 latent 收集到暂存区）"]
```

### 3.3 核心洞察：短上下文时稀疏 = 密集

> **当 `seq_len <= index_topk`（2048）时，top-k 选择结果 = 全部 token。**

也就是说，如果你总共只有 100 个历史词，indexer 从 100 个里选"最重要的 2048 个"——结果就是**全选**（100 < 2048）。此时：

| 稀疏操作 | 在短上下文时的效果 |
|----------|-------------------|
| lightning indexer 打分计算 | **纯开销**（选出来还是全部，白打了分） |
| prepare_sparse_indices、target slot mapping、稀疏索引打包 | **纯开销** |
| LMCache 逐层稀疏加载、staging buffer | **纯开销**（等价于直接读常驻的 KV） |
| latent offload/shrink 导致的每步 gather | **纯开销** |

而基线的**密集注意力 kernel**（`npu_fused_infer_attention_score`）直接读常驻的 paged KV Cache 就能完成**完全相同**的数学计算。

**打个比方**：你有一本 50 页的书，需要"精选最重要的 2048 页来读"。结果当然是全部 50 页都读。那你花时间搞"精选"流程就是浪费时间——直接从头读到尾就行了。

---

## 第四部分：核心洞察与总体方案

### 4.1 一句话总结

> 对 `seq_len <= 阈值` 的请求，绕开稀疏机制，直接走已有的密集路径。因为这种情况下稀疏和密集在数学上完全等价。

### 4.2 控制开关：环境变量

```
VLLM_ASCEND_DSA_DENSE_THRESHOLD
```

| 取值 | 行为 |
|------|------|
| 未设置 / `0` | **关闭**密集快速路径（回退纯稀疏，默认行为） |
| `N > 0` | `seq_len <= N` 的请求/行走密集路径。无上限（即使 N > index_topk） |

诊断开关：

```
VLLM_ASCEND_DSA_DENSE_PATH_LOG=1   # 打印每个请求走的是密集还是稀疏路径
```

### 4.3 四个方案总览

这套优化不是一个单点修改，而是**四个层面协同**：

```mermaid
flowchart TB
    Req["一个请求到达"] --> Q1{"方案 A: prompt_len <= 阈值?"}
    
    Q1 -->|"是（短请求）"| A["方案 A 生效\nLMCache adapter 不开稀疏加载\n走密集加载路径"]
    Q1 -->|"否（长请求）"| SparseLoad["保持稀疏加载"]
    
    A --> Q2{"方案 B: decode 时\n所有行 seq_len <= 阈值?"}
    SparseLoad --> Q3
    
    Q2 -->|"是（纯短 batch）"| B1["方案 B 生效\n跳过 indexer\n直接跑密集注意力 kernel"]
    Q2 -->|"部分是（混合 batch）"| B2["方案 B 生效\n短行用 identity 索引\n长行保持 indexer 选择"]
    
    Q3["方案 B 同样判定\n每行的 seq_len"]
    Q3 -->|"长行"| SparseAttn["保持稀疏注意力"]
    
    A --> C["方案 C 生效\nlatent 不释放，常驻\n省去每步 LMCache gather"]
    
    A --> D["方案 D 生效\nP→D 的 KV 传输\n从稀疏退化为密集单次传输"]
```

| 方案 | 所在仓库 | 作用层面 | 主要收益 | 通俗解释 |
|------|----------|----------|----------|----------|
| **A** | LMCache | KV 加载路径 | TTFT | 短请求不走稀疏加载，走简单密集加载 |
| **B** | vllm-ascend | 注意力计算 | TPOT | 短请求跳过 indexer 打分，直接跑密集注意力 |
| **C** | LMCache | 显存释放策略 | TPOT | 短请求的 latent 不释放到仓库，省去每步来回搬运 |
| **D** | LMCache-Ascend | KV 跨机传输 | TTFT | 短请求的 KV 传输从逐层稀疏变为单次密集 |

| 部署场景 | 生效方案 |
|----------|----------|
| 单机部署（无 PD 分离） | A + B + C |
| PD 分离（四机） | A + B + C + D |
| 长短混合 batch | A/B 的 per-request / per-row 判定 |
| 短→长动态突破 | B 行级每步重算 + indexer key 常驻 |

---

## 第五部分：四个方案逐详解（含代码走读）

### 方案 A：LMCache adapter 层 `is_sparse_decode` 长度门控

#### 要解决什么

在 LMCache（KV 缓存层），控制一个请求的 KV 是走"稀疏加载"还是"密集加载"。短请求应该走密集加载。

#### 代码修改位置

**文件**：`LMCache/lmcache/integration/vllm/vllm_v1_adapter.py`

#### 修改 1：初始化阈值（`__init__`）

在 connector 初始化时，读取环境变量并保存阈值：

```python
# ~L1605 处，原来只读 index_topk，现在新增：
raw_dense_threshold = os.environ.get("VLLM_ASCEND_DSA_DENSE_THRESHOLD")
if raw_dense_threshold is None:
    self._dsa_dense_threshold = 0          # 默认 0 = 关闭
else:
    try:
        parsed_threshold = int(raw_dense_threshold)
    except (TypeError, ValueError):
        parsed_threshold = 0
    self._dsa_dense_threshold = (
        parsed_threshold if parsed_threshold > 0 else 0  # 负数/0 都归零
    )
```

同时初始化了路径日志的状态追踪字典 `self._dsa_dense_path_states`（用于诊断日志去重）。

#### 修改 2：`is_sparse_decode` 加门控（`build_connector_metadata` 内）

```python
# 修改前（L8878）:
is_sparse_decode = self.enable_sparse_attention and (
    request.num_computed_tokens >= request_tracker.prompt_len
)

# 修改后（L8965）:
is_sparse_decode = (
    self.enable_sparse_attention
    and request.num_computed_tokens >= request_tracker.prompt_len
    and request_tracker.prompt_len > getattr(self, "_dsa_dense_threshold", 0)
    #               ^^^^^^^^^^ 新增：prompt 长度必须超过阈值才走稀疏
)
```

**三个条件全部满足才走稀疏 decode**：
1. `enable_sparse_attention`：模型支持稀疏（模型级开关）
2. `num_computed_tokens >= prompt_len`：prefill 已完成（已有条件）
3. **`prompt_len > dense_threshold`**：**新增！prompt 必须足够长**

短请求 → 条件 3 不满足 → `is_sparse_decode = False` → 走密集加载路径。

#### 修改 3：`dsa_release_frontier` 门控扩展（方案 C）

```python
# 修改前（L8909）:
dsa_release_frontier = (
    committed_end if committed_end > self._dsa_scratch_capacity else 0
)

# 修改后（L9008）:
dsa_release_frontier = (
    committed_end if committed_end > max(
        self._dsa_scratch_capacity,
        getattr(self, "_dsa_dense_threshold", 0)   # 新增：取 max
    ) else 0
)
```

**含义**：latent 释放的门槛从 `scratch_capacity`（如 4096）扩展为 `max(scratch_capacity, dense_threshold)`。短请求的 `committed_end` 不超过这个值 → `release_frontier = 0` → **latent 块不释放、保持常驻**。

这是方案 C 的核心，下文详述。

#### 修改 4：cold compact 门控

```python
# L8090 处，判定是否走 cold compact 加载路径：
# 新增条件：
and num_external_hit_tokens - 1 >= self._dsa_scratch_capacity
```

cold compact 是一种特殊的冷启动加载优化，会把前缀 KV 物化到 indexer blocks 里。但短提示词的前缀太小，放进去后 staged graph 的"frontier 必须为 0 或 ≥ scratch_capacity"的契约不满足 → 崩溃。这个门控让短提示词不进 cold compact。

#### 修改 5：稳态 meta 可见性（`from_request_tracker`）

这是十四轮修复中"第十轮"的关键修复：

```python
# ReqMeta.from_request_tracker 内（L1092 处）:
if skip_save and load_spec is None:
    if is_sparse_decode or len(tracker.token_ids) < tracker.prompt_len:
        return None   # prefill / sparse 流程：不变
    # 短请求 dense decode 稳态：返回一个"占位"meta，
    # 让请求留在 connector metadata 里，
    # 这样 staged SFA 路由能把它分类为 DENSE_PREFIX_HIT → 走图回放
    return ReqMeta(
        req_id=tracker.req_id,
        token_ids=[],
        is_sparse_decode=False,
        save_spec=SaveSpec(skip_leading_tokens, False,
                          can_save_latent=False, can_save_indexer=False),
        load_spec=None,
        ...
    )
```

**为什么需要占位 meta？** 如果短请求在稳态（无 load 无 save）时从 metadata 消失，D 节点路由器看不到它 → `MISSING_CONNECTOR_METADATA` → 回退 eager（慢路径）→ 触发 fx 编译器在运行期捕获 ACL 图 → 和异步加载线程的同步操作冲突 → 设备崩溃。留一个"空壳" meta 就能避免这一切。

#### 修改 6：诊断日志

```python
def _log_dsa_dense_path(self, req_id, is_sparse_decode, prompt_len, num_computed_tokens):
    path = "sparse" if is_sparse_decode else "dense"
    prev = self._dsa_dense_path_states.get(req_id)
    if prev == path:
        return  # 没变化就不打日志
    self._dsa_dense_path_states[req_id] = path
    logger.info(
        "[DSA_DENSE_PATH] req=%s path=%s%s prompt_len=%d computed=%d threshold=%d",
        req_id, path,
        f" (switched from {prev})" if prev is not None else " (first)",
        prompt_len, num_computed_tokens,
        getattr(self, "_dsa_dense_threshold", 0),
    )
```

每次路径切换时打印一次，日志前缀 `[DSA_DENSE_PATH]`。

#### 行为对照

| 请求类型 | `is_sparse_decode` | 加载路径 | indexer | 稀疏元数据 |
|----------|-------------------|----------|---------|------------|
| 短请求（prompt ≤ 阈值） | `False` | 密集逐层加载（已有的 `vllm_v1_adapter.py:5726`） | 不物化 | 无 |
| 长请求（prompt > 阈值） | `True` | 稀疏加载（不变） | 正常工作 | 有 |

---

### 方案 B：vllm-ascend SFA 逐行 dense fast-path

#### 要解决什么

在注意力计算层（vllm-ascend），短请求的 decode 步**跳过 lightning indexer 打分**，直接调用密集注意力 kernel。这是 TPOT 收益的主要来源。

#### 代码修改位置

**文件**：`vllm-ascend/vllm_ascend/attention/sfa_v1.py`（这是"稀疏注意力实现 v1"的核心文件，493 行改动）

#### 整体结构

```mermaid
flowchart TB
    subgraph Builder["AscendSFAMetadataBuilder.build (每步调用一次)"]
        B1["读取 dsa_dense_threshold"] --> B2{"纯 decode 步？\n所有行 seq_len ≤ 阈值？\n无 padding？"}
        B2 -->|"是"| B3["设 dsa_dense_decode = True\n计算 dsa_dense_query_lens\n和 dsa_dense_seq_lens"]
        B2 -->|"部分"| B4["计算 dsa_dense_rows\n（逐行短/长掩码）"]
        B2 -->|"否"| B5["不设标志"]
    end
    
    subgraph Forward["AscendSFAImpl.forward (每层调用一次)"]
        F1{"dsa_dense_decode？"} -->|"是"| F2["跳过 indexer_select_post_process\n跳过稀疏加载/remap"]
        F2 --> F3["调用 _execute_dense_decode_attention\n（密集 MLA kernel）"]
        F1 -->|"否"| F4{"有 dsa_dense_rows？"}
        F4 -->|"有"| F5["indexer 正常选择\n但对短行用 _dsa_apply_identity_rows\n覆盖为 identity 索引"]
        F4 -->|"无"| F6["保持原稀疏路径不变"]
    end
    
    Builder --> Forward
```

#### 修改 1：新增辅助函数

**(a) `_dsa_apply_identity_rows`** — 混合 batch 中把短行的稀疏选择覆盖为"全选"索引：

```python
def _dsa_apply_identity_rows(topk_indices, short_rows, index_topk):
    """短行的稀疏选择 = 全部 token（identity），长行保持 indexer 选择。
    
    short_rows 是一个布尔掩码（True = 短行）。对短行，用 0,1,2,...,seq_len-1
    作为索引（等于全选）；稀疏 FA kernel 会按每行自己的 actual_seq_lengths_key
    截断，超出 seq_len 的位置自动忽略。
    """
    topk_2d = _dsa_topk_to_2d_indices(topk_indices)
    base = torch.arange(index_topk, ...).reshape(1, -1).expand(num_rows, index_topk)
    # 短行用 identity 索引（0,1,2,...），长行保持原值
    topk_2d = torch.where(short_rows.reshape(-1, 1), base, topk_2d)
    return topk_2d
```

**通俗理解**：混合 batch 里，一个 batch 同时有短请求和长请求。kernel 是统一处理的，不能"这个行用密集、那个行用稀疏"。所以变通方法：短行也走稀疏 kernel，但把它的索引设成 `0,1,2,...,N-1`（即全部 token），这样稀疏 kernel 对短行的效果就和密集完全一样。

**(b) `_dsa_dense_per_row_seq_lens`** — 把"每请求的 KV 长度"展开为"每行的 KV 长度"：

```python
def _dsa_dense_per_row_seq_lens(seq_lens, query_lens, decode_threshold):
    """MTP 投机解码时，每个请求有 decode_threshold 行 query（如 MTP=1 → 2 行），
    每行共享同一个 KV 长度。把请求级长度复制成行级长度。"""
    if decode_threshold > 1 and sum(query_lens) == len(query_lens) * decode_threshold:
        return [seq_len for seq_len in seq_lens for _ in range(decode_threshold)]
    return list(seq_lens)
```

#### 修改 2：Metadata 新增字段

```python
class AscendSFAMetadata:
    dsa_dense_decode: bool = False        # 纯短 batch → 整步走密集 kernel
    dsa_dense_query_lens: list[int] | None = None  # 每请求的 query 行数
    dsa_dense_seq_lens: list[int] | None = None    # 每行的 KV 长度
    dsa_dense_rows: torch.Tensor | None = None     # 混合 batch 中短行的掩码
    dsa_dense_path_logged: bool = False             # 诊断日志去重标志
```

#### 修改 3：Builder 中每步判定

在 `build()` 方法中（每步调用一次，而非每层），判定本步是否走密集路径：

```python
# 纯短 batch 判定
_dsa_dense_decode = bool(
    int(seq_lens_cpu.max()) <= self.dsa_dense_threshold    # 所有行都短
    # 且没有 padding（密集 kernel 不能处理填充行）：
    and int(query_start_loc_cpu[num_reqs]) == num_input_tokens
)
```

**关键排除条件**：
```python
_dsa_dense_disabled = (
    self.enable_dsa_cp                                    # 有 chunked prefill
    or staged_sfa_graph_configured(self.vllm_config)      # D 节点 staged graph
)
```

**D 节点禁用密集 kernel**：staged SFA graph（PIECEWISE 图捕获）的路由/捕获逻辑**假定了稀疏路径**。如果在 D 节点突然走密集 kernel，图回放会崩溃。所以 D 节点不启用方案 B 的密集 kernel——但方案 A（LMCache 密集加载）和方案 D（密集传输）仍然生效。

#### 修改 4：`_execute_dense_decode_attention` — 密集注意力 kernel

这是替代稀疏注意力的核心函数，镜像了基线 `mla_v1.py` 的 decode 注意力实现：

```python
def _execute_dense_decode_attention(self, ql_nope, q_pe, kv_cache, attn_metadata, ...):
    # 从 paged KV Cache 直接 reshape 出 key（不经过 indexer/sparse load）
    k_nope = kv_cache[0].view(-1, self.num_kv_heads, block_size, self.kv_lora_rank)
    k_pe = kv_cache[1].view(-1, self.num_kv_heads, block_size, self.qk_rope_head_dim)
    
    num_reqs = len(attn_metadata.dsa_dense_query_lens)
    
    if self.decode_threshold > 1 and num_reqs == 1:
        # MTP 投机解码 + 单请求：用 TND_NTD 布局
        # （kernel 要求 actual_seq_qlen[-1] == T，只有单请求时满足）
        attn_output, _ = torch_npu.npu_fused_infer_attention_score_v2(
            q_nope, k_nope, k_nope,
            query_rope=q_pe, key_rope=k_pe,
            input_layout="TND_NTD",
            block_table=attn_metadata.block_table,
            actual_seq_qlen=attn_metadata.dsa_dense_query_lens,
            actual_seq_kvlen=attn_metadata.dsa_dense_seq_lens,
            ...
        )
    else:
        # 非 MTP 或多请求：用 BNSD_NBSD 布局（逐行 KV 长度）
        attn_output, _ = torch_npu.npu_fused_infer_attention_score_v2(
            q_nope, k_nope, k_nope,
            input_layout="BNSD_NBSD",
            actual_seq_kvlen=attn_metadata.dsa_dense_seq_lens,
            ...
        )
```

> **两种 kernel 布局的区别**（理解第十一/十二轮修复的关键）：
> - **TND_NTD**：T=token 数，N=head 数，D=维度。要求"最后一个 query 的长度 == 总 token 数"，**只有单请求时满足**。多请求时末位 query 长度 ≠ T → kernel tiling 失败（错误码 107017）。
> - **BNSD_NBSD**：B=batch，逐行独立 KV 长度。多请求安全。

#### 修改 5：forward() 中的分支逻辑

```python
# 在 forward() decode 分支中：
_dsa_dense_decode = bool(getattr(attn_metadata, "dsa_dense_decode", False))

# D 节点 staged graph 下强制关闭密集 kernel
if _dsa_dense_decode and (self.use_sparse_c8_indexer or self.enable_staged_sfa_graph or ...):
    _dsa_dense_decode = False

# --- indexer 阶段 ---
if _dsa_dense_decode:
    topk_indices = None     # 跳过 lightning indexer 选择
else:
    topk_indices = self.indexer_select_post_process(...)
    # 混合 batch：短行用 identity 覆盖
    if _dsa_dense_rows is not None:
        topk_indices = _dsa_apply_identity_rows(topk_indices, _dsa_dense_rows, self.index_topk)

# --- remap / sparse load 阶段 ---
if not _dsa_dense_decode and self.dsa_shrink_latent and ...:
    # 原稀疏加载/remap 逻辑（短 batch 跳过）

# --- 注意力计算阶段 ---
if _dsa_dense_decode:
    attn_output = self._execute_dense_decode_attention(...)   # 密集 kernel
else:
    attn_output = self._execute_sparse_flash_attention_process(...)  # 稀疏 kernel
```

#### 修改 6：per-layer boundary 重填优化（第十四轮修复）

staged graph 模式下，decode 每步有 61 层。原来每层的 `cross_layer_lmcache_retrieve` 都会重新解析并拷贝 remap boundary（一次 numpy 解析 + 一次 H2D copy，约 50-100μs/层 × 61 层 = 明显开销）。

修复：在 `bootstrap_cross_layer` 里**每步只填一次**，然后设置一个 per-step 标志：

```python
# bootstrap_cross_layer 里：
_prepare_sfa_remap_boundary(...)      # 每步填一次
context.staged_sfa_boundary_prepared = True   # 设标志

# cross_layer_lmcache_retrieve 里：
if next_layer_name and not getattr(context, "staged_sfa_boundary_prepared", False):
    _prepare_sfa_remap_boundary(...)  # 标志已置 → 跳过，省去 60 次冗余重填
```

#### 关键不变式：indexer key 必须始终写入（动态突破）

```mermaid
flowchart LR
    subgraph "decode 步 t (seq_len ≤ 阈值)"
        T1["密集路径\nidentity 索引 / 密集 kernel"]
        T1 --> IK1["✓ indexer key 照常写入 kv_cache[2]\n（indexer_select_pre_process 不跳过）"]
    end
    subgraph "decode 步 t+k (seq_len > 阈值)"
        T2["切回稀疏路径\nindexer 选择 + 稀疏 kernel"]
        T2 --> IK2["✓ indexer key cache 完整\n可直接打分，无需预热"]
    end
    IK1 -.->|"key cache 一直在维护\n随时可切回"| IK2
```

`indexer_select_pre_process`（indexer key 写入，L3409 的 `npu_scatter_nd_update_`）**在任何模式下都执行**。这样短请求增长越过阈值后切回稀疏路径时，indexer 的 key cache 是完整的。

---

### 方案 C：短上下文跳过 latent offload/shrink

#### 要解决什么

FalconKV 的 latent offload/shrink 会在 prefill 后释放 latent 显存块，decode 时再从 LMCache 逐层拉回。短请求本不需要这么折腾——让它的 latent **常驻不释放**，省去每步的 LMCache gather 往返。

#### 现状

```python
# vllm_v1_adapter.py:8909 (修改前)
dsa_release_frontier = (
    committed_end if committed_end > self._dsa_scratch_capacity else 0
)
```

`_dsa_scratch_capacity = (1 + num_speculative_tokens) * index_topk`，GLM-5.1 + MTP=1 时 = 4096。

当 `committed_end <= 4096` 时，`release_frontier = 0`，latent 本就不释放。但这个门槛可能不够。

#### 修改

```python
# 修改后：
dsa_release_frontier = (
    committed_end if committed_end > max(
        self._dsa_scratch_capacity,
        getattr(self, "_dsa_dense_threshold", 0)   # 取 max
    ) else 0
)
```

把门槛从 `scratch_capacity` 提升为 `max(scratch_capacity, dense_threshold)`。如果阈值设为 10000，那 10000 以内的请求 latent 都常驻。

#### 收益

短请求 decode 直接读常驻的 paged latent，**消除每步 LMCache gather 往返**——短上下文 TPOT 的最大单项收益。

---

### 方案 D：LMCache-Ascend 小 KV 密集传输

#### 要解决什么

PD 分离时，短请求的 KV 从 P 节点传到 D 节点。FalconKV 默认走"稀疏逐层传输"（复杂机制：staging buffer、chunk 指针表、selected-token 打包）。短请求全部 token 都要传，用稀疏机制是浪费——应该走简单的"密集单次传输"。

#### 代码修改位置

**文件**：`LMCache-Ascend/lmcache_ascend/v1/npu_connector/npu_connectors.py`

#### 修改 1：模块级常量

```python
# L265 处新增：
_DSA_DENSE_TRANSFER_THRESHOLD = max(
    0, int(os.getenv("VLLM_ASCEND_DSA_DENSE_THRESHOLD", "0"))
)
_DSA_DENSE_PATH_LOG = os.getenv("VLLM_ASCEND_DSA_DENSE_PATH_LOG", "0").lower() in (
    "1", "true", "yes", "on",
)
```

#### 修改 2：传输路由门控

在 `_run_sparse_direct_kv_transfer_layer`（稀疏传输入口）中增加门控：

```python
# L2360 处：
num_sparse = int(selected_token_idx.numel())
if num_sparse == 0 or total_tokens <= 0 or chunk_ptrs_npu.numel() == 0:
    return "none"

# 新增：短上下文密集快速路径
if (
    _DSA_DENSE_TRANSFER_THRESHOLD > 0
    and not _DENSE_DIRECT_LOAD_DISABLE
    and num_sparse >= int(total_tokens)       # 稀疏选择覆盖了全部 token
    and int(total_tokens) <= _DSA_DENSE_TRANSFER_THRESHOLD  # 且 token 数在阈值内
):
    # 改走密集直接传输 kernel（已有的 _run_dense_direct_kv_transfer_layer）
    # 跳过 staging buffer / chunk_ptrs / selected-token 打包等机制
    self._run_dense_direct_kv_transfer_layer(...)
    return "dense_mla_dsa_batched_direct_kv_transfer"

# 否则走原稀疏路径
```

**判定条件**：`num_sparse >= total_tokens`（稀疏选择 = 全选）且 `total_tokens <= threshold`（token 数在阈值内）。

#### 收益

短请求 P→D 的 KV 传输从"稀疏逐层机制"退化为单次密集传输，TTFT 对齐基线。

---

## 第六部分：D 节点 staged graph 的十四轮修复历程

> 这是整个开发过程中最曲折的部分。方案 A/B/C/D 的逻辑本身不难，但它们和 D 节点的 **staged SFA graph**（ACL 图分段捕获/回放）机制交互时，产生了大量崩溃，经过十四轮修复才稳定。
>
> 以下用表格梳理每一轮的问题和修复，帮助你理解代码中那些看起来"奇怪"的守卫和降级逻辑为什么存在。

### 背景：什么是 staged SFA graph 的路由

D 节点 decode 每步，路由器（`_staged_sfa_local_route`）要决定这一步走哪条路：

```mermaid
flowchart TD
    Meta["connector metadata\n（本步所有请求的加载/保存信息）"] --> Classify["staged_sfa_metadata_sparse_load\n分类"]
    Classify --> R{"路由原因"}
    R -->|ELIGIBLE| Stage1["STAGED\n（走图回放，最快）"]
    R -->|DENSE_PREFIX_HIT| Route1{"方案 A 改动"}
    R -->|MIXED_CONNECTOR_LOAD| Route2{"方案 A 改动"}
    R -->|MISSING_CONNECTOR_METADATA| Route3{"方案 A 改动"}
    R -->|SPARSE_LOAD_UNAVAILABLE| Route3
    Route1 -->|"修改前: NATIVE\neager 慢路径"| Slow["每步 eager\nTPOT 崩塌"]
    Route1 -->|"修改后: STAGED\nfrontier=0"| Fast["图回放\n快"]
    Route2 -->|"修改后: STAGED\n混合 frontiers"| Fast
    Route3 -->|"修改后: NATIVE\n不再 FATAL"| OK["安全回退"]
```

### 十四轮修复一览

| 轮次 | 崩溃现象 | 根因 | 修复 |
|------|----------|------|------|
| **1** | `runtime_parallelism` FATAL（短请求） | 方案 A 使短请求 `is_sparse_decode=False`，首个 decode 步 `can_load=False` → `SPARSE_LOAD_UNAVAILABLE` → FATAL | 对 `is_sparse_decode=False` 且带 `load_spec` 的请求归入 `dense_request_ids`（`DENSE_PREFIX_HIT`） |
| **2** | `duplicate_sparse_load`（长请求，第二轮） | 长请求同一步会发出 decode-window-save meta（`is_sparse_decode=False`、同 `req_id`），第一轮修复把它也归 dense → 与 sparse frontier 同名冲突 | 仅当 `load_spec is not None` 才归类 dense（save-only meta 跳过） |
| **3** | `missing_connector_metadata`（短请求，第三轮） | 短请求 metadata 为 None（异步 lookup 未完成/无 load_spec）→ `MISSING_CONNECTOR_METADATA` → FATAL | 将 `MISSING_CONNECTOR_METADATA` 和 `SPARSE_LOAD_UNAVAILABLE` 从 FATAL 降级为 `SAFE_NATIVE`（安全回退） |
| **4** | `no proven sparse frontier` RuntimeError | 短请求 `is_sparse_decode=False` 被 skip → 活跃请求无 frontier → raise | `get_lmcache_sparse_cached_tokens` 改为两遍、fail-open：非 sparse meta → frontier 0；完全不在 metadata → frontier 0 |
| **4b** | `AttributeError: speculative_config` | `_execute_dense_decode_attention` 访问了 `self.speculative_config`（`AscendSFAImpl` 无此属性） | 改用 `self.decode_threshold > 1` 判断 MTP |
| **5** | `frontier_too_short` FATAL（超短提示词） | cold compact 将短提示词的前缀物化进 indexer blocks（frontier=49）→ 不满足"0 或 ≥4096"的 kernel 契约 | `get_num_new_matched_tokens`：cold compact 追加条件 `num_external_hit_tokens - 1 >= scratch_capacity` |
| **6** | TPOT 崩塌（阈值内请求走 eager） | `DENSE_PREFIX_HIT` 被路由为 SAFE_NATIVE → 每步 eager 回退（逐层重跑稀疏机制，无图复用） | `DENSE_PREFIX_HIT → STAGED + frontiers=(0,)*num_reqs`（前缀全驻留 = 图原生支持的零 frontier 情形） |
| **7** | TPOT 崩塌复现（181861cc 未生效） | 稳态请求 `disagg_spec=None` → `skip_save=True` → `from_request_tracker` 返回 None → 请求每步不在 metadata | 分类器改为两遍（`is_sparse_decode=False` 一律归 dense，含 `load_spec=None`）；守卫改为"spec 存在即传输期 → SAFE_NATIVE" |
| **8** | TPOT 定位（非路由问题） | torch_npu profiler：每层 ~9ms（MoE 3.5ms + SFA 3.9ms + TP all_reduce 3×4.5ms 未重叠），61 层 ≈ 546ms = 步长。瓶颈是模型逐层 TP 通信，与 SFA 路由无关 | 181861cc/9d72e3f0 回退（冗余）。建议用阈值 2048 复测 |
| **9** | 长短混合 batch TPOT 崩塌 | 混合 batch 分类 `MIXED_CONNECTOR_LOAD → SAFE_NATIVE`（保守）→ 每步 eager | `MIXED → STAGED`（staged 图支持逐行 boundary）；捕获容量补 `3`（`CAPTURE_SIZES=1,2,3,4,5`） |
| **10** | `capture mode does not support` 设备错误（多短请求并发） | cold compact 异步加载（7-14s）的同步 memcpy 撞上 serving 期 ACL 图捕获（eager 步触发 fx compiler） | `from_request_tracker` 门槛改为 `len(token_ids) < prompt_len → None`（首个 compute 步也纳入 dense meta）→ 冷压缩全程 STAGED → serving 期无 eager → 无捕获 |
| **11** | P 节点 `FusedInferAttentionScoreV4` tiling 错误 | `_execute_dense_decode_attention` 的 TND_NTD 分支要求 `actual_seq_qlen[-1]==T`，多请求/draft 批量不满足 | 新增 `_dsa_dense_per_row_seq_lens`；多请求用 BNSD_NBSD 分支 |
| **12** | P 节点 draft 填充步仍崩 | draft 步 1 请求被填充到 2 行（CUDA 图容量），T=2 ≠ actual_seq_qlen[-1]=1 | builder 门控追加"无填充检查"：`query_start_loc[num_reqs] == num_input_tokens`，填充步回落 sparse |
| **13** | 每层 retrieve 空转 ~150μs/层 | `wait_for_layer_load` 早退修复（0c70ebb0）无效（条件不可达） | 回退 0c70ebb0 |
| **14** | 每层 boundary 冗余重填 ~150μs/层 | `_prepare_sfa_remap_boundary` 每层重填（78 次 numpy + H2D copy） | `bootstrap_cross_layer` 填充后设 per-step 标志 `staged_sfa_boundary_prepared=True`；`cross_layer_lmcache_retrieve` 标志已置时跳过 per-layer 重填 |

### 核心教训

这些修复揭示了一个关键设计原则：**staged SFA graph 的路由分类器必须能正确识别短请求（`is_sparse_decode=False`）**，否则短请求会在 metadata 中"消失"或被误分类，导致路由器回退 eager 路径，引发 TPOT 崩塌或图捕获冲突。

---

## 第七部分：部署配置解读

### 7.1 四机拓扑

```mermaid
flowchart TB
    subgraph "P 节点组（Prefill）"
        P0["7.150.4.174\nMooncake Master + P\ndp-rank=0\n--enforce-eager"]
        P1["7.150.5.55\nP 节点\ndp-rank=1\n--enforce-eager"]
    end
    subgraph "D 节点组（Decode）"
        D0["7.150.5.81\nD 节点\ndp-rank=0\nSTAGED_GRAPH=1"]
        D1["7.150.1.46\nD 节点\ndp-rank=1\nSTAGED_GRAPH=1"]
    end
    Client["客户端"] --> P0 & P1
    P0 & P1 -->|"KV via Mooncake RDMA"| D0 & D1
    D0 & D1 --> Client
```

每台机器：8 张 NPU，TP=8（张量并行），2 台同组做 DP=2（数据并行）。

### 7.2 关键环境变量

| 环境变量 | 值 | 含义 |
|----------|-----|------|
| `VLLM_ASCEND_DSA_DENSE_THRESHOLD` | `10000` | **本优化的核心开关**。≤10000 词的请求走密集路径 |
| `VLLM_ASCEND_DSA_DENSE_PATH_LOG` | `1` | 打印路径选择诊断日志 |
| `VLLM_ASCEND_DSA_UNBUNDLE` | `1` | 拆分 latent/indexer 为两个 KV group（FalconKV） |
| `VLLM_ASCEND_DSA_TWO_GROUPS` | `1` | 两个 KV group 模式（FalconKV） |
| `VLLM_ASCEND_DSA_SHRINK_LATENT` | `2` | prefill 后释放 latent 块（FalconKV） |
| `VLLM_ASCEND_SFA_STAGED_GRAPH` | `1` | D 节点启用 staged SFA 图（仅 D 节点） |
| `VLLM_ASCEND_SFA_STAGED_GRAPH_CAPTURE_SIZES` | `1,2,3,4,5` | 图捕获的请求数容量（第九轮修复补了 3） |
| `LMCACHE_ASCEND_SPARSE_TRANSFER_TOPK` | `2048` | 稀疏传输 top-k |
| `LMCACHE_ENABLE_DSA_COLD_COMPACT_LOAD` | `true` | 冷启动压缩加载（第五轮修复相关） |

> **注意**：设计文档建议阈值为 `2048`（= `index_topk`），但实际部署脚本用的是 `10000`。文档 §10.1.4 指出 `N > index_topk` 时会"强制超出稀疏等价区间的上下文也走密集路径"。8378 词的请求在阈值 10000 下走密集（boundary-0 全上下文选择），而在阈值 2048 下走稀疏（frontier=8192）。这是第八轮修复中发现的 TPOT 问题的对照场景。

### 7.3 vllm serve 关键参数

```bash
vllm serve /workspace/models/GLM-5.1-w4a8 \
    --tensor-parallel-size 8 \              # 8 卡张量并行
    --data-parallel-size 2 \                # 2 路数据并行
    --max_model_len 179840 \                # 最大上下文 ~175K 词
    --max-num-seqs 32 \                     # 最多 32 个并发请求
    --speculative-config '{"num_speculative_tokens": 1, "method": "deepseek_mtp"}' \  # MTP 投机解码
    --compilation-config '{"cudagraph_mode": "PIECEWISE"}' \  # 分段图编译
    --kv-transfer-config '{"kv_connector":"LMCacheAscendConnectorV1Dynamic","kv_role":"kv_both",...}'  # KV 跨机传输
```

P 节点额外有 `--enforce-eager`（禁用图编译），D 节点靠环境变量启用 staged graph。

---

## 第八部分：验证方案

### 8.1 单元测试

| 仓库 | 测试文件 | 验证内容 |
|------|----------|----------|
| vllm-ascend | `tests/ut/attention/test_sfa_v1.py`（新增 `TestDSADenseFastPathRows`） | 纯短 batch 密集 kernel 输出与稀疏 parity；混合 batch identity 索引；短→长切换 |
| vllm-ascend | `tests/ut/worker/test_model_runner_v1.py` | 路由分类与守卫逻辑 |
| vllm-ascend | `tests/ut/test_envs.py` | `VLLM_ASCEND_DSA_DENSE_THRESHOLD` 解析 |
| LMCache | `tests/v1/test_scheduler_worker_sparse_metadata.py` | 短请求 `is_sparse_decode=False` 走密集加载 |

### 8.2 Parity 验证

部署脚本中有注释掉的 `VLLM_ASCEND_DSA_OFFLOAD_ASSERT_PARITY=1`，临时打开后可对比密集路径与稀疏路径的输出 max-abs-diff，确认数学等价。

### 8.3 诊断日志

开启 `VLLM_ASCEND_DSA_DENSE_PATH_LOG=1` 后，日志中会出现四类前缀为 `[DSA_DENSE_PATH]` 的记录：

| 日志 | 来源 | 含义 |
|------|------|------|
| `req=... path=dense/sparse` | 方案 A（LMCache） | 请求的加载路径 |
| `attention=dense/sparse` | 方案 B（SFA，纯短 batch） | 整步的注意力路径 |
| `req=... row_path=dense/sparse` | 方案 B（SFA，混合 batch） | 混合 batch 中每行的路径 |
| `transfer=dense/sparse` | 方案 D（connector） | KV 传输路径 |

### 8.4 待 NPU 硬件验证项

本环境无 torch_npu，以下需上机验证：

1. 纯短 batch 走 `fa_dense` 路径、输出 parity
2. 混合 batch 短行 identity + 长行 indexer 输出正确
3. 短→长动态切换无异常
4. 四机 PD：P 端密集 save 与 D 端密集 load 格式兼容（最大不确定点）
5. 长上下文（≥64K）性能不劣化
6. D 节点 staged graph 全场景无 FATAL（对应十四轮修复的所有崩溃场景）

---

## 附录：术语表与代码位置索引

### 术语表

| 术语 | 英文 | 通俗解释 |
|------|------|----------|
| Prefill | 预填充 | 一次性处理全部输入词，产出第一个输出词 |
| Decode | 解码 | 逐个生成后续输出词 |
| KV Cache | 键值缓存 | 存储历史词的中间向量，避免重复计算 |
| Attention | 注意力 | 当前词"关注"历史词的机制 |
| MLA | Multi-head Latent Attention | 压缩 KV Cache 的注意力变体 |
| Latent | 隐向量 | MLA 中压缩后的 KV 向量（576 维） |
| Indexer key | 索引键 | lightning indexer 打分用的轻量向量（128 维） |
| DSA | Deep Sparse Attention | 只对 top-k 相关词做注意力的稀疏机制 |
| index_topk | - | 稀疏选择的 token 数（GLM-5.1 = 2048） |
| TTFT | Time To First Token | 首 token 延迟 |
| TPOT | Time Per Output Token | 每 token 生成时间 |
| PD 分离 | Prefill-Decode Disaggregation | prefill 和 decode 分在不同机器 |
| Staged SFA Graph | - | D 节点的 ACL 图分段捕获/回放机制 |
| Scratch | 暂存区 | latent offload 后 decode 时存放拉回的 KV 的小块显存 |
| MTP | Multi-Token Prediction | 投机解码，每步多猜词 |
| Block Table | 块表 | 逻辑→物理 KV Cache 块的映射表 |
| Frontier | 前沿 | 已确认驻留的 KV token 边界位置 |
| Eager | 即时执行 | 不走图捕获/回放，逐层即时编译执行（慢） |
| STAGED | - | 走图回放（快） |
| SAFE_NATIVE | - | 安全回退到 native 注意力（eager） |
| cold compact | 冷压缩加载 | 冷启动时把前缀 KV 压缩物化的优化 |

### 代码位置索引（短上下文优化修改）

| 用途 | 文件 | 说明 |
|------|------|------|
| **环境变量注册** | `vllm-ascend/vllm_ascend/envs.py` | `VLLM_ASCEND_DSA_DENSE_THRESHOLD`、`VLLM_ASCEND_DSA_DENSE_PATH_LOG` |
| **方案 B：纯短 batch 密集 kernel** | `vllm-ascend/vllm_ascend/attention/sfa_v1.py` `_execute_dense_decode_attention` | 密集 MLA decode 注意力 |
| **方案 B：混合 batch identity 索引** | `vllm-ascend/vllm_ascend/attention/sfa_v1.py` `_dsa_apply_identity_rows` | 短行覆盖为全选索引 |
| **方案 B：每步判定** | `vllm-ascend/vllm_ascend/attention/sfa_v1.py` `build()` | `dsa_dense_decode` / `dsa_dense_rows` 计算 |
| **方案 B：forward 分支** | `vllm-ascend/vllm_ascend/attention/sfa_v1.py` `forward()` | 密集 vs 稀疏路径选择 |
| **方案 B：boundary 重填优化** | `vllm-ascend/vllm_ascend/attention/sfa_v1.py` `cross_layer_lmcache_retrieve` / `bootstrap_cross_layer` | 第十四轮修复 |
| **staged SFA 路由分类** | `vllm-ascend/vllm_ascend/attention/utils.py` `staged_sfa_metadata_sparse_load` | 两遍分类器 |
| **frontier 解析** | `vllm-ascend/vllm_ascend/attention/utils.py` `get_lmcache_sparse_cached_tokens` | 两遍 + fail-open |
| **staged SFA 路由决策** | `vllm-ascend/vllm_ascend/worker/model_runner_v1.py` `_staged_sfa_local_route` | DENSE_PREFIX_HIT/MIXED → STAGED |
| **传输期守卫** | `vllm-ascend/vllm_ascend/worker/model_runner_v1.py` `_staged_sfa_dense_load_transfer_pending` | 判断 dense 请求是否还在传输 KV |
| **方案 A：阈值初始化** | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py` `__init__` ~L1605 | `_dsa_dense_threshold` |
| **方案 A：is_sparse_decode 门控** | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py` `build_connector_metadata` ~L8965 | prompt_len 门控 |
| **方案 C：release frontier 门控** | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py` ~L9008 | `max(scratch, threshold)` |
| **稳态 meta 可见性** | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py` `ReqMeta.from_request_tracker` ~L1092 | 第十轮修复：dense 稳态占位 meta |
| **cold compact 门控** | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py` `get_num_new_matched_tokens` ~L8090 | 第五轮修复 |
| **方案 D：密集传输门控** | `LMCache-Ascend/lmcache_ascend/v1/npu_connector/npu_connectors.py` `_run_sparse_direct_kv_transfer_layer` ~L2360 | 全选路由密集传输 |
| **部署脚本** | `feat_four_machine_pd_separation/*/run_vllm_lmcache_node0_mooncake.sh` | `VLLM_ASCEND_DSA_DENSE_THRESHOLD=10000` |

### FalconKV 基线代码位置（本优化的"地基"，未修改）

| 用途 | 文件:行 |
|------|---------|
| `use_sparse` 模型级判定 | `vllm-ascend/vllm_ascend/worker/model_runner_v1.py:463` |
| 密集 MLA decode kernel（基线参考） | `vllm-ascend/vllm_ascend/attention/mla_v1.py:1269` |
| 稀疏行 padding（基线参考） | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:704` |
| `indexer_select_pre_process`（不可跳过） | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:2153` |
| `indexer_select_post_process`（短行跳过） | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:2193` |
| indexer key scatter | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:3409` |
| `_dsa_scratch_capacity` 初始化 | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:1576` |
| 密集逐层加载分支（复用） | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:5726` |
| 密集直接传输 kernel（复用） | `LMCache-Ascend/lmcache_ascend/v1/npu_connector/npu_connectors.py` |
