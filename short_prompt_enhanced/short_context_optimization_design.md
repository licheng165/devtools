# 短上下文场景优化详细设计（DSA 密集快速路径）

> 适用范围：vllm、vllm-ascend、LMCache、LMCache-Ascend 四个仓库的 `feature_in_one` 特性分支
> 基线 commit：vllm `262ddd0d`、vllm-ascend `99e1ea0f`、LMCache `7f326118`、LMCache-Ascend `3474a0b`
> 部署参考：`feat_four_machine_pd_separation/`（四机 PD 分离）

---

## 1. 背景与问题根因

### 1.1 特性方案概述

四机 PD 分离部署（2P + 2D，各节点 TP=8、DP=2，GLM-5.1-w4a8，`max_model_len=179840`）的核心特性为：

- **PD 分离**：P 节点（`--enforce-eager`）与 D 节点（SFA staged graph + PIECEWISE）分离，KV 经 Mooncake RDMA（`protocol: ascend`、`use_ascend_direct`）跨机传输；
- **DSA 稀疏注意力**（Deep Sparse Attention）：lightning indexer 每 query 选 top-k = `index_topk`（GLM-5.1 为 2048）个历史 token，稀疏 FA 只对这些 token 做注意力；MLA latent（576 维）与 indexer key（128 维）拆成两个 KV group（`VLLM_ASCEND_DSA_UNBUNDLE=1`、`VLLM_ASCEND_DSA_TWO_GROUPS=1`、`VLLM_ASCEND_DSA_SHARED_POOL=1`）；
- **Latent offload/shrink**（`VLLM_ASCEND_DSA_SHRINK_LATENT=2`）：prefill 结束后释放 latent 块，decode 时按 indexer 选出的 top-k 从 LMCache 逐层 gather；
- **LMCache 稀疏传输**：`chunk_size=256`、`use_layerwise=true`、`enable_sparse_attention=true`、`LMCACHE_ASCEND_SPARSE_TRANSFER_TOPK=2048`；
- **投机解码**：`deepseek_mtp, num_speculative_tokens=1`。

### 1.2 短上下文的开销来源（已核实）

特征代码将稀疏机制**无条件**应用于所有请求，与上下文长度无关：

1. `use_sparse` 是**模型级**判定：

   `vllm-ascend/vllm_ascend/worker/model_runner_v1.py:463`

   ```python
   self.use_sparse = hasattr(vllm_config.model_config, "hf_text_config") and hasattr(
       vllm_config.model_config.hf_text_config, "index_topk"
   )
   ```

   模型含 `index_topk` 即全量走 SFA 稀疏路径，无长度门控。

2. `is_sparse_decode` 强制开启（prefill 完成即进入稀疏 decode，即使上下文只有 100 token）：

   `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:8878`

   ```python
   is_sparse_decode = self.enable_sparse_attention and (
       request.num_computed_tokens >= request_tracker.prompt_len
   )
   ```

3. 每个 decode 步固定执行：lightning indexer 对**全部历史 token** 打分（`sfa_v1.py:2153 indexer_select_pre_process`、`:2193 indexer_select_post_process`）→ `prepare_sparse_indices` → LMCache 逐层稀疏加载 → `npu_sparse_flash_attention` 稀疏 kernel → DSA scratch gather（`sfa_v1.py` `gather_decode`）。

### 1.3 核心洞察

当 `seq_len <= index_topk`（2048）时，top-k 选择结果 = 全部 token，**稀疏与密集数学等价**。此时：

- lightning indexer 打分计算（`weights_proj`/`wq_b`/RoPE/`npu_lightning_indexer`）是纯开销；
- `prepare_sparse_indices`、target slot mapping、稀疏索引打包是纯开销；
- LMCache 逐层稀疏加载、staging buffer、chunk_ptrs 机制是纯开销；
- latent offload/shrink 导致的每步 LMCache gather 往返是纯开销。

基线的 `npu_fused_infer_attention_score`（`mla_v1.py:1269 _forward_decode`）直接读常驻 paged KV 即可完成同等计算。

### 1.4 已存在、可直接复用的密集路径基础设施

