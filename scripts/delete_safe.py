"""Delete allowlisted junk via the Windows Recycle Bin (recoverable).

Every confirmed deletion goes through SHFileOperationW(FOF_ALLOWUNDO) from
delete_to_recyclebin.py. Nothing is permanently deleted here. A locked item is
REPORTED, never silently permanently deleted and never silently queued for
reboot; deferred deletion requires an explicit --allow-reboot-queue flag and
is announced as IRREVERSIBLE.

When the number of targets reaches the host bulk-delete approval threshold,
the script stops and asks the user to raise that limit or to split the batch.
For a large systematic cleanup, the user may authorize exactly one run with
--allow-bulk-once: this overrides the threshold for THIS run only, is announced
in the output, and changes NO global setting. There is no silent bypass via
`python -S` or by disabling deletion protection.
"""
import os
import sys
import json
import argparse

from _cli_utils import friendly_error, bulk_threshold
from delete_to_recyclebin import move_to_recycle_bin

# ---- Allowlist (safe to delete). Everything else is rejected. ----
SAFE_DIR_PREFIXES = [
    r"c:\windows\temp",
    r"c:\windows\panther",
    r"c:\windows\logs",
    r"c:\windows\softwaredistribution\download",
    r"c:\windows\system32\codecache",
    r"c:\programdata\microsoft\windows\wer",
    # Delivery Optimization cache (DoSvc, NetworkService-owned, re-downloadable)
    r"c:\windows\serviceprofiles\networkservice\appdata\local\microsoft\windows\deliveryoptimization\cache",
]
JUNK_EXT = (".dmp", ".tmp", ".log")


def norm(p):
    return os.path.abspath(p).lower().replace("/", "\\")


PER_USER_SUBS = [
    "appdata\\local\\temp",
    "appdata\\local\\microsoft\\edge\\user data\\default\\cache",
    "appdata\\local\\microsoft\\edge\\user data\\default\\code cache",
    "appdata\\local\\pip\\cache",
]


def is_allowed(path):
    n = norm(path)
    for pre in SAFE_DIR_PREFIXES:
        if n == pre or n.startswith(pre + "\\"):
            return True
    if n.startswith("c:\\users\\"):
        rest = n[len("c:\\users\\"):]
        if "\\" in rest:
            _user, tail = rest.split("\\", 1)
            for sub in PER_USER_SUBS:
                if tail == sub or tail.startswith(sub + "\\"):
                    return True
    if n.startswith("c:\\programdata\\") and "qqpcmgr" not in n:
        if os.path.isfile(path) and n.endswith(JUNK_EXT):
            return True
    return False


def schedule_reboot_delete(path):
    """Queue delete-at-reboot, only when explicitly authorized by the caller."""
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager",
            0, winreg.KEY_READ | winreg.KEY_WRITE)
        try:
            cur, _ = winreg.QueryValueEx(key, "PendingFileRenameOperations")
            if isinstance(cur, str):
                cur = [cur]
        except FileNotFoundError:
            cur = []
        src = "\\??\\" + os.path.abspath(path)
        cur = list(cur) + [src, ""]
        winreg.SetValueEx(key, "PendingFileRenameOperations", 0,
                          winreg.REG_MULTI_SZ, cur)
        winreg.CloseKey(key)
        return True
    except Exception:
        return False


def delete_one(path, confirm, allow_reboot_queue=False):
    if not is_allowed(path):
        return (path, "SKIPPED", "not in allowlist",
                "This path is not on the safety allowlist, so it was not "
                "touched. Add it explicitly after manual review.")
    if not os.path.exists(path) and not os.path.islink(path):
        return (path, "SKIPPED", "not found", "Already gone. Nothing to do.")
    if not confirm:
        return (path, "DRYRUN", "would recycle",
                "Dry-run only. Re-run with --confirm after you review this report.")
    ok, err = move_to_recycle_bin(path)
    if ok:
        return (path, "RECYCLED", "", "")
    hint = friendly_error(OSError(err)) if (err or "").isdigit() else (err or "")
    if allow_reboot_queue and schedule_reboot_delete(path):
        return (path, "QUEUED_REBOOT", str(err or ""),
                hint + " IRREVERSIBLE: queued for deletion at next reboot; "
                       "this does NOT go to the Recycle Bin.")
    return (path, "LOCKED", str(err or ""),
            hint + " Not deleted and NOT silently queued. Quit the owning "
                   "app or handle it manually; only opt into reboot deletion "
                   "with --allow-reboot-queue after explicit approval.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", required=True, help="JSON file with paths")
    ap.add_argument("--confirm", action="store_true", help="actually recycle (default dry-run)")
    ap.add_argument("--allow-reboot-queue", action="store_true",
                    help="explicitly allow deferred reboot deletion for locked items (IRREVERSIBLE)")
    ap.add_argument("--allow-bulk-once", action="store_true",
                    help="authorize ONE run above the bulk threshold; changes no global setting")
    ap.add_argument("--bulk-threshold", type=int, default=None,
                    help="bulk warning/pause threshold (default: env CDRIVE_BULK_THRESHOLD or 500)")
    args = ap.parse_args()
    th = bulk_threshold(args.bulk_threshold)

    with open(args.targets, "r", encoding="utf-8") as f:
        data = json.load(f)
    paths = data.get("paths", [])

    bulk_notice = ""
    bulk_blocked = False
    if len(paths) >= th:
        if args.allow_bulk_once:
            bulk_notice = (
                "AUTHORIZED ONCE: %d targets >= %d. Bulk threshold overridden "
                "for THIS run only; no global setting changed." % (len(paths), th))
        else:
            bulk_blocked = True
            bulk_notice = (
                "BULK DELETE APPROVAL: %d targets >= %d. Raise the 'bulk delete "
                "approval' limit in Settings > Security Center, split the batch, "
                "or authorize ONE run with --allow-bulk-once. No silent bypass."
                % (len(paths), th))
        print(bulk_notice)

    if bulk_blocked and args.confirm:
        print("STOP: bulk threshold reached and --allow-bulk-once was not given. "
              "Nothing deleted.")
        print(json.dumps({"confirm": True, "total": 0, "deleted": 0,
                          "bulk_blocked": True, "bulk_notice": bulk_notice},
                         ensure_ascii=False))
        return 2

    results = [delete_one(p, args.confirm, args.allow_reboot_queue) for p in paths]
    recycled = sum(1 for r in results if r[1] == "RECYCLED")
    queued = sum(1 for r in results if r[1] == "QUEUED_REBOOT")
    skipped = sum(1 for r in results if r[1] in ("SKIPPED", "LOCKED"))
    print(json.dumps({
        "confirm": args.confirm,
        "total": len(results),
        "recycled": recycled,
        "queued_reboot": queued,
        "skipped_or_locked": skipped,
        "bulk_notice": bulk_notice,
        "details": [{"path": r[0], "status": r[1], "info": r[2],
                     "hint": r[3]} for r in results],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
