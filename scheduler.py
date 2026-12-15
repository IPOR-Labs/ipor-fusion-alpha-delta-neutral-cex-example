import time
from typing import Protocol

import schedule

from logging_config import get_logger


class ScheduledJob(Protocol):
    """What the scheduler drives: one pass, every `interval` seconds."""

    def run_tick(self) -> None: ...


class Scheduler:
    def __init__(self, job: ScheduledJob, interval: int):
        self.job = job
        self.interval = interval
        self.logger = get_logger("Scheduler")

    def schedule(self):
        self.logger.info("scheduler started", interval_s=self.interval)

        schedule.every(self.interval).seconds.do(self.job.run_tick)

        # The first pass now, not one interval from now.
        self.job.run_tick()

        while True:
            schedule.run_pending()
            time.sleep(1)