| 复用点 | 位置 | 用途 |
|---|---|---|
| 密集前缀加载判定 `is_dense_prefix_load` | `vllm-ascend/vllm_ascend/attention/utils.py:370` | D 节点短请求密集加载 |
| staged SFA 路由 `DENSE_PREFIX_HIT` / `MIXED_CONNECTOR_LOAD` | `vllm_ascend/vllm_ascend/attention/utils.py:450-454`、`vllm_ascend/utils.py:96` | 混合 batch 路由 |
| 密集 MLAttn kernel `npu_fused_infer_attention_score` | `vllm-ascend/vllm_ascend/attention/mla_v1.py:1269` | 纯短 batch 密集注意力 |
| 密集直接传输 `dense_mla_dsa_batched_direct_kv_transfer` / `batched_fused_single_layer_kv_transfer` | `LMCache-Ascend/lmcache_ascend/v1/npu_connectors.py` | 小 KV 密集传输 |
| 密集逐层加载（非稀疏层wise） | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:5726` | 短请求 D 侧加载 |
| latent 不释放的既有阈值 | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:8909` | 短请求 latent 常驻 |
| 稀疏行 padding 处理 `_dsa_mask_padding_sparse_rows` | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:704` | identity 索引对齐 |

---

## 2. 设计目标与约束

在特性代码基础上，以**最小侵入**使短上下文场景的 TTFT/TPOT 对齐甚至优于基线，同时满足：

1. **单机部署场景**：无 PD 分离、无 kv-transfer-config 时同样生效；
2. **PD 分离场景**：适配 `feat_four_machine_pd_separation` 使用的 kv-transfer-config
   （`LMCacheAscendConnectorV1Dynamic`，`kv_role: kv_both`）；
3. **长短混合 batch**：短请求与长请求同一步 decode 时，短请求走密集路径、长请求保持稀疏路径，互不拖累；
4. **短上下文动态突破阈值成为长上下文**：请求在 decode 过程中 seq_len 从阈值以下增长到阈值以上时，可无缝从密集路径切换回稀疏路径。

---

## 3. 总体设计

### 3.1 新增环境变量

```
VLLM_ASCEND_DSA_DENSE_THRESHOLD   # 默认 0 = 关闭密集快速路径（纯稀疏）
```

语义：`seq_len <= threshold` 的请求/行走密集路径。**0 语义统一（三处一致）**：

| env 取值 | 行为 |
|---|---|
| 未设置 / `0` | **关闭全部密集快速路径**（回退纯稀疏/基线，默认） |
| `0 < N` | 阈值 = N（无上限；`N > index_topk` 时强制超出稀疏等价区间的上下文也走密集路径） |

- vllm-ascend 侧注册：`vllm-ascend/vllm_ascend/envs.py`（仿照现有 `VLLM_ASCEND_DSA_*` 条目）；
- LMCache / LMCache-Ascend 侧：通过 `os.getenv("VLLM_ASCEND_DSA_DENSE_THRESHOLD")` 直接读取（LMCache 与 vllm-ascend 是独立包，不共享 envs 模块）；
- 阈值无上限：env 未配置或为 0 时阈值为 0（关闭）；正数按原值使用（不做 `min(·, index_topk)` 封顶）。
- **启用方式**：部署/单机脚本显式 `export VLLM_ASCEND_DSA_DENSE_THRESHOLD=2048`（见 `feat_four_machine_pd_separation/*/run_vllm_lmcache_node0_mooncake.sh`）。

### 3.1b 路径日志环境变量（诊断）

```
VLLM_ASCEND_DSA_DENSE_PATH_LOG   # 默认 0 = 关闭；1 = 打印每请求的密集/稀疏路径选择与切换
```

开启后打印三类日志（均为 `[DSA_DENSE_PATH]` 前缀，按请求去重、仅在进入或切换路径时打印）：

| 日志 | 来源 | 含义 |
|---|---|---|
| `[DSA_DENSE_PATH] req=... path=dense/sparse ...` | 方案 A（LMCache adapter） | 该请求的加载/保存路径：`dense` = 短上下文密集加载，`sparse` = DSA 稀疏解码；含 `prompt_len`/`computed`/`threshold`，切换时标注 `(switched from ...)` |
| `[DSA_DENSE_PATH] attention=dense/sparse reqs=...` | 方案 B（SFA forward，纯短 batch） | 当前 decode 步整体走密集 kernel（`fa_dense`）还是稀疏路径；按 step 去重、仅在切换时打印 |
| `[DSA_DENSE_PATH] req=... row_path=dense/sparse ...` | 方案 B（SFA forward，混合 batch） | 混合 batch 中该请求的注意力行路径：`dense` = identity 索引（全 token），`sparse` = indexer 选择 |
| `[DSA_DENSE_PATH] transfer=dense/sparse ...` | 方案 D（LMCache-Ascend connector） | KV 传输走密集直接传输还是稀疏传输 |

> 注：Prefiller（P 节点）与 Decoder（D 节点）共用同一套日志代码。P 节点上主要是方案 A 的加载路径日志（save 侧），D 节点上方案 A/B/D 日志都会出现。通过日志中的 `req=` 与时间戳可对齐同一条请求在 P/D 两侧的路径。

### 3.2 方案总览

| 方案 | 层面 | 主要收益 | 侵入量 |
|---|---|---|---|
| A | LMCache adapter `is_sparse_decode` 门控 | 短请求走密集加载路径（TTFT） | ~1 行条件 + env 读取 |
| B | vllm-ascend SFA 逐行 dense fast-path | 跳过 indexer/稀疏 kernel（TPOT） | 集中在 `sfa_v1.py` 一个文件 |
| C | latent offload/shrink 按长度门控 | 短请求 latent 常驻，免每步 gather（TPOT） | 复用既有阈值，小幅扩展 |
| D | LMCache-Ascend 小 KV 密集传输 | PD 短请求 P→D 传输密集化（TTFT） | 传输入口加门控 |

组合效果矩阵：

| 约束场景 | 生效方案 |
|---|---|
| 单机部署 | A + B + C |
| PD 分离（四机脚本） | A + B + C + D |
| 长短混合 batch | A/B 的 per-request/per-row 标志 |
| 短→长动态突破 | B 行级每步重算 + indexer key 常驻维护 |

---

## 4. 方案 A：adapter 层 `is_sparse_decode` 长度门控

### 4.1 修改位置

`LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:8878`（`build_connector_metadata` 内）

### 4.2 修改内容

```python
# 现：
is_sparse_decode = self.enable_sparse_attention and (
    request.num_computed_tokens >= request_tracker.prompt_len
)

# 改：
is_sparse_decode = (
    self.enable_sparse_attention
    and request.num_computed_tokens >= request_tracker.prompt_len
    and request_tracker.prompt_len > self._dsa_dense_threshold
)
```

其中 `self._dsa_dense_threshold` 在 `__init__`（约 L1576 处读取 `index_topk` 的位置）初始化：

```python
raw_threshold = os.getenv("VLLM_ASCEND_DSA_DENSE_THRESHOLD")
dsa_topk = int(getattr(hf_config, "index_topk", 0) or 0)
if raw_threshold is None:
    self._dsa_dense_threshold = 0      # 默认 0 = 关闭
else:
    try:
        parsed = int(raw_threshold)
    except (TypeError, ValueError):
        parsed = 0
    self._dsa_dense_threshold = parsed if parsed > 0 else 0   # 无上限
```

### 4.3 行为说明

- **短请求**：`is_sparse_decode=False` → 走已存在的密集路径：
  - 加载侧：`vllm_v1_adapter.py:5726` 的 layerwise 密集加载（`self.use_layerwise and not request.is_sparse_decode`）；
  - staged SFA 路由识别为 `DENSE_PREFIX_HIT`（`attention/utils.py:454`）；
  - 无稀疏元数据、无 indexer 物化、无 scratch；
- **长请求**：保持 `is_sparse_decode=True`，稀疏路径不变；
- **PD 一致性**：P/D 节点脚本相同、逻辑相同。P 端 save 路径不动（仍按稀疏格式存 chunk），D 端密集加载依赖 LMCache 已有的 dense-prefix 兼容格式；
- **混合 batch**：per-request 标志天然支持，staged 路由已有 `MIXED_CONNECTOR_LOAD` 分支处理；
- **动态突破**：注意方案 A 用 `prompt_len` 判定（请求级稳定）。decode 阶段 seq_len 增长产生的"短→长"由方案 B 的行级判定承担（见 §5.4）。

### 4.4 单机适配

无 kv-transfer-config / 无 connector 时，`is_sparse_decode` 分支不影响行为（connector 不存在，加载路径为空操作），注意力侧收益由方案 B 提供。

---

## 5. 方案 B：SFA 逐行 dense fast-path

### 5.1 修改位置

`vllm-ascend/vllm_ascend/attention/sfa_v1.py`

- `forward()`（L3175）decode 分支；
- `indexer_select_pre_process`（L2153）—— 不跳过；
- `indexer_select_post_process`（L2193）—— 短行跳过；
- `prepare_sparse_indices` 调用处（L3450 附近）—— 按行分支。

### 5.2 行级判定

在 `forward()` 中利用已有元数据做每行判定：

- `attn_metadata.decode_req_indices_cpu`：decode 行 ↔ 请求映射；
- `attn_metadata.seq_lens_cpu`：每行当前 seq_len；
- `self.dsa_dense_threshold`：密集路径阈值（env 配置，无上限）。

```python
dense_threshold = self.dsa_dense_threshold
is_pure_dense_batch = all(
    seq_len <= dense_threshold
    for seq_len in decode_row_seq_lens
)
```

### 5.3 两条执行路径

#### 5.3.1 纯短 batch（所有 decode 行 `seq_len <= threshold`）

- **跳过**：`indexer_select_pre_process` / `indexer_select_post_process`（indexer 打分）、LMCache 稀疏逐层加载、scratch gather；
- **执行**：直接调用密集 MLA kernel `npu_fused_infer_attention_score`，拼参方式参考 `mla_v1.py:1269 _forward_decode`：
  - `k_nope`/`k_pe` 从 `kv_cache[0]`/`kv_cache[1]` reshape（`[-1, num_kv_heads, block_size, kv_lora_rank/qk_rope_head_dim]`）；
  - `block_table` + `actual_seq_lengths_kv` 来自 `attn_metadata`；
  - 输出写入 `output`，与基线路径一致；
- staged SFA 路由：本路径直接返回 native（不捕获图），纯短 batch 无图开销——密集 kernel 本身更快，符合目标。

#### 5.3.2 混合 batch（存在长行）

- **短行**：跳过 lightning indexer 选择，合成 identity 索引 `torch.arange(seq_len)` 并 padding 到 kernel 要求的 `topk` 宽度（对齐 `_dsa_mask_padding_sparse_rows` 的 padding 语义，L704）；
- **长行**：保持现有 `indexer_select_post_process` 选择；
- **kernel 不变**：`npu_sparse_flash_attention` 按行接受 `actual_seq_lengths` 与 padded top-k 索引，逐行语义天然支持；
- `prepare_sparse_indices`（L3450 附近）的每行索引组装按行分支：identity vs indexer 输出。

### 5.4 动态突破（短→长无缝切换）—— 关键不变式

**`indexer_select_pre_process`（indexer key 写入，L3409 的 `npu_scatter_nd_update_`）在任何模式下都必须执行，即使短行也不跳过。**

理由：indexer key cache（`kv_cache[2]`）是"全部历史 token 常驻"的轻量缓存（~132 B/token）。只有始终维护它，短请求在 decode 中增长越过阈值后，切回稀疏行时才拥有完整的 key cache 可供 indexer 打分。

切换流程：

```
decode 步 t：seq_len <= threshold  →  dense 路径（identity 索引 / 密集 kernel）
decode 步 t+k：seq_len > threshold →  稀疏路径（indexer 选择 + 稀疏加载）
                                    ↑ indexer key 一直写入，无需预热
```

### 5.5 与方案 A 的关系

- 方案 A 在 adapter 层决定**请求**的加载路径（密集 vs 稀疏加载）；
- 方案 B 在注意力层决定**行**的执行路径（密集 vs 稀疏注意力）；
- 两者独立但互补：A 关闭 LMCache 稀疏机制，B 关闭 SFA 稀疏计算。实现 A 但未实现 B 时，短请求仍会跑 indexer 打分（注意力侧无收益）；实现 B 但未实现 A 时，短请求仍会走稀疏加载（TTFT 无收益）。

---

## 6. 方案 C：短上下文跳过 latent offload/shrink（保持 latent 常驻）

### 6.1 现状（已核实）

`LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:8909`：

```python
dsa_release_frontier = (
    committed_end
    if committed_end > self._dsa_scratch_capacity
    else 0
)
```

其中 `_dsa_scratch_capacity = (1 + num_speculative_tokens) * index_topk`（L1576 附近，GLM-5.1 + MTP=1 时为 4096）。即：`committed_end <= 4096` 时 release frontier = 0，**latent 块本就不释放、保持常驻** —— 方案 C 的正确性基础已经存在。

### 6.2 修改内容

将显存释放门槛从 `scratch_capacity` 扩展为 `max(scratch_capacity, dense_threshold)`：

```python
dsa_release_frontier = (
    committed_end
    if committed_end > max(self._dsa_scratch_capacity, self._dsa_dense_threshold)
    else 0
)
```

### 6.3 配套确认（无需改动）

- `vllm/v1/core/single_type_kv_cache_manager.py:699`：`remove_skipped_blocks` 注释明确"Release is exclusively gated by remove_saved_decode_window_blocks"，即释放只由 committed_end 门控，短请求不会意外释放；
- `vllm/v1/core/single_type_kv_cache_manager.py:702 remove_saved_decode_window_blocks`：`start = self.scratch_blocks`、`end = min(committed_end // block_size, len(blocks))`，`end <= start` 时释放 0 块 —— 与门控一致；
- `sfa_v1.py:4205 _skip_decode_save`：`dsa_shrink_latent and _is_pure_decode and not _decode_window_save_enabled` 时跳过 decode KV 保存，与短请求常驻路径兼容。

### 6.4 收益

短请求 decode 直接读常驻 paged latent（`_execute_sparse_flash_attention_process` 无 override 的 native 路径），消除每步 LMCache gather 往返——短上下文 TPOT 的最大单项收益。

> 注：部署脚本未置 `VLLM_ASCEND_ENABLE_DSA_LATENT_OFFLOAD`（默认 0），`dsa_offload_manager=None`，decode 走 connector 逐层加载 + 稀疏 kernel。方案 A+B 落地后，短请求整体绕开该链路；方案 C 保证即使某请求仍带稀疏标志，其 latent 也不被提前释放。

---

## 7. 方案 D：LMCache 小 KV 密集传输（PD TTFT 侧）

### 7.1 修改位置

`LMCache-Ascend/lmcache_ascend/v1/npu_connectors.py`

- 稀疏传输入口（`_run_sparse_direct_kv_transfer_layer` 约 L2260-2340、L3575/L3811 的打包分支）；
- 现有相关机制：`_SPARSE_TRANSFER_TOPK`（L261）与 `_limit_sparse_transfer_inputs`（L2305，`_SPARSE_TRANSFER_TOPK >= selected_token_idx.numel()` 时不截断）——已有"全选即退化为密集"的雏形。

### 7.2 修改内容

在稀疏路径选择处增加门控：当 `selected_token_idx.numel() <= dense_threshold`（或等价地 `token_count <= threshold`）时，改走已存在的密集传输路径：

```python
if _use_dense_transfer(kv_group, selected_token_idx, dense_threshold):
    # batched_fused_single_layer_kv_transfer / dense_mla_dsa_batched_direct_kv_transfer
else:
    # 现有稀疏路径：staging buffer、chunk_ptrs、selected-token 打包、target slot mapping
```

- 跳过 staging buffer 分配、chunk 指针表、selected-token 打包、target slot mapping 等机制；
- `dense_threshold` 由 `os.getenv("VLLM_ASCEND_DSA_DENSE_THRESHOLD")` 读取（默认 0 = 关闭，正数启用）。

### 7.3 收益

PD 场景短请求 P→D 的 KV 传输从"稀疏逐层机制"退化为单次密集传输，TTFT 对齐基线。

---

## 8. 正确性要点汇总

| 要点 | 措施 |
|---|---|
| 短行 dense 与稀疏数学等价 | `seq_len <= index_topk` 时 top-k = 全选，identity 索引/密集 kernel 结果一致 |
| indexer key 完整性 | `indexer_select_pre_process` 任何模式都执行（§5.4） |
| 混合 batch 语义 | kernel 按行 `actual_seq_lengths` + padded top-k，逐行判定 |
| latent 释放一致性 | release frontier 门控扩展，短请求 latent 常驻（§6） |
| P/D 保存格式 | P 端 save 路径不动，D 端密集加载复用 dense-prefix 兼容（需四机实测确认） |
| MTP 投机解码 | `scratch_capacity = (1+spec)*topk` 已含 spec 余量；短行 identity 索引宽度按 `decode_threshold` 对齐 |

---

## 9. 验证方案

### 9.1 单机冒烟

- `vllm/run_dsa_shared_pool_glm51.py`：注意其 L444 断言 `prompt_tokens > index_topk`（"to exercise DSA latent shrink"），短上下文测试需通过 env/参数放松该断言；
- 用例：纯短 batch（1K/4K prompt）、混合 batch（短+长）、短→长增长切换、单机无 connector。

### 9.2 单元测试

| 仓库 | 测试文件 | 补充用例 |
|---|---|---|
| vllm-ascend | `tests/ut/attention/test_sfa_v1.py` | 纯短 batch 密集 kernel 输出与稀疏 parity；混合 batch identity 索引；短→长切换 |
| vllm-ascend | `tests/ut/test_envs.py` | `VLLM_ASCEND_DSA_DENSE_THRESHOLD` 解析 |
| LMCache | `tests/v1/test_scheduler_worker_sparse_metadata.py` | 短请求 `is_sparse_decode=False` 走密集加载 |
| LMCache-Ascend | `tests/v1/test_npu_connector.py` | 小 KV 密集传输路径 |

### 9.3 Parity 验证

部署脚本中注释掉的 `VLLM_ASCEND_DSA_OFFLOAD_ASSERT_PARITY=1` 临时打开：对比 native 与 scratch 路径输出 max-abs-diff，确认短行 dense 路径与稀疏路径输出一致。

### 9.4 PD 四机验证

- 在各机脚本（`feat_four_machine_pd_separation/*/run_vllm_lmcache_node0_mooncake.sh`）追加：

  ```bash
  export VLLM_ASCEND_DSA_DENSE_THRESHOLD=2048
  ```

- 数据集：`custom_32_context_64k.jsonl` 中的短上下文子集（如 1K/4K prompt）+ 长上下文混合；
- 指标：TTFT、TPOT、混合 batch 下长请求不因开关而回退；
- 对比基线：特性分支（关开关）vs 特性分支（开开关）vs 基线 262ddd0d 单机配置。

### 9.5 回归

- 长上下文（≥ 64K）性能不劣化：验证阈值不影响长请求稀疏路径；
- 四仓库现有测试套件全量通过。

---

## 10. 风险与注意点

1. **staged SFA 图交互（已修复十四轮，需上机复测）**：D 节点 `VLLM_ASCEND_SFA_STAGED_GRAPH=1` + PIECEWISE 的路由/捕获机制（`cross_layer_graph_pre`、remap boundary、union buffers）假定稀疏路径。已修复：
   - **FATAL runtime_parallelism（短请求）**：方案 A 使短请求 `is_sparse_decode=False`，首个 decode 步 `can_load=False` 时 `staged_sfa_metadata_sparse_load` 将其分类为 `SPARSE_LOAD_UNAVAILABLE` → `_staged_sfa_local_route` FATAL → DP sync 得 FATAL → 后续 idle 步 `execute_dummy_batch` raise。修复：对 `is_sparse_decode=False` 且**带 `load_spec`** 的请求归入 `dense_request_ids`（`DENSE_PREFIX_HIT` → SAFE_NATIVE）。
   - **FATAL duplicate_sparse_load（长请求，第二轮）**：长请求（`is_sparse_decode=True`）同一 scheduler 步内会额外发出 **decode-window-save meta**（`load_spec=None`、`is_sparse_decode=False`、同 `req_id`）。第一轮修复对 `is_sparse_decode=False` 无条件归类 dense，导致该 save-only meta 与主请求的 sparse frontier 同名冲突 → `DUPLICATE_SPARSE_LOAD` → FATAL → 另一 DP 连带 `runtime_parallelism`。修复：仅当 `load_spec is not None` 才归类 dense（save-only meta 跳过，顺序无关）。
   - **FATAL missing_connector_metadata（短请求，第三轮）**：短请求在 D 节点 decode 时若 `_build_request_meta` 因 `skip_save and load_spec is None` 返回 None（如异步 lookup 未完成、代理直连无 load_spec），请求完全不在 metadata → `staged_sfa_metadata_sparse_load` 返回 `MISSING_CONNECTOR_METADATA` → `_staged_sfa_local_route` FATAL → 本端 `execute_model` raise `missing_connector_metadata`、对端 idle dummy 连带 `runtime_parallelism`。修复：`_staged_sfa_local_route` 将 `MISSING_CONNECTOR_METADATA` 与 `SPARSE_LOAD_UNAVAILABLE` 从 FATAL 降级为 SAFE_NATIVE（缺失 metadata 时无法走 staged graph，回退 native 注意力安全且正确）；`ELIGIBLE`/`FRONTIER_*` 仍保持 FATAL（正常长请求 staged graph 不受影响）。
   - **RuntimeError no proven sparse frontier（短请求，第四轮）**：第三轮降级后短请求（方案 A：`is_sparse_decode=False`）到达 eager 回退路径（`cross_layer_graph_pre` 的 `graph_key is None` 分支 → `self.forward`），forward 内 remap 机制（`not _dsa_dense_decode`，staged 模式强制关闭 dense kernel）对**每个 decode 行**解析 proven frontier：`get_lmcache_sparse_cached_tokens` 原实现只收录 sparse 请求与 `can_load=True` 的 dense 请求，短请求（`can_load=False` 首个 decode 步 或 `load_spec=None` 无 load/save）被 skip → 活跃请求无 frontier → `RuntimeError: connector metadata has no proven sparse frontier` → 整机 worker 崩溃。修复（`utils.py:get_lmcache_sparse_cached_tokens` 改为两遍、顺序无关）：
     1) sparse meta → committed frontier（重复 sparse 同 id 仍 raise，真实异常）；
     2) 非 sparse meta（dense fast-path / dense-prefix load）→ **frontier 0**（boundary 0 = 不 remap，从 block table 全量读，与既有 dense-prefix-load 语义一致）；save-only meta（`load_spec=None` 且与主请求同 `req_id`）不覆盖已记录 frontier，不报 duplicate；
     3) **fail-open**：活跃请求完全不在 metadata（异步 lookup 未完成等，即第三轮场景）→ frontier 0，不再 raise（与路由层 SAFE_NATIVE 决策一致）。`_resolve_sparse_cached_tokens_by_request`/`_prepare_sfa_remap_boundary` 两个调用点均受益。
    - **AttributeError**：`_execute_dense_decode_attention` 曾访问 `self.speculative_config`（`AscendSFAImpl` 无此属性）。修复：改用 `self.decode_threshold > 1` 判断 MTP/spec 分支。
    - **FATAL frontier_too_short（超短提示词 + cold compact，第五轮）**：D 节点脚本启用 `LMCACHE_ENABLE_DSA_COLD_COMPACT_LOAD=true`。异步 lookup 中 `dsa_prefix_hit` 对任意全命中短提示词为真，`dsa_cold_compact_load` 分支将 **`dsa_committed_end = remap_frontier = num_external_hit_tokens - 1`（原始未按 scratch 容量夹取的小值，如 50 词提示词 → 49）** 写入 load_spec；首个 compute 步 `cold_compact_resume=True` → `is_sparse_decode=True`（该路径绕过方案 A 的 `prompt_len > threshold` 门控）→ 路由 `ELIGIBLE` frontier=49 → `_staged_sfa_local_route` 的 kernel 契约检查（frontier 必须为 0 或 ≥ `query_width × index_topk`=4096）→ **FATAL frontier_too_short** → 本端 DP0 raise、对端 DP1 idle dummy 连带 `runtime_parallelism`。语义根因：cold compact 将前缀 KV 物化进 **indexer blocks**，只能被 SFA compact-scratch remap 读取；而 remap 契约要求 frontier 0 或 ≥ scratch_capacity——短提示词既无法被 sparse 机制服务，也不该用 compact 布局。修复（`vllm_v1_adapter.py:get_num_new_matched_tokens`）：`dsa_cold_compact_load` 追加条件 **`num_external_hit_tokens - 1 >= self._dsa_scratch_capacity`** ——frontier 低于 scratch 容量的提示词（含全部阈值内短提示词，以及 (threshold, scratch_capacity) 区间的潜在隐患）一律不进入 cold compact，回落标准 dense-prefix 加载路径（方案 A/D 密集传输 → DENSE_PREFIX_HIT → SAFE_NATIVE → 0804-3 修复后的 dense 行 frontier 0 语义），正确性不变；长提示词（frontier ≥ scratch）cold compact 行为不变。注意：**该修复依赖 `VLLM_ASCEND_DSA_DENSE_THRESHOLD` 已设置**（部署脚本已设 2048）；若未设置（阈值 0），短提示词仍走 sparse 路径，此时 frontier=0（chunk 对齐夹取）不触发此 FATAL，属基线行为。
    - **D 节点禁用 dense 注意力 kernel**：`enable_staged_sfa_graph` 时 builder 与 forward 均强制 `_dsa_dense_decode=False`/`dsa_dense_rows=None`；方案 A/D 仍生效。
    - **TPOT 崩塌（阈值内请求走 eager 回退，第六轮）**：`VLLM_ASCEND_DSA_DENSE_THRESHOLD=10000`、8378-token 提示词（阈值内 → `is_sparse_decode=False` → DENSE_PREFIX_HIT）。0803 修复将该 reason 路由为 SAFE_NATIVE → **每步 eager 回退**：D 节点 staged 模式强制 `_dsa_dense_decode=False`，eager 前向逐层重跑整套稀疏机制（remap 解析、`prepare_sparse_indices`、indexer、逐层 connector 回调），无图复用；且 DP 路由 all-reduce 取 max（STAGED < SAFE_NATIVE），**idle DP 的 dummy（dp_idle 恒投票 STAGED）被连带降级为 eager** → 两端每步全量 eager 前向 → TPOT 410ms、2.4 tok/s、NPU 利用率个位数（基线同一负载走 ELIGIBLE frontier=8192 → STAGED 图回放，TPOT 低一个量级）。修复（`model_runner_v1.py:_staged_sfa_local_route`）：**DENSE_PREFIX_HIT → STAGED + frontiers=(0,)*num_reqs**——前缀全驻留 block table，零 frontier（不 remap）正是 staged 图原生支持的情形（基线短请求即 ELIGIBLE frontier 0 → STAGED）；回放路径 `bootstrap_cross_layer`/`_prepare_sfa_remap_boundary` 每步用 route.frontiers 填 boundary=0，逐层 `wait_for_kv_layer_from_connector` 收到零选择计数 no-op；idle DP 亦投票 STAGED → 同步 STAGED → 双方图回放。MIXED_CONNECTOR_LOAD 保守保持 native。注：边界 0 时稀疏 kernel 按 topk=2048 全上下文选择（近似语义），与基线 ELIGIBLE frontier 0 行为一致。
    - **TPOT 崩塌复现（181861cc 未生效，第七轮）**：torch_npu profiler 显示单步设备侧仅 **8.46ms**（SFA kernel 0.15ms）而 TPOT 528ms → 每步 ~520ms 为 **host 侧串行**。0805-1 日志揭示真实稳态分类：D 节点请求携带 `disagg_spec` → `skip_save=False` → 稳态 `ReqMeta` 以 **`is_sparse_decode=False, load_spec=None`** 存在于 metadata（load_specs 在首个调度步被 pop 后不再出现），而 `staged_sfa_metadata_sparse_load` 的 0804-2 修复只把 **`load_spec is not None`** 的条目归 dense → 稳态请求被跳过 → `SPARSE_LOAD_UNAVAILABLE`（或 save-only meta 步骤）/首个步 `MISSING_CONNECTOR_METADATA` → SAFE_NATIVE → **181861cc 的 DENSE_PREFIX_HIT→STAGED 从未触发**，每步 eager。修复（两处）：
     1) **`utils.py:staged_sfa_metadata_sparse_load` 改为两遍、顺序无关**：第一遍收集 sparse frontier（重复 sparse 同 id 仍 DUPLICATE）；第二遍把 `is_sparse_decode=False` 条目一律归 dense——**包括 `load_spec=None`（稳态）**——仅排除已有 sparse 条目的同 id meta（save-only，防 0804-2 DUPLICATE 回归）。稳态 → DENSE_PREFIX_HIT。
     2) **`_staged_sfa_local_route` 守卫改为"spec 存在即传输期"**：活跃请求任一 meta **携带 `load_spec`**（can_load 无论 True/False——can_load=True 只表示 retrieval 已建立，KV 尚未逐层到达）→ SAFE_NATIVE（eager，逐层 connector wait 执行实际传输）；**全部 `load_spec=None`**（前缀已驻留的稳态）→ STAGED frontier 0。首个步 MISSING → SAFE_NATIVE 不变。
    - **TPOT 瓶颈定位（第八轮：非路由问题，181861cc+9d72e3f0 已回退）**：0806-1 复测（两处修复均已生效——0806-1 日志中稳态不再出现 `sparse_load_unavailable`，路由已为 DENSE_PREFIX_HIT→STAGED）TPOT 仍 546ms。**torch_npu profiler 决定性证据**：两轮（eager 的 0805-1 与 staged 的 0806-1）profiler 片段结构完全一致——`npu_fx_compiler inference` 8.5ms、`vllm::moe_forward_shared` 3.5ms、`vllm::sfa_forward_pre` 3.9ms、**3 个 `hcom_allReduce` 各 3.5-4.5ms（`Communication(Not Overlapped)` 12.6ms）**，各 occurrence=1 → 片段覆盖**单层**前向：**每层 ~9ms（MoE 3.5ms + SFA pre 3.9ms + TP all_reduce 3×~4.5ms 未与计算重叠），61 层 ≈ 546ms = 步长**。NPU 核在串行 TP 通信期间空闲 → 个位数利用率。结论：**瓶颈是模型自身的逐层 TP MoE all_reduce 串行通信 + 逐层分发开销，与 SFA 路由状态（eager/staged）无关**（两轮 profiler 逐层结构相同，410→546ms 差异为 staged 逐层边界准备/事件附加开销）；181861cc 与 9d72e3f0 对该问题**冗余**，已按用户指示回退（工作区恢复至 b8f70cb7b 状态）。**备注**：用户阈值 10000 > index_topk 2048，按 §10.1.4 警告属"强制超稀疏等价区间走密集"的对照场景——8378-token 请求在阈值 10000 下走 boundary-0 全上下文选择（稀疏机制最坏情形），而阈值 2048 时该请求为 sparse frontier=8192（基线等价路径）；建议用 2048 复测。进一步定位建议：部署已开 `VLLM_PD_STAGE_TRACE=1`，抓取逐阶段耗时确认 engine 侧（scheduler/DP sync/idle dummy/IPC）分布；HCCL 通信调优（脚本中注释掉的 `HCCL_OP_EXPANSION_MODE="AIV"`、`HCCL_BUFFSIZE`）、MTP draft 接受率 ~0%（2-row batch 浪费）。
    - 上机后重点复测：短/长请求 D 节点推理、MTP draft 推理、DP 路由一致性（`[SFA_ROUTE]` 日志无 fatal）、短请求首个 decode 步与异步 lookup 场景无 `no proven sparse frontier`、超短提示词 + cold compact 无 `frontier_too_short`、阈值内请求 TPOT 与基线对齐（稳态步应为 staged/dense_prefix_hit 而非逐步 safe_native；torch_npu profiler 单步 wall 与设备侧接近、每层不再各执行一次 `npu_fx_compiler inference`、**短请求每层 `sfa_cross_layer::lmcache_retrieve` 不再 ~150us（每步恰一次 boundary 填充，78 层重填消除）**）、**多短请求并发（各含 7-14s 异步 cold compact 加载）不再触发 `the current capture mode does not support this operation` 设备错误**、**P 节点（kv_both）多短请求并发 + MTP 无 `FusedInferAttentionScoreV4` 的 `T(2) should be equal to ... actual sequence lengths(1)` 错误（含 1 请求 draft 填充步）**。
    - **短提示词每层 retrieve 空转开销（第十三轮，初步分析 + 无效修复已回退）**：短/长提示词 TPOT 差异不大。profiler 显示每步 78 层每层执行 `vllm::sfa_lmcache_retrieve` + `sfa_cross_layer::lmcache_retrieve`——短请求 ~150us/层（长请求 ~600us/层），前后有同步阻塞（event record/wait）。初步根因判断：**方案 C（release frontier 门控）正常工作**（只控制 latent 块释放/offload，DECODE_WINDOW_RELEASE 日志证实），但 **KV 使用路径未区分长短**：staged 图回放每层无条件调用 `cross_layer_lmcache_retrieve → wait_for_kv_layer_from_connector → connector.wait_for_layer_load`。**初步修复（0c70ebb0，已回退）**：`LMCache vllm_v1_adapter.py:wait_for_layer_load` 计算 `layerwise_requests` 后若为空则直接返回——该修复**无效且冗余**：steady 步的 connector 本已廉价（L6643 `if not self.layerwise_retrievers: return`——无加载请求即无 retriever），且 `layerwise_retrievers` 与 `_layerwise_requests` memo 成对填充/清理导致其早退条件不可达（详见第十四轮条目）。**真实开销为 `_prepare_sfa_remap_boundary` 每层链式重填（78 次 numpy + H2D copy），由第十四轮修复解决**；"KV 使用路径未区分长短"的结论正确，但具体开销点从 connector 修正为 boundary 重填。
    - **每层 remap boundary 冗余重填（第十四轮，0c70ebb0 后仍 ~150us/层）**：0c70ebb0（connector 早退）后 4 短请求并发（每 decoder 2 个）profiler 仍显示每层 `vllm::sfa_lmcache_retrieve` ~150us × 78。进一步定位：steady 步的 connector 早已廉价（`wait_for_layer_load` 的 L6643 `if not self.layerwise_retrievers: return`——无加载请求即无 retriever → 早退，0c70ebb0 的 `layerwise_requests` 检查在其之下、仅覆盖 retrievers 非空但 requests 为空的边角）；**真正的每层开销是 `cross_layer_lmcache_retrieve` 内的 `_prepare_sfa_remap_boundary` 链式重填**：builder 每层 metadata 的 `decode_remap_boundary` 都是**同一个 builder 持有设备缓冲的切片**（sfa_v1.py:1174-1180 "keep one builder-owned device buffer" + :1726 每层切片），bootstrap 每步已用 `route.frontiers` 填好该共享存储，但每层 retrieve 仍以"下一层 ready 标志为 False"逐个重填（78 次 numpy 解析 + H2D `boundary.copy_`——NPU 小拷贝的 op 启动开销 ~50-100us/次）。修复（`sfa_v1.py`）：`bootstrap_cross_layer` 填充后置 **forward context 每步标志 `staged_sfa_boundary_prepared=True`**（context 被所有层 SFA impl 共享，规避每层独立 impl 实例）；`cross_layer_lmcache_retrieve` 的 replay 与 dummy 路径在标志已置时**跳过 per-layer 重填**（indexer 等待保留）→ 每步恰好一次 boundary 填充（bootstrap），消除 77 次冗余 numpy+H2D。无 bootstrap 的边角路径标志未置 → 重填照旧（安全回退）。**0c70ebb0 已确认冗余并回退**：其早退条件在正常流程不可达（`layerwise_retrievers` 与 `_layerwise_requests` memo 在同一循环成对填充/清理——L5791 清空 + L6068/L6357 追加 → retrievers 非空 ⟹ memo 非空；retrievers 空则由上方 L6643 早退，0c70ebb0 的检查永不触发）；cold-compact 重叠场景下 memo 空时从 metadata 重组（过滤不含 `dsa_cold_compact_load` 排除）结果也非空 → 同样不触发。已删除该早退块与其回归测试（adapter 恢复至 0c70ebb0 之前状态）。
    - **P 节点（kv_both）多短请求 MTP dense 解码 kernel 布局错误（第十一轮）**：2 长请求 decode 中并发 2 短请求 → P 节点（部署为 `kv_role=kv_both` + `num_speculative_tokens:1`，非 D 节点无 staged graph 故 dense fast-path 生效）报 `npu_fused_infer_attention_score_v2 ... aclnnFusedInferAttentionScoreV4 failed` + `T(2) should be equal to the last element of the query's actual sequence lengths(1)`。机制：`_execute_dense_decode_attention` 按 `decode_threshold > 1` 选 **TND_NTD** 分支（镜像 mla_v1 spec-decode），但该 kernel 约束 **`actual_seq_qlen[-1] == T` 仅单请求步满足**（末行 query 长度须覆盖全部 T）；MTP draft 批量（每请求 1 行：2 请求 → T=2、lens=[1,1]）与多请求主 decode 批量（每请求 2 行：T=4、lens=[2,2]）均违反 → kernel tiling 失败（107017）。基线无此问题：P 节点短请求本走 sparse 路径，方案 A 使其进入 dense fast-path 才暴露。修复（两处，`sfa_v1.py`）：
     1) **新增 `_dsa_dense_per_row_seq_lens` helper**：主 MTP decode 批量（`sum(query_lens) == num_reqs × decode_threshold`）把每请求 KV 长度重复 `decode_threshold` 次（BNSD 逐行 kvlen）；draft 批量（1 行/请求）原样。builder 的 `dsa_dense_seq_lens` 经此生成。
     2) **`_execute_dense_decode_attention` 分支改为按实际行数**：`decode_threshold > 1 and num_reqs == 1`（`num_reqs = len(dsa_dense_query_lens)`）→ TND_NTD（kernel 约束满足）；多请求（主 decode 与 draft）→ **BNSD_NBSD** 分支（逐行 kvlen，`atten_mask=None`/`sparse_mode=0`，输出 TND 序供 `_v_up_proj`）。单请求主 decode（T=2、[2]）与单请求 draft（T=1、[1]）均满足约束，TND 不变；非 MTP（decode_threshold=1）多请求仍走原 BNSD 分支。
    - **P 节点 MTP draft 填充步仍崩（第十二轮）**：809275b9 后 0807-4 复现同一错误（T=2、lens 末位=1，仍在 `_execute_dense_decode_attention` 的 TND 分支、仍在 `sample_tokens → propose_draft_token_ids`）。根因：**draft 步的 `num_input_tokens` 被填充到 CUDA 图容量**（`eagle_proposer.py:806-812`：`num_input_tokens = cudagraph_dispatcher._bs_to_padded_graph_size[num_tokens]`——1 请求 draft 的真实 1 行被填充为 2 行，q 张量含填充行），而 metadata 的 `query_start_loc_cpu`/`dsa_dense_query_lens` 反映真实行数（[1]）→ `num_reqs==1` 命中 TND 分支但 **T=2（填充）≠ actual_seq_qlen[-1]=1** → kernel 检查失败。dense kernel 无法吸收填充行（TND 要求 `actual_seq_qlen[-1]==T`），sparse 路径原生处理填充。修复（`sfa_v1.py` builder 门控追加**无填充检查**）：`int(query_start_loc_cpu[num_reqs]) == num_input_tokens`（真实 query 总数 == 处理行数）——填充步（1 请求 draft→2、任意 graph 填充 decode）回落 sparse 路径；未填充步行为不变（单请求 TND / 多请求 BNSD 均保留）。809275b9 非冗余（多请求未填充步仍需其 BNSD 分支），保留。
    - **cold compact 异步加载与运行时图捕获冲突（第十轮，最终方案：根治捕获源）**：4 短请求并发时 Decoder 报 `rtMemcpy ... the current capture mode does not support this operation` → 设备错误 507057 → 下一 forward 的 event synchronize 崩溃。机制：cold compact 加载跑在**独立线程池**（`_get_dsa_cold_load_executor`，7-14s），其逐层同步 H2D（`append_sparse_chunk_ptr_cache_for_layer` 的 `torch.tensor(device=...)`）与结尾 D2H 校验（`.item()`）/`load_stream.synchronize()` 均为**同步 memcpy**；而模型 forward 在 serving 期会进入 **ACL 图捕获模式**（torch_npu fx compiler 对每个新 subgraph 签名首跑捕获）→ 捕获期间的同步 memcpy 非法（捕获是 stream 级，仅限制同步操作；设备错误致命，无法重试）。**serving 期捕获的唯一来源是 eager 步**：0806-4 日志中的 `missing_connector_metadata`（冷压缩流程**首个 compute 步**——第八轮 meta 可见性修复的 `tracker.is_decode_phase` 门槛使其仍无 meta → MISSING → SAFE_NATIVE → eager → fx 捕获）与 DP 同步连带降级（`runtime_parallelism`）。**修复（根治捕获源，无锁）**：`LMCache vllm_v1_adapter.py:from_request_tracker` 的 meta 可见性门槛从 `not tracker.is_decode_phase → return None` 改为 **`len(tracker.token_ids) < tracker.prompt_len → return None`**——把**首个 compute 步**（token_ids == prompt_len、is_decode_phase 尚为 False、冷压缩 "ready" 已确认 KV 驻留）也纳入"常驻 dense"meta 发射 → 冷压缩流程**全程 STAGED**：加载 setup 步（cold compact sparse meta frontier=8377 → ELIGIBLE，第八轮前已如此）、首个 compute 步（DENSE_PREFIX_HIT frontier 0）、稳态（DENSE_PREFIX_HIT frontier 0）→ **serving 期无 eager 步 → fx compiler 永不运行 → 无 serving 捕获**（捕获仅发生在启动 warmup，此时无加载在途）→ 加载线程的同步拷贝永不撞上捕获。prefill 步（token_ids < prompt_len）仍返回 None，save 流程不变。**曾实现的互斥锁方案（RLock 串行化加载同步操作与 forward，跨三仓）已按用户指示回退**：方案 A 改动更小（单处）、无跨仓耦合、不引入锁语义。**残留风险**：① 普通 dense-prefix 流程（提示词 < scratch_capacity 时 cold compact 被 0804-4 门控跳过）的首个 compute 步携带 spec → 守卫判传输期 → 仍 eager（每请求一次捕获）——当前部署（8378-token 请求均走 cold compact）不受影响；② 任何未来路由边缘 case 引入 eager 步都会重新打开竞态；③ 其他 serving 期捕获源（PIECEWISE 运行时新 shape 捕获）由标准 warmup + 捕获容量 {2,4,6,8,10} 覆盖。
    - **TPOT 崩塌复现（181861cc/9d72e3f0 未生效，第八轮）**：0806-1 profiler 显示单层一次 `npu_fx_compiler inference`（~8.6ms），每步 61 层 ×（设备 8.6ms + 逐层 host 开销）≈ 546ms——模型**完全无图捕获**（`model_runner_v1.py:1577-1581`：路由非 STAGED 时 `cudagraph_mode` 强制 NONE，每层一个 fx 编译子图）。0806-1 日志揭示真正稳态分类是 **`MISSING_CONNECTOR_METADATA`**（仅 window-save 步为 SPARSE_LOAD_UNAVAILABLE）：D 节点请求 tracker 的 `disagg_spec` 实际为 **None**（`_disagg_spec_from_request` 取不到）→ `skip_save=True`（decode 阶段）→ `from_request_tracker` 在 **`skip_save and load_spec is None → return None`**（基线代码）→ 请求**每步都不在 metadata** → 第七轮的分类器/守卫无从触发。修复（`LMCache vllm_v1_adapter.py:from_request_tracker`）：`skip_save and load_spec is None` 时，对 **dense fast-path decode**（`not is_sparse_decode and tracker.is_decode_phase`）返回**最小"常驻 dense"meta**（`is_sparse_decode=False, load_spec=None, save_spec.can_save=False`，token_ids=[]，仿 sparse_warm_ref 模式），其余情形保持返回 None（prefill/save 流程不变）→ 稳态步分类 DENSE_PREFIX_HIT → STAGED frontier 0 → 图回放。首个 compute 步（is_decode_phase=False）仍无 meta → MISSING → SAFE_NATIVE（单步 eager，冷压缩已完成时 KV 已驻留，正确）。三处修改（181861cc 路由 + 9d72e3f0 分类器/守卫 + 本处 meta 可见性）缺一不可，均非冗余。
    - **长短混合 batch TPOT 崩塌（第九轮）**：长请求 decode 中短请求加入 → 0806-2 日志显示：短请求首个 compute 步 `MISSING` → SAFE_NATIVE → DP all-reduce（max）把对端全长 STAGED 步连带降级为 `RUNTIME_PARALLELISM`（单步，瞬态）；随后每步混合 batch 分类 **`MIXED_CONNECTOR_LOAD` → SAFE_NATIVE**（0804-2 起的保守路由）→ 两端每步 eager（无图捕获）→ 全 batch 掉到 3-16 tok/s，短请求结束后恢复（回到 ELIGIBLE → STAGED）。修复（两处）：
     1) **`utils.py:staged_sfa_metadata_sparse_load`**：MIXED 返回**按 active 请求序的混合 frontiers**（dense 行 → 0，sparse 行 → committed end）；
     2) **`model_runner_v1.py:_staged_sfa_local_route`**：MIXED → **STAGED**（staged 图支持逐行 boundary——split_boundary 是每步输入，dense 行 0、sparse 行大 frontier；逐层 `wait_for_kv_layer_from_connector` 只对 sparse 行有 payload）——守卫：dense 成员仍携带 load_spec（传输期）→ SAFE_NATIVE（helper `_staged_sfa_dense_load_transfer_pending` 只统计 `is_sparse_decode=False` 且带 spec 的请求——sparse 请求每步重建 spec 属稳态元数据，不计数）；frontier 契约检查（0 或 ≥ scratch）同 ELIGIBLE。**容量约束**：env `VLLM_ASCEND_SFA_STAGED_GRAPH_CAPTURE_SIZES` 是**请求数**×query_width → token 容量 {2,4,8,10}，3 请求 batch（6 token）无对应图 → PADDED_BATCH → native；部署脚本已改为 **`1,2,3,4,5`**（补 3 请求容量），且 3 请求可经现有 padding 机制跑在 4 请求图上。
