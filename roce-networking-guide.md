# RoCEv2 组网：AI Infra 视角

---

## 1. 基本概念

**RDMA**（Remote Direct Memory Access）允许网卡直接读写远端主机内存，绕过 CPU 和操作系统内核，实现极低延迟、极高吞吐。GPU 大模型训练的 AllReduce 通信量极大，必须用 RDMA 才能不让网络成为瓶颈。

**RoCEv1 vs RoCEv2：**

| | RoCEv1 | RoCEv2 |
|---|---|---|
| 封装 | Ethernet + IB GRH | UDP/IP + Ethernet |
| 可路由 | 否（二层限制） | 是（可跨子网） |

生产集群统一用 **RoCEv2**，不存在选择问题。

---

## 2. 架构设计

### 2.1 先算带宽需求

选型之前先算清楚需要多少带宽，避免过度或不足投资。

大模型训练的网络流量主要来自三种并行：

| 并行类型 | 通信操作 | 带宽敏感度 |
|----------|----------|-----------|
| 数据并行（DP） | AllReduce 梯度 | 高，与模型参数量正比 |
| 张量并行（TP） | AllReduce / All2All，每层都有 | 极高，对延迟敏感 |
| 流水线并行（PP） | 点对点 P2P，气泡期间 | 中，对带宽要求相对低 |

**粗略估算（以 LLaMA-70B 为例）：**

```
模型参数量：70B × 2 字节（BF16）= 140 GB
DP AllReduce 每步通信量：140 GB × 2 × (N-1)/N ≈ 280 GB（N 足够大时）
如果要在 1 秒内完成通信：需要 280 GB/s ≈ 2240 Gb/s 总带宽
32 台机器平摊：每台需要 70 Gb/s 出口带宽
```

单机 2× 100GbE = 200 Gb/s，已经够用；若加上 TP 的高频通信，则需要 8× 400GbE。

### 2.2 网卡选型

| 网卡 | 单口速率 | 典型配置 | 单机总带宽 |
|------|----------|----------|-----------|
| ConnectX-6 Dx | 100GbE | 2 张（双口） | 400 Gb/s |
| ConnectX-7 | 400GbE | 2 张（双口） | 1.6 Tb/s |
| ConnectX-7 | 400GbE | 8 张（单口） | 3.2 Tb/s |

网卡数量的选择依据：**每张 GPU 对应一个网口**是高密度训练的通用原则，8 卡服务器至少需要 8 个 RDMA 端口。

### 2.3 网络拓扑

#### 层次说明

GPU 集群的网络分三层，从上到下：

**核心层**：最顶层的交换机，负责连接多台汇聚交换机。小规模集群（几十台服务器）可以省略这一层；上千台规模才需要。

**汇聚层**：中间层，不直接连服务器，只负责把多个机架的接入交换机连在一起。相当于大楼的中央电梯井，各机架的流量都在这里汇集转发。

**接入层**：每个机架顶部的交换机，机架里所有服务器都插到它上面，是服务器流量的第一跳，相当于"这个机架的出入口"。

**机架**：数据中心里装服务器的铁柜子，通常一个机架放 10~20 台服务器。

**带宽不超发**：接入层上行带宽（连汇聚层）必须等于下行带宽（连服务器），否则所有服务器同时打满时上行严重拥塞。GPU 训练的 AllReduce 流量会打满所有链路，必须做到 **上行 = 下行**。

#### 标准三层拓扑

括号内速率均指**单个网口的带宽**，不是交换机总带宽。

