---
id: note-large-scale-ml-systems-mechanisms-calculations
type: note
role: synthesis
title: 'Large-Scale ML Systems: Mechanisms and Calculations'
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-ml-systems
- concept-hardware-accelerators
- concept-data-parallelism
- concept-parameter-servers
- concept-llm-systems
- concept-model-serving
- concept-operator-fusion
- concept-attention
- concept-transformer
- concept-backpropagation
- concept-gradient-descent
- concept-newton-method
- concept-adam-optimizer
- concept-data-access-optimization
- concept-linear-algebra
- concept-neural-network
- concept-regularization
- concept-differentiation
- concept-model-compression
- concept-fault-tolerance-recovery
sources:
- source-mlsysbook-vol2
- source-huyen-dmls
- source-mml
- source-murphy-pml1
---

# Large-Scale ML Systems: Mechanisms and Calculations

- **Shows:** Mechanisms and calculations for large-scale ML systems: data throughput, sharding, parallelism, checkpointing and memory bottlenecks.
- **Needs:** basic ML training, memory hierarchy and distributed-systems ideas.
- **Leaves out:** vendor-specific deployment recipes; calculations rely on the cited book figures and assumptions.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis candidate** (`note-large-scale-ml-systems-mechanisms-calculations`, target path `knowledge/notes/systems/note-large-scale-ml-systems-mechanisms-calculations.md`, `role: synthesis`).  
> **Primary sources:** `source-mlsysbook-vol2` (Ch. 3, 4, 5, 6, 9, 10), `source-huyen-dmls` (Ch. 7 compression `pdf pp. 237, 240–242`), `source-mml` (`pdf pp. 124–125, 166–167, 235–236`), `source-murphy-pml1` (`pdf pp. 322–323, 373–374, 468–469`). Companion to overview crosswalk `note-amls-source-crosswalk`.

> [!IMPORTANT]
> **Hardware-Dependence Principle:** Every numerical timing, memory footprint, crossover size, and tokens/s bound below is **derived under explicit model-size, precision, batch, and hardware assumptions** (e.g., H100 `3.35 TB/s` HBM, `~295 FLOP/byte` ridge, `450 GB/s/dir` NVLink, `50 GB/s` NDR InfiniBand). None are universal constants across clusters, precisions, or interconnect generations.

---

## 1. Data Pipeline Throughput, Format Overhead, and Storage Inversions

ML workloads systematically violate traditional OLTP/OLAP database assumptions (`Vol 2 p. 184`, `Table 4.1`):
1. Working sets (`TB`-scale corpora) exceed all host/storage caches.
2. Checkpointing generates synchronized multi-terabyte write bursts.
3. Read/write ratios invert violently across phases (`100:1` training epochs, heavy R/W preprocessing expanding `1 TB` raw text to `6 TB` tokenized shards, `1:0` inference weight loads).
4. Random epoch shuffling destroys spatial/temporal cache locality.
5. Rollouts generate **fan-out read storms** (`100 replicas × 175B FP16 = 35 TB` simultaneous read burst).

### Data Pipeline Throughput Equation (`Vol 2 p. 202`, `Eq 4.1`)

To prevent compute starvation, sustained aggregate storage bandwidth must satisfy:
$$\mathrm{BW}_{\text{required}} = \frac{N_{\text{GPU}} \cdot \eta_{\text{target}} \cdot D_{\text{vol,batch}}}{T_{\text{iteration}}}$$
where $N_{\text{GPU}}$ is participating GPUs, $\eta_{\text{target}}$ is target pipeline utilization, $D_{\text{vol,batch}}$ is bytes per per-GPU microbatch, and $T_{\text{iteration}}$ is step duration (`Vol 2 p. 202`).

