# 部署文档

> 覆盖：组件说明 → 部署前准备 → 按节点角色安装 → 配置 → 启动 → 存储网络 → 验收 → REST API

---

## 1. 组件说明

### 1.1 Slurm 自身组件

| 组件 | 部署节点 | 作用 |
|------|---------|------|
| **slurmctld** | mgmt01（主）mgmt02（备）| 集群大脑。接收作业提交、决定作业在哪个节点运行、维护节点/作业状态。所有 `sbatch/sinfo/squeue` 命令都与它通信。 |
| **slurmd** | 每台计算节点 | 节点守护进程。接受 slurmctld 的作业分配，启动作业进程、cgroup 资源隔离、执行 Prolog/Epilog，定期上报节点状态。 |
| **slurmdbd** | db01 | 数据库守护进程。将作业历史、资源用量、账号配额写入 MariaDB。`sacct/sreport/sshare` 的数据来源，FairShare 配额系统的后端。 |
| **slurmrestd** | mgmt01 | REST API 服务。提供 HTTP/JSON 接口，供运维平台、Web 门户、自动化脚本集成，是平台化运维的核心入口。 |
| **客户端工具** | login01/02 | `sbatch/srun/squeue/sinfo/sacct` 等命令行工具，用户通过登录节点提交和查看作业。不运行任何守护进程。 |

### 1.2 依赖组件

| 组件 | 作用 | 缺少会怎样 |
|------|------|----------|
| **Munge** | 集群内身份认证。所有节点共享同一密钥，每条 Slurm 消息附带 Munge 凭证，防止伪造指令。 | 节点无法通信，集群完全不可用 |
| **MariaDB** | 存储 accounting 数据（作业历史、用量、账号树、配额），由 slurmdbd 独占访问。 | 无法统计用量、无法配额管控、FairShare 失效 |
| **NVIDIA DCGM** | GPU 健康监控（温度、ECC 错误、XID、NVLink 状态），供 Prometheus 采集和 NHC 调用。 | 无 GPU 深度监控，无法提前发现 GPU 故障 |
| **NHC** | 节点健康检查。Slurm 每 5 分钟调用一次，检查失败自动将节点置为 drain，阻止新作业调度到故障节点。 | 坏节点继续接收作业，作业莫名失败 |
| **MLNX_OFED** | InfiniBand 驱动栈，提供 RDMA 能力，是 NCCL 高带宽通信的基础。 | 多节点训练退化为 TCP，训练速度大幅下降 |
| **NFS 客户端** | 挂载共享存储（/home、/data）。 | 用户无法访问家目录和训练数据 |

### 1.3 监控组件

| 组件 | 部署节点 | 作用 |
|------|---------|------|
| **Prometheus** | mgmt01 | 采集并存储所有指标 |
| **DCGM Exporter** | 每台计算节点 | 将 GPU 指标暴露为 Prometheus 格式（端口 9400）|
| **Node Exporter** | 每台计算节点 | 将系统指标（CPU/内存/磁盘）暴露给 Prometheus（端口 9100）|
| **Slurm Exporter** | mgmt01 | 将作业队列、节点状态暴露给 Prometheus |
| **Grafana** | mgmt01 | 可视化仪表板 |
| **AlertManager** | mgmt01 | 告警路由（钉钉/企微/邮件）|

---

## 2. 节点角色与安装清单

### 2.1 节点规划

| 主机名 | IP | 角色 | 需安装的组件 |
|--------|-----|------|------------|
| mgmt01 | 10.0.0.1 | 主管理节点 | Munge、Slurm（slurmctld + slurmrestd）、Prometheus、Grafana |
| mgmt02 | 10.0.0.2 | 备管理节点 | Munge、Slurm（slurmctld 备）|
| db01 | 10.0.0.3 | 数据库节点 | Munge、MariaDB、slurmdbd |
| login01 | 10.0.0.4 | 登录节点 | Munge、Slurm 客户端工具（**不运行 slurmd**）|
| login02 | 10.0.0.5 | 登录节点 | Munge、Slurm 客户端工具（**不运行 slurmd**）|
| gpu[001-125] | 10.10.0.x | 计算节点 | Munge、Slurm（slurmd）、DCGM、Node Exporter、NHC |

### 2.2 部署顺序

