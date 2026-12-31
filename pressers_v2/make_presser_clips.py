"""
NBA presser clip maker (Windows and macOS; anything with Python + ffmpeg).

Two ways in:
  * "Clip it" links in the digest (presserclips://clip?v=..&t=..&q=..): the
    installer registers the presserclips: link type, so a click runs
    `make_presser_clips.py --link URL`, which renders that one quote in your
    default formats, shows progress and closes. Every part of the link is
    checked strictly (video id pattern, whole seconds, a quote that exists in
    the digest data); anything else is refused. The "Send to Slack" link is
    the same link plus slack=1: it makes the clip the same way (or finds it
    already made), then sends it to #socialmedia (see send_to_slack). Slack
    gets its own copies with no text on them (render_raw_clips); the clips
    folder keeps the subtitled ones.
  * the desktop shortcut: a numbered pick-list of the latest cloud run.
  * "Send to Slack" in the HoopsMatic Studio (presserclips://clip?v=studio&t=0&q=0&studio=<token>):
    the Studio has just saved its MP4 in Downloads; this posts that file to
    #socialmedia (see run_studio_send). The v/t/q placeholders make an older
    version of this app update itself and run the link again.

For each quote:
  0. finds the REAL start/end: yt-dlp fetches the video's captions and the
     quote's first/last words are fuzzy-matched to them; without captions,
     faster-whisper transcribes around the given time. A low-confidence match
     is skipped rather than cut wrong.
  1. yt-dlp --download-sections grabs only that slice (best source up to
     1080p, +0.5s padding), ONCE for all formats.
  2. ffmpeg renders each chosen format from that download:
       vertical  1080x1920  (Reels, TikTok, Shorts)  crop that follows the speaker
       youtube   1920x1080  (X, YouTube, Facebook)   full frame
       square    1080x1080  (Instagram/Facebook feed) crop that follows the speaker
     The vertical and square crops come from reframe.py (face detection with
     smoothed panning; last known position, then centre, when no face shows).
     Subtitles appear 2-4 words at a time exactly when they're spoken, from
     the word-level timings in YouTube's speech-recognition captions or from
     faster-whisper; with no word-level timing the clip has no subtitles.
  3. Saves <clips folder>/<YYYY-MM-DD> <Speaker> - <short angle>/ with
     vertical.mp4, youtube.mp4, square.mp4 (the chosen ones) and quote.txt
     (speaker, team, the quote, source link with timestamp, draft post).
     Nothing else goes in the clips folder: logs and temp files stay in the
     app folder on this computer.

A format that already exists in the quote's folder (also in a shared Google
Drive / OneDrive / Dropbox folder somebody else fills) is never rendered
again. Clips are rendered in <app folder>/tmp and moved into the clips folder
when complete, so nobody sees half-written files.

Every run deletes quote folders older than keep_days (settings, default 7,
0 = never) from the clips folder, plus old files in the app's tmp/notes.

App folder: %LOCALAPPDATA%\\NBA Presser Clips (Windows),
~/Library/Application Support/NBA Presser Clips (macOS).

Settings (clips folder, keep_days, default formats) come from settings.json
next to this file, written by the installer. Without it:
<home>/Documents/presser-clips, all three formats and no cleanup.

    (no options)       interactive pick-list
    --link URL         a presserclips:// link from the digest (nothing else allowed with it)
    --url URL          clip the one quote at this timestamped YouTube link
    --formats VYS      formats: any of V (vertical) Y (youtube) S (square)
    --yes              don't ask; top --top clips by news score, default formats
    --pick 1,3,5-7     these numbers from the printed list
    --all              every clip from the last 48 hours
    --type TYPE        top clips of one type: presser / podcast / oneoff
                       (or bare P / D / O)
    --top N            default selection size (10)
    --team TEXT        only clips whose team contains TEXT
    --limit N          only the first N clips
    --force            render again even when the file exists
    --out DIR          save folder (overrides settings.json)
    --manifest X       a local file or another URL instead of GitHub
    --settings FILE    another settings.json
    --no-cleanup       skip the old-file cleanup
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import caption_align
except ImportError:
    print("[X] caption_align.py is missing. Run the installer again (it downloads it next to "
          "make_presser_clips.py).")
    sys.exit(2)
try:
    import reframe
except ImportError:
    # an install that updated from an older version: fetch the missing files
    # once; without them clips get a steady centred crop
    reframe = None
    if (HERE / "presser_clips_setup.py").is_file():
        try:
            subprocess.run([sys.executable, str(HERE / "presser_clips_setup.py"), "--update"],
                           timeout=900, stdin=subprocess.DEVNULL)
            import reframe
        except Exception:
            reframe = None

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

REPO_RAW = "https://raw.githubusercontent.com/jsierrahoopshype/nba-pressers-digest/main/pressers_v2"
MANIFEST_URL = f"{REPO_RAW}/output/latest_clips.json"
# "Send to Slack": the hh-slack-video-poster Worker (no key; it only accepts
# digest quotes and only posts to #socialmedia, see its worker/src/sendclip.js)
SLACK_SEND_URL = "https://hh-slack-video-poster.thejorgesierra.workers.dev/send-clip"
SLACK_MAX_BYTES = 150 * 1024 * 1024       # the Worker's per-file limit
# "Send to Slack" from the HoopsMatic Studio: same Worker, same rules (no key; it refuses browsers,
# only posts a video the Studio described, once, to #socialmedia; see its worker/src/studiosend.js)
STUDIO_SEND_URL = "https://hh-slack-video-poster.thejorgesierra.workers.dev/studio-send"
STUDIO_WAIT_SECS = 120                    # how long to wait for the browser to finish saving the MP4
SETTINGS_PATH = HERE / "settings.json"

PAD_SECS = 0.5
DEFAULT_TOP = 10
WHISPER_WINDOW_SECS = 90
WHISPER_MODEL = "base.en"   # ~140 MB, downloaded once on first use
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
URL_LOOKBACK_DAYS = 10      # how far back --url looks for a quote no longer in the 48h list
STALE_PARTIAL_SECS = 6 * 3600
DEFAULT_KEEP_DAYS = 7
APP_NAME = "NBA Presser Clips"

# --------------------------------------------------------------------------- #
# Formats
# --------------------------------------------------------------------------- #
# crop: True = the picture is cropped to the shape, following the speaker's
# face (reframe.py); False = the full 16:9 frame. No bands, no lower third.
# Subtitles sit bottom-centre: in the vertical clip high enough to stay clear
# of the bottom ~370px that Reels/TikTok cover, below the face in every shape.
FORMATS = {
    "vertical": {"letter": "v", "size": (1080, 1920), "crop": True,
                 "label": "Vertical 9:16 (Instagram Reels, TikTok, YouTube Shorts)",
                 "cap_size": 80, "cap_margin_v": 470, "cap_margin_lr": 80, "cap_outline": 6},
    "youtube": {"letter": "y", "size": (1920, 1080), "crop": False,
                "label": "YouTube 16:9 (X, YouTube, Facebook)",
                "cap_size": 62, "cap_margin_v": 70, "cap_margin_lr": 240, "cap_outline": 5},
    "square": {"letter": "s", "size": (1080, 1080), "crop": True,
               "label": "Square 1:1 (Instagram and Facebook feed)",
               "cap_size": 66, "cap_margin_v": 110, "cap_margin_lr": 70, "cap_outline": 5},
}
FORMAT_ORDER = ("vertical", "youtube", "square")
QUOTE_FILE = "quote.txt"
CLIP_FILES = {f"{f}.mp4" for f in FORMAT_ORDER} | {QUOTE_FILE}


def say(msg: str = "") -> None:
    print(msg, flush=True)


def parse_formats(text: str, default: list) -> list:
    """'' -> default; letters V/Y/S in any order or combination ("VS",
    "v, y"), full names, or ALL. Returns names in FORMAT_ORDER."""
    t = (text or "").strip().lower()
    if not t:
        return list(default)
    if t in ("all", "a"):
        return list(FORMAT_ORDER)
    chosen = set()
    for token in re.split(r"[\s,+/]+", t):
        if not token:
            continue
        if token in FORMATS:
            chosen.add(token)
            continue
        for ch in token:
            match = [f for f in FORMATS if FORMATS[f]["letter"] == ch]
            if not match:
                raise ValueError(f"'{ch.upper()}' isn't a format; use V, Y and/or S")
            chosen.add(match[0])
    if not chosen:
        raise ValueError("no format given")
    return [f for f in FORMAT_ORDER if f in chosen]


def format_letters(formats: list) -> str:
    return "".join(FORMATS[f]["letter"].upper() for f in formats)


# --------------------------------------------------------------------------- #
# Settings + tool discovery
# --------------------------------------------------------------------------- #

def app_dir() -> Path:
    """Per-user local folder for logs and temp renders (never the
    clips folder). NBA_PRESSER_APP_DIR overrides it (tests)."""
    env = os.environ.get("NBA_PRESSER_APP_DIR")
    if env:
        return Path(env)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / APP_NAME


def app_subdir(name: str) -> Path:
    d = app_dir() / name
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- #
# File operations that survive Windows: another process (antivirus, the
# Google Drive / OneDrive client, Explorer's preview) often holds a new file
# for a moment, and Windows then refuses to move or delete it (WinError 32,
# sometimes 5). Every move/delete goes through these helpers, which retry a
# few times with short waits. Files are always closed before they're moved.
# --------------------------------------------------------------------------- #

RETRY_WAITS = (0.1, 0.25, 0.5, 1.0, 2.0)


def _is_busy(e: OSError) -> bool:
    return getattr(e, "winerror", None) in (5, 32, 33) or isinstance(e, PermissionError)


def with_retry(fn, *args):
    for wait in RETRY_WAITS:
        try:
            return fn(*args)
        except FileNotFoundError:
            raise
        except OSError as e:
            if not _is_busy(e):
                raise
            time.sleep(wait)
    return fn(*args)


def remove_file(path: Path) -> bool:
    """Delete a file; True when it's gone (or was never there)."""
    try:
        with_retry(os.remove, str(path))
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


def remove_tree(path: Path) -> None:
    """Best-effort removal of a work folder (retries, never raises)."""
    for wait in RETRY_WAITS + (None,):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if wait is None:
                return
            time.sleep(wait)


def move_file(src: Path, final: Path) -> bool:
    """Move a finished (closed) file to its final name without anyone ever
    seeing it half-written: one rename when both are on the same drive;
    across drives (e.g. C: to a Google Drive G:), copy under a .partial name
    and rename that. False if the final file appeared in the meantime
    (someone else made it); the source is removed either way."""
    final.parent.mkdir(parents=True, exist_ok=True)
    try:
        if final.exists():
            return False
        try:
            with_retry(os.replace, str(src), str(final))
            return True
        except OSError as e:
            if getattr(e, "winerror", None) != 17 and getattr(e, "errno", None) != 18:
                raise                       # 17 / EXDEV: different drive
        part = final.with_name(final.name + ".partial")
        try:
            with_retry(shutil.copyfile, str(src), str(part))
            if final.exists():
                return False
            with_retry(os.replace, str(part), str(final))
            return True
        finally:
            remove_file(part)
    finally:
        remove_file(src)


class WorkDir:
    """A scratch folder under <app folder>/tmp, removed on exit (retrying on
    Windows locks, never failing the clip because cleanup didn't work)."""

    def __init__(self, prefix: str):
        self.prefix = prefix

    def __enter__(self) -> Path:
        self.path = Path(tempfile.mkdtemp(prefix=self.prefix, dir=str(app_subdir("tmp"))))
        return self.path

    def __exit__(self, *exc):
        remove_tree(self.path)


# --------------------------------------------------------------------------- #
# Housekeeping: the clips folder holds finished clips only
# --------------------------------------------------------------------------- #

