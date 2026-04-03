# 运维手册

> 覆盖：日常运维速查 → 资源配额与抢占 → 维护流程

---

## 1. 日常运维速查

### 1.1 集群状态一览

```bash
# 整体快照（每天早上先看这个）
sinfo                           # 分区/节点状态概览
sinfo -R                        # 查看所有 drain/down 节点及原因
squeue -t R | wc -l             # 运行中作业数
squeue -t PD | wc -l            # 排队作业数
scontrol ping                   # slurmctld 是否响应
sacctmgr ping                   # slurmdbd 是否响应
```

### 1.2 节点管理

```bash
# 查看节点详情（GPU、GRES、状态、drain 原因）
scontrol show node gpu001

# 手动 drain（维护前执行，等现有作业结束，不再接新作业）
scontrol update NodeName=gpu001 State=drain Reason="hardware check $(date +%Y-%m-%d)"
scontrol update NodeName=gpu[001-010] State=drain Reason="network maintenance"

# 恢复节点
scontrol update NodeName=gpu001 State=undrain
scontrol update NodeName=gpu001 State=resume   # 若节点处于 down，用 resume

# 查看节点上的当前作业
squeue -w gpu001

# 节点重新上线后验证
scontrol show node gpu001 | grep -E "State|Reason|Gres|CPUTot"
```

### 1.3 作业管理

```bash
# 取消作业
scancel 12345                         # 取消单个
scancel -u alice                      # 取消某用户所有作业
scancel -p gpu --state=PENDING        # 取消某分区所有排队作业

# 修改排队中的作业（管理员）
scontrol update JobId=12345 TimeLimit=12:00:00
scontrol update JobId=12345 Priority=99999    # 紧急提权

# 将失败/被抢占的作业重新入队
scontrol requeue 12345

# 查看排队作业的详细原因
squeue -t PD -o "%.10i %.15u %.8T %.12b %R" | head -30

# 查看 Backfill 调度日志
grep "backfill" /var/log/slurm/slurmsched.log | tail -20
```

### 1.4 用户开通与注销

用户开通需要两步：**① 创建 Linux 系统账号**（登录节点可以 SSH）→ **② 关联 Slurm 账号**（可以提交作业）。两步缺一不可。

#### 开通新用户（完整流程）

```bash
# ════════════════════════════════════════════════════
# Step 1：在所有登录节点创建 Linux 账号
# login01/login02 都要执行，保持 uid/gid 一致
# ════════════════════════════════════════════════════

USERNAME=alice
GROUP=nlp_group        # Linux 用户组，和 Slurm 账号名保持一致，便于管理
UID_NUM=10001          # 手动指定 UID，确保 NFS 多机 uid 一致（关键！）

# 若 linux 组不存在，先创建
groupadd --gid $UID_NUM $GROUP 2>/dev/null || true

# 在 login01 创建用户
# --create-home:  自动创建 /home/$USERNAME（NFS 已挂载，会直接建在 NFS 上）
# --uid:          固定 UID，NFS 文件权限依赖 uid 而非用户名，必须全集群一致
# --gid:          主组设为部门组
# --shell:        给 bash，不要 /bin/sh
useradd --create-home --uid $UID_NUM --gid $GROUP \
        --shell /bin/bash $USERNAME

# 设置初始密码（首次登录后要求修改）
echo "${USERNAME}:Slurm@2024!" | chpasswd
passwd --expire $USERNAME     # 强制首次登录改密

# 在 login02 同步（只需 useradd，home 目录 NFS 共享不重复创建）
ssh login02 "useradd --no-create-home --uid $UID_NUM --gid $GROUP \
             --shell /bin/bash $USERNAME && \
             echo '${USERNAME}:Slurm@2024!' | chpasswd && \
             passwd --expire $USERNAME"

# ════════════════════════════════════════════════════
# Step 2：初始化用户目录结构（在 login01 执行）
# ════════════════════════════════════════════════════

# 创建数据目录（NFS /data 挂载在存储节点，登录节点可直接写）
mkdir -p /data/$USERNAME
chown $USERNAME:$GROUP /data/$USERNAME
chmod 750 /data/$USERNAME

# 创建 scratch 软链接（指向本地 NVMe，用户提交作业时可用 $SCRATCH）
# 实际 scratch 目录由 Prolog 在计算节点创建，此处只在 home 建提示文件
cat > /home/$USERNAME/README.md << EOF
存储说明
/home/$USERNAME      - 代码、配置（NFS，限额 50GB，不要放数据集）
/data/$USERNAME      - 训练数据、checkpoint、conda 环境（NFS，较大配额）
\$SCRATCH             - 作业运行期间的本地 NVMe 临时目录，作业结束自动清理
EOF
chown $USERNAME:$GROUP /home/$USERNAME/README.md

# ════════════════════════════════════════════════════
# Step 3：SSH 公钥配置（用户提供公钥时）
# ════════════════════════════════════════════════════

# 将用户公钥写入（替换 <PUBKEY> 为实际公钥内容）
mkdir -p /home/$USERNAME/.ssh
echo "<PUBKEY>" >> /home/$USERNAME/.ssh/authorized_keys
chown -R $USERNAME:$GROUP /home/$USERNAME/.ssh
chmod 700 /home/$USERNAME/.ssh
chmod 600 /home/$USERNAME/.ssh/authorized_keys

# ════════════════════════════════════════════════════
# Step 4：关联 Slurm 账号（在管理节点执行）
# ════════════════════════════════════════════════════

# 将用户加入 Slurm 账号树
# Account:        归属账号（即部门，需已存在）
# DefaultAccount: 提交作业不带 --account 时使用的账号
# MaxTRES:        用户同时持有的最大 GPU 数（跨所有作业加总）
sacctmgr add user $USERNAME \
  Account=$GROUP \
  DefaultAccount=$GROUP \
  MaxTRES=gres/gpu=128

# ════════════════════════════════════════════════════
# Step 5：验证
# ════════════════════════════════════════════════════

# 确认 Linux 账号在两个登录节点均正常
ssh login01 "id $USERNAME"
ssh login02 "id $USERNAME"

# 确认 Slurm 关联
sacctmgr show user $USERNAME withassoc \
  format=User,Account,DefaultAccount,DefaultQOS,QOS,MaxTRES

# 测试用户能否提交作业（以该用户身份）
su - $USERNAME -c "sbatch --wrap='hostname' --qos=small --gres=gpu:8"
```

#### 批量开通（新入职一批用户）