| Storage Format | Per-Sample Overhead (`Table 4.4`) | Random Access / Notes | Anchor |
|---|---|---|---|
| Individual files | `~50 μs` / sample | Syscall/POSIX open+stat thrash | `Vol 2 p. 202` (`card-7670d4ed7ee9c210-p202-202`) |
| Parquet | `~1 μs` (row-group seek) | Strong column projection & compression; poor random sample shuffling across row groups | `Vol 2 p. 202`; `Huyen pp. 85, 87` |
| TFRecord | `~0.1 μs` | Sequential protobuf stream | `Vol 2 p. 202` |
| WebDataset (`tar`) | `~0` | Sequential streaming shard reads; shuffle across shards + local buffer | `Vol 2 p. 202` |
| Raw binary tokens (`mmap`) | `0` | $O(1)$ byte-offset lookup across shards (e.g., `1.5T` tokens across `2,000 × 3 GB` shards; remote HTTP ranged GET over object storage) | `Vol 2 p. 202` |

### GPUDirect Storage (GDS) and CPU Bypass (`Vol 2 p. 210`, `Def 4.4`)

- **Traditional 3-hop path:** `NVMe → kernel buffer (host DRAM DMA) → user-space buffer (CPU memcpy) → GPU HBM (PCIe DMA)`, incurring `10–50 μs` per small read across Python/C++, VFS, filesystem, block layer, NVMe driver, and interrupts.
- **GDS (`cuFile` API):** Registers GPU memory directly with the NVMe controller for direct NVMe-to-HBM DMA (`75%` small-transfer latency drop, `4x` local NVMe speedup, freeing host CPU cores for augmentation).
- **Hardware limitation (`p. 210`):** Accelerates **only local or RDMA-attached NVMe**; does **not** eliminate physical latency on standard NFS or HTTP object storage. (Combine with immutable versioned-DAG data pipelines verifying snapshot hashes at startup to eliminate silent data drift.)

---

## 2. Distributed-Training Memory and ZeRO / FSDP Sharding

In mixed-precision Adam training (`Vol 2 pp. 248–249`), steady-state model memory per parameter is **$16\text{ bytes/parameter}$**:
- **FP16/BF16 model weights:** $2\text{ B/param}$
- **FP16/BF16 gradients:** $2\text{ B/param}$
- **FP32 optimizer state** (master weights $4\text{ B}$ + Adam momentum $m_t$ $4\text{ B}$ + variance $v_t$ $4\text{ B}$): $12\text{ B/param}$

### Progressive Sharding Calculation (`Napkin Math 5.4`, `Vol 2 pp. 248–249`, `Fig 5.6`)

*Explicit configuration assumption:* `7B` Llama-2, mixed-precision Adam (`16 B/param`), `N = 64` GPUs, A100-`80 GB` target device.

| Strategy | Partitioned State | State Formula / GPU | Worked Memory (`7B`, `N=64`) | Status on A100-80GB & Comm Cost |
|---|---|---|---|---|
| **DDP (Baseline)** | None (all replicated) | $16 \cdot P$ | `14 + 14 + 84 = 112 GB` | **OOM** (`>80 GB`); 1 AllReduce/step (`p. 287`) |
| **ZeRO-1** | Optimizer states ($OS$) | $(2 + 2 + 12/N)P$ | `14 + 14 + 1.31 ≈ 29 GB` (`~4x` cut) | Fits; same gradient AllReduce volume as DDP |
| **ZeRO-2** | $+ \text{Gradients } (G)$ | $(2 + 14/N)P$ | `14 + 0.22 + 1.31 ≈ 16 GB` (`~7x` cut) | Replaces AllReduce with ReduceScatter + AllGather |
| **ZeRO-3 / FSDP** | $+ \text{Weights } (W)$ | $(16/N)P = 0.25\text{ B/param}$ | `112 / 64 ≈ 1.75 GB` (`64x` cut) | Leaves `~78 GB` for activations; costs **`10–25%` AllGather/ReduceScatter traffic overhead** (`~3*N_L` collectives/step: `2` AllGathers + `1` ReduceScatter per layer, `p. 287`) |

### Interconnect Cliffs, Scaling Efficiency, and Optimization Coupling (`Vol 2 pp. 145, 249, 251, 287`)

