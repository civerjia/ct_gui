"""Self-update from GitHub, at startup only -- without git.

    from ct import update; update.check_and_update()

ct_simple_control and backend.py call this once, when they start -- BEFORE
anything talks to hardware. It asks GitHub which commit is current; if this
copy is not that commit, it downloads that commit's files and writes every one
that differs, then restarts the running script with the same arguments, so the
new code is what actually runs.

WHY NOT git pull. It used to fast-forward a git clone, which made the update
only as healthy as the local .git: a clone inside OneDrive whose .git the sync
had damaged, or a shell without git on PATH, silently never updated again
(.218, 2026-09-25). GitHub is the truth; the local copy is made to match it,
whatever state it is in. Only the Python standard library is used.

WHAT IS WRITTEN, AND WHAT NEVER IS.
  - Only files that exist on GitHub are written. calibration/, state/, logs/,
    recordings, run reports and your own *_local.py scripts are never touched.
  - A file whose content differs is overwritten; if it had been EDITED here
    (it matches neither the new version nor the one last installed), the old
    content is first copied to logs/update_backup/<time>/ -- nothing is lost
    without a trace.
  - A file that GitHub no longer has, and that the last update installed, is
    MOVED into that backup (a stale module could otherwise shadow a new one).
  - .ct_version (commit + per-file hashes of what was installed) records the
    installed version.

SKIPPED -- each says why, nothing is silent:
  - CT_NO_AUTO_UPDATE=1                 (by request)
  - the development copy: this directory sits inside a larger git repository
    (the firmware repo's tools/ct_gui) -- it is the SOURCE of what goes to
    GitHub and must never be overwritten from it
  - GitHub unreachable / timed out      -> warn, carry on with the code here
  - an interactive session (python -i, IPython, Jupyter) -> update the files,
    then ask for a manual restart: the interpreter's state cannot be carried

It never updates mid-session. The restarted process gets CT_UPDATED=<commit>:
if GitHub still names that same commit and the files still do not match, it
stops there instead of updating and restarting in a loop. Any other commit is
updated normally, so a leftover flag can never block a later update.

Every update, skip and failure is appended to logs/update.log (time, host, the
script that started it) -- readable from another machine through the backend:
ct.read_log("update.log"). An up-to-date check prints one line
("[ct_update] up to date (<commit>)") and writes nothing to the log.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from ct.failures import note_failure  # noqa: E402
from ct import settings  # noqa: E402  (every CT_* setting: ct/settings.py)

REPO_DIR = Path(__file__).resolve().parents[1]
"""the repository root (this file is ct/update.py)"""
SHORT_SHA_LEN = 7
"""Characters of a commit hash shown and compared. source: git's default abbreviation. unit: characters."""
TREE_HASH_LEN = 10
"""Characters of the tree hash reported by version(). source: design choice. unit: characters."""
GIT_LS_TIMEOUT_S = 10.0
"""Timeout of `git ls-files`. source: design choice. unit: s."""
GIT_REV_TIMEOUT_S = 5.0
"""Timeout of `git rev-parse`. source: design choice. unit: s."""
EXIT_SIGINT = 130
"""Exit status of a process ended by Ctrl-C. source: POSIX shells, 128 + SIGINT(2). unit: exit code."""
PIP_TAIL_CHARS = 400
"""Characters of pip's output kept in the failure message. source: design choice. unit: characters."""
WRITE_ATTEMPTS = 10
"""Tries to write one file while a sync client may hold it open. source: design choice. unit: tries."""
WRITE_RETRY_S = 0.3
"""Pause between write tries. source: design choice. unit: s."""
BACKED_UP_SHOWN = 8
"""Backed-up file names listed in the update message. source: design choice. unit: files."""
GITHUB_REPO = settings.get('CT_UPDATE_REPO')
"""GitHub repository the updater follows (CT_UPDATE_REPO overrides). source: the ct_gui public repository."""
GITHUB_BRANCH = settings.get('CT_UPDATE_BRANCH')
"""Branch the updater follows (CT_UPDATE_BRANCH overrides). source: the ct_gui public repository."""
FETCH_TIMEOUT_S = 5.0
"""Timeout of a version-check request. source: design choice. unit: s."""
DOWNLOAD_TIMEOUT_S = 60.0
"""Timeout of the update download. source: design choice. unit: s."""
MANIFEST = REPO_DIR / ".ct_version"
"""File recording the installed version."""
UPDATE_LOG = REPO_DIR / "logs" / "update.log"
"""Log of update attempts."""
BACKUP_DIR = REPO_DIR / "logs" / "update_backup"
"""Where replaced files are backed up before an update."""