```bash
# users.txt 格式（每行：用户名 UID 部门组 组GID）
# alice  10001  nlp_group  20001
# bob    10002  nlp_group  20001
# carol  10003  cv_group   20002

while read USERNAME UID_NUM GROUP GID_NUM; do
    echo ">>> 开通 $USERNAME (uid=$UID_NUM group=$GROUP gid=$GID_NUM)"

    # Linux 组（幂等创建，多人同组时只创建一次）
    groupadd --gid $GID_NUM $GROUP 2>/dev/null || true

    # Linux 账号（login01）
    useradd --create-home --uid $UID_NUM --gid $GROUP \
            --shell /bin/bash $USERNAME
    echo "${USERNAME}:Slurm@2024!" | chpasswd
    passwd --expire $USERNAME

    # 同步到 login02
    ssh login02 "useradd --no-create-home --uid $UID_NUM --gid $GROUP \
                 --shell /bin/bash $USERNAME 2>/dev/null; \
                 echo '${USERNAME}:Slurm@2024!' | chpasswd; \
                 passwd --expire $USERNAME"

    # 数据目录
    mkdir -p /data/$USERNAME
    chown $USERNAME:$GROUP /data/$USERNAME

    # Slurm 账号关联
    sacctmgr add user $USERNAME \
      Account=$GROUP DefaultAccount=$GROUP MaxTRES=gres/gpu=128 -i

    echo "    done"
done < users.txt
```

#### 注销用户

```bash
USERNAME=alice

# 1. 先取消该用户所有排队和运行中的作业
scancel -u $USERNAME
sleep 5

# 2. 从 Slurm 账号树解除关联（历史作业记录保留）
sacctmgr delete user $USERNAME

# 3. 锁定 Linux 账号（保留 home 目录和数据，禁止登录）
#    不直接删用户，保留数据方便后续交接
passwd --lock $USERNAME
ssh login02 "passwd --lock $USERNAME"

# 4. 若确认数据已交接，再彻底删除
# userdel -r $USERNAME           # login01（-r 连同 home 一起删）
# ssh login02 "userdel $USERNAME" # login02（home 在 NFS，只删用户记录）
# rm -rf /data/$USERNAME          # 手动确认后再删数据目录

# 验证
sacctmgr show user $USERNAME     # 应返回空
ssh login01 "id $USERNAME" 2>&1  # 应报 no such user（若已彻底删除）
```

#### 临时限制/恢复用户

```bash
# 暂停提交（异常行为，如大量提交挤占调度队列）
sacctmgr modify user alice set MaxSubmitJobs=0
# 恢复
sacctmgr modify user alice set MaxSubmitJobs=-1

# 临时扩容 GPU 配额（紧急项目）
sacctmgr modify user alice set MaxTRES=gres/gpu=256
# 恢复默认
sacctmgr modify user alice set MaxTRES=gres/gpu=128
```

### 1.5 常用日志查看

```bash
# 实时跟踪 slurmctld 日志
tail -f /var/log/slurm/slurmctld.log

# 过滤错误
grep -E "error|Error|fatal|FATAL" /var/log/slurm/slurmctld.log | tail -30

# 查找特定作业的日志
grep "JobId=12345" /var/log/slurm/slurmctld.log

# 调度决策日志
grep "Backfill\|sched" /var/log/slurm/slurmsched.log | tail -20
```


---

## 3. 资源配额与抢占

### 3.1 配额层次

资源限制从多层叠加，**最终生效值取各层最小值**：

```
User 限制  ∩  Account 限制  ∩  QOS 限制  ∩  Partition 限制
```

**限制维度：**

| 维度 | 参数示例 | 说明 |
|------|---------|------|
| 同时运行 GPU 数 | `MaxTRES=gres/gpu=80` | 用户最多同时使用 80 GPU |
| 账号组 GPU 上限 | `GrpTRES=gres/gpu=300` | 部门所有用户加总不超过 300 GPU |
| GPU 时间配额 | `GrpTRESRunMins=gres/gpu=6000000` | 账号本季度 100000 GPU 小时 |
| 并发作业数 | `MaxJobsPerUser=20` | 防止一个用户占满调度队列 |
| 最大提交数 | `MaxSubmitJobs=200` | 含 PENDING 的作业总数 |
| 单作业时限 | `MaxWallDurationPerJob=7-00:00:00` | 单个作业最长运行时间 |

### 3.2 账号树配置

```bash
# ────────────────────────────────────────────────
# 根账号：必须存在，是整个账号树的起点
# Description: 显示名称（sacctmgr show 中可见）
# ────────────────────────────────────────────────
sacctmgr add account root Description="Root Account" Organization="AI-Lab"

# ────────────────────────────────────────────────
# 部门账号
# Fairshare:  FairShare 权重，决定该账号"应得"的资源份额比例
#             各部门权重之和不必等于 1000，调度器计算的是相对比例
#             nlp:cv:llm:shared = 300:300:300:100，总占比约 30%:30%:30%:10%
# GrpTRES:    账号下所有用户同时运行的 GPU 总上限
#             超出后账号内所有新作业 PENDING，原因：AssocGrpGRESLimit
# ────────────────────────────────────────────────
sacctmgr add account nlp_group  \
  Description="NLP Research Group" Organization="AI-Lab" \
  Fairshare=300 \
  GrpTRES=gres/gpu=300           # nlp 部门最多同时占用 300 GPU

sacctmgr add account cv_group   \
  Description="Computer Vision Group" Organization="AI-Lab" \
  Fairshare=300 \
  GrpTRES=gres/gpu=300

sacctmgr add account llm_group  \
  Description="LLM Pre-Training Group" Organization="AI-Lab" \
  Fairshare=300 \
  GrpTRES=gres/gpu=300

sacctmgr add account shared_pool \
  Description="Shared Low-Priority Pool" Organization="AI-Lab" \
  Fairshare=100 \
  GrpTRES=gres/gpu=100           # 共享池上限较小，用于填充空闲资源

# ────────────────────────────────────────────────
# 用户配置
# Account:        用户可用的账号（可多个，逗号分隔）
# DefaultAccount: 提交作业时不加 --account 时的默认账号
# MaxTRES:        该用户同时运行的最大 GPU 数（跨所有作业加总）
#                 超出后新作业 PENDING，原因：QOSMaxGRESPerUser 或 AssocMaxGRESPerUser
# MaxSubmitJobs:  最大提交（运行 + 排队）作业总数，防止单人刷满队列
# ────────────────────────────────────────────────
sacctmgr add user alice \
  Account=nlp_group \
  DefaultAccount=nlp_group \
  MaxTRES=gres/gpu=80 \          # alice 个人最多占 80 GPU
  MaxSubmitJobs=200              # 最多同时 200 个作业（含排队）

sacctmgr add user bob \
  Account=nlp_group \
  DefaultAccount=nlp_group \
  MaxTRES=gres/gpu=80 \
  MaxSubmitJobs=200

# 跨项目用户：carol 平时用 cv_group，也可切到 shared_pool 跑低优作业
# 提交时用 --account=shared_pool 切换账号
sacctmgr add user carol \
  Account=cv_group,shared_pool \
  DefaultAccount=cv_group \
  MaxTRES=gres/gpu=80

# ────────────────────────────────────────────────
# 查看账号树（含关联关系）
# tree:    以树形结构展示（根→部门→用户）
# format:  选择展示字段（可自由组合）
# withusage: 同时显示当前使用量（RawUsage）
# ────────────────────────────────────────────────
sacctmgr show assoc \
  format=Cluster,Account,User,Fairshare,GrpTRES,MaxTRES,MaxSubmit \
  tree withusage
```