```
                         ┌──────────────────┐
                         │    核心交换机    │  每口 400GbE
                         └────┬────────┬────┘
                              │        │
                   ┌──────────┘        └──────────┐
             ┌─────▼──────┐              ┌─────────▼──┐
             │  汇聚交换机 │              │  汇聚交换机 │  每口 400GbE
             └──┬───┬─────┘              └──┬────┬────┘
                │   │                       │    │
          ┌─────▼┐ ┌▼──────┐          ┌────▼─┐ ┌▼──────┐
          │接入层│ │ 接入层 │          │接入层│ │ 接入层 │  每口 400GbE
          │机架1 │ │ 机架2  │          │机架3 │ │ 机架4  │
          └──┬───┘ └──┬────┘          └──┬───┘ └──┬────┘
      双网口上联   双网口上联         双网口上联  双网口上联
      GPU服务器   GPU服务器          GPU服务器   GPU服务器
      (8卡 H800) (8卡 H800)         (8卡 H800) (8卡 H800)
```

每台 GPU 服务器用**两个网口**同时上联接入层交换机，单机有效带宽翻倍，同时一个网口故障不影响通信。

### 2.4 单平面 vs 双平面

**单平面**：每台服务器只接一套 RDMA 网络，所有网卡上联到同一组接入交换机。

**双平面**：每台服务器有两套完全独立的 RDMA 网络，接两组不同的接入和汇聚交换机，互不影响。

| | 单平面 | 双平面 |
|--|------|------|
| 成本 | 低 | 交换机数量翻倍 |
| 带宽 | 单套网络总带宽 | 理论翻倍 |
| 容错 | 一套故障全部中断 | 一套故障另一套可用 |
| 复杂度 | 低 | NCCL 需要正确配置用哪套网络 |

大规模生产集群推荐双平面，NCCL 通过 `NCCL_IB_HCA` 指定每套网络的网卡列表。

### 2.5 NUMA 和 PCIe 亲和性

这是 AI Infra 最容易忽视、影响又很大的问题。

**NUMA 节点**是什么：现代服务器通常有 2 颗物理 CPU，每颗 CPU 有自己直连的内存条。这两颗 CPU 各自管理的内存区域就叫一个 NUMA 节点（Non-Uniform Memory Access，非统一内存访问）。同一 NUMA 节点内访问内存很快；跨节点访问需要经过两颗 CPU 之间的互联总线（Intel 叫 UPI，AMD 叫 xGMI），速度慢、延迟高。

**PCIe**是什么：GPU 和网卡都插在服务器主板的 PCIe 插槽上，通过 PCIe 总线和 CPU 通信、传输数据。每颗 CPU 有自己直连的 PCIe 通道，GPU 0~3 通常连在 CPU 0 的 PCIe 上，GPU 4~7 连在 CPU 1 的 PCIe 上。

**亲和性**是什么：GPU 发送数据给网卡时，数据需要先到 CPU，再通过 PCIe 传给网卡。如果 GPU 和网卡挂在同一颗 CPU 下，数据走本地 PCIe，速度快；如果 GPU 挂在 CPU 0，网卡挂在 CPU 1，数据就要跨 CPU 传输，引入额外延迟和带宽损耗，最坏情况下吞吐下降 30% 以上。

一台 8 卡 GPU 服务器的典型拓扑：

```
        CPU 0（NUMA 节点 0）              CPU 1（NUMA 节点 1）
        ├── 内存 0（本地，快）            ├── 内存 1（本地，快）
        ├── PCIe：GPU 0~3               ├── PCIe：GPU 4~7
        └── PCIe：网卡 mlx5_0~3        └── PCIe：网卡 mlx5_4~7
                        ↑                               ↑
                    同一 CPU，                       同一 CPU，
                    访问本地内存快                    访问本地内存快
```

GPU 0 的数据应该走 mlx5_0~3，GPU 4 的数据应该走 mlx5_4~7，不要混用。

查看当前服务器的 GPU-网卡亲和关系：

```bash
nvidia-smi topo -m
```

输出中每对 GPU-网卡的关系有以下几种：

| 标记 | 含义 | 性能 |
|------|------|------|
| `PIX` | 同一个 PCIe Switch 下，距离最近 | 最好 |
| `NODE` | 同一个 NUMA 节点（同一颗 CPU）下 | 好 |
| `SYS` | 跨 NUMA 节点，需要经过 CPU 间互联总线 | 差，尽量避免 |

