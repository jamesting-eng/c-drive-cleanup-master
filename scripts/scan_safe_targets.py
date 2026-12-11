import os, sys, json, argparse, time
import html

from _cli_utils import Progress, friendly_error, error_code, load_locale

# Bulk-safe roots: deletable wholesale (these are caches/temp/logs, not live data)
SAFE_ROOTS = [
    r"C:\Windows\Temp",
    r"C:\Windows\Panther",
    r"C:\Windows\Logs",
    r"C:\Windows\SoftwareDistribution\Download",
    r"C:\Windows\System32\CodeCache",
    r"C:\ProgramData\Microsoft\Windows\WER",
    r"C:\ProgramData\Microsoft\Windows\WER\ReportQueue",
    # Delivery Optimization (DoSvc) download cache: pure re-downloadable chunks.
    # Lives under the NetworkService service profile, so Explorer refuses to
    # delete it ("needs NETWORK SERVICE permission"); script deletes fine.
    r"C:\Windows\ServiceProfiles\NetworkService\AppData\Local\Microsoft\Windows\DeliveryOptimization\Cache",
]

# Per-user safe subdirs (relative to each C:\Users\<name>)
USER_SUBDIRS = [
    r"AppData\Local\Temp",
    r"AppData\Local\Microsoft\Edge\User Data\Default\Cache",
    r"AppData\Local\Microsoft\Edge\User Data\Default\Code Cache",
    r"AppData\Local\pip\Cache",
]

# WPS Cloud Drive client local file cache: huge, safe to delete (cloud copies remain).
# Pattern: %LOCALAPPDATA%\kingsoft\WPS Cloud Files\userdata\<WPS_UID>\filecache\cachedata
WPS_CACHE_GLOBS = [
    r"AppData\Local\kingsoft\WPS Cloud Files\userdata\*\filecache\cachedata",
]

STATE_VERSION = 1
DEFAULT_STATE = "scan_state.json"


def new_state():
    return {
        "version": STATE_VERSION,
        "categories": {},
        "programdata_junk": {"bytes": 0, "count": 0, "sample": []},
        "errors": [],
        "done_keys": [],
        "total_bytes": 0,
    }


def load_state(path):
    """Load a checkpoint. Corrupt or wrong-version state is ignored, never trusted."""
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
        if (s.get("version") == STATE_VERSION
                and isinstance(s.get("done_keys"), list)
                and isinstance(s.get("categories"), dict)
                and isinstance(s.get("total_bytes"), int)):
            return s
    except Exception:
        pass
    return None


def save_state(path, state):
    """Atomic checkpoint write so an interrupted run never leaves half JSON."""
    if not path:
        return
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        pass


def dir_size(path, errors=None):
    """Traverse the ENTIRE directory. No file cap, no time truncation.

    A huge tree (WinSxS, cloud-drive junctions, tens of GB of WeChat data) can
    take minutes. That is expected: the heartbeat proves it is not hung and a
    big directory is exactly where the junk hides. We never stop mid-directory.
    The optional --max-seconds budget is checked BETWEEN targets only, so a
    paused run resumes at the next target rather than dropping a half-scanned
    one (see main).
    """
    tot = 0
    prog = Progress(os.path.basename(path) or path)
    try:
        for root, _, files in os.walk(path):
            for f in files:
                fp = os.path.join(root, f)
                try:
                    sz = os.path.getsize(fp)
                    tot += sz
                    prog.tick(sz)
                except OSError as e:
                    if errors is not None:
                        errors.append({"path": fp, "code": error_code(e),
                                       "hint": friendly_error(e)})
    except OSError as e:
        if errors is not None:
            errors.append({"path": path, "code": error_code(e),
                           "hint": friendly_error(e)})
    prog.done()
    return tot


def diagnose_tmp_env():
    """Read-only TEMP/TMP root-cause check, inlined so EVERY scan carries it.

    Mirrors tmp_env_root_cause.py but performs no writes and adds no import
    dependency. If user-level TEMP/TMP point to C:, test tools (Vitest /
    Playwright / Chromium) write os.tmpdir() under C: and refill it after a
    cleanup. This result is embedded in the scan JSON as root_cause.
    """
    def on_c(p):
        return bool(p) and str(p).lower().startswith("c:")

    ut = ux = eff = None
    try:
        import winreg
        def persisted(n):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                    return winreg.QueryValueEx(k, n)[0]
            except Exception:
                return os.environ.get(n)
        ut = persisted("TEMP")
        ux = persisted("TMP")
    except Exception:
        ut = os.environ.get("TEMP")
        ux = os.environ.get("TMP")
    try:
        import tempfile
        eff = tempfile.gettempdir()
    except Exception:
        pass
    detected = on_c(ut) or on_c(ux)
    if detected:
        status = "PERSISTED_ON_C_NEEDS_FIX"
    elif on_c(eff):
        status = "FIXED_BUT_CURRENT_PROCESS_STALE"
    else:
        status = "HEALTHY"
    return {
        "user_TEMP": ut,
        "user_TMP": ux,
        "effective_tmpdir_current_process": eff,
        "root_cause_detected": detected,
        "status": status,
        "note": ("If root_cause_detected is true, test tools write os.tmpdir() "
                 "under C: and will refill C: after cleanup. Run "
                 "tmp_env_root_cause.py to fix (USER scope only, new processes)."),
    }


