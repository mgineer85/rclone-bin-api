import atexit
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx2
import psutil

from . import BINARY_PATH
from .dto import AsyncJobResponse, ConfigListremotes, CoreStats, CoreVersion, JobList, JobStatus, LsJsonEntry, PubliclinkResponse
from .exceptions import RcloneConnectionException, RcloneProcessException, RclonePublicLinkNotSupportedException

logger = logging.getLogger(name="rclone_api")

# set in the environment of started rclone processes, to identify processes left over if the owner was killed.
OWNER_PID_ENV = "RCLONE_BIN_API_OWNER_PID"


class RcloneApi:
    def __init__(
        self,
        bind="127.0.0.1:5572",  # always bind to a local address by default because we have auth disabled for convenience
        bind_gui="127.0.0.1:5573",  # bind to IPv4 127.0.0.1 until https://github.com/rclone/rclone-web/issues/71 is resolved
        log_file: Path | None = None,
        log_level: Literal["DEBUG", "INFO", "NOTICE", "ERROR"] = "NOTICE",
        transfers: int = 4,
        checkers: int = 4,
        enable_webui: bool = False,
        bwlimit: str | None = None,
        config_file: Path | None = None,
    ):
        self.__bind_addr = bind
        self.__bind_addr_gui = bind_gui
        self.__log_file = log_file
        self.__log_level = log_level
        self.__transfers = transfers
        self.__checkers = checkers
        self.__enable_webui = enable_webui
        self.__bwlimit = bwlimit
        self.__config_file = config_file

        self.__connect_addr = f"http://{self.__bind_addr}"
        self.__process = None
        self.__rclone_bin = BINARY_PATH
        self.__startstop_lock = threading.Lock()

        atexit.register(self.stop)

    # -------------------------
    # Lifecycle
    # -------------------------
    def start(self, startup_timeout: float | None = 5):
        with self.__startstop_lock:
            if self.__process:
                logger.info("RcloneApi already started a rclone instance - skipping.")
                return

            self._ensure_address_available()

            if self.__log_file:
                logger.debug(f"rclone logging to file {self.__log_file}, setting log level {self.__log_level}")
                self.__log_file.parent.mkdir(parents=True, exist_ok=True)

            # since rclone 1.74.0 a new built-in webgui is avail.
            # start using gui to enable the gui, otherwise only rcd which just exposes the api
            if self.__enable_webui:
                logger.debug("Starting Rclone with gui enabled")
                gui_link = f"http://{self.__bind_addr_gui.rstrip('/')}/login?url="
                api_link = f"http://{self.__bind_addr}"
                logger.info(f"Access Rclone using the following link {gui_link}{quote(api_link, '')}")
                rc_cmd = "gui"
                rc_cmd_args = [
                    f"--addr={self.__bind_addr_gui}",  # gui options
                    "--no-auth",
                    "--no-open-browser",
                    # "--user=rclone",
                    # "--pass=123",
                    f"--api-addr={self.__bind_addr}",  # rcd options
                    "--rc-no-auth",  # rcd server option
                    "--rc-allow-origin=*",
                ]
            else:
                logger.debug("Starting Rclone with remote command daemon (api only, no gui)")
                rc_cmd = "rcd"
                rc_cmd_args = [
                    "--rc-no-auth",  # only "safe" if bound to localhost
                    f"--rc-addr={self.__bind_addr}",
                ]

            self.__process = subprocess.Popen(
                [
                    str(self.__rclone_bin),
                    rc_cmd,
                    *rc_cmd_args,
                    *([f"--config={self.__config_file}"] if self.__config_file else []),
                    *([f"--log-file={self.__log_file}"] if self.__log_file else []),
                    f"--log-level={self.__log_level}",
                    # The server needs to accept at least transfers+checkers connections, otherwise sync might fail!
                    # The connections could be limited, but it could cause deadlocks, so it's preferred to change transfers/checkers only
                    f"--transfers={self.__transfers}",
                    f"--checkers={self.__checkers}",
                    *([f"--bwlimit={self.__bwlimit}"] if self.__bwlimit else []),
                ],
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,  # for _cleanup
                env=os.environ | {OWNER_PID_ENV: str(os.getpid())},
            )

            logger.info(f"rclone started, cmd={' '.join(self.__process.args)}")  # type: ignore

            # during dev you might want to start on cli separately:
            # rclone rcd --rc-no-auth --rc-addr=localhost:5572 --rc-web-gui --transfers=4 --checkers=4 --bwlimit=5K

        if startup_timeout:
            self.wait_until_operational(startup_timeout)
            logger.info("rclone is operational now")

    def wait_until_operational(self, timeout: float = 5) -> None:
        with self.__startstop_lock:
            if not self.__process:
                logger.error("cannot wait for rclone being operational while not started before")
                return

            deadline = time.time() + timeout

            while time.time() < deadline:
                # If rclone died immediately, capture stderr and raise
                ret = self.__process.poll()
                if ret is not None:
                    stderr = self.__process.stderr.read()  # type: ignore
                    raise RuntimeError(f"rclone failed to start (exit={ret}): {stderr.strip()}")

                # ensure the started process answers and not another instance listening on the same address
                if self._get_listening_pid() == self.__process.pid:
                    return

                time.sleep(0.1)

            raise RuntimeError(f"rclone did not become operational after {timeout}s")

    def stop(self):
        with self.__startstop_lock:
            if self.__process:
                self.__process.terminate()
                self.__process.wait(timeout=5)

                self.__process = None

    # -------------------------
    # Internal helper
    # -------------------------

    def _get_listening_pid(self) -> int | None:
        """PID of the rclone instance answering on the address, None if there is no rclone listening."""
        try:
            return int(self._post("core/pid", timeout=2)["pid"])
        except Exception:
            return None

    def _ensure_address_available(self) -> None:
        """Terminate an orphaned rclone started by this package before, raise if the address is used by any other rclone."""
        pid = self._get_listening_pid()
        if pid is None:
            return

        if not self._is_orphaned(pid):
            raise RuntimeError(f"cannot start rclone, address {self.__bind_addr} is already in use by another rclone instance (pid={pid})")

        logger.warning(f"terminating orphaned rclone (pid={pid}), the application that started it did not stop it properly")
        try:
            process = psutil.Process(pid)
            process.terminate()
            try:
                process.wait(timeout=5)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        except psutil.NoSuchProcess:
            pass  # ended meanwhile
        except psutil.Error as exc:
            raise RuntimeError(f"cannot start rclone, failed to terminate orphaned rclone (pid={pid}): {exc}") from exc

    @staticmethod
    def _is_orphaned(pid: int) -> bool:
        """True only if the rclone process was started by this package and the process that started it does not exist any more."""
        try:
            process = psutil.Process(pid)
            owner_pid = int(process.environ()[OWNER_PID_ENV])
        except (psutil.Error, KeyError, ValueError):
            return False  # not started by this package or cannot be determined

        try:
            # if the owner is younger than rclone, the PID was reused by an unrelated process.
            return psutil.Process(owner_pid).create_time() > process.create_time()
        except psutil.NoSuchProcess:
            return True
        except psutil.Error:
            return False

    @staticmethod
    def _valid_fs_remote(fs: str, remote: str):
        # Remote backend: fs ends with ":" → remote must NOT be absolute

        assert not (fs.endswith(":") and Path(remote).is_absolute()), f"remote must be relative when fs is a remote: {fs=} {remote=}"

        # Local backend: fs does NOT end with ":" → remote must be absolute
        assert not (not fs.endswith(":") and not Path(fs).is_absolute()), f"fs must be absolute when remote is a local path: {fs=} {remote=}"

    def _post(self, endpoint: str, data: dict[str, Any] | None = None, timeout: float = 90):
        try:
            res = httpx2.request(
                url=f"{self.__connect_addr}/{endpoint}",
                json=data or {},
                headers={"Content-Type": "application/json"},
                method="POST",
                timeout=httpx2.Timeout(timeout),
            )
            res.raise_for_status()
            response_json = res.json()

        except httpx2.HTTPStatusError as exc:  # non 200 HTTP codes
            raise RcloneProcessException(error=exc.response.text, input=data, status=exc.response.status_code, path=endpoint) from exc
        except TimeoutError as exc:
            raise RcloneConnectionException(f"Operation timed out after {timeout}s. To copy large files consider using _async methods.") from exc
        except Exception as exc:  # all other errors
            raise RcloneConnectionException(f"Issue connecting to rclone RC server, error: {exc}") from exc
        else:
            return response_json

    def _noopauth(self, input: dict):
        return self._post("rc/noopauth", input)

    def wait_for_jobs(self, job_ids: list[int]):
        _job_ids = set(job_ids)

        while self.__process:  # only wait if there is a process running
            running = set(self.job_list().runningIds)
            if _job_ids.isdisjoint(running):
                return

            time.sleep(0.05)

    # -------------------------
    # Operations
    # -------------------------

    def deletefile(self, fs: str, remote: str) -> None:
        self._valid_fs_remote(fs, remote)
        self._post("operations/deletefile", {"fs": fs, "remote": remote})

    def copyfile(self, src_fs: str, src_remote: str, dst_fs: str, dst_remote: str) -> None:
        self._valid_fs_remote(src_fs, src_remote)
        self._valid_fs_remote(dst_fs, dst_remote)
        self._post("operations/copyfile", {"srcFs": src_fs, "srcRemote": src_remote, "dstFs": dst_fs, "dstRemote": dst_remote})

    def copyfile_async(self, src_fs: str, src_remote: str, dst_fs: str, dst_remote: str) -> AsyncJobResponse:
        self._valid_fs_remote(src_fs, src_remote)
        self._valid_fs_remote(dst_fs, dst_remote)
        result = self._post(
            "operations/copyfile", {"_async": True, "srcFs": src_fs, "srcRemote": src_remote, "dstFs": dst_fs, "dstRemote": dst_remote}
        )
        return AsyncJobResponse.from_dict(result)

    def copy(self, src_fs: str, dst_fs: str, create_empty_src_dirs: bool = False) -> None:
        self._post("sync/copy", {"srcFs": src_fs, "dstFs": dst_fs, "createEmptySrcDirs": create_empty_src_dirs})

    def copy_async(self, src_fs: str, dst_fs: str, create_empty_src_dirs: bool = False) -> AsyncJobResponse:
        result = self._post("sync/copy", {"_async": True, "srcFs": src_fs, "dstFs": dst_fs, "createEmptySrcDirs": create_empty_src_dirs})
        return AsyncJobResponse.from_dict(result)

    def sync(self, src_fs: str, dst_fs: str, create_empty_src_dirs: bool = False) -> None:
        self._post("sync/sync", {"srcFs": src_fs, "dstFs": dst_fs, "createEmptySrcDirs": create_empty_src_dirs})

    def sync_async(self, src_fs: str, dst_fs: str, create_empty_src_dirs: bool = False) -> AsyncJobResponse:
        result = self._post("sync/sync", {"_async": True, "srcFs": src_fs, "dstFs": dst_fs, "createEmptySrcDirs": create_empty_src_dirs})
        return AsyncJobResponse.from_dict(result)

    def publiclink(self, fs: str, remote: str, unlink: bool = False, expire: str | None = None) -> PubliclinkResponse:
        self._valid_fs_remote(fs, remote)
        result = self._post("operations/publiclink", {"fs": fs, "remote": remote, "unlink": unlink, **({"expire": expire} if expire else {})})

        try:
            publiclink = PubliclinkResponse.from_dict(result)
        except KeyError:
            raise RclonePublicLinkNotSupportedException(
                f"public link generation failed for remote {fs}{remote}. Maybe the remote doesn't support links."
            ) from None
        else:
            return publiclink

    def ls(self, fs: str, remote: str) -> list[LsJsonEntry]:
        self._valid_fs_remote(fs, remote)
        response: dict = self._post("operations/list", {"fs": fs, "remote": remote})
        ls: list[dict] = response["list"]
        return [LsJsonEntry.from_dict(x) for x in ls]

    # -------------------------
    # Utilities
    # -------------------------
    def job_status(self, jobid: int) -> JobStatus:
        return JobStatus.from_dict(self._post("job/status", {"jobid": jobid}))

    def job_list(self) -> JobList:
        return JobList.from_dict(self._post("job/list"))

    # def abort_job(self, jobid: int) -> None:
    #     self._post("job/stop", {"jobid": jobid})

    # def abort_jobgroup(self, group: str) -> None:
    #     self._post("job/stopgroup", {"group": group})

    def core_stats(self) -> CoreStats:
        return CoreStats.from_dict(self._post("core/stats"))

    def version(self) -> CoreVersion:
        return CoreVersion.from_dict(self._post("core/version"))

    def config_create(self, name: str, type: str, parameters: dict[str, Any]) -> None:
        return self._post("config/create", {"name": name, "type": type, "parameters": parameters})

    def config_delete(self, name: str) -> None:
        return self._post("config/delete", {"name": name})

    def config_listremotes(self) -> ConfigListremotes:
        return ConfigListremotes.from_dict(self._post("config/listremotes"))

    def operational(self) -> bool:
        chk_input = {"op": True}
        try:
            return self._noopauth(chk_input) == chk_input
        except Exception:
            return False
