"""List and delete VSS shadow copies through the platform-supported interface.

Shadow copies are RESTORE POINTS. Deleting one is IRREVERSIBLE and does NOT go
to the Recycle Bin. Each deletion must be reviewed and explicitly authorized.

This script never bypasses platform policy:
  * inventory uses the read-only `vssadmin list shadows` command;
  * deletion uses the standard `vssadmin delete shadows /shadow=<ID>` command;
  * if the platform blocks the delete subcommand, the script reports BLOCKED
    and stops -- it does NOT fall back to WMI/CIM or to a nested shell;
  * if the shadow count reaches the host bulk-delete approval threshold, the
    script stops and offers two explicit choices: split the batch, or pass
    --allow-bulk-once for a single authorized run. That bypass is recorded,
    affects only this run, and never changes the user's global settings.

Usage:
    python scripts/delete_shadows.py                   # read-only list
    python scripts/delete_shadows.py --confirm         # delete each listed shadow
    python scripts/delete_shadows.py --confirm --id <ID>   # delete only one ID
"""
import argparse
import json
import re
import subprocess
import sys

from _cli_utils import bulk_threshold
IRREVERSIBLE_NOTICE = (
    "IRREVERSIBLE: a deleted shadow copy is a lost restore point. It does NOT "
    "go to the Recycle Bin. Delete only what you have reviewed and approved."
)
BLOCKED_NOTICE = (
    "BLOCKED by platform policy. This skill will not silently bypass it with "
    "CIM/WMI or a nested shell. Raise the bulk-delete approval limit in "
    "Settings > Security Center, delete manually in an allowed terminal, or "
    "re-run with --allow-bulk-once for ONE explicitly authorized run."
)
BULK_NOTICE = (
    "%d shadows >= threshold %d. Default: split the batch, or raise 'bulk "
    "delete approval' in Settings > Security Center. For a large systematic "
    "cleanup, re-run with --allow-bulk-once: a single, explicitly authorized "
    "run that changes NO global setting. No hidden bypass is attempted."
)


def _run(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except OSError as e:
        return 1, "", str(e)
    return r.returncode, r.stdout or "", r.stderr or ""


def parse_shadows(text):
    """Extract shadow records from `vssadmin list shadows` output."""
    shadows = []
    cur = {}
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"(?i)shadow\s*copy\s*id:\s*(\{[^}]+\})", s)
        if m:
            if cur:
                shadows.append(cur)
            cur = {"id": m.group(1)}
            continue
        if not cur:
            continue
        for key, pat in (("volume", r"(?i)volume:\s*(.+)"),
                         ("install_date", r"(?i)creation\s*time:\s*(.+)")):
            m = re.match(pat, s)
            if m:
                cur[key] = m.group(1).strip()
                break
    if cur:
        shadows.append(cur)
    return shadows


def list_shadows():
    rc, out, err = _run(["vssadmin", "list", "shadows"])
    if rc != 0:
        return [], (err or out).strip()
    return parse_shadows(out), ""


def delete_one(shadow_id):
    """Delete exactly one shadow through the standard vssadmin interface."""
    rc, out, err = _run(
        ["vssadmin", "delete", "shadows", "/shadow=" + shadow_id, "/quiet"])
    msg = (err or out).strip()
    if rc == 0:
        return {"id": shadow_id, "status": "DELETED", "detail": ""}
    low = msg.lower()
    if "invalid command" in low or "access is denied" in low or "0x8007" in low:
        return {"id": shadow_id, "status": "BLOCKED", "detail": msg}
    return {"id": shadow_id, "status": "FAILED", "detail": msg}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--confirm", action="store_true",
                    help="actually delete; default is read-only")
    ap.add_argument("--id", default=None,
                    help="delete only this shadow ID (default: every listed shadow)")
    ap.add_argument("--allow-bulk-once", action="store_true",
                    help="ONE explicitly authorized run above the bulk threshold; changes no global setting")
    ap.add_argument("--bulk-threshold", type=int, default=None,
                    help="bulk warning/pause threshold (default: env CDRIVE_BULK_THRESHOLD or 500)")
    args = ap.parse_args()
    th = bulk_threshold(args.bulk_threshold)

    shadows, err = list_shadows()
    if err:
        print(json.dumps({"error": err, "shadows": []}, ensure_ascii=False, indent=2))
        return 1

    print(IRREVERSIBLE_NOTICE)
    print(json.dumps({"shadow_count": len(shadows), "shadows": shadows},
                     ensure_ascii=False, indent=2))
    if not shadows:
        print("No shadow copies to delete.")
        return 0

    bulk_override = False
    if len(shadows) >= th:
        if args.allow_bulk_once:
            bulk_override = True
            print("[AUTHORIZED ONCE] bulk threshold overridden for THIS run only; "
                  "no global setting was changed.")
        else:
            print("BULK THRESHOLD: " + (BULK_NOTICE % (len(shadows), th)))

    if not args.confirm:
        print("Dry-run: pass --confirm to delete the listed shadows one by one.")
        return 0

    if len(shadows) >= th and not bulk_override:
        print("STOP: bulk threshold reached and --allow-bulk-once was not given. "
              "Nothing deleted. Split the batch, raise the setting, or authorize "
              "exactly one run with --allow-bulk-once.")
        return 2

    targets = [s for s in shadows if not args.id or s["id"] == args.id]
    if args.id and not targets:
        print("Requested ID not found in the inventory: " + args.id)
        return 1

    results = []
    for s in targets:
        res = delete_one(s["id"])
        results.append(res)
        if res["status"] == "BLOCKED":
            print(BLOCKED_NOTICE)
            break
    print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