def scan_programdata(errors):
    """ProgramData .dmp/.tmp/.log junk, excluding QQPCMgr protected path."""
    pd = r"C:\ProgramData"
    junk_ext = (".dmp", ".tmp")
    junk = {"bytes": 0, "count": 0, "sample": []}
    prog = Progress("ProgramData")
    if os.path.isdir(pd):
        for root, _, files in os.walk(pd):
            if "QQPCMgr" in root:  # never touch QQ PCMgr protected data
                continue
            for f in files:
                low = f.lower()
                if low.endswith(junk_ext) or low.endswith(".log"):
                    fp = os.path.join(root, f)
                    try:
                        s = os.path.getsize(fp)
                    except OSError as e:
                        errors.append({"path": fp, "code": error_code(e),
                                       "hint": friendly_error(e)})
                        continue
                    junk["bytes"] += s
                    junk["count"] += 1
                    prog.tick(s)
                    if junk["count"] <= 50:
                        junk["sample"].append(fp)
    prog.done()
    return junk, junk["bytes"]


def build_targets():
    """Stable ordered list of (key, kind, path) scan targets."""
    targets = []
    for root in SAFE_ROOTS:
        targets.append(("bulk|" + root, "dir", root))
    sysdrive = os.environ.get("SystemDrive", "C:").rstrip("\\")
    users = sysdrive + "\\Users"
    if os.path.isdir(users):
        for u in sorted(os.listdir(users)):
            base = os.path.join(users, u)
            if not os.path.isdir(base):
                continue
            for sub in USER_SUBDIRS:
                targets.append(("user|%s|%s" % (u, sub), "dir",
                                os.path.join(base, sub)))
            import glob as _glob
            for pattern in WPS_CACHE_GLOBS:
                for p in sorted(_glob.glob(os.path.join(base, pattern))):
                    targets.append(("wps|%s|%s" % (u, p), "dir", p))
    targets.append(("programdata", "pd", r"C:\ProgramData"))
    return targets


def summarize_errors(errors):
    """Aggregate raw error list into novice-friendly summary."""
    if not errors:
        return {"unreadable_files": 0, "summary": "everything was readable"}
    by_code = {}
    for e in errors:
        by_code.setdefault(e["code"], 0)
        by_code[e["code"]] += 1
    hints = []
    for code, cnt in sorted(by_code.items(), key=lambda kv: -kv[1]):
        sample_hint = next(e["hint"] for e in errors if e["code"] == code)
        hints.append({"count": cnt, "hint": sample_hint})
    return {"unreadable_files": len(errors), "hints": hints}


HTML_TMPL = """<!DOCTYPE html>
<html lang="__LANG__"><head><meta charset="utf-8">
<title>__TITLE__</title>
<style>
 body{font-family:'Segoe UI',system-ui,sans-serif;margin:0;background:#f5f6fa;color:#22262e}
 .wrap{max-width:900px;margin:24px auto;padding:0 16px}
 h1{font-size:22px;margin:8px 0 2px}
 .sub{color:#5b6472;font-size:13px;margin-bottom:18px}
 .cards{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:20px}
 .card{flex:1;min-width:180px;background:#fff;border-radius:10px;padding:16px 18px;
       box-shadow:0 1px 4px rgba(20,24,40,.08)}
 .card .v{font-size:26px;font-weight:700;color:#1a56db}
 .card .k{font-size:12px;color:#5b6472;margin-top:2px}
 table{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;
       box-shadow:0 1px 4px rgba(20,24,40,.08)}
 th{background:#eef1f7;text-align:left;font-size:13px;padding:9px 14px;color:#3b4252}
 td{padding:9px 14px;font-size:13px;border-top:1px solid #f0f2f6;word-break:break-all}
 td.num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
 .bar{height:8px;border-radius:4px;background:#e5e9f2;overflow:hidden;margin-top:4px}
 .bar i{display:block;height:100%;background:linear-gradient(90deg,#4c7dff,#7aa5ff)}
 .warn{background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;padding:12px 16px;
       font-size:13px;margin:16px 0}
 .foot{color:#5b6472;font-size:12px;margin:14px 2px;line-height:1.7}
</style></head><body><div class="wrap">
<h1>__TITLE__</h1>
<div class="sub">__SUBTITLE__</div>
<div class="cards">
 <div class="card"><div class="v">__TOTAL_GB__ GB</div><div class="k">__CARD_TOTAL__</div></div>
 <div class="card"><div class="v">__NCAT__</div><div class="k">__CARD_CATS__</div></div>
 <div class="card"><div class="v">__NERR__</div><div class="k">__CARD_ERR__</div></div>
</div>
<table>
 <thead><tr><th>__TH_IDX__</th><th>__TH_PATH__</th><th style="width:120px">__TH_SIZE__</th><th style="width:220px">__TH_SHARE__</th></tr></thead>
 <tbody>
__ROWS__
 </tbody>
</table>
__WARN__
<div class="foot">__FOOT__</div>
</div></body></html>"""