```
Step 1  所有节点    系统初始化（swap/内核参数/时间同步/账号）
Step 2  所有节点    安装 Munge + 分发密钥
Step 3  db01        安装 MariaDB + slurmdbd
Step 4  mgmt01/02   安装 slurmctld + slurmrestd
Step 5  login01/02  安装 Slurm 客户端工具
Step 6  gpu001-125  安装 slurmd + DCGM + NHC
Step 7  所有节点    分发配置文件（slurm.conf 等）
Step 8  按序启动    slurmdbd → slurmctld → slurmd
Step 9  验收        提交测试作业、验证 API
```

---

## 3. 所有节点：系统初始化

> 通过 Ansible 批量执行，节省重复操作。

```bash
# ── 关闭 swap（GPU 训练必须，swap 会导致性能抖动）──
swapoff -a
sed -i '/swap/d' /etc/fstab

# ── 关闭防火墙（集群内网）──
systemctl disable --now ufw
systemctl disable --now apparmor

# ── 内核参数调优 ──
cat > /etc/sysctl.d/99-slurm.conf << 'EOF'
# 网络缓冲区（大模型训练需要大 socket buffer）
net.core.rmem_max = 134217728
net.core.wmem_max = 134217728
net.ipv4.tcp_rmem = 4096 87380 134217728
net.ipv4.tcp_wmem = 4096 65536 134217728

# RDMA/IB 多路径
net.ipv4.conf.all.rp_filter = 0
net.ipv4.conf.default.rp_filter = 0

# 大页内存
vm.nr_hugepages = 2048
vm.overcommit_memory = 1

# 最大 pid 数（1000 GPU 节点进程数多）
kernel.pid_max = 4194304
EOF
sysctl --system

# ── 时间同步（偏差 > 1s 会导致 Munge 认证失败）──
apt-get install -y chrony
# mgmt01 /etc/chrony.conf 追加：allow 10.0.0.0/8
# 其他节点 /etc/chrony.conf 追加：server mgmt01 iburst
systemctl enable --now chrony

# ── 统一 UID/GID（所有节点必须一致，否则 NFS 文件权限混乱）──
groupadd -g 1001 slurm
useradd  -u 1001 -g 1001 -M -s /sbin/nologin slurm
groupadd -g 1002 munge
useradd  -u 1002 -g 1002 -M -s /sbin/nologin munge

# ── /etc/hosts（或配置 DNS）──
cat >> /etc/hosts << 'EOF'
10.0.0.1  mgmt01
10.0.0.2  mgmt02
10.0.0.3  db01
10.0.0.4  login01
10.0.0.5  login02
10.10.0.1  gpu001
10.10.0.2  gpu002
# ... 依此类推到 gpu125
EOF
```

---

## 4. 所有节点：安装 Munge

**Munge 是整个集群的认证基础，必须最先安装，且所有节点密钥完全一致。**

```bash
# ── 所有节点安装 ──
ansible all -m apt -a "name=munge,libmunge-dev state=present"

# ── 仅在 mgmt01 生成密钥（只生成一次）──
dd if=/dev/urandom bs=1 count=1024 > /etc/munge/munge.key
chown munge:munge /etc/munge/munge.key
chmod 400 /etc/munge/munge.key

# ── 分发到所有节点（密钥必须完全一致）──
ansible all -m copy -a \
  "src=/etc/munge/munge.key dest=/etc/munge/munge.key owner=munge group=munge mode=0400"

# ── 所有节点启动 ──
ansible all -m systemd -a "name=munge state=started enabled=yes"

# ── 验证（应返回 STATUS: Success）──
munge -n | unmunge
munge -n | ssh gpu001 unmunge
```

---

## 5. db01：安装 MariaDB + slurmdbd

