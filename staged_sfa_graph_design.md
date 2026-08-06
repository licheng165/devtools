# D 节点 SFA 跨层图（staged graph / 图捕获）快路径总体流程

> 面向读者：没有 AI 背景的程序员。本文只讲"代码怎么跑"，不讲注意力算法本身。
> 配套文档：`short_context_optimization_design.md`（短上下文优化整体设计）。
> 代码仓库：`vllm-ascend`（D 节点推理加速插件）、`LMCache` / `LMCache-Ascend`（KV 缓存与传输）。

---

## 1. 一句话概括

**模型启动时把"算一次"的完整操作序列录制成图（capture），之后每一步推理只把新数据写进固定位置、按播放键重放（replay）——而不是每步都让 Python 解释器现场逐条指挥每个算子。**

## 2. 为什么可以录制？核心思想

模型逐词生成时，对**相同形状的批次**（几个请求 × 每请求几个词），要执行的操作序列**完全一样**，只是数据不同。

> 类比：一场话剧的剧本、走位、灯光顺序固定；演员（数据）每次不同。
> 慢路径 = 每次现场排练；快路径 = 提前录好视频，换演员直接播。

录制必须在**启动时**完成（`capture_model`），且"录好的剧幕"（capture size，见 §3）必须与实际批次形状匹配——所以启动时按多种容量各录一幕。

## 3. 整体架构：两个阶段

```
┌─ 阶段一（启动时，只发生一次）──────────────────────────────┐
│  录制：对每个捕获容量跑彩排 → 算子序列录成 ACL 图 → 封存     │
└──────────────────────────────────────────────────────────┘
                          ↓（图常驻 device 内存）
┌─ 阶段二（运行时，每生成一个词一次）─────────────────────────┐
│  ① 路由决策 → ② 取图授权 → ③ 每层入口校验 → ④ 填 host 输入   │
│     → ⑤ launch 回放                                         │
└──────────────────────────────────────────────────────────┘
```

---

## 4. 阶段一：启动时录制（capture）

### 4.1 触发与准备

- 入口：`vllm_ascend/worker/model_runner_v1.py:4971 capture_model`。
- 开启条件：环境变量 `VLLM_ASCEND_SFA_STAGED_GRAPH=1`（部署脚本 `feat_four_machine_pd_separation/*/run_vllm_lmcache_node0_mooncake.sh:90`）；捕获容量集合 `VLLM_ASCEND_SFA_STAGED_GRAPH_CAPTURE_SIZES=1,2,4,5`（脚本 :91），在 `model_runner_v1.py:434` 读入 `_staged_sfa_graph_capture_sizes`。
- 录制前先重置状态：`model_runner_v1.py:4961 _reset_staged_sfa_startup_capture` → `sfa_v1.py:3120 reset_staged_sfa_capture`（清空每个 SFA 层的捕获状态 `sfa_v1.py:159 _StagedSFACaptureState`）。

### 4.2 录制过程（彩排 + 录制）

1. 对每个捕获容量，跑一次**彩排（warmup dummy run）**：`model_runner_v1.py:3356 _dummy_run` 构造假批次（`staged_dummy_key` 在 :3690-3698 注入 forward context）。
2. 彩排执行时，外层 `ACLGraphWrapper`（`vllm_ascend/compilation/acl_graph.py:39`）用 `torch.npu.graph(...)` 把该段所有算子调用**录制进 NPUGraph**（`acl_graph.py:217`，device 内存中的图，不是磁盘文件）。
3. SFA 层内的计算体是 `sfa_v1.py:2954 _cross_layer_pre_compute`（q/kv 投影、rope、indexer、写 KV 等），录制期间 SFA 层把输出/缓存张量**登记绑定**：`sfa_v1.py:170 state.register(graph_key, outputs, kv_cache)`。
4. 全部容量录完后**封存**：`sfa_v1.py:3125 seal_staged_sfa_capture` → `acl_graph.py:110 seal_staged_entries`（校验每幕都录齐，之后禁止再录）。

### 4.3 关键机制：固定地址绑定

录制时记下每个输入张量的内存地址：`acl_graph.py:200 entry.input_addresses = [x.data_ptr() for x in args ...]`；回放前还会校验地址没变（`acl_graph.py:250-255`）。

> 类比：演员必须站在指定的红点上。回放时数据写到同一个地址，图直接读，不需要每次告诉它"数据在哪"。

