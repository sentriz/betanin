# standard library
import codecs
import os
import os.path
import shutil

# 3rd party
import gevent
import gevent.lock
import gevent.monkey
from gevent.queue import Queue
from loguru import logger
from ptyprocess import PtyProcessUnicode

# gevent's monkey-patched os.close causes PtyProcessUnicode.spawn() to hang.
# we temporarily restore the real os.close during spawn, protected by a lock
# for concurrent imports. see pexpect/ptyprocess#48
_real_close = gevent.monkey.get_original("os", "close")
_spawn_lock = gevent.lock.BoundedSemaphore()

# betanin
from betanin import events
from betanin import notifications
from betanin.extensions import DB
from betanin.models import Line
from betanin.models import Torrent
from betanin.status import Status


BEET_NAME = "beet"

PROCESSES = {}
QUEUE = Queue()
NEEDS_INPUT_SNIPPETS = (
    "[A]pply",
    "kip new",
    "ter search",
    "it, edit ",
    "# selection (default",
    "ore candidates",
    "nter search, enter",
    "This album is already in the library!",
)


def _add_line(torrent, data):
    line = Line(data=data)
    torrent.add_line(line)
    DB.session.commit()
    events.send_line(line)


def _calculate_import_path(torrent):
    return os.path.join(torrent.path, torrent.name)


def _read_and_send_pty_out(proc, torrent):
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while True:
        try:
            data = gevent.os.tp_read(proc.fd, 65536)
        except OSError:
            break
        text = decoder.decode(data)
        if not text or text.isspace():
            continue
        _add_line(torrent, text)
        if any(match in text for match in NEEDS_INPUT_SNIPPETS):
            torrent.status = Status.NEEDS_INPUT
            DB.session.commit()
            events.send_torrent(torrent)
            notifications.send_async(torrent)


def _import_torrent(torrent):
    if not shutil.which(BEET_NAME):
        _add_line(torrent, f"program {BEET_NAME} is not in $PATH")
        return

    with _spawn_lock:
        patched_close = os.close
        os.close = _real_close
        try:
            proc = PtyProcessUnicode.spawn(
                [
                    BEET_NAME,
                    "import",
                    "--noresume",
                    _calculate_import_path(torrent),
                ]
            )
        finally:
            os.close = patched_close
    PROCESSES[torrent.id] = proc
    _read_and_send_pty_out(proc, torrent)
    exit_status = _right_exit_status(proc.exitstatus)
    return exit_status


def _right_exit_status(exit_status):
    if exit_status is None:
        return 0
    return exit_status


def send_input(torrent_id, text):
    PROCESSES[torrent_id].write(f"{text}\n")


def add(**kwargs):
    torrent = Torrent(**kwargs)
    torrent.status = Status.ENQUEUED
    DB.session.add(torrent)
    DB.session.commit()
    QUEUE.put_nowait(torrent.id)
    events.send_torrent(torrent)


def retry(torrent_id):
    query = Torrent.query.filter_by(id=torrent_id)
    torrent = query.first_or_404()
    torrent.status = Status.ENQUEUED
    DB.session.commit()
    _add_line(
        torrent,
        f"[betanin] retrying... (there are {len(QUEUE)} items in the queue)",
    )
    events.send_torrent(torrent)
    QUEUE.put_nowait(torrent.id)


def _start():
    while True:
        torrent_id = QUEUE.get()
        logger.info(f"got new torrent with id {torrent_id}")
        torrent = Torrent.query.get(torrent_id)
        torrent.status = Status.PROCESSING
        DB.session.commit()
        _add_line(torrent, "[betanin] starting cli program")
        events.send_torrent(torrent)
        return_code = _import_torrent(torrent)
        _add_line(
            torrent,
            f"[betanin] program finished with exit status `{return_code}`",
        )
        torrent.status = Status.FAILED
        if return_code == 0:
            torrent.status = Status.COMPLETED
        logger.info(f"torrent finished with return code {return_code}")
        DB.session.commit()
        events.send_torrent(torrent)
        notifications.send_async(torrent)


def start(flask_app):
    def with_context():
        with flask_app.app_context():
            _start()

    return gevent.spawn(with_context)
