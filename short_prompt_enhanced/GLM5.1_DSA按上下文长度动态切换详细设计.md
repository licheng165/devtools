# GLM5.1 DSA按上下文长度动态切换详细设计

## 1. 文档目的

本文基于2026-07-29工作区中的四个`feature_in_one`仓库和现有单机、四机PD部署配置，完成两件事：

1. 解释当前GLM5.1 DSA latent KV卸载特性的原理、架构、函数级调用链、收益和限制。
2. 设计一个按请求动态选择KV常驻路径或KV卸载路径的方案。选择条件由一个上下文token阈值控制，并支持请求在生成过程中跨过阈值后安全、单向地切换到卸载路径。

本文是详细设计，不直接修改四仓生产代码。

## 2. 核心结论

1. 阈值不能作为进程级开关直接包住整个batch。一个batch可能同时包含短请求、长请求、正在提升的请求以及已经卸载的请求，必须逐请求路由。
2. 阈值不应定义为不可变的原始prompt长度。为了支持“运行中越过阈值”，应使用请求当前已经确定的上下文长度，即prompt加已接受的生成token，不包含padding、未接受的draft token和lookahead槽位。
3. 全局KV布局仍保持DSA two-groups。所谓“基线路径”是同一个feature进程内的KV常驻路径，不是恢复成完全未启用LMCache和two-groups的基线二进制。
4. 动态切换不能在越过阈值时立即释放NPU latent块。必须先保存完整、块对齐的历史latent KV，等待worker确认所有必要层和KV group已经持久化，再发布`committed_end`，最后由vLLM释放块。
5. 推荐使用单一配置项`dsa_offload_token_threshold`，对应环境变量`LMCACHE_DSA_OFFLOAD_TOKEN_THRESHOLD`。LMCache是阈值和逐请求状态的唯一权威来源，vLLM-Ascend只消费路由元数据，避免四仓重复判断阈值。
6. 推荐状态机为`RESIDENT -> PROMOTING -> OFFLOADED`，只允许单向转换。保存失败、元数据缺失或超时时必须停留在`PROMOTING`并继续使用常驻KV，绝不能提前释放。
7. 当前`completed_decode_window_saves: dict[req_id, frontier]`只能表达一个整数frontier，且跨worker、跨connector聚合时只取最大值，无法安全表达promotion kind、route generation和完成仲裁。可以复用既有worker到scheduler传输路径，但必须升级为typed release permit，不能直接复用现有标量map。
8. store permit必须在Ascend `_finish_save_batch()`确认远端同步store完成后发布，并由唯一权威storage rank或明确的required-store-rank quorum生成。`initial_dense_load`则必须由所有拥有该请求Decoder KV的required load rank一致成功；`save_only_first_rank`不能缩小load quorum。任一worker先完成都不能成为释放依据。

## 3. 仓库和版本范围

| 仓库 | 路径 | 基线 | 当前HEAD | 当前分支 | 基线到HEAD规模 |
|---|---|---:|---:|---|---:|
| vLLM | `/root/code/shaaaaaa/vllm` | `262ddd0d` | `bcb377c9d` | `feature_in_one` | 25文件，`+4965/-77` |
| vLLM-Ascend | `/root/code/shaaaaaa/vllm-ascend` | `99e1ea0f` | `07fc59aaf` | `feature_in_one` | 67文件，`+30004/-752` |
| LMCache | `/root/code/shaaaaaa/LMCache` | `7f326118` | `9c16a2cd` | `feature_in_one` | 63文件，`+26249/-742` |
| LMCache-Ascend | `/root/code/shaaaaaa/LMCache-Ascend` | `3474a0b0` | `2aa3ad4` | `feature_in_one` | 43文件，`+21521/-802` |

四个HEAD均为一个名为`0729`的聚合提交。统计包含大量测试、诊断、benchmark和工具代码，不能仅用增删行数判断运行时复杂度。

### 3.1 基线到当前HEAD的特性分工

#### vLLM

vLLM负责全局KV规格、物理容量和安全释放，主要变化包括：

1. `vllm/v1/kv_cache_interface.py`增加two-groups、shared-pool和shrink-stage开关，并阻止576维latent与128维indexer被合并成同一uniform spec。
2. `vllm/v1/core/dsa_shared_pool.py`增加bundle布局、owner和scratch block计算。
3. `vllm/v1/core/block_pool.py`与`kv_cache_coordinator.py`增加共享物理bundle上的两个逻辑block pool，以及按group分配、回收和容量统计。
4. `vllm/v1/core/kv_cache_utils.py`增加two-groups sizing、跨rank一致性和并发估算。
5. `vllm/v1/core/single_type_kv_cache_manager.py`增加`DSALatentManager`。当前版本只接受LMCache完成frontier释放，不再按prompt计算进度直接释放。
6. `vllm/v1/core/sched/scheduler.py`、`vllm/v1/outputs.py`和worker connector代码增加decode-window completion的回传、聚合和消费。
7. `multi_connector.py`增加多个connector completion结果合并。
8. 增加shared pool、scheduler、release、connector lifecycle和top-k分析工具测试。

#### vLLM-Ascend

vLLM-Ascend负责模型/NPU侧top-k、remap、图执行和调用LMCache，主要变化包括：

1. `vllm_ascend/envs.py`增加DSA unbundle、two-groups、shrink、诊断和实验路径配置。
2. `patch_kv_cache_interface.py`和model runner把latent/indexer注册为独立KV spec，并维护各自block table和slot mapping。
3. `vllm_ascend/attention/sfa_v1.py`增加绝对top-k到compact scratch的remap、LMCache committed frontier、MTP row映射、target slots、decode-window和staged graph路径。
4. `vllm_ascend/attention/utils.py`增加connector capability检查、严格frontier读取、selected-token layer wait和layer save callback。
5. `vllm_ascend/worker/model_runner_v1.py`把request IDs、prompt lengths、connector metadata和staged route传入forward context，并处理mixed connector load的native回退。
6. `csrc/kernels/prepare_sparse_indices*.cpp`和torch binding增加固定shape的NPU sparse-index准备与MTP union实现。
7. `distributed/kv_transfer/sparse_offload/`增加另一套offload manager、paged latent pool、adapter cache和诊断工具；当前部署的主路径是LMCache connector的shrink-latent路径。
8. 增加SFA、MTP、graph route、two-groups、Mooncake和model runner的大量单元及benchmark测试。

#### LMCache

LMCache负责请求状态、持久化frontier、KV group命名空间和通用存储，主要变化包括：

1. `lmcache/v1/config.py`增加sparse attention、two-groups、shared CPU、decode保存和Mooncake相关配置。
2. `lmcache/utils.py`、`token_database.py`和memory format代码把`kv_group`加入cache key和数据格式，避免latent/indexer key冲突。
3. `vllm_v1_adapter.py`增加`RequestTracker`、`ReqMeta`、`LoadSpec.dsa_committed_end`、两组slot mapping和scheduler/worker状态同步。
4. `start_load_kv()`、`wait_for_layer_load()`和save callback增加按请求、按层、按KV group的dense/sparse generator编排。
5. `WorkerRetrieveState`缓存chunk keys、MemoryObj、host tensor、设备指针和prepared source，支持warm sparse decode。
6. 增加prefill提交、初始sparse释放、decode-window保存、延迟commit以及`completed_decode_window_saves`回传。
7. `cache_engine.py`增加按KV group的layerwise store/retrieve、shared CPU和prepared sparse source。
8. `mooncakestore_connector.py`增加适配MLA/DSA布局的远端批量读写和完成语义。
9. 增加scheduler-worker一致性、shared CPU、warm/cold转换、Mooncake completion和decode-window测试。

#### LMCache-Ascend

LMCache-Ascend负责把LMCache通用数据路径落到Ascend NPU，主要变化包括：

1. `lmcache_ascend/__init__.py`把通用LMCache engine、GPU connector和vLLM adapter替换为Ascend实现，并声明staged SFA sparse-load capability。
2. `lmcache_ascend/v1/cache_engine.py`增加`retrieve_layer_head_token_wise()`、shared/passive retrieve和prepared sparse warm路径。
3. `npu_connectors.py`增加latent/indexer group layout、selected-token打包、显式target slots、selected counts、load stream编排和host指针缓存。
4. `csrc/mem_kernels.cpp`、`utils.cpp`和pybind增加多chunk sparse direct KV transfer，直接从pinned host内存scatter到NPU paged cache。
5. prepared fast path复用目标布局和chunk pointer，减少每层重复校验和元数据构建。
6. 增加two-groups roundtrip、shared CPU collective、direct/staging对比、scratch写入和kernel最小测试。

这些改动共同实现的是“DSA计算稀疏 + latent KV存储稀疏”。其中诊断、legacy offload manager和staged graph是可选或并行演进路径，不应与当前部署必经调用链混为一谈。

## 4. 术语澄清

### 4.1 模型稀疏注意力和KV卸载不是同一件事

GLM5.1的SFA路径本身会通过indexer选择top-k历史token，再执行稀疏注意力。即使所有latent KV都常驻NPU，模型仍可能执行top-k稀疏注意力。

本文的两条逐请求路径是：

| 路径 | latent KV驻留方式 | top-k索引 | LMCache decode选择性加载 |
|---|---|---|---|
| `RESIDENT` | 历史latent KV完整保留在NPU paged cache | 绝对token位置 | 不执行 |
| `OFFLOADED` | 已提交前缀从NPU释放，只保留固定scratch和未提交tail | LMCache部分映射到scratch，resident tail仍用绝对位置 | 每层按top-k加载 |