### 3.3 QOS 配置

```bash
# ════════════════════════════════════════════════
# debug QOS：快速调试
# ════════════════════════════════════════════════
sacctmgr add qos debug \
  Priority=10000 \               # 最高优先级，确保调试作业快速启动
  MaxTRESPerUser=gres/gpu=8 \    # 单用户最多 1 节点（1×8 GPU），不允许多节点调试
  MaxTRESPerJob=gres/gpu=8 \     # 单作业上限同上
  MaxJobsPerUser=2 \             # 同时最多 2 个调试作业，防止占用调试资源
  MaxSubmitJobsPerUser=5 \       # 含排队最多 5 个
  MaxWallDurationPerJob=01:00:00 \  # 最长 1 小时，超时自动终止
  GrpTRES=gres/gpu=32            # 全集群 debug QOS 同时占用上限，防止刷调试

# ════════════════════════════════════════════════
# normal QOS：默认等级，覆盖大多数用户的日常训练
# ════════════════════════════════════════════════
sacctmgr add qos normal \
  Priority=100 \                 # 基础优先级（FairShare 在此基础上加权）
  MaxTRESPerUser=gres/gpu=200 \  # 单用户并发上限 200 GPU（约 25 节点）
  MaxTRESPerJob=gres/gpu=64 \    # 单作业最多 8 节点，避免单作业独占过多资源
  MaxJobsPerUser=20 \            # 并发运行作业数
  MaxSubmitJobsPerUser=200 \     # 含排队作业总数（支持超参搜索数组任务）
  MaxWallDurationPerJob=7-00:00:00  # 最长 7 天

# ════════════════════════════════════════════════
# high QOS：高优先级用户（付费 / 紧急项目）
# ════════════════════════════════════════════════
sacctmgr add qos high \
  Priority=500 \                 # 优先级高于 normal 5 倍
  MaxTRESPerUser=gres/gpu=400 \  # 可使用集群 40% 的 GPU（适合大规模预训练）
  MaxTRESPerJob=gres/gpu=128 \   # 单作业最多 16 节点
  MaxJobsPerUser=10 \
  Preempt=normal,low \           # high 作业可抢占 normal 和 low 的作业
  PreemptMode=REQUEUE \          # 被抢占作业重新排队（需作业支持断点续训）
  GraceTime=300                  # 抢占前给被抢占作业 5 分钟保存 checkpoint

# ════════════════════════════════════════════════
# urgent QOS：紧急作业（如故障复现、线上事故，管理员手动授权）
# ════════════════════════════════════════════════
sacctmgr add qos urgent \
  Priority=50000 \               # 极高优先级，几乎必定排到队首
  MaxTRESPerUser=gres/gpu=64 \   # 限制单次使用量，避免滥用
  MaxJobsPerUser=1 \             # 一次只能有 1 个 urgent 作业
  MaxSubmitJobsPerUser=3 \
  MaxWallDurationPerJob=12:00:00 \  # 最长 12 小时，紧急作业不应长时间运行
  Preempt=high,normal,low \     # 可抢占一切非 urgent 作业
  PreemptMode=REQUEUE \
  GraceTime=600                  # 给被抢占作业 10 分钟保存（大模型 checkpoint 可能较慢）

# ════════════════════════════════════════════════
# low QOS：后台填充作业（充分利用集群空闲时段）
# ════════════════════════════════════════════════
sacctmgr add qos low \
  Priority=10 \                  # 极低优先级，仅在无其他作业时运行
  MaxTRESPerUser=gres/gpu=200 \  # 填充上限（避免填满后正常作业排不进来）
  MaxJobsPerUser=50 \
  MaxSubmitJobsPerUser=500 \     # 支持大批量低优先级任务
  UsageFactor=0.5                # 计费系数 0.5：运行 1 小时只计 0.5 小时 GPU 用量
                                 # 鼓励用户提交 low QOS 填充集群空隙

# ════════════════════════════════════════════════
# 将 QOS 权限授予账号
# set QOS=:    覆盖（替换已有配置）
# set QOS+=:   追加（在已有基础上增加）
# ════════════════════════════════════════════════
sacctmgr modify account root        set QOS=normal,low,debug  # 根账号继承，所有人可用
sacctmgr modify account nlp_group   set QOS+=high             # NLP 团队额外获得 high
sacctmgr modify account cv_group    set QOS+=high
sacctmgr modify account llm_group   set QOS+=high,urgent      # LLM 团队获得最高权限

# 对特定用户单独授权（不经账号层）
sacctmgr modify user alice set QOS+=urgent   # alice 个人可用 urgent QOS
```

### 3.4 抢占机制

**抢占链：** `urgent → high → normal → low`（高 QOS 可抢占所有低 QOS）

**抢占模式：**

| 模式 | 被抢占作业命运 | 生产建议 |
|------|-------------|---------|
| `REQUEUE` | 被杀后重新进入 PENDING 队列 | **推荐**，需作业支持断点续训 |
| `CANCEL` | 直接取消，不重排队 | 用户损失大，谨慎使用 |
| `CHECKPOINT` | 保存 checkpoint 后排队 | 需特殊编译支持，实现复杂 |

**关键配置（slurm.conf 中已包含）：**
```ini
PreemptType=preempt/qos
PreemptMode=REQUEUE
PreemptParameters=send_user_signal=SIGTERM,gracetime=300
```

**作业如何响应抢占（用户代码）：**

```python
# 捕获 SIGTERM，保存 checkpoint 后退出
import signal, sys

def sigterm_handler(signum, frame):
    trainer.save_checkpoint("emergency.pt")
    print("Checkpointed, exiting for preemption...")
    sys.exit(0)

signal.signal(signal.SIGTERM, sigterm_handler)
```