2. **identity 索引 padding**：混合 batch 中短行 identity 索引需与 kernel `sparse_count=topk` 对齐（补到 2048 或按行截断），严格复用 `_dsa_mask_padding_sparse_rows`（L704）的 padding 语义，防止越界/错位。
3. **P/D 保存格式一致性**：最大不确定点。P 端仍存稀疏格式 chunk，D 端密集加载依赖 LMCache dense-prefix 兼容；需在四机实测验证，若格式不兼容则方案 A 需改为"P 端对短请求也走密集 save"。
4. **阈值调优**：env 独立于 index_topk，便于对不同硬件（HCCS/RoCE 带宽）与模型调优；默认 0 = 关闭，显式设置正数才启用（三处语义一致：0 → 关闭，`N > 0` → 阈值 = N，无上限）。注意 `N > index_topk` 时强制超出稀疏等价区间的上下文也走密集路径，会失去稀疏加速收益，仅用于对照/强制场景。
5. **MTP 交互**：`decode_threshold = 1 + spec_tokens`，scratch 与 identity 索引宽度需按该值对齐（`sfa_v1.py:952` 已有 `decode_threshold <= 16` 断言）。
6. **`DSA_TEST_CTX_BLOCKS=79 / DSA_TEST_BATCH=4`**：部署脚本中的池容量测试 knob（`kv_cache_utils.py:1424`，≈61K tokens 场景），与本方案正交，无需改动。