因此不建议把状态命名为`DENSE`和`SPARSE`。更准确的名字是`RESIDENT`、`PROMOTING`和`OFFLOADED`。

### 4.2 两个KV group

GLM5.1当前形成两个MLA KV cache group：

| group | 内容 | 典型head size | 生命周期 |
|---|---|---:|---|
| 0 | MLA latent，`k_nope + k_pe` | 576 | 可保存到LMCache并按提交frontier释放 |
| 1 | DSA indexer key | 128 | 通常完整常驻NPU，供每步top-k选择 |

`VLLM_ASCEND_DSA_TWO_GROUPS=1`阻止不同head size的MLA spec被合并。默认`VLLM_ASCEND_DSA_SHARED_POOL=1`时，两个逻辑pool共享一个物理bundle allocator；它们不是两个完全无关的物理内存区。

### 4.3 scratch

设：

- `K = index_topk`
- `R = 1 + num_speculative_tokens`，即一次前向中每请求最多需要的decode行数
- `B = vLLM block_size`
- `S = R * K`，单位为token槽位
- `scratch_blocks = S / B`

当前代码要求`K % B == 0`。在脚本中的MTP2配置下，`K=2048`、`R=2`，因此`S=4096`个token槽位。`scratch_blocks`是释放时受保护的逻辑前缀上限，不是每个请求额外预分配4096个物理token槽位；短请求只分配实际需要的block。请求拥有足够block后，vLLM保留其latent block table最前面的`min(scratch_blocks, allocated_blocks)`，选择性加载把LMCache token写入这些已有物理槽位。

## 5. 当前部署事实

### 5.1 单机8 NPU特性脚本

文件：`deploy_1node/run_1node_8npu_glm51_feature.sh`

关键配置：

```bash
LMCACHE_CHUNK_SIZE=256
LMCACHE_USE_LAYERWISE=true
LMCACHE_ENABLE_SPARSE_ATTENTION=true
LMCACHE_SAVE_UNFULL_CHUNK=true
LMCACHE_DSA_TWO_GROUPS=true
LMCACHE_ENABLE_SHARED_CPU_CACHE=true
VLLM_ASCEND_DSA_UNBUNDLE=1
VLLM_ASCEND_DSA_TWO_GROUPS=1
VLLM_ASCEND_DSA_SHRINK_LATENT=2
LMCACHE_DECODE_WINDOW_SAVE_WINDOW_SIZE=256
```

连接器为`LMCacheAscendConnectorV1Dynamic`，角色为`kv_both`。该脚本使用本地CPU/shared CPU作为LMCache后端。

### 5.2 四机PD特性脚本

Prefiller：

- `deploy_4node_pd_feature/174_prefiller_start.sh`
- `deploy_4node_pd_feature/55_prefiller_start.sh`

Decoder：

- `deploy_4node_pd_feature/81_decoder_start.sh`
- `deploy_4node_pd_feature/46_decoder_start.sh`

四台机器均使用：

```text
LMCacheAscendConnectorV1Dynamic
kv_role=kv_both
remote_url=mooncakestore://7.150.4.174:58888/
```

这里的Mooncake是LMCache的`MooncakestoreConnector`远端存储后端，不是四机基线目录使用的vLLM原生`MooncakeConnectorV1 + AscendStoreConnector`组合。

四个启动脚本都读取固定路径：

```bash
LMCACHE_CONFIG_FILE=/workspace/sqh/lmcache_mooncake_config.yaml
```

但仓库中配置文件按节点分别命名。部署时必须把对应节点YAML复制或软链到统一路径，否则脚本中的节点配置不会自动生效。

### 5.3 四机调度假设

现有目录只包含四个vLLM服务启动脚本，没有包含上层P/D router的启动和请求转交协议。因此本文假设：

1. router保持请求ID和token序列的一致性。
2. Prefiller的LMCache远端写完成后，Decoder才开始依赖相应KV。
3. Decoder可以在动态promotion时写LMCache；当前`kv_both`满足此条件。
4. 四节点看到同一个Mooncake元数据和数据命名空间。

如果实际router不满足这些条件，PD部分还需要补充路由协议设计。

## 6. 当前特性的总体架构

```text
                         vLLM scheduler
                              |
                              | SchedulerOutput + connector metadata
                              v
                    vLLM-Ascend model runner
                              |
                              | per-layer SFA forward
                              v
       +----------------- NPU memory ------------------+
       |                                                |
       |  group 1: full indexer KV -> top-k positions   |
       |                                                |
       |  group 0: scratch + resident decode tail       |
       |             ^                                  |
       +-------------|----------------------------------+
                     | selected latent H2D
                     |
              LMCache-Ascend connector
                     |
              LMCache cache engine
                     |
          local/shared CPU or MooncakeStore
```

Prefill阶段把latent KV逐层保存到LMCache。保存完成后发布块对齐frontier。Decode阶段indexer先得到绝对top-k位置，其中位于已提交frontier之前的位置从LMCache加载到scratch，frontier之后的位置仍直接读取NPU resident tail。

## 7. 当前函数级调用链

### 7.1 KV布局和分配初始化

| 仓库/函数 | 主要输入 | 作用 | 主要输出或副作用 |
|---|---|---|---|
| vLLM `dsa_two_groups_enabled()` | 环境变量 | 判断是否拆分latent/indexer | 布尔值 |
| vLLM `UniformTypeKVCacheSpecs.is_uniform_type()` | 各层KV spec | two-groups开启时拒绝合并不同MLA head size | 两个KV group |
| vLLM `KVCacheCoordinator.__init__()` | `KVCacheConfig` | 创建独立pool或共享bundle逻辑pool | `block_pools`、single-type managers |
| vLLM `get_manager_for_kv_cache_spec()` | 单个group spec | stage 2且head size大于等于512时选用`DSALatentManager` | latent manager |
| vLLM `dsa_scratch_blocks_for_topk()` | top-k、block size、MTP行数 | 计算固定scratch block数 | `scratch_blocks` |
| vLLM-Ascend `AscendSFAMetadataBuilder.__init__()` | vLLM配置、模型配置 | 分配稳定的row/request metadata和scratch payload工作区 | builder常驻buffer |

### 7.2 Scheduler构建LMCache元数据

1. vLLM `Scheduler.schedule()`生成`SchedulerOutput`。
2. vLLM调用`connector.build_connector_meta(scheduler_output)`。
3. LMCache `LMCacheConnectorV1Impl.build_connector_meta()`更新`RequestTracker`。
4. 对cached request，当前代码使用以下条件：

```python
is_sparse_decode = self.enable_sparse_attention and (
    request.num_computed_tokens >= request_tracker.prompt_len
)
```

5. 一旦请求进入decode，当前实现没有长度阈值，所有请求都可能成为`sparse decode`。
6. LMCache构造`LoadSpec`：

- `lmcache_cached_tokens`：worker可读取的LMCache前缀。
- `can_load`：本步是否实际加载。
- `dsa_committed_end`：可以安全remap和释放的块对齐frontier。
- `dsa_scratch_capacity`：固定scratch token容量。

7. `ReqMeta.from_request_tracker()`构造token IDs、latent/indexer slot mapping、save/load spec和复用mask。

### 7.3 Worker启动加载

1. vLLM model runner进入connector上下文，调用LMCache `start_load_kv()`。
2. LMCache `_start_load_kv()`遍历`metadata.requests`。
3. 普通prefix hit调用`retrieve_layer()`，把前缀完整加载到paged KV。
4. `is_sparse_decode=True`调用`retrieve_layer_head_token_wise()`，创建每请求、每KV group的layerwise generator。
5. `WorkerRetrieveState`缓存keys、chunk范围、MemoryObj、host tensor、NPU指针和prepared source，后续decode步避免重复lookup和元数据构造。

### 7.4 vLLM-Ascend每层前向

`AscendSFAImpl.forward()`的核心顺序如下：

1. native分支先执行`fused_qkv_a_proj()`，再由`indexer_select_pre_process()`计算当前token的indexer key；此时尚未写group 1。
2. 必要的connector dense/index load wait完成后，`exec_kv()`计算当前token的`k_nope/k_pe`并写group 0。
3. `npu_scatter_nd_update_()`使用`indexer_slot_mapping`把当前indexer key写入group 1。
4. `indexer_select_post_process()`调用`npu_lightning_indexer`得到绝对`topk_indices`。
5. `_resolve_sparse_cached_tokens_by_request()`从LMCache connector metadata取得每请求`dsa_committed_end`。
6. `_update_dsa_split_boundary_in_place()`计算每个decode row的remap边界。decode-window开启时边界必须使用与LMCache保存相同的anchor lattice，再取`min(current_window_start, committed_end)`。
7. `prepare_sparse_indices()`完成三件事：

- frontier之前且被top-k选中的绝对token打包到`selected_tokens`。
- 为这些token生成scratch物理`target_slot_mapping`。
- 把SFA的top-k索引从绝对位置改写为scratch逻辑位置；resident tail仍保留绝对位置。

8. `wait_for_kv_layer_from_connector()`把selected token、目标槽位、计数和请求ID传给LMCache。
9. LMCache `wait_for_layer_load()`按请求ID把batch payload拆给对应的sparse retriever，同时按显式mode推进本层dense retriever。
10. LMCache-Ascend `AscendLMCacheEngine.retrieve_layer_head_token_wise()`取得当前层CPU/Mooncake MemoryObj。
11. LMCache-Ascend `batched_to_gpu_head_token_wise()`把selected token和目标槽位打包，解析CPU chunk NPU地址。
12. C++ `sparse_mla_dsa_batched_direct_kv_transfer_fast()`调用Ascend KV transfer kernel，从pinned host chunk直接scatter到NPU paged scratch。
13. `_execute_sparse_flash_attention_process()`调用`npu_sparse_flash_attention`。
14. `_submit_sfa_save_operations()`触发当前层的LMCache保存。