```bash
# sbatch 脚本开启抢占信号
#SBATCH --signal=B:TERM@300     # 结束/被抢占前 300 秒发 SIGTERM
```

### 3.5 配额查询与调整命令

```bash
# ════════════════════════════════════════════════
# 查看命令（只读，不影响集群）
# ════════════════════════════════════════════════

# 查看账号树的完整配额配置 + 当前使用量
# Fairshare:   分配权重（目标份额）
# GrpTRES:     部门 GPU 总上限
# MaxTRES:     用户个人 GPU 上限
# RawUsage:    历史累计用量（影响 FairShare 得分）
sacctmgr show assoc \
  format=Cluster,Account,User,Fairshare,GrpTRES,MaxTRES,RawUsage \
  tree withusage

# 查看单个用户的全部关联信息（最常用）
# withassoc: 展开关联表（否则只看到用户基础信息）
sacctmgr show user alice withassoc \
  format=User,Account,DefaultQOS,QOS,MaxTRES,MaxSubmit,GrpTRES

# 查看所有 QOS 的详细配置
# 关注：Priority、MaxTRESPU（per user）、Preempt、GraceTime
sacctmgr show qos \
  format=Name,Priority,GrpTRES,MaxTRESPU,MaxTRESPJ,MaxJobsPU,MaxWall,Preempt,PreemptMode,GraceTime,UsageFactor

# 实时查看各账号正在使用的 GPU 数（运行中作业加总）
for acct in nlp_group cv_group llm_group shared_pool; do
    used=$(squeue -h -A $acct -t R -o "%b" \
           | grep -o 'gpu:[0-9]*' \
           | awk -F: '{s+=$2} END{print s+0}')
    limit=$(sacctmgr -n show assoc account=$acct \
            format=GrpTRES | grep -o 'gpu=[0-9]*' | head -1 | cut -d= -f2)
    echo "$acct: $used / ${limit:-?} GPU running"
done

# 查看 FairShare 状态（历史用量多 → 得分低 → 优先级低）
# NormShares:  归一化目标份额（0~1）
# NormUsage:   归一化实际使用量（0~1）
# FairShare:   最终得分（0~1，越高越优先）；> 1 说明用量低于目标份额
sshare -l -a | sort -k7 -rn | head -20

# 查看作业优先级分解（诊断为什么某个作业排不上去）
# AGE:       等待时间加分
# FAIRSHARE: FairShare 得分加分
# QOS:       QOS 优先级加分
# PART:      分区优先级加分
sprio -j 12345 -l
sprio -l | sort -k2 -rn | head -10   # 查看全队列前 10 优先级作业

# 查看用量报表（上周，按用户，TRES=GPU）
# Used:       实际 GPU×小时 用量（已折算 UsageFactor）
# Efficiency: GPU 时间 / 分配时间（反映作业内 GPU 利用率）
sreport cluster AccountUtilizationByUser \
  Start=$(date -d '7 days ago' +%Y-%m-%d) End=now \
  Tres=gres/gpu \
  Format=Account,Login,Used,Efficiency

# 查看本月各账号的 GPU 使用量趋势
sreport cluster AccountUtilizationByUser \
  Start=$(date -d 'last month' +%Y-%m-01) End=now \
  Tres=gres/gpu \
  Format=Account,Used,Energy

# ════════════════════════════════════════════════
# 调整命令（会立即生效，影响排队中的作业）
# ════════════════════════════════════════════════

# 临时扩大账号 GPU 上限（紧急项目，月末冲刺）
sacctmgr modify account llm_group set GrpTRES=gres/gpu=500
# 恢复
sacctmgr modify account llm_group set GrpTRES=gres/gpu=300

# 调整用户个人 GPU 上限
sacctmgr modify user alice set MaxTRES=gres/gpu=160   # 临时扩容
sacctmgr modify user alice set MaxTRES=gres/gpu=80    # 恢复原配额

# 暂停用户提交（异常占用、账号欠费）
# MaxSubmitJobs=0: 禁止所有提交（现有作业不受影响，继续运行）
sacctmgr modify user bob set MaxSubmitJobs=0
# 恢复：-1 表示不限制
sacctmgr modify user bob set MaxSubmitJobs=-1

# 授权/撤销特定 QOS（紧急项目授权）
sacctmgr modify user carol set QOS+=urgent   # 授权
sacctmgr modify user carol set QOS-=urgent   # 撤销

# 批量修改（整个账号下所有用户）
# 不要在高峰期执行，可能触发大量作业重新调度
sacctmgr modify user where account=nlp_group set MaxTRES=gres/gpu=100

# 调整 FairShare 权重（季度初重新分配份额）
sacctmgr modify account nlp_group set Fairshare=400   # 增加 NLP 权重
sacctmgr modify account cv_group  set Fairshare=200   # 减少 CV 权重
# 效果：NLP 排队优先级提升，CV 下降（当两者历史用量相近时）

# 设置 GPU 时间配额（按季度分配计算资源，控制总量）
# 单位：GPU×分钟；100000 GPU 小时 = 6000000 GPU 分钟
sacctmgr modify account nlp_group set GrpTRESRunMins=gres/gpu=6000000
# 查看消耗进度
sacctmgr show assoc account=nlp_group withusage \
  format=Account,GrpTRESRunMinsPU,GrpTRESRunMins,RawUsage
# 季度末重置（或手动设回 -1 解除）
sacctmgr modify account nlp_group set GrpTRESRunMins=gres/gpu=-1
```

---

## 4. 资源分配最佳实践

> **关于 QOS 方案选择**：本章（§4）介绍的是 **按档位划分** 的 QOS 方案（small/medium/large/express/low），适用于以 GPU 卡数分档管理的场景，是本集群推荐的生产方案。§3.3 中介绍的 QOS（urgent/high/normal/low/debug）是 **按优先级划分** 的通用方案，作为参考。**两套方案二选一**，不要混用。如采用本章方案，需将 slurm.conf 中的 `AllowQOS` 和 README 中的 QOS 说明同步更新。

**背景**：50 名算法工程师，1000 GPU（125 节点 × 8），设三个档位 + 班车场景。

---

### 4.1 档位设计

```
档位      GPU 数    节点数    适用场景
─────────────────────────────────────────
small      8  卡    1 节点    调试、消融实验、单机训练
medium    16  卡    2 节点    中等规模训练、多机验证
large     64  卡    8 节点    大规模预训练、全量 SFT
express  512+ 卡   64+ 节点   班车：重点任务独占时段，提前预约
```

---

### 4.2 分区创建

分区决定哪些节点接受作业、以及默认行为。QOS 则控制每个用户在分区内能用多少资源。