def _record(msg: str) -> None:
    """Append one line to logs/update.log. Never raises: a log that cannot be
    written must not stop the script it is describing."""
    try:
        UPDATE_LOG.parent.mkdir(parents=True, exist_ok=True)
        script = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "(interactive)"
        with open(UPDATE_LOG, "a", encoding="utf-8") as fh:
            for i, line in enumerate(msg.splitlines() or [""]):
                prefix = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} {socket.gethostname()} {script}: "
                          if i == 0 else "    ")
                fh.write(prefix + line.strip() + "\n")
    except OSError:
        pass


# Everything this process said about updating, for the backend to repeat in
# backend.log (update runs before the backend's logging is set up), and the
# reason the last update did NOT happen, for the GUI. An update that did not
# apply must never be silent: console, update.log, backend.log and the GUI.
RUN_MESSAGES: list[tuple[str, str]] = []
"""(level "info"|"warning", text)"""
LAST_UPDATE_PROBLEM: str | None = None
"""The last update problem, if any."""


def _warn(msg: str, level: str = "info") -> None:
    print(f"[ct_update] {msg}", file=sys.stderr)
    _record(msg)
    RUN_MESSAGES.append((level, msg))


def _fail(msg: str) -> None:
    """An update that should have happened did not -- say it everywhere."""
    global LAST_UPDATE_PROBLEM
    LAST_UPDATE_PROBLEM = msg
    _warn("UPDATE FAILED: " + msg, level="warning")


# ---- what is installed here -------------------------------------------------

