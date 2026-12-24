---
id: note-distributed-data-ml-pipeline-infrastructure
type: note
role: synthesis
title: Distributed Data and ML Pipeline Infrastructure
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-data-access-optimization
- concept-b-trees
- concept-hashing-chaining
- concept-join-family
- concept-projection-family
- concept-selection-family
- concept-data-provenance
- concept-data-parallelism
- concept-ml-systems
- concept-ml-lifecycle
- concept-model-serving
- concept-embedding
- concept-variance
- concept-sampling-bias
- concept-storage-engines
- concept-stream-processing
- concept-fault-tolerance-recovery
- concept-data-leakage
sources:
- source-kleppmann-ddia
- source-huyen-dmls
- source-mlsysbook-vol2
---

# Distributed Data and ML Pipeline Infrastructure

- **Shows:** Storage layouts, replication consistency, partitioning and batch versus streaming dataflow as infrastructure choices for ML pipelines.
- **Needs:** basic database, distributed-systems and data-pipeline concepts.
- **Leaves out:** full implementation recipes for specific engines; the note focuses on mechanisms and trade-offs.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis candidate** (`note-distributed-data-ml-pipeline-infrastructure`, target path `knowledge/notes/data-systems/note-distributed-data-ml-pipeline-infrastructure.md`, `role: synthesis`).  
> **Primary sources:** `source-kleppmann-ddia` (Ch. 3, 5, 6, 9, 10, 11), `source-huyen-dmls` (Ch. 3, 6, 7), `source-mlsysbook-vol2` (Ch. 4, 5). Bridges transactional/analytical data systems (`note-algo2-b-trees`, `note-skrub-dataop-dag`, `note-skrub-evaluation-engine`, `source-buneman-why-where`, `source-mlinspect-debugging`) directly to ML training, streaming feature pipelines, and online serving.

---

## 1. Storage Engines and Columnar Representations

Every durable data pipeline rests on a physical index/storage layout trade-off between **write-optimized sequential logs** and **read/update-optimized mutable trees** (`DDIA pp. 104–105`).

### B-Trees + WAL vs. LSM-Trees (`DDIA pp. 104–105`)

| Dimension | B-Tree (In-Place Page Store; bridges `note-algo2-b-trees`) | LSM-Tree / SSTables (Append-Only Log Store) |
|---|---|---|
| **Write path** | Overwrites fixed-size pages in place (`SSD` block erasures & disk seeks) | Appends sequentially to memtable + immutable sorted string tables (SSTables); merges/compacts in background |
| **Crash safety** | Multi-page splits risk orphan-page corruption $\implies$ requires append-only **Write-Ahead Log (WAL)** / redo log, or Copy-on-Write (`LMDB`) | Inherently append-only; never mutates existing segment files in place |
| **Concurrency** | Multi-threaded page mutations require tree **latches** | Background merges never block reads; old segments swap atomically for compacted ones |
| **Read vs. write trade-off** | Faster point/range **reads** (single tree traversal); optimizations include B+ interior key abbreviation, sequential leaf layout, sibling pointers | Faster **writes** and tighter sequential key packing after merge compaction; slower reads (`must inspect memtable + multiple SSTable compaction levels`) |

### Row-Major vs. Columnar Formats and ML Dataflow Inversions (`DDIA pp. 119–120`; `Huyen pp. 85, 87, 102`; `Vol 2 pp. 184, 202`)