---

## 11. 实施顺序

| 步骤 | 内容 | 验证 |
|---|---|---|
| 1 | 方案 A：env 注册 + `is_sparse_decode` 门控 | 单机冒烟：短请求走密集加载日志 |
| 2 | 方案 B：`sfa_v1.py` 行级 dense fast-path（纯短 batch 密集 kernel + 混合 batch identity 索引） | 单机 + 混合 batch + 短→长切换 + parity |
| 3 | 方案 C：release frontier 门控扩展 | 短请求 latent 常驻确认 |
| 4 | 方案 D：LMCache-Ascend 密集传输门控 | 四机 PD TTFT/TPOT |
| 5 | 回归：长上下文性能、四仓库测试套件 | 全量 |

---

## 11.1 实施状态（已完成实现，待 NPU 硬件验证）

| 方案 | 状态 | 修改文件 |
|---|---|---|
| A | ✅ 已实现 | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py`（`_dsa_dense_threshold` 初始化 + `is_sparse_decode` 门控） |
| B | ✅ 已实现 | `vllm-ascend/vllm_ascend/attention/sfa_v1.py`（builder 每步判定 + `_execute_dense_decode_attention` + `_dsa_apply_identity_rows`） |
| C | ✅ 已实现 | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py`（`dsa_release_frontier` 门控扩展为 `max(scratch_capacity, dense_threshold)`） |
| D | ✅ 已实现 | `LMCache-Ascend/lmcache_ascend/v1/npu_connector/npu_connectors.py`（`_DSA_DENSE_TRANSFER_THRESHOLD` + `_run_sparse_direct_kv_transfer_layer` 全选路由密集） |
| env | ✅ 已注册 | `vllm-ascend/vllm_ascend/envs.py`（`VLLM_ASCEND_DSA_DENSE_THRESHOLD`，默认 0 = 关闭，三处 0 语义统一） |
| 部署脚本 | ✅ 已更新 | `feat_four_machine_pd_separation/*/run_vllm_lmcache_node0_mooncake.sh`（`export VLLM_ASCEND_DSA_DENSE_THRESHOLD=2048`） |
| 单元测试 | ✅ 已添加 | `vllm-ascend/tests/ut/attention/test_sfa_v1.py`（`TestDSADenseFastPathRows`）、`LMCache/tests/v1/test_scheduler_worker_sparse_metadata.py`（方案 A 门控用例） |

