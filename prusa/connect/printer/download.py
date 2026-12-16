"""Download functionality for SDK."""
import copy
import os
import threading
import time
from logging import getLogger
from os.path import abspath, basename, dirname, normpath
from random import randint
from typing import Callable, List, Optional

import requests  # type: ignore

from . import const
from .command import CommandRejected
from .const import CONNECTION_TIMEOUT, Event, Source, TransferType
from .fileinfo import is_inside
from .files import Filesystem
from .models import EventCallback

log = getLogger("connect-printer")

# pylint: disable=too-many-instance-attributes
# NOTE: Temporary for pylint with python3.9
# pylint: disable=unsubscriptable-object

DOWNLOAD_TYPES = (TransferType.FROM_WEB, TransferType.FROM_CONNECT,
                  TransferType.FROM_PRINTER)


class TransferRunningError(Exception):
    """Exception thrown when a transfer is already in progress"""


class TransferAbortedError(Exception):
    """Transfer was aborted"""


class TransferStoppedError(Exception):
    """Transfer was stopped"""


class InvalidNameError(CommandRejected):
    """The name of a downloaded file or of its folder can't be saved.

    The command is rejected with the `message` of the subclass.
    """
    message = "Invalid filename or foldername"

    def __init__(self, msg: Optional[str] = None):
        super().__init__(msg or self.message)


class ForbiddenCharactersError(InvalidNameError):
    """Forbidden characters in filename or foldername"""
    message = "Forbidden characters in filename or foldername"


class FilenameTooLongError(InvalidNameError):
    """Filename length is too long"""
    message = "Filename length is too long"


class FoldernameTooLongError(InvalidNameError):
    """Foldername length is too long"""
    message = "Foldername length is too long"


class InvalidDestinationError(CommandRejected, ValueError):
    """The destination of a download is not a file in a storage, which
    can be downloaded to. The command is rejected with the `reason`."""


def forbidden_characters(path):
    """Check if path contains any of the forbidden characters e.g. '\'
    """
    return any(character in path for character in const.FORBIDDEN_CHARACTERS)


def filename_too_long(filename):
    """Check if filename lenght, including .gcode suffix, is > 248 characters
    """
    return len(filename.encode('utf-8')) > const.FILENAME_LENGTH


def foldername_too_long(path):
    """Check if any foldername length in path is > 255 characters"""
    path_ = path.split(os.sep)
    return any(len(folder) > const.MAX_NAME_LENGTH for folder in path_)


def generate_transfer_id():
    """Return transfer ID as 32bit integer"""
    return randint(0, 2**32 - 1)


