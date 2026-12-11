#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Schedule file deletions for next reboot via PendingFileRenameOperations.

Requires admin rights. Windows performs the actual delete during the next
Session Manager phase (before logon). This is an EXPLICITLY AUTHORIZED deferred
deletion, not a Recycle-Bin bypass: it is IRREVERSIBLE, needs admin rights, and
prints an audit line with a timestamp for every scheduled path.
"""
import argparse
import ctypes
import datetime
import os
import sys

try:
    import winreg
except ImportError:
    winreg = None

REG_PATH = r"SYSTEM\CurrentControlSet\Control\Session Manager"
REG_VALUE = "PendingFileRenameOperations"
IRREVERSIBLE_NOTICE = (
    "IRREVERSIBLE: deferred deletions do NOT go to the Recycle Bin. Only "
    "schedule system-managed junk that Windows recreates by itself."
)


def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin()
    except Exception:
        return False


def list_pending():
    if winreg is None:
        return []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_PATH, 0, winreg.KEY_READ) as key:
            data, _ = winreg.QueryValueEx(key, REG_VALUE)
            if not data:
                return []
            return [data[i] for i in range(0, len(data), 2)]
    except FileNotFoundError:
        return []
    except OSError as e:
        print("[WARN] cannot read pending list: %s" % e, file=sys.stderr)
        return []


def schedule_deletes(paths):
    """Append paths to PendingFileRenameOperations as delete operations."""
    if winreg is None:
        return False, "winreg not available"
    if not is_admin():
        return False, "admin rights required"

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_PATH, 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                existing, _ = winreg.QueryValueEx(key, REG_VALUE)
                existing = list(existing) if existing else []
            except FileNotFoundError:
                existing = []

            new_pairs = []
            for p in paths:
                src = os.path.abspath(p)
                if not os.path.exists(src):
                    return False, "not found: %s" % src
                new_pairs.append("\\??\\" + src)
                new_pairs.append("")
            winreg.SetValueEx(key, REG_VALUE, 0, winreg.REG_MULTI_SZ,
                              existing + new_pairs)
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for p in paths:
                print("[AUDIT] %s scheduled for deferred delete: %s" % (stamp, p))
            return True, None
    except OSError as e:
        return False, str(e)


def main():
    parser = argparse.ArgumentParser(
        description="Schedule paths for deletion at next reboot (IRREVERSIBLE)")
    parser.add_argument("paths", nargs="*", help="files or directories to schedule")
    parser.add_argument("--confirm", action="store_true",
                        help="actually schedule; default is dry-run")
    parser.add_argument("--list", action="store_true",
                        help="list currently pending operations")
    args = parser.parse_args()

    if args.list:
        pending = list_pending()
        if pending:
            print("Pending operations (%d):" % len(pending))
            for p in pending:
                print("  %s" % p)
        else:
            print("No pending operations.")
        return

    if not args.paths:
        parser.print_help()
        return

    print(IRREVERSIBLE_NOTICE)
    if not is_admin():
        print("[FAIL] admin rights required for PendingFileRenameOperations")
        sys.exit(1)

    total = 0
    for p in args.paths:
        sz = 0
        if os.path.isfile(p):
            try:
                sz = os.path.getsize(p)
            except OSError:
                pass
        elif os.path.isdir(p):
            for _dp, _dn, fns in os.walk(p):
                for fn in fns:
                    try:
                        sz += os.path.getsize(os.path.join(_dp, fn))
                    except OSError:
                        pass
        total += sz
        print("[PLAN] %s: %.2f MB -> deferred delete" % (p, sz / 1024 ** 2))

    print("\nTotal planned: %.2f MB" % (total / 1024 ** 2))
    if not args.confirm:
        print("\nDRY-RUN: use --confirm to schedule for next reboot.")
        return

    ok, err = schedule_deletes(args.paths)
    if ok:
        print("[SCHEDULED] %d item(s) for deletion at next reboot." % len(args.paths))
    else:
        print("[FAIL] %s" % err)
        sys.exit(1)


if __name__ == "__main__":
    main()
