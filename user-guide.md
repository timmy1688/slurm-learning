# 用户使用手册

> 面向研究员/工程师。覆盖：环境准备 → 作业提交 → 存储使用 → 训练脚本模板 → 常见问题

---

## 1. 快速开始

### 1.1 登录与环境确认

```bash
# 只能通过登录节点访问，不能直接 SSH 到计算节点
ssh <username>@login01.cluster.company.com

# 确认自己的账号和配额
sacctmgr show user $USER withassoc \
  format=User,Account,DefaultQOS,QOS,MaxTRES

# 查看当前集群 GPU 空闲情况
sinfo -o "%P %a %l %D %t" -t idle,mixed

# 各存储路径说明
df -h /home /data
# /home/$USER             - 代码和脚本（NFS，有配额，禁止存数据集）
# /data/$USER/            - 训练数据集、checkpoint、conda 环境（NFS 共享）
# /scratch/               - 本地 NVMe 高速缓存（作业独享，结束后自动清除）
```

### 1.2 Conda 环境

```bash
# 将 conda 环境装在 /data 而不是 /home（/home 空间有限）
conda create -p /data/$USER/envs/myproject python=3.10 -y
conda activate /data/$USER/envs/myproject

# 安装 PyTorch（CUDA 12.1）
pip install torch==2.1.0+cu121 torchvision \
  --index-url https://download.pytorch.org/whl/cu121

# 在计算节点验证 GPU（提交一个测试作业）
srun --partition=debug --qos=debug --gres=gpu:1 \
  python -c "import torch; print(torch.cuda.get_device_name(0))"
```

---

## 2. 作业提交

### 2.1 关键参数说明

```bash
#SBATCH --job-name=my_train         # 作业名（squeue 中显示）
#SBATCH --partition=gpu             # 分区（默认 gpu，调试用 debug）
#SBATCH --account=nlp_group         # 账号（影响配额和 FairShare）
#SBATCH --qos=normal                # QOS（优先级、抢占权限）
#SBATCH --nodes=4                   # 节点数
#SBATCH --ntasks-per-node=8         # 每节点进程数（等于每节点 GPU 数）
#SBATCH --gres=gpu:8                # 每节点 GPU 数（与 ntasks-per-node 一致）
#SBATCH --cpus-per-task=13          # 每任务 CPU 数（总核 104 / 8 GPU = 13）
#SBATCH --mem=0                     # 0 = 使用节点全部内存
#SBATCH --time=3-00:00:00           # 时限（必须指定！格式：D-HH:MM:SS）
#SBATCH --output=/data/logs/%j/stdout.log  # %j=JobID，%x=JobName
#SBATCH --error=/data/logs/%j/stderr.log
#SBATCH --mail-type=END,FAIL
#SBATCH --mail-user=you@company.com
```

> **为什么必须指定 `--time`？** Slurm 的 Backfill 调度器需要知道每个作业的时长才能在时间窗口里插入小作业。不指定时限 = 按最大时限计，会严重影响全集群调度效率，导致大家排队更久。

### 2.2 三种提交方式

```bash
# ── 批处理（生产训练，最常用）──
sbatch train.sh
squeue -u $USER   # 查看状态

# ── 交互式调试节点（获得 shell）──
salloc --nodes=1 --gres=gpu:1 \
       --partition=debug --qos=debug --time=1:00:00
# 分配成功后自动进入节点 shell，或手动 ssh $SLURM_NODELIST
exit   # 退出后资源自动释放

# ── 直接执行单条命令 ──
srun --partition=debug --qos=debug --gres=gpu:1 \
  --pty python test.py
```

### 2.3 作业数组（超参搜索）

```bash
#!/bin/bash
#SBATCH --array=0-49%10    # 50 个实验，每次最多并行 10 个
#SBATCH --gres=gpu:1
#SBATCH --time=4:00:00
#SBATCH --output=/data/logs/%A_%a/stdout.log   # %A=主JobID %a=子索引

# 根据 SLURM_ARRAY_TASK_ID 选择超参
LR_LIST=(1e-4 3e-4 1e-3 3e-3 1e-2)
BS_LIST=(32 64 128 256)

LR=${LR_LIST[$((SLURM_ARRAY_TASK_ID % 5))]}
BS=${BS_LIST[$((SLURM_ARRAY_TASK_ID / 5 % 4))]}

python train.py --lr $LR --batch-size $BS \
  --save /data/$USER/checkpoints/search/lr${LR}_bs${BS}
```