class Transfer:
    """File transfer representation object"""

    url: Optional[str] = None
    to_print: Optional[bool] = None
    to_select: Optional[bool] = None
    start_cmd_id: Optional[int] = None
    path: Optional[str] = None
    size: Optional[int] = None
    hash: Optional[str] = None
    team_id: Optional[int] = None
    os_path: str

    def __init__(self):
        self.transfer_id = None
        self.type = TransferType.NO_TRANSFER
        self._transferred = 0
        self.lock = threading.Lock()

        self.started_cb = lambda: None
        self.progress_cb = lambda: None
        self.stopped_cb = lambda: None

        # start_ts is the wall-clock time of the start (epoch seconds) for
        # information only, durations are measured from start_time
        self.start_ts = 0
        self.stop_ts = 0

        self.start_time = None

    @property
    def transferred(self):
        """Returns the number of bytes already transferred"""
        return self._transferred

    @transferred.setter
    def transferred(self, transferred):
        """Sets the number of bytes transferred and calls back, so UI can
        update and whatnot"""
        self._transferred = transferred
        self.progress_cb()

    @property
    def in_progress(self):
        """Return True if any transfer is in progress"""
        return self.type != TransferType.NO_TRANSFER

    def start(self,
              type_: TransferType,
              path: str,
              url: Optional[str] = None,
              to_print: Optional[bool] = None,
              to_select: Optional[bool] = None,
              start_cmd_id: Optional[int] = None,
              hash_: Optional[str] = None,
              team_id: Optional[int] = None,
              os_path: Optional[str] = None) -> dict:
        """Set a new transfer type, if no transfer is in progress.
        `os_path` is where a download saves the file. The type is set last,
        so the download loop never sees the data of the previous transfer
        with the type of the new one."""
        # pylint: disable=too-many-arguments
        # pylint: disable=too-many-positional-arguments

        filename = basename(path)

        error: Optional[InvalidNameError] = None
        if forbidden_characters(filename):
            error = ForbiddenCharactersError()
        elif filename_too_long(filename):
            error = FilenameTooLongError()
        elif foldername_too_long(path):
            error = FoldernameTooLongError()
        if error is not None:
            log.warning("Transfer to %r refused: %s", path, error.reason)
            raise error

        with self.lock:
            if self.in_progress:
                raise TransferRunningError
            self.reset()

            if os_path is not None:
                self.os_path = os_path
            self.start_cmd_id = start_cmd_id
            self.transfer_id = generate_transfer_id()
            self.start_time = time.monotonic()
            self.start_ts = time.time()
            self.path = path
            self.url = url
            self.to_print = to_print
            self.to_select = to_select
            self.hash = hash_
            self.team_id = team_id
            self.type = type_  # the download loop starts on this
            self.started_cb()

            retval = self.to_dict()
            retval['event'] = Event.TRANSFER_INFO
            retval['source'] = Source.WUI
            return retval

    def stop(self) -> bool:
        """Stop transfer - set the stop timestamp.

        :return: False and nothing is done, if no transfer is in progress
        """
        if not self.in_progress:
            return False
        self.stop_ts = time.time()
        self.stopped_cb()
        return True

    def reset(self):
        """Reset transfer data"""
        self.size = None
        self.transferred = 0
        self.start_ts = 0
        self.stop_ts = 0

    def get_speed(self):
        """Return current transfer speed"""

    @property
    def progress(self):
        """Calculate current transfer progress"""
        if self.size is not None:
            return self.transferred / self.size * 100
        return 0.0

    def time_transferring(self):
        """Return elapsed transferring time as a difference of the start
        time and current time using monotonic"""
        return int(time.monotonic() - self.start_time)

    def time_remaining(self):
        """Return the estimated time remaining for the transfer in seconds.
        Returns None if not computation is not possible.

        The elapsed time is measured by the monotonic clock from the
        `start_time`, so it is not affected by an adjustment of the system
        clock (NTP, a printer without a battery backed clock setting its time
        after the start). `start_ts` is the wall-clock time of the start
        for information only and is not used here.
        """
        # finished or aborted
        if self.stop_ts > 0:
            return 0

        # no content-length specified
        if self.size is None or self.start_time is None:
            return None

        elapsed = time.monotonic() - self.start_time
        if elapsed <= 0 or self.transferred == 0:
            return None  # stands for Infinity
        return int(self.size / self.transferred * elapsed - elapsed)

    def to_dict(self):
        """Serialize a transfer instance."""
        if self.in_progress:
            time_remaining = self.time_remaining()
            if isinstance(time_remaining, float):
                time_remaining = int(time_remaining)
            return {
                "transfer_id": self.transfer_id,
                "start_cmd_id": self.start_cmd_id,
                "type": self.type.value,
                "path": self.path,
                "url": self.url,
                "size": self.size,
                "progress": float("%.2f" % self.progress),
                "transferred": self.transferred,
                "time_remaining": time_remaining,
                "time_transferring": self.time_transferring(),
                "to_print": self.to_print,
            }
        return {"type": self.type.value}


