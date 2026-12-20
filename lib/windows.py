"""Windows runtime helpers the skills, hooks and statusline share: a program lookup that never takes the working
directory, Git Bash found that way, Windows PowerShell from System32, a bounded process-tree kill, process liveness, a file step, os.replace among them,
retried while another process holds the file open, a file's DACL copied onto another, and the drive that mounts a
volume.

A script reaches it through its resolved path, as chief_guard.py reaches shadows.py:
`sys.path.insert(0, str(Path(__file__).resolve().parents[N] / 'lib'))`, then `import windows`.
rtt.py and esp_session.py keep their own copies (see their module docstrings)."""
import contextlib
import os
import re
import shutil
import subprocess
import time
from pathlib import PureWindowsPath

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)   # taskkill from a process without a console opens none


def absolute(directory):
    """Has a drive and a root: '.', 'bin' or '\\bin' name a directory of the working directory or its drive."""
    path = PureWindowsPath(directory)
    return bool(path.drive and path.root)


def on_path(name, exts, path=None):
    """The program as Windows' PATH alone finds it: name plus the first of exts in each directory of path (a list;
    PATH's entries by default), else None. shutil.which and CreateProcess try the working directory, perhaps a
    contributor's checkout, first, as a relative entry would, so only absolute directories count; a quoted entry is
    the directory it quotes."""
    for directory in os.environ.get('PATH', '').split(os.pathsep) if path is None else path:
        directory = directory.strip('"')
        if not absolute(directory):
            continue
        for ext in exts:
            program = os.path.join(directory, name + ext)
            if os.path.isfile(program):
                return program
    return None


def bash():
    """'bash'; on Windows bash.exe from PATH alone, never System32's WSL launcher, else None."""
    if os.name != 'nt':
        return 'bash'
    system32 = os.path.normcase(os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32'))
    return on_path('bash', ['.exe'], [d for d in os.environ.get('PATH', '').split(os.pathsep)
                                      if os.path.normcase(os.path.normpath(d.strip('"'))) != system32])


def powershell():
    """Windows PowerShell from SystemRoot's System32 (never a powershell.exe the working directory or PATH puts first)
    on Windows, PowerShell 7's pwsh from PATH elsewhere; None when it is not there."""
    if os.name != 'nt':
        return shutil.which('pwsh')
    system_root = os.environ.get('SystemRoot', '')
    program = os.path.join(system_root, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    return program if absolute(system_root) and os.path.isfile(program) else None


def kill_tree(proc, timeout, total=False):
    """Kill the Popen proc and, on Windows, its descendants, which Popen.kill (TerminateProcess) leaves running,
    then wait up to timeout s for proc; its exit code, or None if it still runs. Windows runs taskkill /T /F from
    SystemRoot's System32, never a taskkill.exe the working directory holds, bounded by timeout s; a SystemRoot that
    is not absolute, or a taskkill that fails or hangs, still reaches proc.kill(). With total, the wait gets only
    what taskkill left of timeout. A proc that already exited is left alone: its pid could name another process's
    tree. Draining proc's pipes stays the caller's."""
    end = time.monotonic() + timeout
    if os.name == 'nt' and proc.poll() is None:
        system_root = os.environ.get('SystemRoot', '')
        if absolute(system_root):
            taskkill = os.path.join(system_root, 'System32', 'taskkill.exe')
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run([taskkill, '/T', '/F', '/PID', str(proc.pid)], capture_output=True, timeout=timeout,
                               creationflags=NO_WINDOW)
    proc.kill()
    try:
        return proc.wait(max(0, end - time.monotonic()) if total else timeout)
    except subprocess.TimeoutExpired:
        return None


def alive(pid):
    """Whether Windows still runs pid: False only when Windows names it gone, OpenProcess finding no such process or
    the process signalled as exited; True when it runs and when Windows cannot say (access denied, a failed wait), so
    a caller waiting for pid to go keeps waiting. os.kill(pid, 0) would terminate it here."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87   # ERROR_INVALID_PARAMETER: no process has pid
    try:
        return kernel32.WaitForSingleObject(handle, 0) != 0   # WAIT_OBJECT_0: it exited
    finally:
        kernel32.CloseHandle(handle)


def retry(step, tries=50):
    """step(); on Windows retried 20 ms apart, tries times in all, while another process (a reader, an indexer) has
    its file open, which refuses removing or replacing it there. The last PermissionError escapes, any other at once."""
    for _ in range(tries - 1 if os.name == 'nt' else 0):
        try:
            return step()
        except PermissionError:
            time.sleep(0.02)
    return step()


def volume_mount(volume):
    """The drive root (`D:\\`) that mounts the volume `\\\\?\\Volume{guid}\\`, by GetVolumePathNamesForVolumeNameW;
    None when no drive letter does (a folder mount point resolves back to the volume), Windows cannot say, or this is
    not Windows."""
    if os.name != 'nt':
        return None
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    size, chars = wintypes.DWORD(0), 1024
    for _ in range(2):
        names = ctypes.create_unicode_buffer(chars)
        if kernel32.GetVolumePathNamesForVolumeNameW(volume, names, chars, ctypes.byref(size)):
            return next((m for m in names[:size.value].split('\0') if re.fullmatch(r'[A-Za-z]:\\', m)), None)
        if ctypes.get_last_error() != 234:  # ERROR_MORE_DATA: size holds what it needs
            return None
        chars = size.value
    return None


def replace(src, dst, tries=50):
    """os.replace, retried as retry() does while another process has dst open. The last PermissionError escapes with
    dst untouched."""
    return retry(lambda: os.replace(src, dst), tries)


def copy_dacl(src, dst):
    """src's DACL onto dst by Get/SetNamedSecurityInfoW, protected from inheritance when src's is; a file os.replace
    moves keeps its own descriptor, so a sibling replacing src would otherwise publish the DACL its directory gives it.
    A src with no DACL (a NULL one, or a volume without ACLs) leaves dst as it is; a failure raises OSError. Windows
    only."""
    import ctypes
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    out = ctypes.POINTER(ctypes.c_void_p)
    advapi32.GetNamedSecurityInfoW.argtypes = (wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, out, out, out, out, out)
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetSecurityDescriptorControl.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
                                                      ctypes.POINTER(wintypes.DWORD))
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = (wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
                                               ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    file_object, dacl_information = 1, 0x4   # SE_FILE_OBJECT, DACL_SECURITY_INFORMATION
    dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    error = advapi32.GetNamedSecurityInfoW(str(src), file_object, dacl_information, None, None, ctypes.byref(dacl),
                                           None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        if not dacl.value:
            return
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        # SE_DACL_PROTECTED: PROTECTED_DACL_SECURITY_INFORMATION, else UNPROTECTED_, taking the directory's inheritance
        protection = 0x80000000 if control.value & 0x1000 else 0x20000000
        error = advapi32.SetNamedSecurityInfoW(str(dst), file_object, dacl_information | protection, None, None, dacl,
                                               None)
        if error:
            raise ctypes.WinError(error)
    finally:
        kernel32.LocalFree(descriptor)