### 7.5 保存完成和latent释放

当前安全链路如下：

```text
per-layer store generator完成
        |
        v
LMCache wait_for_save()
        |
        +-- _mark_prefill_committed()
        +-- _mark_initial_sparse_release_ready()
        +-- _mark_decode_window_save_completed()
        |
        v
get_completed_decode_window_saves() -> KVConnectorOutput
        |
        v
vLLM Scheduler._update_from_kv_xfer_finished()
        |
        +-- connector.update_connector_output()
        |
        v
KVCacheManager.remove_saved_decode_window_blocks()
        |
        v
DSALatentManager.remove_saved_decode_window_blocks()
```

必须特别注意：当前`DSALatentManager.remove_skipped_blocks()`是no-op。计算进度或prompt结束本身不能证明LMCache已经持久化成功。真正的释放只由`completed_decode_window_saves`中的`committed_end`触发。

这条当前链路对已有单frontier流程有效，但它不是动态promotion所需的完整事务协议。`KVConnectorOutput.merge()`、worker output aggregator和`MultiConnector`都会对同一请求只保留最大frontier，无法证明completion属于当前route generation，也无法证明所有required rank达成一致。后文设计会把最终释放许可升级为typed permit。

`DSALatentManager.remove_saved_decode_window_blocks()`执行以下校验和动作：

1. 要求`committed_end > 0`。
2. 要求`committed_end % block_size == 0`。
3. 保留`[0, scratch_blocks)`。
4. 仅释放`[scratch_blocks, committed_end / block_size)`。
5. 把释放后的block table项替换为`null_block`，防止double free。

## 8. 为什么不能只增加一个简单if

### 8.1 进程级if无法处理混合batch

如果在`AscendSFAImpl.forward()`入口使用batch最大长度决定整批路径，会出现：

1. 长请求要求remap，但短请求的KV仍完整resident，二者top-k语义不同。
2. 把短请求也remap会产生无对应retriever的LMCache payload。
3. 把长请求也当resident会访问已经释放、在block table中变成`null_block`的latent位置。
4. MTP下一个请求有多行，row和request映射会进一步错位。

### 8.2 当前strict frontier lookup不认识“resident decode”

`get_lmcache_sparse_cached_tokens()`当前只接受：

1. `is_sparse_decode=True`的请求。
2. 或者`load_spec.can_load=True`的dense prefix请求。

一个短请求在decode阶段可能既不是sparse decode，也不需要dense prefix load。若只把`is_sparse_decode`关掉，它会从严格frontier lookup中消失，当前代码会报“active request没有proven frontier”，而不是自然走resident路径。

### 8.3 当前prefill保存完成会发布释放frontier

`_mark_prefill_committed()`当前不区分长短请求。仅修改decode的`is_sparse_decode`仍不够，短请求可能已经在prefill保存完成后被释放latent块，随后根本无法走resident路径。

### 8.4 动态越阈值需要数据迁移

短请求在threshold以下时没有释放历史latent。越过阈值后，必须先把当前完整历史保存到LMCache。若在保存前切换：

- selective retrieve可能miss。
- vLLM可能释放尚未持久化的块。
- native fallback也可能因块已释放而不可用。

因此动态切换本质上是一个带提交确认的数据迁移，不是布尔值翻转。

## 9. 目标和非目标

### 9.1 目标

1. 同一进程中逐请求选择resident或offloaded KV路径。
2. 支持一个batch内resident、promoting、offloaded和prefill请求共存。
3. 支持短prompt在生成后上下文增长并越过阈值。
4. 支持单机本地CPU/shared CPU后端。
5. 支持当前四机LMCache MooncakeStore PD部署。
6. 保证未收到持久化完成确认前不释放任何promotion覆盖的latent块。
7. 默认配置保持当前“所有请求均可进入特性路径”的行为。
8. 支持MTP1和当前MTP2。

### 9.2 非目标

1. 不在请求之间动态切换全局KV cache spec或重新创建block pool。
2. 不把模型的SFA算法切换成标准全量attention。
3. 不支持运行时修改环境变量。环境变量在进程启动时读取；“动态”指请求长度和请求状态动态变化。
4. 不在本文中设计外部P/D router协议。
5. 不承诺resident路径与完全未加载LMCache、未启用two-groups的基线服务具有完全相同的内存和时延。

## 10. 阈值配置设计

### 10.1 推荐配置名

LMCache YAML：

```yaml
dsa_offload_token_threshold: 8192
```

环境变量：

```bash
LMCACHE_DSA_OFFLOAD_TOKEN_THRESHOLD=8192
```

不建议使用名称中带`PROMPT`的变量，因为请求在decode过程中也能跨阈值。

### 10.2 语义

| 值 | 行为 |
|---:|---|
| `0` | 功能兼容当前“全部eligible”语义，所有请求从一开始都视为越过阈值；实际release仍要求`F>S` |
| `N > 0` | 当前已确定上下文长度达到`N`后，启动或继续promotion |
| `> max_model_len` | 所有正常请求保持resident，可作为滚动重启时的回滚配置 |
| 负数、非整数 | 启动失败，不能静默回退 |

判断使用大于等于：

```text
threshold_crossed = (T == 0) or (finalized_context_tokens >= T)
```

### 10.3 长度来源

`finalized_context_tokens`必须满足：

1. 包含prompt和已经接受的输出token。
2. 不包含padding。
3. 不包含未接受的MTP draft token。
4. 不包含仅为分配而存在的lookahead token。
5. 对decode使用调度开始前的`Request.num_computed_tokens`或等价的已提交token frontier。
6. 对prefill可以提前使用`prompt_len`判断“未来需要promotion”，但释放只能在最后一个prefill chunk计算和保存完成后发生。

### 10.4 实际可卸载frontier

设：

- `T`：配置阈值。
- `C`：当前已确定上下文token数。
- `A`：LMCache chunk size。当前代码已经要求`A % block_size == 0`。
- `F(C) = floor(C / A) * A`：可提交frontier。
- `S = (1 + num_speculative_tokens) * index_topk`：scratch容量。

安全进入offloaded路径的必要条件：

```text
threshold_crossed
and prefill_completed
and F(C) > S
and store_completed_for_all_required_layers_and_groups
```

当前LMCache存在两个相关但不同的值：初始external prefix lookup创建的`LoadSpec.dsa_committed_end`可以是任意非零chunk-aligned hit frontier，即使它小于scratch容量；cached-request sparse metadata随后才把`committed_end <= dsa_scratch_capacity`钳制为0。因此不能仅以“frontier非零”推断请求已经`OFFLOADED`。状态转换必须同时要求经过验证的permit且`committed_end > dsa_scratch_capacity`。严格使用`>`而不是`>=`，保证scratch之后至少有可释放内容。

以当前`K=2048`、MTP2、chunk 256为例：

```text
S = 2 * 2048 = 4096
第一个可产生内存收益的frontier = 4352
```

即使用户把阈值配置为2048，实际offload也要等到安全frontier超过4096。

### 10.5 启动校验

启用动态阈值时应fail fast校验：

1. `enable_sparse_attention=true`、`use_layerwise=true`、`dsa_two_groups=true`。
2. vLLM-Ascend具备unbundle、two-groups和shrink stage 2能力。
3. `index_topk > 0`且`index_topk % block_size == 0`。
4. `chunk_size % block_size == 0`。
5. decode-window大于0时为chunk整数倍，并且实现了共享anchor；未实现时只允许`window_size == chunk_size`。
6. 允许decode期间动态promotion的节点必须具备写权限，不能是纯`kv_consumer`。
7. 明确配置authoritative storage rank；per-rank保存则列出required store rank集合。另行从executor拓扑确定每个request的required load rank集合。
8. staged graph capability缺失可以回退native，但不能影响offloaded row正确性。

## 11. 逐请求状态机

### 11.1 状态定义

| 状态 | latent驻留 | 可执行promotion保存 | 可发布释放 | decode remap/selective load |
|---|---|---|---|---|
| `RESIDENT` | 完整resident | 越阈值后可开始 | 否 | 否 |
| `PROMOTING` | 完整resident | 是，最多一个inflight frontier | 否 | 否 |
| `OFFLOADED` | scratch + 未提交tail | decode-window继续保存 | 是 | 是 |

### 11.2 状态转换

```text
            +----------+  threshold crossed  +------------+
new ------> | RESIDENT | ------------------> | PROMOTING  |
            +----------+                     +------------+
                                                    |  ^
                    save failed/no ack, keep KV     |  |
                    resident and retry              +--+
                                                    |
                                                    | all required data persisted
                                                    | typed evidence validated
                                                    | release permit issued
                                                    v
                                             +------------+
                                             | OFFLOADED  |
                                             +------------+
                                                    |
                                                    | request finish/abort
                                                    v
                                                cleanup
```

不存在`OFFLOADED -> RESIDENT`的普通运行时转换，因为历史latent块已经释放。发生严重retrieve错误时应走请求preemption、重新分配并从LMCache恢复或显式recompute，而不是直接把该行当resident。

### 11.3 状态权威位置

推荐在LMCache scheduler侧的`RequestTracker`增加：