class DownloadMgr:
    """Download manager."""
    LOOP_INTERVAL = .1
    VALID_MIME_TYPES = ('text/plain', 'text/x.gcode', 'application/binary',
                        'application/octet-stream')
    SMALL_BUFFER = 1024
    BIG_BUFFER = 1024 * 100

    def __init__(self, fs: Filesystem, transfer: Transfer,
                 conn_details_cb: Callable, event_cb: EventCallback,
                 printed_file_cb: Callable, download_finished_cb: Callable):
        # pylint: disable=invalid-name
        # pylint: disable=too-many-arguments
        # pylint: disable=too-many-positional-arguments

        self.buffer_size = self.BIG_BUFFER
        self.throttle = 0
        self.fs = fs
        self.conn_details_cb = conn_details_cb
        self.event_cb = event_cb
        self.printed_file_cb = printed_file_cb
        self._running_loop = False
        self._made_dirs: List[str] = []
        self.headers = None
        self.transfer = transfer
        self.download_finished_cb = download_finished_cb

    def start(self,
              type_: TransferType,
              path: str,
              url: Optional[str] = None,
              to_print: Optional[bool] = None,
              to_select: Optional[bool] = None,
              start_cmd_id: Optional[int] = None,
              hash_: Optional[str] = None,
              team_id: Optional[int] = None) -> dict:
        """Start a download of `url` saving it into the `path`.
        This `path` is the absolute virtual path in `self.fs`
        (:class:prusa.connect.printer.files.Filesystem)
        """
        # pylint: disable=too-many-arguments
        # pylint: disable=too-many-positional-arguments
        busy = {
            "event": Event.REJECTED,
            "source": Source.CONNECT,
            "reason": "Another transfer in progress",
        }
        if self.transfer.in_progress:
            return busy
        # transform destination to OS path and validate it before the
        # transfer starts, so an invalid one doesn't start any
        try:
            os_path = self.to_os_path(path)
        except InvalidDestinationError as err:
            log.warning("Transfer to %r refused: %s", path, err.reason)
            raise
        if self._is_printed(path, os_path):
            log.warning("Transfer to %r refused: the file is printed", path)
            return {
                "event": Event.REJECTED,
                "source": Source.CONNECT,
                "reason": "The file is being printed",
            }
        try:
            retval = self.transfer.start(type_,
                                         path,
                                         url,
                                         to_print,
                                         to_select,
                                         start_cmd_id,
                                         hash_,
                                         team_id,
                                         os_path=os_path)
        except TransferRunningError:
            return busy

        log.info("Starting download: %s", url)
        return retval

    def _is_printed(self, path: str, os_path: str) -> bool:
        """Return True if the file `path` (in `os_path`) is the printed one.

        `printed_file_cb` returns the virtual path of the file in
        the filesystem, the path in the OS is accepted too.
        """
        printed = self.printed_file_cb()
        if not printed:
            return False
        return normpath(printed) in (normpath(path), abspath(os_path))

    def to_os_path(self, path: str) -> str:
        """Translate virtual `destination` of self.fs to real OS path.

        :raises InvalidDestinationError: if the destination is not a file
            in a storage, which can be downloaded to
        """
        if not os.path.isabs(path):
            raise InvalidDestinationError("Destination must be absolute")
        parts = path.split(self.fs.sep, 2)
        if len(parts) < 3:
            raise InvalidDestinationError(
                "Destination must be a file in a storage")
        _, storage_name, rest = parts
        storage = self.fs.storage_dict.get(storage_name)
        if storage is None:
            raise InvalidDestinationError("Storage not found")
        if not storage.path_storage:
            raise InvalidDestinationError(
                "Download to this storage is not supported")
        path_storage = storage.path_storage.rstrip(self.fs.sep)
        os_path_ = normpath(self.fs.sep.join([path_storage, rest]))
        if os_path_ == normpath(path_storage):
            raise InvalidDestinationError(
                "Destination must be a file in a storage")
        # not a folder next to the storage, which has the same beginning,
        # nor outside through a symlink
        if not is_inside(os_path_, path_storage):
            raise InvalidDestinationError(
                "Destination is outside of its storage")
        return os_path_

    def loop(self):
        """Infinite download loop"""
        self._running_loop = True
        while self._running_loop:
            if self.transfer.type in DOWNLOAD_TYPES:
                stored = None
                try:
                    self.download()
                    if self.transfer.stop_ts:
                        raise TransferStoppedError("Transfer was stopped")
                    if self._is_printed(self.transfer.path,
                                        self.transfer.os_path):
                        raise TransferAbortedError(
                            "Gcode being printed would be overwritten by "
                            "downloaded file -> aborting.")
                    os.rename(self.tmp_filename(),
                              abspath(self.transfer.os_path))

                    self.event_cb(Event.TRANSFER_FINISHED,
                                  Source.CONNECT,
                                  start_cmd_id=self.transfer.start_cmd_id,
                                  path=self.transfer.path,
                                  transfer_id=self.transfer.transfer_id)
                    # another transfer can start as soon as this one ends
                    stored = copy.copy(self.transfer)

                except TransferStoppedError:
                    self.remove_tmp_file()
                    self.event_cb(Event.TRANSFER_STOPPED,
                                  Source.CONNECT,
                                  path=self.transfer.path,
                                  transfer_id=self.transfer.transfer_id,
                                  start_cmd_id=self.transfer.start_cmd_id)

                except Exception as err:  # pylint: disable=broad-except
                    log.error(err)
                    self.remove_tmp_file()
                    self.event_cb(Event.TRANSFER_ABORTED,
                                  Source.CONNECT,
                                  reason=str(err),
                                  path=self.transfer.path,
                                  transfer_id=self.transfer.transfer_id,
                                  start_cmd_id=self.transfer.start_cmd_id)
                finally:
                    # End of transfer - reset transfer data
                    self.transfer.type = TransferType.NO_TRANSFER

                if stored is not None:
                    self._download_finished(stored)

            time.sleep(self.LOOP_INTERVAL)

    def _download_finished(self, transfer: Transfer):
        """Tell the printer, that the file is stored and the transfer is
        over. A failure of the callback doesn't change the stored file or
        how the transfer ended, it is only logged."""
        try:
            self.download_finished_cb(transfer)
        except Exception:  # pylint: disable=broad-except
            log.exception("Download finished callback failed for %s",
                          transfer.path)

    def stop_loop(self):
        """Set internal variable to stop the download loop."""
        self._running_loop = False

    def info(self):
        """Returns important info of Download Manager"""
        return self.transfer.to_dict()

    def download(self):
        """Execute the download and store the file in `self.tmp_filename()`"""
        self._made_dirs = []
        server, self.headers = self.conn_details_cb()

        # server is not connect server, set token to None
        if not server or \
                not self.transfer.url.lower().startswith(server.lower()):
            user_agent = self.headers.get("User-Agent")
            self.headers = {"User-Agent": user_agent}

        with requests.get(self.transfer.url,
                          stream=True,
                          headers=self.headers,
                          timeout=CONNECTION_TIMEOUT) as res:
            self._save(res)

    def _save(self, res: requests.Response):
        """Check the response `res` and save its data into
        `self.tmp_filename()`"""
        if res.status_code != 200:
            raise TransferAbortedError("Invalid status code: %s" %
                                       res.status_code)
        mime_type = res.headers.get('Content-Type')

        if mime_type and mime_type.lower() not in self.VALID_MIME_TYPES:
            raise TransferAbortedError("Invalid content type: %s" % mime_type)
        content_length = res.headers.get('Content-Length')
        if content_length is not None:
            self.transfer.size = int(content_length)

        # pylint: disable=invalid-name
        log.debug("Save download to: %s (%s)", self.tmp_filename(),
                  self.transfer.url)
        # make dir (in case filename contains a subdir)
        self._made_dirs = self._missing_dirs(dirname(self.transfer.os_path))
        os.makedirs(dirname(self.transfer.os_path), exist_ok=True)

        with open(self.tmp_filename(), 'wb') as f:
            self.event_cb(Event.TRANSFER_INFO, Source.WUI, **self.info())
            for data in res.iter_content(chunk_size=self.buffer_size):
                if self.transfer.stop_ts > 0:
                    raise TransferStoppedError("Transfer was stopped")
                if not self._running_loop:
                    raise TransferAbortedError("Transfer was aborted")
                f.write(data)
                if self.throttle:
                    time.sleep(self.throttle)
                self.transfer.transferred += len(data)
            f.flush()
            os.fsync(f.fileno())

        if not self.transfer.transferred:
            raise TransferAbortedError("Empty response")

        # urllib3 older than 2.0 ends a connection closed too early without
        # an error. Content-Length counts the bytes as sent, before
        # a Content-Encoding is decoded, so compare the bytes read from
        # the connection.
        received = res.raw.tell()
        if self.transfer.size is not None and received != self.transfer.size:
            raise TransferAbortedError("Incomplete download: %s of %s bytes" %
                                       (received, self.transfer.size))

    @staticmethod
    def _missing_dirs(dir_: str) -> List[str]:
        """Return the folders of the path `dir_`, which don't exist, from
        the deepest one."""
        missing = []
        while dir_ and not os.path.exists(dir_):
            missing.append(dir_)
            parent = dirname(dir_)
            if parent == dir_:
                break
            dir_ = parent
        return missing

    def remove_tmp_file(self):
        """Remove the temporary file of an unfinished download and
        the folders, which were made for it and are empty."""
        if getattr(self.transfer, 'os_path', None) is None:
            return  # the download did not get to its destination
        tmp_fn = self.tmp_filename()
        try:
            os.remove(tmp_fn)
        except FileNotFoundError:
            pass
        except OSError as err:
            log.warning("Can't remove %s: %s", tmp_fn, err)
        made_dirs, self._made_dirs = self._made_dirs, []
        for dir_ in made_dirs:
            try:
                os.rmdir(dir_)
            except OSError:  # not empty or already gone, keep the rest
                break

    def tmp_filename(self):
        """Generate a temporary filename for download based on
        `self.destination`"""
        dir_ = dirname(self.transfer.os_path)
        base = basename(self.transfer.path)
        return abspath(os.path.join(dir_, ".%s.part" % base))
