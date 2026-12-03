#!/usr/bin/env python3
"""Two install-time guards for the files install.sh / install.ps1 overwrite or leave behind.

    python3 tools/install_guard.py help-drift <FA_DIR> <HELP_DIR> [--base REV]
    python3 tools/install_guard.py prune-deployed <DEPLOYED_DIR> <MAKEFILE>

Both installers call these, so the logic lives once, here, rather than twice in
two shells the twin check can only compare step by step.

help-drift -- step 3 copies every dist/help/<f> over <FA_DIR>/lib/help/<f>.
For the files upstream FAangband also ships, that copy silently reverts any
upstream edit our copy does not carry yet (DEF-Q-008: five punctuation fixes in
symbols.txt, pulled in at c4ee2ce24, undone by every install). So before the
copy, for each such file this compares upstream's version at the pinned
baseline (patches.json upstream.commit, or --base) with upstream's version at
the tree's HEAD, both read from git's object store so a patched or installed
working tree cannot mask it. When upstream changed the file, a three-way merge
(ours, base, HEAD) decides whether our copy already carries the change:

  carried  the merge leaves our copy unchanged -- named on one line, no action.
  REVERTS  the merge would change our copy, or conflicts -- named loudly, with
           the help-source/<f> that help-docs-lead must reconcile.

Exit 0 = nothing reverted, 3 = at least one file REVERTS (not 1, which is
also what a Python traceback exits with), 2 = SKIPPED: no git, not a
repository, no readable pin, the baseline commit is not in the tree, or HEAD
does not descend from it (a tree behind the pin would otherwise read upstream's
history backwards and report our newer copy as a revert). A skip is printed as
a skip, never as a pass: comparing HEAD with itself would always pass.

What it cannot see: an upstream change made BEFORE the baseline. The pin
advances only by `apply_patches.py --repin`, so a repin taken before help is
reconciled moves the baseline past the edit and this check goes quiet on it.
Run it against the outgoing pin (--base) before repinning.

prune-deployed -- `make install` copies the tileset's Makefile DATA files into
<libdatadir>/tiles/<dir>/ and never removes anything, so a file a previous
build deployed and this build no longer emits stays there forever (the
per-gender xtra-fai-male/-female.prf of a pre-2026-07 build). The directory is
ours and wholly generated, so after a successful `make install` every regular
file in it that the DATA list does not name is removed. Run-in-place trees need
no prune: step 3 replaces lib/tiles/<dir>/ wholesale.

Python 3.6+, standard library only, and git (already optional for the
installers' step 1). Writes nothing outside a temp directory except the files
prune-deployed removes.
"""
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIPE = subprocess.PIPE


class Skip(Exception):
    """The check could not run. Reported as SKIPPED, never as a pass."""


def _git(fa, *args):
    # stdout=/stderr=PIPE, not capture_output=: that argument is 3.7+.
    try:
        return subprocess.run(["git", "-C", str(fa), *args], stdout=PIPE, stderr=PIPE)
    except OSError:
        raise Skip("git not found")


def pinned_commit():
    try:
        with open(str(ROOT / "patches" / "patches.json"), encoding="utf-8") as fh:
            return json.load(fh).get("upstream", {}).get("commit", "")
    except (OSError, ValueError, AttributeError) as e:
        raise Skip("cannot read upstream.commit from patches/patches.json: {}".format(e))


