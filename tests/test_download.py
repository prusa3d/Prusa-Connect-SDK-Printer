"""Unit tests for Download manager and transfer info."""
import gzip
import os
import queue
import shutil
import tempfile
import threading
import time

import pytest
import requests  # type: ignore
import responses

from prusa.connect.printer import Telemetry, const
from prusa.connect.printer.command import CommandRejected
from prusa.connect.printer.download import (
    FilenameTooLongError,
    FoldernameTooLongError,
    ForbiddenCharactersError,
    InvalidDestinationError,
    Transfer,
)
from prusa.connect.printer.files import File

# pylint: disable=missing-function-docstring

GCODE_URL = ("https://files.printables.com/media/prints/27216/gcodes/"
             "272161_a9977cd4-cc70-4fb3-8d09-276a023b132d/"
             "cam_clip_3_015mm_pla_mk3s_2h13m.gcode")
DST = '/sdcard/my_example.gcode'


@pytest.fixture
def gcode(printer):  # noqa: PT004
    # pylint: disable=unused-argument
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(responses.GET,
                 GCODE_URL,
                 body=os.urandom(1024 * 1024),
                 status=200,
                 content_type="application/octet-stream",
                 headers={"Content-Length": str(1024 * 1024)},
                 stream=True)
        yield


@pytest.fixture
def download_mgr(printer):
    tmp_dir = tempfile.TemporaryDirectory()
    printer.fs.from_dir(tmp_dir.name, 'sdcard')
    yield printer.download_mgr

    shutil.rmtree(tmp_dir.name)


def run_test_loop(download_mgr, timeout=.1, unset_stop=False):

    def fullstop():
        if unset_stop:
            download_mgr.transfer.stop()
            download_mgr.transfer.stop_ts = 0
        download_mgr._running_loop = False

    t = threading.Timer(timeout, fullstop)
    t.start()

    download_mgr.loop()


def storage_path(fs, filename, storage='sdcard'):
    return os.path.join(fs.storage_dict[storage].path_storage, filename)


def test_download_ok(download_mgr, gcode):
    assert download_mgr.transfer.type == \
           const.TransferType.NO_TRANSFER
    transfer = download_mgr.transfer
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=False)
    run_test_loop(download_mgr)
    assert transfer.progress >= 0
    assert isinstance(transfer.progress, float)
    assert download_mgr.transfer.os_path == \
           storage_path(download_mgr.fs, 'my_example.gcode')
    assert transfer.to_print is False
    assert transfer.to_select is False
    if transfer.start_ts is not None:
        assert transfer.start_ts <= time.time()
    assert transfer.transferred >= 0
    assert not download_mgr.throttle


def test_optional_download(gcode, download_mgr):
    download_mgr.start(const.TransferType.FROM_WEB, DST)

    assert download_mgr.transfer.path
    assert download_mgr.transfer.in_progress


def test_download_to_print(gcode, download_mgr):
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=True,
                       to_select=False)
    assert download_mgr.transfer.to_print is True
    assert download_mgr.transfer.to_select is False


def test_download_to_select(gcode, download_mgr):
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=True)
    assert download_mgr.transfer.to_select is True
    assert download_mgr.transfer.to_print is False


def test_download_stop(gcode, download_mgr):
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=False)
    transfer = download_mgr.transfer
    assert transfer.stop()

    assert transfer.time_remaining() == 0


def running_transfer(started_ago=10):
    """Transfer of 1000 bytes with 100 transferred, started `started_ago`
    seconds ago by the monotonic clock"""
    transfer = Transfer()
    transfer.start(const.TransferType.FROM_CLIENT, DST)
    transfer.size = 1000
    transfer.transferred = 100
    transfer.start_time = time.monotonic() - started_ago
    return transfer


def test_time_remaining():
    transfer = running_transfer(10)
    # 100 B in 10 s, 900 B remain
    assert transfer.time_remaining() == pytest.approx(90, abs=1)


@pytest.mark.parametrize("start_ts", [0, 1, time.time() + 10**9])
def test_time_remaining_ignores_start_ts(start_ts):
    """The wall-clock `start_ts` does not change the estimate, whatever
    value the code which started the transfer left there"""
    transfer = running_transfer(10)
    transfer.start_ts = start_ts
    assert transfer.time_remaining() == pytest.approx(90, abs=1)


