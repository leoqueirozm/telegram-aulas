import asyncio
import time


class Bandwidth:
    def __init__(self, block: int):
        self.block = block
        self.credit = float(block)
        self.updated = time.monotonic()
        self.lock = asyncio.Lock()

    async def acquire(self, amount: int, current_limit) -> None:
        async with self.lock:
            while rate := current_limit():
                now = time.monotonic()
                self.credit = min(2 * self.block, self.credit + (now - self.updated) * rate)
                self.updated = now
                if self.credit >= amount:
                    self.credit -= amount
                    return
                await asyncio.sleep(min(0.25, (amount - self.credit) / rate))
            self.updated = time.monotonic()
            self.credit = float(self.block)


def round_robin(chats, previous):
    ids = [chat['id'] for chat in chats]
    if previous in ids:
        cut = ids.index(previous) + 1
        return ids[cut:] + ids[:cut]
    return ids
