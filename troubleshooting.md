# 故障排查

> 快速定位思路：影响范围 → 查监控告警 → 看日志 → 定位根因 → 处理记录

---

## 1. 节点类故障

### 1.1 节点 down / 无法上线

```bash
# 查看 down 原因
sinfo -R -n gpu001
# 常见原因和处理：

# "Not responding"
# → 网络不通或 slurmd 宕机
ping gpu001
ssh gpu001 "systemctl status slurmd"
ssh gpu001 "journalctl -u slurmd -n 50"

# "Low socket*core*thread count found"
# → slurm.conf 的 CPU 配置与实际不符（最常见！）
ssh gpu001 "slurmd -C"    # 查看实际硬件配置
# 将输出与 slurm.conf NodeName 行对比，修正后 scontrol reconfigure

# "gres/gpu count found is 7, expected 8"
# → 有 GPU 未识别，检查驱动或 GPU 故障
ssh gpu001 "nvidia-smi -L"
ssh gpu001 "dmesg | grep -i nvidia | tail -20"

# 修复后恢复节点
scontrol update NodeName=gpu001 State=resume
```

### 1.2 节点残留进程导致持续 drain

```bash
# 症状：Reason="Kill task failed"
ssh gpu001 "ps aux | grep -E 'python|torch|nccl' | grep -v grep"
ssh gpu001 "nvidia-smi pmon -c 1 -s m"   # 查看 GPU 上的残留进程

# 手动清理
ssh gpu001 "kill -9 <pid>"

# 清理 cgroup 残留
ssh gpu001 "systemctl stop user-*.slice 2>/dev/null; true"

# 清理完后恢复
scontrol update NodeName=gpu001 State=undrain
```

---

## 2. Slurm 服务故障

### 2.1 slurmctld HA 故障切换

```bash
# 场景：mgmt01 宕机，需切换到 mgmt02
# 在 mgmt02 上执行
scontrol takeover
scontrol show config | grep ControlMachine   # 确认切换成功

# mgmt01 恢复后以 standby 模式重新加入（无需操作，自动检测）
systemctl start slurmctld   # mgmt01 自动以备机模式运行
```

### 2.2 slurmctld 崩溃恢复

```bash
# slurmctld 崩溃后会从 StateSaveLocation 自动恢复作业状态
systemctl restart slurmctld
# 等待 30-60 秒，观察节点重新注册
watch -n 5 "sinfo | tail -5"

# 若 StateSaveLocation 损坏导致启动失败（最后手段，会丢失作业状态）
# systemctl stop slurmctld
# rm -f /data/slurm/state/*.bin
# systemctl start slurmctld
```

### 2.3 slurmdbd / MariaDB 连接失败

```bash
# 检查 MariaDB 状态
systemctl status mariadb
mysqladmin --defaults-file=/root/.my.cnf ping

# 检查连接数是否满
mysql -u root -p -e "SHOW STATUS LIKE 'Threads_connected';"
mysql -u root -p -e "SHOW PROCESSLIST;" | head -20

# 临时增加连接数
mysql -u root -p -e "SET GLOBAL max_connections=1000;"

# slurmdbd 重连
systemctl restart slurmdbd
sacctmgr ping   # 验证

# 注意：slurmdbd 断开期间，作业仍可运行，但 accounting 数据不落库
# 恢复后 slurmdbd 会补写缓存的数据（有 MessageTimeout 窗口）
```

---

## 3. 作业类故障

### 3.1 作业长期 PENDING

```bash
# 查看详细原因
squeue -j 12345 -o "%.i %.T %R"

# 按原因处理：
# QOSMaxGRESPerUser → 用户配额满，等作业结束
# ReqNodeNotAvail   → 清除节点约束
scontrol update JobId=12345 NodeList=  ExcNodeList=

# AssocGrpGRESRunMinutes → 账号 GPU 时间配额耗尽
sacctmgr modify account nlp_group set GrpTRESRunMins=gres/gpu=-1  # 临时解除

# 管理员提升优先级（紧急作业）
scontrol update JobId=12345 Priority=99999

# 查看 Backfill 何时能开始
squeue -j 12345 --start
```

