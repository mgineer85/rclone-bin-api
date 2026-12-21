import logging
import subprocess
import sys
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import psutil
import pytest
import requests

from rclone_api import BINARY_PATH
from rclone_api.api import RcloneApi
from rclone_api.exceptions import RcloneProcessException

logger = logging.getLogger(name=None)


@dataclass
class RcloneFixture:
    client: RcloneApi
    remote_name: str


@pytest.fixture()
def _rclone_fixture() -> Generator[RcloneFixture, None, None]:
    # ensure no instance running prior testrun (also no other instances in separate terminals)
    assert BINARY_PATH.name not in (p.name() for p in psutil.process_iter())

    client = RcloneApi("127.0.0.1:5582", log_file=Path("./log/rclone.log"))

    client.start()

    # create local remote for testing
    remote_name = uuid4().hex
    client.config_create(remote_name, "local", {})

    try:
        yield RcloneFixture(client, remote_name)
    finally:
        client.config_delete(remote_name)
        client.stop()


def test_operational():
    ins = RcloneApi("127.0.0.1:5582", log_file=Path("./log/rclone.log"))
    assert ins.operational() is False

    ins.start()
    assert BINARY_PATH.name in (p.name() for p in psutil.process_iter())
    assert ins.operational() is True

    ins.start()  # ensure second start doesn't break everything...
    assert BINARY_PATH.name in (p.name() for p in psutil.process_iter())

    ins.stop()
    assert BINARY_PATH.name not in (p.name() for p in psutil.process_iter())
    assert ins.operational() is False


def test_operational_gui():
    ins = RcloneApi("127.0.0.1:5582", "127.0.0.1:5583", enable_webui=True, log_file=Path("./log/rclone.log"))
    assert ins.operational() is False

    ins.start()
    assert BINARY_PATH.name in (p.name() for p in psutil.process_iter())
    assert ins.operational() is True

    res = requests.get(url="http://localhost:5583")
    assert res.ok

    ins.stop()
    assert BINARY_PATH.name not in (p.name() for p in psutil.process_iter())
    assert ins.operational() is False


def _start_rclone_and_die() -> psutil.Process:
    """start rclone in another python process that is gone afterwards without stopping rclone, like if it was killed"""
    code = (
        "import os; from rclone_api.api import RcloneApi; api = RcloneApi('127.0.0.1:5582'); api.start();"
        "print(api._get_listening_pid(), flush=True); os._exit(1)"
    )
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as owner:
        assert owner.stdout
        pid = int(owner.stdout.readline())  # read one line only, rclone inherited stdout and keeps it open
        owner.wait(timeout=10)

    return psutil.Process(pid)


def test_start_replaces_orphaned_instance():
    orphan = _start_rclone_and_die()
    assert orphan.is_running()

    ins = RcloneApi("127.0.0.1:5582")
    try:
        ins.start()
        assert not orphan.is_running()
        assert ins._get_listening_pid() not in (None, orphan.pid)
    finally:
        ins.stop()
        if orphan.is_running():
            orphan.kill()

    assert ins.operational() is False


def test_start_fails_if_address_used_by_active_instance():
    active = RcloneApi("127.0.0.1:5582")
    active.start()
    active_pid = active._get_listening_pid()

    try:
        with pytest.raises(RuntimeError, match=f"already in use by another rclone instance .*{active_pid}"):
            RcloneApi("127.0.0.1:5582").start()

        assert active._get_listening_pid() == active_pid
    finally:
        active.stop()


def test_start_does_not_touch_foreign_instance():
    foreign = subprocess.Popen([str(BINARY_PATH), "rcd", "--rc-no-auth", "--rc-addr=127.0.0.1:5582"], stderr=subprocess.DEVNULL)
    ins = RcloneApi("127.0.0.1:5582")
    try:
        deadline = time.monotonic() + 5
        while not ins.operational():
            assert time.monotonic() < deadline, "foreign rclone did not start"
            time.sleep(0.05)

        with pytest.raises(RuntimeError, match="already in use by another rclone instance"):
            ins.start()

        assert foreign.poll() is None
    finally:
        foreign.terminate()
        foreign.wait(timeout=5)


