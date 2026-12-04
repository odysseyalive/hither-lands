#!/usr/bin/env python3
"""Keep the FAangband clone on the latest upstream, re-patched and reinstalled.

    python3 tools/upstream_sync.py check  [--nudge] [--fa DIR] [--patches DIR]
    python3 tools/upstream_sync.py prove  [--fa DIR] [--patches DIR]
    python3 tools/upstream_sync.py run    [--fa DIR] [--no-repin] [--force] [--install-cmd CMD]
    python3 tools/upstream_sync.py status
    python3 tools/upstream_sync.py install-timer [--dest DIR] | remove-timer [--dest DIR]

check   Fetch the FAangband clone and compare it with our pin. Writes nothing but the
        fetch. Prints the standing upstream watch (every upstream commit since the pin
        that touches an anchored file) and the last run's outcome. With --nudge it
        prints ONE line, or nothing when there is nothing new, and always exits 0 --
        the session-start hook (tools/upstream-nudge.sh) runs it this way.
prove   Fetch, then prove origin/main in a throwaway clone: drift report, anchor
        classification on the PRISTINE blobs, apply, selftest, configure and compile.
        Never touches the live tree. `run` does this first.
run     The whole process, unattended-safe. Phases, each checkpointed in the run dir,
        so a run killed part-way resumes where it stopped:
          prove     as above; a failure here ends the run and the live tree is untouched
          snapshot  HEAD, `git diff --binary HEAD`, status, untracked files (tarball)
          promote   reset --hard HEAD, scoped clean, merge --ff-only <proven commit>
          install   ./install.sh <FA> (~15 min: build.py re-renders every tile)
          selftest  tools/selftest.py <FA>
          currency  every dist/<tileset>/*.png equals the FA tree copy and the deployed copy
          render    fa-playtest.sh xvfb-shot on a private Xvfb display (never gates)
          repin     apply_patches.py --repin, only when no anchored file changed
        A failure in promote, install, selftest or currency ROLLS BACK: the live tree is
        put back to the snapshot byte for byte and rebuilt, so the game the user runs is
        never left broken. Nothing is ever committed or pushed.
status  Where the current or last run got to.
install-timer / remove-timer
        Write (or delete) the systemd --user units from tools/systemd/ into
        ~/.config/systemd/user. install-timer does NOT enable the timer; it prints the
        command that does.

Exit codes:
    0   OK: synced, or nothing to do
    1   FAILED: the new upstream did not prove, or a live phase failed and was rolled back.
        The run dir's REPORT.md names the broken records and carries the drift report.
    2   usage error
    3   REFUSED: the live tree carries changes the installer did not make, has local
        commits, is not on `main`, or is not configured
    4   ROLLBACK FAILED: the live tree could not be restored -- it needs a person
    75  DEFERRED: the game is running, the fetch failed, or another run holds the lock

State lives outside the repo, in $HL_SYNC_STATE or $XDG_STATE_HOME/hither-lands/upstream-sync
(default ~/.local/state/...): one directory per run under runs/ (the last 10 are kept),
`LAST` (the last result, one JSON object) and `current` (the run in progress).
docs/never-regress.md describes the process; .claude/skills/upstream-sync/SKILL.md launches it.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FA = Path(os.environ.get("HL_FA_DIR") or Path.home() / "lab" / "FAangband")
STATE = Path(os.environ.get("HL_SYNC_STATE") or
             Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
             / "hither-lands" / "upstream-sync")
PLAYTEST = ROOT / ".claude/skills/fa-playtest/tools/fa-playtest.sh"
RENDER_SAVE = ROOT / "player-saves/David.gif"
RENDER_TIMEOUT = 600              # seconds for the whole headless render (cold llvmpipe ~90 s)
UNITS = ("hither-lands-upstream-sync.service", "hither-lands-upstream-sync.timer")
KEEP_RUNS = 10
NUDGE_FETCH_EVERY = 3600          # seconds; the session-start nudge fetches at most this often
# A record whose id starts with this carries an upstream bug fix, not a Hither Lands
# feature (patch-anchor-engineer's group, 2026-12-03). When its anchor stops matching,
# upstream may have fixed the bug itself: the record is RETIRED, not re-anchored.
CARRIED_FIX = "fix-"
# Upstream files that change what configure writes; reset/clean keep the old, ignored
# configure output, so a change to any of these means the live tree reconfigures.
BUILD_INPUTS = ("configure.ac", "autogen.sh", "acinclude.m4", "aclocal.m4", "mk/", "m4/")
# A user's git config must not change the shape of the snapshot diff.
DIFF = ["diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-color",
        "--src-prefix=a/", "--dst-prefix=b/", "HEAD"]
ANSI = re.compile(r"\x1b\[[0-9;]*m")
STATUS_LINE = re.compile(r"^(ALREADY|READY|MISSING|AMBIGUOUS)\s+(\S+)\s+(\S+)\s*$")
BROKEN = ("MISSING", "AMBIGUOUS", "MISSINGFILE", "UNREPORTED")
PHASES = ("prove", "snapshot", "promote", "install", "selftest", "currency", "render", "repin")
LIVE_FAILS_ROLL_BACK = {"promote", "install", "selftest", "currency"}

OK, FAILED, USAGE, REFUSED, ROLLBACK_FAILED, DEFERRED = 0, 1, 2, 3, 4, 75


class Stop(Exception):
    """End the run with this exit code and one-line summary."""

    def __init__(self, code, summary):
        super().__init__(summary)
        self.code, self.summary = code, summary


# --------------------------------------------------------------------------- helpers
def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def run_group(argv, timeout, **kw):
    """subprocess.run for a command that leaves children behind: run it in its own session
    and, on timeout or any exception while it runs (KeyboardInterrupt included: terminal
    Ctrl-C no longer reaches a new session), signal the whole process group -- TERM so its
    own cleanup traps run, then KILL. subprocess.run's own timeout SIGKILLs only the
    direct child and leaks the rest. A signal that kills this process outright skips
    this; under the systemd unit the default KillMode=control-group reaps the cgroup."""
    p = subprocess.Popen(argv, start_new_session=True, **kw)
    done = False
    try:
        out, _ = p.communicate(timeout=timeout)
        done = True
        return subprocess.CompletedProcess(argv, p.returncode, out)
    finally:
        if not done:     # even if the leader exited: the group's members can outlive it
            for sig, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    pass
                try:
                    p.communicate(timeout=grace)
                except subprocess.TimeoutExpired:
                    pass
            for f in (p.stdout, p.stderr):     # a stray that escaped the group may hold these
                if f:
                    f.close()
            p.wait()


def sh(argv, cwd=None, log=None, timeout=None, env=None, check=False, raw=False, group=False):
    """Run argv with stdin closed; return (rc, output). raw=True returns stdout as bytes
    (stderr dropped) for content that must survive byte for byte, like a binary diff.
    With log, the command and its output are appended to that file. group=True runs it
    with run_group(), for a command whose descendants must not outlive a timeout."""
    try:
        r = (run_group if group else subprocess.run)(
            [str(a) for a in argv], cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL if raw else subprocess.STDOUT,
            timeout=timeout, env=env)
        out, rc = (r.stdout if raw else r.stdout.decode("utf-8", "replace")), r.returncode
    except subprocess.TimeoutExpired:
        out, rc = (b"" if raw else f"timed out after {timeout}s\n"), 124
    except OSError as e:
        out, rc = (b"" if raw else f"{e}\n"), 127
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            shown = f"<{len(out)} bytes>\n" if raw else out
            fh.write(f"$ {' '.join(shlex.quote(str(a)) for a in argv)}\n{shown}[exit {rc}]\n\n")
    if check and rc != 0:
        raise Stop(FAILED, f"`{' '.join(str(a) for a in argv[:4])} ...` exited {rc}")
    return rc, out


def git(fa, *argv, **kw):
    """git -C <fa> ...; returns (rc, stripped output)."""
    rc, out = sh(["git", "-C", fa, *argv], **kw)
    return rc, out.strip()


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path, data):
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_patches(pdir):
    with open(Path(pdir) / "patches.json", encoding="utf-8") as fh:
        return json.load(fh)


def anchored_files(data):
    return sorted({r["file"] for r in data["patches"]})


def tileset_dir():
    with open(ROOT / "manifest.json", encoding="utf-8") as fh:
        return json.load(fh)["tileset"]["directory"]


def game_running():
    return sh(["pgrep", "-x", "faangband"])[0] == 0


def fetch(fa, timeout):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    rc, out = git(fa, "fetch", "--quiet", "origin", timeout=timeout, env=env)
    return rc == 0, out


def upstream_watch(fa, data, target="origin/main"):
    """patch-anchor-engineer's standing upstream watch, in the same shape: both git calls
    carry -C, and the pathspec is patches.json's anchored files. Returns (commits, files)."""
    pin, files = data["upstream"]["commit"], anchored_files(data)
    _, log = git(fa, "log", "--oneline", f"{pin}..{target}", "--", *files)
    _, names = git(fa, "log", "--name-only", "--pretty=format:", f"{pin}..{target}", "--", *files)
    return ([ln for ln in log.splitlines() if ln.strip()],
            sorted({ln for ln in names.splitlines() if ln.strip()}))