```bash
# 管理作业数组
squeue -j 12345         # 查看整体
scancel 12345_5         # 取消第 5 个子任务
scancel 12345           # 取消全部
```

### 2.4 Pipeline 依赖作业

```bash
JOB1=$(sbatch --parsable preprocess.sh)
JOB2=$(sbatch --parsable --dependency=afterok:$JOB1 train.sh)
JOB3=$(sbatch --parsable --dependency=afterok:$JOB2 eval.sh)
echo "Pipeline: $JOB1 → $JOB2 → $JOB3"

# 依赖类型：
# afterok:JID   - 前一个作业成功后开始
# afterany:JID  - 前一个作业结束（无论成败）后开始
# afternotok:JID - 前一个作业失败后开始
```

---

## 3. 训练脚本模板

### 3.1 单节点多 GPU（DDP）

```bash
#!/bin/bash
#SBATCH --job-name=ddp_train
#SBATCH --partition=gpu
#SBATCH --account=nlp_group
#SBATCH --qos=normal
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=8
#SBATCH --gres=gpu:8
#SBATCH --cpus-per-task=13
#SBATCH --mem=0
#SBATCH --time=12:00:00
#SBATCH --output=/data/logs/%j/stdout.log
#SBATCH --error=/data/logs/%j/stderr.log

set -euo pipefail
source /data/$USER/miniconda3/etc/profile.d/conda.sh
conda activate /data/$USER/envs/myproject

CKPT_DIR=/data/$USER/checkpoints/ddp_train/$SLURM_JOB_ID
mkdir -p $CKPT_DIR

# 断点续训（支持被抢占后自动恢复）
RESUME=$(ls -t $CKPT_DIR/*.pt 2>/dev/null | head -1 || echo "")

torchrun \
  --nnodes=1 \
  --nproc_per_node=8 \
  train.py \
    --data /data/$USER/datasets/mydata \
    --save-dir $CKPT_DIR \
    ${RESUME:+--resume $RESUME}
```

### 3.2 多节点大规模训练

```bash
#!/bin/bash
#SBATCH --job-name=llm_pretrain
#SBATCH --partition=gpu
#SBATCH --account=llm_group
#SBATCH --qos=high
#SBATCH --nodes=16                  # 16 节点 × 8 GPU = 128 GPU
#SBATCH --ntasks-per-node=8
#SBATCH --gres=gpu:8
#SBATCH --cpus-per-task=13
#SBATCH --mem=0
#SBATCH --time=3-00:00:00
#SBATCH --output=/data/logs/%j/stdout.log
#SBATCH --error=/data/logs/%j/stderr.log
#SBATCH --signal=B:TERM@300         # 被抢占/超时前 5 分钟发 SIGTERM
#SBATCH --switches=1@60             # 优先调度在同一 IB 交换机域内（等待最多 60 分钟）

set -euo pipefail
source /data/$USER/miniconda3/etc/profile.d/conda.sh
conda activate /data/$USER/envs/llm

# ── NCCL InfiniBand 优化 ──
export NCCL_IB_DISABLE=0
export NCCL_IB_HCA=mlx5_0
export NCCL_IB_QPS_PER_CONNECTION=4    # 提升 IB 利用率
export NCCL_NET_GDR_LEVEL=2            # GPUDirect RDMA
export NCCL_SOCKET_IFNAME=^lo,virbr,docker
export NCCL_TIMEOUT=1800               # 大规模训练调长超时
export NCCL_DEBUG=WARN

# ── 将数据集缓存到本地 NVMe（减少 NFS 网络 IO，提升训练速度）──
LOCAL_CACHE=/scratch/$USER/$SLURM_JOB_ID
mkdir -p $LOCAL_CACHE
# 只让每个节点的第一个进程执行拷贝
if [ "$SLURM_LOCALID" -eq 0 ]; then
    rsync -a /data/$USER/datasets/tokens/ $LOCAL_CACHE/tokens/
fi
# 等待所有节点完成拷贝（简单 sleep，生产可用 srun --ntasks-per-node=1 的 barrier）
sleep 30

MASTER_ADDR=$(scontrol show hostnames $SLURM_JOB_NODELIST | head -1)
CKPT_DIR=/data/$USER/checkpoints/llm_pretrain
LATEST_CKPT=$(ls -td $CKPT_DIR/iter_*/ 2>/dev/null | head -1 || echo "")

# 方式一（推荐）：torchrun 管理进程，srun 仅负责启动（每节点一个 torchrun）
srun --ntasks=$SLURM_NNODES --ntasks-per-node=1 \
  torchrun \
    --nnodes=$SLURM_NNODES \
    --nproc_per_node=8 \
    --rdzv_id=$SLURM_JOB_ID \
    --rdzv_backend=c10d \
    --rdzv_endpoint=${MASTER_ADDR}:29500 \
  pretrain.py \
    --data-path $LOCAL_CACHE/tokens \
    --save $CKPT_DIR \
    ${LATEST_CKPT:+--load $LATEST_CKPT}

# 方式二：srun --mpi=pmix_v4 直接管理所有进程（不使用 torchrun）
# srun --mpi=pmix_v4 python pretrain.py \
#     --data-path $LOCAL_CACHE/tokens \
#     --save $CKPT_DIR \
#     ${LATEST_CKPT:+--load $LATEST_CKPT}
```