```python
dsa_offload_state: Literal["resident", "promoting", "offloaded"]
dsa_route_generation: int
dsa_promotion_frontier: int | None
dsa_promotion_inflight_end: int | None
```

`dsa_route_generation`是每次promotion/window save或PD initial load使用的单调epoch。进入`PROMOTING`、开始新重试或发生preemption/block-table重建时先递增，绝不因request ID复用或frontier相同而重置。worker metadata和typed evidence都携带该值。

原因：

1. LMCache已经持有token、保存进度、load spec和decode-window committed frontier。
2. `build_connector_meta()`是scheduler到worker的既有逐步元数据通道。
3. `update_connector_output()`正好在vLLM释放块前消费worker完成事件。
4. 如果vLLM和vLLM-Ascend各自重新计算阈值，容易因token计数时点不同产生分歧。

### 11.4 独立的路由元数据

不要用`ReqMeta`是否存在来推断resident状态。resident decode在`save_decode_cache=false`且无load时可能根本不生成I/O `ReqMeta`。

建议在`LMCacheConnectorMetadata`中增加与I/O请求正交的路由表：

```python
@dataclass(frozen=True)
class DSAOffloadRouteMeta:
    state: str
    committed_end: int
    generation: int
    window_anchor: int

@dataclass
class LMCacheConnectorMetadata(KVConnectorMetadata):
    requests: list[ReqMeta]
    dsa_offload_routes: dict[str, DSAOffloadRouteMeta]
```

每个本步active request都必须出现在`dsa_offload_routes`中，即使它没有任何LMCache load/save操作。

`ReqMeta.is_sparse_decode`继续只表示“本步需要创建LMCache sparse retriever”，并且仅在`state == OFFLOADED`时为真。

## 12. 提交流程和释放不变量

### 12.1 promotion frontier选择

定义：

```text
Q = floor(prompt_len / chunk_size) * chunk_size  # window anchor
```

动态越阈值时：

```text
window_size == 0:
    candidate = floor(finalized_context_tokens / chunk_size) * chunk_size

window_size > 0:
    candidate = Q + floor((finalized_context_tokens - Q) / window_size) * window_size
```

保存、commit、release和SFA remap必须使用同一个`Q`。当前LMCache以`Q`为decode-window anchor，但vLLM-Ascend的native/staged remap使用零点对齐的`floor(position / window_size) * window_size`。当`window_size > chunk_size`且`Q % window_size != 0`时两条lattice会分歧，可能释放SFA仍认为resident的token。实现必须把`window_anchor`放入route metadata，并使用：

```text
current_window_start = Q + floor((current_position - Q) / window_size) * window_size
```

如果第一版不修改两套remap实现，则必须启动时强制`window_size == chunk_size`。当前部署的256/256恰好满足，但不能把它当作一般正确性证明。

### 12.2 promotion保存范围

第一版推荐幂等地保证`[0, candidate)`完整存在于LMCache，而不是只相信`RequestTracker.num_saved_tokens`的乐观值。原因是当前`num_saved_tokens`在实际store完成前会乐观推进。

实现可采用：

1. 新增`ReqMeta.from_dsa_promotion_save()`。
2. 保存完整`token_ids[:candidate]`，或者只跳过经过lookup/完成确认的连续前缀。
3. 生成完整latent slot mapping；two-groups下同时生成indexer slot mapping。
4. 增加`is_dsa_promotion_save=True`和`promotion_frontier=candidate`。
5. 使用现有layerwise store generator完成逐层保存。

完整重存更保守，promotion只发生一次，适合第一版保证正确性。后续可用“已确认保存frontier”优化增量保存。

### 12.3 worker完成条件

只有同时满足以下条件才能上报promotion完成：

1. 所有本地模型层的group 0 store generator完成。
2. 配置要求group 1时，group 1也完成。
3. Ascend `_finish_save_batch()`已经执行`wait_for_pending_sync_stores()`，Mooncake或本地存储后端达到可读边界。
4. frontier与chunk、vLLM block对齐。
5. frontier不超过请求已确定token数。
6. 请求未abort、未preempt、route generation未变化。
7. 当前worker是配置指定的权威reporter，或所有required storage rank均完成同一个kind、generation和frontier。

当前通用LMCache在`_wait_for_save_impl()`内部调用`_mark_prefill_committed()`和`_mark_initial_sparse_release_ready()`，而Ascend的远端store fence发生在外层`_finish_save_batch()`。promotion不能沿用这个提前发布顺序。`_wait_for_save_impl()`只能把成功候选暂存在`save_context`；`_finish_save_batch()`成功返回后才能发布。任何异常都必须清空本步候选。

### 12.4 Typed commit evidence和release permit

现有标量map不能区分旧generation和新generation。即使scheduler比较`promotion_inflight_end`，一个旧generation、相同frontier的晚到completion仍可能错误释放新block table。因此需要typed记录：

```python
@dataclass(frozen=True)
class DSACommitEvidence:
    req_id: str
    kind: Literal[
        "initial_prefill_store",
        "initial_dense_load",
        "promotion_store",
        "decode_window_store",
    ]
    frontier: int
    generation: int
    reporter_rank: int
    status: Literal["succeeded", "failed"]
    error_code: str | None = None

@dataclass(frozen=True)
class DSAReleasePermit:
    req_id: str
    kind: str
    frontier: int
    generation: int
```

传输和仲裁流程：

1. 对三种store kind，worker只在backend fence之后产生`DSACommitEvidence`。
2. 对`initial_dense_load`，worker必须完成所有required latent/indexer group和所有层的dense retriever，校验实际ret mask覆盖预期token，且没有对应request的`invalid_block_ids`，然后才产生success evidence。
3. worker output aggregation保留每个reporter的typed记录，禁止按frontier取`max`。
4. `MultiConnector`必须指定唯一DSA release owner；若多个connector报告，记录必须完全一致，禁止按最大值合并。
5. vLLM scheduler先处理`invalid_block_ids`。任何受影响request的`initial_dense_load` evidence必须作废，并通知LMCache使该generation失效，然后才能进行permit仲裁。
6. LMCache scheduler侧检查request存在、kind、generation、inflight frontier、alignment、状态和required-rank集合。
7. 对store kind，`save_only_first_rank=true`时只接受配置指定的权威storage rank；per-rank存储时要求所有required store rank对同一记录达成一致。
8. 对`initial_dense_load`，必须等待当前request所在executor group的所有required load rank成功。任何rank failure、缺失、invalid block或超时都否决permit，不能套用`save_only_first_rank`。
9. 校验成功后生成一个`DSAReleasePermit`。
10. vLLM scheduler只消费validated permit，不直接消费raw worker evidence。
11. `status=failed`或超时更新retry/backoff，不生成permit。

promotion permit处理顺序：

1. 校验permit与当前tracker generation完全相等。
2. 更新`decode_window_save_committed_end`。
3. 设置`dsa_offload_state=OFFLOADED`。
4. 清空promotion inflight和deadline字段。
5. vLLM使用同一permit释放`[scratch, frontier)`。
6. 完成转换后再递增下一次操作使用的generation，或为每次操作分配不可复用的单调operation ID；不能先递增后再用旧ID校验。

建议在`KVConnectorOutput`新增typed evidence列表，并让`connector.update_connector_output()`在scheduler完成invalid-block过滤后返回validated permit map。`KVConnectorOutput.merge()`、`KVOutputAggregator`、`MultiConnector`和`Scheduler._update_from_kv_xfer_finished()`必须同步升级。已有`completed_decode_window_saves`可在迁移期只服务旧路径，但promotion和PD initial load绝不能写入该标量map。

### 12.5 失败、超时和重试

`RequestTracker`还需要：

```python
dsa_promotion_started_at: float | None
dsa_promotion_deadline: float | None
dsa_promotion_retry_count: int
```

Ascend当前`_handle_save_request_error()`会记录异常并跳过该request。promotion分支必须同时产生typed failure结果，或者由scheduler deadline发现无结果。处理原则：

1. 单请求store失败不得被误记为成功。
2. `_finish_save_batch()`失败时，本batch所有尚未fence的成功候选作废。
3. 能隔离失败时，本轮模型前向继续，request保持`PROMOTING`和完整resident KV。
4. 不能隔离backend错误时，可以明确失败或preempt请求，但仍不能发布release permit。
5. 超时后关闭storer、递增operation generation并按上限重试。

### 12.6 必须保持的安全不变量

```text
I1: RESIDENT或PROMOTING请求绝不发布可释放frontier。
I2: OFFLOADED请求的committed_end单调不减。
I3: committed_end <= finalized_context_tokens。
I4: committed_end % lmcache_chunk_size == 0。
I5: lmcache_chunk_size % vllm_block_size == 0。
I6: released range始终从scratch_blocks开始。
I7: selective-load的每个源token严格小于worker实际可读frontier，frontier是exclusive end。
I8: 任一offloaded行缺少route/frontier/retriever时fail closed，不能dense fallback。
I9: route generation不匹配的worker完成事件必须丢弃。
I10: raw completion/evidence不能直接触发vLLM释放，必须先生成typed validated permit。
I11: store permit满足唯一权威storage rank或required store quorum；initial-load permit满足全required load rank quorum，禁止max(frontier)仲裁。
I12: decode-window save、commit和remap共享同一个window anchor。
```

## 13. 各场景详细流程

### 13.1 长prompt，初始即超过阈值