def write_html(out, html_path, lang="zh"):
    L = load_locale(lang, base="locale")
    rows = []
    cats = sorted(out["categories"].items(), key=lambda kv: -kv[1])
    total = max(out["total_bytes"], 1)
    for i, (path, sz) in enumerate(cats, 1):
        pct = sz * 100.0 / total
        rows.append(
            "<tr><td>%d</td><td>%s</td><td class=num>%.2f MB</td>"
            "<td><div>%.1f%%</div><div class=bar><i style=\"width:%.1f%%\"></i></div></td></tr>"
            % (i, html.escape(str(path)), sz / 1048576.0, pct, pct))
    if out["programdata_junk"]["bytes"] > 0:
        pj = out["programdata_junk"]
        pct = pj["bytes"] * 100.0 / total
        sample = html.escape(str(pj["sample"][0])) if pj["sample"] else ""
        more = html.escape(more)
        more = "" if pj["count"] <= 1 else (L["pd_more"] % (pj["count"] - 1))
        rows.append(
            "<tr><td>%d</td><td>%s<br><span style=\"color:#8a93a3\">%s%s</span></td>"
            "<td class=num>%.2f MB</td>"
            "<td><div>%.1f%%</div><div class=bar><i style=\"width:%.1f%%\"></i></div></td></tr>"
            % (len(cats) + 1, L["pd_label"], sample, more,
               pj["bytes"] / 1048576.0, pct, pct))
    warns = []
    rc = out.get("root_cause", {})
    if rc.get("root_cause_detected"):
        warns.append('<div class="warn"><b>%s</b> %s</div>'
                     % (L["rootcause_title"], L["rootcause_body_fix"]))
    scan = out.get("scan", {})
    if scan.get("paused", False):
        # The scan was PAUSED at a target boundary, not abandoned. Show this
        # FIRST so a partial checkpoint is never mistaken for a finished sweep.
        warns.append('<div class="warn"><b>%s</b> %s</div>'
                     % (L["paused_title"], L["paused_body"]))
    if out["warnings"].get("unreadable_files"):
        hint_map = L.get("hint_map", {})
        h = "".join("<li>%s (x%d)</li>"
                    % (html.escape(str(hint_map.get(str(w["code"]), w["hint"]))), w["count"])
                    for w in out["warnings"].get("hints", []))
        warn_title = html.escape(L["warn_title"].replace(
            "__N__", str(out["warnings"]["unreadable_files"])))
        warns.append('<div class="warn"><b>%s</b> %s<ul>%s</ul></div>'
                     % (warn_title, L["warn_body"], h))
    warn = "".join(warns)
    import datetime
    html = (HTML_TMPL
            .replace("__LANG__", L["html_lang"])
            .replace("__TITLE__", L["title"])
            .replace("__SUBTITLE__", L["subtitle"])
            .replace("__CARD_TOTAL__", L["card_total"])
            .replace("__CARD_CATS__", L["card_cats"])
            .replace("__CARD_ERR__", L["card_err"])
            .replace("__TH_IDX__", L["th_idx"])
            .replace("__TH_PATH__", L["th_path"])
            .replace("__TH_SIZE__", L["th_size"])
            .replace("__TH_SHARE__", L["th_share"])
            .replace("__GEN__", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            .replace("__TOTAL_GB__", str(out["total_gb"]))
            .replace("__NCAT__", str(len(cats) + (1 if out["programdata_junk"]["bytes"] > 0 else 0)))
            .replace("__NERR__", str(out["warnings"].get("unreadable_files", 0)))
            .replace("__ROWS__", "\n".join(rows))
            .replace("__WARN__", warn)
            .replace("__FOOT__", L["foot"]))
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)


