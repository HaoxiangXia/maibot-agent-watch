"""仅在系统允许绑定 Unix Socket 时运行实际 IPC 测试。"""

from pathlib import Path

import errno
import socket
import tempfile

import pytest


@pytest.fixture(scope="session")
def unix_socket_available() -> None:
    with tempfile.TemporaryDirectory(prefix="aw-") as directory:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(Path(directory) / "s"))
        except OSError as exc:
            if exc.errno in {errno.EPERM, errno.EACCES}:
                pytest.skip("当前沙盒禁止绑定 Unix Socket")
            raise