- **Row-major vs. columnar access (`Huyen pp. 85, 87`, `Fig 3-1`):** `CSV`/OLTP row storage clusters all columns of one record sequentially—optimal for record inserts and row-complete transactional updates. Columnar `Parquet` (`DDIA p. 119`, `Fig 3-10`) stores each column in an identically ordered array so selecting `4` of `1,000` ride-share features reads those `4` columns sequentially without scanning unused columns (assembling row `23` by taking offset `23` across files).
- **Binary & Column Compression (`Huyen p. 87`; `DDIA pp. 119–120`, `Fig 3-11`):** Compact binary types avoid text bloat (`1000000` takes `7 B` ASCII vs `4 B` `int32`; converting `interviews.csv` shrunk `14 MB → 6 MB`, `Huyen p. 87`). Low-cardinality analytical columns ($n$ distinct values) decompose into $n$ per-row **bitmaps**, compressed further with **run-length encoding (RLE)** when sparse, letting analytical predicates like `WHERE product_sk IN (30, 68, 69)` execute via direct **bitwise OR** across three column bitmaps (`DDIA p. 120`).
- **Convergence & ML Inversion (`Huyen p. 102`; `Vol 2 pp. 184, 202`):** Hybrid/lakehouse and compute-decoupled systems (`DuckDB`, `Apache Iceberg`, `CockroachDB`, `BigQuery`, `Snowflake`) soften the classical OLTP/OLAP split (`Huyen p. 102`). Yet deep-learning training **inverts** columnar warehouse assumptions (`Vol 2 pp. 184, 202`): random mini-batch shuffling destroys column-group locality, driving sequential streaming formats (`WebDataset`, `TFRecord`, `~0–0.1 μs`/sample) or zero-copy `mmap` binary shards (`0 μs` overhead vs `~1 μs` Parquet row-group seek and `~50 μs` individual files) for `TB`-scale training epochs.

---

## 2. Replication Consistency and Coordination Semantics

Distributed ML feature stores, model registries, and metadata coordinators routinely sit atop replicated datastores. Asynchronous leader-follower replication introduces **unbounded replication lag**—equally in relational and NoSQL systems (`DDIA p. 184`).

### Read-After-Write (Read-Your-Writes) Consistency (`DDIA pp. 184–185`, `Fig 5-3`)

Reading from a stale follower immediately after committing an update makes user-submitted feedback, profile state, or freshly registered artifacts appear lost. **Read-after-write consistency** guarantees a user observes their own writes (without promising global freshness for other writers) via three mechanisms (`p. 185`):
1. **Owner-routed leader reads:** Read items modifiable only by the user/producer (e.g., user profile, own training job config) from the leader; read public items from followers.
2. **Post-write recency / lag gating:** Route all user reads to the leader for a cooldown window (e.g., 1 min) after their write, or blacklist followers whose measured replication lag exceeds threshold.
3. **Client timestamp monotonicity:** Track the client's most recent write timestamp/LSN and wait or re-route follower queries until the replica reflects updates $\ge t_{\text{write}}$.

### Leaderless Quorums vs. Linearizability (`DDIA pp. 356–357`, `Fig 9-6`)

Even strict Dynamo-style quorums ($w + r > n$, e.g., $n=3, w=3, r=2$) **do not guarantee linearizability** (`DDIA p. 356`, `Fig 9-6`):
- *Concurrent race anomaly (`Fig 9-6`):* Client A reads new value `1` from two fresh nodes while slow replicas still hold `0`; subsequently Client B issues a quorum read ($r=2$) hitting an un-updated replica and a slower node, observing **stale `0` after `1` was already observed**.
- *Clock & sloppy quorum failures (`p. 357`):* Last-Write-Wins (`LWW` in Cassandra) silently drops concurrent writes under clock skew, and sloppy quorums break replica overlap.
- *Requirements (`p. 357`):* Making reads/writes linearizable requires synchronous read-repair plus quorum read-before-write (unused in Riak), and **linearizable compare-and-set (CAS)** still requires consensus—the exact primitive needed for distributed training leader election and checkpoint fencing (`p. 500`).

---

## 3. Partitioning, Skew, and Hot-Spot Mitigation

Sharding data or ML parameters across machines creates a fundamental tension between range locality and uniform load balance (`DDIA pp. 224–227`, `Figs 6-2, 6-3`).