```bash
# ── 通用 GPU 分区（默认，所有用户可见）──
# Nodes:        该分区包含的节点
# Default=YES:  用户不加 --partition 时默认使用此分区
# MaxTime:      分区内作业运行的绝对上限（超过此值作业被终止）
# DefaultTime:  用户不加 --time 时的默认时限（短一些，倒逼用户显式指定）
# State=UP:     分区正常接受作业
scontrol create partition \
  PartitionName=gpu \
  Nodes=gpu[001-125] \
  Default=YES \
  MaxTime=UNLIMITED \
  DefaultTime=01:00:00 \
  State=UP

# ── 班车专属分区（仅 express 用户使用，物理上复用同一批节点）──
# 独立分区便于管理员查看班车任务，也方便 Reservation 绑定
scontrol create partition \
  PartitionName=express \
  Nodes=gpu[001-125] \
  Default=NO \
  MaxTime=UNLIMITED \
  DefaultTime=12:00:00 \
  State=UP \
  AllowQOS=express            # 只允许 express QOS 的作业进入此分区

# 查看所有分区
sinfo -o "%P %a %l %D %T"
```

---

### 4.3 账号与用户创建

```bash
# ════════════════════════════════════════
# 账号（对应部门/项目组）
# ════════════════════════════════════════

# 根账号（必须先创建，是整个账号树的根）
sacctmgr add account root Description="Root Account"

# 部门账号
# Fairshare: FairShare 权重，决定该部门"应得"的资源比例
#            3 个部门各 300，权重相同，长期来看各占 1/3 集群资源
sacctmgr add account nlp_group \
  Description="NLP Group" \
  Fairshare=300

sacctmgr add account cv_group \
  Description="CV Group" \
  Fairshare=300

sacctmgr add account llm_group \
  Description="LLM Group" \
  Fairshare=300

# 查看账号树
sacctmgr show account withassoc format=Account,Fairshare,GrpTRES

# ════════════════════════════════════════
# 用户
# ════════════════════════════════════════

# 单个用户
# Account:        用户所属账号（可多个，逗号分隔）
# DefaultAccount: 提交时不加 --account 时使用的默认账号
# MaxTRES:        该用户同时持有的 GPU 上限（跨所有作业加总）
sacctmgr add user alice \
  Account=nlp_group \
  DefaultAccount=nlp_group \
  MaxTRES=gres/gpu=128

# 批量创建（从用户列表文件）
# users.txt 每行一个：用户名 账号
# alice  nlp_group
# bob    nlp_group
# carol  cv_group
while read username account; do
    sacctmgr add user $username \
      Account=$account \
      DefaultAccount=$account \
      MaxTRES=gres/gpu=128
done < users.txt

# 用户属于多个账号（跨项目合作）
sacctmgr add user dave \
  Account=nlp_group,cv_group \
  DefaultAccount=nlp_group \
  MaxTRES=gres/gpu=128

# 查看所有用户的账号关联和配额
sacctmgr show assoc format=Account,User,MaxTRES,QOS tree

# 调整单个用户配额（临时扩容）
sacctmgr modify user alice set MaxTRES=gres/gpu=256

# 暂停用户（禁止提交，现有作业不受影响）
sacctmgr modify user alice set MaxSubmitJobs=0
sacctmgr modify user alice set MaxSubmitJobs=-1   # 恢复
```

---

### 4.4 QOS 创建

每个 QOS 只控制一件事：**该 QOS 下用户同时最多持有多少 GPU**。不限作业数、不限时间。

```bash
# sacctmgr delete qos small medium large express low  # 重建时先清理旧配置

# small：调试档
# Priority=500: 优先级最高，调试作业快速排到前面
# MaxTRESPerUser: 用户用此 QOS 时同时最多持有 8 GPU（1 节点）
sacctmgr add qos small \
  Priority=500 \
  MaxTRESPerUser=gres/gpu=8

# medium：日常训练档
sacctmgr add qos medium \
  Priority=200 \
  MaxTRESPerUser=gres/gpu=16

# large：大规模训练档
sacctmgr add qos large \
  Priority=100 \
  MaxTRESPerUser=gres/gpu=64

# low：空闲填充，优先级最低，可被所有档位抢占
# UsageFactor=0.5: 计费打 5 折，激励用户利用空闲时段提交填充作业
sacctmgr add qos low \
  Priority=10 \
  MaxTRESPerUser=gres/gpu=64 \
  UsageFactor=0.5

# express：班车档，管理员按需手动授权给具体用户
# Preempt: 可抢占所有普通档位的作业
# PreemptMode=REQUEUE: 被抢占的作业重新排队，不丢失
# GraceTime=600: 给被抢占的作业 10 分钟时间保存 checkpoint 后再终止
sacctmgr add qos express \
  Priority=10000 \
  MaxTRESPerUser=gres/gpu=512 \
  Preempt=large,medium,small,low \
  PreemptMode=REQUEUE \
  GraceTime=600

# ── 将 QOS 授权给账号 ──
# small/medium/low：所有账号默认可用
sacctmgr modify account root      set QOS=small,medium,low
# large：按团队开放
sacctmgr modify account nlp_group set QOS+=large
sacctmgr modify account cv_group  set QOS+=large
sacctmgr modify account llm_group set QOS+=large
# express：按需单独授权给具体用户，用完撤销
sacctmgr modify user alice set QOS+=express   # 授权
sacctmgr modify user alice set QOS-=express   # 撤销

# ── 验证 ──
sacctmgr show qos format=Name,Priority,MaxTRESPU,Preempt,PreemptMode,GraceTime,UsageFactor
```

> **MaxTRESPerUser（QOS）与 MaxTRES（User）的关系**：两者同时生效，取最小值。
> 例如用户 `MaxTRES=128`，使用 large QOS（`MaxTRESPerUser=64`），实际上限是 64 GPU。
> 如果希望某用户在 large QOS 下能用 128 GPU，单独给他调高 `MaxTRES` 即可，不影响其他人。

---

### 4.5 班车场景操作

班车用于**重点任务**（预训练、关键里程碑），提前和大家约好时间窗口。

#### 方式一：预留 Reservation（推荐，计划内班车）

预留在指定时段把节点专属给某个用户/账号，其他作业自动绕开。