### 3.2 作业异常失败

```bash
# 查看退出码
sacct -j 12345 --format=JobID,State,ExitCode,DerivedExitCode

# 常见退出码含义：
# ExitCode=1        - 脚本逻辑错误，看 stderr 日志
# ExitCode=137      - OOM Killed（进程被内核杀死）
# ExitCode=247/TIMEOUT - 超时
# State=OUT_OF_MEMORY  - 超出 Slurm 内存限制

# 节点故障导致的失败：重新提交，排除故障节点
sbatch --exclude=gpu001 train.sh
```

---

## 4. GPU 硬件故障

### 4.1 XID 错误处理

```bash
# 查看 XID 错误（在计算节点上）
dmesg | grep -i "xid" | tail -20

# 常见 XID 和处理策略
# XID 13   - 图形引擎异常，通常可恢复，重启 slurmd
# XID 31   - ECC 页退役，关注 ECC DBE 计数趋势
# XID 48   - DBE 错误，drain 节点，联系硬件维修
# XID 63   - 行退役超限，硬件故障，需更换 GPU/节点
# XID 74   - NVLink 错误（节点内 GPU 间），检查线缆和 NVLink
# XID 79   - GPU 完全宕机，尝试软重置，失败则重启节点
# XID 92   - GPU 高温保护，检查散热

# XID 79 软重置（会终止该 GPU 上的进程）
nvidia-smi --gpu-reset -i 0

# 确认故障需要维修时，drain 节点并记录
scontrol update NodeName=gpu001 State=drain \
  Reason="GPU$(idx) XID$(code) hardware failure $(date)"
```

### 4.2 GPU 掉卡（识别数量减少）

```bash
# 节点侧检查
dmesg | grep -E "pcie|PCIe|nvidia" | tail -30
lspci | grep -i nvidia | wc -l   # 应为 8

# 尝试软重置驱动（先 drain 节点）
rmmod nvidia_uvm nvidia_drm nvidia_modeset nvidia
modprobe nvidia
nvidia-smi   # 确认 GPU 数量

# 若软重置无效，需重启节点
# 重启后仍减少 → 硬件故障（GPU 或 PCIe 插槽/线缆）
```

### 4.3 NVLink 故障

```bash
# 检查 NVLink 状态
nvidia-smi nvlink --status -i 0
nvidia-smi nvlink --errorcounters -i 0

# 查看节点内 GPU 互联拓扑
nvidia-smi topo -m

# NVLink 故障通常需要更换整块主板或节点，先 drain 并创建工单
```

---

## 5. 网络故障

### 5.1 InfiniBand 链路问题

```bash
# 检查端口状态
ibstat
# State: Active，Physical state: LinkUp 为正常

# 查看全网拓扑，找出 Down 端口
iblinkinfo | grep -i "down\|init"

# 检查错误计数器
perfquery -x <lid> <port>

# 重置有问题的端口（子网管理器侧，谨慎操作）
ibportstate -D <lid> <port> reset

# 排查优先级：线缆松动 > 交换机端口 > 更换线缆 > 更换 HCA 网卡
```

### 5.2 NCCL 多节点通信超时

```bash
# 症状：训练卡在初始化，日志出现 "Timeout waiting for ncclAllReduce"

# Step 1: 定位有问题的节点
for n in $(squeue -h -j 12345 -o "%N" | tr ',' '\n'); do
    echo -n "$n IB: "
    ssh $n "ibstat | grep 'State:' | head -1"
done

# Step 2: 检查两节点间 IB 带宽
# 节点 A: ib_send_bw -d mlx5_0
# 节点 B: ib_send_bw -d mlx5_0 nodeA

# Step 3: 调整 NCCL 参数（超时时间）
export NCCL_TIMEOUT=3600   # 大规模作业建议调长

# Step 4: 排除有问题节点后重提作业
sbatch --exclude=gpu003 train.sh
```

---

## 6. 存储故障

### 6.1 NFS 挂载问题