| Strategy | Mechanism | Strength | Failure Mode & Mitigation |
|---|---|---|---|
| **Key-Range Partitioning** (`Bigtable`, `HBase`) | Contiguous key ranges mapped onto partitions with adaptive split boundaries (`Fig 6-2`) | Preserves lexicographical order inside partitions (`SSTables`); fast sorted time/prefix range scans | Timestamp primary keys concentrate all live sensor/log writes onto today's single partition $\implies$ prefix keys (`(sensor_name, timestamp)`) spread writes at the cost of multi-partition reads (`p. 225`) |
| **Hash Partitioning** (`Cassandra`, `MongoDB`) | Partition by deterministic hash (`MD5`, `FNV`; **never** process-unstable `Java Object.hashCode()` or `Ruby Object#hash`) (`p. 225`) | Uniformly distributes skewed key prefixes (`Fig 6-3`) | Destroys range scan locality on primary key $\implies$ **compound keys** (`(user_id, update_timestamp)`: hash partition key, sort clustering column in SSTables, `p. 227`) |
| **Extreme Key Skew ("Celebrity Hot Spots")** | Single key attracts disproportionate read/write traffic | Hashing leaves identical keys on one partition | **Application-level key salting** (`2-digit` random prefix splits hot key across `100` write shards at the cost of `100-way` read fan-out + hot-key directory bookkeeping, `p. 227`) |