```bash
# ── 安装 MariaDB ──
apt-get install -y mariadb-server
mysql_secure_installation   # 设置 root 密码，移除测试库

# ── 性能调优 ──
cat > /etc/mysql/mariadb.conf.d/99-slurm.cnf << 'EOF'
[mysqld]
# 缓冲池：建议内存的 50-70%（db01 内存 256GB 则设 128G）
innodb_buffer_pool_size = 32G
innodb_log_file_size = 2G
innodb_lock_wait_timeout = 900
max_allowed_packet = 64M
max_connections = 500
# 二进制日志（用于故障恢复）
log_bin = /var/log/mysql/mysql-bin.log
expire_logs_days = 7
EOF
systemctl restart mariadb

# ── 创建 Slurm 专用数据库 ──
mysql -u root -p << 'SQL'
CREATE DATABASE slurm_acct_db;
CREATE USER 'slurm'@'localhost' IDENTIFIED BY '<YOUR_DB_PASSWORD>';
GRANT ALL ON slurm_acct_db.* TO 'slurm'@'localhost';
FLUSH PRIVILEGES;
SQL

# 供备份脚本使用，避免密码暴露在命令行
cat > /root/.my.cnf << 'EOF'
[client]
user=slurm
password=<YOUR_DB_PASSWORD>
host=localhost
EOF
chmod 600 /root/.my.cnf

# ── 安装 slurmdbd（OpenHPC 仓库）──
wget https://github.com/openhpc/ohpc/releases/download/v2.x/ohpc-release-2-1.ubuntu22.noarch.deb
dpkg -i ohpc-release-*.deb && apt-get update
apt-get install -y ohpc-slurm-server   # 包含 slurmdbd

# ── 配置 slurmdbd.conf ──
cat > /etc/slurm/slurmdbd.conf << 'EOF'
AuthType=auth/munge
DbdHost=db01
DbdPort=6819
SlurmUser=slurm
LogFile=/var/log/slurm/slurmdbd.log
PidFile=/run/slurm/slurmdbd.pid

StorageType=accounting_storage/mysql
StorageHost=localhost
StorageUser=slurm
StoragePass=<YOUR_DB_PASSWORD>
StorageDB=slurm_acct_db

# 数据保留策略
PurgeEventAfter=12months
PurgeJobAfter=12months
PurgeStepAfter=6months
PurgeUsageAfter=24months
EOF
chmod 600 /etc/slurm/slurmdbd.conf
chown slurm:slurm /etc/slurm/slurmdbd.conf

mkdir -p /var/log/slurm /run/slurm
chown slurm:slurm /var/log/slurm /run/slurm
```

---

## 6. mgmt01/02：安装 slurmctld + slurmrestd

```bash
# ── 安装 Slurm（含 slurmctld、slurmrestd）──
# 需要从源码编译以启用 slurmrestd，OpenHPC 包不含此组件

SLURM_VER=23.11.4
apt-get install -y build-essential libmunge-dev libssl-dev libpam0g-dev \
  libnuma-dev libhwloc-dev libhttp-parser-dev libyaml-dev libjson-c-dev \
  libdbus-1-dev libmariadb-dev python3-dev pkg-config wget

cd /tmp
wget https://download.schedmd.com/slurm/slurm-${SLURM_VER}.tar.bz2
tar xjf slurm-${SLURM_VER}.tar.bz2 && cd slurm-${SLURM_VER}

./configure \
  --prefix=/usr \
  --sysconfdir=/etc/slurm \
  --with-munge \
  --with-mysql_config \
  --enable-pam \
  --with-hwloc \
  --with-numa \
  --with-json \
  --with-yaml \
  --enable-slurmrestd

# --enable-slurmrestd：生产环境必须，REST API 依赖此选项

make -j$(nproc) && make install

# ── 目录和权限 ──
mkdir -p /etc/slurm /var/log/slurm /var/spool/slurm/ctld /run/slurm
chown -R slurm:slurm /var/log/slurm /var/spool/slurm /run/slurm

# ── systemd 服务文件 ──
cp /tmp/slurm-${SLURM_VER}/etc/slurmctld.service /etc/systemd/system/
systemctl daemon-reload

# ── JWT 密钥（slurmrestd 认证必须）──
openssl genrsa -out /etc/slurm/jwt_hs256.key 2048
chown slurm:slurm /etc/slurm/jwt_hs256.key
chmod 600 /etc/slurm/jwt_hs256.key

# 同步到 mgmt02（HA 备机必须一致）
scp /etc/slurm/jwt_hs256.key mgmt02:/etc/slurm/jwt_hs256.key
ssh mgmt02 "chown slurm:slurm /etc/slurm/jwt_hs256.key && chmod 600 /etc/slurm/jwt_hs256.key"

# ── 安装 slurmrestd systemd 服务 ──
cat > /etc/systemd/system/slurmrestd.service << 'EOF'
[Unit]
Description=Slurm REST API Daemon
After=network.target munge.service slurmctld.service
Requires=slurmctld.service

[Service]
Type=simple
User=slurm
Group=slurm
ExecStart=/usr/sbin/slurmrestd \
  -a rest_auth/jwt \
  -s openapi/v0.0.40 \
  -s openapi/dbv0.0.40 \
  127.0.0.1:6820
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
```

---

## 7. login01/02：安装 Slurm 客户端工具