def _sha(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _manifest() -> dict:
    try:
        m = json.loads(MANIFEST.read_text(encoding="utf-8"))
        return m if isinstance(m, dict) and isinstance(m.get("files"), dict) else {}
    except (OSError, ValueError):
        return {}


def _is_dev_copy() -> bool:
    """This directory is inside a larger git repository and is not a repo of
    its own: the development copy, the source of what goes to GitHub."""
    if (REPO_DIR / ".git").exists():
        return False
    return any((p / ".git").exists() for p in REPO_DIR.parents)


def _git_files() -> list[str] | None:
    """The tracked files under this directory, via git -- the dev copy only."""
    try:
        r = subprocess.run(["git", "-C", str(REPO_DIR), "ls-files", "-z", "--", "."],
                           capture_output=True, timeout=GIT_LS_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return [f for f in r.stdout.decode("utf-8", "replace").split("\0") if f]


def version() -> dict:
    """{"commit", "tree", "dirty"} of the code in this directory.

    "tree" is a hash of the CONTENT of the published files (path + bytes), so
    two copies with the same code have the same tree however they got it --
    installed from a GitHub download, or the development copy the public repo
    is split out of (whose commit hashes differ). Compare versions by "tree";
    "commit" is for display. "dirty": a file differs from what was installed."""
    m = _manifest()
    files = list(m.get("files") or {}) if m else (_git_files() or [])
    h = hashlib.sha1()
    dirty = False
    for rel in sorted(files):
        try:
            fs = _sha((REPO_DIR / rel).read_bytes())
        except OSError:
            fs = "missing"
        h.update(f"{rel}\0{fs}\n".encode())
        if m and m["files"].get(rel) != fs:
            dirty = True
    commit = (m.get("commit") or "")[:SHORT_SHA_LEN] or None
    if commit is None and _is_dev_copy():
        try:
            r = subprocess.run(["git", "-C", str(REPO_DIR), "rev-parse", "--short", "HEAD"],
                               capture_output=True, text=True, timeout=GIT_REV_TIMEOUT_S, encoding="utf-8", errors="replace")
            commit = r.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            pass
    return {"commit": commit, "tree": h.hexdigest()[:TREE_HASH_LEN] if files else None, "dirty": dirty}


# ---- restart ----------------------------------------------------------------

_CHILD_ENV = "CT_RESTART_CHILD"
"""Environment variable marking the restarted child process."""
_RESTART_CODE = 75
"""a child exiting with this asks its parent to start it again
source: sysexits.h EX_TEMPFAIL. unit: process exit code."""
# The child's CT_* environment for the next run (CT_RECONNECT, CT_UPDATED, ...),
# handed to the parent that starts it: the parent's own environment is the one
# from when the window was first started and must not be reused as it is.
_RESTART_ENV = REPO_DIR / "logs" / ".restart_env.json"
"""The child's CT_* environment saved for the next run, see the note above."""


def _ct_env(env) -> dict:
    return {k: v for k, v in env.items() if k.startswith("CT_")}


def _next_child_env() -> dict:
    """The environment for the next child: the parent's, with its CT_* vars
    replaced by the ones the exiting child asked for."""
    try:
        want = json.loads(_RESTART_ENV.read_text(encoding="utf-8"))
        _RESTART_ENV.unlink()
    except (OSError, ValueError):
        want = None
    env = dict(os.environ)
    if isinstance(want, dict):
        for k in _ct_env(env):
            del env[k]
        env.update({str(k): str(v) for k, v in want.items()})
    env[_CHILD_ENV] = "1"
    return env


def restart_in_place() -> None:
    """Run this program again, in the SAME terminal window, and never return.

    POSIX: os.execv replaces the process -- same PID, same window.
    Windows: os.execv is only emulated there -- it starts a NEW process and
    the old one exits, so cmd/PowerShell sees the program as finished, prints
    its prompt, and Ctrl-C / closing the window no longer reliably reach the
    new one; started any other way it can end up with no window at all. So on
    Windows the old process starts the new one as its child in the same
    console and WAITS for it, exiting with its code: the window keeps showing
    one running program. The caller must already have let go of every socket.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    argv = [sys.executable, *sys.argv]
    # CT_RESTART_AS_CHILD=1 takes the Windows path anywhere (to test it).
    if os.name == "nt" or settings.get('CT_RESTART_AS_CHILD'):
        if settings.get(_CHILD_ENV):
            # Already the child of the process that owns the window: ask IT to
            # start the next one, rather than nesting a grandchild -- every
            # restart would otherwise leave one more process waiting.
            try:
                _RESTART_ENV.parent.mkdir(parents=True, exist_ok=True)
                _RESTART_ENV.write_text(json.dumps(_ct_env(os.environ)), encoding="utf-8")
            except OSError as exc:
                print(f"[ct_update] could not hand the restart settings over ({exc}); "
                      f"the next run starts with the window's original ones", file=sys.stderr)
            os._exit(_RESTART_CODE)
        env = dict(os.environ, **{_CHILD_ENV: "1"})
        while True:
            try:
                rc = subprocess.call(argv, env=env)
            except KeyboardInterrupt:
                rc = EXIT_SIGINT
            if rc != _RESTART_CODE:
                os._exit(rc)
            env = _next_child_env()
    os.execv(sys.executable, argv)


def _interactive() -> bool:
    return (hasattr(sys, "ps1") or "IPython" in sys.modules or "ipykernel" in sys.modules
            or not sys.argv or sys.argv[0] in ("", "-c"))


# ---- GitHub -----------------------------------------------------------------

_SSL_CTX: list = []
"""Cached SSL context (one element once built)."""


def _ssl_context() -> ssl.SSLContext | None:
    """On Windows: trust only the ROOT store, not the "CA" (intermediate)
    store Python also loads by default.

    2026-10-27, the rig PC: Windows had cached, in the current user's CA store, a
    USERTrust ECC certificate cross-signed by "AAA Certificate Services" --
    a root that machine does not have. OpenSSL 1.1.1 built GitHub's chain
    through that cached copy and failed ("unable to get issuer certificate");
    Windows drops and re-caches it, so the update check passed or failed by
    the hour. GitHub sends its whole chain up to the self-signed USERTrust
    ECC root, which IS in ROOT, so the ROOT store alone verifies it every
    time. Verification and hostname checks stay on. Anything that goes wrong
    building this falls back to Python's default context (None)."""
    if _SSL_CTX:
        return _SSL_CTX[0]
    ctx = None
    if sys.platform == "win32":
        try:
            ders = [c for c, enc, trust in ssl.enum_certificates("ROOT")
                    if enc == "x509_asn" and (trust is True or "1.3.6.1.5.5.7.3.1" in trust)]
            if ders:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)   # CERT_REQUIRED + check_hostname
                ctx.load_verify_locations(cadata=b"".join(ders))
        except Exception as exc:
            note_failure("_ssl_context: ssl.enum_certificates", exc)
            ctx = None
    _SSL_CTX.append(ctx)
    return ctx


def _http(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "ct_gui-update",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
        return r.read()


def _latest_commit() -> str:
    data = json.loads(_http(f"https://api.github.com/repos/{GITHUB_REPO}/commits/{GITHUB_BRANCH}",
                            FETCH_TIMEOUT_S))
    return str(data["sha"])


def _download(sha: str) -> dict[str, bytes]:
    """{relative path: bytes} of every file in that commit."""
    raw = _http(f"https://codeload.github.com/{GITHUB_REPO}/zip/{sha}", DOWNLOAD_TIMEOUT_S)
    files: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for name in z.namelist():
            if name.endswith("/") or "/" not in name:
                continue
            rel = name.split("/", 1)[1]          # strip "<repo>-<sha>/"
            if rel:
                files[rel] = z.read(name)
    return files


# ---- dependencies -------------------------------------------------------------
# An update that needs a package the other machine does not have used to land
# anyway, and the program then failed to import there (2026-10-05: `requests`
# in ct/client/_base.py). Now the NEW version's requirements.txt is checked
# before its files are written: missing packages are installed with this
# interpreter's pip, and if that fails the update is not applied -- the
# current version keeps running and says why. Lines marked OPTIONAL are not
# required. CT_NO_AUTO_INSTALL=1: check only, never install.
PIP_TIMEOUT_S = 600.0
"""Timeout of the dependency install. source: design choice. unit: s."""


def required_specs(text: str | bytes | None) -> list[tuple[str, str]]:
    """[(spec, distribution name)] from requirements.txt, OPTIONAL lines left out."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    out = []
    for line in (text or "").splitlines():
        if "OPTIONAL" in line.upper():
            continue
        spec = line.split("#", 1)[0].strip()
        if not spec or spec.startswith("-"):
            continue
        name = spec
        for sep in ("[", "=", "<", ">", "!", "~", ";", " "):
            name = name.split(sep, 1)[0]
        if name:
            out.append((spec, name))
    return out


def missing_specs(specs) -> list[str]:
    """The specs whose distribution is not installed for THIS interpreter.
    Presence only -- a version pin is passed to pip when installing."""
    from importlib import metadata
    missing = []
    for spec, name in specs:
        try:
            metadata.version(name)
        except metadata.PackageNotFoundError:
            missing.append(spec)
    return missing


def ensure_requirements(text, what: str) -> str | None:
    """None when every required package is there (installing what is missing
    if allowed), else why not -- for the caller to refuse the update."""
    missing = missing_specs(required_specs(text))
    if not missing:
        return None
    if settings.get('CT_NO_AUTO_INSTALL'):
        return f"{what} needs {', '.join(missing)}, not installed (CT_NO_AUTO_INSTALL is set)"
    _warn(f"{what} needs {', '.join(missing)} -- installing with {sys.executable} -m pip")
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                            *missing], capture_output=True, text=True, timeout=PIP_TIMEOUT_S, encoding="utf-8", errors="replace")
        ok, tail = r.returncode == 0, (r.stderr or r.stdout or "").strip()[-PIP_TAIL_CHARS:]
    except (OSError, subprocess.SubprocessError) as exc:
        ok, tail = False, f"{type(exc).__name__}: {exc}"
    still = missing_specs(required_specs(text))
    if ok and not still:
        _warn(f"installed {', '.join(missing)}")
        return None
    why = (f"{what} needs {', '.join(still or missing)}; installing failed"
           + (f": {tail}" if tail else "") + f". Install it by hand: "
           f"{sys.executable} -m pip install {' '.join(still or missing)}")
    return why


def _write(path: Path, data: bytes) -> None:
    """Write, retrying briefly: a sync client (OneDrive) can hold a file open."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(WRITE_ATTEMPTS):
        try:
            tmp = path.with_name(path.name + ".ct_update_tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
            return
        except OSError:
            if attempt == WRITE_ATTEMPTS - 1:
                raise
            time.sleep(WRITE_RETRY_S)


def apply_update(sha: str, files: dict[str, bytes]) -> dict:
    """Make this directory match `files` (one commit). Returns what changed."""
    old = _manifest()
    old_files = old.get("files") or {}
    stamp = time.strftime("%Y%m%d_%H%M%S")
    changed, backed_up, removed = [], [], []

    def backup(rel: str) -> None:
        src = REPO_DIR / rel
        dst = BACKUP_DIR / stamp / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        backed_up.append(rel)

    for rel, data in sorted(files.items()):
        target = REPO_DIR / rel
        new_sha = _sha(data)
        try:
            cur = target.read_bytes()
        except OSError:
            cur = None
        if cur is not None and _sha(cur) == new_sha:
            continue
        # Edited here = matches neither the new file nor what was installed.
        if cur is not None and old_files.get(rel) != _sha(cur):
            backup(rel)
        _write(target, data)
        changed.append(rel)
    for rel in sorted(set(old_files) - set(files)):
        target = REPO_DIR / rel
        if target.exists():
            backup(rel)
            target.unlink()
            removed.append(rel)
    MANIFEST.write_text(json.dumps({"commit": sha, "installed": time.strftime("%Y-%m-%d %H:%M:%S"),
                                    "files": {rel: _sha(d) for rel, d in files.items()}},
                                   indent=1), encoding="utf-8")
    return {"changed": changed, "backed_up": backed_up, "removed": removed,
            "backup_dir": str(BACKUP_DIR / stamp) if backed_up else None}


def remote_check(running_commit: str | None) -> dict:
    """Is there a newer commit on GitHub than the code this process RUNS?
    Asks GitHub for the branch head only -- nothing is downloaded or written;
    applying it is still a restart (check_and_update at start-up).
    running_commit: the short sha recorded at start-up (version()["commit"])."""
    if _is_dev_copy():
        # The development copy is the source GitHub is split out of: its
        # commit hashes never match the public repo's, so there is nothing
        # meaningful to compare.
        return {"ok": True, "available": False, "dev_copy": True}
    sha = _latest_commit()
    cur = (running_commit or "")[:SHORT_SHA_LEN] or None
    return {"ok": True, "latest": sha[:SHORT_SHA_LEN], "current": cur,
            "available": cur is None or not sha.startswith(cur),
            # Why the last update was NOT applied in this process (missing
            # package, download or write failure), so the GUI says so instead
            # of offering it forever.
            "problem": LAST_UPDATE_PROBLEM}


def check_and_update() -> None:
    just_updated_to = os.environ.pop("CT_UPDATED", "")
    if settings.get('CT_NO_AUTO_UPDATE'):
        print("[ct_update] update check off (CT_NO_AUTO_UPDATE)", file=sys.stderr)
        return
    if _is_dev_copy():
        return        # the development copy: the source of GitHub, never overwritten from it
    # The code ALREADY here may need something this interpreter lacks (an
    # update written before this check existed, or a different Python).
    try:
        here = (REPO_DIR / "requirements.txt").read_text(encoding="utf-8")
    except OSError:
        here = ""
    why = ensure_requirements(here, "the code here")
    if why:
        _fail(f"the installed version cannot run here: {why}")
    try:
        sha = _latest_commit()
    except (OSError, ValueError, KeyError, urllib.error.URLError) as exc:
        _warn(f"update check skipped: could not reach GitHub ({type(exc).__name__}: {exc}) -- "
              f"carrying on with the code here")
        return
    m = _manifest()
    ver = version()
    if m.get("commit") == sha and not ver["dirty"]:
        print(f"[ct_update] up to date ({sha[:SHORT_SHA_LEN]})", file=sys.stderr)   # not logged: every start
        return
    if just_updated_to == sha:
        _fail(f"just updated to {sha[:SHORT_SHA_LEN]} but the files here still do not match it -- "
              f"not updating again (check logs/update.log and the folder's permissions)")
        return
    try:
        files = _download(sha)
    except (OSError, ValueError, zipfile.BadZipFile, urllib.error.URLError) as exc:
        _fail(f"update check found {sha[:SHORT_SHA_LEN]} but the download failed ({type(exc).__name__}: {exc}) -- "
              f"carrying on with the code here")
        return
    # The NEW version's dependencies, before a single file of it is written.
    why = ensure_requirements(files.get("requirements.txt"), f"version {sha[:SHORT_SHA_LEN]}")
    if why:
        _fail(f"update to {sha[:SHORT_SHA_LEN]} NOT applied -- {why}. Carrying on with "
              f"{(m.get('commit') or '')[:SHORT_SHA_LEN] or 'the code here'}.")
        return
    try:
        res = apply_update(sha, files)
    except OSError as exc:
        _fail(f"update to {sha[:SHORT_SHA_LEN]} failed while writing files ({exc}) -- some files may be "
              f"new and some old; run it again (restart) to finish")
        return
    was = (m.get("commit") or "")[:SHORT_SHA_LEN] or "an untracked copy"
    if not res["changed"] and not res["removed"]:
        # Content already matched; only the record was missing or stale.
        print(f"[ct_update] up to date ({sha[:SHORT_SHA_LEN]}); recorded", file=sys.stderr)
        return
    lines = [f"updated {was} -> {sha[:SHORT_SHA_LEN]}: {len(res['changed'])} file(s) written, "
             f"{len(res['removed'])} removed"]
    if res["backed_up"]:
        lines.append(f"local edits kept in {res['backup_dir']}: {', '.join(res['backed_up'][:BACKED_UP_SHOWN])}"
                     + (" ..." if len(res["backed_up"]) > BACKED_UP_SHOWN else ""))
    _warn("\n".join(lines))
    if _interactive():
        _warn("interactive session: RESTART it to run the new code "
              "(what is loaded now is still the old version)")
        return
    _warn("restarting with the new version...")
    os.environ["CT_UPDATED"] = sha
    restart_in_place()