def test_time_remaining_clock_adjusted(monkeypatch):
    """Setting the system clock during the transfer does not change it"""
    transfer = running_transfer(10)
    transfer.start_ts = time.time() - 10
    before = transfer.time_remaining()
    real_time = time.time
    for shift in (10**9, -10**9):
        monkeypatch.setattr(time, "time", lambda s=shift: real_time() + s)
        assert transfer.time_remaining() == pytest.approx(before, abs=1)


def test_time_remaining_unknown():
    transfer = running_transfer(10)
    transfer.transferred = 0
    assert transfer.time_remaining() is None
    transfer.transferred = 100
    transfer.size = None
    assert transfer.time_remaining() is None
    assert Transfer().time_remaining() is None


def test_start_sets_start_ts():
    """The start of the transfer is the wall-clock time of its start"""
    transfer = Transfer()
    before = time.time()
    transfer.start(const.TransferType.FROM_CLIENT, DST)
    assert before <= transfer.start_ts <= time.time()


def test_transfer_visible_before_download(download_mgr, printer):
    """Events and telemetry of a started download have its transfer_id,
    even before the loop picks the download up"""
    download_mgr.start(const.TransferType.FROM_WEB, DST, GCODE_URL)
    printer.queue.get_nowait()  # MEDIUM_INSERTED from attaching `tmp`
    printer.telemetry(const.State.IDLE)
    printer.event_cb(const.Event.INFO, const.Source.WUI)
    telemetry = printer.queue.get_nowait().to_payload()
    event = printer.queue.get_nowait()
    transfer_id = download_mgr.transfer.transfer_id
    assert telemetry["transfer_id"] == transfer_id
    assert event.transfer_id == transfer_id


def test_stop_transfer():
    """Only a running transfer can be stopped"""
    stopped = []
    transfer = Transfer()
    transfer.stopped_cb = lambda: stopped.append(True)

    assert transfer.stop() is False
    assert not transfer.stop_ts
    assert not stopped

    transfer.start(const.TransferType.FROM_CLIENT, DST)
    assert transfer.stop() is True
    assert transfer.stop_ts
    assert stopped == [True]


def test_download_info(gcode, download_mgr):
    info = download_mgr.start(const.TransferType.FROM_WEB,
                              DST,
                              GCODE_URL,
                              to_print=False,
                              to_select=True)

    assert download_mgr.transfer.os_path == storage_path(
        download_mgr.fs, 'my_example.gcode')
    assert info['transferred'] >= 0
    assert info['progress'] >= 0
    assert info['progress'] == 0.0
    assert info['to_print'] is False
    assert info['time_remaining'] is None
    assert info['size'] is None
    assert info['url'] == GCODE_URL

    download_mgr.buffer_size = 1
    run_test_loop(download_mgr)

    info = download_mgr.transfer.to_dict()
    assert download_mgr.transfer.os_path == storage_path(
        download_mgr.fs, 'my_example.gcode')
    assert info['type'] == 'NO_TRANSFER'


@responses.activate
def test_download_from_connect_server_has_token(printer, download_mgr):
    url = printer.server + "/path/here"
    responses.add(responses.GET, url, status=200)
    download_mgr.start(const.TransferType.FROM_CONNECT,
                       DST,
                       url,
                       to_print=False,
                       to_select=True)
    run_test_loop(download_mgr)
    assert 'Token' in download_mgr.headers


@responses.activate
def test_download_no_token(download_mgr):
    url = "http://somewhere.else/path"
    responses.add(responses.GET, url, status=200)
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       url,
                       to_print=False,
                       to_select=True)
    run_test_loop(download_mgr)
    assert 'Token' not in download_mgr.headers