*(Terminological warning `p. 226`: "consistent hashing" is Karger et al.'s CDN randomized-boundary rebalancing method—unrelated to database replica consistency or ACID—and is poorly suited to stateful database partitioning.)*

> **ML Systems Structural Parallel (Non-Identical Mechanism):** Hot-key saturation in storage parallels hot-expert overload in MoE neural layers (`Vol 2 p. 273`). Storage fixes skewed deterministic hashes via key salting; MoE fixes skewed **learned router gates** via auxiliary load-balancing loss terms and per-expert capacity factors ($C = 1.25\text{–}1.5$).

---

## 4. Batch Dataflow Engines vs. Pipelined Streaming Infrastructure

### Why MapReduce Existed and How Dataflow Engines Improved It (`DDIA pp. 439–440, 444–445`)

- **Shared DFS & Preemption Economics (`pp. 439–440`):** Co-locating engines (`HBase`, `Impala`, batch) on a shared distributed filesystem (`HDFS`) avoids data movement compared to monolithic MPP databases. In Google's overcommitted mixed-priority datacenters, low-priority batch tasks faced `~5%/hour` preemption ($\implies$ **`>50%` chance of at least one failure** across `100` `10-minute` tasks), justifying MapReduce's aggressive per-task disk materialization so failed tasks restart independently rather than aborting whole jobs like in-memory MPP (`p. 440`).
- **Dataflow Optimizations (`Spark`, `Flink`, `Tez` — `pp. 444–445`):**
  1. Treat operators like **Unix pipes** rather than batch temp-files: downstream operators pipeline immediately as rows arrive (except global sorting, which must block on minimum key).
  2. Keep intermediate state in **memory or local disk** instead of 3-way replicated HDFS.
  3. Co-locate local consumers via shared memory buffers and reuse long-lived JVMs rather than spawning fresh JVMs per task.

### Streaming Topologies and the ML Serving Continuum (`DDIA pp. 490–491`; `Huyen pp. 108–109, 225–227`)

- **Transports & Execution (`Huyen pp. 108–109`; `DDIA p. 490`):** Contrast **pub/sub retained topic logs** (`Kafka`, `Kinesis`: durable log retention before archival to object stores like S3, re-readable by multiple subscribers) vs **directed message queues** (`RabbitMQ`, `RocketMQ`: delete upon consumer ack) vs ephemeral 1-to-1 cyclic actor frameworks (`DDIA p. 490`). Stateful streaming engines (`Flink`) maintain incremental rolling metrics (e.g., 30-day user engagement) far more efficiently than daily batch recomputations (`Huyen p. 109`).
- **Batch vs. Online vs. Streaming ML Features (`Huyen pp. 225–227`, `Figs 7-4..7-6`):** Clarifying overloaded production terminology (`Huyen p. 226`): both batch scoring and online services can run single or mini-batch inference; what separates **online prediction with batch features** (cached precomputed embeddings/tables) from **streaming prediction** (`DoorDash ETA`, `p. 227`: historical restaurant prep-time batch feature + live `10-min` streaming order/courier counts) is whether incoming event streams compute fresh **streaming features** at request time.

---

## 5. Event Time, Watermarks, Stragglers, and Clock Correction

Confusing **processing time** (wall clock when a consumer reads a record) with **event time** (timestamp when the action occurred; `DDIA pp. 490–493`, Star Wars release-order vs chronology analogy) breaks reproducibility: consumer restarts or queue catch-up creates artificial traffic spikes on processing-time windows (`Fig 11-7`).

- **Window Completion & Stragglers (`p. 492`):** Because streams are unbounded, late events arriving after a window closes force an explicit policy choice: (1) **drop stragglers** while emitting drop-rate metrics and alerts, or (2) **publish updated corrections** (retracting stale aggregates).
- **Watermarks / Punctuation (`p. 493`):** Special `"no events earlier than t"` messages advance window readiness; however, scaling across dynamic multi-producer fleets requires tracking every active producer's minimum frontier individually.
- **3-Timestamp Mobile Clock Calibration (`p. 493`):** Offline-buffered devices carry untrusted clocks. Logging three timestamps lets the server estimate device clock skew:
  1. $t_{\text{device,event}}$ (when event happened on device clock)
  2. $t_{\text{device,send}}$ (when device uploaded batch)
  3. $t_{\text{server,recv}}$ (when server received upload)  
  Estimated offset $\hat{\Delta} = t_{\text{server,recv}} - t_{\text{device,send}}$, applied as $t_{\text{true}} \approx t_{\text{device,event}} + \hat{\Delta}$—explicitly **assuming negligible upload latency** and **zero device clock drift between event and send**.

---

## 6. Versioned Stream Joins and Leakage-Free ML Feature Pipelines

| Join Pattern (`DDIA pp. 495–496, 498`) | Mechanics & State | Direct ML Pipeline Relevance |
|---|---|---|
| **Stream–Stream (Window) Join** | Indexes recent bounded window on session/request ID until partner event arrives (`p. 495`) | Pairs search queries with clicks—or **unclicked impressions**—preserving unbiased negative labels under click delay & out-of-order logs |
| **Stream–Table (Enrichment) Join** | Joins incoming event stream against a local key-value state copy kept fresh via Change Data Capture (**CDC changelog**, infinite retention window, `p. 496`) | Eliminates tail-latency remote DB RPCs on every inference/feature request |
| **Table–Table (Materialized View) Join** | Joins two CDC streams to maintain pre-aggregated serving views (`p. 496`) | Maintains materialized entity feature tables synchronously |
| **Slowly Changing Dimension (SCD) Versioned Join** | Every dimension update assigns a new **version ID**, and fact events stamp the exact version active at event time (**disabling log compaction**, `p. 498`) | **Prevents point-in-time feature leakage** (`Vol 2 pp. 210, 765`; Synthesis A §2): replaying historical events recovers the exact past feature state deterministically rather than leaking future values |

---

## 7. Fault Tolerance, Determinism, Checkpointing, and Idempotence

### Lineage Recomputation vs. Barrier Checkpointing (`DDIA pp. 444–445, 498–501`)

- **Spark RDD Lineage vs. Flink Snapshots (`p. 444`):** `Spark` records immutable partition transformation ancestry (recomputing lost partitions from upstream inputs or HDFS); `Flink` injects stream **checkpoint barriers** (`p. 499`) triggering periodic asynchronous snapshots of operator state without locking Spark Streaming's implicit `~1 s` processing-time microbatch window.
- **When Materialization Beats Recomputation (`p. 445`):** If intermediate artifacts are much smaller than inputs or CPU-expensive to regenerate, materialize them (analogous to selective activation checkpointing vs recompute in `Vol 2 p. 269`!).
- **Strict Determinism Hazard (`p. 445`):** Recomputing lost partitions that already streamed partial output downstream requires bitwise-deterministic operators—fixed PRNG seeds, deterministic map/hash iteration order, no reading of mutable wall clocks or external stores—otherwise recovery contradicts downstream state and forces cascading downstream restarts.

### From Internal "Effectively-Once" to External Atomic Idempotence (`DDIA pp. 498–501`)

Restarts inside batch jobs (`HDFS` staging) or microbatches/barrier-checkpoints (`Spark`/`Flink`) provide internal **effectively-once** (`"exactly-once"`) semantics, **which break the moment outputs leave the processor boundary** (DB writes, broker publishes, notifications cannot be rolled back on task retry; `p. 499`).

Two solutions exist across the boundary (`p. 500`):
1. **Restricted Internal Atomic Commit (`Dataflow`, `VoltDB`, `Kafka`):** Bundle consumer-offset advance, internal state mutation, and topic output into one amortized intra-framework atomic transaction (avoiding cross-system heterogeneous XA `2PC` overhead).
2. **Idempotence + Offset Tagging + Fencing (`p. 500`):** Convert non-idempotent side effects (e.g., `counter += 1`) into idempotent writes by persisting the source broker's **monotonic offset** alongside the target record and skipping already-applied offsets—subject to **four mandatory invariants**:
   - Ordered deterministic replay on failure (guaranteed by partitioned append logs like Kafka).
   - Purely deterministic operator logic (`p. 445`).
   - Single-writer ownership (no concurrent external updates to that row).
   - **Fencing tokens on failover (`pp. 301, 500`)** so a zombie node thought dead cannot overwrite newer updates after lease expiry.
- **State Recovery Architectures (`p. 501`):** Flink durable DFS snapshots (`HDFS`); Samza/Kafka Streams compacted changelog topics; VoltDB active replication; or direct short-window input replay (noting network vs NVMe disk speed evolves what is optimal). Compare directly to ML distributed training checkpoints (`Vol 2 pp. 217–218`: `T_write` storm mitigated by local NVMe staging + async PFS copy).

---

## 8. Reproducibility, Data Versioning, and Provenance End-to-End

Bridging `Huyen p. 191`, `Vol 2 p. 210`, `DDIA pp. 445, 498`, `note-skrub-dataop-dag`, `source-buneman-why-where`, and `source-mlinspect-debugging`:

1. **Why code Git != dataset versioning (`Huyen p. 191`):** Large binary datasets defeat line diffs and developer-local clones (`DVC` falls back to whole-directory checksums and file manifests); two branches of data $(X, Y)$ do not merge into valid state $Z$ for an already-trained model; `GDPR` erasure legally invalidates immutable historical snapshots; and GPU/framework nondeterminism breaks reproducibility even under fixed code + data digests.
2. **Immutable Artifact DAG Contract (`Vol 2 p. 210`; `note-skrub-dataop-dag`):** Every pipeline stage emits an immutable versioned artifact pinning input checksum, transform code commit, schema, and validation summary—forcing cluster managers to reject training launches whose shard hashes drift from declared manifests.
3. **Combined Provenance Architecture:** Immutable raw logs + deterministic dataflow operators (`DDIA pp. 445, 491`) + versioned SCD point-in-time joins (`DDIA p. 498`) + immutable training shard manifests (`Vol 2 p. 210`) + pipeline/model/environment tracking (`Huyen p. 191`) close the end-to-end lineage chain from production event ingestion back to auditable training and evaluation runs.


### Cross-Reference: Skewed Distributions and Correlated Pipeline Rows (`§8` Extension)

Pipeline replay bugs and unversioned feature joins degrade statistical inference downstream (`note-statistical-inference-experimental-reliability`):
- **Duplicate/correlated telemetry (`Blitzstein pp. 484–486`):** Retry-induced duplicate records ($X_i = Z$) violate IID assumptions and collapse naive sample standard errors ($S_n \to 0$ when identical copies dominate), complementing offset-tagged idempotence (`DDIA p. 500`) as a correctness requirement for ML telemetry logs.
- **Skewed operational latency/cost metrics (`Dekking Table 23.3`, p. 357):** Heavy-tailed distributions (`Par(2.1)`) cause nominal 95% large-sample CLT confidence intervals to under-cover (`0.849` at $n=100$), linking directly to observability quantile/skew auditing in `note-ml-engineering-experiment-evaluation-playbook` §9.

## Sources

- **Pages:** Designing Data-Intensive Applications, DDIA, [pdf pp. 104–120](obsidian://learningos-material?sha256=3480da3ae9a353067c574924e296bee55b63adfb4af43cbb852a98fdd91e0394&page=104)
- **Also used:** Designing Machine Learning Systems, designing-ml-systems.pdf, pdf pp. 85–102; MLSysBook Vol 2, pdf pp. 184–202
- **Checked:** the pages exist
- **History:** Canonical synthesis candidate prepared by the agent from DDIA, Huyen and MLSysBook; not yet Aram's synthesis.
