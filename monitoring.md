# 监控与告警教程

> 覆盖：监控架构 → Prometheus 安装 → Exporter 部署 → 告警规则 → NHC 节点健康检查

---

## 1. 架构概览

```
计算节点                     监控节点                  展示/告警
┌──────────────────┐       ┌──────────────┐         ┌──────────┐
│ node_exporter:9100│──────►│              │────────►│ Grafana  │
│ dcgm_exporter:9400│       │  Prometheus  │         └──────────┘
│ slurm_exporter   │       │  :9090       │         ┌──────────┐
│ ib_exporter:9779 │       │              │────────►│AlertMgr  │──► 钉钉/邮件
└──────────────────┘       └──────────────┘         └──────────┘
```

**组件说明：**

| 组件 | 部署位置 | 端口 | 用途 |
|------|---------|------|------|
| Prometheus | mgmt01 | 9090 | 指标采集与存储 |
| Alertmanager | mgmt01 | 9093 | 告警路由与发送 |
| Grafana | mgmt01 | 3000 | 可视化看板 |
| node_exporter | 所有计算节点 | 9100 | CPU/内存/磁盘/网络指标 |
| dcgm_exporter | 所有计算节点 | 9400 | GPU 温度/利用率/ECC 错误 |
| slurm_exporter | mgmt01 | 8080 | 作业队列/节点状态指标 |
| ib_exporter | 所有计算节点 | 9779 | InfiniBand 带宽/延迟 |

---

## 2. 安装 Prometheus（mgmt01）

### 2.1 安装

```bash
PROM_VER=2.49.1
wget https://github.com/prometheus/prometheus/releases/download/v${PROM_VER}/prometheus-${PROM_VER}.linux-amd64.tar.gz
tar xzf prometheus-*.tar.gz -C /opt/
ln -s /opt/prometheus-${PROM_VER}.linux-amd64 /opt/prometheus
cp /opt/prometheus/{prometheus,promtool} /usr/local/bin/

useradd --no-create-home --shell /bin/false prometheus
mkdir -p /var/lib/prometheus
chown prometheus:prometheus /var/lib/prometheus
```

### 2.2 Systemd 服务

```bash
cat > /etc/systemd/system/prometheus.service << 'EOF'
[Unit]
Description=Prometheus
After=network.target

[Service]
User=prometheus
ExecStart=/usr/local/bin/prometheus \
  --config.file=/etc/prometheus/prometheus.yml \
  --storage.tsdb.path=/var/lib/prometheus \
  --storage.tsdb.retention.time=90d \
  --web.enable-lifecycle
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl enable --now prometheus
```

### 2.3 prometheus.yml 配置

```yaml
# /etc/prometheus/prometheus.yml
global:
  scrape_interval: 15s
  external_labels:
    cluster: 'gpu-cluster'

alerting:
  alertmanagers:
    - static_configs:
        - targets: ['localhost:9093']

rule_files:
  - /etc/prometheus/rules/*.yml

scrape_configs:
  - job_name: 'slurm'
    static_configs:
      - targets: ['mgmt01:8080']
    scrape_interval: 30s

  # 使用 file_sd 动态发现（推荐，避免维护静态节点列表）
  # 新增/删除节点只需编辑 nodes.json，无需重启 Prometheus
  - job_name: 'node'
    file_sd_configs:
      - files: ['/etc/prometheus/targets/nodes.json']
        refresh_interval: 60s

  - job_name: 'dcgm'
    file_sd_configs:
      - files: ['/etc/prometheus/targets/nodes.json']
        refresh_interval: 60s
    relabel_configs:
      # node_exporter 监听 :9100，dcgm_exporter 监听 :9400
      # 复用同一份节点列表，自动替换端口
      - source_labels: [__address__]
        regex: '([^:]+):.*'
        replacement: '$1:9400'
        target_label: __address__

  - job_name: 'ib'
    file_sd_configs:
      - files: ['/etc/prometheus/targets/nodes.json']
        refresh_interval: 60s
    relabel_configs:
      - source_labels: [__address__]
        regex: '([^:]+):.*'
        replacement: '$1:9779'
        target_label: __address__
```