- **Bandwidth cliff (`p. 145`, `Fig 3.1`):** H100 intra-node NVLink (`450 GB/s` unidirectional, `900 GB/s` bidirectional) vs inter-node NDR InfiniBand (`50 GB/s` per port) creates a **`9x` single-direction cliff**—driving empirical DP efficiency from **`99.4%` intra-node** down to **`27.9%` inter-node** (`p. 249`).
- **Scaling efficiency (`Eq 5.1`, `Def 5.4`, `pp. 251, 287`):**
  $$\eta_{\text{scaling}} = \frac{T_1}{N \cdot T_N} = \frac{1}{1 + \frac{N\,(T_{\text{comm}}(N) + T_{\text{sync}}(N) - T_{\text{overlap}})}{T_{\text{compute}}}}$$
  *Worked example (`p. 251`):* `175B` DDP (`350 GB` gradients) over `50 GB/s` InfiniBand takes `~14 s` raw AllReduce; `75%` backward overlap leaves **`~3.5 s` exposed communication** against **`~2.1 s` compute** (`~5.6 s`/step).
- **Two cluster-budget fallacies (`p. 287`, `§5.11`):**
  1. *Amdahl's-law ceiling:* Non-overlapped gradient sync prevents linear speedup (`1,000` GPUs typically realize `100–200x`, rarely `500x`).
  2. *MFU $\times$ scaling efficiency trap:* Model FLOPs Utilization (`MFU`) multiplies with $\eta_{\text{scaling}}$: `50% MFU × 50% scaling = 25%` peak cluster throughput (`256` useful GPU-equivalents on `1,024` GPUs, half the naive `512` budget).
- **Large-batch optimization coupling (`p. 251`):** Scaling DP to large global batches (e.g., `8,192`) breaks SGD convergence unless paired with linear learning-rate scaling and gradual warmup. (Connects directly to `Murphy p. 323` minibatch SGD convergence variance vs `MML pp. 235–236` condition number $\kappa = \sigma_{\max}/\sigma_{\min}$ governing step-size stability.)

---

## 3. Tensor, Pipeline, and Expert Parallelism (+ Autodiff Connection)

### Megatron-LM Tensor Parallelism (`Vol 2 p. 271`, `Fig 5.14`)

Pairing a **column-parallel** layer $W = [W_1 \mid W_2]$ (independent shards $\to$ no forward AllReduce, AllReduce in backward) with a **row-parallel** layer $W = \begin{bmatrix} W_1 \\ W_2 \end{bmatrix}$ computing $Y = X_1 W_1 + X_2 W_2$ (AllReduce in forward, no extra backward sync) restricts synchronization to **2 AllReduces per transformer block** on the critical path (`QKV + OutProj` and `FFN1 + FFN2`, `p. 271`).

- **Activation payload & ring traffic:**
  $$M_{\text{act}} = B \cdot S \cdot d_{\text{model}} \cdot \text{sizeof}(\text{dtype}), \qquad V_{\text{AllReduce}} = 2\frac{t-1}{t} M_{\text{act}}$$
- **Worked calculation (`p. 271`):** Under $S = 2048$, $d_{\text{model}} = 4096$, $B = 4$, FP16 (`2 B`), 96 transformer layers: $M_{\text{act}} \approx 67\text{ MB}$ $\implies$ `~134 MB`/AllReduce $\implies$ `~25.7 GB` forward communication and `~51 GB`/step total critical-path traffic $\implies$ requires intra-node NVLink rather than inter-node InfiniBand.

### Pipeline Parallelism: 1F1B and Zero-Bubble Autodiff Splitting (`Vol 2 p. 269`, `Alg 5.1`)

- **GPipe vs. 1F1B (`p. 269`):** Running all $m$ microbatch forwards before any backwards forces $\mathcal{O}(m \cdot p)$ peak activation memory across $p$ stages. **1F1B** (warmup $\to$ steady-state alternating 1 backward + 1 forward $\to$ drain) immediately frees each microbatch's activations upon backward consumption, cutting peak activation memory to **$\mathcal{O}(p)$** so $m \gg p$ can shrink the pipeline bubble fraction:
  $$f_{\text{bubble}} \approx \frac{p - 1}{m + p - 1}$$
  *Example (`p. 269`):* $p = 4, m = 8 \implies 3/11 \approx 27\%$ idle bubble.