def test_telemetry_sends_download_info(printer, gcode, download_mgr):
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=True,
                       to_select=False)
    download_mgr.buffer_size = 1

    loop = threading.Thread(target=run_test_loop,
                            daemon=True,
                            args=(download_mgr, ),
                            kwargs={'timeout': 2})
    loop.start()

    start = time.time()
    while (start + 3) >= time.time():
        dl = printer.download_mgr.transfer
        if dl.type != const.TransferType.NO_TRANSFER and dl.progress:
            printer.telemetry(const.State.IDLE)
            item = printer.queue.get_nowait()
            while not isinstance(item, Telemetry):
                item = printer.queue.get_nowait()

            telemetry = item.to_payload()
            assert "transfer_progress" in telemetry
            assert "transfer_time_remaining" in telemetry
            assert "transfer_transferred" in telemetry

            download_mgr._running_loop = False
            # wait for the loop to clean up before the fixture removes
            # the directory
            loop.join(timeout=5)
            assert not loop.is_alive()
            break
    else:
        assert 0, "test failed, `break` was not reached"


def printed(download_mgr, which):
    """Return what the printer reports as the printed file: its virtual
    path, or the path in the OS"""
    return {
        "virtual": DST,
        "os": os.path.abspath(storage_path(download_mgr.fs,
                                           'my_example.gcode')),
    }[which]


@pytest.mark.parametrize("which", ["virtual", "os"])
def test_printed_file_cb(download_mgr, printer, gcode, which):
    """Transfer will be aborted if the file starts to be printed during
    the download"""
    printer.queue.get_nowait()  # MEDIUM_INSERTED from attaching `tmp`
    current = {"path": None}
    download_mgr.printed_file_cb = lambda: current["path"]
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=False)
    current["path"] = printed(download_mgr, which)
    run_test_loop(download_mgr, unset_stop=True)

    item = printer.queue.get_nowait()  # Download response
    assert item.event == const.Event.TRANSFER_INFO
    assert item.source == const.Source.WUI
    assert item.transfer_id == download_mgr.transfer.transfer_id

    item = printer.queue.get_nowait()
    assert item.event == const.Event.TRANSFER_ABORTED
    assert item.source == const.Source.CONNECT
    assert item.transfer_id == download_mgr.transfer.transfer_id

    with pytest.raises(queue.Empty):  # no TRANSFER_FINISHED
        printer.queue.get_nowait()
    assert not os.path.exists(download_mgr.tmp_filename())
    assert not os.path.exists(download_mgr.transfer.os_path)


@pytest.mark.parametrize("which", ["virtual", "os"])
def test_download_of_printed_file_rejected(download_mgr, printer, which):
    """The download to the printed file is rejected at its start, nothing
    is downloaded and no transfer starts"""
    download_mgr.printed_file_cb = lambda: printed(download_mgr, which)
    info = download_mgr.start(const.TransferType.FROM_WEB, DST, GCODE_URL)

    assert info["event"] == const.Event.REJECTED
    assert info["source"] == const.Source.CONNECT
    assert "printed" in info["reason"]
    assert not download_mgr.transfer.in_progress


def test_download_of_other_file_than_printed(download_mgr, printer):
    """Another printed file doesn't stop the download"""
    download_mgr.printed_file_cb = lambda: '/sdcard/other.gcode'
    info = download_mgr.start(const.TransferType.FROM_WEB, DST, GCODE_URL)

    assert "event" not in info or info["event"] != const.Event.REJECTED
    assert download_mgr.transfer.in_progress


def test_download_twice_in_a_row(gcode, download_mgr, printer):
    printer.queue.get_nowait()  # MEDIUM_INSERTED from attaching `tmp`
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=True,
                       to_select=False)
    run_test_loop(download_mgr, timeout=1)

    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=True,
                       to_select=False)
    run_test_loop(download_mgr, timeout=1)

    with pytest.raises(queue.Empty):  # no TRANSFER_ABORTED events
        while True:
            item = printer.queue.get_nowait()
            assert not item.event == const.Event.TRANSFER_ABORTED


def test_download_throttle(download_mgr, gcode):
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=False)

    download_mgr.throttle = 1
    start = time.time()
    run_test_loop(download_mgr, timeout=1)

    assert time.time() - 1 >= start  # at least one sec has passed


def test_destination_not_abs(download_mgr):
    with pytest.raises(ValueError):
        download_mgr.start(const.TransferType.FROM_WEB,
                           GCODE_URL,
                           'output.gcode',
                           to_print=False,
                           to_select=False)


