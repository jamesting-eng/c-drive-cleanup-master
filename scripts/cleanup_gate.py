#!/usr/bin/env python3
"""Cleanup mission gate - turn the closing checklist into a machine check.

WHY THIS EXISTS
  Stage 7 (TEMP/TMP root cause) used to be prose in the SOP. A runner could
  scan, delete and sign off without ever diagnosing the root cause, so C:
  refilled with Vitest/Playwright/Chromium temp junk. This gate makes the
  closing checklist a machine-checked artifact: begin -> ... -> verify.
  verify FAILS (exit 2) unless the scan is complete AND Stage 7 evidence
  exists AND a C:-pointing root cause was explained to the user (ack).

USAGE
  python scripts/cleanup_gate.py begin --dir DIR [--baseline GB]
  python scripts/cleanup_gate.py mark --dir DIR --ack-root-cause
  python scripts/cleanup_gate.py verify --dir DIR
      [--scan-report PATH] [--root-cause PATH]
  python scripts/cleanup_gate.py selftest

  Evidence files (defaults under DIR):
    scan_report.json       - from scan_safe_targets.py (now carries root_cause)
    stage7_root_cause.json - from: tmp_env_root_cause.py > this file

Pure ASCII. Status tokens are language-neutral; human text lives in docs.
"""
import argparse
import json
import os
import sys
import tempfile
import shutil

TASK = "cleanup_task.json"
OK_STATUS = ("HEALTHY", "FIXED_BUT_CURRENT_PROCESS_STALE", "PERSISTED_ON_C_NEEDS_FIX")


def _p(d, name):
    return os.path.join(d, name)


def _dump(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def begin(d, baseline):
    task = {"version": 1, "opened_at": _now(), "baseline_gb": baseline,
            "ack_root_cause": False}
    _dump(_p(d, TASK), task)
    print(json.dumps(task, ensure_ascii=False))
    return 0


def _now():
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_task(d):
    p = _p(d, TASK)
    return _load(p) if os.path.isfile(p) else None


def mark(d, ack):
    t = load_task(d)
    if t is None:
        print("FAIL: no cleanup task; run 'begin' first")
        return 2
    if ack:
        t["ack_root_cause"] = True
    _dump(_p(d, TASK), t)
    print("marked: ack_root_cause=%s" % bool(t.get("ack_root_cause")))
    return 0


def verify(d, scan_report, root_cause):
    fail = []
    t = load_task(d)
    if t is None:
        fail.append("cleanup task not opened (run 'begin' first)")
    if not os.path.isfile(scan_report):
        fail.append("scan report missing: " + scan_report)
    else:
        rep = _load(scan_report)
        if rep is None:
            fail.append("scan report is not valid JSON: " + scan_report)
        else:
            if not rep.get("scan", {}).get("complete"):
                fail.append("scan not complete (paused/partial) - do not sign off")
            if "root_cause" not in rep:
                fail.append("scan report has no root_cause field - unsafe scan script version")
    if not os.path.isfile(root_cause):
        fail.append("Stage 7 evidence missing: " + root_cause
                    + " (run: tmp_env_root_cause.py > this file)")
    else:
        rc = _load(root_cause)
        if rc is None:
            fail.append("Stage 7 evidence is not valid JSON: " + root_cause)
        else:
            st = rc.get("status")
            if st not in OK_STATUS:
                fail.append("Stage 7 status unknown: " + str(st))
            elif st == "PERSISTED_ON_C_NEEDS_FIX" and not (t or {}).get("ack_root_cause"):
                fail.append("Stage 7 root cause points to C: and is NOT acknowledged - "
                            "explain impact to the user, then run 'mark --ack-root-cause'")
    if fail:
        print("VERIFY: FAIL")
        for x in fail:
            print("  - " + x)
        return 2
    print("VERIFY: PASS - scan complete, root cause diagnosed and acknowledged")
    return 0


def self_test():
    d = tempfile.mkdtemp(prefix="cg-selftest-")
    try:
        sr = _p(d, "scan_report.json")
        rc = _p(d, "stage7_root_cause.json")
        facts = []
        facts.append(("begin writes task", begin(d, 10.0) == 0 and os.path.isfile(_p(d, TASK))))
        facts.append(("verify fails with no evidence", verify(d, sr, rc) == 2))
        _dump(sr, {"scan": {"complete": True}, "root_cause": {"root_cause_detected": False}})
        _dump(rc, {"status": "HEALTHY"})
        facts.append(("verify passes with green evidence", verify(d, sr, rc) == 0))
        _dump(rc, {"status": "PERSISTED_ON_C_NEEDS_FIX"})
        facts.append(("verify fails when root cause on C: not acknowledged", verify(d, sr, rc) == 2))
        mark(d, True)
        facts.append(("ack makes it pass", verify(d, sr, rc) == 0))
        _dump(sr, {"scan": {"complete": False}, "root_cause": {}})
        facts.append(("verify fails on partial scan", verify(d, sr, rc) == 2))
        ok = all(v for _, v in facts)
        for n, v in facts:
            print(("  [OK] " if v else "  [FAIL] ") + n)
        return 0 if ok else 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", choices=("begin", "mark", "verify", "selftest"))
    ap.add_argument("--dir")
    ap.add_argument("--baseline", type=float, default=None)
    ap.add_argument("--ack-root-cause", action="store_true")
    ap.add_argument("--scan-report")
    ap.add_argument("--root-cause")
    args = ap.parse_args()
    if args.cmd == "selftest":
        return self_test()
    if not args.cmd:
        ap.print_help()
        return 2
    if not args.dir:
        print("FAIL: --dir required")
        return 2
    d = os.path.abspath(args.dir)
    os.makedirs(d, exist_ok=True)
    if args.cmd == "begin":
        return begin(d, args.baseline)
    if args.cmd == "mark":
        return mark(d, args.ack_root_cause)
    if args.cmd == "verify":
        sr = args.scan_report or _p(d, "scan_report.json")
        rc = args.root_cause or _p(d, "stage7_root_cause.json")
        return verify(d, sr, rc)
    return 2


if __name__ == "__main__":
    sys.exit(main())