### 3.3 Singularity 容器训练

```bash
#!/bin/bash
#SBATCH --nodes=2
#SBATCH --ntasks-per-node=8
#SBATCH --gres=gpu:8
#SBATCH --mem=0
#SBATCH --time=6:00:00

CONTAINER=/container/images/pytorch_24.01-py3.sif

srun singularity exec \
  --nv \                                      # 启用 GPU（必须）
  --bind /data,/scratch \
  --env NCCL_IB_DISABLE=0 \
  --env NCCL_IB_HCA=mlx5_0 \
  $CONTAINER \
  torchrun \
    --nnodes=$SLURM_NNODES \
    --nproc_per_node=8 \
    --rdzv_id=$SLURM_JOB_ID \
    --rdzv_backend=c10d \
    --rdzv_endpoint=$(scontrol show hostnames $SLURM_JOB_NODELIST | head -1):29500 \
  /workspace/train.py
```

### 3.4 支持抢占的 SIGTERM 处理

```python
# train.py 中添加 SIGTERM 处理，被抢占时保存 checkpoint 后优雅退出

import signal, sys, os

class PreemptHandler:
    def __init__(self, model, optimizer, save_dir):
        self.model = model
        self.optimizer = optimizer
        self.save_dir = save_dir
        signal.signal(signal.SIGTERM, self._handle)

    def _handle(self, signum, frame):
        rank = int(os.environ.get("RANK", 0))
        if rank == 0:
            path = f"{self.save_dir}/preempt_ckpt.pt"
            print(f"SIGTERM received, saving checkpoint to {path}")
            torch.save({
                "epoch": self.epoch,
                "step": self.step,
                "model": self.model.state_dict(),
                "optimizer": self.optimizer.state_dict(),
            }, path)
        # 确保所有 rank 同步后退出
        if torch.distributed.is_initialized():
            torch.distributed.barrier()
        sys.exit(0)

# 在训练主循环中注册
handler = PreemptHandler(model, optimizer, save_dir="/data/checkpoints/my_job")
handler.epoch = epoch
handler.step = step
```

---

## 4. 存储使用规范

### 4.1 各路径职责

| 路径 | 类型 | 适合存什么 | 禁止存什么 |
|------|------|----------|----------|
| `/home/$USER` | NFS | 代码、脚本、配置文件 | 数据集、模型权重、conda 环境 |
| `/data/$USER/datasets/` | NFS | 训练数据集、conda 环境 | 无 |
| `/data/$USER/checkpoints/` | NFS | Checkpoint、训练日志、TensorBoard | 原始大型数据集 |
| `/scratch/$USER/$SLURM_JOB_ID` | 本地 NVMe | 数据集本地缓存、临时中间结果 | 需要保留的数据（作业结束自动清除）|

### 4.2 查看配额与使用情况

```bash
quota -s                          # /home NFS 配额
quota -s --filesystem /data       # /data NFS 配额（如服务端开启了 quota）

# 查看自己各目录的实际占用
du -sh /home/$USER /data/$USER 2>/dev/null

# 找出 /data 中占用最大的目录
du -sh /data/$USER/*/ 2>/dev/null | sort -rh | head -10
```

---

## 5. 监控作业状态