def main():
    ap = argparse.ArgumentParser(
        description="Read-only full scan of C-drive junk (no truncation, resumable)")
    ap.add_argument("--html", metavar="PATH",
                    help="also write a visual HTML report to this path")
    ap.add_argument("--lang", choices=["zh", "en"], default="zh",
                    help="report language: zh (default, SkillHub) or en (GitHub)")
    ap.add_argument("--max-seconds", type=int, default=0, metavar="N",
                    help="pause at the next TARGET boundary after N seconds and "
                         "save a checkpoint; re-run the same command to resume. "
                         "Directories are NEVER truncated inside "
                         "(0 = no pause, scan everything in one run)")
    ap.add_argument("--state-file", metavar="PATH",
                    help="checkpoint file (default: scan_state.json in cwd)")
    ap.add_argument("--fresh", action="store_true",
                    help="ignore any checkpoint and scan from the beginning")
    args = ap.parse_args()

    state_path = args.state_file or DEFAULT_STATE
    state = (new_state() if args.fresh else load_state(state_path)) or new_state()
    done = set(state["done_keys"])
    errors = state.get("errors", [])
    targets = build_targets()
    total_targets = len(targets)

    started = time.monotonic()
    paused = False
    for key, kind, path in targets:
        if key in done:
            continue
        # Time budget is checked ONLY between targets. The current target is
        # always finished in full, so a big directory is never cut off; a
        # paused run simply resumes at the next target instead of losing work.
        if args.max_seconds > 0 and (time.monotonic() - started) >= args.max_seconds:
            paused = True
            break
        if kind == "dir":
            if os.path.isdir(path):
                sz = dir_size(path, errors)
                if sz > 0:
                    state["categories"][path] = sz
                    state["total_bytes"] += sz
        elif kind == "pd":
            junk, delta = scan_programdata(errors)
            state["programdata_junk"] = junk
            state["total_bytes"] += delta
        done.add(key)
        state["done_keys"] = sorted(done)
        state["errors"] = errors
        save_state(state_path, state)

    if paused:
        # Persist even when no target finished yet (e.g. a 1s cap hit on the
        # first boundary), so the checkpoint path in JSON/stderr is real.
        save_state(state_path, state)

    complete = (not paused) and all(t[0] in done for t in targets)
    elapsed = round(time.monotonic() - started, 2)

    if complete:
        try:
            if os.path.isfile(state_path):
                os.remove(state_path)
        except OSError:
            pass

    out = {
        "categories": state["categories"],
        "programdata_junk": state["programdata_junk"],
        "warnings": summarize_errors(errors),
        "total_bytes": state["total_bytes"],
        "total_gb": round(state["total_bytes"] / 1024 / 1024 / 1024, 2),
        "scan": {
            "complete": complete,
            "paused": paused,
            "max_seconds": args.max_seconds,
            "elapsed_seconds": elapsed,
            "targets_total": total_targets,
            "targets_done": len(done),
            "checkpoint": state_path if paused else "",
            "resume_hint": ("re-run the same command (do NOT add --fresh) to "
                            "continue from the checkpoint") if paused else "",
        },
        "root_cause": diagnose_tmp_env(),
        "note": ("Full traversal by default; a big directory is never "
                 "truncated. If paused by --max-seconds, re-run without "
                 "--fresh to resume until the scan completes. For WinSxS run "
                 "Dism.exe /Online /Cleanup-Image /AnalyzeComponentStore; "
                 "for VSS run vssadmin list shadowstorage. "
                 "QQPCMgr *.db is kernel-protected and excluded."),
    }
    print(json.dumps(out, ensure_ascii=False))

    if paused:
        try:
            sys.stderr.write(
                "[PAUSED] Reached the %ss budget at a target boundary. "
                "%d/%d targets are done. A checkpoint was saved; re-run the "
                "same command WITHOUT --fresh to resume. This is not a full "
                "inventory yet - no directory was truncated, the rest is "
                "simply left for the next run.\n"
                % (args.max_seconds, len(done), total_targets))
            sys.stderr.flush()
        except Exception:
            pass

    if args.html:
        write_html(out, args.html, args.lang)
        try:
            sys.stderr.write("HTML report written: %s (lang=%s)\n"
                             % (os.path.abspath(args.html), args.lang))
        except Exception:
            pass


if __name__ == "__main__":
    main()