**待 NPU 硬件验证项**（本环境无 torch_npu，无法运行 runtime 测试）：

1. 单机冒烟：纯短 batch 走 `fa_dense` 路径、输出与稀疏 parity（`VLLM_ASCEND_DSA_OFFLOAD_ASSERT_PARITY=1`）
2. 混合 batch：短行 identity 索引 + 长行 indexer 选择输出正确
3. 短→长动态切换：请求增长越过阈值后 indexer key cache 完整、切回稀疏无异常
4. 四机 PD：P 端密集 save 与 D 端密集 load 格式兼容性（最大不确定点）
5. 长上下文（≥64K）性能不劣化
6. **D 节点 staged graph 复测**：短请求与长请求（含 decode-window-save 同步、metadata 缺失/异步 lookup、短请求首个 decode 步 `can_load=False`、超短提示词 + cold compact、阈值内请求 TPOT 与基线对齐——稳态步 `[SFA_ROUTE]` 应为 staged/dense_prefix_hit 而非逐步 safe_native，profiler 单步 wall 与设备侧 ~8ms 接近、**短请求每层 `sfa_cross_layer::lmcache_retrieve` 无 ~150us 空转（每步恰一次 boundary 填充，78 层重填消除）**、**长短混合 batch（含 3 请求 batch）TPOT 与基线对齐——混合步应为 staged/mixed_connector_load**、**多短请求并发 + 异步 cold compact 加载无 `capture mode does not support` 设备错误——冷压缩流程全程 `[SFA_ROUTE]` 无 safe_native（含首个 compute 步）**）推理均无 `[SFA_ROUTE] fatal`、无 `no proven sparse frontier` RuntimeError、无 `frontier_too_short`、MTP draft 推理无 AttributeError、**P 节点（kv_both）多短请求并发 + MTP 无 `FusedInferAttentionScoreV4` tiling 错误（含 1 请求 draft 填充步）**、DP 路由一致（对应已修复的现场错误）

