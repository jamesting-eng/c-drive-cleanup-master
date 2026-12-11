#!/usr/bin/env python3
"""Diagnose and (optionally) fix the root cause of test-temp junk on C:.

WHY THIS EXISTS
  A C: drive can refill with 10-20 GB of Vitest/Playwright/Chromium temp
  directories even after a cleanup, because those tools write to os.tmpdir(),
  which on Windows resolves to the user-level TEMP/TMP environment variables.
  If TEMP/TMP point to C:\\Users\\<user>\\AppData\\Local\\Temp, every test run
  silently refills C:. Cleaning without fixing the root cause is temporary.

WHAT IT CHECKS
  1. User-level TEMP / TMP (persisted in HKCU\\Environment).
  2. Machine-level TEMP / TMP (informational only - never modified).
  3. Effective os.tmpdir() in the CURRENT process.
  4. Whether a target directory exists on the destination drive.

SAFETY / DISCIPLINE
  - Read-only by default. Use --confirm to persist the user-level change.
  - Only USER scope is modified. Machine scope (C:\\WINDOWS\\TEMP) is left alone.
  - Script body is pure ASCII (dual-publish rule: one script, two locales).
  - No deletion, no recursion, no registry hacks beyond the documented env API.
  - Existing processes keep their old environment; only NEW processes pick up
    the change. Callers must be told this explicitly.

USAGE
  python -S scripts/tmp_env_root_cause.py                      # diagnose only
  python -S scripts/tmp_env_root_cause.py --target D:\\WorkBuddy\\_tmp
  python -S scripts/tmp_env_root_cause.py --target D:\\WorkBuddy\\_tmp --confirm
"""
import argparse
import json
import os
import sys
import tempfile


def user_env(name):
    """Read a persisted user-level environment variable."""
    try:
        return os.environ.get(name)  # fallback if ctypes path unavailable
    except Exception:
        return None


def get_persisted_user(name):
    """Read the persisted (registry-backed) user env var.

    Uses the stdlib winreg module - ctypes RegOpenKeyExW with hand-written
    argtypes proved fragile (silent fallback to a STALE os.environ value made
    the tool report the WRONG root cause on a machine already fixed).
    Returns (raw value from HKCU\\Environment, precise=True/False).
    """
    if sys.platform != "win32":
        return os.environ.get(name), False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return value, True
    except Exception:
        return os.environ.get(name), False


def set_persisted_user(name, value):
    """Persist a user-level env var via Win32 RegSetValueExW.

    Returns (ok, detail). Only HKCU\\Environment is touched. Broadcast of
    WM_SETTINGCHANGE is best-effort; new processes are the guaranteed path.
    """
    if sys.platform != "win32":
        return False, "not-windows"
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.windll.advapi32
        advapi32.RegOpenKeyExW.argtypes = [
            wintypes.HKEY,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HKEY),
        ]
        advapi32.RegOpenKeyExW.restype = wintypes.LONG
        key = wintypes.HKEY()
        rc = advapi32.RegOpenKeyExW(
            ctypes.c_void_p(0xFFFFFFFF),
            "Environment",
            0,
            0x00020006,  # KEY_SET_VALUE | KEY_QUERY_VALUE
            ctypes.byref(key),
        )
        if rc != 0:
            return False, "reg_open_failed_rc_%d" % rc
        try:
            data = value.encode("utf-16le") + b"\x00\x00"
            rc2 = advapi32.RegSetValueExW(
                key,
                name,
                0,
                1,  # REG_SZ
                data,
                len(data),
            )
            if rc2 != 0:
                return False, "reg_set_failed_rc_%d" % rc2
        finally:
            ctypes.windll.advapi32.RegCloseKey(key)
        # Best-effort broadcast so newly launched apps see it sooner.
        try:
            user32 = ctypes.windll.user32
            user32.SendMessageTimeoutW(
                0xFFFF,  # HWND_BROADCAST
                0x001A,  # WM_SETTINGCHANGE
                0,
                ctypes.c_wchar_p("Environment"),
                0x0002,  # SMTO_ABORTIFHUNG
                3000,
                None,
            )
        except Exception:
            pass
        return True, "ok"
    except Exception as exc:
        return False, "exception_%s" % type(exc).__name__


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--target",
        help="Destination root, e.g. D:\\WorkBuddy\\_tmp (subdirs TEMP/TMP created)",
    )
    ap.add_argument(
        "--confirm",
        action="store_true",
        help="Actually persist user-level TEMP/TMP. Default is dry-run.",
    )
    args = ap.parse_args()

    u_temp, precise_temp = get_persisted_user("TEMP")
    u_tmp, precise_tmp = get_persisted_user("TMP")
    m_temp = os.environ.get("SystemRoot", "C:\\Windows") + "\\TEMP"
    eff = tempfile.gettempdir()

    def on_c(path):
        return bool(path) and path.lower().startswith("c:")

    persisted_on_c = on_c(u_temp) or on_c(u_tmp)
    effective_on_c = on_c(eff)
    result = {
        "user_TEMP": u_temp,
        "user_TMP": u_tmp,
        "registry_read_precise": bool(precise_temp and precise_tmp),
        "machine_TEMP_informational": m_temp,
        "effective_os_tmpdir_current_process": eff,
        "root_cause_detected": persisted_on_c,
        "stale_current_process": (not persisted_on_c) and effective_on_c,
        "status": (
            "PERSISTED_ON_C_NEEDS_FIX"
            if persisted_on_c
            else ("FIXED_BUT_CURRENT_PROCESS_STALE" if effective_on_c else "HEALTHY")
        ),
        "note": (
            "Test tools (Vitest/Playwright/Chromium) write to os.tmpdir(); "
            "if that resolves under C:, every test run refills C: after cleanup. "
            "A FIXED_BUT_CURRENT_PROCESS_STALE result means the persisted env is "
            "already on another drive but this process inherited the old value - "
            "new processes will use the fixed path; restart the long-running one."
        ),
    }

    if args.target:
        dst_root = os.path.abspath(args.target)
        t_dir = os.path.join(dst_root, "TEMP")
        p_dir = os.path.join(dst_root, "TMP")
        result["plan"] = {
            "mode": "apply" if args.confirm else "dry-run",
            "scope": "USER only (HKCU\\Environment); machine scope untouched",
            "TEMP": t_dir,
            "TMP": p_dir,
            "target_on_C": on_c(dst_root),
        }
        if on_c(dst_root):
            result["plan"]["error"] = "target must NOT be on C:"
        elif args.confirm:
            os.makedirs(t_dir, exist_ok=True)
            os.makedirs(p_dir, exist_ok=True)
            ok1, d1 = set_persisted_user("TEMP", t_dir)
            ok2, d2 = set_persisted_user("TMP", p_dir)
            result["applied"] = {
                "TEMP": {"ok": ok1, "detail": d1},
                "TMP": {"ok": ok2, "detail": d2},
                "current_process_unchanged": True,
                "warning": (
                    "Already-running processes keep the old environment. "
                    "Only NEW processes pick up the change."
                ),
            }
        else:
            result["plan"]["would_create"] = [t_dir, p_dir]

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
