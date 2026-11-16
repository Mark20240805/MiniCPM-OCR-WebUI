#!/usr/bin/env python3
"""启动器看门狗:launcher 进程一旦消失(关窗/被杀/崩溃),立即清掉全部子服务。

用法: python watchdog.py <launcher_pid> <child_pid...>
独立于 launcher 存活,完成任务后自行退出;最长值守 24 小时兜底。
"""

import ctypes
import subprocess
import sys
import time

SYNCHRONIZE = 0x00100000
WAIT_TIMEOUT = 0x00000102
MAX_WATCH_SECONDS = 24 * 3600
POLL_SECONDS = 1.0

k32 = ctypes.windll.kernel32


def alive(pid: int) -> bool:
    h = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not h:
        return False  # 打不开=已退出(或无权限,包内进程不存在该情况)
    try:
        return k32.WaitForSingleObject(h, 0) == WAIT_TIMEOUT
    finally:
        k32.CloseHandle(h)


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 1:
        return 2
    launcher_pid = int(args[0])
    children = [int(p) for p in args[1:] if p.isdigit()]
    deadline = time.time() + MAX_WATCH_SECONDS
    while time.time() < deadline:
        if not alive(launcher_pid):
            # launcher 已死:清掉所有子服务(连带各自的子进程)
            for pid in children:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                               capture_output=True, creationflags=0x08000000)
            return 0
        # launcher 还活着但子服务已经全部退出(正常关闭中)→ 不必再守着
        if children and all(not alive(p) for p in children):
            return 0
        time.sleep(POLL_SECONDS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