def test_download_mgr_os_path(download_mgr):
    assert download_mgr.to_os_path('/sdcard/one') == storage_path(
        download_mgr.fs, 'one')

    with pytest.raises(ValueError):
        download_mgr.to_os_path('/sdcard/../foo/one')


@pytest.mark.parametrize(("path", "reason"), [
    ("one", "Destination must be absolute"),
    ("/sdcard", "Destination must be a file in a storage"),
    ("/sdcard/", "Destination must be a file in a storage"),
    ("/sdcard/folder/..", "Destination must be a file in a storage"),
    ("/unknown/one", "Storage not found"),
    ("/nopath/one", "Download to this storage is not supported"),
    ("/sdcard/../one", "Destination is outside of its storage"),
])
def test_download_mgr_os_path_reason(download_mgr, path, reason):
    """An invalid destination rejects the command with its reason and is
    still a ValueError."""
    download_mgr.fs.attach("nopath",
                           File("nopath", is_dir=True),
                           use_inotify=False)
    with pytest.raises(InvalidDestinationError) as err:
        download_mgr.to_os_path(path)

    assert isinstance(err.value, CommandRejected)
    assert isinstance(err.value, ValueError)
    assert err.value.reason == reason


def test_download_mgr_os_path_sibling(download_mgr):
    """A folder next to the storage, which has the same beginning, is
    outside of it."""
    storage = download_mgr.fs.storage_dict['sdcard'].path_storage
    name = os.path.basename(storage.rstrip(os.sep))
    os.mkdir(storage.rstrip(os.sep) + '-old')

    try:
        with pytest.raises(ValueError):
            download_mgr.to_os_path(f'/sdcard/../{name}-old/one')
    finally:
        os.rmdir(storage.rstrip(os.sep) + '-old')


def test_download_mgr_os_path_symlink(download_mgr):
    """A symlink can't lead the destination outside of the storage."""
    storage = download_mgr.fs.storage_dict['sdcard'].path_storage
    with tempfile.TemporaryDirectory() as outside:
        os.symlink(outside, os.path.join(storage, 'link'))
        with pytest.raises(ValueError):
            download_mgr.to_os_path('/sdcard/link/one')


def test_download_invalid_path_not_started(download_mgr, printer, gcode):
    """A download to an invalid destination doesn't start, so the download
    loop can't save it over the file of the previous download."""
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=False)
    run_test_loop(download_mgr, timeout=.5)
    previous = download_mgr.transfer.os_path

    for path in ('/unknown/my_example.gcode', '/sdcard/../foo/one'):
        with pytest.raises(ValueError):
            download_mgr.start(const.TransferType.FROM_WEB,
                               path,
                               GCODE_URL,
                               to_print=True,
                               to_select=False)
        assert not download_mgr.transfer.in_progress

    assert download_mgr.transfer.os_path == previous


def test_download_busy_rejected_before_path(download_mgr, gcode):
    """A running transfer rejects a new one even with an invalid
    destination."""
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=False)

    item = download_mgr.start(const.TransferType.FROM_WEB,
                              '/unknown/my_example.gcode',
                              GCODE_URL,
                              to_print=False,
                              to_select=False)

    assert item['event'] == const.Event.REJECTED
    assert download_mgr.transfer.os_path == storage_path(
        download_mgr.fs, 'my_example.gcode')


def test_download_type_set_last(download_mgr):
    """The download loop starts on the type of the transfer, so the type is
    set after everything the download needs."""
    seen = []

    class RecordingTransfer(Transfer):
        """Transfer remembering its data when its type is set."""

        def __setattr__(self, name, value):
            if name == 'type' and value != const.TransferType.NO_TRANSFER:
                seen.append((self.os_path, self.path, self.url))
            super().__setattr__(name, value)

    download_mgr.transfer = RecordingTransfer()
    download_mgr.transfer.os_path = storage_path(download_mgr.fs, 'old')
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=False)

    assert seen == [(storage_path(download_mgr.fs,
                                  'my_example.gcode'), DST, GCODE_URL)]