def test_transfers_status_request(tmp_path: Path):
    ins = RcloneApi("127.0.0.1:5582", bwlimit="0.5M", log_file=Path("./log/rclone.log"))
    ins.start()

    dummy_local = tmp_path / "in" / "file1.txt"
    dummy_local.parent.mkdir(parents=True)
    dummy_local.write_bytes(b"0" * 1024 * 1024)

    dummy_local_remote = Path(tmp_path / "out" / "file1.txt").absolute()

    assert len(ins.core_stats().transferring) == 0

    # queue the copy
    job = ins.copyfile_async(str(dummy_local.parent), dummy_local.name, str(dummy_local_remote.parent), dummy_local_remote.name)

    abort_counter = 100
    while len(ins.core_stats().transferring) == 0:
        # wait until actually transferring
        abort_counter -= 1
        assert abort_counter > 0, "abort because test got stuck! this could happen if another rclone instance was started on the test port"
        time.sleep(0.1)

    # ensure the filename is part of the transfer queue
    assert dummy_local.name in ins.core_stats().transferring[0].name

    ins.wait_for_jobs([job.jobid])

    final_status = ins.job_status(jobid=job.jobid)

    assert final_status.success

    ins.stop()


def test_version(_rclone_fixture: RcloneFixture):
    version = _rclone_fixture.client.version()

    assert _rclone_fixture.client.version()

    logger.info(version)


def test_core_stats(_rclone_fixture: RcloneFixture):
    assert _rclone_fixture.client.core_stats()


def test_create_list_delete_remotes(_rclone_fixture: RcloneFixture):
    name = uuid4().hex

    _rclone_fixture.client.config_create(name, "local", {})
    assert name in _rclone_fixture.client.config_listremotes().remotes

    _rclone_fixture.client.config_delete(name)
    assert name not in _rclone_fixture.client.config_listremotes().remotes


