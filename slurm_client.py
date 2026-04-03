"""
Slurm REST API 客户端

基于 slurmrestd HTTP 接口，支持同步与异步两种调用方式。

依赖：
    pip install httpx

slurmrestd 快速启动（测试用）：
    slurmrestd -s slurm,slurmdb -a rest_auth/jwt &

认证方式（二选一）：
    1. JWT Token（推荐生产环境）
       token = $(scontrol token username=slurm lifespan=3600)
       client = AsyncSlurmClient("http://mgmt01:6820", token=token)

    2. Unix Socket（本机直连）
       client = AsyncSlurmClient("http+unix://%2Fvar%2Frun%2Fslurmrestd%2Fslurmrestd.socket")
"""

from __future__ import annotations

import httpx
from typing import Any, Optional

__all__ = ["AsyncSlurmClient", "SlurmAPIError"]


# ──────────────────────────────────────────────────────────────
# 异常
# ──────────────────────────────────────────────────────────────

class SlurmAPIError(Exception):
    """REST API 返回非 2xx 或业务错误时抛出。"""

    def __init__(self, status_code: int, errors: list[dict]) -> None:
        self.status_code = status_code
        self.errors = errors
        messages = "; ".join(e.get("description", str(e)) for e in errors)
        super().__init__(f"HTTP {status_code}: {messages}")


# ──────────────────────────────────────────────────────────────
# 基类（封装 HTTP 层）
# ──────────────────────────────────────────────────────────────

class _BaseClient:
    """公共初始化与响应处理逻辑。"""

    # slurmrestd 在响应体中用 errors 字段传递业务错误
    _SLURM_VERSIONS = ("v0.0.41", "v0.0.40", "v0.0.39", "v0.0.38")

    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        username: Optional[str] = None,
        api_version: str = "v0.0.41",
        timeout: float = 30.0,
    ) -> None:
        """
        Args:
            base_url:    slurmrestd 地址，如 "http://mgmt01:6820"
                         Unix Socket: "http+unix://%2Fvar%2Frun%2Fslurmrestd.socket"
            token:       JWT Token（由 `scontrol token` 生成）
            username:    搭配 token 使用的用户名（slurmrestd 需要 X-SLURM-USER-NAME）
            api_version: API 版本，默认 v0.0.41（Slurm 24.11）
            timeout:     请求超时秒数
        """
        self._slurm_base = f"{base_url.rstrip('/')}/slurm/{api_version}"
        self._db_base = f"{base_url.rstrip('/')}/slurmdb/{api_version}"
        self._timeout = timeout

        self._headers: dict[str, str] = {"Content-Type": "application/json"}
        if token:
            self._headers["X-SLURM-USER-TOKEN"] = token
        if username:
            self._headers["X-SLURM-USER-NAME"] = username

    @staticmethod
    def _parse_gres(gres_str: str) -> tuple[str, int]:
        """从 gres 字符串解析 GPU 型号和数量。

        支持格式::

            "gpu:a800:8"            → ("a800", 8)
            "gpu:8"                 → ("",     8)
            "gpu:a800:4(IDX:0-3)"   → ("a800", 4)
            "gpu:0(IDX:N/A)"        → ("",     0)

        Returns:
            (gpu_type, count)，不含 GPU 时返回 ("", 0)。
        """
        for part in gres_str.split(","):
            part = part.strip()
            if not part.startswith("gpu:"):
                continue
            segments = part[4:].split(":")          # 去掉 "gpu:" 前缀
            count_str = segments[-1].split("(")[0]  # 去掉 "(IDX:...)" 后缀
            try:
                count = int(count_str)
            except ValueError:
                count = 0
            gpu_type = segments[0] if len(segments) > 1 else ""
            return gpu_type, count
        return "", 0

    @staticmethod
    def _parse_time(time_str: str) -> int:
        """将 "HH:MM:SS" 或 "D-HH:MM:SS" 转换为分钟数。"""
        if "-" in time_str:
            days, hms = time_str.split("-", 1)
        else:
            days, hms = "0", time_str
        h, m, s = (int(x) for x in hms.split(":"))
        return int(days) * 1440 + h * 60 + m

    @staticmethod
    def _check(response: httpx.Response) -> dict:
        """统一响应检查：抛出 HTTP 错误或业务错误。"""
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            try:
                body = response.json()
            except Exception:
                body = {}
            raise SlurmAPIError(response.status_code, body.get("errors", [{"description": response.text}]))

        # 2xx 但 body 中包含 errors（slurmrestd 的惯用做法）
        try:
            body = response.json()
        except Exception:
            return {}
        if body.get("errors"):
            raise SlurmAPIError(response.status_code, body["errors"])
        return body


# ──────────────────────────────────────────────────────────────
# 异步客户端（接口与同步版完全一致）
# ──────────────────────────────────────────────────────────────