1. 新请求到达，`prompt_len >= T`，tracker记录promotion意图。
2. chunked prefill期间仍保持完整NPU latent，不能中途释放，因为当前remap只处理decode row。
3. 每个prefill chunk继续按现有layerwise路径保存。
4. 最后一个prefill chunk完成且Ascend backend fence通过后，权威rank或rank quorum发布typed store evidence。
5. scheduler验证generation并生成release permit，再把状态切到`OFFLOADED`，vLLM释放`[scratch, committed_end)`。
6. 首个decode step使用per-request remap和LMCache selective load。

### 13.2 短prompt，整个请求都没有跨阈值

1. tracker保持`RESIDENT`。
2. Prefill可以按普通LMCache策略保存，保证PD传输和prefix hit；但不得把保存完成解释为DSA释放许可。
3. Decode不创建sparse retriever。
4. vLLM-Ascend不执行scratch remap，不调用selected-token load。
5. top-k保持绝对位置，从完整resident latent cache读取。
6. 请求完成时统一释放所有group 0和group 1块。

这一方案优先保证PD正确性，因此不强制短请求跳过prefill LMCache保存。单机若要进一步减少短请求保存开销，可以后续增加“是否需要远端传输/普通prefix cache”的独立策略，不能混入offload阈值语义。

### 13.3 短prompt在decode过程中跨阈值

1. scheduler在某步开始时观察到已确定上下文`C >= T`。
2. 状态从`RESIDENT`变为`PROMOTING`，选择合法`candidate`。
3. 本步attention仍走resident路径，所有历史latent仍在NPU。
4. 通过promotion `ReqMeta`逐层保存`[0, candidate)`。
5. promotion save callback独立于decode-window开关；即使window size为0也必须执行。保存可与当前前向重叠，但在确认前不能释放。
6. backend fence完成后worker上报typed store evidence。
7. scheduler完成generation和rank仲裁，生成permit，原子地切到`OFFLOADED`并释放块。
8. 下一次调度开始使用sparse retrieve。

如果保存失败或后端暂时不可用，请求保持`PROMOTING`并继续使用完整resident KV；不得发布success permit。preemption会结束当前generation，恢复流程再根据经过验证的LMCache frontier创建新的`RESIDENT`或`OFFLOADED`状态。

### 13.4 decode-window持续推进

请求进入`OFFLOADED`后继续使用现有window机制：

1. 新生成token先保留在resident tail。
2. tail跨过完整window后创建window save metadata。
3. 保存完成后推进`committed_end`。
4. vLLM释放新覆盖的latent blocks。
5. remap使用route metadata中的`window_anchor`计算`current_window_start`，再取`min(current_window_start, committed_end)`，避免读取未提交window。

### 13.5 单batch混合长短请求

假设batch含：

| 请求 | 状态 | frontier | 行为 |
|---|---|---:|---|
| A | `RESIDENT` | 0 | 绝对top-k，完整paged latent |
| B | `PROMOTING` | 0 | 绝对top-k，同时执行保存 |
| C | `OFFLOADED` | 8192 | frontier前remap到scratch |
| D | Prefill | 0 | 原生prefill路径 |

正确实现必须逐行保留上述差异，不能按batch最大长度统一选择。

## 14. 混合batch元数据和算法设计

### 14.1 新增逐请求和逐行mask

`AscendSFAMetadataBuilder.build()`从connector route table构建：

```text
offloaded_request_mask[num_reqs]
offloaded_row_mask[num_input_tokens]
row_to_offloaded_request[num_input_tokens]  # resident/prefill为-1
compact_to_native_request[num_offloaded_reqs]
offloaded_request_ids[num_offloaded_reqs]
dense_load_request_ids[num_dense_load_reqs]
```

MTP2时，同一请求的两行都映射到同一个compact offloaded request index。`compact_to_native_request`保存该compact index对应的原始batch request row。

### 14.2 split boundary

| 行类型 | split boundary |
|---|---:|
| resident decode | 0 |
| promoting decode | 0 |
| offloaded decode | 该请求`committed_end`或decode-window边界 |
| prefill/padding | 0 |

boundary为0时`prepare_sparse_indices()`必须保持原绝对top-k不变，且selected count为0。

### 14.3 payload压缩

当前工作区按`max_num_reqs`预分配，可继续复用，但active view只暴露offloaded请求：

```text
selected_tokens[num_offloaded_reqs, scratch_capacity]
selected_counts[num_offloaded_reqs, ...]
target_slots[num_offloaded_reqs, scratch_capacity]
request_ids[num_offloaded_reqs]
```

`prepare_sparse_indices`的C++/NPU staged实现需要同时接受`row_to_offloaded_request`和`compact_to_native_request`。当前kernel把`req`直接当作`request_block_table`行号；仅压缩request index会让原始request 2错误使用request 0的scratch block。生成target slot时必须执行：

```text
compact_req = row_to_offloaded_request[row]
native_req = compact_to_native_request[compact_req]
physical_block = full_request_block_table[native_req, logical_scratch_block]
```

也可以在builder-owned稳定buffer中预先形成compact block table。无论采用哪种方式，SFA本身仍使用完整native-order block table，只有selected payload和target-slot生成使用compact视图。

对`row_to_offloaded_request == -1`的row：

1. 不写selected union。
2. 不改写top-k。
3. 不占LMCache payload row。

这比把resident请求伪装成`sparse decode + count 0`更清晰，也避免创建无意义retriever。

### 14.4 native和staged graph路由

| batch条件 | 路由 |
|---|---|
| 所有有效decode请求均为`OFFLOADED`，frontier合法，shape满足capture | staged SFA graph |
| resident/promoting与offloaded混合 | native/eager mixed remap |
| 全部resident/promoting且无dense prefix load | native，不构建sparse payload，也不等待sparse retriever |
| offloaded请求缺少frontier或retriever | fatal或recompute，不能resident fallback |
| dense prefix load和sparse load混合 | 当前已有`MIXED_CONNECTOR_LOAD -> SAFE_NATIVE`，继续保留 |

这里的`SAFE_NATIVE`表示退出staged graph，进入支持逐行remap的native实现，不表示把offloaded请求当成全resident。

### 14.5 layerwise request ID对齐

LMCache `wait_for_layer_load()`已经支持用`request_ids`将selected rows映射到对应sparse retriever。新payload只传offloaded request IDs，并保持：

```text
selected_tokens row
selected_counts row
target_slot_mapping row
request_ids row
```

四者严格同序。不得依赖`metadata.requests`和model runner batch恰好同序。

### 14.6 Dense prefix和sparse retriever必须独立推进

当前SFA在batch含任意decode row时跳过前置普通`wait_for_kv_layer_from_connector(layer_name)`，目的是避免sparse generator被推进两次。后续只有构建了sparse payload才会再次wait。因此“dense prefix load + resident decode、但没有offloaded row”的batch会既跳过前置wait，又没有后置sparse wait，dense KV可能在attention前未加载完成。

新接口必须显式区分request和group mode，例如：

```python
wait_for_layer_load(
    layer_name,
    dense_request_ids=dense_load_request_ids,
    sparse_request_ids=offloaded_request_ids,
    selected_tokens=...,
)
```

每个layer/group中：

1. dense indexer retriever必须在indexer top-k读取历史group 1之前推进。
2. dense latent retriever必须在SFA读取group 0之前推进。
3. sparse latent retriever只在top-k和remap完成后接收selected payload。
4. 每个retriever每层、每group恰好推进一次。
5. 全resident shortcut的前提还包括“本层没有任何dense load”。

## 15. 四仓修改设计

### 15.1 LMCache：状态和提交的权威实现

主要文件：

- `lmcache/v1/config.py`
- `lmcache/integration/vllm/vllm_v1_adapter.py`
- `lmcache/integration/vllm/lmcache_connector_v1.py`

建议修改：

1. 在`_CONFIG_DEFINITIONS`增加`dsa_offload_token_threshold`，默认0，整数转换，校验非负。
2. `RequestTracker`增加route state、generation和promotion frontier字段。
3. `LMCacheConnectorMetadata`增加`dsa_offload_routes`。
4. `build_connector_meta()`为每个active request发布显式route snapshot。
5. 把当前`is_sparse_decode`条件改为`tracker.dsa_offload_state == OFFLOADED`。
6. `_mark_prefill_committed()`只生成本步候选，不直接发布；仅对已达到阈值、正在promotion或兼容模式请求创建store evidence candidate。
7. `_should_decode_window_save()`仅对`OFFLOADED`请求返回true；`PROMOTING`使用独立promotion save。
8. 增加`ReqMeta.from_dsa_promotion_save()`和`is_dsa_promotion_save`。
9. `wait_for_save()`在所有required group完成后仍只保留候选，等待Ascend `_finish_save_batch()` backend fence。
10. backend fence成功后由权威rank产生typed store evidence；失败时产生failure或依靠deadline，不保留任何成功候选。
11. `update_connector_output()`对kind、generation、frontier和required rank做仲裁并返回validated permit。
12. promotion permit成功后更新state，再让vLLM消费同一permit释放。
13. promotion失败、abort、preemption或超时时关闭storer、清理inflight并递增operation generation，不发布permit。
14. route从resident切到offloaded时使worker sparse source缓存按generation失效或重建。
15. `wait_for_layer_load()`接受显式dense/sparse request过滤和KV group mode，避免mixed batch漏推进或双推进retriever。
16. PD full-hit请求在initial dense load期间保持`PROMOTING`；只有所有dense retriever成功后才形成`initial_dense_load` evidence，不能用没有实际store工作的`_mark_prefill_committed()`代替。

### 15.2 vLLM-Ascend：逐请求、逐row执行路径

主要文件：