```bash
# 创建预留：2024-03-15 22:00 起，独占 64 节点 24 小时
scontrol create reservation \
  ReservationName=express_20240315 \
  StartTime=2024-03-15T22:00:00 \
  Duration=24:00:00 \
  Nodes=gpu[001-064] \
  Users=alice,bob \
  Flags=IGNORE_JOBS           # 不驱逐节点上已有作业，等其自然结束

# 提前 2 小时 drain 这批节点（让现有作业跑完，不再接新作业）
scontrol update NodeName=gpu[001-064] State=drain \
  Reason="express reservation at 22:00"

# 查看预留详情
scontrol show reservation express_20240315

# 用户提交班车作业（指定预留名才能使用这批节点）
sbatch --reservation=express_20240315 \
       --partition=express \
       --qos=express \
       --nodes=64 --gres=gpu:8 \
       pretrain.sh

# 班车结束，清理
scontrol update NodeName=gpu[001-064] State=undrain
scontrol delete reservation express_20240315
```

#### 方式二：临时提权（紧急班车，立即开始）

```bash
# 授权用户 express QOS，调度器自动抢占低优先级作业
sacctmgr modify user alice set QOS+=express

sbatch --partition=express --qos=express \
       --nodes=32 --gres=gpu:8 \
       pretrain.sh

# 班车跑完后立即撤销，防止长期占用
sacctmgr modify user alice set QOS-=express
```

| | 预留 | 临时提权 |
|--|------|---------|
| 适合 | 计划内，时间确定 | 紧急，需立即开始 |
| 对其他用户 | 提前通知，可预期 | 作业随时被抢占 |
| 推荐 | ✅ 日常班车 | 紧急情况 |

---

### 4.6 状态查看

```bash
# 按 QOS 汇总当前运行中的作业和 GPU 数
squeue -t R -o "%q %b" | awk '
  {split($2,g,":");sum[$1]+=g[2]}
  END {for(q in sum) print q": "sum[q]" GPUs"}
' | sort
# 输出示例：
#   small: 80 GPUs
#   medium: 64 GPUs
#   large: 192 GPUs
#   low: 128 GPUs

# 查看各用户实时用卡量（排行榜）
squeue -t R -o "%u %b" | awk '
  {split($2,g,":");sum[$1]+=g[2]}
  END {for(u in sum) print sum[u]" "u}
' | sort -rn | head -15

# 查看当前预留
scontrol show reservation

# 查看 FairShare（历史用量多的用户优先级自动降低）
sshare -a --format=Account,User,NormShares,NormUsage,FairShare | head -20
```


## 5. 维护流程

### 5.1 计划维护（标准流程）

```bash
# Step 1: drain 节点，等现有作业完成
scontrol update NodeName=gpu001 State=drain Reason="planned maintenance $(date +%Y-%m-%d)"
watch -n 30 "squeue -w gpu001"   # 等待作业结束

# Step 2: 确认空闲后登录维护
sinfo -N -n gpu001   # 显示 drained 或 drain~idle
ssh gpu001

# Step 3: 维护完成，恢复节点
scontrol update NodeName=gpu001 State=undrain
sinfo -N -n gpu001   # 确认回到 idle
```

### 5.2 整集群停机

```bash
# 停止接受新作业
scontrol update PartitionName=ALL State=INACTIVE

# 等待所有作业完成（或通知用户取消）
watch -n 60 "squeue -t R | wc -l"

# drain 所有节点
scontrol update NodeName=gpu[001-125] State=drain Reason="cluster maintenance"

# 按序停止服务
ansible gpu -m systemd -a "name=slurmd state=stopped"
systemctl stop slurmctld    # mgmt01
systemctl stop slurmctld    # mgmt02
systemctl stop slurmdbd
systemctl stop mariadb

# ── 执行维护（升级/硬件更换）──

# 恢复（按序启动）
systemctl start mariadb
systemctl start slurmdbd
systemctl start slurmctld
ansible gpu -m systemd -a "name=slurmd state=started"
scontrol update NodeName=gpu[001-125] State=undrain
scontrol update PartitionName=ALL State=UP
```

### 5.3 Slurm 滚动升级

```bash
# 原则：控制节点先升级，计算节点分批滚动升级，不停集群

# Step 1: 备份
cp -r /etc/slurm /etc/slurm.bak.$(date +%Y%m%d)
/usr/local/bin/backup-slurmdb.sh

# Step 2: 升级控制节点
systemctl stop slurmctld
apt-get install -y slurm-slurmctld=<new_version>
systemctl start slurmctld

# Step 3: 分批升级计算节点（每批 drain → 升级 → undrain）
BATCHES=("gpu[001-025]" "gpu[026-050]" "gpu[051-075]" "gpu[076-100]" "gpu[101-125]")
for batch in "${BATCHES[@]}"; do
    scontrol update NodeName=$batch State=drain Reason="slurm upgrade"
    # 等待该批节点上的作业完成
    while squeue -w $batch -t R -h | grep -q .; do sleep 60; done
    ansible $batch -m apt -a "name=slurm-slurmd state=latest"
    ansible $batch -m systemd -a "name=slurmd state=restarted daemon_reload=yes"
    scontrol update NodeName=$batch State=undrain
    sleep 120   # 观察 2 分钟
done
```

### 5.4 每日巡检

```bash
#!/bin/bash
# /usr/local/bin/daily-check.sh（建议每天 8:00 AM cron 执行）

DATE=$(date +%Y-%m-%d)
LOG=/var/log/slurm/daily-check-${DATE}.log
echo "=== Slurm Daily Check: $DATE ===" | tee $LOG

# 节点状态
echo "--- Drain/Down Nodes ---" | tee -a $LOG
sinfo -R -h | tee -a $LOG

# GPU 温度/ECC 快速扫描
echo "--- GPU Health Snapshot ---" | tee -a $LOG
for node in $(sinfo -h -N -o "%N" | head -20); do
    ssh -o ConnectTimeout=3 -o BatchMode=yes $node \
      "nvidia-smi --query-gpu=index,temperature.gpu,ecc.errors.uncorrected.volatile.total \
       --format=csv,noheader 2>/dev/null" 2>/dev/null | \
    while IFS=',' read idx temp ecc; do
        temp=$(echo $temp | tr -d ' '); ecc=$(echo $ecc | tr -d ' ')
        [ "$temp" -gt 80 ] 2>/dev/null && echo "WARN $node GPU$idx: ${temp}°C" | tee -a $LOG
        [ "$ecc"  -gt 0  ] 2>/dev/null && echo "CRIT $node GPU$idx: ECC DBE=$ecc" | tee -a $LOG
    done
done

# 存储使用
echo "--- Storage ---" | tee -a $LOG
df -h /home /data 2>/dev/null | tee -a $LOG

# slurmctld 错误
echo "--- Recent Errors ---" | tee -a $LOG
grep -c "error\|ERROR" /var/log/slurm/slurmctld.log 2>/dev/null | \
  xargs -I{} echo "slurmctld error count today: {}" | tee -a $LOG

echo "=== Done ===" | tee -a $LOG
```