### 4.4 图的"编号"：graph_key

每幕有一个结构键：`vllm_ascend/ascend_forward_context.py:43 StagedSFAGraphKey`（token 容量、请求数、query 拓扑、max_query_len）。构造方法：
- `exact_q1(size)`：无 MTP，token 数 == 请求数（`:83` 附近）；
- `fixed_spec(request_capacity, query_width)`：MTP（每个请求多算几个候选词），token 数 = 请求数 × query_width。

---

## 5. 阶段二：运行时每步回放（replay）

每生成一个新词（一个 step），顺序执行以下五步。总开关在**第①步的路由授权**。

### 5.1 第①步：路由决策（host 侧，每步一次）

调用链（都在 `model_runner_v1.py` 的 `execute_model` 内，:1518 起）：

```
:1518  _staged_sfa_local_route   ← 分类 + 初步判定（:2971）
:1552  dp_route_action           ← 多 DP 副本同步后的动作
:1564  _staged_sfa_live_route    ← 绑定 graph_key（:3089）
:1574  _apply_staged_sfa_route   ← 最终授权：返回 graph_key 或 None（:3163）
```

**分类（local route，:2971）**：读"工作清单"（connector metadata，由 LMCache 调度器生成），经 `vllm_ascend/attention/utils.py:421 staged_sfa_metadata_sparse_load` 归类：
- 全部 dense（历史全在内存）→ `DENSE_PREFIX_HIT` → 本方案授权 **STAGED + frontiers=(0,)*n**（零 frontier = "无需搬运，全在内存"）；
- 稀疏长请求 → `ELIGIBLE`（带 frontier）→ STAGED；
- 清单里查无此人 → `MISSING_CONNECTOR_METADATA` → SAFE_NATIVE（慢路径）；
- 请求仍带着"发货单"（load_spec，数据搬运中）→ SAFE_NATIVE（防抢跑，见 §7）。

动作枚举：`vllm_ascend/utils.py:72 StagedSFARouteAction`（STAGED < SAFE_NATIVE < RECOMPUTE < FATAL，:73-76）。

**DP 同步（:2381 _sync_batch_across_dp）**：多个数据并行副本每步对表，all-reduce 后取**最强动作**（`_STAGED_SFA_ROUTE_ACTIONS` 索引 max，:2459-2462，动作序在 :274）。空闲副本的 dummy 每步投 STAGED（`_dummy_run` 内 `dp_idle` 判定，:3429-3434），所以只要真实副本投 STAGED，同步结果就是 STAGED。

**绑定 graph_key（:3089 _staged_sfa_live_route）**：校验 PIECEWISE 模式、批次形状与捕获容量匹配、batch descriptor 一致后，返回 `STAGED + graph_key`。

**授权（:3163 _apply_staged_sfa_route）**：STAGED → 返回 graph_key；FATAL/RECOMPUTE → raise；其余 → 记日志返回 None。

### 5.2 第②步：取图授权 → cudagraph 模式

- 拿到 graph_key → forward context 带上 `staged_sfa_graph_key`，`cudagraph_mode` 保持 `PIECEWISE`。
- **没拿到（路由非 STAGED）→ `model_runner_v1.py:1577-1581` 强制 `cudagraph_mode = NONE`** → 整步走慢路径（eager）。这就是"图录制成功但从未回放"的总开关位置。

### 5.3 第③步：每层入口与校验

每个 SFA 层调用 `sfa_v1.py:3222 cross_layer_graph_pre`：
- `graph_key is None`（慢路径）→ 直接 `self.forward(...)`（eager 逐算子执行，:3244-3254）；
- 路由授权了 STAGED 但 key 不匹配 → raise `RUNNER_LAYER_MISMATCH`（:3255-3257）；
- 匹配 → 进入回放分支（:3269 起）。

每步第 0 层前还有一次引导：`sfa_v1.py:3417 bootstrap_cross_layer`（填边界 + 等待 indexer 层就绪）。

### 5.4 第④步：每步填 host 输入

图内算子不读 Python，每步只需把"本步的变量"写进固定地址：

1. **remap boundary（缓存边界）**：`sfa_v1.py:398 _prepare_sfa_remap_boundary`，用路由的 `frontiers` 填每行边界（0 = 全在内存，无需搬运；正值 = 需要稀疏搬运的边界）。
2. **LMCache 稀疏 payload**：`sfa_v1.py:3360 cross_layer_lmcache_retrieve` → `utils.py` 的 `wait_for_kv_layer_from_connector`（零选择计数时 no-op，稳态 dense 步即如此）。