> 登录节点是用户 SSH 入口，只需客户端命令，**不运行 slurmd 守护进程，不参与计算**。

```bash
# ── 安装客户端工具（OpenHPC 包含所有命令行工具）──
wget https://github.com/openhpc/ohpc/releases/download/v2.x/ohpc-release-2-1.ubuntu22.noarch.deb
dpkg -i ohpc-release-*.deb && apt-get update
apt-get install -y ohpc-slurm-client   # 含 sbatch/srun/squeue/sinfo/sacct 等

# ── 明确禁止 slurmd 启动（登录节点不参与计算）──
systemctl disable slurmd 2>/dev/null || true
systemctl stop    slurmd 2>/dev/null || true

# ── 验证 ──
sinfo          # 能看到集群分区和节点状态
squeue         # 能看到队列
sbatch --version
```

**login02 同步：**

```bash
# 在 login01 执行完毕后，login02 重复以上步骤
# munge.key 已由 Ansible 统一分发，slurm.conf 通过 NFS 软链接（下一步配置）
ssh login02 "sinfo | head -3"   # 验证 login02 也正常
```

**常见报错：**

| 现象 | 原因 | 解决 |
|------|------|------|
| `error: slurm_receive_msg ... authenticate` | munge key 不一致 | 重新从 mgmt01 scp，重启 munge |
| `error: resolve_ctls_from_dns_srv` | slurm.conf 不存在或 SlurmctldHost 错误 | 检查 `/etc/slurm/slurm.conf` |
| `Batch job submission failed: Invalid account` | 用户未在 slurmdbd 创建账号 | `sacctmgr add user`（见 ops.md §1.4）|
| `command not found: sbatch` | 客户端包未安装 | 重新执行本节 |

---

## 8. gpu[001-125]：安装 slurmd + DCGM + NHC

```bash
# ── 安装 slurmd（OpenHPC）──
wget https://github.com/openhpc/ohpc/releases/download/v2.x/ohpc-release-2-1.ubuntu22.noarch.deb
dpkg -i ohpc-release-*.deb && apt-get update
apt-get install -y ohpc-slurm-client   # ohpc-slurm-client 包含 slurmd

# ── 目录权限 ──
mkdir -p /var/spool/slurmd /var/log/slurm /run/slurm
chown slurm:slurm /var/spool/slurmd /var/log/slurm /run/slurm

# ── DCGM（GPU 深度监控）──
wget https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2204/x86_64/cuda-keyring_1.1-1_all.deb
dpkg -i cuda-keyring_1.1-1_all.deb && apt-get update
apt-get install -y datacenter-gpu-manager
systemctl enable --now nvidia-dcgm
dcgmi discovery -l   # 应列出 8 块 A800

# ── DCGM Exporter（Prometheus 指标，端口 9400）──
# 下载：https://github.com/NVIDIA/dcgm-exporter/releases
cp dcgm-exporter /usr/local/bin/
cat > /etc/systemd/system/dcgm-exporter.service << 'EOF'
[Unit]
Description=DCGM Exporter
After=nvidia-dcgm.service
[Service]
ExecStart=/usr/local/bin/dcgm-exporter
Restart=always
[Install]
WantedBy=multi-user.target
EOF
systemctl enable --now dcgm-exporter

# ── Node Exporter（系统指标，端口 9100）──
cp node_exporter /usr/local/bin/
cat > /etc/systemd/system/node-exporter.service << 'EOF'
[Unit]
Description=Node Exporter
[Service]
ExecStart=/usr/local/bin/node_exporter
Restart=always
[Install]
WantedBy=multi-user.target
EOF
systemctl enable --now node-exporter

# ── NHC（节点健康检查）──
apt-get install -y lbnl-nhc

cat > /etc/nhc/nhc.conf << 'EOF'
# GPU 数量（A800 每节点 8 块）
* || check_nv_gpu_count 8

# IB 链路（400Gb HDR）
* || check_hw_ib 400

# NFS 挂载
* || check_fs_mount /home nfs
* || check_fs_mount /data nfs

# Slurm 守护进程
* || check_ps_service slurmd
* || check_ps_service munge
EOF

# ── InfiniBand（MLNX_OFED）──
# 从 Mellanox 官网下载对应版本
./mlnxofedinstall --force --with-nfsrdma --enable-gds
/etc/init.d/openibd restart
ibstat   # 应显示 State: Active, Physical state: LinkUp, Rate: 400
```

---