def parse_status(text, data):
    """apply_patches.py --status output -> {id: state}. Fails closed: a record that does
    not appear exactly once in the output is UNREPORTED, which counts as broken."""
    seen = {}
    for ln in ANSI.sub("", text).splitlines():
        m = STATUS_LINE.match(ln.strip())
        if m:
            pid, state = m.group(2), m.group(1)
        elif ln.startswith("MISSING FILE "):
            pid, state = ln.split()[2].rstrip(":"), "MISSINGFILE"
        else:
            continue
        seen.setdefault(pid, []).append(state)
    return {r["id"]: (seen[r["id"]][0] if len(seen.get(r["id"], [])) == 1 else "UNREPORTED")
            for r in data["patches"]}


def classify_records(fa, data, states, touched, target):
    """The retire-vs-repair verdict for every record that needs a person.

    A carried upstream fix (id `fix-*`) whose anchor stopped matching may mean upstream
    fixed the bug itself -- the record is then deleted, not re-anchored. A feature record
    whose anchor stopped matching means the code moved: repair. A record whose anchor
    lives in an earlier broken sibling's payload (a chained anchor) is only blocked by
    that sibling. A carried fix that still locates in a file upstream touched gets a check
    too: upstream may have fixed the bug somewhere else, and its note says where to look.
    The script cannot decide these; it names the case, quotes the record's own note, and
    lists the upstream commits that added or removed the anchor's most distinctive line.
    """
    rows, broken_so_far, pin = [], {}, data["upstream"]["commit"]
    for rec in data["patches"]:
        pid, state = rec["id"], states.get(rec["id"], "UNREPORTED")
        fix = pid.startswith(CARRIED_FIX)
        broken = state in BROKEN
        if broken:
            broken_so_far.setdefault(rec["file"], []).append(rec)
        if not broken and not (fix and rec["file"] in touched):
            continue
        parent = next((s["id"] for s in broken_so_far.get(rec["file"], [])[:-1]
                       if rec["anchor"] in s["payload"]), None) if broken else None
        if parent:
            verdict = f"BLOCKED by {parent} -- its anchor is inside that record's payload"
        elif fix and state == "MISSING":
            verdict = ("CARRIED FIX -- upstream may have fixed it: read upstream's change and "
                       "this record's RETIRE clause; delete the record if fixed, re-anchor only "
                       "if the bug is still there")
        elif fix and broken:
            verdict = f"CARRIED FIX, {state} -- check whether upstream fixed it before repairing"
        elif fix:
            verdict = ("CARRIED FIX, still locates but its file changed -- upstream may have "
                       "fixed it elsewhere: check the RETIRE clause")
        else:
            verdict = f"MOVED ({state}) -- repair the anchor (patch-anchor-engineer)"
        line = max(rec["anchor"].splitlines() or [rec["anchor"]], key=lambda s: len(s.strip()))
        _, pick = git(fa, "log", "--oneline", f"-S{line.strip()}", f"{pin}..{target}",
                      "--", rec["file"])
        rows.append({"id": pid, "file": rec["file"], "state": state, "verdict": verdict,
                     "carried_fix": fix, "anchor_commits": pick.splitlines(),
                     "note": rec.get("note", "")})
    return rows