**nodes.json 示例：**

```json
[
  {
    "targets": [
      "gpu001:9100",
      "gpu002:9100",
      "gpu003:9100"
    ],
    "labels": {
      "cluster": "gpu-cluster"
    }
  }
]
```

```bash
# 重载配置（不重启）
curl -X POST http://localhost:9090/-/reload
```

---

## 3. 安装监控 Exporter（计算节点批量部署）

### 3.1 Node Exporter

```bash
# 分发二进制文件
ansible gpu -m copy -a "src=/usr/local/bin/node_exporter dest=/usr/local/bin/ mode=0755"
ansible gpu -m copy -a "src=/etc/systemd/system/node-exporter.service dest=/etc/systemd/system/"
ansible gpu -m systemd -a "name=node-exporter state=started enabled=yes daemon_reload=yes"
```

**node-exporter.service：**

```ini
[Unit]
Description=Node Exporter
After=network.target

[Service]
User=nobody
ExecStart=/usr/local/bin/node_exporter \
  --collector.systemd \
  --collector.processes
Restart=always

[Install]
WantedBy=multi-user.target
```

### 3.2 DCGM Exporter（GPU 指标）

```bash
# 前提：节点已安装 DCGM（nvidia-datacenter-gpu-manager）
ansible gpu -m copy -a "src=/usr/local/bin/dcgm-exporter dest=/usr/local/bin/ mode=0755"
ansible gpu -m systemd -a "name=dcgm-exporter state=started enabled=yes"

# 验证关键指标
curl -s gpu001:9400/metrics | grep -E "DCGM_FI_DEV_(GPU_UTIL|GPU_TEMP|ECC)" | head -6
```

### 3.3 IB Exporter（InfiniBand 指标）

```bash
ansible gpu -m copy -a "src=/usr/local/bin/ib-exporter dest=/usr/local/bin/ mode=0755"
ansible gpu -m systemd -a "name=ib-exporter state=started enabled=yes"
```

### 3.4 验证

```bash
# 验证所有节点的 exporter 均在线
ansible gpu -m shell -a "ss -tlnp | grep -E '9100|9400|9779'"

# 在 Prometheus 端确认 target 状态
curl -s http://localhost:9090/api/v1/targets | \
  python3 -c "import json,sys; t=json.load(sys.stdin)['data']['activeTargets']; \
  [print(x['labels']['instance'], x['health']) for x in t]"

# 快速抽查单节点
curl -s gpu001:9100/metrics | grep node_cpu | head -3
curl -s gpu001:9400/metrics | grep DCGM_FI_DEV_GPU_UTIL | head -3
```

---

## 4. 安装 Alertmanager

### 4.1 安装

```bash
AM_VER=0.26.0
wget https://github.com/prometheus/alertmanager/releases/download/v${AM_VER}/alertmanager-${AM_VER}.linux-amd64.tar.gz
tar xzf alertmanager-*.tar.gz -C /opt/
ln -s /opt/alertmanager-${AM_VER}.linux-amd64 /opt/alertmanager
cp /opt/alertmanager/{alertmanager,amtool} /usr/local/bin/

mkdir -p /var/lib/alertmanager
```

### 4.2 告警路由配置

```yaml
# /etc/alertmanager/alertmanager.yml
global:
  resolve_timeout: 5m

route:
  group_by: ['alertname', 'instance']
  group_wait: 30s        # 等待同组其他告警，合并发送
  group_interval: 5m     # 同组告警再次发送间隔
  repeat_interval: 4h    # 未解决告警重复发送间隔
  receiver: 'dingtalk'

  routes:
    # critical 告警单独路由，缩短重复间隔
    - match:
        severity: critical
      receiver: 'dingtalk-critical'
      repeat_interval: 30m

receivers:
  - name: 'dingtalk'
    webhook_configs:
      - url: 'http://localhost:8060/dingtalk/gpu-ops/send'

  - name: 'dingtalk-critical'
    webhook_configs:
      - url: 'http://localhost:8060/dingtalk/gpu-ops-oncall/send'

inhibit_rules:
  # critical 触发时，抑制同实例的 warning，避免告警轰炸
  - source_match:
      severity: 'critical'
    target_match:
      severity: 'warning'
    equal: ['instance']
```

