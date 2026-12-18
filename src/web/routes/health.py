import asyncio

from quart import Blueprint, jsonify
from redis.asyncio import Redis

from src.config import get_settings
from src.container import current_app
from src.infrastructure.tasks import run_with_task_deadline

health_bp = Blueprint("health", __name__)
HEALTH_CHECK_TIMEOUT = 2.0


async def check_dependency(operation, name: str) -> bool:
    try:
        return bool(
            await run_with_task_deadline(
                operation,
                asyncio.get_running_loop().time() + HEALTH_CHECK_TIMEOUT,
                name=name,
            )
        )
    except Exception:
        return False


@health_bp.get("/api/live")
async def liveness():
    return jsonify(status="ok")


@health_bp.get("/api/health")
async def health():
    async def check_saved_accounts():
        saved = await current_app.user_repo.list_accounts()
        return {
            account_id for account_id, _ in saved
        } == current_app.saved_account_labels.keys()

    async def ping_valkey():
        async with Redis.from_url(get_settings().VALKEY_URL) as redis:
            return await redis.ping()

    db_ok, valkey_ok = await asyncio.gather(
        check_dependency(check_saved_accounts, "health_sqlite"),
        check_dependency(ping_valkey, "health_valkey"),
    )
    accounts = []
    for account_id in current_app.saved_account_labels:
        account = current_app.accounts[account_id]
        adapter = account.tg_adapter
        connected = adapter.is_connected()
        accounts.append(
            {
                "id": account_id,
                "connected": connected,
                "write_queue_depth": adapter._write_queue.queue_size(),
                "write_queue_running": adapter._write_queue.is_running(),
                "reconnect_count": adapter.client.reconnect_count,
                "sse_clients": account.events.client_count,
            }
        )
    ready = db_ok and valkey_ok and any(account["connected"] for account in accounts)
    if not ready:
        status = "unhealthy"
    elif all(account["connected"] for account in accounts):
        status = "ok"
    else:
        status = "degraded"
    return jsonify(status=status, db=db_ok, cache=valkey_ok, accounts=accounts), (
        200 if ready else 503
    )
