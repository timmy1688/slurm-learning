#!/bin/bash
# /etc/slurm/task_prolog.sh
# 每个任务步骤（task step）启动前执行，以作业用户权限运行
# 用途：GPU NUMA 亲和性绑定、NCCL 环境变量设置

# 获取任务在节点内的 local rank（对应 GPU ID）
LOCAL_RANK=${SLURM_LOCALID:-0}
TASKS_PER_NODE=${SLURM_NTASKS_PER_NODE:-1}

# 设置 CUDA_VISIBLE_DEVICES（Slurm 通过 cgroup 已设备隔离，此处为兼容性设置）
# 如果 Slurm cgroup ConstrainDevices=yes，此变量与 cgroup 绑定的设备一致
echo "export CUDA_VISIBLE_DEVICES=$SLURM_STEP_GPUS"

# 设置 NCCL 环境变量（所有任务统一）
echo "export NCCL_IB_DISABLE=0"
echo "export NCCL_IB_HCA=mlx5_0"
echo "export NCCL_SOCKET_IFNAME=^lo,virbr,docker"
echo "export NCCL_DEBUG=WARN"
echo "export NCCL_NET_GDR_LEVEL=2"
echo "export NCCL_IB_QPS_PER_CONNECTION=4"   # 多 QP 提升 IB 带宽利用率

# OMP 线程数（每 GPU 对应的 CPU 核数）
echo "export OMP_NUM_THREADS=${SLURM_CPUS_PER_TASK:-1}"

# 本地 scratch 目录
echo "export LOCAL_SCRATCH=/scratch/${SLURM_JOB_USER}/${SLURM_JOB_ID}"

exit 0
