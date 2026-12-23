import asyncio
from typing import Callable, Awaitable


async def _run_one(sem: asyncio.Semaphore, task: Callable[[], Awaitable[None]]) -> None:
    async with sem:
        await task()


async def run_tasks(
    tasks: list[Callable[[], Awaitable[None]]],
    max_concurrent: int,
) -> None:
    sem = asyncio.Semaphore(max_concurrent)
    async with asyncio.TaskGroup() as tg:
        for t in tasks:
            tg.create_task(_run_one(sem, t))
