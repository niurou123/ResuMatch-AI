"""后台任务注册表 —— 让耗时操作（扫描件 OCR）不再阻塞 HTTP 请求

设计取舍
--------
* 纯内存 + 有界字典：本项目是单机个人应用，引入 Redis/Celery 属于过度设计；
  进程重启后任务丢失是可接受的（用户重新上传即可）。
* TTL 清理 + 上限淘汰：避免长期运行时字典无限增长。
* 只暴露 job_id，不暴露文件路径与内部异常栈（对外只给一句可读的错误）。
"""
import asyncio
import time
import uuid
from typing import Any, Callable, Dict, Optional

MAX_JOBS = 64           # 同时保留的任务上限（超出后淘汰最旧的已结束任务）
JOB_TTL_SECONDS = 1800  # 任务结果保留 30 分钟

_JOBS: Dict[str, Dict[str, Any]] = {}


def _prune() -> None:
    """清理过期任务；仍在上限内但已结束的旧任务也一并淘汰"""
    now = time.time()
    for jid in [j for j, v in _JOBS.items()
                if v["status"] in ("done", "failed")
                and now - v["finished_at"] > JOB_TTL_SECONDS]:
        _JOBS.pop(jid, None)

    if len(_JOBS) > MAX_JOBS:
        finished = sorted(
            (j for j, v in _JOBS.items() if v["status"] in ("done", "failed")),
            key=lambda j: _JOBS[j]["finished_at"],
        )
        for jid in finished[: len(_JOBS) - MAX_JOBS]:
            _JOBS.pop(jid, None)


def create_job(kind: str, filename: str = "") -> Dict[str, Any]:
    _prune()
    job_id = uuid.uuid4().hex[:12]
    job = {
        "job_id": job_id,
        "kind": kind,
        "filename": filename,
        "status": "processing",
        "stage": "排队中",
        "progress": 0,
        "created_at": time.time(),
        "finished_at": 0.0,
        "result": None,
        "error": "",
    }
    _JOBS[job_id] = job
    return job


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    return _JOBS.get(job_id)


def update_job(job_id: str, **fields: Any) -> None:
    job = _JOBS.get(job_id)
    if job:
        job.update(fields)


def finish_job(job_id: str, result: Any) -> None:
    job = _JOBS.get(job_id)
    if not job:
        return
    job.update(status="done", stage="完成", progress=100,
               result=result, finished_at=time.time())


def fail_job(job_id: str, message: str) -> None:
    job = _JOBS.get(job_id)
    if not job:
        return
    job.update(status="failed", stage="失败", error=message, finished_at=time.time())


async def run_job(job_id: str, factory: Callable[[], Any]) -> None:
    """在事件循环内执行耗时任务；异常统一转成可读错误，不向客户端抛栈"""
    try:
        result = await factory()
        finish_job(job_id, result)
    except Exception as ex:  # noqa: BLE001 - 任务边界处统一兜底
        fail_job(job_id, f"{type(ex).__name__}: {str(ex)[:200]}")


def stats() -> Dict[str, int]:
    """便于 /system/info 观测任务堆积情况"""
    counts = {"processing": 0, "done": 0, "failed": 0}
    for v in _JOBS.values():
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    return {"total": len(_JOBS), **counts}