- `vllm_ascend/attention/utils.py`
- `vllm_ascend/attention/sfa_v1.py`
- `vllm_ascend/worker/model_runner_v1.py`
- `vllm_ascend/utils.py`
- `csrc/kernels/prepare_sparse_indices_staged.cpp`

建议修改：

1. 新增connector route读取helper，返回active request同序的state和frontier，而不是只返回frontier list。
2. `AscendSFAMetadata`增加request mask、row mask、`row_to_offloaded_request`和`compact_to_native_request`。
3. `AscendSFAMetadataBuilder.build()`根据route table构建固定地址的预分配视图。
4. `_resolve_sparse_cached_tokens_by_request()`只查询offloaded请求，resident/promoting填0。
5. `need_sparse_lmcache_payload`改为“本batch至少有一个offloaded decode row”，不能只看connector capability。
6. `prepare_sparse_indices()`增加compact offloaded request映射，并用compact-to-native映射访问完整block table；resident row保持原索引。
7. `decode_request_ids_compact`只包含offloaded请求。
8. staged graph local route要求所有decode请求都是offloaded；混合route退出到native。
9. 当全部resident且不存在dense prefix load时，跳过frontier lookup、remap、payload构建和LMCache sparse wait。
10. 为dense prefix和sparse request增加显式request/group wait mode，保证mixed batch中每个retriever每层恰好推进一次。
11. native和staged remap使用route metadata中的同一个`window_anchor`。
12. promotion metadata存在时，即使`LMCACHE_DECODE_WINDOW_SAVE_WINDOW_SIZE=0`也必须执行decode save callback；当前`_skip_decode_save`和`submit_cross_layer_save()`条件需要放行promotion。
13. 当任一offloaded row元数据缺失时fail closed。

vLLM-Ascend不直接读取阈值环境变量。它只消费LMCache发布的逐请求状态，避免scheduler和worker对token长度产生不同理解。

### 15.3 vLLM：typed permit传输、仲裁和释放

主要文件：

- `vllm/v1/core/sched/scheduler.py`
- `vllm/v1/core/single_type_kv_cache_manager.py`
- `vllm/v1/core/kv_cache_coordinator.py`
- `vllm/v1/outputs.py`
- `vllm/distributed/kv_transfer/kv_connector/utils.py`
- `vllm/distributed/kv_transfer/kv_connector/v1/multi_connector.py`

vLLM仍无需解析阈值或维护第二份route state，但必须升级completion协议。现有释放manager继续满足：

1. `remove_skipped_blocks()`不释放DSA latent。
2. 只有connector completion触发`remove_saved_decode_window_blocks()`。
3. `DSALatentManager`保留scratch并校验block alignment。

必须修改：

1. `KVConnectorOutput`增加typed `DSACommitEvidence`集合，保留kind、generation、reporter和status。
2. `KVConnectorOutput.merge()`与`KVOutputAggregator`保留所有reporter记录，分别计算required store ranks和当前request executor group的required load ranks，禁止按frontier取最大值。
3. `MultiConnector`指定唯一DSA release owner，或只接受完全一致的重复记录。
4. scheduler先处理invalid blocks并使受影响load generation失效，再调用connector仲裁raw evidence，取得`DSAReleasePermit`，最后调用`remove_saved_decode_window_blocks()`。
5. vLLM release日志记录kind、generation、frontier和仲裁模式。
6. 增加resident/promoting无permit不释放、mixed request、stale generation、rank缺失、重复report、未对齐和倒退frontier测试。

### 15.4 LMCache-Ascend：消费compact payload

主要文件：

- `lmcache_ascend/v1/cache_engine.py`
- `lmcache_ascend/v1/npu_connector/npu_connectors.py`
- `csrc/mem_kernels.cpp`

现有direct sparse kernel已经接受selected token、target slots和selected counts，核心C++数据搬运不需要理解阈值。

建议修改：

1. 明确允许一个batch只有部分请求创建sparse retriever。
2. 校验compact payload的request IDs、row数、selected counts和target slots一致。
3. 空offloaded集合不创建generator、不启动load stream、不调用kernel。
4. 某个offloaded请求selected count为0时允许跳过该次kernel，但不能把其他请求row错配给它。
5. route generation变化时清理或重建`PreparedSparseSource`和指针缓存。
6. `_finish_save_batch()`成功后才允许LMCache发布promotion success；backend异常必须使本步provisional candidate作废。
7. promotion错误需要映射为typed failure或可靠地触发scheduler deadline，不能只记录日志后被当作成功。
8. 增加resident/offloaded mixed payload的Python和NPU kernel边界测试。
9. dense cold-load路径汇总每层、每group ret mask，只在完整覆盖后产生`initial_dense_load` success evidence。

不建议把阈值判断下沉到LMCache-Ascend或C++ kernel。到达该层的数据应该已经是纯offloaded compact payload。

## 16. 单机部署设计

在`deploy_1node/run_1node_8npu_glm51_feature.sh`增加：

```bash
LMCACHE_DSA_OFFLOAD_TOKEN_THRESHOLD=8192 \
```

其他DSA能力开关必须继续保持：

```bash
LMCACHE_ENABLE_SPARSE_ATTENTION=true
LMCACHE_USE_LAYERWISE=true
LMCACHE_DSA_TWO_GROUPS=true
VLLM_ASCEND_DSA_UNBUNDLE=1
VLLM_ASCEND_DSA_TWO_GROUPS=1
VLLM_ASCEND_DSA_SHRINK_LATENT=2
```

推荐启动时打印：

```text
dsa_offload_threshold=8192
index_topk=2048
mtp_rows=2
scratch_capacity=4096
chunk_size=256
first_safe_frontier=4352
```

## 17. 四机PD部署设计

四个YAML均增加相同值：

```yaml
dsa_offload_token_threshold: 8192
```

需要修改的文件：

- `deploy_4node_pd_feature/174_prefiller_lmcache_config.yaml`
- `deploy_4node_pd_feature/55_prefiller_lmcache_config.yaml`
- `deploy_4node_pd_feature/81_decoder_lmcache_config.yaml`
- `deploy_4node_pd_feature/46_decoder_lmcache_config.yaml`

部署要求：

1. 四台机器阈值必须一致。
2. 四台机器的`chunk_size`、block size、top-k和MTP行数必须一致。
3. Prefiller和Decoder均要保留可写角色，才能支持Decoder侧动态promotion。当前`kv_both`符合要求。
4. 对短请求，Prefiller仍保存可供PD传输的完整dense prefix；Decoder完整加载并保持resident。
5. 对长请求，当前实现的Decoder cold start仍会为external prefix hit分配完整latent block table并执行一次完整dense load；只有dense load和初始remote frontier验证完成后才能生成permit并释放，然后进入offloaded路径。
6. 因此本方案暂时不能接纳“完整prefix在Decoder HBM中一次也放不下”的cold request。若要消除该峰值，需要另行设计null-placeholder分配和prefill/recalc-last row的selective remap。
7. 对Decoder运行中跨阈值的请求，由Decoder将当前frontier保存到同一MooncakeStore，完成后本地释放。
8. 当前YAML使用`extra_config.save_only_first_rank: true`。相应worker可作为store evidence的唯一authoritative reporter；若改为per-rank保存，则启用required store quorum。该配置不适用于`initial_dense_load`，后者始终要求所有拥有Decoder KV的TP/PP load rank成功。
9. 节点YAML必须实际部署到脚本引用的`/workspace/sqh/lmcache_mooncake_config.yaml`。

建议启动时记录配置fingerprint。router或运维检查应拒绝把请求从阈值、chunk或模型配置不同的Prefiller转给Decoder。

## 18. PD时序

### 18.1 长prompt

```text
Client/Router       Prefiller          MooncakeStore         Decoder
     |                  |                    |                  |
     | prompt           |                    |                  |
     |----------------->|                    |                  |
     |                  | prefill + store    |                  |
     |                  |------------------->|                  |
     |                  | store complete     |                  |
     |                  |<-------------------|                  |
     |                  | ready/route info   |                  |
     |<-----------------|                    |                  |
     | handoff ------------------------------------------------>|
     |                  |                    |<---- lookup ------|
     |                  |                    |---- dense KV ---->| full prefix resident
     |                  |                    |                  | validate typed initial permit
     |                  |                    |                  | release committed latent
     |                  |                    |<-- selected IDs --|
     |                  |                    |-- selected KV --->|
```

Decoder不能把Mooncake lookup hit本身当作release permit。它在initial dense load期间保持`PROMOTING`，worker汇总所有required layer/group的load结果并产生`initial_dense_load` evidence。vLLM先处理`invalid_block_ids`：如果该请求任一block加载失败，必须取消该generation并走现有recompute/error路径；只有无invalid block且evidence仲裁成功时才释放。

### 18.2 短prompt后动态跨阈值

```text
Decoder RESIDENT
     |
     | finalized context reaches T
     v
Decoder PROMOTING -- full-prefix/window save --> MooncakeStore
     |                                               |
     |<--------------- completion ------------------|
     v
Scheduler state OFFLOADED + vLLM release
     |
     v
Next decode step uses selective load
```

## 19. Preemption、失败和并发处理

### 19.1 promotion期间preemption

1. 取消或关闭promotion storer。
2. 聚合层保留typed generation；丢弃generation不匹配的晚到completion，不能只比较相同frontier。
3. 不释放旧block table中的latent。
4. 新block table建立后，若LMCache已经有经过lookup确认的连续frontier，可直接恢复`OFFLOADED`；否则回到`RESIDENT`并重新promotion。

### 19.2 OFFLOADED请求preemption