## 9. 配置文件分发

> 推荐将 slurm.conf 存放在 NFS `/data/slurm-conf/`，所有节点软链接，**改一处全集群生效**。

```bash
# ── 在 mgmt01 创建配置目录（NFS 上）──
mkdir -p /data/slurm-conf
# 写入配置文件（见下方各节）

# ── 所有节点软链接（Ansible 批量执行）──
ansible all -m file -a \
  "src=/data/slurm-conf/slurm.conf dest=/etc/slurm/slurm.conf state=link"
ansible all -m file -a \
  "src=/data/slurm-conf/gres.conf dest=/etc/slurm/gres.conf state=link"
ansible all -m file -a \
  "src=/data/slurm-conf/cgroup.conf dest=/etc/slurm/cgroup.conf state=link"
```

### 9.1 slurm.conf

```ini
# ── 集群标识 ──
ClusterName=gpu-cluster
SlurmctldHost=mgmt01
SlurmctldHost=mgmt02          # HA 备机

# ── 认证（JWT 用于 REST API）──
AuthType=auth/munge
CryptoType=crypto/munge
AuthAltTypes=auth/jwt
AuthAltParameters=jwt_key=/etc/slurm/jwt_hs256.key

# ── 调度 ──
SchedulerType=sched/backfill
SchedulerParameters=bf_max_job_user=50,bf_resolution=30,bf_window=10080
SelectType=select/cons_tres
SelectTypeParameters=CR_Core_Memory

# ── 优先级（FairShare 多因子）──
PriorityType=priority/multifactor
PriorityWeightFairshare=10000
PriorityWeightAge=1000
PriorityWeightJobSize=1000
PriorityWeightQOS=2000
PriorityDecayHalfLife=1-0        # 历史用量 1 天半衰减
PriorityUsageResetPeriod=MONTHLY

# ── 抢占 ──
PreemptType=preempt/qos
PreemptMode=REQUEUE
PreemptParameters=send_user_signal=SIGTERM,gracetime=300

# ── Accounting（生产必须开启）──
AccountingStorageType=accounting_storage/slurmdbd
AccountingStorageHost=db01
AccountingStoragePort=6819
AccountingStorageTRES=gres/gpu
# 注意：AccountingStoragePass 仅配置在 slurmdbd.conf 中，slurm.conf 不需要
JobAcctGatherType=jobacct_gather/cgroup
JobAcctGatherFrequency=30

# ── cgroup 资源隔离 ──
TaskPlugin=task/cgroup,task/affinity
CgroupPlugin=cgroup/v2
# 注意：ConstrainCores/ConstrainRAMSpace/ConstrainDevices 等参数
# 在 cgroup.conf 中配置（见 §9.3），slurm.conf 中无需重复

# ── GPU GRES ──
GresTypes=gpu

# ── Prolog/Epilog ──
Prolog=/etc/slurm/prolog.sh
Epilog=/etc/slurm/epilog.sh
PrologFlags=Contain

# ── 节点健康检查 ──
HealthCheckProgram=/usr/sbin/nhc
HealthCheckInterval=300
HealthCheckNodeState=ANY

# ── 拓扑感知（IB Fat-Tree）──
TopologyPlugin=topology/tree

# ── MPI 后端 ──
MpiDefault=pmix_v4

# ── 日志 ──
SlurmctldLogFile=/var/log/slurm/slurmctld.log
SlurmdLogFile=/var/log/slurm/slurmd.log
SlurmctldDebug=info
SlurmdDebug=info

# ── 路径 ──
SlurmctldPidFile=/run/slurm/slurmctld.pid
SlurmdPidFile=/run/slurm/slurmd.pid
SlurmdSpoolDir=/var/spool/slurmd
StateSaveLocation=/data/slurm/state   # 共享存储，HA 故障切换依赖此目录

# ── 超时 ──
SlurmctldTimeout=120
SlurmdTimeout=300
ReturnToService=2                      # 节点恢复后自动重新上线
KillWait=30

# ── 计算节点（先在一台节点运行 `slurmd -C` 获取实际值）──
NodeName=gpu[001-125] \
  Sockets=2 CoresPerSocket=52 ThreadsPerCore=2 \
  RealMemory=1980000 \
  Gres=gpu:a800:8 \
  TmpDisk=3000000 \
  Features=a800,infiniband \
  State=UNKNOWN

# ── 分区 ──
PartitionName=gpu \
  Nodes=gpu[001-125] Default=YES \
  MaxTime=7-00:00:00 DefaultTime=1:00:00 \
  State=UP \
  TRESBillingWeights="CPU=1.0,Mem=0.25G,GRES/gpu=100.0" \
  AllowQOS=small,medium,large,low

PartitionName=gpu-high \
  Nodes=gpu[001-040] \
  MaxTime=3-00:00:00 DefaultTime=1:00:00 \
  State=UP Priority=200 \
  AllowQOS=small,medium,large

PartitionName=debug \
  Nodes=gpu[001-004] \
  MaxTime=1:00:00 DefaultTime=0:10:00 \
  State=UP Priority=300 \
  AllowQOS=small
```