def help_drift(fa, help_dir, base):
    """Classify every file in help_dir that upstream also ships.

    Returns (overridden, carried, reverts): the number of files upstream ships
    at base or HEAD, and the names upstream changed between them that our copy
    does / does not carry. Raises Skip when the comparison cannot be made.
    """
    if _git(fa, "rev-parse", "--git-dir").returncode != 0:
        raise Skip("{} is not a git repository".format(fa))
    if not base:
        raise Skip("no upstream.commit pinned in patches.json")
    for rev in (base, "HEAD"):
        if _git(fa, "cat-file", "-e", rev + "^{commit}").returncode != 0:
            raise Skip("commit {} is not in {}".format(rev, fa))
    if _git(fa, "merge-base", "--is-ancestor", base, "HEAD").returncode != 0:
        raise Skip("HEAD of {} does not descend from {} (behind or diverged)".format(fa, base[:9]))

    def upstream(rev, name):
        r = _git(fa, "show", "{}:lib/help/{}".format(rev, name))
        return r.stdout if r.returncode == 0 else None   # None = not shipped at rev

    overridden, carried, reverts = 0, [], []
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for f in sorted(p for p in Path(help_dir).iterdir() if p.is_file()):
            at_base, at_head = upstream(base, f.name), upstream("HEAD", f.name)
            if at_base is None and at_head is None:
                continue                                  # ours alone; nothing to revert
            overridden += 1
            if at_base == at_head:
                continue
            # Upstream added, edited or deleted it. An absent side merges as empty.
            ours = f.read_bytes()
            for name, data in (("ours", ours), ("base", at_base or b""), ("head", at_head or b"")):
                (tmp / name).write_bytes(data)
            m = subprocess.run(["git", "merge-file", "-p", "--quiet",
                                str(tmp / "ours"), str(tmp / "base"), str(tmp / "head")],
                               stdout=PIPE, stderr=PIPE)
            if m.returncode > 127:                        # negative = git error, not a conflict count
                raise Skip("git merge-file failed on {}: {}".format(
                    f.name, m.stderr.decode(errors="replace").strip()))
            (carried if m.returncode == 0 and m.stdout == ours else reverts).append(f.name)
    return overridden, carried, reverts


def cmd_help_drift(fa, help_dir, base):
    try:
        base = base or pinned_commit()
        overridden, carried, reverts = help_drift(Path(fa), Path(help_dir), base)
    except Skip as e:
        print("      help drift check SKIPPED: {} -- upstream edits to help files this".format(e))
        print("      install overwrites cannot be detected on this tree.")
        return 2
    span = "upstream {} -> HEAD".format(base[:9])
    if carried:
        print("      help drift ({}): changed upstream, already carried: {}".format(
            span, ", ".join(carried)))
    if not reverts:
        print("      help drift ({}): {} overridden upstream help file(s), none reverted".format(
            span, overridden))
        return 0
    print()
    print("  WARNING: upstream FAangband changed {} help file(s) that this install".format(len(reverts)))
    print("  overwrites, and the project copy does NOT carry the change ({}):".format(span))
    for name in reverts:
        print("      lib/help/{:<16} -> reconcile help-source/{}".format(name, name))
    print("  Installing anyway: tiles and patches do not depend on it, but the game's")
    print("  help will show our older text. For help-docs-lead: fold the upstream edit")
    print("  into help-source/, rebuild and reinstall. The upstream edit is:")
    print("      git -C \"{}\" diff {} HEAD -- lib/help/".format(fa, base[:9]))
    print()
    return 3


def cmd_prune_deployed(deployed, makefile):
    deployed, makefile = Path(deployed), Path(makefile)
    m = re.search(r"^DATA\s*=\s*(.+)$", makefile.read_text(encoding="utf-8"), re.M)
    data = set(m.group(1).split()) if m else set()
    # Refuse rather than empty the directory on a Makefile we cannot read, or
    # on a deployed path that is not the same tileset directory.
    if not data:
        sys.exit("prune-deployed: no DATA list in {} -- nothing removed".format(makefile))
    if deployed.name != makefile.parent.name:
        sys.exit("prune-deployed: {} is not the deployed copy of {} -- nothing removed".format(
            deployed, makefile.parent))
    if not deployed.is_dir():
        print("      nothing deployed at {} -- no stale files to remove".format(deployed))
        return 0
    stale = sorted(p for p in deployed.iterdir() if p.is_file() and p.name not in data)
    for p in stale:
        p.unlink()
        print("      removed stale {} (no longer built)".format(p))
    if not stale:
        print("      no stale files in {}".format(deployed))
    return 0


def main(argv):
    if len(argv) >= 3 and argv[0] == "help-drift":
        base = argv[argv.index("--base") + 1] if "--base" in argv[3:-1] else ""
        return cmd_help_drift(argv[1], argv[2], base)
    if len(argv) == 3 and argv[0] == "prune-deployed":
        return cmd_prune_deployed(argv[1], argv[2])
    sys.exit(__doc__.split("\n\n")[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