@pytest.mark.parametrize(("path", "error"), [
    ("bottom#1.gcode", ForbiddenCharactersError),
    ("a" * 243 + ".gcode", FilenameTooLongError),
    ("a" * 256 + "/my.gcode", FoldernameTooLongError),
])
def test_transfer_invalid_name(path, error):
    """A transfer with a name which can't be saved is rejected with its
    own error and doesn't start."""
    transfer = Transfer()
    with pytest.raises(error) as err:
        transfer.start(const.TransferType.FROM_CLIENT, path)

    assert isinstance(err.value, CommandRejected)
    assert err.value.reason == error.message
    assert not transfer.in_progress
    assert transfer.path is None


def test_download_to_new_folder(download_mgr, printer, gcode):
    """The folder of the destination is made by the download."""
    folder = storage_path(download_mgr.fs, 'new/folder')
    download_mgr.start(const.TransferType.FROM_WEB,
                       '/sdcard/new/folder/my_example.gcode',
                       GCODE_URL,
                       to_print=False,
                       to_select=False)
    assert not os.path.exists(folder)  # not before the download

    run_test_loop(download_mgr, timeout=.5)

    assert os.path.isfile(os.path.join(folder, 'my_example.gcode'))


def test_download_finished_cb(download_mgr, printer, gcode):
    res = {}

    def download_finished_cb(transfer):
        res['path'] = transfer.path

    download_mgr.download_finished_cb = download_finished_cb

    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=False,
                       to_select=True)
    run_test_loop(download_mgr, timeout=2)

    assert res

    printer.queue.get_nowait()  # MEDIUM_INSERTED from attaching

    item = printer.queue.get_nowait()  # Download response
    assert item.event == const.Event.TRANSFER_INFO
    assert item.source == const.Source.WUI

    item = printer.queue.get_nowait()
    assert item.event in (const.Event.TRANSFER_FINISHED,
                          const.Event.TRANSFER_STOPPED)
    assert item.transfer_id == download_mgr.transfer.transfer_id


def transfer_events(printer):
    """Return the events of the finished transfer from the printer queue."""
    events = []
    while not printer.queue.empty():
        item = printer.queue.get_nowait()
        if item.event in (const.Event.TRANSFER_FINISHED,
                          const.Event.TRANSFER_STOPPED,
                          const.Event.TRANSFER_ABORTED):
            events.append(item)
    return events


def test_download_finished_cb_after_transfer(download_mgr, printer, gcode):
    """The callback runs when the file is stored and the transfer is over,
    so it can take as long as it needs"""
    seen = []

    def download_finished_cb(_transfer):
        events = [item.event for item in transfer_events(printer)]
        seen.append((download_mgr.transfer.type, events,
                     os.path.exists(download_mgr.transfer.os_path)))

    download_mgr.download_finished_cb = download_finished_cb
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=True)
    run_test_loop(download_mgr, timeout=.5)

    assert seen == [(const.TransferType.NO_TRANSFER,
                     [const.Event.TRANSFER_FINISHED], True)]


def test_download_finished_cb_copy(download_mgr, printer, gcode):
    """Another transfer started in the callback can't change what the
    callback works with, and is not touched when the callback ends"""
    got = []

    def download_finished_cb(transfer):
        download_mgr.transfer.start(const.TransferType.FROM_CLIENT,
                                    '/sdcard/other.gcode',
                                    to_print=False)
        got.append((transfer.path, transfer.to_print))

    download_mgr.download_finished_cb = download_finished_cb
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=True)
    run_test_loop(download_mgr, timeout=.5)

    assert got == [(DST, True)]
    assert download_mgr.transfer.type == const.TransferType.FROM_CLIENT
    assert download_mgr.transfer.path == '/sdcard/other.gcode'


def test_download_finished_cb_fails(download_mgr, printer, gcode, caplog):
    """A failed callback is logged, the stored file is not reported as
    an aborted transfer"""

    def download_finished_cb(_transfer):
        raise RuntimeError("no print")

    download_mgr.download_finished_cb = download_finished_cb
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       GCODE_URL,
                       to_print=True)
    run_test_loop(download_mgr, timeout=.5)

    events = transfer_events(printer)
    assert [item.event for item in events] == [const.Event.TRANSFER_FINISHED]
    assert download_mgr.transfer.type == const.TransferType.NO_TRANSFER
    assert os.path.exists(download_mgr.transfer.os_path)
    assert "no print" in caplog.text