def render_classification(rows):
    out = []
    for r in rows:
        out.append(f"- **{r['id']}** ({r['file']}): `{r['state']}` -- {r['verdict']}")
        if r["anchor_commits"]:
            out.append("  - upstream commits that changed its anchor text: "
                       + "; ".join(f"`{c}`" for c in r["anchor_commits"]))
        if r["carried_fix"]:
            out.append(f"  - record note: {r['note']}")
    return "\n".join(out)


# --------------------------------------------------------------------------- live-tree facts
def foreign_changes(fa, data):
    """Tracked paths changed against HEAD that the installer does not write. Mirrors
    install.sh step 1, which cannot run here: promote's reset would hide them from it."""
    _, out = git(fa, "diff", "--name-only", "-z", "HEAD")
    mine = {r["file"] for r in data["patches"]} | {"lib/gamedata/monster.txt"}
    return [p for p in out.split("\0") if p and p not in mine
            and not p.startswith(("lib/help/", "lib/tiles/"))]


def build_mode(fa):
    """('in-place' | 'compile-only' | 'install' | None, libdatadir), from mk/extra.mk with
    config.log's --with-no-install as the cross-check -- the same question, and the same
    files, as install.sh step 7. None means unconfigured: build nothing."""
    mk = Path(fa) / "mk" / "extra.mk"
    if not mk.is_file():
        return None, None
    vals = {}
    for ln in mk.read_text(errors="replace").splitlines():
        m = re.match(r"^(\w+)\s*\??=\s*(.*)$", ln)
        if m:
            vals[m.group(1)] = m.group(2).strip()
    in_place = vals.get("NOINSTALL") == "yes" or vals.get("ENABLEWIN") == "yes"
    if "--with-no-install" in configure_line(fa):
        in_place = True              # make install on a run-in-place tree is never right
    if in_place:
        return "in-place", None
    prefix = vals.get("prefix", "/usr/local")
    if prefix == "/usr/local":
        return "compile-only", None
    return "install", Path(vals.get("libdatadir") or f"{prefix}/share/faangband")


def configure_line(fa):
    try:
        for ln in (Path(fa) / "config.log").read_text(errors="replace").splitlines():
            if ln.startswith("  $ ") and "configure" in ln:
                return ln[4:]
    except OSError:
        pass
    return ""


def scoped_clean(fa, log):
    """The only clean this process runs. Scoped to the two install-written paths on
    purpose: NEVER a bare clean -fdx, which would delete the configured build tree and
    ignored save and user files."""
    return sh(["git", "-C", fa, "clean", "-fdq", "--", "lib/help", f"lib/tiles/{tileset_dir()}"],
              log=log)[0]


def rebuild_live(fa, log):
    """Compile (and deploy, for a prefixed tree) exactly as install.sh step 7 would."""
    mode, datadir = build_mode(fa)
    if mode is None:
        return 0
    rc, _ = sh(["make", "-C", fa] + (["install"] if mode == "install" else []), log=log)
    if rc == 0 and mode == "install":
        sh([sys.executable, ROOT / "tools/install_guard.py", "prune-deployed",
            datadir / "tiles" / tileset_dir(),
            Path(fa) / "lib/tiles" / tileset_dir() / "Makefile"], log=log)
    return rc


# --------------------------------------------------------------------------- run state
class Run:
    def __init__(self, path, state):
        self.dir, self.state = Path(path), state

    @classmethod
    def new(cls, mode, **fields):
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        d = STATE / "runs" / f"{stamp}-{mode}"
        d.mkdir(parents=True, exist_ok=True)
        r = cls(d, dict(mode=mode, started=now(), phases={}, result=None, **fields))
        r.save()
        return r

    @classmethod
    def load(cls, path):
        st = read_json(Path(path) / "state.json")
        return cls(path, st) if st else None

    def save(self):
        write_json(self.dir / "state.json", self.state)

    def log(self, name):
        return self.dir / f"{name}.log"

    def done(self, phase):
        return self.state["phases"].get(phase, {}).get("status") == "ok"

    def mark(self, phase, status, detail=""):
        p = self.state["phases"].setdefault(phase, {})
        p.update(status=status, detail=detail)
        p["started" if status == "running" else "ended"] = now()
        self.save()


def current_run():
    cur = STATE / "current"
    if not cur.is_file():
        return None
    r = Run.load(cur.read_text().strip())
    return r if r and r.state.get("result") is None else None


def finish(run, code, result, summary):
    run.state.update(result=result, exit=code, summary=summary, ended=now())
    run.save()
    write_report(run)
    if run.state["mode"] == "run":
        write_json(STATE / "LAST", {"result": result, "exit": code, "summary": summary,
                                    "run": str(run.dir), "ended": run.state["ended"],
                                    "target": run.state.get("target"),
                                    "key": run.state.get("key"), "seen": False})
        cur = STATE / "current"
        if cur.is_file():
            cur.unlink()
    prune_runs()
    print(f"{result}: {summary}\nreport: {run.dir / 'REPORT.md'}")
    return code