NCCL 配置时将网卡列表包含所有卡，NCCL 内部会根据 GPU 亲和性自动选择最近的网卡：

```bash
# 列出所有网卡，NCCL 会自动按亲和性分配
export NCCL_IB_HCA=mlx5_0,mlx5_1,mlx5_2,mlx5_3,mlx5_4,mlx5_5,mlx5_6,mlx5_7
```

如果 `nvidia-smi topo -m` 发现某张 GPU 和所有网卡都是 `SYS` 关系，说明服务器的硬件布局有问题，需要联系硬件团队确认 PCIe 接线是否正确。

### 2.6 对交换机的要求（需要网络团队配合确认）

作为 AI Infra，不需要自己配交换机，但需要确认网络团队已满足以下条件，否则 RDMA 性能会很差：

- **PFC（Priority Flow Control）已开启**：防止 RDMA 流量被丢包，无损网络的基础
- **ECN 已开启**：拥塞时发信号给发送端降速，防止 PFC 风暴
- **全链路无超发（1:1）**：ToR 上行带宽 = 下行带宽
- **全链路 MTU = 9000**（Jumbo Frame）：减少帧开销

---

## 3. 服务器配置

### 3.1 安装 MLNX_OFED 驱动

```bash
wget https://content.mellanox.com/ofed/MLNX_OFED-24.10-1.1.4.0/MLNX_OFED_LINUX-24.10-1.1.4.0-ubuntu22.04-x86_64.tgz
tar xf MLNX_OFED_LINUX-*.tgz && cd MLNX_OFED_LINUX-*/
./mlnxofedinstall --with-nvmf --with-nfsrdma --upstream-libs
```

### 3.2 确认网卡状态

```bash
ibstat
```

每张网卡每个端口应显示：

```
State: Active
Physical state: LinkUp
Rate: 400           # 单位 Gb/s
Link layer: Ethernet
```

`State: Down` 或 `Polling` 说明对端交换机端口未 UP，先查网线和交换机。

### 3.3 强制 RoCEv2

```bash
# mode 2 = RoCEv2，对每张网卡每个端口执行
cma_roce_mode -d mlx5_0 -p 1 -m 2
cma_roce_tos  -d mlx5_0 -p 1 -t 106   # DSCP 26 → TOS 106

# 持久化
cat > /etc/mlnx_roce_cfg.conf <<'EOF'
ROCE_MODE=RoCEv2
ROCE_TOS=106
EOF
```

查看 GID 表确认存在 RoCEv2 条目：

```bash
show_gids
# mlx5_0  1   3   fe80::...   192.168.10.1   v2   ens1f0
#                 ↑ index 3                  ↑ 这里是 v2 才对
```

**记住 GID Index**（通常是 3），NCCL 配置时要用。

### 3.4 PFC 和 DSCP 标记

```bash
# 在优先级 3 开启 PFC
mlnx_qos -i ens1f0 --pfc 0,0,0,1,0,0,0,0

# RDMA 流量打上 DSCP 26，信任 DSCP 标记
mlnx_qos -i ens1f0 --dscp2prio=set,26,3 --trust=dscp
```

### 3.5 MTU

```bash
ip link set ens1f0 mtu 9000   # 对每张 RDMA 网卡执行
```

### 3.6 IRQ 亲和性

```bash
/opt/mellanox/iproute2/sbin/mlnx_affinity.sh start ens1f0
```

### 3.7 内核参数

```bash
cat >> /etc/sysctl.conf <<'EOF'
net.core.rmem_max = 536870912
net.core.wmem_max = 536870912
net.core.netdev_max_backlog = 250000
vm.zone_reclaim_mode = 0
kernel.numa_balancing = 0
EOF
sysctl -p
```

---

## 4. NCCL 配置