def read_only(size):
    """Return iter_content that ends after `size` bytes of the connection
    without an error, like urllib3 older than 2.0 does when the connection
    is closed too early."""

    def iter_content(self, chunk_size=1, decode_unicode=False):
        # pylint: disable=unused-argument
        yield self.raw.read(size, decode_content=True)

    return iter_content


def download(download_mgr, url=GCODE_URL, to_print=True):
    """Run one download and return what download_finished_cb got."""
    finished = []
    download_mgr.download_finished_cb = finished.append
    download_mgr.start(const.TransferType.FROM_WEB,
                       DST,
                       url,
                       to_print=to_print,
                       to_select=False)
    run_test_loop(download_mgr, timeout=.5)
    return finished


def test_download_incomplete(download_mgr, printer, gcode, monkeypatch):
    """A response shorter than its Content-Length is not saved."""
    monkeypatch.setattr(requests.Response, "iter_content", read_only(700))

    finished = download(download_mgr)

    events = transfer_events(printer)
    assert [item.event for item in events] == \
           [const.Event.TRANSFER_ABORTED]
    assert events[0].reason == \
           "Incomplete download: 700 of 1048576 bytes"
    assert not finished
    assert not os.path.exists(download_mgr.transfer.os_path)
    assert not os.path.exists(download_mgr.tmp_filename())


def failed_download(download_mgr, printer, monkeypatch, path):
    """Download to `path`, which is aborted as incomplete"""
    monkeypatch.setattr(requests.Response, "iter_content", read_only(700))
    download_mgr.start(const.TransferType.FROM_WEB, path, GCODE_URL)
    run_test_loop(download_mgr, timeout=.5)
    assert [item.event for item in transfer_events(printer)] == \
           [const.Event.TRANSFER_ABORTED]


def test_failed_download_removes_made_folders(download_mgr, printer, gcode,
                                              monkeypatch):
    """The folders made for the download are removed with its partial file,
    the folder which was there is kept"""
    storage = download_mgr.fs.storage_dict['sdcard'].path_storage
    os.mkdir(os.path.join(storage, "old"))

    failed_download(download_mgr, printer, monkeypatch,
                    '/sdcard/old/new/sub/my.gcode')

    assert os.listdir(storage) == ["old"]
    assert os.listdir(os.path.join(storage, "old")) == []


def test_failed_download_keeps_used_folder(download_mgr, printer, gcode,
                                           monkeypatch):
    """A folder made for the download, which has something in meanwhile, is
    not removed"""
    storage = download_mgr.fs.storage_dict['sdcard'].path_storage
    other = os.path.join(storage, "new", "other.gcode")
    original = download_mgr.remove_tmp_file

    def remove_tmp_file():
        with open(other, "w", encoding="utf-8"):
            pass
        original()

    monkeypatch.setattr(download_mgr, "remove_tmp_file", remove_tmp_file)
    failed_download(download_mgr, printer, monkeypatch,
                    '/sdcard/new/sub/my.gcode')

    assert os.listdir(os.path.join(storage, "new")) == ["other.gcode"]


def test_stopped_download_removes_made_folders(download_mgr, printer, gcode):
    """The folders of a stopped download are removed"""
    storage = download_mgr.fs.storage_dict['sdcard'].path_storage
    download_mgr.start(const.TransferType.FROM_WEB, '/sdcard/new/my.gcode',
                       GCODE_URL)
    download_mgr.buffer_size = 1
    download_mgr.transfer.stop()
    run_test_loop(download_mgr, timeout=.5)

    assert os.listdir(storage) == []


def test_finished_download_keeps_folders(download_mgr, printer, gcode):
    """The folders of a stored file stay"""
    download_mgr.start(const.TransferType.FROM_WEB, '/sdcard/new/my.gcode',
                       GCODE_URL)
    run_test_loop(download_mgr, timeout=.5)

    storage = download_mgr.fs.storage_dict['sdcard'].path_storage
    assert os.path.isfile(os.path.join(storage, "new", "my.gcode"))