def prune_runs():
    runs = sorted((STATE / "runs").glob("*")) if (STATE / "runs").is_dir() else []
    cur = (STATE / "current").read_text().strip() if (STATE / "current").is_file() else ""
    for old in runs[:-KEEP_RUNS]:
        if str(old) != cur:
            shutil.rmtree(old, ignore_errors=True)


def write_report(run):
    st = run.state
    lines = [f"# upstream-sync {st['mode']}: {st.get('result')}", "",
             f"- summary: {st.get('summary')}",
             f"- FAangband tree: `{st.get('fa')}`  patches: `{st.get('patches', ROOT / 'patches')}`",
             f"- pin: `{st.get('pin')}`  live HEAD before: `{st.get('old_head')}`  "
             f"target (origin/main): `{st.get('target')}`",
             f"- started {st['started']}, ended {st.get('ended')}", "", "## Phases", ""]
    for name in PHASES:
        p = st["phases"].get(name)
        if p:
            lines.append(f"- {name}: **{p['status']}** {p.get('detail', '')}")
    if st.get("rollback"):
        lines.append(f"- rollback: **{st['rollback']}**")
    if st.get("snapshot_notes"):
        lines.append(f"- snapshot: {st['snapshot_notes']}")
    if st.get("classification"):
        lines += ["", "## Records that need a person", "",
                  "Repair and retirement belong to **patch-anchor-engineer** (the script cannot "
                  "re-author an anchor). Dispatch it with this file; the drift report and the "
                  "anchor table are below, and `prove.log` holds every command's output.",
                  "", st["classification"]]
    if st.get("at_risk"):
        lines += ["", "## At-risk files (changed upstream since the pin)", "",
                  "Every record in these files is suspect even where its anchor still locates. "
                  "Review with `git -C <FA> log -p <pin>..<target> -- <file>` before `--repin`.", ""]
        lines += [f"- `{f}`" for f in st["at_risk"]]
    for name, title in (("baseline", "Drift report (apply_patches.py --baseline)"),
                        ("status", "Anchor classification on the pristine target (--status)")):
        p = run.dir / f"{name}.out"
        if p.is_file():
            lines += ["", f"## {title}", "", "```", ANSI.sub("", p.read_text()).rstrip(), "```"]
    lines += ["", "## Not committed", "",
              "This process never commits or pushes. Tracked hither-lands files a run can "
              "leave modified: `patches/patches.json` (repin) and `docs/hither-lands-help.pdf` "
              "(rebuilt by every build.py run; its bytes change only when the help, the FA "
              "keysets or the atlas art do)."]
    (run.dir / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- phases
def phase_prove(run, fa, pdir, data, target):
    """Prove `target` in a throwaway clone. Never writes to the live tree."""
    tree = run.dir / "proof-tree"
    try:
        return prove_in(run, fa, pdir, data, target, tree)
    finally:                                     # ~200 MB; the logs keep what matters
        shutil.rmtree(tree, ignore_errors=True)


def prove_in(run, fa, pdir, data, target, tree):
    log = run.log("prove")
    shutil.rmtree(tree, ignore_errors=True)
    # A local clone copies the whole object store, so the target sha resolved in the live
    # repo is present. Never use origin/* here: it names the live tree's own branches.
    sh(["git", "clone", "--quiet", "--no-checkout", fa, tree], log=log, check=True)
    sh(["git", "-C", tree, "checkout", "--quiet", "--detach", target], log=log, check=True)

    ap = Path(pdir) / "apply_patches.py"
    _, base = sh([sys.executable, ap, tree, "--baseline"], log=log)
    # The report outlives the proof tree: point its review commands at the live clone,
    # which holds the same commits.
    (run.dir / "baseline.out").write_text(base.replace(str(tree), fa), encoding="utf-8")
    # The proof tree is pristine, so --status classifies by ANCHOR here, never by sentinel.
    rc, status = sh([sys.executable, ap, tree, "--status"], log=log)
    (run.dir / "status.out").write_text(status.replace(base, "").replace(str(tree), fa),
                                        encoding="utf-8")
    states = parse_status(status, data)
    commits, touched = upstream_watch(fa, data, target)
    run.state["at_risk"] = touched
    rows = classify_records(fa, data, states, set(touched), target)
    if rows:
        run.state["classification"] = render_classification(rows)
    broken = [r["id"] for r in rows if r["state"] in BROKEN]
    if rc != 0 or broken:
        raise Stop(FAILED, f"{len(broken)} record(s) do not locate at {target[:9]}: "
                           f"{', '.join(broken) or 'see status.out'} -- dispatch patch-anchor-engineer")

    sh([sys.executable, ap, tree], log=log, check=True)
    sh([sys.executable, ROOT / "tools/adjust_sleepiness.py", tree], log=log, check=True)
    run_selftest(tree, log, "selftest fails on the patched target")
    sh(["sh", "./autogen.sh"], cwd=tree, log=log, check=True)
    sh(["./configure", "--with-no-install", "--enable-sdl2"], cwd=tree, log=log, check=True)
    rc, _ = sh(["make", f"-j{os.cpu_count() or 2}"], cwd=tree, log=log)
    if rc != 0 or not os.access(tree / "src" / "faangband", os.X_OK):
        raise Stop(FAILED, f"the patched target does not compile (make exited {rc}); see prove.log")
    return (f"{len(states)} records locate at {target[:9]}, selftest passed, compiled; "
            f"{len(commits)} upstream commit(s) since the pin touch anchored files")


def phase_snapshot(run, fa):
    snap, log = run.dir / "snapshot", run.log("snapshot")
    snap.mkdir(exist_ok=True)
    head = git(fa, "rev-parse", "HEAD")[1]
    (snap / "head").write_text(head + "\n")
    rc, diff = sh(["git", "-C", fa, *DIFF], raw=True)
    if rc != 0:
        raise Stop(FAILED, "git diff failed while snapshotting")
    (snap / "local.diff").write_bytes(diff)
    run.state["diff_sha"] = hashlib.sha256(diff).hexdigest()
    (snap / "status.txt").write_text(git(fa, "status", "--short")[1] + "\n")
    _, raw = sh(["git", "-C", fa, "ls-files", "--others", "--exclude-standard", "-z"], raw=True)
    untracked = [p for p in raw.decode("utf-8", "surrogateescape").split("\0") if p]
    (snap / "untracked.txt").write_text("\n".join(untracked) + "\n", errors="surrogateescape")
    with tarfile.open(snap / "untracked.tgz", "w:gz") as tf:
        for p in untracked:
            tf.add(os.path.join(fa, p), arcname=p, recursive=False)
    # Prove the snapshot can be restored BEFORE anything is destroyed.
    if diff:
        sh(["git", "-C", fa, "apply", "--check", "--reverse", snap / "local.diff"], log=log, check=True)
    # Untracked files under the two cleaned paths that no install wrote: kept in the
    # tarball, but the user should hear that the promote removes them.
    help_names = {p.name for p in (ROOT / "dist" / "help").glob("*")}
    odd = [p for p in untracked if p.startswith("lib/help/") and Path(p).name not in help_names]
    if odd:
        run.state["snapshot_notes"] = ("untracked files not written by any install, removed by "
                                       "the scoped clean and kept in snapshot/untracked.tgz: "
                                       + ", ".join(odd))
    return f"HEAD {head[:9]}, {len(diff)} bytes of local diff, {len(untracked)} untracked file(s)"


def phase_promote(run, fa, target):
    log = run.log("promote")
    old = git(fa, "rev-parse", "HEAD")[1]
    sh(["git", "-C", fa, "reset", "--quiet", "--hard", "HEAD"], log=log, check=True)
    if scoped_clean(fa, log) != 0:
        raise Stop(FAILED, "the scoped git clean failed")
    sh(["git", "-C", fa, "merge", "--quiet", "--ff-only", target], log=log, check=True)
    if git(fa, "rev-parse", "HEAD")[1] != target:
        raise Stop(FAILED, "HEAD is not the proven commit after the merge")
    # configure's output is git-ignored, so it survives the reset. If upstream changed
    # what configure produces, rerun it with the live tree's own arguments.
    _, changed = git(fa, "diff", "--name-only", old, target)
    if any(p.startswith(BUILD_INPUTS) for p in changed.splitlines()):
        args = shlex.split(configure_line(fa))
        if not args:
            raise Stop(FAILED, "upstream changed the build inputs and config.log has no configure line")
        sh(["sh", "./autogen.sh"], cwd=fa, log=log, check=True)
        sh(["./configure", *args[1:]], cwd=fa, log=log, check=True)
        return f"live tree at {target[:9]}; reconfigured (upstream changed the build inputs)"
    return f"live tree at {target[:9]}"


def phase_install(run, fa, install_cmd):
    t0 = time.time()
    cmd = shlex.split(install_cmd) if install_cmd else ["./install.sh", fa]
    rc, out = sh(cmd, cwd=ROOT, log=run.log("install"))
    if rc != 0:
        tail = " | ".join(out.strip().splitlines()[-3:])
        raise Stop(FAILED, f"install exited {rc}: {tail}")
    binary = Path(fa) / "src" / "faangband"
    if not binary.is_file() or binary.stat().st_mtime < t0 - 5:
        # install.sh exits 0 without compiling on an unconfigured tree; preflight refused
        # that, so a stale binary here means the game would still run the old code.
        raise Stop(FAILED, "install exited 0 but src/faangband was not rebuilt")
    return "install.sh exited 0 and rebuilt src/faangband"


def run_selftest(tree, log, label):
    rc, out = sh([sys.executable, ROOT / "tools/selftest.py", tree], log=log)
    if rc != 0:
        # selftest closes with one "  - <check>: <reason>" line per failed check.
        why = [ln.strip()[2:] for ln in out.splitlines() if ln.startswith("  - ")][:4]
        raise Stop(FAILED, f"{label}: {'; '.join(why) or f'exit {rc}'}")


def phase_selftest(run, fa):
    run_selftest(fa, run.log("selftest"), "selftest failed")
    return "all checks passed"


def phase_currency(run, fa):
    tdir = tileset_dir()
    dist = ROOT / "dist" / tdir
    mode, datadir = build_mode(fa)
    copies = [Path(fa) / "lib/tiles" / tdir]
    if mode == "install":            # in-place and /usr/local trees deploy nothing
        copies.append(datadir / "tiles" / tdir)
    bad, n = [], 0
    with open(run.log("currency"), "w", encoding="utf-8") as fh:
        for png in sorted(dist.glob("*.png")):
            want = sha256(png)
            fh.write(f"{want}  {png}\n")
            for c in copies:
                got = sha256(c / png.name) if (c / png.name).is_file() else "absent"
                fh.write(f"{got}  {c / png.name}\n")
                n += 1
                if got != want:
                    bad.append(str(c / png.name))
    if bad or not n:
        raise Stop(FAILED, f"stale atlas copies: {', '.join(bad) or 'no atlas in dist/'}")
    return f"{n} atlas copies equal dist/{tdir}"


def phase_render(run, fa):
    """Best effort, never gating. fa-playtest.sh (git-ignored) starts its own Xvfb on the
    first free display at or above FA_PLAYTEST_XDISPLAY and stops only that PID, so it is
    safe to run beside other Xvfb servers. It runs in its own process group, so a timeout
    reaps the harness's Xvfb and game too."""
    if not PLAYTEST.is_file() or not RENDER_SAVE.is_file():
        return "UNVERIFIED: fa-playtest.sh or player-saves/David.gif is absent here"
    work = run.dir / "render"
    work.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k not in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "DISPLAY")}
    env.update(FA_DIR=str(fa), FA_PLAYTEST_WORK=str(work),
               FA_PLAYTEST_XDISPLAY=f":{150 + os.getpid() % 300}")   # private, never :0
    _, out = sh(["bash", PLAYTEST, "xvfb-shot", RENDER_SAVE], log=run.log("render"),
                env=env, timeout=RENDER_TIMEOUT, group=True)
    verdict = next((ln.strip() for ln in out.splitlines() if ln.startswith("RESULT:")),
                   "RESULT: none printed")
    return f"{verdict} (image: {work / 'xvfb-shot.png'}; UNVERIFIED until a person views it)"