def test_deletefile(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "file1.txt"
    dummy_local.touch()

    dummy_remote = Path(tmp_path / "file1.txt").relative_to(Path.cwd())

    # Perform
    client.deletefile(f"{remote}:", dummy_remote.as_posix())

    # Assertions
    listing = client.ls(f"{remote}:", dummy_remote.parent.as_posix())

    assert not any(entry.Name == "file1.txt" for entry in listing)

    assert not dummy_local.exists()


def test_copyfile(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "in" / "file1.txt"
    dummy_local.parent.mkdir(parents=True)
    dummy_local.touch()

    dummy_remote = Path(tmp_path / "out" / "file1.txt").relative_to(Path.cwd())

    # Perform
    client.copyfile(str(dummy_local.parent), dummy_local.name, f"{remote}:", dummy_remote.as_posix())

    # Assertions
    listing = client.ls(f"{remote}:", dummy_remote.parent.as_posix())

    assert any(entry.Name == "file1.txt" for entry in listing)

    assert dummy_remote.is_file()


def test_copyfile_async(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "in" / "file1.txt"
    dummy_local.parent.mkdir(parents=True)
    dummy_local.touch()

    dummy_remote = Path(tmp_path / "out" / "file1.txt").relative_to(Path.cwd())

    # Perform the copy
    job = client.copyfile_async(str(dummy_local.parent), dummy_local.name, f"{remote}:", dummy_remote.as_posix())
    client.wait_for_jobs([job.jobid])

    final_status = client.job_status(jobid=job.jobid)
    final_joblist = client.job_list()

    # --- Assertions ---
    assert final_status.success

    assert job.jobid in final_joblist.jobids
    assert job.jobid in final_joblist.finishedIds

    listing = client.ls(f"{remote}:", dummy_remote.parent.as_posix())
    assert any(entry.Name == "file1.txt" for entry in listing)

    assert dummy_remote.is_file()


def test_copy(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "in" / "file1.txt"
    dummy_local.parent.mkdir(parents=True)
    dummy_local.touch()

    dummy_remote = Path(tmp_path / "out").relative_to(Path.cwd())

    # Perform
    client.copy(str(dummy_local.parent), f"{remote}:{dummy_remote.as_posix()}")

    # Assertions
    listing = client.ls(f"{remote}:", dummy_remote.as_posix())

    assert any(entry.Name == "file1.txt" for entry in listing)

    assert Path(dummy_remote, "file1.txt").is_file()


def test_copy_async(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "in" / "file1.txt"
    dummy_local.parent.mkdir(parents=True)
    dummy_local.touch()

    dummy_remote = Path(tmp_path / "out").relative_to(Path.cwd())

    # Perform
    job = client.copy_async(str(dummy_local.parent), f"{remote}:{dummy_remote.as_posix()}")
    client.wait_for_jobs([job.jobid])

    final_status = client.job_status(jobid=job.jobid)
    final_joblist = client.job_list()

    # --- Assertions ---
    assert final_status.success

    assert job.jobid in final_joblist.jobids
    assert job.jobid in final_joblist.finishedIds

    listing = client.ls(f"{remote}:", dummy_remote.as_posix())
    assert any(entry.Name == "file1.txt" for entry in listing)

    assert Path(dummy_remote, "file1.txt").is_file()


def test_copy_localonly(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    # remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "in" / "file1.txt"
    dummy_local.parent.mkdir(parents=True)
    dummy_local.touch()

    dummy_local_remote = Path(tmp_path / "out").absolute()

    # Perform
    client.copy(str(dummy_local.parent), str(dummy_local_remote))

    # Assertions
    listing1 = client.ls(str(dummy_local_remote), "/")
    listing2 = client.ls(str(dummy_local_remote), "")

    assert any(entry.Name == "file1.txt" for entry in listing1)
    assert any(entry.Name == "file1.txt" for entry in listing2)

    assert Path(dummy_local_remote, "file1.txt").is_file()


def test_sync(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "in" / "file1.txt"
    dummy_local.parent.mkdir(parents=True)
    dummy_local.touch()

    dummy_remote = Path(tmp_path / "out").relative_to(Path.cwd())

    # Perform
    client.sync(str(dummy_local.parent), f"{remote}:{dummy_remote.as_posix()}")

    # Assertions
    listing = client.ls(f"{remote}:", dummy_remote.as_posix())

    assert any(entry.Name == "file1.txt" for entry in listing)

    assert Path(dummy_remote, "file1.txt").is_file()


def test_sync_async(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "in" / "file1.txt"
    dummy_local.parent.mkdir(parents=True)
    dummy_local.touch()

    dummy_remote = Path(tmp_path / "out").relative_to(Path.cwd())

    # Perform
    job = client.sync_async(str(dummy_local.parent), f"{remote}:{dummy_remote.as_posix()}")
    client.wait_for_jobs([job.jobid])

    final_status = client.job_status(jobid=job.jobid)
    final_joblist = client.job_list()

    # --- Assertions ---
    assert final_status.success

    assert job.jobid in final_joblist.jobids
    assert job.jobid in final_joblist.finishedIds

    listing = client.ls(f"{remote}:", dummy_remote.as_posix())
    assert any(entry.Name == "file1.txt" for entry in listing)

    assert Path(dummy_remote, "file1.txt").is_file()


def test_publiclink(_rclone_fixture: RcloneFixture, tmp_path: Path):
    client = _rclone_fixture.client
    remote = _rclone_fixture.remote_name

    dummy_local = tmp_path / "file1.txt"
    dummy_local.touch()

    dummy_remote = Path(tmp_path / "file1.txt").relative_to(Path.cwd())

    # Perform
    with pytest.raises(RcloneProcessException):
        client.publiclink(f"{remote}:", dummy_remote.as_posix())