```bash
export NCCL_IB_DISABLE=0                                          # 启用 RDMA
export NCCL_IB_GID_INDEX=3                                        # 与 show_gids 结果一致
export NCCL_IB_HCA=mlx5_0,mlx5_1,mlx5_2,mlx5_3,mlx5_4,mlx5_5,mlx5_6,mlx5_7
export NCCL_IB_TC=106                                             # TOS，与 cma_roce_tos 一致
export NCCL_IB_SL=3                                               # CoS 3，与 PFC 优先级一致
export NCCL_SOCKET_IFNAME=ens1f0                                  # fallback TCP 走哪个口
export NCCL_DEBUG=INFO                                            # 调试时开，生产关
```

确认日志中出现 `RoCE` 字样说明走通：

```
[0] NCCL INFO NET/IB : Using [0]mlx5_0:1/RoCE [1]mlx5_1:1/RoCE ...
```

若出现 `NET/Socket` 说明在走 TCP fallback，性能会差一个数量级，需要排查。

---

## 5. 测试最佳实践

核心原则：**直接跑 NCCL，出了问题再用 perftest 定位到具体哪层**。不要上来就逐张网卡测，那是出问题后的排查手段，不是日常验收流程。

安装依赖：

```bash
apt install perftest
git clone https://github.com/NVIDIA/nccl-tests
cd nccl-tests && make MPI=1 CUDA_HOME=/usr/local/cuda
```

---

### 第一步：确认所有网卡正常（1 分钟）

```bash
ibstat | grep -E "State|Rate|Link layer"
```

所有网卡应显示 `State: Active`、`Rate: 400`（按实际网卡速率）、`Link layer: Ethernet`。有任何一张不是 Active，先查网线和交换机，不用往下测了。

---

### 第二步：两台机器跑双向带宽（5 分钟）

选任意两台机器，测单条链路是否正常：

```bash
# node02（server）
ib_write_bw -d mlx5_0 -x 3 --report-gbits --duration 30 -b

# node01（client）
ib_write_bw -d mlx5_0 -x 3 --report-gbits --duration 30 -b <node02_IP>
```

看 `BW average`：

| 网卡 | 期望值（双向） |
|------|---------------|
| ConnectX-6 Dx 100GbE | ≥ 185 Gb/s |
| ConnectX-7 400GbE | ≥ 760 Gb/s |

低于期望值说明单机配置有问题（MTU、RoCEv2 模式、PFC），先修好再继续。

---

### 第三步：NCCL AllReduce 全网压测（核心验收）

hostfile 列出所有节点：

```
192.168.10.1 slots=8
192.168.10.2 slots=8
192.168.10.3 slots=8
192.168.10.4 slots=8
```

```bash
# mpirun 参数说明：
#   -np 32              总进程数 = 节点数 × 每节点 GPU 数（4 节点 × 8 GPU = 32）
#   --hostfile hostfile 节点列表文件，slots=8 表示该节点跑 8 个进程
#   -x KEY=VALUE        把环境变量透传给所有节点的所有进程，每个变量写一个 -x
#
# all_reduce_perf 参数说明：
#   -b 1G   起始消息大小 1GB
#   -e 8G   结束消息大小 8GB
#   -f 2    步进倍数，即测 1G → 2G → 4G → 8G
#   -g 1    每个进程使用 1 张 GPU
#   -c 1    验证计算结果正确性（调试时可改 -c 0 跳过验证加快速度）
mpirun -np 32 --hostfile hostfile \
  -x NCCL_IB_DISABLE=0 \
  -x NCCL_IB_GID_INDEX=3 \
  -x NCCL_IB_HCA=mlx5_0,mlx5_1,mlx5_2,mlx5_3,mlx5_4,mlx5_5,mlx5_6,mlx5_7 \
  -x NCCL_IB_TC=106 -x NCCL_IB_SL=3 \
  ./build/all_reduce_perf -b 1G -e 8G -f 2 -g 1 -c 1
```

看 `busbw` 列（已折算通信系数，是最终网络质量的核心指标）：

| 配置 | busbw 期望值 |
|------|-------------|
| 每节点 2× 100GbE | ≥ 170 GB/s |
| 每节点 8× 400GbE | ≥ 300 GB/s |

**这一步是真正的验收标准，前两步都是为这步服务的。**