def phase_repin(run, fa, no_repin):
    if no_repin:
        return "skipped (--no-repin)"
    if run.state.get("at_risk"):
        # Operating principle 11: --repin waits for a person to review the at-risk groups.
        run.state["review_pending"] = True
        return (f"NOT advanced: {len(run.state['at_risk'])} anchored file(s) changed since the "
                f"pin -- patch-anchor-engineer reviews them, then --repin")
    rc, out = sh([sys.executable, ROOT / "patches/apply_patches.py", fa, "--repin"],
                 log=run.log("repin"))
    if rc != 0:
        run.state["review_pending"] = True
        return "REFUSED by apply_patches.py --repin (see repin.log); the tree stays installed"
    run.state["pin_advanced"] = "REPINNED" in ANSI.sub("", out)
    return ("pin advanced, commit pending (patches/patches.json)" if run.state["pin_advanced"]
            else "pin already current")


def rollback(run, fa):
    """Put the live tree back to the snapshot byte for byte, then rebuild it."""
    snap, log = run.dir / "snapshot", run.log("rollback")
    head = (snap / "head").read_text().strip()
    if sh(["git", "-C", fa, "reset", "--quiet", "--hard", head], log=log)[0] != 0:
        return f"FAILED at `git reset --hard {head[:9]}`"
    if scoped_clean(fa, log) != 0:
        return "FAILED at the scoped git clean"
    if (snap / "local.diff").stat().st_size and sh(
            ["git", "-C", fa, "apply", "--binary", snap / "local.diff"], log=log)[0] != 0:
        return "FAILED: the snapshot diff did not apply"
    try:
        with tarfile.open(snap / "untracked.tgz") as tf:
            tf.extractall(fa)
    except (OSError, tarfile.TarError) as e:
        return f"FAILED: untracked files not restored ({e})"
    _, diff = sh(["git", "-C", fa, *DIFF], raw=True)
    if hashlib.sha256(diff).hexdigest() != run.state.get("diff_sha"):
        return "FAILED: the restored diff does not match the snapshot"
    if rebuild_live(fa, log) != 0:
        return "FAILED: the restored tree did not rebuild (see rollback.log)"
    return f"restored to {head[:9]} + snapshot diff (sha matches), rebuilt"


