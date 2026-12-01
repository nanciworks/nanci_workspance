"""任务队列门面：按 WALMART_QUEUE_BACKEND 选择存储后端。

- sqlite（默认）：单机，data/collect_tasks.db（跨进程原子认领）
- redis        ：多机共享队列，需 WALMART_REDIS_URL

对上层（server.py / worker.py / main.py）暴露统一函数集合。
"""
from __future__ import annotations

from config.settings import settings

VALID_STATUSES = ("pending", "running", "success", "failed", "cancelled", "dead")

BACKEND = settings.queue_backend

if BACKEND == "redis":
    from redis_task_db import (  # noqa: F401
        alive_workers,
        attach_batch_item,
        batch_rejections,
        batch_summary,
        claim_batch_completion,
        claim_due_callbacks,
        claim_next_pending,
        complete_callback,
        complete_cancelled,
        count_by_status,
        count_tasks,
        create_batch,
        create_task,
        defer_callback,
        delete_tasks,
        enqueue_callback,
        find_active_task,
        find_batches_for_task,
        find_recent_success,
        get_batch,
        get_task,
        heartbeat,
        init_table,
        is_cancel_requested,
        list_batch_tasks,
        list_tasks,
        mark_cancelled,
        mark_failed,
        mark_success,
        outbox_counts,
        pending_finished_batches,
        ping,
        prune_worker_heartbeats,
        record_batch_rejection,
        replay_task,
        requeue_task,
        reset_expired_leases,
        reset_stale_running,
        retry_callback,
        set_client,
        touch_worker,
        update_callback_status,
    )
else:
    from task_db_sqlite import (  # noqa: F401
        alive_workers,
        attach_batch_item,
        batch_rejections,
        batch_summary,
        claim_batch_completion,
        claim_due_callbacks,
        claim_next_pending,
        complete_callback,
        complete_cancelled,
        count_by_status,
        count_tasks,
        create_batch,
        create_task,
        defer_callback,
        delete_tasks,
        enqueue_callback,
        find_active_task,
        find_batches_for_task,
        find_recent_success,
        get_batch,
        get_task,
        heartbeat,
        init_table,
        is_cancel_requested,
        list_batch_tasks,
        list_tasks,
        mark_cancelled,
        mark_failed,
        mark_success,
        outbox_counts,
        pending_finished_batches,
        ping,
        prune_worker_heartbeats,
        record_batch_rejection,
        replay_task,
        requeue_task,
        reset_expired_leases,
        reset_stale_running,
        retry_callback,
        touch_worker,
        update_callback_status,
    )


def backend_name() -> str:
    return BACKEND