> **获取节点实际硬件参数：**
> ```bash
> # 在任意一台计算节点执行，将输出填入上方 NodeName 行
> slurmd -C
> # 示例：NodeName=gpu001 CPUs=208 Boards=1 SocketsPerBoard=2 ...
> ```

### 9.2 gres.conf

```ini
# NVML 自动检测（推荐）：自动识别 GPU 型号、数量、NUMA 亲和性
AutoDetect=nvml
```

### 9.3 cgroup.conf

```ini
CgroupPlugin=cgroup/v2
ConstrainCores=yes
ConstrainRAMSpace=yes
ConstrainSwapSpace=yes
ConstrainDevices=yes    # 阻止用户访问未分配的 GPU
AllowedRAMSpace=100
AllowedSwapSpace=0
MaxRAMPercent=99
MemSpecLimit=1024       # 为系统进程保留 1GB
```

### 9.4 topology.conf

```ini
SwitchName=core1   Switches=leaf[1-4]
SwitchName=leaf1   Nodes=gpu[001-032]
SwitchName=leaf2   Nodes=gpu[033-064]
SwitchName=leaf3   Nodes=gpu[065-096]
SwitchName=leaf4   Nodes=gpu[097-125]
```

---

## 10. 启动服务（按序执行）

```bash
# ── Step 1：启动 slurmdbd（db01）──
systemctl enable --now slurmdbd
sleep 10
# 验证：能列出集群说明 slurmdbd 已连通
sacctmgr list cluster 2>/dev/null || echo "slurmdbd 启动中..."

# ── Step 2：初始化 accounting 数据（db01 或 mgmt01）──
sacctmgr add cluster gpu-cluster
sacctmgr add account root Description="Root Account"

# ── Step 3：启动 slurmctld（mgmt01）──
systemctl enable --now slurmctld
scontrol ping   # 期望：slurmctld(primary) Version 23.11.x is UP

# ── Step 4：分发配置并启动 slurmd（所有计算节点）──
# 配置已通过 NFS 软链接，直接启动即可
ansible gpu -m systemd -a "name=slurmd state=started enabled=yes"

# ── Step 5：验证节点上线 ──
sinfo           # 所有节点应显示 idle
sinfo -R        # 查看 down/drain 节点（有则排查）

# ── Step 6：启动 slurmrestd（mgmt01）──
systemctl enable --now slurmrestd
curl -s http://localhost:6820/openapi.json | python3 -m json.tool | head -5
```

---

## 11. NFS 存储

### 11.1 存储路径规划

| 挂载点 | 用途 | 挂载节点 |
|--------|------|---------|
| `/home` | 用户家目录、代码脚本（限额 50GB/人）| 所有节点 |
| `/data` | 训练数据、checkpoint、conda 环境 | 所有节点 |
| `/scratch` | 本地 NVMe，作业临时高速缓存，作业结束自动清理 | 计算节点 |

> `/data/slurm/state` 作为 `StateSaveLocation`，mgmt01/02 共享，是 HA 故障切换的关键目录。

### 11.2 NFS 服务端（storage01）

```bash
apt-get install -y nfs-kernel-server
mkdir -p /export/home /export/data

cat >> /etc/exports << 'EOF'
/export/home  10.0.0.0/8(rw,sync,no_subtree_check,root_squash)
/export/data  10.0.0.0/8(rw,async,no_subtree_check,root_squash)
EOF
# 注意：使用 root_squash（默认值）而非 no_root_squash，
# 防止客户端 root 直接操作 NFS 文件。如特殊需要可仅对管理节点开放 no_root_squash。

exportfs -ra
systemctl enable --now nfs-kernel-server

# 增加 NFS 服务线程（默认 8，建议设为 CPU 核心数）
echo 'RPCNFSDCOUNT=64' >> /etc/default/nfs-kernel-server
systemctl restart nfs-kernel-server
```