### 5.5 第⑤步：launch 回放

外层 `ACLGraphWrapper.__call__`（`acl_graph.py:169`）：
- `aclgraph_runtime_mode == NONE` → 直接跑 eager 的 `self.runnable`（:174-181）；
- PIECEWISE → `dispatch_key = staged_sfa_graph_key or batch_descriptor`（:183-184）→ 查 `concrete_aclgraph_entries` 字典（:185-188）：
  - 命中 → 回放：同步检查 :281，实际 launch 在 **:292 `entry.aclgraph.replay()`**（输入地址校验 :250-255）；
  - 未命中 → 现场补录（:190-246，封存后理论上不会发生）。

整个模型按层切成多个 ACL 图（PIECEWISE），每步依次启动各"幕"，SFA 跨层图在其中按事件/边界 fence 编排。

---

## 6. 关键概念速查表

| 概念 | 是什么 | 位置 |
|---|---|---|
| capture size | 录制的批次容量集合，每种容量一幕 | env `VLLM_ASCEND_SFA_STAGED_GRAPH_CAPTURE_SIZES`；`model_runner_v1.py:434` |
| graph_key | 每幕的结构编号，回放时凭它取图 | `ascend_forward_context.py:43 StagedSFAGraphKey` |
| dummy run | 录制用的彩排（假批次真算子） | `model_runner_v1.py:3356 _dummy_run` |
| seal | 校验所有幕录齐后封存，禁止再录 | `sfa_v1.py:3125`、`acl_graph.py:110` |
| frontier / boundary | 每步 host 输入："缓存数据边界在哪"；0 = 全在内存 | `sfa_v1.py:398`；路由 `model_runner_v1.py:2971` |
| DP 同步 | 多副本每步对表，动作取最强（STAGED < SAFE_NATIVE） | `model_runner_v1.py:2381`、:2453-2463 |
| 固定地址绑定 | 回放数据必须写在录制时登记的地址 | `acl_graph.py:200`、:250-255 |
| 工作清单 | 每步请求状态的元数据（谁 dense、谁在搬运、谁查无此人） | `utils.py:421 staged_sfa_metadata_sparse_load`；LMCache `vllm_v1_adapter.py` `from_request_tracker` |

---

## 7. 为什么快（慢/快对比）

- **慢路径（eager）**：每层都要 Python 解释器逐算子发指令——查询 workspace 大小、创建/等待事件、逐个 launch。实测（0805-1/0806-1 profiler）每层一次 `npu_fx_compiler inference`（~8.6ms）+ 大量 host 开销，61 层 × 每步 ≈ **546ms/step**，NPU 利用率个位数。
- **快路径（图回放）**：每步只做"路由判断 + 填几个 host 输入 + 每层一次 launch"，设备端算子全在图中，无逐算子 Python 开销 → **~10-20ms/step** 量级。

## 8. 短提示词慢的根因：总开关在第①步

```
录制（启动，必然成功）
   ↓
① 路由是否返回 STAGED？  ←── 根因卡死在这
   ↓ 否
graph_key = None
   ↓
cudagraph_mode 强制 NONE（model_runner_v1.py:1577-1581）
   ↓
ACLGraphWrapper 直接跑 eager 的 runnable（acl_graph.py:174-181）
   ↓
捕获的图永远不被 launch —— "录制成功但从未播放"
```

三次修复（vllm-ascend `181861cc`、`9d72e3f0`，LMCache 未提交修改）全部作用在第①步之前：让"工作清单上能看到请求（meta 可见性）→ 分类为 DENSE_PREFIX_HIT（分类器）→ 授权 STAGED（路由）→ 拿到 graph_key"。②③④⑤ 的既有机制（已录好的图 + 固定地址回放）无需改动即自动生效。

## 9. 上机验证判据

1. 稳态步日志：`[SFA_ROUTE]` 出现 `staged`/`dense_prefix_hit`（不再逐步 `safe_native`）；
2. torch_npu profiler：回到"每步一次 fx inference"（而非每层一次）；
3. TPOT 回到基线量级（~10-30ms/step），NPU 利用率显著上升；
4. 全程无 `[SFA_ROUTE] action=fatal`、无 `no proven sparse frontier` / `frontier_too_short` RuntimeError。