def log_line(name: str, msg: str) -> None:
    try:
        with (app_subdir("logs") / name).open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def human_size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def unsafe_clips_folder(path: Path) -> str:
    """Why a folder must not be the clips folder (cleanup deletes everything
    old in it), or ''. Catches the obvious mistakes: a drive root, the home
    folder, Documents, Desktop, Downloads."""
    try:
        p = path.expanduser().resolve()
    except OSError:
        p = path
    home = Path.home().resolve()
    if p == Path(p.anchor):
        return "that's a whole drive"
    risky = {home, home / "Documents", home / "Desktop", home / "Downloads",
             home / "OneDrive", home / "Dropbox", home / "Google Drive", home / "My Drive"}
    if p in risky or p.name.lower() in ("my drive", "shared drives", "onedrive", "dropbox"):
        return "that folder holds other files"
    return ""


QUOTE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2} ")


def _is_link(path: str) -> bool:
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda _: False)(path)


def cleanup_old_files(root: Path, days: int, label: str, skip_quote_dirs: bool = False) -> tuple:
    """Delete every file under root last modified more than `days` days ago,
    then the empty subfolders (never root itself). Returns (files, bytes).
    skip_quote_dirs leaves the quote folders to cleanup_quote_folders."""
    if days <= 0 or not root.is_dir() or unsafe_clips_folder(root):
        return 0, 0
    cutoff = time.time() - days * 86400
    count = freed = 0
    walked = []
    for dirpath, dirnames, filenames in os.walk(root):
        # never follow a symlinked folder or a Windows junction out of the clips folder
        dirnames[:] = [d for d in dirnames if not _is_link(os.path.join(dirpath, d))
                       and not (skip_quote_dirs and Path(dirpath) == root and QUOTE_DIR_RE.match(d))]
        walked.append(dirpath)
        for name in filenames:
            path = Path(dirpath) / name
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff and remove_file(path):
                count += 1
                freed += st.st_size
                log_line("cleanup-log.txt", f"deleted {path} ({human_size(st.st_size)})")
    for dirpath in reversed(walked):                    # deepest first
        if Path(dirpath) != root:
            try:
                os.rmdir(dirpath)                       # only succeeds when empty
            except OSError:
                pass
    if count:
        msg = f"Cleanup: deleted {count} file(s) older than {days} days from {label}, freed {human_size(freed)}."
        say(msg)
        log_line("cleanup-log.txt", msg)
    return count, freed


def _folder_age_and_size(folder: Path) -> tuple:
    """(newest file time, total bytes) of a quote folder, links not followed.
    An empty folder counts from its own time."""
    newest, size = None, 0
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if not _is_link(os.path.join(dirpath, d))]
        for name in filenames:
            try:
                st = (Path(dirpath) / name).stat()
            except OSError:
                continue
            newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
            size += st.st_size
    return (folder.stat().st_mtime if newest is None else newest), size


def cleanup_quote_folders(root: Path, days: int) -> tuple:
    """Remove whole quote folders ("<date> <speaker> - <angle>") whose newest
    file is older than `days` days. Returns (folders, bytes)."""
    if days <= 0 or not root.is_dir() or unsafe_clips_folder(root):
        return 0, 0
    cutoff = time.time() - days * 86400
    count = freed = 0
    for child in sorted(root.iterdir()):
        if not child.is_dir() or _is_link(str(child)) or not QUOTE_DIR_RE.match(child.name):
            continue
        try:
            newest, size = _folder_age_and_size(child)
        except OSError:
            continue
        if newest >= cutoff:
            continue
        remove_tree(child)
        if not child.exists():
            count += 1
            freed += size
            log_line("cleanup-log.txt", f"deleted quote folder {child} ({human_size(size)})")
    if count:
        msg = (f"Cleanup: deleted {count} quote folder(s) older than {days} days from the clips folder "
               f"({root}), freed {human_size(freed)}.")
        say(msg)
        log_line("cleanup-log.txt", msg)
    return count, freed


def run_cleanup(out_root: Path, days: int) -> tuple:
    """Whole quote folders first, then any other old file in the clips folder
    (older layouts), then the app's notes/tmp. Returns (items, bytes)."""
    n, b = cleanup_quote_folders(out_root, days)
    total = [n, b]
    for root, label, skip in ((out_root, f"the clips folder ({out_root})", True),
                              (app_dir() / "notes", "the notes folder", False),
                              (app_dir() / "tmp", "the temp folder", False)):
        n, b = cleanup_old_files(root, days, label, skip_quote_dirs=skip)
        total[0] += n
        total[1] += b
    return tuple(total)


