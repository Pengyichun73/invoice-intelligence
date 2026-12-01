"""同一开发栈只能有一个有限控制器，失联后必须先显式恢复。"""

import ctypes
import json
import os
import secrets
from contextlib import contextmanager


def pid_alive(pid):
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextmanager
def exclusive_run(path, folder, *, alive=pid_alive):
    path.parent.mkdir(parents=True, exist_ok=True)
    nonce = secrets.token_hex(16)
    try:
        stream = path.open("x", encoding="utf-8")
    except FileExistsError:
        prior = json.loads(path.read_text(encoding="utf-8"))
        if alive(prior["pid"]):
            raise RuntimeError("AcceptanceControllerAlreadyRunning") from None
        raise RuntimeError("PreviousAcceptanceRequiresExplicitRestore") from None
    with stream:
        json.dump({"pid": os.getpid(), "folder": str(folder), "nonce": nonce}, stream)
    ownership = {"retain": False}
    try:
        yield ownership
    finally:
        if (
            not ownership["retain"]
            and path.exists()
            and json.loads(path.read_text(encoding="utf-8")).get("nonce") == nonce
        ):
            path.unlink()