不能简单回退native resident，因为旧latent已释放。恢复时必须：

1. 重新分配block table。
2. 恢复必要indexer KV和resident tail。
3. 从LMCache重新建立worker sparse source。
4. 只有`dsa_committed_end > scratch_capacity`且远端数据可读时恢复`OFFLOADED`。

### 19.3 保存失败

保存异常时：

1. 不发布success permit；能隔离时上报typed failure。
2. 清理inflight字段。
3. 保持`PROMOTING`并继续保留完整latent；只有preemption后的新generation可以重新初始化为`RESIDENT`。
4. 使用有上限的重试或等待下一合法frontier再试。
5. 记录失败原因和后端位置。

### 19.4 retrieve失败

resident请求可以继续使用本地KV。offloaded请求不能无条件native fallback，应触发当前invalid-block/preemption/recompute恢复机制或明确失败请求。

### 19.5 重复和乱序completion

处理规则：

1. 所有raw completion先经过typed校验，任何一条都不能直接释放。
2. 小于已提交frontier的completion忽略并告警。
3. 同kind、generation、frontier和reporter的重复completion幂等去重，不重复释放。
4. 大于inflight frontier的completion视为协议错误。
5. generation不匹配的completion忽略。
6. store authority缺失、required store quorum不完整或required load quorum不完整时不生成permit。
7. request已完成或不存在时只做清理，不访问block table。

## 20. 收益和代价分析

### 20.1 NPU内存收益

设：

- `H_latent=576`
- `H_index=128`
- `D`为每元素字节数。
- `L`为本rank持有的相关层数。
- `C`为当前上下文长度。
- `F`为已提交frontier。
- `S`为scratch容量。

忽略block rounding时，offload释放的latent内存近似为：

```text
released_bytes ~= max(F - S, 0) * H_latent * D * L
```

indexer内存仍近似为：

```text
indexer_bytes ~= C * H_index * D * L
```

因此上下文越长，`F-S`越大，收益越明显。短上下文小于或接近scratch容量时几乎没有可释放空间。

### 20.2 Decode传输代价

每层、每decode row的最坏选择性传输近似为：

```text
transfer_bytes <= selected_offloaded_tokens * H_latent * D
```

最坏`selected_offloaded_tokens`接近`K`。MTP2、batch和层数会线性放大关键路径传输。实际值取决于top-k中有多少位置落在offloaded frontier之前。

### 20.3 长请求收益

1. 释放大量prompt latent，显著提高可容纳并发请求数。
2. shared bundle allocator可把释放容量重新供latent或indexer使用。
3. Mooncake/CPU存储容量远大于NPU HBM，可支撑超长上下文。
4. 代价是每层decode的selective load、同步、remap和host到NPU带宽。

### 20.4 短请求收益

保持resident后可避免：

1. 每层LMCache sparse retriever推进。
2. selected-token payload构建。
3. scratch target slot构建。
4. CPU/Mooncake到NPU的selective H2D。
5. compute stream等待load stream。

短请求仍承担two-groups、indexer计算、scratch保护语义以及按最大batch预分配的metadata工作区成本，但不会因为`scratch_capacity`而额外分配超过实际上下文所需的请求KV blocks。PD下还需要一次完整prefix传输。因此该路径是“feature进程内低开销路径”，不是完全未启用特性的基线。

### 20.5 阈值选择

阈值需要通过真实负载benchmark确定，至少考虑：

1. `S`和chunk alignment形成的最小有收益frontier。
2. NPU HBM压力和目标并发。
3. CPU或Mooncake读取带宽。
4. TPOT和P99要求。
5. top-k历史位置分布。
6. MTP行数。

当前配置下可从8192或更高值做canary，而不是把阈值设在2048附近。最终值应基于“增加的并发收益”是否超过“每层加载带来的TPOT损失”。

## 21. 适用和不适用场景

### 21.1 适用

1. 具有MLA latent和DSA/lightning indexer的模型。
2. 长上下文和高decode并发。
3. NPU HBM是主要瓶颈。
4. 本地CPU或远端Mooncake容量和带宽充足。
5. 可以接受长请求一定TPOT增加以换取容量。

### 21.2 不适用或收益有限

1. 上下文普遍短于scratch或阈值。
2. 非MLA、没有indexer top-k的模型。
3. 极端低时延、单请求场景。
4. host到NPU链路已饱和。
5. 不具备可靠持久化完成语义的远端后端。
6. 必须启用vLLM prefix caching的部署；当前two-groups明确要求`--no-enable-prefix-caching`。

## 22. 测试设计

### 22.1 LMCache单元测试

建议扩展`tests/v1/test_scheduler_worker_sparse_metadata.py`和相关save测试：

| 用例 | 预期 |
|---|---|
| threshold默认0 | 所有请求threshold crossed；`F<=S`时不释放且允许跳过无收益sparse machinery |
| threshold非整数或负数 | 启动失败 |
| `C=T-1` | `RESIDENT` |
| `C=T`但`F<=S` | 不释放 |
| `C=T`且`F>S` | `PROMOTING` |
| promotion所有group和backend fence完成 | 发布一次typed evidence，仲裁permit后转`OFFLOADED` |
| 任一层/group/backend fence失败 | failure或timeout，绝不发布success permit |
| 重复typed evidence | 幂等，不重复推进 |
| stale generation completion | 忽略 |
| 相同frontier但旧generation | 忽略，证明不能只比较frontier |
| store kind且`save_only_first_rank=true`时由非权威rank报告 | 拒绝 |
| per-rank模式缺少一个required rank | 不生成permit |
| resident prefill保存完成 | 不发布DSA release permit |
| resident decode window跨界 | 不创建普通window save |
| offloaded decode window跨界 | 保持现有推进 |
| window 512、chunk 256、anchor 256 | save/remap使用同一anchor lattice |
| window size为0的动态promotion | 仍执行promotion save callback |
| promotion中preempt | 清理inflight且不释放 |
| PD dense prefix hit且短于阈值 | dense load、route resident |
| PD prefix hit且超过阈值 | 初始dense load期间为`PROMOTING`，typed permit后转`OFFLOADED` |
| PD initial dense load任一group/layer短读 | `initial_dense_load` failure，无permit、无release |
| initial load evidence与`invalid_block_ids`同step到达 | 先取消generation，evidence不能生成permit |
| storage rank 0 load成功、另一Decoder load rank失败或缺失 | 全load quorum否决permit，即使`save_only_first_rank=true` |

### 22.2 vLLM单元测试

建议扩展：

- `tests/v1/core/test_single_type_kv_cache_manager.py`
- `tests/v1/core/test_scheduler.py`
- `tests/v1/worker/test_kv_connector_lifecycle.py`

覆盖：

1. 没有validated permit时resident和promoting block table不变。
2. permit只释放指定request。
3. scratch blocks永不释放。
4. 未对齐、小于等于0、倒退frontier处理。
5. unknown/finished request completion处理。
6. MTP2 scratch容量。
7. worker aggregation不丢失kind、generation和reporter，且不使用`max(frontier)`。
8. `MultiConnector`非owner报告和冲突报告被拒绝。
9. initial load evidence必须在invalid-block处理之后仲裁。
10. initial load聚合等待所有required load rank，任一失败或缺失均不释放。

### 22.3 vLLM-Ascend单元测试

建议扩展`tests/ut/attention/test_sfa_v1.py`和`tests/ut/worker/test_model_runner_v1.py`：

1. 全resident且无dense load的batch不调用frontier lookup和sparse wait。
2. 全offloaded batch保持当前行为。
3. resident + offloaded混合，只有offloaded request进入payload。
4. promoting + offloaded混合，promoting top-k保持绝对值。
5. chunked prefill + resident decode + offloaded decode混合。
6. MTP2同请求多行合并到一个compact request。
7. staged graph在mixed route时回退native。
8. offloaded route缺frontier时fatal。
9. request ID顺序与connector request顺序不同时仍正确对齐。
10. padding rows不产生selected token。
11. 原始request 2压缩为compact request 0时，target slot仍取native block table第2行。
12. dense prefix load + resident decode且无offloaded row时，dense latent/indexer retriever仍各推进一次。
13. window anchor非零时native和staged remap边界一致。
14. decode-window关闭时promotion metadata仍触发save callback。

### 22.4 LMCache-Ascend测试

建议扩展：

- `tests/v1/test_prepared_sparse_retrieve.py`
- `tests/v1/test_npu_connector.py`
- `tests/v1/test_mla_dsa_two_groups.py`
- `tests/v1/test_sparse_mla_dsa_kv_roundtrip.py`

覆盖：

1. compact request子集。
2. request IDs乱序。
3. selected count为0。
4. target slots和selected token shape不一致时fail closed。
5. route generation变化后prepared source失效。
6. 空payload不启动kernel。
7. 多request/MTP row只写对应scratch槽位。
8. backend fence失败清空provisional success，并产生failure或触发deadline。
9. completion只在`wait_for_pending_sync_stores()`成功后可见。
10. dense initial load只有所有required layer/group ret mask完整时产生success evidence。

### 22.5 端到端矩阵