```bash
echo "0 8 * * * root /usr/local/bin/daily-check.sh" > /etc/cron.d/slurm-daily-check
```

### 5.5 数据库备份

```bash
#!/bin/bash
# /usr/local/bin/backup-slurmdb.sh（每周日凌晨 1:30 cron 执行）

BACKUP_DIR=/data/slurm/backups/slurmdb
BACKUP_FILE=${BACKUP_DIR}/slurm_acct_db_$(date +%Y%m%d_%H%M%S).sql.gz
mkdir -p $BACKUP_DIR

# 使用 .my.cnf 文件认证，不在命令行暴露密码
mysqldump --defaults-file=/root/.my.cnf slurm_acct_db | gzip > $BACKUP_FILE

[ $? -eq 0 ] && echo "Backup OK: $BACKUP_FILE" \
             || { echo "Backup FAILED!"; exit 1; }

# 保留 30 天
find $BACKUP_DIR -name "*.sql.gz" -mtime +30 -delete
```

```bash
echo "30 1 * * 0 root /usr/local/bin/backup-slurmdb.sh" >> /etc/cron.d/slurm-weekly
```

### 5.6 Slurm 服务重启

```bash
# 重启 slurmctld（不影响已运行作业，会从 StateSaveLocation 自动恢复）
systemctl restart slurmctld
# 等待 30 秒，观察节点重新注册
watch -n 5 "sinfo | grep -c idle"

# 重启 slurmdbd（先确认 MariaDB 正常）
systemctl status mariadb
systemctl restart slurmdbd
sacctmgr ping   # 验证重新连接

# 重启单个计算节点的 slurmd
# 必须先 drain 节点，等作业结束
scontrol update NodeName=gpu001 State=drain Reason="slurmd restart"
ssh gpu001 "systemctl restart slurmd"
scontrol update NodeName=gpu001 State=undrain

# 重新分发配置（修改 slurm.conf 后）
ansible all -m copy -a "src=/etc/slurm/slurm.conf dest=/etc/slurm/slurm.conf"
scontrol reconfigure   # 通知所有节点重载配置（不重启服务）
```

---

### 5.7 扩容：永久添加新节点

> **适用场景**：采购到位的新机器首次加入集群。与临时 `drain/undrain` 不同，本操作涉及配置文件变更，需要 `scontrol reconfigure`。

#### 前置确认

```bash
# 新节点主机名/IP 已在 /etc/hosts 或 DNS 中登记
grep gpu126 /etc/hosts       # 示例：新节点 gpu126，10.10.0.126

# 确认新节点时间同步正常（偏差 > 1s 会导致 Munge 认证失败）
ssh gpu126 "chronyc tracking | grep 'System time'"

# 确认新节点操作系统账号 slurm/munge 的 uid/gid 与集群一致
ssh gpu126 "id slurm; id munge"
# 应与管理节点一致：uid=1001(slurm) uid=1002(munge)
```

#### Step 1：在新节点完成基础环境

```bash
# 系统初始化（关 swap、内核参数）——参考 deploy.md §3
ssh gpu126 "swapoff -a && sed -i '/swap/d' /etc/fstab"

# 安装 Munge 并分发密钥
ssh gpu126 "apt-get install -y munge libmunge-dev"
scp /etc/munge/munge.key gpu126:/etc/munge/munge.key
ssh gpu126 "chown munge:munge /etc/munge/munge.key && chmod 400 /etc/munge/munge.key"
ssh gpu126 "systemctl enable --now munge"

# 验证 Munge 认证（管理节点 → 新节点）
munge -n | ssh gpu126 unmunge    # 应返回 STATUS: Success

# 挂载 NFS（/home、/data）
ssh gpu126 "mount -a && df -h /home /data"
```

#### Step 2：安装 slurmd + 监控组件

```bash
# 安装 slurmd（参考 deploy.md §8，以下为核心步骤）
ssh gpu126 << 'REMOTE'
    apt-get install -y ohpc-slurm-client
    mkdir -p /var/spool/slurmd /var/log/slurm /run/slurm
    chown slurm:slurm /var/spool/slurmd /var/log/slurm /run/slurm
REMOTE

# 软链接配置文件（与其他节点保持一致）
ssh gpu126 << 'REMOTE'
    ln -sf /data/slurm-conf/slurm.conf  /etc/slurm/slurm.conf
    ln -sf /data/slurm-conf/gres.conf   /etc/slurm/gres.conf
    ln -sf /data/slurm-conf/cgroup.conf /etc/slurm/cgroup.conf
REMOTE

# 安装 DCGM + Node Exporter + NHC（批量部署参考 ops.md §2.3）
ansible gpu126 -m copy -a "src=/usr/local/bin/node_exporter dest=/usr/local/bin/ mode=0755"
ansible gpu126 -m copy -a "src=/etc/systemd/system/node-exporter.service dest=/etc/systemd/system/"
ansible gpu126 -m systemd -a "name=node-exporter state=started enabled=yes daemon_reload=yes"
ansible gpu126 -m copy -a "src=/usr/local/bin/dcgm-exporter dest=/usr/local/bin/ mode=0755"
ansible gpu126 -m systemd -a "name=dcgm-exporter state=started enabled=yes"
```

#### Step 3：获取新节点的硬件参数

```bash
# 在新节点上运行，获取实际 CPU/内存值，填入 slurm.conf
ssh gpu126 "slurmd -C"
# 示例输出（关注 Sockets/CoresPerSocket/ThreadsPerCore/RealMemory/TmpDisk）：
# NodeName=gpu126 CPUs=208 Boards=1 SocketsPerBoard=2 CoresPerBoard=104
# ThreadsPerCore=2 RealMemory=1980431 TmpDisk=3000000
```

#### Step 4：更新 slurm.conf

> `slurm.conf` 存放在 NFS `/data/slurm-conf/`，编辑一处全集群生效。

```bash
# 编辑 /data/slurm-conf/slurm.conf
# 找到 NodeName= 那一行，将 gpu126 加入范围

# 扩展前：
# NodeName=gpu[001-125] Sockets=2 CoresPerSocket=52 ...

# 扩展后（新节点硬件规格相同，直接扩展范围）：
# NodeName=gpu[001-126] Sockets=2 CoresPerSocket=52 ...

# 若新节点规格不同（如更新一代 GPU），单独增加一行：
# NodeName=gpu126 Sockets=2 CoresPerSocket=64 ThreadsPerCore=2 \
#   RealMemory=1980000 Gres=gpu:h800:8 TmpDisk=3000000 \
#   Features=h800,infiniband State=UNKNOWN

# 将新节点加入分区（修改 PartitionName=gpu 的 Nodes= 行）
# 扩展前：Nodes=gpu[001-125]
# 扩展后：Nodes=gpu[001-126]
```