def tidy_clips_folder(out_root: Path) -> int:
    """Move what isn't a clip out of the clips folder (left by earlier
    versions): .txt notes -> <app>/notes/<date>/, logs and the old _made.json
    -> <app>/logs/. Quote folders and their quote.txt stay. Returns how many
    files moved."""
    if not out_root.is_dir() or unsafe_clips_folder(out_root):
        return 0
    moved = 0
    for path in list(out_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(out_root)
        if QUOTE_DIR_RE.match(rel.parts[0]) and len(rel.parts) > 1:
            continue                                   # inside a quote folder
        name = path.name.lower()
        if len(rel.parts) == 1 and (name.startswith("pc-job-log") or name == "_made.json"):
            dest_dir = app_subdir("logs")
        elif path.suffix.lower() == ".txt":
            day = rel.parts[0] if len(rel.parts) > 1 and DAY_RE.match(rel.parts[0]) else "older"
            dest_dir = app_subdir("notes") / day
        else:
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / path.name
        try:
            if dest.exists():
                if dest.read_bytes() == path.read_bytes():
                    remove_file(path)
                    moved += 1
                    continue
                dest = dest_dir / f"{path.stem}-{uuid.uuid4().hex[:6]}{path.suffix}"
            with_retry(shutil.move, str(path), str(dest))
            moved += 1
        except OSError:
            continue
    if moved:
        say(f"Moved {moved} note/log file(s) out of the clips folder into {app_dir()}.")
        log_line("cleanup-log.txt", f"moved {moved} note/log file(s) from {out_root} to {app_dir()}")
    return moved


def keep_days(settings: dict) -> int:
    """Days to keep files; 0 = never delete. Only an install made by the
    installer (which warns that the folder is for clips only) cleans up:
    without settings.json nothing is ever deleted."""
    if not settings.get("out_dir"):
        return 0
    try:
        return max(0, int(settings.get("keep_days", DEFAULT_KEEP_DAYS)))
    except (TypeError, ValueError):
        return DEFAULT_KEEP_DAYS


def default_out_dir() -> Path:
    return Path.home() / "Documents" / "presser-clips"


def load_settings(path: Path = SETTINGS_PATH) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def settings_formats(settings: dict) -> list:
    raw = settings.get("formats")
    if isinstance(raw, list):
        fm = [f for f in FORMAT_ORDER if f in raw]
        if fm:
            return fm
    return list(FORMAT_ORDER)


def tool_dirs(settings: dict | None = None) -> list:
    """Folders that may hold ffmpeg / deno even when PATH hasn't caught up
    (winget and Homebrew installs, deno from pip inside the app's venv)."""
    dirs = []
    ff = (settings or {}).get("ffmpeg") or ""
    if ff and Path(ff).is_file():
        dirs.append(Path(ff).parent)
    dirs.append(Path(sys.executable).parent)      # venv Scripts/ or bin/: deno, yt-dlp
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(Path(local) / "Microsoft" / "WinGet" / "Links")
    else:
        dirs += [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    dirs.append(Path.home() / ".deno" / "bin")
    return [d for d in dirs if d.is_dir()]


def prepare_path(settings: dict | None = None) -> None:
    """Put the tool folders first on PATH for this process and its children
    (yt-dlp looks up ffmpeg and deno on PATH)."""
    current = os.environ.get("PATH", "")
    extra = [str(d) for d in tool_dirs(settings) if str(d) not in current.split(os.pathsep)]
    if extra:
        os.environ["PATH"] = os.pathsep.join(extra + [current])


def find_ffmpeg(settings: dict | None = None) -> str | None:
    prepare_path(settings)
    found = shutil.which("ffmpeg")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local:
        hits = sorted((Path(local) / "Microsoft" / "WinGet" / "Packages").glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"))
        if hits:
            return str(hits[-1])
    return None


def ytdlp_cmd() -> list:
    """Run yt-dlp as a module of this same Python, so PATH doesn't matter."""
    return [sys.executable, "-m", "yt_dlp"]


YTDLP_REFRESH_SECS = 24 * 3600
YTDLP_PACKAGES = ("yt-dlp[default]", "deno")


def refresh_ytdlp() -> None:
    """Once a day, bring yt-dlp (and deno, which it needs) up to date in the
    app's own Python environment: YouTube changes often and an old yt-dlp gets
    refused. Called while holding the lock, so no other window is using it.
    Never fatal: when it fails, the installed version is used."""
    if sys.prefix == sys.base_prefix:
        return                                  # not the app's private environment: leave it alone
    stamp = app_subdir("logs") / "ytdlp-refreshed.txt"
    try:
        if time.time() - stamp.stat().st_mtime < YTDLP_REFRESH_SECS:
            return
    except OSError:
        pass
    say("Checking for a newer YouTube downloader (once a day)...")
    try:
        res = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "--disable-pip-version-check",
                              "--quiet", *YTDLP_PACKAGES], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=300, stdin=subprocess.DEVNULL)
        ok, why = res.returncode == 0, tail(res.stderr)
        ver = subprocess.run(ytdlp_cmd() + ["--version"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=60, stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        ok, why, ver = False, type(e).__name__, "?"
    try:
        stamp.write_text(ver, encoding="utf-8")
    except OSError:
        pass
    log_line("link-log.txt", f"yt-dlp {ver}" + ("" if ok else f" (update failed: {why[:200]})"))


class YouTubeRefused(RuntimeError):
    """YouTube answered "Sign in to confirm you're not a bot"."""

    def __init__(self):
        super().__init__("YouTube is refusing downloads from this internet connection right now "
                         "(it asked to confirm you're not a bot). Try again later")


# Set when a clip failed only because YouTube refused it (run_link then keeps it for another try).
_REFUSED = {"hit": False}
REFUSED_RETRY_MINS = (3, 10, 20, 30)     # waits between tries of refused clips: about an hour in all

BOT_RETRY_WAIT = 30              # asking again at once only makes YouTube more suspicious


def is_bot_check(output: str) -> bool:
    return "not a bot" in (output or "")


def fix_hint() -> str:
    if os.name == "nt":
        return "Fix: run install-presser-clips.bat again (it repairs the setup)."
    if sys.platform == "darwin":
        return "Fix: run install-presser-clips-mac.command again (it repairs the setup)."
    return "Fix: install ffmpeg and yt-dlp."


def check_tools(settings: dict | None = None) -> str | None:
    ffmpeg = find_ffmpeg(settings)
    if not ffmpeg:
        say("[X] ffmpeg was not found.")
        say("    " + fix_hint())
        return None
    try:
        subprocess.run(ytdlp_cmd() + ["--version"], check=True, capture_output=True, timeout=60)
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        say("[X] yt-dlp is not installed for this Python.")
        say("    " + fix_hint())
        return None
    return ffmpeg


# --------------------------------------------------------------------------- #
# Clip list
# --------------------------------------------------------------------------- #

def _ssl_context():
    try:
        import ssl
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None


def fetch_json(url: str, timeout: int = 30):
    url = url + ("&" if "?" in url else "?") + f"nocache={int(time.time())}"
    req = urllib.request.Request(url, headers={"User-Agent": "nba-presser-clips/2.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_manifest(source: str) -> dict:
    if re.match(r"^https?://", source):
        return fetch_json(source)
    return json.loads(Path(source).read_text(encoding="utf-8"))


def valid_clip(clip: dict) -> str:
    """'' if the manifest entry is usable, otherwise why not."""
    if not VIDEO_ID_RE.match(str(clip.get("video_id") or "")):
        return "bad video_id"
    try:
        start, end = int(clip["start_seconds"]), int(clip["end_seconds"])
    except (KeyError, TypeError, ValueError):
        return "missing start/end seconds"
    if start < 0 or end <= start or end - start > 180:
        return f"bad time range {start}-{end}"
    return ""


# --------------------------------------------------------------------------- #
# A pasted YouTube link -> the digest quote it points at
# --------------------------------------------------------------------------- #

YT_ID_RE = re.compile(r"(?:youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|shorts/|live/|embed/)|youtu\.be/)"
                      r"([A-Za-z0-9_-]{11})")
YT_T_RE = re.compile(r"[?&#](?:t|start)=((?:\d+h)?(?:\d+m)?\d+s?|(?:\d+h)?\d+m|\d+h)(?=$|[&#\s])")


def parse_youtube_url(text: str) -> tuple:
    """(video_id, seconds or None), or (None, None) if it isn't a YouTube link."""
    t = (text or "").strip().strip('"').strip("'")
    m = YT_ID_RE.search(t)
    if not m:
        return None, None
    secs = None
    tm = YT_T_RE.search(t)
    if tm:
        parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?", tm.group(1))
        if parts:
            h, mi, s = (int(x or 0) for x in parts.groups())
            secs = h * 3600 + mi * 60 + s
    return m.group(1), secs


def nearest_clip(clips: list, video_id: str, secs: int, tolerance: int = 5) -> dict | None:
    same = [c for c in clips if c.get("video_id") == video_id]
    try:
        best = min(same, key=lambda c: abs(int(c.get("start_seconds") or 0) - secs))
    except ValueError:
        return None
    return best if abs(int(best.get("start_seconds") or 0) - secs) <= tolerance else None


def _quote_text(q: dict) -> str:
    blocks = q.get("text_blocks") or []
    if blocks:
        return " ".join(str(b.get("text") or "").strip() for b in blocks if isinstance(b, dict)).strip()
    return str(q.get("quote") or "").strip()


def clip_from_video_json(data: dict, day: str, video_id: str, secs: int, tolerance: int = 5,
                         rank: int | None = None) -> dict | None:
    """Build a clip-list entry from a stored per-video JSON (for quotes no
    longer in the 48-hour list, or whose speaker isn't named). With rank,
    only that quote number qualifies."""
    if data.get("no_clips"):
        return None   # third-party upload: quotes only, never clipped
    best, best_gap = None, None
    for q in data.get("quotes") or []:
        try:
            start = int(q.get("start_seconds"))
            if rank is not None and int(q.get("rank")) != rank:
                continue
        except (TypeError, ValueError):
            continue
        gap = abs(start - secs)
        if gap <= tolerance and (best_gap is None or gap < best_gap):
            best, best_gap = q, gap
    if not best:
        return None
    start = int(best["start_seconds"])
    try:
        end = int(best.get("end_seconds"))
    except (TypeError, ValueError):
        end = start + 15
    speaker = str(best.get("speaker") or "").strip()
    if re.match(r"(?i)^(unidentified|unknown)\b", speaker) or speaker.lower() in ("", "speaker", "reporter"):
        speaker = ""
    return {
        "clip_id": f"{video_id}_{start}_{end}", "video_id": video_id,
        "clip_url": f"https://www.youtube.com/watch?v={video_id}&t={start}s",
        "start_seconds": start, "end_seconds": end, "speaker": speaker,
        "team": best.get("team") or data.get("channel_team") or "",
        "text": _quote_text(best), "news_angle": best.get("summary_phrase") or "",
        "rank": best.get("rank"),
        "social_post": best.get("social_post") or "", "news_score": best.get("news_score"),
        "video_title": data.get("video_title") or "", "publish_date": day,
        "content_type": data.get("content_type") or "presser",
    }


def find_quote_for_url(url: str, clips: list, fetch=fetch_json) -> tuple:
    """(clip, message). Looks in the clip list first, then in the stored
    per-video JSON of the last URL_LOOKBACK_DAYS days."""
    video_id, secs = parse_youtube_url(url)
    if not video_id:
        return None, "that isn't a YouTube link"
    if secs is None:
        return None, "the link has no timestamp; copy the link at the end of a quote in the digest (it ends in &t=...s)"
    hit = nearest_clip(clips, video_id, secs)
    if hit:
        return hit, ""
    today = date.today()
    for back in range(URL_LOOKBACK_DAYS + 1):
        day = (today - timedelta(days=back)).isoformat()
        try:
            data = fetch(f"{REPO_RAW}/output/{day}/{video_id}.json")
        except (urllib.error.URLError, OSError, ValueError):
            continue
        if isinstance(data, dict):
            clip = clip_from_video_json(data, day, video_id, secs)
            if clip:
                return clip, ""
            return None, f"no digest quote starts near {secs}s in that video"
    return None, "that video isn't in the digests of the last few days"


# --------------------------------------------------------------------------- #
# Finding the real start/end of the quote
# --------------------------------------------------------------------------- #

class LowConfidence(Exception):
    """The quote couldn't be located reliably; skip rather than mis-cut."""


class Located:
    """Where a quote is spoken, and the timed words that told us."""

    def __init__(self, start, end, method, score, words=(), word_level=False):
        self.start, self.end, self.method, self.score = start, end, method, score
        self.words, self.word_level = list(words), word_level


_caption_cache: dict = {}
_whisper_model = None


CAPTION_RETRY_WAITS = (4, 12)     # YouTube often answers caption files with 429 Too Many Requests
CAPTION_TRACKS_TO_TRY = 3


def caption_tracks(info: dict) -> list:
    """English caption tracks in the order to try: YouTube's speech-recognition
    track (en-orig, then en: per-word times), then manual English tracks."""
    auto = info.get("automatic_captions") or {}
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    order = [("auto", lang) for lang in ("en-orig", "en") if auto.get(lang)]
    order += [("manual", lang) for lang in sorted(manual, key=lambda x: (x != "en", x))
              if (lang == "en" or lang.startswith("en-")) and manual.get(lang)]
    return order


def _run_ytdlp(args: list, timeout: int = 180) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(ytdlp_cmd() + args, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, "", f"yt-dlp timed out after {timeout}s")


def _run_ytdlp_patiently(args: list, timeout: int = 180) -> subprocess.CompletedProcess:
    """_run_ytdlp, but a "not a bot" refusal is tried once more after a pause;
    refused again = YouTubeRefused (no point in asking for anything else)."""
    res = _run_ytdlp(args, timeout=timeout)
    if res.returncode and is_bot_check(res.stderr):
        say(f"    YouTube refused the request; trying once more in {BOT_RETRY_WAIT}s")
        time.sleep(BOT_RETRY_WAIT)
        res = _run_ytdlp(args, timeout=timeout)
        if res.returncode and is_bot_check(res.stderr):
            raise YouTubeRefused()
    return res


# One visit per video. Opening a video on YouTube is the step it refuses
# ("not a bot"), and it can say yes and then no a minute later. So a
# successful visit is saved, and captions, Whisper's audio, the clip and any
# other quote of the same video all work from it instead of asking again.
VISIT_TTL_SECS = 4 * 3600        # YouTube's file addresses stop working after about 6 hours


def _visit_path(video_id: str) -> Path:
    return app_subdir("tmp") / f"visit-{re.sub(r'[^A-Za-z0-9_-]', '_', video_id)}.json"


def saved_visit(video_id: str) -> Path | None:
    """The file with YouTube's answer for this video, while it's still good."""
    path = _visit_path(video_id)
    try:
        if 0 <= time.time() - path.stat().st_mtime < VISIT_TTL_SECS and path.stat().st_size > 2:
            return path
    except OSError:
        return None
    remove_file(path)
    return None


def save_visit(video_id: str, info: dict) -> Path:
    # Without webpage_url yt-dlp reports a failed file instead of quietly
    # opening the video page again (one more chance to be refused).
    path = _visit_path(video_id)
    tmp = path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps({k: v for k, v in info.items() if k != "webpage_url"}), encoding="utf-8")
    with_retry(os.replace, str(tmp), str(path))
    return path


def forget_visit(video_id: str) -> None:
    path = _visit_path(video_id)
    if path.exists():
        remove_file(path)


def visit_args(video_id: str) -> list:
    """What to tell yt-dlp to work on: the saved visit, else the video page."""
    path = saved_visit(video_id)
    if path:
        return ["--load-info-json", str(path)]
    log_line("link-log.txt", f"asking YouTube again for {video_id}")
    return ["--no-playlist", f"https://www.youtube.com/watch?v={video_id}"]


def visit_video(video_id: str) -> tuple:
    """(YouTube's description of the video, reason). Opens the video page
    only when there's no saved visit. info is None when it can't be read;
    raises YouTubeRefused on a "not a bot" answer."""
    path = saved_visit(video_id)
    if path:
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(info, dict):
                log_line("link-log.txt", f"reusing the saved YouTube visit for {video_id}")
                return info, ""
        except (OSError, ValueError):
            pass
        forget_visit(video_id)
    res = _run_ytdlp_patiently(["--no-playlist", "--skip-download", "--no-progress", "-J",
                                f"https://www.youtube.com/watch?v={video_id}"])
    try:
        info = json.loads(res.stdout or "")
    except ValueError:
        info = None
    if not isinstance(info, dict):
        return None, f"yt-dlp couldn't read the video (exit {res.returncode}): {ytdlp_problem(res.stderr) or 'no output'}"
    save_visit(video_id, info)
    log_line("link-log.txt", f"YouTube let us in for {video_id}")
    return info, ""


def ytdlp_problem(output: str) -> str:
    """The informative lines of a failed yt-dlp run: its errors and the
    "info failed to download" warning that carries the first error (yt-dlp
    then re-fetches the page, and the original error scrolls away)."""
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    keep = [ln for ln in lines if ln.startswith("ERROR") or "failed to download" in ln or "HTTP Error" in ln]
    text = " | ".join(dict.fromkeys(keep or lines[-3:]))
    if "JavaScript runtime" in (output or "") or "JS runtime" in (output or ""):
        text += " | yt-dlp found no JavaScript runtime (deno): run the installer again"
    return text[:500]


def _parse_caption_file(path: Path) -> tuple:
    """(words, word_level) from a json3 or vtt file."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".json3":
        words = caption_align.words_from_json3(raw)
        return words, bool(words) and caption_align.json3_has_word_timing(raw)
    timed = caption_align.word_timings_from_vtt(raw)
    return (timed, True) if timed else (caption_align.words_from_vtt(raw), False)


def fetch_caption_words(video_id: str, ffmpeg: str) -> tuple:
    """English captions as (timed words, word_level, reason). Reads the
    video's caption list once (yt-dlp -J), then downloads ONE track at a
    time (from that saved info, so the page isn't fetched again), retrying
    when YouTube answers 429. reason says exactly why no captions came back
    ("" on success). Only successes are cached."""
    if video_id in _caption_cache:
        return _caption_cache[video_id]
    with WorkDir("caps_") as work:
        info, why = visit_video(video_id)
        if info is None:
            return [], False, why
        tracks = caption_tracks(info)
        if not tracks:
            langs = sorted(set(info.get("subtitles") or {}) | set(info.get("automatic_captions") or {}))
            return [], False, ("the video has no English captions"
                               + (f" (tracks: {', '.join(langs[:8])}{'...' if len(langs) > 8 else ''})"
                                  if langs else " (no caption tracks at all)"))
        info_path = saved_visit(video_id) or save_visit(video_id, info)
        problems = []
        for kind, lang in tracks[:CAPTION_TRACKS_TO_TRY]:
            for attempt, wait in enumerate((0,) + CAPTION_RETRY_WAITS):
                if wait:
                    say(f"    YouTube is throttling caption downloads; retrying {kind} {lang} in {wait}s")
                    time.sleep(wait)
                for old in work.glob("cap*"):
                    remove_file(old)
                res = _run_ytdlp(["--load-info-json", str(info_path), "--skip-download", "--no-progress",
                                  "--write-auto-subs" if kind == "auto" else "--write-subs",
                                  "--sub-langs", re.escape(lang), "--sub-format", "json3/vtt/best",
                                  "--ffmpeg-location", ffmpeg, "-o", str(work / "cap.%(ext)s")])
                files = sorted(work.glob("cap*.json3")) + sorted(work.glob("cap*.vtt"))
                if files:
                    try:
                        words, word_level = _parse_caption_file(files[0])
                    except (ValueError, KeyError, TypeError) as e:
                        problems.append(f"{kind} {lang}: unreadable {files[0].suffix} ({type(e).__name__})")
                        break
                    if words:
                        result = (words, word_level, "")
                        _caption_cache[video_id] = result
                        say(f"    captions: {kind} {lang} track, {len(words)} words"
                            + (", word timings" if word_level else ", line timings only"))
                        return result
                    problems.append(f"{kind} {lang}: the track is empty")
                    break
                output = (res.stderr or "") + "\n" + (res.stdout or "")
                err = ytdlp_problem(output) or f"no file written (exit {res.returncode})"
                if ("429" in output or "Too Many Requests" in output) and attempt < len(CAPTION_RETRY_WAITS):
                    continue
                problems.append(f"{kind} {lang}: {err}")
                break
        return [], False, "; ".join(problems)


def transcribe_words(audio: Path, offset: float = 0.0) -> list:
    """faster-whisper word timings [(start, end, token)] for an audio file,
    shifted by offset seconds."""
    global _whisper_model
    from faster_whisper import WhisperModel
    if _whisper_model is None:
        say(f"    loading Whisper model {WHISPER_MODEL} (first time downloads ~140 MB)...")
        _whisper_model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    segments, _info = _whisper_model.transcribe(str(audio), language="en",
                                                word_timestamps=True, vad_filter=True)
    words = []
    for seg in segments:
        for w in seg.words or []:
            for tok in caption_align.norm_words(w.word):
                words.append((offset + w.start, offset + w.end, tok))
    return words


def whisper_words(video_id: str, start: float, end: float, ffmpeg: str,
                  window: float = WHISPER_WINDOW_SECS) -> list:
    """faster-whisper word timings for [start-window, end+window] of the video."""
    import importlib.util
    if importlib.util.find_spec("faster_whisper") is None:
        raise LowConfidence("faster-whisper isn't installed (run the installer again to add it)")
    w0 = max(0.0, start - window)
    w1 = end + window
    with WorkDir("audio_") as work:
        for attempt in (1, 2):
            reused = saved_visit(video_id) is not None
            res = _run_ytdlp_patiently(["--no-progress", "--quiet", "--no-warnings",
                              "-f", "bestaudio/best",
                              "--download-sections", f"*{w0:.2f}-{w1:.2f}",
                              "-x", "--audio-format", "m4a",
                              "--ffmpeg-location", ffmpeg,
                              "-o", str(work / "aud.%(ext)s"),
                              *visit_args(video_id)], timeout=900)
            audio = sorted(p for p in work.glob("aud.*") if p.suffix.lower() not in (".part", ".ytdl"))
            if (res.returncode == 0 and audio) or not reused or attempt == 2:
                break
            forget_visit(video_id)               # the saved addresses no longer work: open the video once more
            for leftover in work.glob("aud.*"):
                remove_file(leftover)
        if res.returncode != 0 or not audio:
            raise LowConfidence(f"the audio download for Whisper failed: "
                                f"{tail(res.stderr or res.stdout) or 'no file'}")
        return transcribe_words(audio[0], w0)


def locate_quote(clip: dict, ffmpeg: str) -> Located:
    """Where the quote is actually spoken, with word timings for subtitles.
    Raises LowConfidence when neither captions nor Whisper match reliably."""
    text = clip.get("text") or ""
    hint = float(clip["start_seconds"])
    best_score = None
    words, word_level, reason = fetch_caption_words(clip["video_id"], ffmpeg)
    if words:
        hit = caption_align.align_quote(text, words, hint_start=hint)
        if hit and hit["score"] >= caption_align.MIN_ALIGN_SCORE:
            return Located(hit["start"], hit["end"], "captions", hit["score"], words, word_level)
        best_score = hit["score"] if hit else 0.0
        reason = f"the quote matches the captions too weakly ({best_score:.2f}, need {caption_align.MIN_ALIGN_SCORE})"
    say(f"    captions not used: {reason}; trying Whisper around {int(hint)}s")
    log_line("clips-log.txt", f"{clip['video_id']} @{int(hint)}s: captions not used: {reason}")
    words = whisper_words(clip["video_id"], hint, float(clip["end_seconds"]), ffmpeg)
    hit = caption_align.align_quote(text, words, hint_start=hint)
    if hit and hit["score"] >= caption_align.MIN_ALIGN_SCORE:
        return Located(hit["start"], hit["end"], "whisper", hit["score"], words, True)
    scores = [x for x in (best_score, hit["score"] if hit else None) if x is not None]
    raise LowConfidence(f"quote not found reliably (best match {max(scores) if scores else 0:.2f}, "
                        f"need {caption_align.MIN_ALIGN_SCORE})")


def speech_word_times(clip: dict, loc: Located, ffmpeg: str) -> list:
    """The quote's words with the times they're spoken: from word-level
    captions, else from Whisper around the quote. [] = no subtitles."""
    text = clip.get("text") or ""
    if loc.word_level:
        timed = caption_align.quote_word_times(text, loc.words, loc.start, loc.end)
        if timed:
            return timed
    try:
        words = whisper_words(clip["video_id"], loc.start, loc.end, ffmpeg, window=4)
    except LowConfidence as e:
        say(f"    no word-level timing ({e}); clip will have no subtitles")
        return []
    except Exception as e:
        say(f"    no word-level timing ({type(e).__name__}); clip will have no subtitles")
        return []
    timed = caption_align.quote_word_times(text, words, loc.start, loc.end)
    if not timed:
        say("    word timings didn't match the quote; clip will have no subtitles")
    return timed


# --------------------------------------------------------------------------- #
# Pick-list
# --------------------------------------------------------------------------- #

def parse_pick(spec: str, n: int) -> list:
    """"1,3,5-7" -> [1, 3, 5, 6, 7] (1-based, within 1..n)."""
    out = []
    for part in re.split(r"[,\s]+", spec.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise ValueError(f"not a number or range: {part!r}")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        for i in range(min(a, b), max(a, b) + 1):
            if 1 <= i <= n and i not in out:
                out.append(i)
    return out


CONTENT_TYPES = ("presser", "podcast", "oneoff")
TYPE_LABELS = {"presser": "PRESS CONFERENCES", "podcast": "PODCASTS & SHOWS", "oneoff": "ONE-OFFS"}
TYPE_FOLDERS = {"presser": "pressers", "podcast": "podcasts", "oneoff": "oneoffs"}
TYPE_LETTERS = {"p": "presser", "d": "podcast", "o": "oneoff"}


def clip_type(c: dict) -> str:
    t = c.get("content_type")
    return t if t in CONTENT_TYPES else "presser"   # clips from before content types


def _score(c: dict) -> int:
    try:
        return int(c.get("news_score"))
    except (TypeError, ValueError):
        return 0


def order_clips(manifest: dict, clips: list) -> tuple:
    """Grouped by type (pressers, podcasts, one-offs); inside each group the
    latest run first, then news_score (highest first). Returns
    (ordered clips, latest_run_id, count of clips from the latest run)."""
    latest = manifest.get("latest_run_id") or ""
    if not latest:
        dated = [c for c in clips if c.get("run_id")]
        if dated:
            latest = max(dated, key=lambda c: c.get("processed_at") or "")["run_id"]
    ordered = sorted(clips, key=lambda c: (CONTENT_TYPES.index(clip_type(c)),
                                           not (latest and c.get("run_id") == latest), -_score(c)))
    n_latest = sum(1 for c in clips if latest and c.get("run_id") == latest)
    return ordered, latest, n_latest


def default_selection(ordered: list, latest: str, top: int, ctype: str | None = None) -> list:
    """1-based list numbers of the top N by news_score from the latest run
    (overall, or only one content type). Falls back to all clips when the
    latest run has none of that type."""
    pool = [(i, c) for i, c in enumerate(ordered, start=1) if ctype is None or clip_type(c) == ctype]
    recent = [(i, c) for i, c in pool if latest and c.get("run_id") == latest]
    pool = recent or pool
    best = sorted(pool, key=lambda ic: -_score(ic[1]))[:top]
    return sorted(i for i, _ in best)


def print_pick_list(ordered: list, out_root: Path) -> None:
    current = None
    for i, c in enumerate(ordered, start=1):
        if clip_type(c) != current:
            current = clip_type(c)
            say(f"\n  {TYPE_LABELS[current]}")
            say(f"{'#':>3}  {'score':>5}  {'made':<4}  {'speaker':<24} {'team':<22} angle")
        sc = c.get("news_score")
        made = format_letters(made_formats(out_root, c)) if not valid_clip(c) else ""
        say(f"{i:>3}  {sc if sc is not None else '-':>5}  {made:<4}  {(c.get('speaker') or '?')[:24]:<24} "
            f"{(c.get('team') or '?')[:22]:<22} {(c.get('news_angle') or '')[:70]}")


# --------------------------------------------------------------------------- #
# Naming: one folder per quote, "<YYYY-MM-DD> <Speaker> - <short angle>",
# holding vertical.mp4 / youtube.mp4 / square.mp4 and quote.txt. The name
# depends only on the quote, so anyone filling the same (shared) folder finds
# and skips what already exists.
# --------------------------------------------------------------------------- #

_BAD_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


def safe_name(text: str, limit: int) -> str:
    """Text usable in a folder name on Windows, macOS and cloud drives,
    cut at a word boundary."""
    t = unicodedata.normalize("NFC", str(text or ""))
    t = re.sub(r"\s+", " ", _BAD_NAME_CHARS.sub(" ", t)).strip(" .-")
    if len(t) > limit:
        cut = t[:limit + 1].rsplit(" ", 1)[0] if " " in t[:limit + 1] else t[:limit]
        t = cut.strip(" .,;:-")
    return t


def clip_day(clip: dict) -> str:
    for value in (clip.get("publish_date"), str(clip.get("published") or "")[:10]):
        if value and DAY_RE.match(str(value)):
            return str(value)
    return date.today().isoformat()


def source_link(clip: dict) -> str:
    return f"https://www.youtube.com/watch?v={clip['video_id']}&t={int(clip['start_seconds'])}s"


def folder_name(clip: dict) -> str:
    speaker = safe_name(clip.get("speaker"), 40) or "Unnamed speaker"
    angle = str(clip.get("news_angle") or "")
    sp = str(clip.get("speaker") or "").strip()
    if sp and angle.lower().startswith(sp.lower()):
        angle = angle[len(sp):].lstrip(" ,:;-")       # "James Harden on X" -> "on X"
    angle = safe_name(angle, 48)
    if not angle:
        secs = int(clip["start_seconds"])
        angle = f"quote at {secs // 60}m{secs % 60:02d}s"
    return f"{clip_day(clip)} {speaker} - {angle}"


def quote_folder(out_root: Path, clip: dict) -> Path:
    """This quote's folder: the existing one whose quote.txt names this
    quote's source link, else the first free name ("... (2)" on a clash)."""
    base = folder_name(clip)
    link = source_link(clip)
    for i in range(1, 10):
        d = out_root / (base if i == 1 else f"{base} ({i})")
        if not d.exists():
            return d
        try:
            if link in (d / QUOTE_FILE).read_text(encoding="utf-8", errors="replace"):
                return d
        except OSError:
            try:
                if not any(d.iterdir()):
                    return d                     # empty: claim it
            except OSError:
                pass
    return out_root / f"{base} ({clip['video_id']}-{int(clip['start_seconds'])})"


def made_formats(out_root: Path, clip: dict) -> list:
    folder = quote_folder(out_root, clip)
    out = []
    for fmt in FORMAT_ORDER:
        try:
            if (folder / f"{fmt}.mp4").stat().st_size > 0:
                out.append(fmt)
        except OSError:
            pass
    return out


def quote_txt(clip: dict) -> str:
    return "\n".join([
        f"Speaker: {clip.get('speaker') or '(not named in the video)'}",
        f"Team: {clip.get('team') or ''}",
        f"Source: {source_link(clip)}",
        "",
        "Quote:",
        f"\"{(clip.get('text') or '').strip()}\"",
        "",
        "Draft social post:",
        (clip.get("social_post") or "").strip(),
        "",
    ])


def clean_stale_partials(folder: Path) -> None:
    """Leftovers of a copy that crashed hours ago (never one in progress)."""
    try:
        for p in folder.glob("*.partial"):
            if time.time() - p.stat().st_mtime > STALE_PARTIAL_SECS:
                remove_file(p)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Subtitles (ASS, rendered by ffmpeg's libass), timed to the spoken words
# --------------------------------------------------------------------------- #

def ass_text(text: str) -> str:
    """Neutralise ASS override syntax in untrusted text."""
    t = re.sub(r"\s+", " ", text or "").strip()
    return t.replace("\\", "/").replace("{", "(").replace("}", ")")


def ass_time(secs: float) -> str:
    secs = max(0.0, secs)
    h = int(secs // 3600)
    m = int((secs % 3600) // 60)
    s = secs - h * 3600 - m * 60
    return f"{h}:{m:02d}:{s:05.2f}"


def build_ass(chunks: list, fmt: str, offset: float, clip_len: float) -> str:
    """chunks: [(start, end, text)] in video time; offset = clip start."""
    L = FORMATS[fmt]
    w, h = L["size"]
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,Arial,{L['cap_size']},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{L['cap_outline']},1,2,{L['cap_margin_lr']},{L['cap_margin_lr']},{L['cap_margin_v']},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    for start, end, text in chunks:
        s, e = start - offset, min(end - offset, clip_len)
        if e <= 0 or s >= clip_len:
            continue
        events.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Caption,,0,0,0,,{ass_text(text)}")
    return header + "\n".join(events) + "\n"


# --------------------------------------------------------------------------- #
# Download + render
# --------------------------------------------------------------------------- #

def tail(text: str, n: int = 3) -> str:
    lines = [l for l in (text or "").strip().splitlines() if l.strip()]
    return " | ".join(lines[-n:])[:400]


DOWNLOAD_TIMEOUT_SECS = 360      # one yt-dlp try; a hung download used to hold the window for 15 minutes
DOWNLOAD_RETRY_WAIT = 5


def download_section(clip: dict, dl_start: float, dl_end: float, work: Path, ffmpeg: str) -> Path:
    """The quote's slice of the video, best quality up to 1080p. A failed or
    hung try is repeated once (YouTube and ffmpeg fail now and then and work
    a few seconds later)."""
    cmd = ytdlp_cmd() + [
        "--no-progress", "--quiet", "--no-warnings",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
        "-S", "res:1080,fps",
        "--download-sections", f"*{dl_start:.2f}-{dl_end:.2f}",
        "--force-keyframes-at-cuts",
        "--merge-output-format", "mp4",
        "--ffmpeg-location", ffmpeg,
        "-o", str(work / "src.%(ext)s"),
    ]
    why = ""
    for attempt in (1, 2):
        try:
            res = subprocess.run(cmd + visit_args(clip["video_id"]), capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=DOWNLOAD_TIMEOUT_SECS)
            files = sorted(p for p in work.glob("src.*") if p.suffix.lower() not in (".part", ".ytdl"))
            if res.returncode == 0 and files:
                return files[0]
            why = tail(res.stderr or res.stdout) or "no file produced"
        except subprocess.TimeoutExpired:
            why = f"the download hung for {DOWNLOAD_TIMEOUT_SECS // 60} minutes"
        if attempt == 1:
            log_line("link-log.txt", f"download failed for {clip['video_id']}, trying once more: {why[:300]}")
            for leftover in work.glob("src.*"):
                remove_file(leftover)
            forget_visit(clip["video_id"])       # its addresses may have expired: the second try asks afresh
            refused = is_bot_check(why)
            if refused:
                say(f"    YouTube refused the download; trying once more in {BOT_RETRY_WAIT}s")
            time.sleep(BOT_RETRY_WAIT if refused else DOWNLOAD_RETRY_WAIT)
    if is_bot_check(why):
        raise YouTubeRefused()
    raise RuntimeError(f"yt-dlp failed twice: {why}")


def centred_crop_chain(fmt: str) -> str:
    w, h = FORMATS[fmt]["size"]
    return (f"crop='2*trunc(min(iw,ih*{w}/{h})/2)':'2*trunc(min(ih,iw*{h}/{w})/2)',"
            f"scale={w}:{h}:flags=lanczos")


def filter_graph(fmt: str, ass_name: str | None, crop_chain: str | None = None) -> str:
    """vertical/square: the speaker-following crop (reframe.py) scaled to
    size; youtube: the full frame. No bands, no lower third."""
    w, h = FORMATS[fmt]["size"]
    if crop_chain:
        chain = crop_chain
    else:
        chain = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                 f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black")
    subs = f",ass={ass_name}" if ass_name else ""
    return f"[0:v]{chain},setsar=1{subs},format=yuv420p[v]"


def render_format(src: Path, fmt: str, ass_name: str | None, out_tmp: Path, work: Path, ffmpeg: str,
                  crop_chain: str | None = None) -> None:
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-filter_complex", filter_graph(fmt, ass_name, crop_chain),
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-r", "30",
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
        "-movflags", "+faststart",
        str(out_tmp),
    ]
    # cwd=work so the ass= and sendcmd f= filters get bare file names (no
    # drive-letter colon or backslashes to escape on Windows).
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                         errors="replace", cwd=str(work), timeout=900)
    if res.returncode != 0 or not out_tmp.is_file() or out_tmp.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg failed: {tail(res.stderr) or 'no output'}")


def make_clip(clip: dict, out_root: Path, formats: list, ffmpeg: str, pad: float = PAD_SECS,
              force: bool = False) -> tuple:
    """Render the chosen formats of one quote from a single download into
    its quote folder. Returns (paths made, formats that already existed)."""
    folder = quote_folder(out_root, clip)
    clean_stale_partials(folder)
    existing = [] if force else [f for f in formats if f in made_formats(out_root, clip)]
    todo = [f for f in formats if f not in existing]
    if not todo:
        return [], existing
    loc = locate_quote(clip, ffmpeg)
    drift = loc.start - float(clip["start_seconds"])
    say(f"    speech found at {loc.start:.1f}-{loc.end:.1f}s via {loc.method} (score {loc.score:.2f}, "
        f"{drift:+.1f}s vs the digest)")
    dl_start = max(0.0, loc.start - pad)
    dl_end = loc.end + pad
    clip_len = dl_end - dl_start
    chunks = caption_align.subtitle_chunks(speech_word_times(clip, loc, ffmpeg))
    say(f"    subtitles: {len(chunks)} caption(s) timed to the speech" if chunks else "    subtitles: none")

    made = []
    with WorkDir("render_") as work:
        shared = _SHARE.get("dir")
        if shared:                       # a Slack click: the Slack copies reuse this download
            src = download_section(clip, dl_start, dl_end, Path(shared), ffmpeg)
            _SHARE.update(src=src, video_id=clip.get("video_id"), loc=loc, dl_start=dl_start, dl_end=dl_end)
        else:
            src = download_section(clip, dl_start, dl_end, work, ffmpeg)     # once for every format
        created = not folder.exists()
        note = folder / QUOTE_FILE
        try:
            if not note.exists():
                (work / QUOTE_FILE).write_text(quote_txt(clip), encoding="utf-8")
                move_file(work / QUOTE_FILE, note)
            for fmt in todo:
                final = folder / f"{fmt}.mp4"
                if final.exists() and not force:
                    existing.append(fmt)          # somebody else made it meanwhile
                    continue
                w, h = FORMATS[fmt]["size"]
                ass_name = None
                if chunks:
                    ass_name = f"subs_{fmt}.ass"
                    (work / ass_name).write_text(build_ass(chunks, fmt, dl_start, clip_len), encoding="utf-8")
                crop_chain = None
                if FORMATS[fmt]["crop"] and reframe is None:
                    crop_chain = centred_crop_chain(fmt)
                    say(f"    {fmt}: centred crop (face tracking not installed)")
                elif FORMATS[fmt]["crop"]:
                    plan = reframe.plan_crop(src, w, h)
                    (work / f"crop_{fmt}.cmd").write_text(plan.sendcmd(), encoding="utf-8")
                    crop_chain = plan.filter(f"crop_{fmt}.cmd", w, h)
                    say(f"    {fmt}: {plan.note}")
                out_tmp = work / f"out_{fmt}.mp4"
                render_format(src, fmt, ass_name, out_tmp, work, ffmpeg, crop_chain)  # ffmpeg exited: closed
                if force and final.exists() and not remove_file(final):
                    raise RuntimeError(f"can't replace {final.name}: it's open in another program")
                if move_file(out_tmp, final):
                    made.append(final)
                    say(f"    saved {folder.name}{os.sep}{final.name}")
                else:
                    existing.append(fmt)
        finally:
            if reframe is not None:
                reframe.forget(src)
            # a quote folder we created but couldn't put a clip in goes away again
            if created and folder.exists() and not any(folder.glob("*.mp4")):
                remove_file(note)
                try:
                    folder.rmdir()
                except OSError:
                    pass
    return made, existing


# --------------------------------------------------------------------------- #
# "Clip it" links: presserclips://clip?v=<video id>&t=<seconds>&q=<quote no.>
# "Send to Slack" links: the same plus &slack=1
# --------------------------------------------------------------------------- #

LINK_SCHEME = "presserclips"
LINK_CLOSE_SECS = {True: 5, False: 60}     # the window stays open longer after a problem
_LINK_RULES = {"v": VIDEO_ID_RE, "t": re.compile(r"^\d{1,6}$"), "q": re.compile(r"^[1-9]\d{0,2}$")}


class BadLink(ValueError):
    """A presserclips link that isn't exactly what the digest writes."""


class NewerLink(BadLink):
    """A well-formed digest link with a part this version doesn't know (made by a
    newer digest): worth updating the app and trying again with the new code."""


def parse_clip_link(url) -> tuple:
    """(video_id, seconds, quote number) from a digest "Clip it" or "Send to
    Slack" link (see parse_clip_link_opts)."""
    return parse_clip_link_opts(url)[:3]


def parse_clip_link_opts(url) -> tuple:
    """(video_id, seconds, quote number, send to Slack) from a digest link.
    Anything but exactly presserclips://clip?v=..&t=..&q=.. (optionally
    followed by &slack=1, nothing else) is refused:
    other hosts or paths, extra or repeated parameters, fragments, spaces,
    non-ASCII, a video id that isn't 11 [A-Za-z0-9_-], non-integer numbers."""
    if not isinstance(url, str) or not 0 < len(url) <= 200:
        raise BadLink("empty or too long")
    if any(not 33 <= ord(c) <= 126 for c in url):
        raise BadLink("unexpected characters")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != LINK_SCHEME or parts.netloc.lower() != "clip":
        raise BadLink("not a presserclips://clip link")
    if parts.path not in ("", "/") or parts.fragment or parts.username or parts.password or parts.port:
        raise BadLink("unexpected parts in the link")
    try:
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise BadLink("unreadable parameters")
    keys = [k for k, _ in pairs]
    if sorted(keys) not in (["q", "t", "v"], ["q", "slack", "t", "v"]):
        extra = [(k, v) for k, v in pairs if k not in ("v", "t", "q")]
        if (sorted(k for k, _ in pairs if k in ("v", "t", "q")) == ["q", "t", "v"] and len(extra) <= 3
                and len(set(keys)) == len(keys)
                and all(re.fullmatch(r"[a-z]{1,12}", k) and re.fullmatch(r"[A-Za-z0-9]{1,12}", v) for k, v in extra)):
            raise NewerLink("the link has a part this version doesn't know")
        raise BadLink("the link must have exactly v, t and q")
    values = dict(pairs)
    for key, rule in _LINK_RULES.items():
        if not rule.fullmatch(values[key]):
            raise BadLink(f"bad {key}")
    if values.get("slack", "1") != "1":
        raise BadLink("bad slack")
    return values["v"], int(values["t"]), int(values["q"]), "slack" in values


def clip_link(video_id: str, secs: int, rank: int, slack: bool = False) -> str:
    return f"{LINK_SCHEME}://clip?v={video_id}&t={int(secs)}&q={int(rank)}" + ("&slack=1" if slack else "")


def find_linked_quote(video_id: str, secs: int, rank: int, clips: list, fetch=fetch_json) -> dict | None:
    """The digest quote a link points at: same video, same start second and
    same quote number. The 48-hour clip list first, then the stored per-video
    data of the last URL_LOOKBACK_DAYS days. None = not a known quote."""
    for c in clips:
        try:
            if (c.get("video_id") == video_id and int(c.get("start_seconds")) == secs
                    and int(c.get("rank")) == rank):
                return c
        except (TypeError, ValueError):
            continue
    today = date.today()
    for back in range(URL_LOOKBACK_DAYS + 1):
        day = (today - timedelta(days=back)).isoformat()
        try:
            data = fetch(f"{REPO_RAW}/output/{day}/{video_id}.json")
        except (urllib.error.URLError, OSError, ValueError):
            continue
        if isinstance(data, dict):
            return clip_from_video_json(data, day, video_id, secs, tolerance=0, rank=rank)
    return None


# --------------------------------------------------------------------------- #
# "Send to Slack": the quote's finished clips to #socialmedia
# --------------------------------------------------------------------------- #

class SlackSendError(Exception):
    """Why a clip wasn't sent to Slack, in plain English."""


def _post_json(url: str, payload: dict, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "nba-presser-clips/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read().decode("utf-8")).get("error")
        except Exception:
            why = None
        raise SlackSendError(why or f"the Slack sender answered HTTP {e.code}")
    except (urllib.error.URLError, OSError, ValueError):
        raise SlackSendError("couldn't reach the Slack sender. Check the internet connection and try again")


def _upload_file(upload_url: str, path: Path, timeout: int = 900) -> None:
    """The MP4's bytes straight to the one-time Slack upload address the
    Worker got for it (nothing else goes there)."""
    parts = urllib.parse.urlsplit(upload_url)
    if parts.scheme != "https" or not (parts.hostname or "").endswith(".slack.com"):
        raise SlackSendError("the Slack sender gave an unexpected upload address")
    size = path.stat().st_size
    with open(path, "rb") as fh:
        req = urllib.request.Request(upload_url, data=fh, method="POST",
                                     headers={"Content-Type": "application/octet-stream",
                                              "Content-Length": str(size),
                                              "User-Agent": "nba-presser-clips/2.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
                resp.read()
        except urllib.error.HTTPError as e:
            raise SlackSendError(f"Slack refused the {path.stem} upload (HTTP {e.code})")
        except (urllib.error.URLError, OSError):
            raise SlackSendError(f"the {path.stem} upload to Slack was cut off. Try again")


# The one download a Slack click shares between the subtitled clips and the
# text-free Slack copies (set per job by run_link; empty otherwise).
_SHARE: dict = {}


def render_raw_clips(clip: dict, formats: list, ffmpeg: str, work: Path, pad: float = PAD_SECS) -> list:
    """The Slack copies: the same cut (locate_quote, same padding) and the
    same shapes and speaker-following crop as make_clip, but no subtitles or
    any other text. Rendered into `work` (never the clips folder, whose
    subtitled clips stay as they are). Returns [(format, path)]."""
    reuse = _SHARE.get("src")
    if reuse and Path(reuse).is_file() and _SHARE.get("video_id") == clip.get("video_id") and pad == PAD_SECS:
        src = Path(reuse)                # the download make_clip already made: no second trip to YouTube
    else:
        loc = locate_quote(clip, ffmpeg)
        dl_start = max(0.0, loc.start - pad)
        dl_end = loc.end + pad
        src = download_section(clip, dl_start, dl_end, work, ffmpeg)
    out = []
    try:
        for fmt in formats:
            w, h = FORMATS[fmt]["size"]
            crop_chain = None
            if FORMATS[fmt]["crop"] and reframe is None:
                crop_chain = centred_crop_chain(fmt)
            elif FORMATS[fmt]["crop"]:
                plan = reframe.plan_crop(src, w, h)
                (work / f"crop_{fmt}.cmd").write_text(plan.sendcmd(), encoding="utf-8")
                crop_chain = plan.filter(f"crop_{fmt}.cmd", w, h)
            path = work / f"{fmt}.mp4"
            render_format(src, fmt, None, path, work, ffmpeg, crop_chain)    # ass_name=None: no text
            out.append((fmt, path))
    finally:
        if reframe is not None:
            reframe.forget(src)
    return out


def send_to_slack(clip: dict, out_root: Path, formats: list, video_id: str, secs: int, rank: int,
                  post=None, upload=None, render_raw=None, ffmpeg: str | None = None) -> str:
    """Send this quote's clips in `formats` (those in its folder) as one
    #socialmedia message, as text-free copies (render_raw_clips) rather than
    the subtitled files in the folder. Returns the channel name; raises
    SlackSendError."""
    post, upload = post or _post_json, upload or _upload_file
    render_raw = render_raw or render_raw_clips
    made = [fmt for fmt in FORMAT_ORDER if fmt in formats and fmt in made_formats(out_root, clip)]
    if not made:
        raise SlackSendError("there's no finished clip of this quote to send")
    with WorkDir("slack_") as work:
        say("    making the Slack copies (no text on screen)...")
        try:
            files = render_raw(clip, made, ffmpeg or find_ffmpeg() or "ffmpeg", work)
        except LowConfidence as e:
            raise SlackSendError(f"couldn't cut the Slack copy: {e}")
        except Exception as e:
            if isinstance(e, YouTubeRefused):
                _REFUSED["hit"] = True
            raise SlackSendError(f"couldn't make the Slack copy: {str(e).rstrip('.')}")
        return _send_files(files, video_id, secs, rank, post, upload)


def _send_files(files: list, video_id: str, secs: int, rank: int, post, upload) -> str:
    for fmt, path in files:
        if path.stat().st_size > SLACK_MAX_BYTES:
            raise SlackSendError(f"the {fmt} clip is {human_size(path.stat().st_size)}, over Slack sending's "
                                 f"{human_size(SLACK_MAX_BYTES)} limit")
    start = post(f"{SLACK_SEND_URL}/start", {
        "v": video_id, "t": int(secs), "q": int(rank),
        "files": [{"format": fmt, "size": path.stat().st_size} for fmt, path in files]})
    paths = dict(files)
    uploads = start.get("uploads") or []
    if not start.get("send_id") or sorted(u.get("format") for u in uploads) != sorted(paths):
        raise SlackSendError("the Slack sender gave an unexpected answer")
    for u in uploads:
        say(f"    uploading {u['format']} ({human_size(paths[u['format']].stat().st_size)})...")
        upload(u["upload_url"], paths[u["format"]])
    done = post(f"{SLACK_SEND_URL}/finish", {"send_id": start["send_id"]})
    return str(done.get("channel") or "#socialmedia")


# --------------------------------------------------------------------------- #
# "Send to Slack" from the HoopsMatic Studio
# --------------------------------------------------------------------------- #

STUDIO_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{12}$")


def parse_studio_link(url) -> tuple | None:
    """(token, keep) for a Studio link: exactly
    presserclips://clip?v=studio&t=0&q=0&studio=<12 letters/digits>, optionally
    followed by &keep=1 ("Download + send": leave the download where it is).
    None when the link has no studio part (a digest link). A link with a studio
    part that isn't exactly that raises BadLink."""
    if not isinstance(url, str) or not 0 < len(url) <= 200 or any(not 33 <= ord(c) <= 126 for c in url):
        return None
    parts = urllib.parse.urlsplit(url)
    try:
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    keys = [k for k, _ in pairs]
    if "studio" not in keys:
        return None
    values = dict(pairs)
    if (parts.scheme.lower() != LINK_SCHEME or parts.netloc.lower() != "clip" or parts.path not in ("", "/")
            or parts.fragment or parts.username or parts.password or parts.port
            or len(set(keys)) != len(keys) or sorted(keys) not in (["q", "studio", "t", "v"], ["keep", "q", "studio", "t", "v"])
            or (values["v"], values["t"], values["q"]) != ("studio", "0", "0")
            or not STUDIO_TOKEN_RE.fullmatch(values["studio"]) or values.get("keep", "1") != "1"):
        raise BadLink("not a valid Studio link")
    return values["studio"], "keep" in values


def download_dirs() -> list:
    """Where the browser saves downloads: Windows' Downloads folder as set in
    the registry (it can be moved, e.g. into OneDrive), then ~/Downloads."""
    dirs = []
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                value, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
                dirs.append(Path(os.path.expandvars(value)))
        except OSError:
            pass
    dirs.append(Path.home() / "Downloads")
    out = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def studio_file_match(name: str, token: str) -> bool:
    """A Studio export carrying this token: hoopsmatic-...<token>.mp4, or the
    browser's " (1)" copy of it. Nothing else is ever picked up."""
    return bool(re.fullmatch(r"hoopsmatic-[A-Za-z0-9._-]{0,150}" + re.escape(token) + r"(?: \(\d{1,3}\))?\.mp4", name))


def find_studio_download(token: str, dirs: list, wait: float = STUDIO_WAIT_SECS, poll: float = 1.0) -> Path:
    """The Studio's MP4 once the browser has finished saving it (it exists, is
    not empty, has no .part / .crdownload next to it and its size has stopped
    changing). Raises SlackSendError after `wait` seconds."""
    deadline = time.monotonic() + wait
    last = {}
    while True:
        for d in dirs:
            try:
                names = [e.name for e in os.scandir(d) if e.is_file()]
            except OSError:
                continue
            for name in names:
                if not studio_file_match(name, token):
                    continue
                path = Path(d) / name
                if any((Path(d) / (name + ext)).exists() for ext in (".part", ".crdownload")):
                    continue
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                if size > 0 and last.get(path) == size:
                    return path
                last[path] = size
        if time.monotonic() >= deadline:
            raise SlackSendError("couldn't find the video in the Downloads folder (if the browser asks where "
                                 "to save each file, save it in Downloads)")
        time.sleep(poll)


def _studio_report(token: str, state: str, error: str = "", post=None) -> None:
    """Tell the Studio panel what's happening here (never fatal)."""
    try:
        (post or _post_json)(f"{STUDIO_SEND_URL}/report", {"token": token, "state": state, "error": error[:300]}, timeout=20)
    except Exception:
        pass


def run_studio_send(token: str, keep: bool, post=None, upload=None, dirs=None, wait: float = STUDIO_WAIT_SECS) -> int:
    """Post the Studio's MP4 to #socialmedia. Send-only (keep False): the file
    leaves Downloads for the app's temp folder and is deleted once sent (put
    back in Downloads if the send fails). 0 = sent."""
    post, upload = post or _post_json, upload or _upload_file
    say("Studio video to #socialmedia")
    log_line("link-log.txt", f"studio send {token} keep={keep}")
    with WorkDir("studio_") as work:
        original = moved = None
        try:
            say("    waiting for the video in Downloads...")
            original = find_studio_download(token, dirs or download_dirs(), wait)
            size = original.stat().st_size
            if size > SLACK_MAX_BYTES:
                raise SlackSendError(f"the video is {human_size(size)}, over the {human_size(SLACK_MAX_BYTES)} limit")
            path = original
            if not keep:
                moved = work / original.name
                shutil.move(str(original), str(moved))
                path = moved
            say(f"    {path.name} ({human_size(size)})")
            start = post(f"{STUDIO_SEND_URL}/start", {"token": token, "size": size})
            if not start.get("upload_url"):
                raise SlackSendError("the Slack sender gave an unexpected answer")
            say("    uploading to Slack...")
            upload(start["upload_url"], path)
            done = post(f"{STUDIO_SEND_URL}/finish", {"token": token})
            where = str(done.get("channel") or "#socialmedia")
            say(f"Sent to {where}.")
            log_line("link-log.txt", f"studio sent {token}")
            return 0
        except SlackSendError as e:
            why = str(e).rstrip(".")
            say(f"[X] Not sent to Slack: {why}.")
            log_line("link-log.txt", f"studio send failed {token}: {why}")
            _studio_report(token, "failed", why[:1].upper() + why[1:] + ".", post=post)
            if moved is not None and moved.exists() and not original.exists():
                try:
                    shutil.move(str(moved), str(original))
                    say(f"    The video is back in {original.parent}.")
                except OSError:
                    pass
            return 1


REEXEC_ENV = "NBA_PRESSER_REEXEC"


def _own_code() -> bytes:
    try:
        return (HERE / "make_presser_clips.py").read_bytes()
    except OSError:
        return b""


def update_app() -> bool:
    """Bring the app files up to date. True when this tool's own code changed
    on disk (so the rest of the click should run with the new code)."""
    before = _own_code()
    try:
        subprocess.run([sys.executable, str(HERE / "presser_clips_setup.py"), "--update"],
                       timeout=900, stdin=subprocess.DEVNULL)
    except Exception:
        pass                                           # offline: use what's installed
    after = _own_code()
    return bool(after) and after != before


def rerun_with_new_code(url: str) -> int:
    """Hand the same link to the freshly updated tool, once, in this window."""
    log_line("link-log.txt", "updated; running the link with the new version")
    say("Updated the app; continuing with the new version...\n")
    env = dict(os.environ, **{REEXEC_ENV: "1"})
    try:
        return subprocess.run([sys.executable, str(HERE / "make_presser_clips.py"), "--link", url],
                              env=env, stdin=subprocess.DEVNULL).returncode
    except Exception as e:
        say(f"[X] Couldn't start the updated app ({type(e).__name__}). Click the link again.")
        return link_close(1)


# --------------------------------------------------------------------------- #
# The waiting list: one clip window works at a time, other clicks line up
# --------------------------------------------------------------------------- #

LOCK_STALE_SECS = 180            # the working window touches its lock every 20 s; older = it died
LOCK_BEAT_SECS = 20
QUEUE_MAX = 30


def _lock_path() -> Path:
    return app_dir() / "clip-worker.lock"


def _queue_dir() -> Path:
    return app_subdir("clip-queue")


def lock_is_held() -> bool:
    try:
        return time.time() - _lock_path().stat().st_mtime < LOCK_STALE_SECS
    except OSError:
        return False


def take_lock() -> bool:
    """Become the one window that works. False when another live window has it."""
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            if lock_is_held():
                return False
            try:
                path.unlink()                 # left by a window that died
            except OSError:
                return False
        except OSError:
            return False
    return False


def release_lock() -> None:
    try:
        _lock_path().unlink()
    except OSError:
        pass


class LockBeat:
    """Keeps the lock fresh while this window works (a thread touching the file)."""

    def __enter__(self):
        import threading
        self._stop = threading.Event()

        def beat():
            while not self._stop.wait(LOCK_BEAT_SECS):
                try:
                    os.utime(str(_lock_path()), None)
                except OSError:
                    pass
        self._t = threading.Thread(target=beat, daemon=True)
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()


_last_queue_stamp = 0


def enqueue_link(url: str) -> int:
    """Put a link on the waiting list. Returns its place in line (1 = next), 0 if the list is full."""
    d = _queue_dir()
    waiting = sorted(d.glob("*.link"))
    if len(waiting) >= QUEUE_MAX:
        return 0
    global _last_queue_stamp
    _last_queue_stamp = max(time.time_ns(), _last_queue_stamp + 1)   # Windows' clock ticks coarsely: never tie
    name = f"{_last_queue_stamp:020d}-{uuid.uuid4().hex[:6]}"
    tmp = d / f"{name}.tmp"
    tmp.write_text(url, encoding="utf-8")
    os.replace(str(tmp), str(d / f"{name}.link"))
    return len(waiting) + 1


def next_queued_link() -> str | None:
    """Take the oldest waiting link off the list (None when empty)."""
    for path in sorted(_queue_dir().glob("*.link")):
        try:
            url = path.read_text(encoding="utf-8").strip()
            path.unlink()
        except OSError:
            continue                          # another window took it
        return url
    return None


def queue_has_links() -> bool:
    return any(_queue_dir().glob("*.link"))


def run_link(url: str) -> int:
    """What a click on "Clip it" (or "Send to Slack") runs: no questions,
    progress on screen, the window closes by itself. One click is always
    enough: the app updates itself first and, when that brought new code (or
    the link comes from a newer digest), the click carries on with the new
    version instead of needing a second one."""
    log_line("link-log.txt", f"link received: {url[:200]!r}")
    say("=" * 60)
    say(f"  {APP_NAME}")
    say("=" * 60)
    rerun = os.environ.get(REEXEC_ENV) != "1"
    try:
        studio = parse_studio_link(url)
    except BadLink as e:
        log_line("link-log.txt", f"refused: {e}")
        say(f"[X] That isn't a valid Studio link ({e}). Nothing was done.")
        return link_close(1)
    if studio:
        _studio_report(studio[0], "received")          # the Studio panel: the app got the click
        if rerun and update_app():
            return rerun_with_new_code(url)
        return link_close(run_studio_send(*studio))
    try:
        video_id, secs, rank, slack = parse_clip_link_opts(url)
    except NewerLink as e:
        if rerun and update_app():
            return rerun_with_new_code(url)
        log_line("link-log.txt", f"refused: {e}")
        say(f"[X] That link needs a newer version of the app ({e}), and updating didn't bring one. "
            "Run the installer again. Nothing was done.")
        return link_close(1)
    except BadLink as e:
        log_line("link-log.txt", f"refused: {e}")
        say(f"[X] That isn't a valid clip link ({e}). Nothing was done.")
        return link_close(1)
    say(f"Quote {rank} of video {video_id} at {secs // 60}:{secs % 60:02d}")
    if lock_is_held():
        return queue_and_close(url)           # another window is working: line up, no update, no download
    if rerun and update_app():
        return rerun_with_new_code(url)
    if not take_lock():
        return queue_and_close(url)
    rc = 0
    try:
        with LockBeat():
            refresh_ytdlp()
            rc = work_through_line(url)
    finally:
        release_lock()
    return link_close(rc)


def _run_line_link(url: str) -> tuple:
    """Make (and send) one clip of the line. (exit code, refused by YouTube)."""
    try:
        video_id, secs, rank, slack = parse_clip_link_opts(url)
    except (BadLink, NewerLink) as e:
        log_line("link-log.txt", f"queued link refused: {e}")
        say(f"[X] Skipped a queued link that this version can't read ({e}).")
        return 1, False
    _REFUSED["hit"] = False
    say(f"Quote {rank} of video {video_id} at {secs // 60}:{secs % 60:02d}")
    rc = run_clip_job(video_id, secs, rank, slack)
    return rc, bool(rc and _REFUSED["hit"])


def work_through_line(url: str) -> int:
    """The clicked clip, then every click that lined up meanwhile. Clips that
    YouTube refused are kept and tried again after a few minutes (new clicks
    still go first; one success means YouTube is letting us in, so the kept
    ones go right after it). Ends with the lock released."""
    rc, held, step, due = 0, [], 0, 0.0

    def run(link: str) -> bool:
        """True unless YouTube refused it."""
        nonlocal rc
        code, refused = _run_line_link(link)
        if not refused:
            rc = rc or code
        return not refused

    def hold(link: str) -> None:
        nonlocal due
        if not held:
            due = time.time() + REFUSED_RETRY_MINS[step] * 60
        held.append(link)
        say(f"\nYouTube refused this one, so it's kept for another try at "
            f"{time.strftime('%H:%M', time.localtime(due))}.")
        say("Leave this window open. You can keep clicking other clips.")
        log_line("link-log.txt", f"kept for another try: {link[:200]!r}")

    nxt = url
    while True:
        if nxt is not None:
            if nxt in held:                       # clicked again: one copy is enough
                held.remove(nxt)
            if run(nxt):
                due = 0.0                         # YouTube is letting us in: the kept ones go now
            else:
                hold(nxt)
        nxt = next_queued_link()
        if nxt is not None:
            say("\n" + "=" * 60)
            say("Next in line")
            continue
        if not held:
            step = 0
            release_lock()
            if queue_has_links() and take_lock():     # a click landed as we finished
                continue
            return rc
        if time.time() < due:
            time.sleep(2)
            continue
        say("\n" + "=" * 60)
        say(f"Trying YouTube again ({len(held)} clip(s) kept)")
        while held and run(held[0]):
            held.pop(0)
        if not held:
            continue
        step += 1                                 # refused again: don't ask for the others now
        if step < len(REFUSED_RETRY_MINS):
            due = time.time() + REFUSED_RETRY_MINS[step] * 60
            say(f"\nStill refused. Next try at {time.strftime('%H:%M', time.localtime(due))}. Leave this window open.")
            continue
        rc, step = rc or 1, 0
        say("\n[X] YouTube kept refusing for about an hour, so these were not made:")
        for link in held:
            video_id, secs, _, _ = parse_clip_link_opts(link)
            say(f"  - https://www.youtube.com/watch?v={video_id}&t={secs}s")
            log_line("link-log.txt", f"gave up, YouTube kept refusing: {link[:200]!r}")
        held.clear()


def queue_and_close(url: str) -> int:
    place = enqueue_link(url)
    if not place:
        say(f"[X] {QUEUE_MAX} clips are already waiting. Try again in a few minutes.")
        log_line("link-log.txt", f"queue full, not queued: {url[:200]!r}")
        return link_close(1)
    log_line("link-log.txt", f"queued (place {place}): {url[:200]!r}")
    if not lock_is_held() and take_lock():
        # the other window finished while we were queueing: work now
        release_lock()
        nxt = next_queued_link()
        if nxt:
            return run_link(nxt)
    say("\nAnother clip is being made in the other window.")
    say(f"This one is in line (place {place}) and will be made and sent right after it, in order.")
    say("You can click more clips. You can close this window.")
    return link_close(0, wait=8)


def run_clip_job(video_id: str, secs: int, rank: int, slack: bool) -> int:
    """Make one quote's clips (and send them to Slack when asked). 0 = fine."""
    _REFUSED["hit"] = False
    settings = load_settings()
    out_root = Path(os.path.expanduser(settings.get("out_dir") or str(default_out_dir())))
    housekeeping(out_root, keep_days(settings))
    ffmpeg = check_tools(settings)
    if not ffmpeg:
        return 2
    try:
        clips = load_manifest(MANIFEST_URL).get("clips") or []
    except Exception:
        clips = []
    clip = find_linked_quote(video_id, secs, rank, clips)
    if not clip:
        log_line("link-log.txt", f"refused: no quote {rank} at {secs}s in {video_id}")
        say("[X] That quote isn't in the digest data (yet), so nothing was made.")
        return 1
    formats = settings_formats(settings)
    say(f"{clip.get('speaker') or 'Speaker not named'} ({clip.get('team') or '?'}); "
        f"formats: {', '.join(formats)}\n")
    with WorkDir("share_") as share_dir:
        _SHARE.clear()
        if slack:
            _SHARE["dir"] = str(share_dir)    # one download for the clips and the Slack copies
        try:
            rc = render_all([clip], out_root, formats, ffmpeg, PAD_SECS, False)
            log_line("link-log.txt", f"done rc={rc} {video_id} {secs}s q{rank}")
            if slack and not made_formats(out_root, clip):
                rc = rc or 1
                say("\n[X] Not sent to Slack: the clip itself couldn't be made (the reason is above).")
                log_line("link-log.txt", f"Slack send skipped {video_id} {secs}s q{rank}: no clip was made")
            elif slack:
                say("\nSending to Slack...")
                try:
                    where = send_to_slack(clip, out_root, formats, video_id, secs, rank, ffmpeg=ffmpeg)
                    say(f"Sent to {where}.")
                    log_line("link-log.txt", f"sent to Slack {video_id} {secs}s q{rank}")
                except SlackSendError as e:
                    say(f"[X] Not sent to Slack: {str(e).rstrip('.')}.")
                    log_line("link-log.txt", f"Slack send failed {video_id} {secs}s q{rank}: {e}")
                    rc = rc or 1
        finally:
            src = _SHARE.get("src")
            if reframe is not None and src:
                reframe.forget(Path(src))
            _SHARE.clear()
    return rc


def link_close(rc: int, wait: int | None = None) -> int:
    override = os.environ.get("NBA_PRESSER_LINK_WAIT", "")        # tests
    wait = int(override) if override.isdigit() else (wait if wait is not None else LINK_CLOSE_SECS[rc == 0])
    say(f"\nThis window closes in {wait} seconds.")
    try:
        time.sleep(wait)
    except KeyboardInterrupt:
        pass
    return rc


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def housekeeping(out_root: Path, days: int) -> None:
    """Every run: move notes/logs out of the clips folder, then delete files
    older than `days` there and in the app's notes/tmp folders. Never fatal."""
    try:
        tidy_clips_folder(out_root)
        run_cleanup(out_root, days)
    except Exception as e:
        say(f"(cleanup skipped: {type(e).__name__}: {e})")


def ask(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        return ""


def ask_formats(default: list) -> list:
    say()
    say("Which formats?")
    for f in FORMAT_ORDER:
        say(f"  {FORMATS[f]['letter'].upper()} = {FORMATS[f]['label']}")
    say(f"Press Enter for {format_letters(default)}, or type letters (e.g. VS):")
    while True:
        try:
            return parse_formats(ask("> "), default)
        except ValueError as e:
            say(f"  {e}. Try again.")


def render_all(todo: list, out_root: Path, formats: list, ffmpeg: str, pad: float, force: bool) -> int:
    made, failures, low_conf, already = [], [], [], 0
    for i, clip in enumerate(todo, start=1):
        label = f"{clip.get('speaker') or '?'} ({clip.get('team') or '?'}) {clip.get('video_id')} " \
                f"@{clip.get('start_seconds')}s"
        say(f"[{i}/{len(todo)}] {label}")
        problem = valid_clip(clip)
        if problem:
            say(f"    skipped: {problem}")
            failures.append((label, problem))
            continue
        try:
            new, existing = make_clip(clip, out_root, formats, ffmpeg, pad, force)
        except LowConfidence as e:
            say(f"    SKIPPED (low confidence): {e}")
            log_line("link-log.txt", f"clip skipped {clip.get('video_id')} {clip.get('start_seconds')}s: {str(e)[:300]}")
            low_conf.append((label, str(e)))
            continue
        except Exception as e:
            if isinstance(e, YouTubeRefused):
                _REFUSED["hit"] = True
            say(f"    FAILED: {e}")
            log_line("link-log.txt", f"clip failed {clip.get('video_id')} {clip.get('start_seconds')}s: {str(e)[:300]}")
            failures.append((label, str(e)))
            continue
        if existing:
            already += len(existing)
            say(f"    already in the folder: {', '.join(existing)}")
        made += new

    say()
    say("=" * 60)
    say(f"Done. {len(made)} clip file(s) made, {already} already in the folder, "
        f"{len(low_conf)} quote(s) skipped (low confidence), {len(failures)} failed.")
    say(f"Clips folder: {out_root}")
    say("Each quote has its own folder there, with quote.txt (the quote, source link and draft post).")
    if low_conf:
        say()
        say("Skipped because the quote couldn't be located reliably (not cut, to avoid a wrong clip):")
        for label, reason in low_conf:
            say(f"  - {label}: {reason}")
    if failures:
        say()
        say("Failed:")
        for label, reason in failures:
            say(f"  - {label}: {reason}")
        if any("Sign in" in r or "JavaScript" in r or "js runtime" in r.lower() for _, r in failures):
            say()
            say("Tip: YouTube refused the download. " + fix_hint())
    return 0 if made or not todo or low_conf or not failures else 1


def main(argv: list | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if "--link" in argv:
        # what the presserclips: link type runs: exactly "--link URL", nothing else
        if len(argv) != 2 or argv[0] != "--link":
            log_line("link-log.txt", f"refused arguments: {argv!r}"[:300])
            say("[X] A clip link must come on its own. Nothing was done.")
            return link_close(1)
        return run_link(argv[1])
    ap = argparse.ArgumentParser(description="Make presser clips (vertical, YouTube, square) from the digest")
    ap.add_argument("--manifest", default=MANIFEST_URL)
    ap.add_argument("--settings", default=str(SETTINGS_PATH))
    ap.add_argument("--out", default="")
    ap.add_argument("--formats", default="", help="V, Y and/or S (default: from settings, else all three)")
    ap.add_argument("--url", default="", help="clip the quote at this timestamped YouTube link")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--team", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--pad", type=float, default=PAD_SECS)
    ap.add_argument("--all", action="store_true", help="every clip from the last 48 hours")
    ap.add_argument("--pick", default="", help="numbers from the list, e.g. 1,3,5-7")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP, help="default selection size")
    ap.add_argument("--yes", action="store_true", help="don't ask; use the default selection")
    ap.add_argument("--type", choices=CONTENT_TYPES, help="default selection from one type only")
    ap.add_argument("--no-cleanup", action="store_true", help="skip the old-file cleanup")
    ap.add_argument("type_letter", nargs="?", default="",
                    help="P = pressers, D = podcasts, O = one-offs (same as --type)")
    args = ap.parse_args(argv)
    if args.type_letter:
        letter = args.type_letter.strip().lower()[:1]
        if letter not in TYPE_LETTERS:
            ap.error("type must be P (pressers), D (podcasts) or O (one-offs)")
        args.type = TYPE_LETTERS[letter]

    settings = load_settings(Path(args.settings))
    out_root = Path(os.path.expanduser(args.out or settings.get("out_dir") or str(default_out_dir())))
    default_formats = settings_formats(settings)
    try:
        fixed_formats = parse_formats(args.formats, default_formats) if args.formats else None
    except ValueError as e:
        ap.error(str(e))
    interactive = sys.stdin.isatty() and not (args.yes or args.all or args.pick or args.type or args.url)

    if not args.no_cleanup:
        housekeeping(out_root, keep_days(settings))

    ffmpeg = check_tools(settings)
    if not ffmpeg:
        return 2

    say("Downloading the clip list...")
    try:
        manifest = load_manifest(args.manifest)
    except Exception as e:
        say(f"[X] Could not load the clip list: {e}")
        return 2
    clips = manifest.get("clips") or []
    for c in clips:
        c.setdefault("clip_id", f"{c.get('video_id')}_{c.get('start_seconds')}_{c.get('end_seconds')}")
    say(f"Clip list updated {manifest.get('generated_at', '?')}: {len(clips)} quote(s) from the last "
        f"{manifest.get('window_hours', 48)} hours. Saving to: {out_root}")

    if args.url:
        clip, why = find_quote_for_url(args.url, clips)
        if not clip:
            say(f"[X] Can't clip that link: {why}.")
            return 1
        return render_all([clip], out_root, fixed_formats or default_formats, ffmpeg, args.pad, args.force)

    if args.team:
        clips = [c for c in clips if args.team.lower() in str(c.get("team") or "").lower()]
    ordered, latest, n_latest = order_clips(manifest, clips)

    if not interactive:
        if args.all:
            chosen = ordered
        elif args.pick:
            chosen = [ordered[i - 1] for i in parse_pick(args.pick, len(ordered))]
        else:
            chosen = [ordered[i - 1] for i in default_selection(ordered, latest, args.top, args.type)]
        if args.limit > 0:
            chosen = chosen[:args.limit]
        formats = fixed_formats or default_formats
        say(f"{len(chosen)} quote(s) chosen; formats: {', '.join(formats)}")
        return render_all(chosen, out_root, formats, ffmpeg, args.pad, args.force)

    # Interactive: the latest run's quotes first; MORE shows the whole 48 hours.
    view = [c for c in ordered if latest and c.get("run_id") == latest] or ordered
    showing_all = len(view) == len(ordered)
    while True:
        if not view:
            say("No clips in the list right now.")
        else:
            say()
            say("Quotes from the latest cloud run" if not showing_all else
                f"All quotes from the last {manifest.get('window_hours', 48)} hours")
            print_pick_list(view, out_root)
        say()
        say(f"Enter = top {args.top} by score   P / D / O = top {args.top} pressers / podcasts / one-offs")
        say("Numbers = those quotes (e.g. 1,3,5-7)   ALL = every quote above"
            + ("" if showing_all else "   MORE = show the last 48 hours"))
        say("Or paste a timestamped YouTube link from the digest to clip that one quote.   Q = quit")
        answer = ask("> ").strip()
        low = answer.lower()
        chosen = []
        if low in ("q", "quit", "exit"):
            return 0
        if low == "more" and not showing_all:
            view, showing_all = ordered, True
            continue
        if parse_youtube_url(answer)[0]:
            clip, why = find_quote_for_url(answer, clips)
            if not clip:
                say(f"  Can't clip that link: {why}.")
                continue
            say(f"  Found: {clip.get('speaker') or 'speaker not named'} ({clip.get('team') or '?'}): "
                f"{(clip.get('news_angle') or clip.get('text') or '')[:90]}")
            chosen = [clip]
        elif not view:
            continue
        elif not answer:
            chosen = [view[i - 1] for i in default_selection(view, latest, args.top)]
        elif low == "all":
            chosen = list(view)
        elif low in TYPE_LETTERS:
            nums = default_selection(view, latest, args.top, TYPE_LETTERS[low])
            chosen = [view[i - 1] for i in nums if clip_type(view[i - 1]) == TYPE_LETTERS[low]]
            if not chosen:
                say("  No quotes of that type in this list.")
                continue
        else:
            try:
                chosen = [view[i - 1] for i in parse_pick(answer, len(view))]
            except ValueError as e:
                say(f"  {e}. Try again.")
                continue
            if not chosen:
                say("  Those numbers aren't on the list. Try again.")
                continue
        break

    if args.limit > 0:
        chosen = chosen[:args.limit]
    formats = fixed_formats or ask_formats(default_formats)
    say(f"\n{len(chosen)} quote(s), formats: {', '.join(formats)}\n")
    return render_all(chosen, out_root, formats, ffmpeg, args.pad, args.force)


if __name__ == "__main__":
    sys.exit(main())