# --------------------------------------------------------------------------- modes
def preflight(fa, data, run=None):
    """Everything that decides whether to start. Raises Stop; returns the target sha."""
    if not (Path(fa) / ".git").exists():
        raise Stop(REFUSED, f"{fa} is not a git clone")
    if game_running():
        raise Stop(DEFERRED, "the game is running; a reinstall would land under the player")
    if run is not None:                          # resuming: the target is already fixed
        return run.state["target"]
    ok, why = fetch(fa, timeout=120)
    if not ok:
        raise Stop(DEFERRED, f"git fetch failed: {why.splitlines()[-1] if why else 'no output'}")
    target = git(fa, "rev-parse", "origin/main")[1]
    head = git(fa, "rev-parse", "HEAD")[1]
    if git(fa, "symbolic-ref", "HEAD")[1] != "refs/heads/main":
        raise Stop(REFUSED, "the tree is not on branch main")
    if git(fa, "merge-base", "--is-ancestor", head, target)[0] != 0:
        raise Stop(REFUSED, f"HEAD {head[:9]} is not an ancestor of origin/main: local commits")
    bad = foreign_changes(fa, data)
    if bad:
        raise Stop(REFUSED, f"{len(bad)} local change(s) the installer did not make: "
                            f"{', '.join(bad[:5])}")
    if build_mode(fa)[0] is None:
        raise Stop(REFUSED, "the tree is not configured (no mk/extra.mk); build it once by hand")
    return target


def noop(fa, target, pdir, data):
    """Upstream has not moved past the live tree and every record is installed."""
    if git(fa, "rev-parse", "HEAD")[1] != target:
        return False
    _, out = sh([sys.executable, Path(pdir) / "apply_patches.py", fa, "--status"])
    return all(s == "ALREADY" for s in parse_status(out, data).values())


def cmd_run(args):
    pdir = ROOT / "patches"
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("DEFERRED: another upstream-sync run holds the lock")
        return DEFERRED
    fa = str(Path(args.fa).resolve())
    data = load_patches(pdir)
    run = current_run()
    if run is not None and run.state.get("fa") != fa:
        print(f"REFUSED: an unfinished run for {run.state.get('fa')} is pending: {run.dir}")
        return REFUSED
    last = read_json(STATE / "LAST") or {}
    try:
        target = preflight(fa, data, run)
    except Stop as s:
        word = "DEFERRED" if s.code == DEFERRED else "REFUSED"
        print(f"{word}: {s.summary}")
        if s.code == DEFERRED:
            write_json(STATE / "LAST", dict(last, deferred=s.summary, deferred_at=now()))
        else:
            write_json(STATE / "LAST", {"result": word, "exit": s.code, "seen": False,
                                        "summary": s.summary, "ended": now(), "run": None})
        return s.code
    last.pop("deferred", None)

    if run is None:
        if not args.force and noop(fa, target, pdir, data):
            print(f"OK-NOOP: {fa} is at origin/main {target[:9]} and every record is installed")
            write_json(STATE / "LAST", dict(last, checked=now()))
            return OK
        key = f"{target}:{sha256(pdir / 'patches.json')}"
        if str(last.get("result", "")).startswith("FAILED") and last.get("key") == key \
                and not args.force:
            print(f"FAILED (nothing changed since {last.get('ended')}): {last.get('summary')}\n"
                  f"report: {last.get('run')}/REPORT.md  (--force retries)")
            return FAILED
        run = Run.new("run", fa=fa, target=target, pin=data["upstream"]["commit"],
                      old_head=git(fa, "rev-parse", "HEAD")[1], key=key,
                      stash=git(fa, "stash", "list")[1])
        (STATE / "current").write_text(str(run.dir) + "\n")
    else:
        print(f"resuming {run.dir}")
    return drive(run, fa, pdir, data, target, args)