| 部署 | batch | 请求长度变化 | 必测结果 |
|---|---|---|---|
| 单机 | 1 | 始终短 | 无release、无sparse H2D、输出正确 |
| 单机 | 1 | 初始长 | prefill commit后release、输出正确 |
| 单机 | 1 | 短到长 | promotion前resident，validated permit后offloaded |
| 单机 | 混合 | 短+长 | 逐请求路径正确，无row错配 |
| 单机 | 混合MTP2 | 短+长 | 两行scratch无alias |
| 单机 | 混合 | dense prefix hit+resident decode | dense retriever不漏推进 |
| 四机PD | 1 | 始终短 | P到D dense KV完整、D不release |
| 四机PD | 1 | 初始长 | D完整dense cold load峰值可容纳，permit后release和selective load正确 |
| 四机PD | 1 | D侧跨阈值 | D promotion store/ack/release正确 |
| 四机PD | 混合 | 短+长 | router和request ID对齐正确 |
| 四机PD | 任意 | Mooncake故障 | 未提交数据不释放，明确失败或恢复 |
| 四机PD | 任意 | 非权威rank先完成 | 没有permit、没有提前release |
| 两种部署 | 任意 | preempt/abort | 无泄漏、无stale completion |

正确性基准至少包括：

1. 固定seed下输出token与全resident路径一致。
2. 关键层输出或最终logits误差在量化模型允许范围内。
3. scratch目标槽位不与live tail物理槽位相交。
4. LMCache selected token内容与释放前resident KV抽样一致。

## 23. 可观测性

### 23.1 请求级日志

建议每次状态变化记录一次：

```text
[DSA_ROUTE] req=<id> old=resident new=promoting
threshold=8192 finalized=8201 candidate=8192 generation=1

[DSA_ROUTE] req=<id> old=promoting new=offloaded
committed_end=8192 freed_blocks=<n> generation=1
```

同一次promotion的store evidence、permit和release必须记录同一个generation；下一次window save或重试再分配新generation。不应每层重复打印状态。

### 23.2 指标

建议增加：

```text
dsa_route_requests{state=resident|promoting|offloaded}
dsa_route_transitions_total{from,to}
dsa_promotion_seconds
dsa_promotion_failures_total{reason}
dsa_committed_tokens
dsa_released_latent_blocks_total
dsa_sparse_selected_tokens_total
dsa_sparse_h2d_bytes_total
dsa_native_mixed_batches_total
dsa_staged_graph_fallback_total{reason}
```

### 23.3 诊断关联字段

现有`[MTP_DW]`事件应补充：

- `route_state`
- `route_generation`
- `threshold`
- `promotion_frontier`
- `completion_kind`

这样可以把save、commit、release、remap和retrieve按同一请求及generation串联。

## 24. 性能验收

分别比较三组：

1. 完全resident：阈值大于`max_model_len`。
2. 当前兼容模式：阈值0。
3. 候选阈值：例如8192、16384、32768。

指标：

- TTFT平均/P95/P99。
- TPOT平均/P95/P99。
- 每NPU最大稳定并发。
- NPU HBM峰值和碎片。
- CPU/shared CPU/Mooncake容量。
- Mooncake读写带宽。
- 每层sparse load耗时。
- promotion一次性耗时。
- staged graph命中率和native fallback比例。

短请求验收重点是TPOT接近同进程resident路径；长请求验收重点是并发提升和无OOM，而不是要求单请求TPOT优于resident。

## 25. 发布和回滚

### 25.1 分阶段发布

1. 阶段一：只计算并记录route，不改变`is_sparse_decode`和release，用生产流量验证分类。
2. 阶段二：高阈值canary，仅极长请求offload。
3. 阶段三：单机混合batch。
4. 阶段四：四机PD单请求。
5. 阶段五：四机PD混合batch和动态promotion。
6. 阶段六：根据benchmark逐步下调阈值。

### 25.2 回滚

| 目的 | 配置 |
|---|---|
| 回到当前全部eligible行为 | `LMCACHE_DSA_OFFLOAD_TOKEN_THRESHOLD=0` |
| 强制所有请求resident | 设置为`max_model_len + 1` |
| 完全关闭整个特性能力 | 使用原始base部署脚本和对应仓库基线，不只修改阈值 |

已经进入`OFFLOADED`的在途请求不能因运行时配置变化安全恢复resident。因此阈值是启动配置，变更时应滚动重启并排空旧实例。

## 26. 实现顺序

推荐按以下顺序开发，减少四仓联调范围：

1. vLLM增加typed evidence/permit数据结构，改造worker、merge、MultiConnector和scheduler仲裁接口，并先写“raw evidence绝不释放”的测试。
2. LMCache增加配置、状态机、route table、generation、deadline和scheduler侧permit校验。
3. LMCache与LMCache-Ascend把所有promotion候选延迟到backend fence之后发布，并实现failure/timeout路径。
4. vLLM-Ascend增加route table读取、dense/sparse mode-aware wait、全resident短路和mixed native metadata测试。
5. vLLM-Ascend修改`prepare_sparse_indices`，同时支持row-to-compact和compact-to-native block table映射。
6. 统一LMCache save与vLLM-Ascend native/staged remap的window anchor。
7. LMCache-Ascend验证compact payload、空payload和route generation缓存失效。
8. 单机MTP2端到端。
9. 四机PD dense cold-load、长/短分路和authoritative-rank仲裁。
10. 四机PD动态promotion、故障注入、性能压测和阈值调优。

## 27. 验收标准

方案完成必须同时满足：

1. 阈值默认0时，现有长请求功能和精度不回退。
2. 阈值以上、以下请求可以在同一batch正确运行。
3. resident请求在整个生命周期没有DSA latent提前释放。
4. 动态promotion在validated permit前没有释放，permit后下一步才使用selective load。
5. MTP2 row/request/target slot严格对齐，无scratch/live alias。
6. 单机和四机PD均通过短、长、跨阈值、preemption、abort和后端失败测试。
7. 四节点配置不一致能够在启动或请求转交前被发现。
8. offloaded请求缺少必要元数据时fail closed，不读取已释放块。
9. 短请求TPOT相对当前“所有请求走offload路径”有明确改善。
10. 长请求并发或HBM使用相对resident路径有明确改善。
11. 旧generation、非权威storage rank、不完整store quorum或不完整load quorum的evidence永远不能释放新block table。
12. `window_size > chunk_size`且anchor非零时，save、commit、release和remap边界一致。
13. PD cold start完整dense prefix的瞬时HBM需求已被容量检查覆盖。

## 28. 关键代码索引

### vLLM

- `vllm/v1/kv_cache_interface.py`：two-groups/shared-pool/shrink-stage开关。
- `vllm/v1/core/dsa_shared_pool.py`：scratch计算和shared bundle布局。
- `vllm/v1/core/kv_cache_coordinator.py`：group manager和pool协调。
- `vllm/v1/core/single_type_kv_cache_manager.py`：`DSALatentManager`安全释放。
- `vllm/v1/core/sched/scheduler.py`：connector metadata构建和completion消费。
- `vllm/v1/outputs.py`：当前标量`completed_decode_window_saves`以及拟新增的typed evidence/permit字段。
- `vllm/distributed/kv_transfer/kv_connector/utils.py`：跨worker输出聚合，必须从max改为保留typed reporter记录。
- `vllm/distributed/kv_transfer/kv_connector/v1/multi_connector.py`：connector owner和冲突仲裁。

### vLLM-Ascend

- `vllm_ascend/worker/model_runner_v1.py`：batch route、forward context和metadata构建。
- `vllm_ascend/attention/sfa_v1.py`：indexer、remap、selective wait和SFA主流程。
- `vllm_ascend/attention/utils.py`：connector capability、frontier和layer wait helper。
- `vllm_ascend/ascend_forward_context.py`：request IDs和DSA运行时上下文。
- `vllm_ascend/distributed/kv_transfer/sparse_offload/prepare_sparse_indices.py`：Python op封装。
- `csrc/kernels/prepare_sparse_indices_staged.cpp`：固定shape sparse-index准备。

### LMCache

- `lmcache/v1/config.py`：配置定义和环境变量映射。
- `lmcache/integration/vllm/vllm_v1_adapter.py`：tracker、ReqMeta、build/start/wait/save/commit核心。
- `lmcache/integration/vllm/decode_window_commit.py`：延迟发布window frontier。
- `lmcache/v1/cache_engine.py`：按layer和kv_group存取。
- `lmcache/utils.py`：含`kv_group`的`CacheEngineKey`。
- `lmcache/v1/storage_backend/connector/mooncakestore_connector.py`：四机远端后端。

### LMCache-Ascend

- `lmcache_ascend/__init__.py`：LMCache/vLLM monkey patch和capability声明。
- `lmcache_ascend/v1/cache_engine.py`：sparse layerwise bootstrap和prepared路径。
- `lmcache_ascend/v1/npu_connector/npu_connectors.py`：payload打包、NPU指针和direct transfer。
- `csrc/mem_kernels.cpp`：多chunk sparse direct KV transfer内核入口。

## 29. 最终建议

第一版应优先实现“显式逐请求route table + typed permit-gated promotion + mixed native路径”，不要同时追求短请求完全跳过prefill保存、mixed batch staged graph和最小化promotion重存。这三个优化都可以在正确性稳定后继续做。

最小可靠版本的边界是：

1. 全局仍启用two-groups和LMCache能力。
2. 短请求保持完整NPU latent，不做decode selective load。
3. 长请求在backend fence和rank仲裁后offload；PD cold start先完整dense load。
4. 动态跨阈值先完整保存，再等待typed validated permit，再释放。
5. mixed batch退出staged graph，使用逐row native remap。

这条路径复用当前存储、worker输出和`DSALatentManager`释放生命周期，但有意替换不够安全的标量completion格式，并补齐backend fence、generation和rank仲裁。完成这些前置条件后，才能同时满足单机、PD、混合batch和运行中动态越阈值四个核心要求。