---

## 12. 附录：关键代码位置索引

| 用途 | 文件:行 |
|---|---|
| `use_sparse` 模型级判定 | `vllm-ascend/vllm_ascend/worker/model_runner_v1.py:463` |
| `is_sparse_decode` 计算 | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:8878` |
| `_dsa_scratch_capacity` 初始化 | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:1576` |
| `dsa_release_frontier` 计算 | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:8909` |
| 密集逐层加载分支 | `LMCache/lmcache/integration/vllm/vllm_v1_adapter.py:5726` |
| `is_dense_prefix_load` | `vllm-ascend/vllm_ascend/attention/utils.py:370` |
| staged SFA 路由判定 | `vllm-ascend/vllm_ascend/attention/utils.py:450-454` |
| SFA `forward` | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:3175` |
| `indexer_select_pre_process` | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:2153` |
| `indexer_select_post_process` | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:2193` |
| indexer key scatter | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:3409` |
| `prepare_sparse_indices` 调用 | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:3450` 附近 |
| 稀疏行 padding | `vllm-ascend/vllm_ascend/attention/sfa_v1.py:704` |
| 密集 MLA decode kernel | `vllm-ascend/vllm_ascend/attention/mla_v1.py:1269` |
| DSALatentManager 释放门控 | `vllm/v1/core/single_type_kv_cache_manager.py:702` |
| 稀疏传输入口 | `LMCache-Ascend/lmcache_ascend/v1/npu_connectors.py:2260-2340, 3575, 3811` |
| `_limit_sparse_transfer_inputs` | `LMCache-Ascend/lmcache_ascend/v1/npu_connectors.py:2305` |
| DSA env 注册 | `vllm-ascend/vllm_ascend/envs.py:120-176` |
| 池容量测试 knob | `vllm/vllm/v1/core/kv_cache_utils.py:1424` |