```bash
cat > /etc/systemd/system/alertmanager.service << 'EOF'
[Unit]
Description=Alertmanager
After=network.target

[Service]
User=prometheus
ExecStart=/usr/local/bin/alertmanager \
  --config.file=/etc/alertmanager/alertmanager.yml \
  --storage.path=/var/lib/alertmanager
Restart=always

[Install]
WantedBy=multi-user.target
EOF

systemctl enable --now alertmanager
```

---

## 5. 告警规则

```yaml
# /etc/prometheus/rules/gpu-cluster.yml
groups:
  - name: gpu
    rules:
      # A800 约 82°C 开始降频，80°C 提前告警
      - alert: GPUTempHigh
        expr: DCGM_FI_DEV_GPU_TEMP > 80
        for: 5m
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.instance }} GPU {{ $labels.gpu }} 温度 {{ $value }}°C"

      - alert: GPUTempCritical
        expr: DCGM_FI_DEV_GPU_TEMP > 87
        for: 2m
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.instance }} GPU 高温危急 {{ $value }}°C，请立即处理"

      # ECC 双位错误 = 硬件故障，立即处理
      - alert: GPUECCDoubleBitError
        expr: increase(DCGM_FI_DEV_ECC_DBE_VOL_TOTAL[1h]) > 0
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.instance }} GPU ECC 双位错误，可能需要更换"

      # ECC 单位错误趋势上升 = 早期预警
      - alert: GPUECCSingleBitTrend
        expr: increase(DCGM_FI_DEV_ECC_SBE_VOL_TOTAL[24h]) > 100
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.instance }} ECC 单位错误增加，关注硬件状态"

      # XID 错误（驱动级错误，需结合 dmesg 排查）
      - alert: GPUXIDError
        expr: DCGM_FI_DEV_XID_ERRORS > 0
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.instance }} GPU XID={{ $value }} 错误，检查 dmesg"

      # 已分配节点 GPU 利用率长期为 0（疑似僵死作业）
      - alert: GPUIdleUnderJob
        expr: (DCGM_FI_DEV_GPU_UTIL == 0) and on(instance) (slurm_node_state{state="allocated"} == 1)
        for: 30m
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.instance }} 节点已分配但 GPU 利用率为 0 超过 30 分钟"

  - name: node
    rules:
      - alert: NodeDown
        expr: up{job="node"} == 0
        for: 2m
        labels: { severity: critical }
        annotations:
          summary: "节点 {{ $labels.instance }} 不可达"

      - alert: DiskSpaceLow
        expr: |
          node_filesystem_avail_bytes{mountpoint=~"/data|/home"} /
          node_filesystem_size_bytes{mountpoint=~"/data|/home"} < 0.10
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.instance }}:{{ $labels.mountpoint }} 剩余不足 10%"

      - alert: DiskSpaceCritical
        expr: |
          node_filesystem_avail_bytes{mountpoint=~"/data|/home"} /
          node_filesystem_size_bytes{mountpoint=~"/data|/home"} < 0.03
        for: 5m
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.instance }}:{{ $labels.mountpoint }} 存储空间危急"

      - alert: MemoryHigh
        expr: |
          (node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes) /
          node_memory_MemTotal_bytes > 0.90
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "{{ $labels.instance }} 内存使用率超过 90%"

      - alert: IBLinkDown
        expr: infiniband_port_state != 4    # 4 = Active
        for: 2m
        labels: { severity: critical }
        annotations:
          summary: "{{ $labels.instance }} IB 端口 {{ $labels.port }} 链路异常"

  - name: slurm
    rules:
      - alert: SlurmctldDown
        expr: up{job="slurm"} == 0
        for: 1m
        labels: { severity: critical }
        annotations:
          summary: "slurmctld 不可达！集群调度停止"

      - alert: SlurmNodesDrained
        expr: count(slurm_node_state{state="drain"}) > 10
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "超过 10 个节点处于 drain 状态（当前 {{ $value }} 个）"

      - alert: SlurmPendingJobsHigh
        expr: slurm_queue_size{state="pending"} > 500
        for: 30m
        labels: { severity: warning }
        annotations:
          summary: "排队作业数超过 500（当前 {{ $value }}），调度可能存在瓶颈"
```

