# backend/background.py
"""
The background process (deploy/supervisord.conf): every job worker but the
download ones, and the scheduler, as threads of one process.

They spend nearly all their time waiting on YouTube Music, LRCLIB,
MusicBrainz or the database, so as threads they lose little speed, and one
process instead of six saves the memory each would take for its own copy
of the app. The download workers stay processes of their own, so yt-dlp is
loaded only there and DOWNLOAD_WORKERS sets how many there are.

Each worker keeps its name, and so its log file (logging_config): the job
queue knows a worker by it, to give a restarted worker back the job it
was holding (jobs/jobqueue.py). If one of them stops on an error, the
whole process exits and supervisord starts it again.
"""
from __future__ import annotations
import logging
import queue
import signal
import sys
import threading
from typing import Callable, Dict, Tuple

from .db import wait_for_db
from .jobs.worker import Worker
from .logging_config import configure_logging
from .scheduler import Scheduler

logger = logging.getLogger("background")

# Three metadata workers, each taking any of these job types. The work is
# network-bound (~0.3 s per album import), so they scale almost linearly:
# following a 40-artist chart took ~17 min with one, ~12 with two, ~8 with
# three. Splitting them by job type would be slower -- album imports are
# about two thirds of the work, which one worker would then carry alone --
# and the queue's priorities (jobs/priorities.py) already keep a big chart
# from holding up what a user asked for.
METADATA_JOB_TYPES = ("sync_chart", "sync_playlist", "find_video_songs", "sync_artist", "import_album", "tag_artists")
METADATA_WORKERS = 3

# (name, job types) of each worker. One genre worker on purpose: MusicBrainz
# allows one request per second per IP, and services/genres.py spaces the
# requests of one thread. One lyrics worker, as lyrics/lrclib.py paces LRCLIB.
WORKERS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    *((f"worker-metadata-{n}", METADATA_JOB_TYPES) for n in range(METADATA_WORKERS)),
    ("worker-lyrics", ("download_lyrics",)),
    ("worker-genres", ("fetch_genres",)),
)
SCHEDULER = "scheduler"


def run(workers: Dict[str, Worker], scheduler: Scheduler) -> int:
    """
    Run each worker and the scheduler in a thread named after it, until a
    SIGTERM/SIGINT or one of them ends. Then stop them all, wait for the
    jobs running to finish (as long as supervisord's stop timeout lets
    them), and return the exit code: 0 after a signal, 1 when one ended.
    """
    # Signals and ended threads, one queue: put() is safe in a signal
    # handler, where Event.set() can deadlock (its lock isn't reentrant)
    ended: queue.SimpleQueue[str] = queue.SimpleQueue()

    def on_signal(signum: int, _frame) -> None:
        ended.put(signal.Signals(signum).name)

    def thread(name: str, target: Callable[[], None]) -> threading.Thread:
        def main() -> None:
            try:
                target()
            except BaseException:
                logger.exception("%s stopped on an error", name)
            finally:
                ended.put(f"{name} ended")
        return threading.Thread(target=main, name=name)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    threads = [thread(name, worker.run) for name, worker in workers.items()]
    threads.append(thread(SCHEDULER, scheduler.run))
    for t in threads:
        t.start()

    reason = ended.get()
    logger.info("Stopping the background process: %s", reason)
    for worker in workers.values():
        worker.stop()
    scheduler.stop()
    for t in threads:
        t.join()
    return 0 if reason in (signal.SIGTERM.name, signal.SIGINT.name) else 1


def main() -> None:
    configure_logging(process_name="background", threads=[name for name, _ in WORKERS] + [SCHEDULER])
    wait_for_db()
    workers = {name: Worker(worker_name=name, job_types=types) for name, types in WORKERS}
    sys.exit(run(workers, Scheduler()))


if __name__ == "__main__":
    main()