### 11.3 NFS 客户端（所有节点）

```bash
apt-get install -y nfs-common

cat >> /etc/fstab << 'EOF'
storage01:/export/home  /home  nfs  hard,intr,timeo=60,retrans=5,rsize=1048576,wsize=1048576,vers=4.1,_netdev  0 0
storage01:/export/data  /data  nfs  hard,intr,timeo=60,retrans=5,rsize=1048576,wsize=1048576,vers=4.1,_netdev  0 0
EOF

mkdir -p /home /data && mount -a
df -h /home /data   # 验证已挂载

# 内核调优：增大 RPC 并发槽
cat >> /etc/sysctl.d/99-nfs.conf << 'EOF'
sunrpc.tcp_slot_table_entries = 128
sunrpc.max_tcp_slot_table_entries = 128
EOF
sysctl --system
```

### 11.4 计算节点本地 NVMe Scratch

```bash
# 4 块 NVMe RAID0 提升本地 IO 带宽
apt-get install -y mdadm
mdadm --create /dev/md0 --level=0 --raid-devices=4 \
  /dev/nvme1n1 /dev/nvme2n1 /dev/nvme3n1 /dev/nvme4n1
mkfs.ext4 -F -E lazy_itable_init=0 /dev/md0
echo "/dev/md0  /scratch  ext4  defaults,noatime,nodiratime  0 0" >> /etc/fstab
mkdir -p /scratch && mount /scratch

# 定时清理超期目录
echo "0 3 * * * root find /scratch -mindepth 2 -maxdepth 2 -mtime +7 -exec rm -rf {} +" \
  > /etc/cron.d/scratch-cleanup
```

---

## 12. 部署验收

```bash
# ── 基础检查 ──
sinfo                                          # 所有节点 idle
scontrol show nodes | grep -c "State=idle"     # 应为 125
scontrol show node gpu001 | grep "Gres="       # GPU GRES 已识别
df -h /home /data                              # NFS 已挂载
ibstat | grep "State:"                         # IB 链路 Active

# ── 提交单节点测试作业 ──
sbatch --gres=gpu:8 --nodes=1 \
  --wrap="nvidia-smi -L && hostname" \
  -o /tmp/test_%j.out
cat /tmp/test_*.out   # 应列出 8 块 A800

# ── 多节点 NCCL 测试（验证 IB 通信）──
sbatch --nodes=2 --ntasks=16 --gres=gpu:8 \
  --wrap="srun --mpi=pmix_v4 /opt/nccl-tests/all_reduce_perf -b 1G -e 8G -f 2 -g 8"

# ── REST API 验证 ──
curl -s http://mgmt01:6820/slurm/v0.0.40/ping | python3 -m json.tool
# 期望：{"pings": [{"hostname": "mgmt01", "pinged": true}]}
```

---

## 13. slurmrestd REST API 使用

> REST API 是运维平台化的核心入口，所有通过脚本/CI-CD 提交作业、查询状态的操作均通过此接口完成。

### 13.1 获取 JWT Token

```bash
# 管理员为指定用户生成 token（有效期 24 小时）
scontrol token username=alice lifespan=86400
# 输出：SLURM_JWT=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...

# 用户自行生成（在登录节点执行）
scontrol token
```

### 13.2 常用 API 操作

