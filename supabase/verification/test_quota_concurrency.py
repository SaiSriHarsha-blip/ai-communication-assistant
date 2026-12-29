"""Real PostgreSQL concurrency checks; run ONLY against the disposable CI container."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
from uuid import uuid4


def sql(statement: str) -> str:
    container = os.environ["POSTGRES_CONTAINER"]
    return subprocess.check_output(
        ["docker", "exec", "-i", container, "psql", "-X", "-qAt",
         "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres",
         "-c", "SET ROLE service_role; " + statement],
        text=True,
        timeout=30,
    ).strip()


def main() -> None:
    ip = uuid4().hex
    reservations = [(str(uuid4()), uuid4().hex) for _ in range(12)]

    def reserve(pair: tuple[str, str]) -> bool:
        rid, guest = pair
        return json.loads(sql(
            f"SELECT public.reserve_message_quota('{rid}', 'guest', '{guest}', '{ip}', 50, 5, 3);"
        ))["allowed"]

    with ThreadPoolExecutor(max_workers=12) as pool:
        allowed = list(pool.map(reserve, reservations))
    assert sum(allowed) == 3, allowed
    winners = [pair for pair, accepted in zip(reservations, allowed) if accepted]
    refunded, keep_a, keep_b = winners

    def refund(_: int) -> str:
        return json.loads(sql(
            f"SELECT public.finish_message_quota('{refunded[0]}', TRUE);"
        ))["state"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        states = list(pool.map(refund, range(12)))
    assert states == ["refunded"] * 12, states
    for rid, guest in (keep_a, keep_b):
        assert json.loads(sql(f"SELECT public.finish_message_quota('{rid}', FALSE);"))["state"] == "completed"
        assert sql(f"SELECT used FROM public.get_quota_status('guest','{guest}','{ip}',50,5,3);") == "1"

    # One slot can be reused, but the second new request must be blocked.
    assert reserve((str(uuid4()), uuid4().hex))
    assert not reserve((str(uuid4()), uuid4().hex))
    print("PASS: concurrent IP limit, duplicate refunds, charge isolation, and slot reuse")


if __name__ == "__main__":
    main()