---

### 第四步：压测时监控丢包（与第三步同时进行）

第三步跑着的同时，在任意节点开另一个终端：

```bash
watch -n 2 "ethtool -S ens1f0 | grep rx_discards"
```

压测全程 `rx_discards` 必须为 0，有增长说明 PFC 没生效，联系网络团队处理。

---

### 结论与后续

| 测试结果 | 下一步 |
|----------|--------|
| 第一步失败 | 查网线、交换机端口、驱动安装 |
| 第二步失败 | 查 MTU、RoCEv2 模式（`show_gids`）、PFC 配置 |
| 第三步 busbw 低但第二步正常 | 查 NUMA 亲和性、NCCL 是否走了 TCP fallback |
| 第四步有丢包 | 联系网络团队确认交换机 PFC/ECN 配置 |
| 全部通过 | 验收完成，可以跑训练 |

## 6. 性能排查

按症状分层排查，从最外层开始向内缩小范围。

### 6.1 训练 MFU 低，怀疑网络是瓶颈

先确认网络是否真的是瓶颈，而不是显存、计算或数据加载的问题：

```bash
# 开启 NCCL 时间统计
export NCCL_ALGO=Tree          # 强制用 Tree，便于观察
export NCCL_TIMING=1

# 或者用 Nsight Systems 抓 timeline，看 ncclAllReduce 占总步时的比例
nsys profile -t cuda,nvtx python train.py
```

如果 AllReduce 占总步时 < 20%，网络不是瓶颈，往计算侧查。如果 > 40%，网络是主要瓶颈。

---

### 6.2 NCCL AllReduce busbw 低于期望值

**第一步：确认走的是 RDMA 还是 TCP**

```bash
NCCL_DEBUG=INFO python -c "import torch; torch.distributed.init_process_group(...)"
```

日志中应有：

```
NET/IB : Using [0]mlx5_0:1/RoCE ...   ← 正常
NET/Socket : Using ...                  ← 在走 TCP，性能会差 10 倍
```

走 TCP 的常见原因：
- `NCCL_IB_DISABLE=1` 没清掉
- 防火墙拦截了 UDP 4791（RoCEv2 端口）
- `NCCL_IB_GID_INDEX` 设置错了，RDMA 建连失败后 fallback

```bash
# 检查防火墙
iptables -L -n | grep 4791
# 或
nft list ruleset | grep 4791
```

**第二步：单对网卡点对点是否正常**

按 5.2 节跑 `ib_write_bw`，如果单对也跑不满，问题在单机配置层面。

**第三步：多网卡并发是否有衰减**

按 5.3 节跑，如果并发后某些卡带宽下降：

- `nvidia-smi topo -m` 查 GPU-NIC 亲和性，有 `SYS`（跨 NUMA）的 NIC 和 GPU 组合是性能杀手
- 检查 PCIe 带宽是否打满：`pcm-pcie` 或 `perf stat -e ...`

---

### 6.3 ib_write_bw 跑不满线速

按以下顺序逐一检查：

**1. GID Index 是否对应 RoCEv2**

```bash
show_gids | grep mlx5_0
# 确认 type 列是 v2，记录 index 编号
```

如果用了 RoCEv1 的 GID（type 为 v1），带宽约为线速的 50%，改 `-x` 参数为正确 index。

**2. MTU 是否为 9000**

```bash
ip link show ens1f0 | grep mtu
# 应该看到 mtu 9000
```

MTU 未设会导致分片，带宽损耗明显。

**3. PFC 是否生效，有无丢包**

```bash
# 压测时在另一个终端监控
watch -n 1 "ethtool -S ens1f0 | grep -E 'rx_discards|tx_discards|rx_errors'"
```

`rx_discards` 在压测中有增长，说明有丢包，PFC 没有完全生效。联系网络团队确认交换机侧 PFC 配置。

**4. 是否真的走了 RDMA**

```bash
# 压测时观察网卡流量
watch -n 1 "ethtool -S ens1f0 | grep -E 'rx_bytes|tx_bytes'"
```