def test_made_folders_of_stored_file_are_not_removed_later(
        download_mgr, printer, gcode, monkeypatch):
    """A later download failing before its folders are made removes nothing
    of the earlier one"""
    storage = download_mgr.fs.storage_dict['sdcard'].path_storage
    download_mgr.start(const.TransferType.FROM_WEB, '/sdcard/new/my.gcode',
                       GCODE_URL)
    run_test_loop(download_mgr, timeout=.5)
    os.remove(os.path.join(storage, "new", "my.gcode"))
    transfer_events(printer)

    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, GCODE_URL, status=404)
        download_mgr.start(const.TransferType.FROM_WEB, '/sdcard/my.gcode',
                           GCODE_URL)
        run_test_loop(download_mgr, timeout=.5)

    assert [item.event for item in transfer_events(printer)] == \
           [const.Event.TRANSFER_ABORTED]
    assert os.listdir(storage) == ["new"]


def gzip_gcode(rsps, data):
    """Serve `data` compressed by gzip on GCODE_URL."""
    body = gzip.compress(data)
    rsps.add(responses.GET,
             GCODE_URL,
             body=body,
             status=200,
             content_type="application/octet-stream",
             headers={
                 "Content-Length": str(len(body)),
                 "Content-Encoding": "gzip",
             },
             stream=True)
    return body


def test_download_content_encoding(download_mgr, printer):
    """Content-Length of a compressed response is compared with
    the compressed data, not with the decompressed ones."""
    data = os.urandom(1000) * 100
    with responses.RequestsMock() as rsps:
        gzip_gcode(rsps, data)
        finished = download(download_mgr)

    events = transfer_events(printer)
    assert [item.event for item in events] == \
           [const.Event.TRANSFER_FINISHED]
    assert finished
    with open(download_mgr.transfer.os_path, 'rb') as file:
        assert file.read() == data


def test_download_content_encoding_incomplete(download_mgr, printer,
                                              monkeypatch):
    """A compressed response shorter than its Content-Length is not
    saved."""
    monkeypatch.setattr(requests.Response, "iter_content", read_only(500))
    data = os.urandom(1000) * 100
    with responses.RequestsMock() as rsps:
        body = gzip_gcode(rsps, data)
        finished = download(download_mgr)

    events = transfer_events(printer)
    assert [item.event for item in events] == \
           [const.Event.TRANSFER_ABORTED]
    received, _, size, _ = events[0].reason.split()[2:]
    assert events[0].reason.startswith("Incomplete download:")
    assert int(received) < int(size) == len(body)
    assert not finished
    assert not os.path.exists(download_mgr.transfer.os_path)


def test_download_stopped_after_last_chunk(download_mgr, printer, gcode,
                                           monkeypatch):
    """A transfer stopped after its data were read is not finished."""
    save = download_mgr._save

    def save_and_stop(res):
        save(res)
        download_mgr.transfer.stop()

    monkeypatch.setattr(download_mgr, "_save", save_and_stop)

    finished = download(download_mgr)

    events = transfer_events(printer)
    assert [item.event for item in events] == \
           [const.Event.TRANSFER_STOPPED]
    assert not finished
    assert not os.path.exists(download_mgr.transfer.os_path)
    assert not os.path.exists(download_mgr.tmp_filename())


def test_remove_tmp_file_without_destination(download_mgr):
    """Nothing is removed when the download has no destination yet."""
    download_mgr.transfer = Transfer()
    download_mgr.remove_tmp_file()  # must not raise


def test_remove_tmp_file_error(download_mgr, caplog):
    """A temporary file that can't be removed is only logged."""
    download_mgr.transfer.path = DST
    download_mgr.transfer.os_path = download_mgr.to_os_path(DST)
    os.mkdir(download_mgr.tmp_filename())  # os.remove fails on a directory

    download_mgr.remove_tmp_file()

    assert os.path.isdir(download_mgr.tmp_filename())
    assert "Can't remove" in caplog.text