def drive(run, fa, pdir, data, target, args):
    if run.state.get("rollback_needed"):
        return do_rollback(run, fa, "resumed an interrupted rollback")
    steps = {
        "prove": lambda: phase_prove(run, fa, pdir, data, target),
        "snapshot": lambda: phase_snapshot(run, fa),
        "promote": lambda: phase_promote(run, fa, target),
        "install": lambda: phase_install(run, fa, args.install_cmd),
        "selftest": lambda: phase_selftest(run, fa),
        "currency": lambda: phase_currency(run, fa),
        "render": lambda: phase_render(run, fa),
        "repin": lambda: phase_repin(run, fa, args.no_repin),
    }
    for name in PHASES:
        if run.done(name):
            continue
        print(f"[{name}] ...", flush=True)
        run.mark(name, "running")
        try:
            detail = steps[name]()
            if git(fa, "stash", "list")[1] != run.state["stash"]:
                raise Stop(FAILED, "the repo's stash list changed")
        except Stop as s:
            run.mark(name, "failed", s.summary)
            if run.done("snapshot") and name in LIVE_FAILS_ROLL_BACK:
                return do_rollback(run, fa, f"{name}: {s.summary}")
            where = ("live tree updated and installed" if run.done("promote")
                     else "live tree untouched")
            return finish(run, s.code, "FAILED", f"{name}: {s.summary} ({where})")
        run.mark(name, "ok", detail)
        print(f"[{name}] {detail}", flush=True)
    if run.state.get("pin_advanced"):
        return finish(run, OK, "OK", f"synced to {target[:9]}; pin advanced, commit pending")
    if run.state.get("review_pending"):
        return finish(run, OK, "OK-REVIEW", f"synced to {target[:9]}; pin NOT advanced: "
                                            f"at-risk files need review, then --repin")
    return finish(run, OK, "OK", f"synced to {target[:9]}")


def do_rollback(run, fa, why):
    run.state["rollback_needed"] = True
    run.save()
    outcome = rollback(run, fa)
    run.state.update(rollback=outcome, rollback_needed=False)
    if outcome.startswith("FAILED"):
        return finish(run, ROLLBACK_FAILED, "ROLLBACK-FAILED",
                      f"{why}; rollback {outcome} -- {fa} needs a person")
    return finish(run, FAILED, "FAILED", f"{why}; rolled back ({outcome})")


def cmd_prove(args):
    pdir = Path(args.patches).resolve()
    fa = str(Path(args.fa).resolve())
    data = load_patches(pdir)
    ok, why = fetch(fa, timeout=120)
    if not ok:
        print(f"DEFERRED: git fetch failed: {why.strip()}")
        return DEFERRED
    target = git(fa, "rev-parse", "origin/main")[1]
    run = Run.new("prove", fa=fa, target=target, pin=data["upstream"]["commit"],
                  old_head=git(fa, "rev-parse", "HEAD")[1], patches=str(pdir))
    run.mark("prove", "running")
    try:
        detail = phase_prove(run, fa, pdir, data, target)
    except Stop as s:
        run.mark("prove", "failed", s.summary)
        return finish(run, s.code, "FAILED", s.summary)
    run.mark("prove", "ok", detail)
    return finish(run, OK, "OK-REVIEW" if run.state.get("at_risk") else "OK", detail)


def nudge_line(fa, data):
    """One line when something needs the user, else None."""
    parts = []
    cur = current_run()
    if cur is not None:
        running = [n for n, p in cur.state["phases"].items() if p.get("status") == "running"]
        parts.append(f"upstream-sync run in progress ({', '.join(running) or 'starting'}): {cur.dir}")
    last = read_json(STATE / "LAST") or {}
    res = last.get("result", "")
    if res in ("FAILED", "ROLLBACK-FAILED", "REFUSED"):
        parts.append(f"upstream-sync {res} {str(last.get('ended', ''))[:16]}: {last.get('summary')}"
                     + (f" -- report {last['run']}/REPORT.md" if last.get("run") else ""))
    elif res and not last.get("seen"):
        parts.append(f"upstream-sync {res}: {last.get('summary')}")
        write_json(STATE / "LAST", dict(last, seen=True))
    # A repin this process wrote, not yet committed: always this repo's own patches.json.
    rc, committed = sh(["git", "-C", ROOT, "show", "HEAD:patches/patches.json"])
    if rc == 0:
        try:
            cpin = json.loads(committed)["upstream"]["commit"]
            wpin = load_patches(ROOT / "patches")["upstream"]["commit"]
            if cpin != wpin:
                parts.append(f"pin {wpin[:9]} in patches.json is not committed "
                             f"(committed pin {cpin[:9]}): commit pending")
        except (ValueError, KeyError):
            pass
    if cur is None:
        fh = Path(fa) / ".git" / "FETCH_HEAD"
        if not fh.is_file() or time.time() - fh.stat().st_mtime > NUDGE_FETCH_EVERY:
            fetch(fa, timeout=5)
        head = git(fa, "rev-parse", "HEAD")[1]
        up = git(fa, "rev-parse", "origin/main")[1]
        if head and up and head != up:
            n = git(fa, "rev-list", "--count", f"{head}..{up}")[1]
            commits, _ = upstream_watch(fa, data)
            parts.append(f"upstream moved: {fa} is {n} commit(s) behind origin/main, "
                         f"{len(commits)} since the pin touch anchored files; sync pending "
                         f"(timer, or /upstream-sync run)"
                         + (f"; last attempt deferred: {last['deferred']}" if last.get("deferred") else ""))
    return " | ".join(parts) or None