如果网卡流量没动，说明流量没走这张卡，检查 `NCCL_IB_HCA` 或 `-d` 参数。

---

### 6.4 延迟高或抖动大

**正常延迟参考：**同机架 ≤ 2 μs，跨 ToR ≤ 3 μs，跨 Spine ≤ 5 μs。

若 `t_typical` 超出范围或 `t_max` 远大于 `t_typical`：

**1. 有丢包导致重传**

```bash
ethtool -S ens1f0 | grep discards
```

丢包会触发 RDMA 重传，延迟从 μs 级跳到 ms 级。根因是 PFC 未生效，联系网络团队。

**2. CPU 干扰**

```bash
# 检查是否有其他进程占用 CPU 导致中断处理延迟
top -H -p $(pgrep -f ib_write_lat)
```

IRQ 亲和性未配置时，网卡中断可能跨 NUMA 处理，引入额外延迟。

**3. 测试方法问题**

延迟测试要用小包（默认 2 字节），不要用大包。大包测的是带宽，不是延迟：

```bash
ib_write_lat -d mlx5_0 -x 3 -s 2 -n 10000
```

---

### 6.5 部分节点带宽持续偏低

同一批机器，个别节点的 `ib_write_bw` 总是比其他节点低：

```bash
# 检查该节点网卡的错误计数
ethtool -S ens1f0 | grep -E 'error|drop|discard'

# 检查网卡固件版本（版本不一致可能有 bug）
ibv_devinfo | grep fw_ver

# 查看该节点的 PCIe 错误
dmesg | grep -i 'pcie\|aer\|mlx'
```

常见原因：网线或光模块问题（物理层）、网卡固件版本不一致、该节点对应的交换机端口有问题。

---

### 6.6 多机 AllReduce 随节点数增加带宽下降过快

单对节点带宽正常，但 8 节点、32 节点时 busbw 大幅下降：

这通常是**网络拓扑层面的问题**，AI Infra 侧能做的：

```bash
# 确认 NCCL 用了最优算法
export NCCL_ALGO=Ring          # Ring AllReduce 对带宽利用率最高
export NCCL_PROTO=Simple       # Simple 协议开销最低

# 检查节点是否均匀分布在不同 ToR（避免所有节点在同一个 ToR 造成上行拥塞）
# 查看各节点的 IP 分配，推断所在机架
```

如果同一个 ToR 下的节点之间通信正常，跨 ToR 带宽下降，说明 ToR ↔ Spine 链路有超发，需要网络团队介入。

---

## 7. 检查清单

**服务器侧（AI Infra 负责）：**
- [ ] MLNX_OFED 版本一致，所有节点相同
- [ ] 所有网卡 `ibstat` 显示 `Active / LinkUp`
- [ ] `cma_roce_mode` 已设为 2（RoCEv2）
- [ ] `show_gids` 有 v2 条目，GID Index 已记录
- [ ] 全链路 MTU = 9000
- [ ] PFC 优先级 3 已开启，DSCP 26 → priority 3
- [ ] IRQ 亲和性已绑定到对应 NUMA 节点
- [ ] `nvidia-smi topo -m` 确认 GPU-NIC 无跨 NUMA 配对

**测试结果（验收标准）：**
- [ ] 单机回环：每张网卡 ≥ 线速 × 95%
- [ ] 双机点对点：带宽 ≥ 线速 × 95%，同机架延迟 ≤ 2 μs
- [ ] 双机多网卡并发：各卡带宽衰减 < 5%
- [ ] NCCL AllReduce 日志确认走 `RoCE`，无 `Socket` fallback
- [ ] NCCL busbw 达到期望值，压测期间 `rx_discards` 为 0

**需要网络团队确认：**
- [ ] 全链路 PFC priority 3 已开启
- [ ] 全链路 ECN 已开启
- [ ] ToR ↔ Spine 超发比 1:1（非阻塞）
- [ ] 交换机侧 MTU = 9214