```bash
SLURM_API=http://mgmt01:6820
USER=alice
TOKEN=<your_jwt_token>

HEADERS=(
  -H "X-SLURM-USER-NAME: ${USER}"
  -H "X-SLURM-USER-TOKEN: ${TOKEN}"
  -H "Content-Type: application/json"
)

# ── 集群状态 ──
curl -s "${HEADERS[@]}" ${SLURM_API}/slurm/v0.0.40/ping
curl -s "${HEADERS[@]}" ${SLURM_API}/slurm/v0.0.40/nodes    | python3 -m json.tool
curl -s "${HEADERS[@]}" ${SLURM_API}/slurm/v0.0.40/partitions

# ── 作业队列 ──
curl -s "${HEADERS[@]}" ${SLURM_API}/slurm/v0.0.40/jobs
curl -s "${HEADERS[@]}" ${SLURM_API}/slurm/v0.0.40/job/12345

# ── 提交作业 ──
curl -s -X POST "${HEADERS[@]}" \
  ${SLURM_API}/slurm/v0.0.40/job/submit \
  -d '{
    "script": "#!/bin/bash\n#SBATCH --nodes=1\n#SBATCH --gres=gpu:8\nnvidia-smi -L",
    "job": {
      "name": "api_test",
      "partition": "gpu",
      "account": "nlp_group",
      "qos": "small",
      "nodes": "1",
      "tres_per_node": "gres/gpu:8",
      "current_working_directory": "/home/alice",
      "environment": {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/home/alice"
      }
    }
  }'

# ── 取消作业 ──
curl -s -X DELETE "${HEADERS[@]}" ${SLURM_API}/slurm/v0.0.40/job/12345

# ── 节点运维 ──
# drain 节点
curl -s -X POST "${HEADERS[@]}" ${SLURM_API}/slurm/v0.0.40/node/gpu001 \
  -d '{"state": "drain", "reason": "maintenance"}'
# 恢复
curl -s -X POST "${HEADERS[@]}" ${SLURM_API}/slurm/v0.0.40/node/gpu001 \
  -d '{"state": "resume"}'

# ── 历史作业查询（slurmdbd API）──
curl -s "${HEADERS[@]}" \
  "${SLURM_API}/slurmdb/v0.0.40/jobs?users=alice&start_time=2024-01-01T00:00:00"
```

### 13.3 Python 封装

```python
#!/usr/bin/env python3
import requests, subprocess

class SlurmAPI:
    def __init__(self, base_url: str, username: str):
        self.base = base_url.rstrip('/')
        self.username = username
        self.token = subprocess.run(
            ["scontrol", "token", f"username={username}"],
            capture_output=True, text=True, check=True
        ).stdout.strip().split("=", 1)[1]

    @property
    def _h(self):
        return {
            "X-SLURM-USER-NAME": self.username,
            "X-SLURM-USER-TOKEN": self.token,
            "Content-Type": "application/json",
        }

    def nodes(self):
        return requests.get(f"{self.base}/slurm/v0.0.40/nodes", headers=self._h).json()["nodes"]

    def jobs(self, user=None):
        p = {"users": user} if user else {}
        return requests.get(f"{self.base}/slurm/v0.0.40/jobs", headers=self._h, params=p).json()["jobs"]

    def submit(self, script: str, **job_params) -> int:
        r = requests.post(f"{self.base}/slurm/v0.0.40/job/submit",
                          headers=self._h, json={"script": script, "job": job_params})
        r.raise_for_status()
        return r.json()["job_id"]

    def cancel(self, job_id: int):
        requests.delete(f"{self.base}/slurm/v0.0.40/job/{job_id}", headers=self._h).raise_for_status()

    def drain(self, node: str, reason: str):
        requests.post(f"{self.base}/slurm/v0.0.40/node/{node}",
                      headers=self._h, json={"state": "drain", "reason": reason}).raise_for_status()

    def resume(self, node: str):
        requests.post(f"{self.base}/slurm/v0.0.40/node/{node}",
                      headers=self._h, json={"state": "resume"}).raise_for_status()


# 使用示例
api = SlurmAPI("http://mgmt01:6820", "svc_ops")

# 查看 drain 节点
drain_nodes = [n["name"] for n in api.nodes() if "drain" in n.get("state", "")]
print(f"Drain nodes: {drain_nodes}")

# 提交作业
job_id = api.submit(
    script="#!/bin/bash\nnvidia-smi -L",
    name="api_test", partition="debug", account="nlp_group",
    qos="small", nodes="1", tres_per_node="gres/gpu:8",
    environment={"PATH": "/usr/bin:/bin", "HOME": "/tmp"},
)
print(f"Submitted: {job_id}")
```

### 13.4 生产安全加固（nginx 反代 + TLS）

```bash
apt-get install -y nginx

cat > /etc/nginx/sites-available/slurmrestd << 'EOF'
server {
    listen 443 ssl;
    server_name mgmt01.cluster.internal;

    ssl_certificate     /etc/ssl/certs/cluster.crt;
    ssl_certificate_key /etc/ssl/private/cluster.key;
    ssl_protocols       TLSv1.2 TLSv1.3;

    # 只允许运维 VLAN 访问
    allow 10.0.0.0/24;
    deny all;

    location / {
        proxy_pass         http://127.0.0.1:6820;
        proxy_set_header   Host $host;
        proxy_read_timeout 300s;
    }
}
EOF

ln -sf /etc/nginx/sites-available/slurmrestd /etc/nginx/sites-enabled/
systemctl restart nginx
```