class AsyncSlurmClient(_BaseClient):
    """
    Slurm REST API 异步客户端（基于 httpx.AsyncClient）。

    Usage::

        async with AsyncSlurmClient("http://mgmt01:6820", token="xxx", username="slurm") as client:
            nodes = await client.get_nodes()
            jobs  = await client.get_jobs(state_desc="RUNNING")
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._http = httpx.AsyncClient(headers=self._headers, timeout=self._timeout)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncSlurmClient":
        return self

    async def __aexit__(self, *_) -> None:
        await self.aclose()

    # ── 内部请求 ──

    async def _get(self, url: str, params: dict = None) -> dict:
        return self._check(await self._http.get(url, params=params))

    async def _post(self, url: str, body: dict = None) -> dict:
        return self._check(await self._http.post(url, json=body or {}))

    async def _delete(self, url: str, params: dict = None) -> dict:
        return self._check(await self._http.delete(url, params=params))

    # ── 接口（与同步版一一对应）──

    async def ping(self) -> dict:
        return await self._get(f"{self._slurm_base}/diag")

    async def get_nodes(self) -> list[dict]:
        return (await self._get(f"{self._slurm_base}/nodes")).get("nodes", [])

    async def get_node(self, node_name: str) -> dict:
        nodes = (await self._get(f"{self._slurm_base}/node/{node_name}")).get("nodes", [])
        if not nodes:
            raise SlurmAPIError(404, [{"description": f"Node {node_name!r} not found"}])
        return nodes[0]

    async def update_node(self, node_name: str, **kwargs) -> dict:
        return await self._post(
            f"{self._slurm_base}/node/{node_name}",
            {"nodes": [{"name": node_name, **kwargs}]},
        )

    async def drain_node(self, node_name: str, reason: str) -> dict:
        return await self.update_node(node_name, state="drain", reason=reason)

    async def undrain_node(self, node_name: str) -> dict:
        return await self.update_node(node_name, state="undrain")

    async def resume_node(self, node_name: str) -> dict:
        return await self.update_node(node_name, state="resume")

    async def get_partitions(self) -> list[dict]:
        return (await self._get(f"{self._slurm_base}/partitions")).get("partitions", [])

    async def get_jobs(self, update_time: int = 0, state_desc: Optional[str] = None) -> list[dict]:
        params: dict[str, Any] = {}
        if update_time:
            params["update_time"] = update_time
        jobs = (await self._get(f"{self._slurm_base}/jobs", params=params)).get("jobs", [])
        if state_desc:
            jobs = [j for j in jobs if state_desc in (j.get("job_state") or [])]
        return jobs

    async def get_job(self, job_id: int) -> dict:
        jobs = (await self._get(f"{self._slurm_base}/job/{job_id}")).get("jobs", [])
        if not jobs:
            raise SlurmAPIError(404, [{"description": f"Job {job_id} not found"}])
        return jobs[0]

    async def submit_job(
        self,
        script: str,
        partition: Optional[str] = None,
        nodes: Optional[int] = None,
        gres: Optional[str] = None,
        time_limit: Optional[str] = None,
        qos: Optional[str] = None,
        account: Optional[str] = None,
        environment: Optional[dict[str, str]] = None,
        **extra,
    ) -> int:
        job: dict[str, Any] = {"script": script}
        properties: dict[str, Any] = {}

        if partition:
            properties["partition"] = partition
        if nodes is not None:
            properties["node_count"] = nodes
        if gres:
            properties["tres_per_node"] = f"gres/{gres}"
        if time_limit:
            properties["time_limit"] = {"number": self._parse_time(time_limit)}
        if qos:
            properties["qos"] = qos
        if account:
            properties["account"] = account
        if environment:
            properties["environment"] = environment
        properties.update(extra)

        if properties:
            job["job"] = properties

        result = await self._post(f"{self._slurm_base}/job/submit", job)
        return result["job_id"]

    async def cancel_job(self, job_id: int, signal: str = "SIGKILL") -> dict:
        return await self._delete(f"{self._slurm_base}/job/{job_id}", params={"signal": signal})

    async def update_job(self, job_id: int, **kwargs) -> dict:
        return await self._post(
            f"{self._slurm_base}/job/{job_id}",
            {"job": {"job_id": job_id, **kwargs}},
        )

    async def get_reservations(self) -> list[dict]:
        return (await self._get(f"{self._slurm_base}/reservations")).get("reservations", [])

    async def delete_reservation(self, name: str) -> dict:
        return await self._delete(f"{self._slurm_base}/reservation/{name}")

    async def get_accounts(self) -> list[dict]:
        return (await self._get(f"{self._db_base}/accounts")).get("accounts", [])

    async def add_account(self, name: str, description: str = "", organization: str = "",
                          fairshare: int = 100, grp_tres: Optional[str] = None) -> dict:
        assoc: dict[str, Any] = {"fairshare": fairshare}
        if grp_tres:
            assoc["grp_tres"] = grp_tres
        return await self._post(f"{self._db_base}/accounts", {
            "accounts": [{"name": name, "description": description,
                          "organization": organization, "associations": [assoc]}]
        })

    async def delete_account(self, name: str) -> dict:
        return await self._delete(f"{self._db_base}/account/{name}")

    async def get_users(self) -> list[dict]:
        return (await self._get(f"{self._db_base}/users")).get("users", [])

    async def get_user(self, username: str) -> dict:
        users = (await self._get(f"{self._db_base}/user/{username}")).get("users", [])
        if not users:
            raise SlurmAPIError(404, [{"description": f"User {username!r} not found"}])
        return users[0]

    async def delete_user(self, username: str) -> dict:
        return await self._delete(f"{self._db_base}/user/{username}")

    async def get_qos(self) -> list[dict]:
        return (await self._get(f"{self._db_base}/qos")).get("qos", [])

    async def delete_qos(self, name: str) -> dict:
        return await self._delete(f"{self._db_base}/qos/{name}")

    async def get_job_history(
        self,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        user: Optional[str] = None,
        account: Optional[str] = None,
        job_id: Optional[int] = None,
    ) -> list[dict]:
        params: dict[str, Any] = {}
        if start_time:
            params["start_time"] = start_time
        if end_time:
            params["end_time"] = end_time
        if user:
            params["user"] = user
        if account:
            params["association.account"] = account
        if job_id:
            params["job"] = job_id
        return (await self._get(f"{self._db_base}/jobs", params=params)).get("jobs", [])

    # ──────────────────────────────────────────────
    # GPU 用量统计
    # ──────────────────────────────────────────────

    async def get_gpu_usage(self, partition: Optional[str] = None) -> dict:
        """
        汇总集群（或指定分区）GPU 用量，附逐节点明细。

        Args:
            partition: 分区名，不传则统计所有节点。

        Returns::

            {
              "total": 1024,
              "used": 512,
              "free": 512,
              "utilization": 0.5,
              "nodes": [
                {
                  "name": "gpu001",
                  "state": ["idle"],
                  "gpu_type": "a800",
                  "total": 8,
                  "used": 4,
                  "free": 4,
                },
                ...
              ]
            }
        """
        nodes = await self.get_nodes()
        if partition:
            nodes = [n for n in nodes if partition in (n.get("partitions") or [])]

        result_nodes = []
        total = used = 0
        for node in nodes:
            gpu_type, node_total = self._parse_gres(node.get("gres") or "")
            _, node_used = self._parse_gres(node.get("gres_used") or "")
            if node_total == 0:
                continue
            total += node_total
            used += node_used
            result_nodes.append({
                "name": node["name"],
                "state": node.get("state", []),
                "gpu_type": gpu_type,
                "total": node_total,
                "used": node_used,
                "free": node_total - node_used,
            })

        return {
            "total": total,
            "used": used,
            "free": total - used,
            "utilization": round(used / total, 4) if total else 0.0,
            "nodes": result_nodes,
        }

    async def get_node_gpu_usage(self, node_name: str) -> dict:
        """
        获取单个节点的 GPU 用量。

        Returns::

            {
              "name": "gpu001",
              "state": ["idle"],
              "gpu_type": "a800",
              "total": 8,
              "used": 4,
              "free": 4,
              "allocated_jobs": [12345, 12346],
            }
        """
        node = await self.get_node(node_name)
        gpu_type, total = self._parse_gres(node.get("gres") or "")
        _, used = self._parse_gres(node.get("gres_used") or "")
        return {
            "name": node_name,
            "state": node.get("state", []),
            "gpu_type": gpu_type,
            "total": total,
            "used": used,
            "free": total - used,
            "allocated_jobs": node.get("allocated_cpus", {}).get("jobs", []),
        }

    async def get_account_gpu_usage(self) -> dict:
        """
        统计各账号当前运行作业的 GPU 占用。

        从 ``tres_per_node``（格式如 ``"gres/gpu=8"``）× ``node_count`` 推算每个账号的用量。

        Returns::

            {
              "nlp_group": {"jobs": 3, "gpus": 192},
              "cv_team":   {"jobs": 1, "gpus": 64},
              ...
            }
        """
        jobs = await self.get_jobs(state_desc="RUNNING")
        usage: dict[str, dict] = {}
        for job in jobs:
            account = job.get("account") or "unknown"
            tres = job.get("tres_per_node") or ""
            node_count = (job.get("node_count") or {}).get("number", 1)

            gpus_per_node = 0
            for seg in tres.split(","):
                seg = seg.strip()
                if seg.startswith("gres/gpu="):
                    try:
                        gpus_per_node = int(seg.split("=", 1)[1])
                    except ValueError:
                        pass
                    break

            entry = usage.setdefault(account, {"jobs": 0, "gpus": 0})
            entry["jobs"] += 1
            entry["gpus"] += gpus_per_node * node_count

        return usage
