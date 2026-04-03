#!/bin/bash
# preflight-check.sh - 集群部署前/后全量验证脚本
# 在管理节点（mgmt01）以 root 运行
# 用途：确保所有 125 节点配置一致，防止大规模节点 down 的批量故障

set -euo pipefail
PASS=0; FAIL=0; WARN=0
LOG=/tmp/preflight-$(date +%Y%m%d_%H%M%S).log
COMPUTE_NODES=$(sinfo -h -N -o "%N" 2>/dev/null || echo "")

log_pass() { echo "[PASS] $1" | tee -a $LOG; ((PASS++)) || true; }
log_fail() { echo "[FAIL] $1" | tee -a $LOG; ((FAIL++)) || true; }
log_warn() { echo "[WARN] $1" | tee -a $LOG; ((WARN++)) || true; }
log_info() { echo "[INFO] $1" | tee -a $LOG; }

echo "=== Slurm Cluster Pre-flight Check ===" | tee $LOG
echo "Time: $(date)" | tee -a $LOG
echo "" | tee -a $LOG

# ──────────────────────────────────────────
# 1. 控制节点检查
# ──────────────────────────────────────────
log_info "Section 1: Control Node Checks"

if systemctl is-active --quiet slurmctld; then
    log_pass "slurmctld is running"
else
    log_fail "slurmctld is NOT running"
fi

if systemctl is-active --quiet slurmdbd; then
    log_pass "slurmdbd is running"
else
    log_fail "slurmdbd is NOT running"
fi

if systemctl is-active --quiet mariadb; then
    log_pass "MariaDB is running"
else
    log_fail "MariaDB is NOT running"
fi

if munge -n | unmunge > /dev/null 2>&1; then
    log_pass "Munge authentication OK"
else
    log_fail "Munge authentication FAILED"
fi

if scontrol ping > /dev/null 2>&1; then
    log_pass "slurmctld responds to ping"
else
    log_fail "slurmctld does NOT respond to ping"
fi

# ──────────────────────────────────────────
# 2. 计算节点逐一检查
# ──────────────────────────────────────────
log_info ""
log_info "Section 2: Compute Node Checks (this may take a few minutes)"

EXPECTED_GPUS=8
EXPECTED_GPU_TYPE="A800"
TOTAL_GPU_COUNT=0

for node in $COMPUTE_NODES; do
    # SSH 连通性
    if ! ssh -o ConnectTimeout=5 -o BatchMode=yes $node "true" 2>/dev/null; then
        log_fail "Node $node: SSH unreachable"
        continue
    fi

    # slurmd 状态
    if ! ssh $node "systemctl is-active --quiet slurmd" 2>/dev/null; then
        log_fail "Node $node: slurmd not running"
    fi

    # GPU 数量
    gpu_count=$(ssh $node "nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | wc -l" 2>/dev/null || echo 0)
    if [ "$gpu_count" -eq "$EXPECTED_GPUS" ]; then
        TOTAL_GPU_COUNT=$((TOTAL_GPU_COUNT + gpu_count))
    else
        log_fail "Node $node: found $gpu_count GPUs, expected $EXPECTED_GPUS"
    fi

    # GPU ECC 双位错误
    dbe_errors=$(ssh $node "nvidia-smi --query-gpu=ecc.errors.uncorrected.volatile.total --format=csv,noheader 2>/dev/null | awk '{sum+=\$1} END{print sum+0}'" 2>/dev/null || echo 0)
    if [ "$dbe_errors" -gt 0 ]; then
        log_fail "Node $node: $dbe_errors GPU ECC double-bit errors detected"
    fi

    # InfiniBand 状态
    ib_state=$(ssh $node "ibstat 2>/dev/null | grep 'State:' | head -1 | awk '{print \$2}'" 2>/dev/null || echo "unknown")
    if [ "$ib_state" != "Active" ]; then
        log_warn "Node $node: IB port state is '$ib_state' (expected Active)"
    fi

    # 共享存储挂载
    for mountpoint in /home /data /ckpt; do
        if ssh $node "mountpoint -q $mountpoint" 2>/dev/null; then
            : # mounted OK
        else
            log_warn "Node $node: $mountpoint not mounted"
        fi
    done

    # slurmd 配置输出（检查 CPU 核心数）
    slurmd_config=$(ssh $node "slurmd -C 2>/dev/null | grep 'NodeName'" 2>/dev/null || echo "")
    if [ -z "$slurmd_config" ]; then
        log_warn "Node $node: unable to retrieve slurmd -C output"
    fi
done

# GPU 总数验证
if [ "$TOTAL_GPU_COUNT" -eq 1000 ]; then
    log_pass "Total GPU count: $TOTAL_GPU_COUNT (expected 1000)"
else
    log_fail "Total GPU count: $TOTAL_GPU_COUNT (expected 1000, missing $((1000 - TOTAL_GPU_COUNT)))"
fi

# ──────────────────────────────────────────
# 3. 存储检查
# ──────────────────────────────────────────
log_info ""
log_info "Section 3: Storage Checks"

for mountpoint in /home /data /ckpt; do
    if mountpoint -q $mountpoint 2>/dev/null; then
        usage=$(df -h $mountpoint | tail -1 | awk '{print $5}' | tr -d '%')
        if [ "$usage" -gt 85 ]; then
            log_warn "$mountpoint is ${usage}% full"
        else
            log_pass "$mountpoint mounted, ${usage}% used"
        fi
    else
        log_fail "$mountpoint is NOT mounted"
    fi
done

# ──────────────────────────────────────────
# 4. StateSaveLocation 检查
# ──────────────────────────────────────────
log_info ""
log_info "Section 4: Slurm State Directory"

STATE_DIR=$(scontrol show config | grep StateSaveLocation | awk '{print $3}')
if [ -d "$STATE_DIR" ] && [ -w "$STATE_DIR" ]; then
    log_pass "StateSaveLocation $STATE_DIR is writable"
else
    log_fail "StateSaveLocation $STATE_DIR is missing or not writable"
fi

# ──────────────────────────────────────────
# 5. 时间同步检查
# ──────────────────────────────────────────
log_info ""
log_info "Section 5: Time Sync"

for node in $(echo $COMPUTE_NODES | tr ' ' '\n' | head -5); do
    offset=$(ssh $node "chronyc tracking 2>/dev/null | grep 'System time' | awk '{print \$4}'" 2>/dev/null || echo "N/A")
    log_info "Node $node time offset: ${offset}s"
done

# ──────────────────────────────────────────
# 6. 汇总
# ──────────────────────────────────────────
echo "" | tee -a $LOG
echo "=== Pre-flight Check Summary ===" | tee -a $LOG
echo "PASS: $PASS | FAIL: $FAIL | WARN: $WARN" | tee -a $LOG
echo "Log saved to: $LOG" | tee -a $LOG

if [ "$FAIL" -gt 0 ]; then
    echo "❌ Pre-flight check FAILED. Fix $FAIL issue(s) before proceeding."
    exit 1
else
    echo "✅ Pre-flight check PASSED."
    exit 0
fi