#### Step 5：更新 topology.conf（InfiniBand 拓扑）

```bash
# 编辑 /data/slurm-conf/topology.conf
# 将新节点加入对应的叶交换机（根据机柜/IB 连接关系决定）
# 示例：gpu126 连接到 leaf4
# 修改前：SwitchName=leaf4   Nodes=gpu[097-125]
# 修改后：SwitchName=leaf4   Nodes=gpu[097-126]
```

#### Step 6：更新 Prometheus 监控目标

```bash
# 将新节点加入 Prometheus 的 file_sd 发现文件
# 编辑 /etc/prometheus/targets/nodes.json，追加新节点
python3 - << 'EOF'
import json, re

path = "/etc/prometheus/targets/nodes.json"
with open(path) as f:
    targets = json.load(f)

# 追加新节点（node_exporter:9100）
targets[0]["targets"].append("gpu126:9100")

with open(path, "w") as f:
    json.dump(targets, f, indent=2)

print("Done:", targets[0]["targets"][-3:])
EOF

# Prometheus 通过 file_sd 每 60 秒自动刷新，无需重启
curl -s http://localhost:9090/api/v1/targets | python3 -m json.tool | grep gpu126
```

#### Step 7：通知集群重载配置，启动 slurmd

```bash
# 通知 slurmctld 重新读取 slurm.conf（不重启，不影响运行中作业）
scontrol reconfigure

# 验证新节点已出现在 Slurm（此时状态为 unknown 或 down，等 slurmd 启动后变 idle）
sinfo -n gpu126

# 启动新节点上的 slurmd
ansible gpu126 -m systemd -a "name=slurmd state=started enabled=yes"

# 等待节点注册（通常 10~30 秒）
watch -n 5 "sinfo -n gpu126"   # 等到 State 变为 idle
```

#### Step 8：验收

```bash
# 确认节点正常上线
scontrol show node gpu126 | grep -E "State|CfgTRES|Gres|RealMemory"

# 提交测试作业到新节点
sbatch --nodelist=gpu126 --gres=gpu:8 \
  --wrap="nvidia-smi -L && hostname" -o /tmp/gpu126_test_%j.out
sleep 30 && cat /tmp/gpu126_test_*.out
# 应输出 8 块 GPU 信息 + "gpu126"

# 确认监控指标已采集
curl -s "gpu126:9100/metrics" | grep node_cpu | head -2
curl -s "gpu126:9400/metrics" | grep DCGM_FI_DEV_GPU_UTIL | head -2
```

---

### 5.8 下线：永久剔除节点

> **适用场景**：硬件报废、节点合同到期、机柜调整等需要从集群永久移除的情况。与临时 `drain`（维护后还会恢复）不同，本操作将彻底从配置中删除节点。

#### 前置确认

```bash
# 确认该节点上没有长期运行的作业（如有，提前通知用户）
squeue -w gpu126 -o "%.10i %.15u %.8T %.12l %R"

# 查看节点当前状态
scontrol show node gpu126 | grep -E "State|Reason|RunningJobs"
```

#### Step 1：Drain 节点，等待作业结束

```bash
# Drain：停止接受新作业，等现有作业自然完成
scontrol update NodeName=gpu126 State=drain \
  Reason="decommission $(date +%Y-%m-%d)"

# 监控作业是否清空（等到 0）
watch -n 30 "squeue -w gpu126 -t R | wc -l"

# 若有长时间不结束的作业，确认后可强制取消
# scancel --nodelist=gpu126   # 谨慎：取消所有运行在此节点上的作业
```

#### Step 2：从 slurm.conf 中移除节点

```bash
# 编辑 /data/slurm-conf/slurm.conf

# 1) 缩减 NodeName 范围（若是连续编号末尾）
# 修改前：NodeName=gpu[001-126] ...
# 修改后：NodeName=gpu[001-125] ...

# 若节点在编号中间（如移除 gpu050），需拆分范围：
# 修改前：NodeName=gpu[001-126] ...
# 修改后：
# NodeName=gpu[001-049] Sockets=2 CoresPerSocket=52 ...
# NodeName=gpu[051-126] Sockets=2 CoresPerSocket=52 ...

# 2) 从所有涉及该节点的 PartitionName 的 Nodes= 中同步移除
# 修改前：Nodes=gpu[001-126]
# 修改后：Nodes=gpu[001-125]
```

#### Step 3：更新 topology.conf

```bash
# 从对应交换机中移除节点
# 修改前：SwitchName=leaf4   Nodes=gpu[097-126]
# 修改后：SwitchName=leaf4   Nodes=gpu[097-125]
```

#### Step 4：通知集群重载配置

```bash
scontrol reconfigure

# 确认节点已从 sinfo 消失
sinfo | grep gpu126   # 应无输出
scontrol show node gpu126 2>&1   # 应报 Invalid node name
```

#### Step 5：停止节点上的服务

```bash
# 停止并禁用 slurmd（节点还可登录时执行）
ssh gpu126 "systemctl stop slurmd slurmdbd dcgm-exporter node-exporter munge 2>/dev/null; \
            systemctl disable slurmd"
```

#### Step 6：从 Prometheus 监控中移除

```bash
python3 - << 'EOF'
import json

path = "/etc/prometheus/targets/nodes.json"
with open(path) as f:
    targets = json.load(f)

targets[0]["targets"] = [t for t in targets[0]["targets"] if "gpu126" not in t]

with open(path, "w") as f:
    json.dump(targets, f, indent=2)

print("Remaining count:", len(targets[0]["targets"]))
EOF
```

#### Step 7：清理其他关联配置

```bash
# 从 /etc/hosts 移除（若不使用 DNS）
sed -i '/gpu126/d' /etc/hosts

# 从 Ansible inventory 移除
# 编辑 /etc/ansible/hosts，删除 gpu126 所在行

# 清理 known_hosts（可选）
ssh-keygen -R gpu126

# 确认 Slurm 状态存储中无残留（通常 reconfigure 后自动清理，若有异常可手动）
ls /data/slurm/state/ | grep gpu126   # 若有残留文件可删除
```

#### Step 8：验收

```bash
# 确认节点已完全从集群消失
sinfo                         # gpu126 不再出现
scontrol show nodes | grep gpu126   # 无输出
sacct -N gpu126 --starttime=now-1h  # 无进行中作业记录

# 确认其余节点调度正常（剔除后分区节点数应减 1）
sinfo -p gpu -o "%D"          # 显示 gpu 分区节点总数
```