def cmd_check(args):
    pdir = Path(args.patches).resolve()
    fa = str(Path(args.fa).resolve())
    if args.nudge:
        try:
            line = nudge_line(fa, load_patches(pdir))
            if line:
                print(line)
        except Exception:                        # a session start must never fail
            pass
        return OK
    data = load_patches(pdir)
    ok, why = fetch(fa, timeout=30)
    head = git(fa, "rev-parse", "HEAD")[1]
    up = git(fa, "rev-parse", "origin/main")[1]
    pin = data["upstream"]["commit"]
    print(f"fetch:       {'ok' if ok else 'FAILED (' + why.strip() + ') -- showing the last fetched state'}")
    print(f"live HEAD:   {head[:9]}  ({fa})")
    print(f"origin/main: {up[:9]}  ({git(fa, 'rev-list', '--count', f'{head}..{up}')[1]} commit(s) ahead of HEAD)")
    print(f"pin:         {pin[:9]}  ({data['upstream'].get('date', '?')})")
    commits, files = upstream_watch(fa, data)
    print(f"upstream watch ({pin[:9]}..origin/main, anchored files): {len(commits)} commit(s)")
    for c in commits:
        print(f"    {c}")
    for f in files:
        print(f"    at risk: {f}")
    last = read_json(STATE / "LAST")
    print(f"last run:    {last.get('result')} {last.get('ended', '')} -- {last.get('summary')}"
          if last else "last run:    none recorded")
    print("next:        " + ("nothing to do" if head == up else
                             "`python3 tools/upstream_sync.py run` (or wait for the timer)"))
    return OK


def cmd_status(args):
    cur = current_run()
    last = read_json(STATE / "LAST")
    if cur is None and not last:
        print("no runs recorded in", STATE)
        return OK
    run = cur or (Run.load(last["run"]) if last.get("run") else None)
    if last:
        print(f"last result: {last.get('result')} (exit {last.get('exit')}) {last.get('ended', '')}: "
              f"{last.get('summary')}")
        if last.get("checked"):
            print(f"last no-op check: {last['checked']}")
        if last.get("deferred"):
            print(f"last deferral: {last.get('deferred_at')}: {last['deferred']}")
    if run is not None:
        print(f"{'IN PROGRESS' if cur else 'run'}: {run.dir}")
        for name in PHASES:
            p = run.state["phases"].get(name)
            print(f"  {name:<9} {p['status'] if p else '-':<8} {(p or {}).get('detail', '')}")
        if run.state.get("rollback"):
            print(f"  rollback  {run.state['rollback']}")
    return OK


def unit_dest(args):
    return Path(args.dest) if args.dest else (
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user")


def cmd_install_timer(args):
    dest = unit_dest(args)
    dest.mkdir(parents=True, exist_ok=True)
    path = ":".join(dict.fromkeys([str(Path(sys.executable).parent), "/usr/local/bin",
                                   "/usr/bin", "/bin"]))
    for name in UNITS:
        text = (ROOT / "tools/systemd" / f"{name}.in").read_text()
        text = (text.replace("@ROOT@", str(ROOT)).replace("@PYTHON@", sys.executable)
                .replace("@PATH@", path).replace("@FA_DIR@", str(Path(args.fa).resolve())))
        with open(dest / name, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print(f"wrote {dest / name}")
    if not args.dest:
        sh(["systemctl", "--user", "daemon-reload"])
    print(f"NOT enabled. To enable:  systemctl --user enable --now {UNITS[1]}\n"
          f"Check it:   systemctl --user list-timers {UNITS[1]}")
    return OK


def cmd_remove_timer(args):
    dest = unit_dest(args)
    if not args.dest:
        sh(["systemctl", "--user", "disable", "--now", UNITS[1]])
    for name in UNITS:
        if (dest / name).is_file():
            (dest / name).unlink()
            print(f"removed {dest / name}")
    if not args.dest:
        sh(["systemctl", "--user", "daemon-reload"])
    return OK


def main(argv):
    ap = argparse.ArgumentParser(prog="upstream_sync.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("mode", choices=["check", "prove", "run", "status", "install-timer", "remove-timer"])
    ap.add_argument("--fa", default=str(DEFAULT_FA), help="FAangband clone (default %(default)s)")
    ap.add_argument("--patches", default=str(ROOT / "patches"),
                    help="directory holding apply_patches.py + patches.json (check/prove only)")
    ap.add_argument("--nudge", action="store_true", help="check: one line or nothing, always exit 0")
    ap.add_argument("--no-repin", action="store_true", help="run: never write patches.json")
    ap.add_argument("--force", action="store_true", help="run: retry a FAILED target, or re-run a no-op")
    ap.add_argument("--install-cmd", help="run: replaces `./install.sh <FA>` (run from the repo root)")
    ap.add_argument("--dest", help="install-timer/remove-timer: unit directory (default ~/.config/systemd/user)")
    args = ap.parse_args(argv)
    if args.mode == "run" and Path(args.patches).resolve() != (ROOT / "patches").resolve():
        print("--patches is for check/prove: a run installs with this repo's patches/", file=sys.stderr)
        return USAGE
    return {"check": cmd_check, "prove": cmd_prove, "run": cmd_run, "status": cmd_status,
            "install-timer": cmd_install_timer, "remove-timer": cmd_remove_timer}[args.mode](args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