- **Autodiff bridge (`MML pp. 166–167`, `Murphy pp. 468–469`):** Reverse-mode automatic differentiation (`VJP`, optimal for scalar loss $m = 1 \ll n$ parameters vs `JVP` forward mode for $n < m$) computes upstream layer input gradients $\frac{\partial \mathcal{L}}{\partial X}$ (`B` kernel) separately from local parameter gradients $\frac{\partial \mathcal{L}}{\partial W}$ (`W` kernel). **Zero-bubble pipeline schedules (`Vol 2 p. 269`)** schedule `B` strictly on the critical inter-stage path while deferring `W` into idle bubble slots—trading longer activation lifetime (`+memory` or selective activation checkpointing) for near-zero idle time.

### Mixture-of-Experts (MoE) Expert Parallelism (`Vol 2 p. 273`, `Fig 5.15`)

- **4-phase cycle:** `Gate → All-to-All Dispatch → Expert Compute → All-to-All Combine`.
- **All-to-All traffic:** $2 \cdot B \cdot S \cdot d_{\text{model}} \cdot 2$ bytes per MoE layer (`FP16`); capacity factor $C = 1.25\text{–}1.5$ + auxiliary load-balancing loss prevent popular experts from overflowing/dropping tokens. Decouples total capacity (`1T` params) from per-token FLOPs (`10B` active), shifting the bottleneck to cluster bisection bandwidth and token routing skew (structural parallel to key skew in `DDIA pp. 224–227`, mitigated via learned load balancing rather than deterministic hash salting).

---

## 4. Collective Communication Algorithms ($\alpha$-$\beta$ Cost Model)

Under the linear latency-bandwidth model $T(M) = L(\alpha, N) + B(M, \beta, N)$ where $\alpha$ is per-message latency, $\beta$ is link bandwidth, $N$ is rank count, and $M$ is tensor size (`Vol 2 pp. 310–315`):

| Algorithm | Step / Round Structure | Cost Equation | Link Behavior & Failure Limits | Anchor |
|---|---|---|---|---|
| **Ring AllReduce** | `Scatter-Reduce` ($N-1$ steps) + `AllGather` ($N-1$ steps) (`Tables 6.6–6.7`, `Fig 6.5` trace `[10, 26, 18, 34]` on 4 GPUs) | $T_{\text{ring}} = 2(N-1)\alpha + 2\frac{N-1}{N}\frac{M}{\beta}$ | Bandwidth-optimal ($\to 2M/\beta$), every link active every step; **$\mathcal{O}(N)$ latency** kills small-message scaling; 1 slow straggler slows the whole ring (`50%` slowdown propagates globally) | `Vol 2 pp. 310–311` (`card-7670d4ed7ee9c210-p310-311`) |
| **Recursive Halving–Doubling (Butterfly)** | $\log_2 N$ RS rounds + $\log_2 N$ AG rounds pairing GPU $i$ with $i \oplus 2^k$ | $T_{\text{butterfly}} = 2\log_2(N)\alpha + 2\frac{N-1}{N}\frac{M}{\beta}$ | Simultaneously latency-optimal ($\mathcal{O}(\log N)$) & bandwidth-optimal; **requires power-of-2 $N$** and creates nonlocal rack-crossing jumps ($i \oplus 512$ on `1,024` GPUs) that flood bisection links | `Vol 2 p. 313` (`card-7670d4ed7ee9c210-p313-313`) |
| **Single Binary Tree** | Reduce up + broadcast down over one tree | $\mathcal{O}(\log N)\alpha$ latency, suboptimal bandwidth | Half the tree links sit idle at each level because nodes only send or receive | `Vol 2 p. 314` (`card-7670d4ed7ee9c210-p314-315`) |
| **Double Binary Tree (NCCL)** | Two complementary edge-disjoint trees carrying $M/2$ each (`Jeaugey 2017`) | $T_{\text{double-tree}} \approx 2\log_2(N)\alpha + \frac{2M}{\beta}$ | Combines $\mathcal{O}(\log N)$ latency with $\sim 100\%$ link utilization and topology locality; ideal for `25–100 MB` PyTorch DDP/FSDP buckets | `Vol 2 p. 314` (`card-7670d4ed7ee9c210-p314-315`) |