```bash
# 检查挂载状态
mount | grep nfs
df -h /home /data

# NFS 服务端连通性
rpcinfo -p storage01
showmount -e storage01

# 重新挂载
umount /data && mount /data
# 或
mount -o remount /data

# /home 挂载 hang（常见于 NFS 服务端异常）
# 强制卸载（不等待 IO 完成）
umount -f -l /home
# 检查服务端 NFS 状态，恢复后重新挂载
mount /home
```

### 6.2 NFS 挂载 hang（IO 卡死）

```bash
# 症状：ls /data 命令无响应，进程 D 状态

# 检查 NFS 服务端
ssh storage01 "systemctl status nfs-kernel-server"
ssh storage01 "exportfs -v"

# 临时强制卸载
umount -f -l /data

# 重新挂载
mount -t nfs -o hard,intr storage01:/export/data /data

# 预防：确保 /etc/fstab 使用 hard,intr,timeo=60 挂载选项
# hard: 网络中断时挂起而非报错（适合生产）
# intr: 允许 Ctrl+C 中断（避免进程永久卡死）
```

---

## 7. 典型故障案例

### 案例 1：70% 节点 down（ThreadsPerCore 不匹配）

**现象**：集群重启后，87 个节点变为 down，原因 "Low socket\*core\*thread count"。

**根因**：某批次服务器 BIOS 超线程未开启（ThreadsPerCore=1），与 slurm.conf 中 ThreadsPerCore=2 不符。

**处理**：
```bash
# 获取实际配置
ssh gpu061 "slurmd -C | grep NodeName"
# 发现该批次实际 CPUs=104 而非 208

# 修改 slurm.conf，针对不同批次服务器分行配置
# NodeName=gpu[001-060] Sockets=2 CoresPerSocket=52 ThreadsPerCore=2 ...
# NodeName=gpu[061-125] Sockets=2 CoresPerSocket=52 ThreadsPerCore=1 ...

ansible all -m copy -a "src=/etc/slurm/slurm.conf dest=/etc/slurm/slurm.conf"
scontrol reconfigure
scontrol update NodeName=gpu[061-125] State=resume
```

**预防**：部署前对所有节点运行 `slurmd -C`，对比输出一致性（`configs/preflight-check.sh` 已包含此检查）。

### 案例 2：NCCL hang 定位到单节点 IB 异常

**现象**：4 节点 32 GPU 作业，NCCL AllReduce 卡死约 30 分钟。

**根因**：gpu003 的 IB 端口 Physical State=Polling（未 LinkUp），但节点状态为 idle 未被 NHC 检测到（NHC IB 配置未启用）。

**处理**：
```bash
# 找到卡死节点
for n in gpu001 gpu002 gpu003 gpu004; do
    echo "$n: $(ssh $n 'ibstat | grep "Physical state"')"
done
# 发现 gpu003: Physical state: Polling

scontrol update NodeName=gpu003 State=drain Reason="IB port not LinkUp"
ssh gpu003 "/etc/init.d/openibd restart"
# 验证 IB 状态恢复后 undrain
```

**预防**：在 NHC 配置中加入 `check_hw_ib 400`，自动检测并 drain 问题节点。

### 案例 3：GPU 显存"泄漏"导致新作业 OOM

**现象**：前一个作业已结束，新作业启动时 CUDA OOM，但 nvidia-smi 显示无进程。

**根因**：上一作业异常退出，Epilog 脚本未清理 CUDA Context，显存持续占用。

**处理**：
```bash
# 检查内核层面是否有残留
ssh gpu001 "cat /proc/driver/nvidia/gpus/*/clients 2>/dev/null"
# 找到对应 fd，确认进程
ssh gpu001 "fuser /dev/nvidia0 /dev/nvidia1 ... /dev/nvidia7"
kill -9 <pid>
```

**预防**：在 epilog.sh 中加入 `fuser -k /dev/nvidia*`，强制清理所有 GPU fd。

---

## 8. 故障上报模板

```
【Slurm 故障报告】

时间：
发现方式：监控告警 / 用户反馈 / 巡检

影响范围：
  节点：X 台（gpu001, gpu002, ...）
  作业：Y 个（JobID 列表）
  用户：是/否

现象描述：

排查过程：
  1.
  2.

根本原因：

处理措施：
  1.
  2.

恢复时间：

预防措施：
```