```bash
# 实时刷新自己的作业
watch -n 5 "squeue -u $USER -o '%.10i %.20j %.5D %.4b %.8T %.10M %.6l %R'"

# 查看 GPU 实时利用率（在运行中的节点上）
ssh $(squeue -u $USER -h -t R -o "%N" | tr ',' '\n' | head -1) \
  "nvidia-smi dmon -d 5 -c 12 -s u"

# 作业完成后查看资源效率报告
seff 12345
# 输出关键指标：
#   CPU Efficiency:    45%  ← 低于 70% 说明 IO 瓶颈或 CPU 亲和性问题
#   Memory Efficiency: 78%  ← 低于 30% 说明申请过多内存
#   GPU Efficiency:    92%  ← 低于 50% 需要检查数据加载

# 查看历史作业
sacct -u $USER -S $(date -d '7 days ago' +%Y-%m-%d) \
  --format=JobID,JobName,State,AllocTRES,Elapsed,ExitCode | column -t
```

---

## 6. 常见问题

**Q：作业一直 PENDING 怎么办？**

```bash
squeue -u $USER -t PD -o "%.i %R"
# QOSMaxGRESPerUser → 你的 GPU 配额满了，等已运行作业结束
# Resources         → 资源不足，正常等待
# Priority          → 有更高优先级作业在前，可用 squeue --start 查看预计开始时间
squeue -j 12345 --start
```

**Q：作业失败，ExitCode=137？**

内存不足（OOM Killed）。调整方案：
1. 减少 `--ntasks-per-node`（每 GPU 对应更多内存）
2. 检查是否有内存泄漏（`seff 12345` 查看 MaxRSS）
3. 不要指定 `--mem-per-cpu`，改用 `--mem=0`（使用全部内存）

**Q：训练速度比预期慢？**

```bash
# 1. 检查 GPU 利用率（低 → 数据加载瓶颈）
ssh $NODE "nvidia-smi dmon -d 5 -c 6 -s u"

# 2. 数据加载优化：增大 num_workers，缓存到本地 scratch
DataLoader(dataset, num_workers=13,  # = SLURM_CPUS_PER_TASK
           prefetch_factor=2, pin_memory=True)

# 3. 将数据集复制到本地 NVMe（作业脚本开头执行）
cp -r /data/$USER/dataset /scratch/$USER/$SLURM_JOB_ID/
```

**Q：如何利用空闲时段跑低优先级大作业？**

```bash
#!/bin/bash
#SBATCH --qos=low              # 低优先级，可被抢占
#SBATCH --gres=gpu:8
#SBATCH --time=168:00:00       # 最长 7 天
#SBATCH --signal=B:TERM@300    # 被抢占前 5 分钟保存 checkpoint

CKPT=/data/$USER/checkpoints/background_job
LATEST=$(ls -t $CKPT/epoch_*.pt 2>/dev/null | head -1 || echo "")

python train.py \
  ${LATEST:+--resume $LATEST} \
  --save-interval 200 \     # 频繁保存，减少被抢占损失
  --save-dir $CKPT
```

**Q：如何估算需要多少 GPU？**

| 模型规模 | 显存需求（BF16 + 优化器）| 推荐配置 |
|---------|----------------------|---------|
| 7B | ~42GB | 1×A800（可用 `--gres=gpu:1`）|
| 13B | ~78GB | 1×A800（接近上限，建议 2 卡）|
| 70B | ~420GB | 8×A800 单节点（TP=8）|
| 175B | ~1TB | 2 节点（TP=8, PP=2）|
| 1T+ | >5TB | 多节点 3D 并行 |

节点数建议取 2 的幂次（4/8/16/32），便于 DDP 对称通信。

---

## 7. 实用命令速查

```bash
# 提交作业
sbatch train.sh
srun --gres=gpu:1 --partition=debug --pty bash   # 交互式

# 查看状态
squeue -u $USER                  # 我的作业
squeue -j 12345 --start          # 预计开始时间
sprio -u $USER -l                # 我的作业优先级分解

# 管理作业
scancel 12345                    # 取消作业
scancel -u $USER -t PD           # 取消所有排队作业
scontrol hold 12345              # 暂停（不让其运行）
scontrol release 12345           # 恢复

# 查看历史和资源
seff 12345                       # 资源利用效率报告
sacct -j 12345 --format=JobID,State,AllocTRES,Elapsed,MaxRSS
sacctmgr show user $USER withassoc   # 我的配额

# 存储
quota -s                          # /home 配额
du -sh /data/$USER/*/            # 查看各目录占用
```