### Ring vs. Tree Crossover Formula (`Vol 2 p. 315`, `Fig 6.6`)

Equating Ring's latency penalty against Tree's bandwidth/step shape yields the empirical crossover message size:
$$M_{\text{crossover}} \approx \frac{N \cdot \alpha \cdot \beta}{\log_2 N}$$
*Worked calculation (`p. 315`):* For $N = 100$ GPUs, $\alpha = 5\ \mu\text{s}$, $\beta = 50\text{ GB/s}$:
$$M_{\text{crossover}} \approx \frac{100 \times (5 \times 10^{-6}\text{ s}) \times (50 \times 10^9\text{ B/s})}{\log_2(100)} \approx \frac{25\text{ MB}}{6.64} \approx 3.8\text{ MB}.$$
*(At `25–100 MB` PyTorch DDP/FSDP buckets, `Double Binary Tree` dominates because it avoids both Ring's $\mathcal{O}(N)$ latency floor and single-tree bandwidth halving.)*

---

## 5. Checkpoint Storms, Tiered Async Staging, and Inference Cold-Start

- **Training Checkpoint Size (`Vol 2 p. 217`):** A `175B` Adam checkpoint totals **`~1,750 GB`** (`350 GB` FP16 weights + `1,400 GB` FP32 optimizer state + scheduler, RNG, and dataloader cursor state).
- **Checkpoint Storm (`Def 4.5`, `p. 218`):** Synchronized global flushes serialize on fabric/PFS write bandwidth as $T_{\text{write}} = \frac{R \cdot \text{state}}{\mathrm{BW}_{\text{fabric}}}$.
  - *Worked comparison (`70B` = `140 GB W + 140 GB G + 840 GB OS = 1,120 GB`, `1,024` replicas, `100 GB/s` fabric):* naive DDP writes **`1,146.9 TB` (`11,468.8 s` $\approx$ `>191 min` stall)** vs. ZeRO-3 sharded writes **`~1.12 TB` (`~11.2 s`)**.
- **Two-Tier Async Checkpointing (`Napkin Math 4.8`, `p. 218`):**  
  *Assumptions:* `256` nodes, `175B` ZeRO-3 (`~6.8 GB/node`, `~1.8 TB` cluster total), `4 × 7 = 28 GB/s` local NVMe per node, `1 TB/s` shared PFS, checkpoint every `600 s`.
  - Synchronous training pause (write to local NVMe): $T_{\text{write}} = 6.8 / 28 \approx \mathbf{0.24\text{ s}}$ every `600 s` = **`~0.04%` overhead**.
  - Asynchronous drain (`~1.8 TB` to `1 TB/s` PFS): `~1.8 s` overlapped in background (`~3.9 GB/s` per node). *Thus Young-Daly $T_{\text{write}}$ is governed by local NVMe speed, not durable PFS.*
- **Inference Cold-Start (`p. 217`):** Loading `175B` FP16 weights (`350 GB`): `~6 min` object storage (`1 GB/s`), `~88 s` PFS (`4 GB/s`), `25 s` single NVMe (`14 GB/s`), `~6 s` striped across 8 NVMe (`7 GB/s` each), `<4 s` across 8-GPU TP from DRAM, `<2 s` pre-warmed host DRAM replicas.

---

## 6. Roofline Physics, FlashAttention, Compression, Continuous Batching, and Speculative Decoding

### Roofline Diagnostic: Prefill vs. Decode (`Vol 2 p. 484`, `Napkin Math 9.1`)

LLM inference spans two opposite computational regimes (`Def 10.4`, `p. 564`):
- **Prefill phase (prompt):** Large GEMMs across all prompt tokens $\implies$ high arithmetic intensity $I$, **compute-bound**.
- **Decode phase (autoregressive generation):** Generates 1 token per request step while streaming the entire weight matrix $\implies$ **memory-bandwidth-bound**.
- **Worked Roofline Calculation (`Napkin Math 9.1`, `p. 484`):**  
  *Assumptions:* `70B` FP16 LLM, `8× H100` TP (`8.75B params = 17.5 GB`/GPU), batch size `1`, HBM bandwidth `3.35 TB/s`, H100 ridge point `~295 FLOP/byte`.
  $$I = \frac{2 \times 8.75 \times 10^9\text{ FLOP}}{8.75 \times 10^9 \times 2\text{ B}} = 1\text{ FLOP/byte} \ll 295\text{ FLOP/byte} \quad (\approx 0.3\%\text{ peak FP16 FLOP/s})$$
  $$t_{\text{decode}} = \frac{17.5\text{ GB}}{3.35\text{ TB/s}} \approx 5.2\text{ ms/token} \implies \mathbf{\approx 191.4\text{ tok/s}}\text{ ideal ceiling}$$
  *(Unaccounted overheads from KV cache reads and NVLink AllReduce sync push achieved throughput lower; **disaggregated serving** splits compute-tuned prefill nodes and bandwidth/capacity-tuned decode nodes, transferring KV state between them.)*

### FlashAttention: IO-Aware SRAM Tiling (`Vol 2 p. 489`, `Example 9.1`)

- **Mechanism:** Standard attention materializes the $S \times S$ score and probability matrices in slow HBM. FlashAttention keeps $Q, K, V$ tiles and online-softmax running statistics inside fast on-chip **SM SRAM**, writing only final outputs back to HBM.
- **Measured trade-off (`p. 489`):** Reduces materialized attention HBM state from $\mathcal{O}(S^2)$ to $\mathcal{O}(S)$ (**`65x`** full-layer materialized-state reduction in `Ex 9.1`), yielding **`2–4x` wall-clock speedup** despite performing *slightly more arithmetic FLOPs* via backward recomputation/rescaling. Primary win sits in prefill; extends multi-GPU via Ring Attention.

### Model Compression and Outlier-Aware LLM Quantization (`Huyen pp. 237, 240–242`; `Vol 2 p. 491`)

- **Four classical levers (`Huyen pp. 237, 240–242`):**
  1. *Low-rank factorization (`p. 240`):* architecture-specific (e.g. CNN filter decomposition; links SVD `MML p. 125`).
  2. *Knowledge distillation (`p. 240`):* student mimics larger teacher/ensemble (`DistilBERT`: `40%` smaller, `97%` capability retained, `60%` faster); allows cross-architecture transfer (transformer $\to$ random forest), limited by teacher cost and architecture sensitivity.
  3. *Pruning (`p. 241`):* structured node removal vs unstructured weight zeroing (`>90%` sparsity, caution on subgroup bias + debate between Liu et al. architecture search vs Zhu et al. large sparse superiority).
  4. *Quantization (`p. 242`):* `100M` params `FP32 = 400 MB` $\to$ `FP16 = 200 MB` $\to$ `INT8` $\to$ `1-bit` (`BinaryConnect`/`XNOR-Net`); risks reduced dynamic range, rounding error, and zero underflow; choose **QAT** (Quantization-Aware Training) vs **PTQ** (Post-Training Quantization).
- **LLM Outlier Quantization — Where Cost Is Paid (`Vol 2 p. 491`):**

| Method | Precision | Where Outlier Cost Is Paid | Hardware / Kernel Path |
|---|---|---|---|
| **LLM.int8()** | Mixed `FP16 + INT8` | **Runtime:** splits channels exceeding magnitude `>6.0` to FP16 GEMM, rest to INT8 GEMM | Native INT8 / CPU / mixed path (`INT8` ceiling, runtime overhead, 0 calibration) |
| **GPTQ (`Frantar et al.`)** | `INT4` weights | **Hours of calibration:** uses approximate inverse-Hessian (`concept-newton-method` bridge) to compensate errors in correlated remaining weights | GPU dequant-to-FP16 Tensor Cores (`W4A16` bandwidth speedup) |
| **AWQ (`Lin et al.`)** | `INT4` weights | **Minutes of calibration:** activation-magnitude per-channel scaling protects salient weight channels before group quantization | GPU dequant-to-FP16 Tensor Cores (`W4A16`) |
| **SmoothQuant (`Xiao et al.`)** | `W8A8` | **Pre-inference transform:** mathematically equivalent per-channel scaling migrates activation outlier difficulty into weights | Native **`INT8` Tensor Cores** accelerating both weights & activations (`W8A8`) |

- **Block-wise scale storage math (`p. 491`):** 1 FP32 (`32 b`) scale per 128 INT8 weights (`1024 b`) adds **`32/1024 ≈ 3%`**, whereas aggressive $G_{\text{block}} = 16$ on INT4 adds **`1 bit/weight` (`25%` over INT4, `6.25%` of FP16)**.

### Continuous Batching and Paged KV-Cache Management (`Vol 2 pp. 544–545, 557–558, 563–564`)

- **Continuous (Iteration-Level) Batching (`pp. 544–545`, `Napkin Math 10.3`):**  
  *Worked example:* 4 requests `[50, 200, 100, 150]` tokens @ `20 ms/step` (mean $\bar{S} = 125$, $S_{\max} = 200$):
  - *Static batching:* all 4 hold slots until `R2` finishes at step `200` $\implies$ `4 × 200 = 800` seq-iters allocated vs `500` useful $\implies$ Waste $W = 1 - \frac{125}{200} = \mathbf{37.5\%}$, **all 4 requests experience `4,000 ms` latency**.
  - *Continuous batching:* completed sequences vacate slots at iterations `50, 100, 150` $\implies$ latencies become `[1000, 4000, 2000, 3000]` $\implies$ mean **`2,500 ms`** (`-37.5%`, while longest request `R2` stays `4,000 ms`).
  - *Scaling law (`Table 10.11`):* $\text{Speedup}_{\max} \approx 1 + k \cdot \mathrm{CV}$ ($\mathrm{CV} = \sigma/\mu$): from **`1.2x`** (code completion, $\mathrm{CV}=0.3$) to **`3.5x`** (variable RAG, $\mathrm{CV}=2.0$); little gain when outputs are uniform or arrival rates cannot refill vacated slots.
- **PagedAttention (`Def 10.3`, `pp. 557–558`, `Fig 10.9`, `Ex 10.7`):** Maps contiguous logical sequence blocks onto **noncontiguous fixed-size `16-token` physical HBM blocks** via a per-sequence `PageTable`, eliminating **`60–80%` internal & external KV fragmentation** and supporting shared-prefix paging (`2–4x` concurrent throughput). *Pitfall:* **Capacity optimization** enabling larger batches (adds small block-table indirection latency), **not** faster per-token math.
- **Distributed KV Sharding, Migration, and 3-Tier Offload (`pp. 563–564`, `Ex 10.9`, `Table 10.19`):**
  - Under 8-way TP, KV cache shards by attention heads (`heads 0–7` on GPU 0); cross-request prefix sharing requires identical head-sharding topology.
  - *Migration rule (`p. 563`):* Transfer iff `cache_bytes / BW < prefill_time` (`Llama-70B GQA 4K`: `1.3 GB` total / `168 MB` shard $\to$ `~13 ms` shard or `~100 ms` full at `100 Gbps = 12.5 GB/s` vs `~500 ms` prefill rebuild).
  - *HBM sizing & 3-tier hierarchy (`pp. 563–564`):* `KV_pool = 0.9 * (Total - Weights - Activations - Overhead)`, using LRU / longest / priority eviction across **GPU HBM (`80 GB`, `0 ms`) $\to$ CPU DRAM (`1 TB`, `1–5 ms`) $\to$ NVMe (`10 TB`, `10–50 ms`)**, scaling concurrency **`10x` (`50 → 500` requests) at `~3 ms` avg swap latency** (throughput optimization for non-urgent traffic, not latency-critical paths).

### Speculative Decoding (`Vol 2 pp. 500–501`, `Fig 9.6`, `Alg 9.1`)

- **Roofline transformation:** A small draft model $q_\phi$ proposes $K$ candidate tokens cheaply; the target model $p_\theta$ verifies all $K$ positions (+ 1 next position) in a **single forward pass**, raising arithmetic intensity toward the roofline ridge ($K\times$ more useful tokens per weight-memory pass).
- **Exact Distribution-Preserving Rejection Sampling (`Alg 9.1`, `p. 501`):**
  1. For draft positions $i = 1 \dots K$, accept token $x_i$ with probability:
     $$a_i = \min\!\left(1,\; \frac{p_\theta(x_i \mid x_{<i})}{q_\phi(x_i \mid x_{<i})}\right)$$
  2. At the first rejection ($i^*$), discard tokens $> i^*$ and resample $x_{i^*}$ from the normalized positive residual distribution:
     $$\tilde{p}(x) = \frac{\max\bigl(0,\; p_\theta(x \mid x_{<i^*}) - q_\phi(x \mid x_{<i^*})\bigr)}{\sum_{x'} \max\bigl(0,\; p_\theta(x' \mid x_{<i^*}) - q_\phi(x' \mid x_{<i^*})\bigr)}$$
  3. If all $K$ tokens are accepted, emit all $K$ plus a **$(K+1)$-th bonus token** directly from the target's final verify distribution.
- **Boundary limits (`p. 500`):** Degrades below baseline if acceptance rate is low (draft diverges from target), draft execution latency exceeds saved target passes, or **large batch sizes already saturate GPU Tensor Core FLOPs** (leaving decode compute-bound rather than memory-bound). *(Mathematically contrasts with Importance Sampling in `Huyen p. 118`: importance sampling reweights expectations under $P/Q$ without rejecting, whereas speculative decoding enforces bounded acceptance $\min(1, p_\theta/q_\phi)$ plus residual resampling to emit exact unbiased discrete draws from $p_\theta$.)*


---

## 7. Mathematical Foundations Cross-References (Consolidation II)

- **Low-rank factorization & perturbation (`§6`):** `note-linear-algebra-geometry-svd-pca` derives Eckart–Young rank-$k$ optimality (`MML Thm. 4.25`), the `diag(2, -1)` symmetric-PSD caveat (`MML p. 133`), and the single-layer perturbation bound $\|(W - \hat{W}_k)x\|_2 \le \sigma_{k+1}\|x\|_2$.
- **Autodiff `B/W` split, nilpotent Jacobians, & shard averaging (`§3`):** `note-matrix-calculus-autodiff-gradient-propagation` formalizes numerator-layout JVP ($n \le m$) vs. VJP ($n \gg m$) complexity (`Murphy Algs. 13.1–13.2`), reverse-mode tape memory, weighted gradient averaging $\frac{n_1 g_1 + n_2 g_2}{n_1 + n_2}$ (`Murphy p. 484`), and the Reader nilpotent counterexample ($\rho(J_1)=\rho(J_2)=0$, $J_1J_2 = \operatorname{diag}(4,0)$).
- **Conditioning, Hessian curvature, & ridge step-size limits (`§2`, `§6`):** `note-convexity-conditioning-gradient-descent` connects GPTQ second-order Hessian curvature and large-batch step stability to $\kappa = \lambda_{\max}/\lambda_{\min}$, Murphy `Eq. (8.20)` stability $\eta < 2/\lambda_{\max}(A)$, and the ridge eigenvalue shift $\sigma_i^2 + \lambda$ (improving $\kappa$ while tightening $\eta_{\max}$).

## Sources

- **Pages:** MLSysBook Vol 2, MLSysBook-Vol2-AtScale-2026.pdf, [pdf pp. 184–287](obsidian://learningos-material?sha256=7670d4ed7ee9c210e5da61988be2c9f68bbd6205e9c8b029db72c0f75f5a33bf&page=184)
- **Also used:** Huyen DMLS, designing-ml-systems.pdf, pdf pp. 237–242; MML, mml-book.pdf, pdf pp. 124–167; Murphy pml1.pdf, pdf pp. 322–469
- **Checked:** the pages exist
- **History:** Canonical synthesis candidate prepared by the agent from MLSysBook, Huyen, MML and Murphy; not yet Aram's synthesis.