```bash
# 检查规则语法
promtool check rules /etc/prometheus/rules/gpu-cluster.yml

# 重载 Prometheus 使规则生效
curl -X POST http://localhost:9090/-/reload

# 查看当前触发的告警
curl -s http://localhost:9090/api/v1/alerts | python3 -m json.tool
```

---

## 6. NHC 节点健康检查

NHC（Node Health Check）由 Slurm Prolog/Epilog 触发，在作业启动前自动检测节点健康状态，异常节点自动 drain，避免作业调度到故障硬件。

### 6.1 安装

```bash
# OHPC 源安装
yum install -y nhc-ohpc    # RHEL/CentOS
# 或从源码编译
# https://github.com/mej/nhc
```

### 6.2 配置文件

```bash
# /etc/nhc/nhc.conf

# ── CPU ──
* || check_hw_cpuinfo 2 104 104        # 2 socket × 52 core × 2 thread

# ── GPU（8 块 A800，不允许 ECC 双位错误）──
* || check_nvidia_count 8
* || check_nvidia_error_counts ECC DBE 0

# ── 文件系统挂载 ──
* || check_fs_mount /home  nfs
* || check_fs_mount /data  nfs

# ── 关键进程 ──
* || check_ps_service slurmd
* || check_ps_service munge

# ── InfiniBand 400Gb ──
* || check_hw_ib 400
```

### 6.3 与 Slurm 集成

```bash
# /etc/slurm/slurm.conf 中配置
# Prolog：作业开始前检测，不健康则 drain 节点
# Epilog：作业结束后清理

HealthCheckProgram=/usr/sbin/nhc
HealthCheckInterval=300        # 每 5 分钟定期检测
```

```bash
# 手动触发检测（排查节点问题时）
nhc -v

# 模拟运行（只打印，不实际 drain）
nhc -t
```

### 6.4 常见健康检查项参考

| 检查项 | 配置示例 | 说明 |
|--------|---------|------|
| CPU 核数 | `check_hw_cpuinfo 2 104 104` | socket/core/thread |
| GPU 数量 | `check_nvidia_count 8` | 必须有 8 块 GPU |
| GPU ECC | `check_nvidia_error_counts ECC DBE 0` | 双位错误必须为 0 |
| 文件系统 | `check_fs_mount /data nfs` | NFS 必须挂载 |
| 进程 | `check_ps_service slurmd` | 关键进程必须存在 |
| IB 带宽 | `check_hw_ib 400` | IB 链路速率 400Gb |
| 磁盘空间 | `check_fs_free /tmp 10%` | /tmp 剩余不低于 10% |

---

## 7. 动态维护监控目标

新增或下线节点时，更新 `nodes.json` 即可，Prometheus 每 60 秒自动刷新，无需重启。

### 新增节点

```python
#!/usr/bin/env python3
import json

path = "/etc/prometheus/targets/nodes.json"
with open(path) as f:
    targets = json.load(f)

targets[0]["targets"].append("gpu126:9100")

with open(path, "w") as f:
    json.dump(targets, f, indent=2)

print("Done:", targets[0]["targets"][-3:])
```

### 下线节点

```python
#!/usr/bin/env python3
import json

path = "/etc/prometheus/targets/nodes.json"
with open(path) as f:
    targets = json.load(f)

targets[0]["targets"] = [t for t in targets[0]["targets"] if "gpu126" not in t]

with open(path, "w") as f:
    json.dump(targets, f, indent=2)

print("Remaining:", len(targets[0]["targets"]))
```

```bash
# 确认 Prometheus 已刷新目标
curl -s http://localhost:9090/api/v1/targets | python3 -m json.tool | grep gpu126
```
