"""
Offline tests for the clip tool: "Clip it" links, quote folders, the
speaker-following crop, speech-timed subtitles, cleanup, setup, installers.

    python -m unittest discover -s pressers_v2/tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PV2 = HERE.parent
sys.path.insert(0, str(PV2))
# logs / tmp of the app go to a throwaway folder, never the real one
os.environ.setdefault("NBA_PRESSER_APP_DIR", tempfile.mkdtemp(prefix="npc_app_"))
os.environ.setdefault("NBA_PRESSER_LINK_WAIT", "0")

import caption_align as ca  # noqa: E402
import make_presser_clips as mc  # noqa: E402
import presser_clips_setup as setup_mod  # noqa: E402
import reframe  # noqa: E402

sys.path.insert(0, str(PV2 / "tools"))
import build_installers  # noqa: E402

try:
    import cv2
    import numpy as np
    HAVE_CV2 = True
except ImportError:
    HAVE_CV2 = False

TEXT = "Putting everything together, obviously it is going to take some time."
CLIP = {"video_id": "J5unk3vEQmk", "start_seconds": 118, "end_seconds": 126, "speaker": "James Harden",
        "team": "Cleveland Cavaliers", "publish_date": "2026-09-30", "content_type": "presser", "rank": 2,
        "news_angle": "James Harden on Mario and Peyton's camp", "text": TEXT,
        "social_post": "Harden on the Cavs", "clip_url": "https://www.youtube.com/watch?v=J5unk3vEQmk&t=118s"}
FOLDER = "2026-09-30 James Harden - on Mario and Peyton's camp"


def timed(text: str, start: float, step: float = 0.3) -> list:
    toks = ca.norm_words(text)
    return [(start + i * step, start + i * step + step * 0.9, t) for i, t in enumerate(toks)]


def located(word_level=True):
    return mc.Located(118.4, 121.9, "captions", 0.92, timed(TEXT, 118.4), word_level)


class FakeRender:
    """Stands in for yt-dlp + ffmpeg: counts downloads, records what each
    format got, writes small files."""

    def __init__(self, fail_formats=(), loc=None):
        self.downloads, self.renders, self.fail = 0, [], set(fail_formats)
        self.ass, self.crops, self.raw_ass = {}, {}, []
        self.loc = loc or located()

    def download(self, clip, a, b, work, ffmpeg):
        self.downloads += 1
        src = work / "src.mp4"
        src.write_bytes(b"source")
        return src

    def render(self, src, fmt, ass_name, out_tmp, work, ffmpeg, crop_chain=None):
        self.renders.append(fmt)
        if work.name.startswith("slack_"):
            self.raw_ass.append(ass_name)
        self.ass[fmt] = (work / ass_name).read_text(encoding="utf-8") if ass_name else None
        self.crops[fmt] = crop_chain
        if fmt in self.fail:
            raise RuntimeError("ffmpeg failed: boom")
        out_tmp.write_bytes(f"video {fmt}".encode())

    def patch(self):
        plan = reframe.Plan(608, 1080, [100.0] * 90, [0.0] * 90, True, "face found in 18/18 samples")
        return mock.patch.multiple(mc, download_section=self.download, render_format=self.render,
                                   locate_quote=lambda clip, ffmpeg: self.loc,
                                   reframe=mock.Mock(plan_crop=lambda src, w, h: plan, forget=lambda s: None))


class TempDirs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "clips"
        self.app = Path(self.tmp.name) / "app"
        self.env = mock.patch.dict(os.environ, {"NBA_PRESSER_APP_DIR": str(self.app)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def files(self, root=None):
        root = root or self.out
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# --------------------------------------------------------------------------- #
# "Clip it" links
# --------------------------------------------------------------------------- #

class LinkTests(unittest.TestCase):
    def test_valid_links(self):
        p = mc.parse_clip_link
        self.assertEqual(p("presserclips://clip?v=J5unk3vEQmk&t=118&q=2"), ("J5unk3vEQmk", 118, 2))
        self.assertEqual(p("presserclips://clip/?q=2&t=118&v=J5unk3vEQmk"), ("J5unk3vEQmk", 118, 2))
        self.assertEqual(p("PRESSERCLIPS://clip?v=-RVFB1Uu9QM&t=0&q=1"), ("-RVFB1Uu9QM", 0, 1))
        self.assertEqual(mc.clip_link("J5unk3vEQmk", 118, 2), "presserclips://clip?v=J5unk3vEQmk&t=118&q=2")
        # "Send to Slack": the same link plus slack=1
        self.assertEqual(p("presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1"), ("J5unk3vEQmk", 118, 2))
        self.assertEqual(mc.parse_clip_link_opts("presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1"),
                         ("J5unk3vEQmk", 118, 2, True))
        self.assertEqual(mc.parse_clip_link_opts("presserclips://clip?v=J5unk3vEQmk&t=118&q=2"),
                         ("J5unk3vEQmk", 118, 2, False))
        self.assertEqual(mc.clip_link("J5unk3vEQmk", 118, 2, slack=True),
                         "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1")

    def test_anything_else_is_refused(self):
        bad = [
            "", "x" * 300, "https://clip?v=J5unk3vEQmk&t=118&q=2", "presserclips://evil?v=J5unk3vEQmk&t=118&q=2",
            "presserclips://clip/x?v=J5unk3vEQmk&t=118&q=2", "presserclips://clip?v=J5unk3vEQmk&t=118",
            "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&out=C:/x", "presserclips://clip?v=J5unk3vEQmk&v=x&t=1&q=2",
            "presserclips://clip?v=J5unk3vEQm&t=118&q=2", "presserclips://clip?v=J5unk3vEQmk1&t=118&q=2",
            "presserclips://clip?v=J5unk3vEQm!&t=118&q=2", "presserclips://clip?v=J5unk3vEQm%22&t=118&q=2",
            "presserclips://clip?v=J5unk3vEQmk&t=1.5&q=2", "presserclips://clip?v=J5unk3vEQmk&t=-1&q=2",
            "presserclips://clip?v=J5unk3vEQmk&t=1e3&q=2", "presserclips://clip?v=J5unk3vEQmk&t=1234567&q=2",
            "presserclips://clip?v=J5unk3vEQmk&t=118&q=0", "presserclips://clip?v=J5unk3vEQmk&t=118&q=1000",
            "presserclips://clip?v=J5unk3vEQmk&t=118&q=2#x", "presserclips://clip?v=J5unk3vEQmk&t=118&q= 2",
            'presserclips://clip?v=J5unk3vEQmk&t=118&q=2" --out "C:\\x', "presserclips://user@clip?v=J5unk3vEQmk&t=1&q=2",
            "presserclips://clip:99?v=J5unk3vEQmk&t=1&q=2", "presserclips://clip?v=J5unk3vEQmk&t=\uff11&q=2",
            "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&", "presserclips://clip?v=J5unk3vEQmk;t=118;q=2", None,
            "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=0", "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=",
            "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1&slack=1",
            "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=yes", "presserclips://clip?v=J5unk3vEQmk&t=118&slack=1",
            "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1&channel=general",
        ]
        for url in bad:
            with self.assertRaises(mc.BadLink, msg=repr(url)):
                mc.parse_clip_link(url)

    def test_link_must_match_a_known_quote(self):
        clips = [dict(CLIP)]

        def offline(url):
            raise urllib.error.URLError("offline")
        self.assertEqual(mc.find_linked_quote("J5unk3vEQmk", 118, 2, clips, fetch=offline)["rank"], 2)
        self.assertIsNone(mc.find_linked_quote("J5unk3vEQmk", 118, 3, clips, fetch=offline))   # wrong number
        self.assertIsNone(mc.find_linked_quote("J5unk3vEQmk", 119, 2, clips, fetch=offline))   # wrong second

    def test_link_found_in_stored_video_data(self):
        day = mc.date.today().isoformat()
        data = {"video_title": "Media Day", "channel_team": "Chicago Bulls", "content_type": "oneoff",
                "quotes": [{"rank": 1, "speaker": "Caleb Wilson", "start_seconds": 14, "end_seconds": 20,
                            "summary_phrase": "rookie vibes", "quote": "Just with the flow."},
                           {"rank": 2, "speaker": "Unidentified speaker", "start_seconds": 34, "end_seconds": 40,
                            "summary_phrase": "x", "quote": "Something else."}]}

        def fetch(url):
            if url.endswith(f"/output/{day}/auzyc8y-uNI.json"):
                return data
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        clip = mc.find_linked_quote("auzyc8y-uNI", 34, 2, [], fetch=fetch)
        self.assertEqual((clip["rank"], clip["speaker"], clip["text"], clip["publish_date"]),
                         (2, "", "Something else.", day))
        self.assertIsNone(mc.find_linked_quote("auzyc8y-uNI", 34, 1, [], fetch=fetch))

    def test_link_mode_takes_nothing_else(self):
        with mock.patch.object(mc, "run_link", side_effect=AssertionError("must not run")):
            self.assertEqual(mc.main(["--link", "presserclips://clip?v=J5unk3vEQmk&t=118&q=2", "--out", "x"]), 1)
            self.assertEqual(mc.main(["--out", "x", "--link", "presserclips://clip?v=J5unk3vEQmk&t=118&q=2"]), 1)

    def test_bad_link_does_nothing(self):
        with mock.patch.object(mc.subprocess, "run", side_effect=AssertionError("no update on a bad link")), \
                mock.patch.object(mc, "render_all", side_effect=AssertionError("no render")):
            for url in ("presserclips://clip?v=J5unk3vEQm!&t=118&q=2", "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&out=C:/x",
                        "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&x=1&x=2", "presserclips://clip?v=J5unk3vEQmk&t=118"):
                self.assertEqual(mc.run_link(url), 1, url)

    def test_link_from_a_newer_digest_updates_then_runs_with_the_new_code(self):
        """An install older than the digest: the click updates the app and the
        same click carries on with the new version (no second click)."""
        url = "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&caption=1"
        self.assertRaises(mc.NewerLink, mc.parse_clip_link, url)
        runs = []
        code = iter([b"old", b"new"])

        def fake_run(cmd, **kw):
            runs.append((cmd[1:], kw.get("env", {}).get(mc.REEXEC_ENV)))
            return mock.Mock(returncode=0)
        with mock.patch.object(mc.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(mc, "_own_code", side_effect=lambda: next(code)), \
                mock.patch.object(mc, "render_all", side_effect=AssertionError("old code must not render")):
            self.assertEqual(mc.run_link(url), 0)
        self.assertTrue(runs[0][0][0].endswith("presser_clips_setup.py") and runs[0][0][1] == "--update")
        self.assertEqual((runs[1][0][1:], runs[1][1]), (["--link", url], "1"))
        self.assertTrue(runs[1][0][0].endswith("make_presser_clips.py"))

        # nothing new to update to: refused, nothing rendered, no loop
        with mock.patch.object(mc.subprocess, "run", return_value=mock.Mock(returncode=0)) as run, \
                mock.patch.object(mc, "_own_code", return_value=b"same"), \
                mock.patch.object(mc, "render_all", side_effect=AssertionError("no render")):
            self.assertEqual(mc.run_link(url), 1)
        self.assertEqual(run.call_count, 1)                       # the update only
        # already the re-run: never updates or re-runs again
        with mock.patch.dict(os.environ, {mc.REEXEC_ENV: "1"}), \
                mock.patch.object(mc.subprocess, "run", side_effect=AssertionError("no second update")):
            self.assertEqual(mc.run_link(url), 1)

    def test_an_update_with_new_code_finishes_the_click_in_the_new_version(self):
        url = "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1"
        code = iter([b"old", b"new"])
        runs = []
        with mock.patch.object(mc.subprocess, "run", side_effect=lambda cmd, **kw: runs.append(cmd[1:]) or mock.Mock(returncode=0)), \
                mock.patch.object(mc, "_own_code", side_effect=lambda: next(code)), \
                mock.patch.object(mc, "render_all", side_effect=AssertionError("old code must not render")):
            self.assertEqual(mc.run_link(url), 0)
        self.assertEqual(runs[1][1:], ["--link", url])

    def test_good_link_renders_that_quote_in_default_formats_without_questions(self):
        seen = {}

        def fake_render_all(todo, out_root, formats, ffmpeg, pad, force):
            seen.update(todo=todo, out=out_root, formats=formats)
            return 0
        with tempfile.TemporaryDirectory() as tmp:
            settings = {"out_dir": str(Path(tmp) / "clips"), "formats": ["vertical", "square"], "keep_days": 7}
            with mock.patch.object(mc.subprocess, "run"), \
                    mock.patch("builtins.input", side_effect=AssertionError("no questions")), \
                    mock.patch.multiple(mc, load_settings=lambda path=None: settings,
                                        check_tools=lambda s=None: "ffmpeg", render_all=fake_render_all,
                                        load_manifest=lambda src: {"clips": [dict(CLIP)]},
                                        housekeeping=lambda out, days: None):
                rc = mc.main(["--link", "presserclips://clip?v=J5unk3vEQmk&t=118&q=2"])
        self.assertEqual(rc, 0)
        self.assertEqual((seen["formats"], [c["rank"] for c in seen["todo"]]), (["vertical", "square"], [2]))


class SendToSlackTests(TempDirs):
    def make_files(self, *formats):
        folder = self.out / FOLDER
        folder.mkdir(parents=True)
        (folder / mc.QUOTE_FILE).write_text(mc.quote_txt(CLIP), encoding="utf-8")
        for fmt in formats:
            (folder / f"{fmt}.mp4").write_bytes(f"video {fmt}".encode())
        return folder

    def fake_worker(self, finish=None):
        posts, uploads = [], []

        def post(url, payload):
            posts.append((url, payload))
            if url.endswith("/start"):
                return {"ok": True, "send_id": "a" * 32,
                        "uploads": [{"format": f["format"], "upload_url": f"https://files.slack.com/up/{f['format']}"}
                                    for f in payload["files"]]}
            if finish:
                raise finish
            return {"ok": True, "channel": "#socialmedia"}
        return posts, uploads, post, lambda url, path: uploads.append((url, path.name))

    def fake_raw(self, seen=None):
        """render_raw_clips stand-in: text-free copies in the work folder."""
        def render_raw(clip, formats, ffmpeg, work):
            if seen is not None:
                seen.append((list(formats), work))
            out = []
            for fmt in formats:
                (work / f"{fmt}.mp4").write_bytes(f"raw {fmt}".encode())
                out.append((fmt, work / f"{fmt}.mp4"))
            return out
        return render_raw

    def test_sends_the_default_formats_that_were_made_as_one_message(self):
        folder = self.make_files("vertical", "youtube", "square")
        posts, uploads, post, upload = self.fake_worker()
        seen = []
        where = mc.send_to_slack(CLIP, self.out, ["vertical", "square"], "J5unk3vEQmk", 118, 2,
                                 post=post, upload=upload, render_raw=self.fake_raw(seen))
        self.assertEqual(where, "#socialmedia")
        # the text-free copies are what's sent (sizes of "raw vertical" / "raw square"), not the folder's files
        self.assertEqual(posts[0], (f"{mc.SLACK_SEND_URL}/start", {
            "v": "J5unk3vEQmk", "t": 118, "q": 2,
            "files": [{"format": "vertical", "size": 12}, {"format": "square", "size": 10}]}))
        self.assertEqual(posts[1], (f"{mc.SLACK_SEND_URL}/finish", {"send_id": "a" * 32}))
        self.assertEqual(uploads, [("https://files.slack.com/up/vertical", "vertical.mp4"),
                                   ("https://files.slack.com/up/square", "square.mp4")])
        self.assertEqual(seen[0][0], ["vertical", "square"])
        self.assertNotEqual(seen[0][1].parent, folder)
        # the clips folder is untouched and the Slack copies are gone afterwards
        self.assertEqual((folder / "vertical.mp4").read_bytes(), b"video vertical")
        self.assertEqual(self.files(), [f"{FOLDER}/quote.txt", f"{FOLDER}/square.mp4",
                                        f"{FOLDER}/vertical.mp4", f"{FOLDER}/youtube.mp4"])
        self.assertFalse(seen[0][1].exists())
        self.assertEqual(mc.SLACK_SEND_URL, "https://hh-slack-video-poster.thejorgesierra.workers.dev/send-clip")

    def test_nothing_made_nothing_sent(self):
        posts, _, post, upload = self.fake_worker()
        with self.assertRaisesRegex(mc.SlackSendError, "no finished clip"):
            mc.send_to_slack(CLIP, self.out, ["vertical"], "J5unk3vEQmk", 118, 2, post=post, upload=upload,
                             render_raw=self.fake_raw())
        self.assertEqual(posts, [])

    def test_too_big_is_refused_before_contacting_the_worker(self):
        self.make_files("vertical")
        posts, _, post, upload = self.fake_worker()
        with mock.patch.object(mc, "SLACK_MAX_BYTES", 5), \
                self.assertRaisesRegex(mc.SlackSendError, "over Slack sending"):
            mc.send_to_slack(CLIP, self.out, ["vertical"], "J5unk3vEQmk", 118, 2, post=post, upload=upload,
                             render_raw=self.fake_raw())
        self.assertEqual(posts, [])

    def test_a_slack_copy_that_cant_be_made_is_not_sent(self):
        self.make_files("vertical")
        posts, _, post, upload = self.fake_worker()

        def low(clip, formats, ffmpeg, work):
            raise mc.LowConfidence("no match")
        with self.assertRaisesRegex(mc.SlackSendError, "couldn't cut the Slack copy"):
            mc.send_to_slack(CLIP, self.out, ["vertical"], "J5unk3vEQmk", 118, 2, post=post, upload=upload,
                             render_raw=low)
        self.assertEqual(posts, [])

    def test_upload_only_goes_to_slack(self):
        folder = self.make_files("vertical")
        for url in ("http://files.slack.com/x", "https://evil.example/x", "https://slack.com.evil.example/x"):
            with self.assertRaisesRegex(mc.SlackSendError, "unexpected upload address"):
                mc._upload_file(url, folder / "vertical.mp4")

    def test_one_click_on_a_fresh_install_makes_the_clip_then_sends_it(self):
        """Nobody clicked Clip it before: the clips folder doesn't even exist yet."""
        settings = {"out_dir": str(self.out), "formats": ["vertical", "youtube", "square"], "keep_days": 7}
        fake = FakeRender()
        posts, uploads = [], []

        def post(url, payload):
            posts.append((url.rsplit("/", 1)[1], payload))
            if url.endswith("/start"):
                return {"ok": True, "send_id": "b" * 32,
                        "uploads": [{"format": f["format"], "upload_url": f"https://files.slack.com/u/{f['format']}"}
                                    for f in payload["files"]]}
            return {"ok": True, "channel": "#socialmedia"}
        self.assertFalse(self.out.exists())
        with fake.patch(), \
                mock.patch.object(mc.subprocess, "run", return_value=mock.Mock(returncode=0)), \
                mock.patch("builtins.input", side_effect=AssertionError("no questions")), \
                mock.patch.multiple(mc, load_settings=lambda path=None: settings, check_tools=lambda s=None: "ffmpeg",
                                    load_manifest=lambda src: {"clips": [dict(CLIP)]},
                                    speech_word_times=lambda clip, loc, ffmpeg: [],
                                    _post_json=post, _upload_file=lambda u, p: uploads.append((u, p.name))):
            rc = mc.main(["--link", "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1"])
        self.assertEqual(rc, 0)
        # ONE download feeds both the clips folder and the text-free Slack copies (two renders each)
        self.assertEqual(fake.downloads, 1)
        self.assertEqual(sorted(fake.renders), ["square", "square", "vertical", "vertical", "youtube", "youtube"])
        self.assertEqual(fake.raw_ass, [None, None, None])
        self.assertEqual(sorted(p.name for p in (self.out / FOLDER).iterdir()),
                         ["quote.txt", "square.mp4", "vertical.mp4", "youtube.mp4"])
        self.assertEqual([p[0] for p in posts], ["start", "finish"])
        self.assertEqual([f["format"] for f in posts[0][1]["files"]], ["vertical", "youtube", "square"])
        self.assertEqual([n for _, n in uploads], ["vertical.mp4", "youtube.mp4", "square.mp4"])

    def test_send_to_slack_link_makes_then_sends_and_shows_the_result(self):
        self.make_files("vertical")
        sent = []
        settings = {"out_dir": str(self.out), "formats": ["vertical"], "keep_days": 7}

        def run(link, send):
            with mock.patch.object(mc.subprocess, "run"), \
                    mock.patch("builtins.input", side_effect=AssertionError("no questions")), \
                    mock.patch.multiple(mc, load_settings=lambda path=None: settings,
                                        check_tools=lambda s=None: "ffmpeg", render_all=lambda *a: 0,
                                        load_manifest=lambda src: {"clips": [dict(CLIP)]},
                                        housekeeping=lambda out, days: None, send_to_slack=send), \
                    mock.patch.object(mc, "say") as say:
                rc = mc.main(["--link", link])
            return rc, " ".join(str(c.args[0]) for c in say.call_args_list if c.args)

        def ok(clip, out_root, formats, v, t, q, ffmpeg=None):
            sent.append((clip["rank"], formats, v, t, q))
            return "#socialmedia"
        rc, shown = run("presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1", ok)
        self.assertEqual((rc, sent), (0, [(2, ["vertical"], "J5unk3vEQmk", 118, 2)]))
        self.assertIn("Sent to #socialmedia.", shown)

        def refused(*a, **kw):
            raise mc.SlackSendError("The limit of 30 clips an hour to Slack has been reached. Try again in 5 minutes.")
        rc, shown = run("presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1", refused)
        self.assertEqual(rc, 1)
        self.assertIn("[X] Not sent to Slack: The limit of 30 clips an hour", shown)
        self.assertNotIn("minutes..", shown)

        rc, _ = run("presserclips://clip?v=J5unk3vEQmk&t=118&q=2", AssertionError)   # plain Clip it: no send
        self.assertEqual(rc, 0)


# --------------------------------------------------------------------------- #
# Quote folders
# --------------------------------------------------------------------------- #

class StudioSendTests(TempDirs):
    """"Send to Slack" in the HoopsMatic Studio: a presserclips link with a
    studio token; the app posts the Studio's download to #socialmedia."""
    TOKEN = "AbCdEf123456"
    LINK = "presserclips://clip?v=studio&t=0&q=0&studio=AbCdEf123456"

    def setUp(self):
        super().setUp()
        self.dl = Path(tempfile.mkdtemp(prefix="npc_dl_"))
        self.posts, self.uploads = [], []

    def post(self, url, payload, timeout=60):
        self.posts.append((url.rsplit("/", 1)[-1], payload))
        step = url.rsplit("/", 1)[-1]
        if step == "start":
            return {"ok": True, "upload_url": "https://files.slack.com/upload/v1/x"}
        if step == "finish":
            return {"ok": True, "channel": "#socialmedia"}
        return {"ok": True}

    def upload(self, url, path):
        self.uploads.append((url, path.name, path.read_bytes()))

    def video(self, name=None, body=b"mp4" * 100):
        path = self.dl / (name or f"hoopsmatic-studio-send-{self.TOKEN}.mp4")
        path.write_bytes(body)
        return path

    def test_studio_links_are_exact(self):
        self.assertEqual(mc.parse_studio_link(self.LINK), (self.TOKEN, False))
        self.assertEqual(mc.parse_studio_link(self.LINK + "&keep=1"), (self.TOKEN, True))
        self.assertEqual(mc.parse_studio_link("presserclips://clip/?v=studio&t=0&q=0&studio=AbCdEf123456"), (self.TOKEN, False))
        self.assertIsNone(mc.parse_studio_link("presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1"))
        for bad in ("presserclips://clip?v=studio&t=0&q=0&studio=short",
                    "presserclips://clip?v=studio&t=0&q=0&studio=AbCdEf12345!",
                    "presserclips://clip?v=studio&t=0&q=0&studio=AbCdEf123456&keep=2",
                    "presserclips://clip?v=studio&t=0&q=0&studio=AbCdEf123456&out=x",
                    "presserclips://clip?v=J5unk3vEQmk&t=0&q=0&studio=AbCdEf123456",
                    "presserclips://evil?v=studio&t=0&q=0&studio=AbCdEf123456",
                    "presserclips://clip?v=studio&t=0&q=0&studio=AbCdEf123456&studio=AbCdEf123457",
                    "presserclips://clip?v=studio&t=0&q=0&studio=AbCdEf123456#x"):
            self.assertRaises(mc.BadLink, mc.parse_studio_link, bad)

    def test_an_older_app_sees_a_newer_link_and_updates_itself(self):
        """The link's v/t/q placeholders: the digest parser (what older
        versions run first) calls it a newer link, so the click updates the
        app and runs again with the new code, with nothing to do by hand."""
        self.assertRaises(mc.NewerLink, mc.parse_clip_link_opts, self.LINK)
        self.assertRaises(mc.NewerLink, mc.parse_clip_link_opts, self.LINK + "&keep=1")
        self.assertLessEqual(len(self.LINK + "&keep=1"), 200)

    def test_only_a_studio_export_with_this_token_is_picked_up(self):
        m = mc.studio_file_match
        self.assertTrue(m(f"hoopsmatic-studio-send-{self.TOKEN}.mp4", self.TOKEN))
        self.assertTrue(m(f"hoopsmatic-compare-lebron-james-1080x1080-{self.TOKEN}.mp4", self.TOKEN))
        self.assertTrue(m(f"hoopsmatic-studio-send-{self.TOKEN} (1).mp4", self.TOKEN))
        self.assertFalse(m(f"hoopsmatic-studio-send-{self.TOKEN}.mp4.exe", self.TOKEN))
        self.assertFalse(m(f"secret-{self.TOKEN}.mp4", self.TOKEN))
        self.assertFalse(m(f"hoopsmatic-studio-send-{self.TOKEN}x.mp4", self.TOKEN))
        self.assertFalse(m("hoopsmatic-studio-send-ZZZZZZZZZZZZ.mp4", self.TOKEN))

    def test_send_only_posts_the_download_then_deletes_it(self):
        self.video()
        rc = mc.run_studio_send(self.TOKEN, False, post=self.post, upload=self.upload, dirs=[self.dl], wait=5)
        self.assertEqual(rc, 0)
        self.assertEqual([p[0] for p in self.posts], ["start", "finish"])
        self.assertEqual(self.posts[0][1], {"token": self.TOKEN, "size": 300})
        self.assertEqual(self.uploads[0][1:], (f"hoopsmatic-studio-send-{self.TOKEN}.mp4", b"mp4" * 100))
        self.assertEqual(list(self.dl.iterdir()), [])                         # gone from Downloads
        self.assertEqual(list((mc.app_dir() / "tmp").glob("studio_*")), [])  # and from the temp folder

    def test_download_and_send_leaves_the_download(self):
        path = self.video(f"hoopsmatic-compare-x-1080x1080-{self.TOKEN}.mp4")
        self.assertEqual(mc.run_studio_send(self.TOKEN, True, post=self.post, upload=self.upload, dirs=[self.dl], wait=5), 0)
        self.assertTrue(path.exists())
        self.assertEqual(self.uploads[0][1], path.name)

    def test_a_failed_send_puts_the_video_back_and_tells_the_studio(self):
        path = self.video()

        def post(url, payload, timeout=60):
            if url.endswith("/finish"):
                raise mc.SlackSendError("Slack said \"not_in_channel\"")
            return self.post(url, payload, timeout)
        self.assertEqual(mc.run_studio_send(self.TOKEN, False, post=post, upload=self.upload, dirs=[self.dl], wait=5), 1)
        self.assertTrue(path.exists())
        self.assertEqual(self.posts[-1][0], "report")
        self.assertEqual(self.posts[-1][1]["state"], "failed")
        self.assertIn("not_in_channel", self.posts[-1][1]["error"])

    def test_no_download_found(self):
        self.video("hoopsmatic-studio-send-ZZZZZZZZZZZZ.mp4")
        self.assertEqual(mc.run_studio_send(self.TOKEN, False, post=self.post, upload=self.upload, dirs=[self.dl], wait=0.2), 1)
        self.assertEqual([p[0] for p in self.posts], ["report"])
        self.assertIn("Downloads", self.posts[0][1]["error"])
        self.assertEqual(self.uploads, [])

    def test_a_download_still_in_progress_is_not_sent(self):
        self.video()
        (self.dl / f"hoopsmatic-studio-send-{self.TOKEN}.mp4.crdownload").write_bytes(b"x")
        self.assertRaises(mc.SlackSendError, mc.find_studio_download, self.TOKEN, [self.dl], 0.2, 0.05)

    def test_the_link_runs_the_studio_send_and_never_the_digest_path(self):
        with mock.patch.object(mc, "update_app", return_value=False), \
                mock.patch.object(mc, "_post_json", side_effect=self.post), \
                mock.patch.object(mc, "run_studio_send", return_value=0) as send, \
                mock.patch.object(mc, "render_all", side_effect=AssertionError("no clip")):
            self.assertEqual(mc.run_link(self.LINK + "&keep=1"), 0)
        send.assert_called_once_with(self.TOKEN, True)
        self.assertEqual(self.posts[0], ("report", {"token": self.TOKEN, "state": "received", "error": ""}))

    def test_a_bad_studio_link_does_nothing(self):
        with mock.patch.object(mc.subprocess, "run", side_effect=AssertionError("no update")), \
                mock.patch.object(mc, "run_studio_send", side_effect=AssertionError("no send")):
            self.assertEqual(mc.run_link("presserclips://clip?v=studio&t=0&q=0&studio=../../x"), 1)


class NamingTests(TempDirs):
    def test_folder_name(self):
        self.assertEqual(mc.folder_name(CLIP), FOLDER)
        long = dict(CLIP, news_angle="James Harden explains why the Cavaliers bench depth will decide their whole "
                                     "season in the East")
        name = mc.folder_name(long)
        self.assertTrue(name.startswith("2026-09-30 James Harden - explains why"))
        self.assertLessEqual(len(name.split(" - ", 1)[1]), 48)
        self.assertFalse(name.endswith((" ", ".")))
        self.assertEqual(mc.folder_name(dict(CLIP, speaker="", news_angle="")),
                         "2026-09-30 Unnamed speaker - quote at 1m58s")

    def test_untrusted_text_stays_a_plain_folder_name(self):
        clip = dict(CLIP, publish_date="../../etc", speaker='..\\x/"y"', news_angle='a: b? *c* <d> |e|')
        folder = mc.quote_folder(self.out, clip)
        self.assertEqual(folder.parent, self.out)
        for ch in '<>:"/\\|?*':
            self.assertNotIn(ch, folder.name)
        self.assertRegex(folder.name, r"^\d{4}-\d{2}-\d{2} ")

    def test_same_name_other_quote_gets_its_own_folder(self):
        first = self.out / FOLDER
        first.mkdir(parents=True)
        (first / "quote.txt").write_text("Source: https://www.youtube.com/watch?v=OTHERvideo1&t=5s\n",
                                         encoding="utf-8")
        self.assertEqual(mc.quote_folder(self.out, CLIP).name, FOLDER + " (2)")
        (first / "quote.txt").write_text(mc.quote_txt(CLIP), encoding="utf-8")
        self.assertEqual(mc.quote_folder(self.out, CLIP), first)

    def test_quote_txt(self):
        txt = mc.quote_txt(CLIP)
        for part in ("Speaker: James Harden", "Team: Cleveland Cavaliers",
                     "Source: https://www.youtube.com/watch?v=J5unk3vEQmk&t=118s", f'"{TEXT}"',
                     "Draft social post:\nHarden on the Cavs"):
            self.assertIn(part, txt)


class RenderTests(TempDirs):
    def test_quote_folder_holds_only_the_clips_and_quote_txt(self):
        fake = FakeRender()
        with fake.patch():
            made, existing = mc.make_clip(dict(CLIP), self.out, list(mc.FORMAT_ORDER), "ffmpeg")
        self.assertEqual(fake.downloads, 1)
        self.assertEqual(self.files(), [f"{FOLDER}/quote.txt", f"{FOLDER}/square.mp4",
                                        f"{FOLDER}/vertical.mp4", f"{FOLDER}/youtube.mp4"])
        self.assertEqual([p.name for p in made], ["vertical.mp4", "youtube.mp4", "square.mp4"])
        self.assertEqual(list((self.app / "tmp").iterdir()), [])          # temp renders removed
        # crop for vertical/square, full frame for youtube
        self.assertIn("crop@rf=w=608:h=1080", fake.crops["vertical"])
        self.assertIn("crop@rf", fake.crops["square"])
        self.assertIsNone(fake.crops["youtube"])
        # second run: everything exists, nothing downloaded or rendered
        with fake.patch():
            made, existing = mc.make_clip(dict(CLIP), self.out, list(mc.FORMAT_ORDER), "ffmpeg")
        self.assertEqual((made, existing, fake.downloads), ([], ["vertical", "youtube", "square"], 1))
        # someone deleted the square one: only that is rendered again
        (self.out / FOLDER / "square.mp4").unlink()
        fake.renders.clear()
        with fake.patch():
            mc.make_clip(dict(CLIP), self.out, list(mc.FORMAT_ORDER), "ffmpeg")
        self.assertEqual((fake.renders, fake.downloads), (["square"], 2))

    def test_only_chosen_formats(self):
        with FakeRender().patch():
            mc.make_clip(dict(CLIP), self.out, ["square"], "ffmpeg")
        self.assertEqual(self.files(), [f"{FOLDER}/quote.txt", f"{FOLDER}/square.mp4"])

    def test_subtitles_are_timed_words_and_there_is_no_lower_third(self):
        fake = FakeRender()
        with fake.patch():
            mc.make_clip(dict(CLIP), self.out, ["vertical"], "ffmpeg", pad=0.5)
        ass = fake.ass["vertical"]
        self.assertNotIn("Style: Lower", ass)
        events = [line for line in ass.splitlines() if line.startswith("Dialogue:")]
        texts = [e.split(",,")[-1] for e in events]
        self.assertEqual(" ".join(texts), TEXT)                          # the quote, nothing else
        for t in texts:
            self.assertTrue(2 <= len(t.split()) <= 4, t)
        # the first caption starts when its first word is spoken: 118.4 - (118.4 - 0.5) = 0.5s in
        self.assertTrue(events[0].startswith("Dialogue: 0,0:00:00.50,"), events[0])

    def test_no_word_timing_means_no_subtitles(self):
        fake = FakeRender(loc=located(word_level=False))
        with fake.patch(), mock.patch.object(mc, "whisper_words",
                                             side_effect=mc.LowConfidence("faster-whisper isn't installed")):
            mc.make_clip(dict(CLIP), self.out, ["youtube"], "ffmpeg")
        self.assertIsNone(fake.ass["youtube"])
        self.assertTrue((self.out / FOLDER / "youtube.mp4").is_file())

    def test_whisper_word_times_when_captions_are_line_level(self):
        fake = FakeRender(loc=located(word_level=False))
        with fake.patch(), mock.patch.object(mc, "whisper_words", return_value=timed(TEXT, 118.6)):
            mc.make_clip(dict(CLIP), self.out, ["youtube"], "ffmpeg", pad=0.5)
        self.assertIn("Dialogue: 0,0:00:00.70,", fake.ass["youtube"])

    def test_failed_first_render_leaves_no_folder(self):
        fake = FakeRender(fail_formats={"vertical"})
        with fake.patch(), self.assertRaises(RuntimeError):
            mc.make_clip(dict(CLIP), self.out, ["vertical"], "ffmpeg")
        self.assertEqual(self.files(), [])
        self.assertFalse((self.out / FOLDER).exists())

    def test_failed_later_render_keeps_what_was_made(self):
        fake = FakeRender(fail_formats={"youtube"})
        with fake.patch(), self.assertRaises(RuntimeError):
            mc.make_clip(dict(CLIP), self.out, list(mc.FORMAT_ORDER), "ffmpeg")
        self.assertEqual(self.files(), [f"{FOLDER}/quote.txt", f"{FOLDER}/vertical.mp4"])

    def test_move_is_one_rename_on_the_same_drive(self):
        src = self.out.parent / "local.mp4"
        src.write_bytes(b"mine")
        final = self.out / "shared" / "vertical.mp4"
        seen = []
        real_replace = os.replace

        def spy(a, b):
            seen.append((Path(a).name, Path(b).name))
            real_replace(a, b)
        with mock.patch.object(mc.os, "replace", spy):
            self.assertTrue(mc.move_file(src, final))
        self.assertEqual(seen, [("local.mp4", "vertical.mp4")])
        self.assertEqual((final.read_bytes(), src.exists()), (b"mine", False))

    def test_move_across_drives_goes_through_a_partial_name(self):
        src = self.out.parent / "local.mp4"
        src.write_bytes(b"mine")
        final = self.out / "vertical.mp4"
        seen = []
        real_replace = os.replace

        def cross_device(a, b):
            if Path(a) == src:
                err = OSError(18, "Invalid cross-device link")
                err.winerror = 17
                raise err
            seen.append((Path(a).name, Path(b).name, Path(a).read_bytes()))
            real_replace(a, b)
        with mock.patch.object(mc.os, "replace", cross_device):
            self.assertTrue(mc.move_file(src, final))
        self.assertEqual(seen, [("vertical.mp4.partial", "vertical.mp4", b"mine")])
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["vertical.mp4"])

    def test_move_never_overwrites_someone_elses_clip(self):
        src = self.out.parent / "local.mp4"
        src.write_bytes(b"mine")
        final = self.out / "vertical.mp4"
        final.parent.mkdir(parents=True)
        final.write_bytes(b"theirs")
        self.assertFalse(mc.move_file(src, final))
        self.assertEqual((final.read_bytes(), src.exists()), (b"theirs", False))

    def test_busy_file_is_retried(self):
        calls = []

        def flaky(path):
            calls.append(path)
            if len(calls) < 3:
                err = PermissionError(13, "being used by another process")
                err.winerror = 32
                raise err
        with mock.patch.object(mc, "RETRY_WAITS", (0, 0, 0)), mock.patch.object(mc.os, "remove", flaky):
            self.assertTrue(mc.remove_file(self.out / "x"))
        self.assertEqual(len(calls), 3)


# --------------------------------------------------------------------------- #
# Formats, subtitles, reframing
# --------------------------------------------------------------------------- #

class FormatTests(unittest.TestCase):
    def test_parse_formats(self):
        allf = list(mc.FORMAT_ORDER)
        self.assertEqual(mc.parse_formats("", allf), ["vertical", "youtube", "square"])
        self.assertEqual(mc.parse_formats("", ["square"]), ["square"])
        self.assertEqual(mc.parse_formats("sv", allf), ["vertical", "square"])
        self.assertEqual(mc.parse_formats("V, Y", allf), ["vertical", "youtube"])
        self.assertEqual(mc.parse_formats("all", ["square"]), allf)
        with self.assertRaises(ValueError):
            mc.parse_formats("x", allf)

    def test_sizes_and_crop(self):
        self.assertEqual({f: (spec["size"], spec["crop"]) for f, spec in mc.FORMATS.items()},
                         {"vertical": ((1080, 1920), True), "youtube": ((1920, 1080), False),
                          "square": ((1080, 1080), True)})

    def test_no_bands_anywhere(self):
        for fmt in mc.FORMAT_ORDER:
            crop = ("sendcmd=f=c.cmd,crop@rf=w=608:h=1080:x=0:y=0,scale=1080:1920"
                    if mc.FORMATS[fmt]["crop"] else None)
            g = mc.filter_graph(fmt, "subs.ass", crop)
            for banned in ("boxblur", "overlay", "split"):
                self.assertNotIn(banned, g, fmt)
            self.assertTrue(g.endswith(",setsar=1,ass=subs.ass,format=yuv420p[v]"), g)
        self.assertIn("scale=1920:1080", mc.filter_graph("youtube", None))
        self.assertNotIn("ass=", mc.filter_graph("youtube", None))
        self.assertIn("crop=", mc.centred_crop_chain("vertical"))

    def test_ass_text_is_neutralised(self):
        ass = mc.build_ass([(10.0, 11.0, "hello {\\an8} world")], "square", 9.5, 5.0)
        self.assertIn("hello (/an8) world", ass)
        self.assertIn("Dialogue: 0,0:00:00.50,0:00:01.50,Caption", ass)


class SubtitleTests(unittest.TestCase):
    def test_quote_words_get_spoken_times_with_punctuation(self):
        words = timed("we are in the right direction mario has been great", 10.0)
        wt = ca.quote_word_times("We are in the right direction. Mario has really been great!", words, 10, 14)
        self.assertEqual([w[2] for w in wt][:6], ["We", "are", "in", "the", "right", "direction."])
        self.assertEqual(wt[0][0], 10.0)
        really = next(w for w in wt if w[2] == "really")       # missing from captions: interpolated
        has = next(w for w in wt if w[2] == "has")
        self.assertGreaterEqual(really[0], has[0])

    def test_too_few_matches_means_no_timing(self):
        self.assertEqual(ca.quote_word_times("Completely different words here",
                                             timed("nothing alike at all", 5), 5, 7), [])

    def test_chunks_are_two_to_four_words(self):
        words = timed("we are in the right direction mario has really been great", 10.0)
        wt = ca.quote_word_times("We are in the right direction. Mario has really been great!", words, 10, 14)
        chunks = ca.subtitle_chunks(wt)
        for start, end, text in chunks:
            self.assertTrue(2 <= len(text.split()) <= 4, text)
            self.assertLess(start, end)
        self.assertEqual([c[2] for c in chunks],
                         ["We are in the", "right direction.", "Mario has really", "been great!"])
        starts = [c[0] for c in chunks]
        self.assertEqual(starts, sorted(starts))

    def test_word_level_caption_detection(self):
        auto = {"events": [{"tStartMs": 0, "dDurationMs": 2000,
                            "segs": [{"utf8": "we"}, {"utf8": " are", "tOffsetMs": 400}]}]}
        manual = {"events": [{"tStartMs": 0, "dDurationMs": 2000, "segs": [{"utf8": "We are here."}]}]}
        self.assertTrue(ca.json3_has_word_timing(json.dumps(auto)))
        self.assertFalse(ca.json3_has_word_timing(json.dumps(manual)))
        vtt = ("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nwe<00:00:01.400><c> are</c><00:00:01.700><c> here</c>\n\n"
               "00:00:03.000 --> 00:00:03.010\nwe are here\n")
        self.assertEqual([(round(a, 2), w) for a, _, w in ca.word_timings_from_vtt(vtt)],
                         [(1.0, "we"), (1.4, "are"), (1.7, "here")])
        self.assertEqual(ca.word_timings_from_vtt("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nno inline times\n"), [])


class ReframeTests(unittest.TestCase):
    def test_crop_sizes(self):
        self.assertEqual(reframe.crop_size(1920, 1080, 1080, 1920), (608, 1080))
        self.assertEqual(reframe.crop_size(1920, 1080, 1080, 1080), (1080, 1080))
        self.assertEqual(reframe.crop_size(1280, 720, 1080, 1920), (404, 720))
        self.assertEqual(reframe.crop_size(1440, 1080, 1080, 1920), (608, 1080))

    def _path(self, centers, crop=608, src=1920):
        times = [i / reframe.SAMPLE_FPS for i in range(len(centers))]
        return reframe.camera_path(times, centers, crop, src)

    def test_small_head_movements_do_not_move_the_camera(self):
        import random
        rnd = random.Random(1)
        cam = self._path([900 + rnd.uniform(-25, 25) for _ in range(60)])
        self.assertLess(max(cam) - min(cam), 3)                         # no jitter

    def test_walking_speaker_is_followed_smoothly(self):
        centers = [500] * 12 + [500 + 40 * i for i in range(20)] + [1300] * 30
        cam = self._path(centers)
        steps = [b - a for a, b in zip(cam, cam[1:])]
        self.assertTrue(all(s >= -1 for s in steps))                    # never swings back
        self.assertLessEqual(max(steps), reframe.MAX_PAN_PER_SEC * 608 / reframe.SAMPLE_FPS + 1)
        self.assertAlmostEqual(cam[-1] + 304, 1300, delta=0.12 * 608)    # ends with the face in frame

    def test_camera_cut_is_a_cut_not_a_pan(self):
        cam = self._path([400] * 20 + [1600] * 20)
        self.assertLess(cam[19] + 304, 700)
        self.assertGreater(cam[21] + 304, 1400)                         # there within a few frames

    def test_gaps_hold_the_last_position_and_no_face_means_centre(self):
        samples = [(0.0, (400, 500)), (0.2, None), (0.4, None), (0.6, (420, 500))]
        _, xs, _, found = reframe.fill_gaps(samples, 1920, 1080)
        self.assertEqual((xs, found), ([400, 400, 400, 420], True))
        _, xs, ys, found = reframe.fill_gaps([(0.0, None), (0.2, None)], 1920, 1080)
        self.assertEqual((xs, ys, found), ([960, 960], [540, 540], False))

    def test_missing_face_tracking_falls_back_to_a_centred_crop(self):
        with mock.patch.object(reframe, "detect_samples", side_effect=ImportError("no cv2")), \
                mock.patch.object(reframe, "probe_size", lambda v: (1920, 1080, 2.0)):
            plan = reframe.plan_crop(Path("nowhere.mp4"), 1080, 1920)
        reframe.forget(Path("nowhere.mp4"))
        self.assertFalse(plan.tracked)
        self.assertEqual((plan.cw, plan.ch, round(plan.xs[0])), (608, 1080, 656))

    def test_sendcmd_has_one_line_per_change(self):
        plan = reframe.Plan(608, 1080, [10.0, 10.0, 12.0], [0.0, 0.0, 0.0], True, "")
        self.assertEqual(plan.sendcmd(), "0.000 crop@rf x 10;\n0.067 crop@rf x 12;\n")
        self.assertEqual(plan.filter("c.cmd", 1080, 1920),
                         "sendcmd=f=c.cmd,crop@rf=w=608:h=1080:x=10:y=0,scale=1080:1920:flags=lanczos")

    @unittest.skipUnless(HAVE_CV2, "OpenCV not installed")
    def test_real_face_detection_follows_the_face(self):
        face = cv2.imread(str(HERE / "fixtures" / "face" / "mona-lisa.jpg"))
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "moving.avi"
            out = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"MJPG"), 30, (1280, 720))
            for i in range(150):                       # still 1s, walks 1.7s, still 3.3s
                x = 100 if i < 30 else min(850, 100 + (i - 30) * 15)
                frame = np.full((720, 1280, 3), (115, 77, 38), np.uint8)
                frame[150:150 + face.shape[0], x:x + face.shape[1]] = face
                out.write(frame)
            out.release()
            plan = reframe.plan_crop(video, 1080, 1920)
            reframe.forget(video)
        self.assertTrue(plan.tracked, plan.note)
        face_start, face_end = 100 + 150, 850 + 150                      # face centre, first / last frame
        self.assertLess(abs(plan.xs[5] + plan.cw / 2 - face_start), 0.15 * plan.cw)
        self.assertLess(abs(plan.xs[-1] + plan.cw / 2 - face_end), 0.15 * plan.cw)


# --------------------------------------------------------------------------- #
# Cleanup and housekeeping
# --------------------------------------------------------------------------- #

def make_file(path: Path, age_days: float, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    t = time.time() - age_days * 86400
    os.utime(path, (t, t))
    return path


class CleanupTests(TempDirs):
    def test_keep_days(self):
        self.assertEqual(mc.keep_days({}), 0)                          # no installer settings: never delete
        self.assertEqual(mc.keep_days({"out_dir": "x"}), 7)
        self.assertEqual(mc.keep_days({"out_dir": "x", "keep_days": 0}), 0)

    def test_whole_quote_folders_go_when_old(self):
        old = self.out / "2026-09-20 Joe Mazzulla - on defense"
        for name, size in (("vertical.mp4", 1000), ("square.mp4", 500), ("quote.txt", 24)):
            make_file(old / name, 9, size)
        young = self.out / "2026-09-30 James Harden - on Mario"
        make_file(young / "vertical.mp4", 9)                            # old file in a folder still in use
        make_file(young / "square.mp4", 1)
        legacy = make_file(self.out / "2026-09-20" / "pressers" / "x_vertical.mp4", 8, 7)
        n, freed = mc.run_cleanup(self.out, 7)
        self.assertFalse(old.exists())
        self.assertEqual(sorted(p.name for p in young.iterdir()), ["square.mp4", "vertical.mp4"])
        self.assertFalse(legacy.exists() or (self.out / "2026-09-20").exists())
        self.assertEqual((n, freed), (2, 1000 + 500 + 24 + 7))
        log = (self.app / "logs" / "cleanup-log.txt").read_text(encoding="utf-8")
        self.assertIn("deleted 1 quote folder(s) older than 7 days", log)

    def test_zero_days_and_unsafe_folders_delete_nothing(self):
        old = make_file(self.out / "2026-09-01 A - b" / "vertical.mp4", 100)
        self.assertEqual(mc.run_cleanup(self.out, 0), (0, 0))
        with mock.patch.object(mc, "unsafe_clips_folder", lambda p: "that folder holds other files"):
            self.assertEqual(mc.run_cleanup(self.out, 7)[0], 0)
        self.assertTrue(old.exists())

    @unittest.skipIf(os.name == "nt", "symlinks need extra rights on Windows")
    def test_cleanup_never_follows_a_link_out_of_the_folder(self):
        outside = make_file(Path(self.tmp.name) / "elsewhere" / "precious.mp4", 30)
        self.out.mkdir(parents=True)
        os.symlink(outside.parent, self.out / "2026-09-01 Link - x")
        os.symlink(outside.parent, self.out / "link")
        mc.run_cleanup(self.out, 7)
        self.assertTrue(outside.exists())

    def test_tidy_moves_old_notes_and_logs_but_not_quote_txt(self):
        make_file(self.out / "2026-09-30 James Harden - on Mario" / "quote.txt", 1)
        make_file(self.out / "2026-09-30" / "pressers" / "b.txt", 1)
        make_file(self.out / "pc-job-log.txt", 1)
        self.assertEqual(mc.tidy_clips_folder(self.out), 2)
        self.assertEqual(self.files(), ["2026-09-30 James Harden - on Mario/quote.txt"])
        self.assertTrue((self.app / "notes" / "2026-09-30" / "b.txt").is_file())
        self.assertTrue((self.app / "logs" / "pc-job-log.txt").is_file())


class MainTests(unittest.TestCase):
    def test_settings_choose_folder_and_formats_for_unattended_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "settings.json").write_text(json.dumps({"out_dir": str(tmp / "Shared clips"),
                                                           "formats": ["square", "vertical"]}))
            (tmp / "m.json").write_text(json.dumps({"latest_run_id": "R2", "clips": [
                dict(CLIP, run_id="R2", news_score=7), dict(CLIP, start_seconds=200, end_seconds=210,
                                                            run_id="R1", news_score=9)]}))
            seen = {}

            def fake_render_all(todo, out_root, formats, ffmpeg, pad, force):
                seen.update(todo=todo, out=out_root, formats=formats)
                return 0
            with mock.patch.multiple(mc, check_tools=lambda s=None: "ffmpeg", render_all=fake_render_all):
                rc = mc.main(["--yes", "--settings", str(tmp / "settings.json"), "--manifest", str(tmp / "m.json")])
        self.assertEqual(rc, 0)
        self.assertEqual(seen["out"], tmp / "Shared clips")
        self.assertEqual(seen["formats"], ["vertical", "square"])
        self.assertEqual([c["start_seconds"] for c in seen["todo"]], [118])      # latest run only

    def test_default_folder_is_the_users_home(self):
        self.assertEqual(mc.default_out_dir(), Path.home() / "Documents" / "presser-clips")


# --------------------------------------------------------------------------- #
# Setup
# --------------------------------------------------------------------------- #

class SetupTests(unittest.TestCase):
    def _setup(self, tmp: Path, answers: list):
        answers = iter(answers)
        calls = {}
        with mock.patch.object(setup_mod, "APP_DIR", tmp), \
                mock.patch.object(setup_mod, "ask", lambda prompt: next(answers)), \
                mock.patch.multiple(setup_mod, make_desktop_shortcut=lambda: "desktop",
                                    register_link=lambda: calls.setdefault("link", "registered"),
                                    disable_auto=lambda: calls.setdefault("auto_off", "")), \
                mock.patch.object(mc, "find_ffmpeg", lambda s=None: "/x/ffmpeg"):
            self.assertEqual(setup_mod.setup(), 0)
        return json.loads((tmp / "settings.json").read_text(encoding="utf-8")), calls

    def test_three_questions_and_no_automatic_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            target = tmp / "My Drive" / "Social & clips"
            settings, calls = self._setup(tmp, [f'"{target}"', "14", "vs"])
            self.assertEqual(list(target.iterdir()), [])          # the write test left nothing behind
        self.assertEqual((settings["out_dir"], settings["keep_days"], settings["formats"], settings["auto_run"]),
                         (str(target), 14, ["vertical", "square"], False))
        self.assertEqual(set(calls), {"link", "auto_off"})        # links registered, old task removed

    def test_enter_takes_the_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with mock.patch.object(mc, "default_out_dir", lambda: tmp / "Documents" / "presser-clips"):
                settings, _ = self._setup(tmp, ["", "", ""])
        self.assertEqual(settings["out_dir"], str(tmp / "Documents" / "presser-clips"))
        self.assertEqual((settings["keep_days"], settings["formats"]), (7, ["vertical", "youtube", "square"]))

    def test_folder_check_closes_its_test_file_and_accepts_an_undeletable_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "C presser-clips ñ"
            self.assertEqual(setup_mod.check_folder(folder), "")
            self.assertEqual(list(folder.iterdir()), [])
            with mock.patch.object(mc, "remove_file", lambda p: False):    # delete keeps failing
                self.assertEqual(setup_mod.check_folder(folder), "")
            self.assertNotEqual(setup_mod.check_folder(Path("relative/clips")), "")

    def test_folders_with_other_files_are_refused(self):
        home = Path.home()
        for bad in (home, home / "Documents", home / "Desktop", Path(home.anchor),
                    home / "Library" / "CloudStorage" / "GoogleDrive-x" / "My Drive"):
            self.assertIn("other files" if bad != Path(home.anchor) else "drive",
                          setup_mod.check_folder(bad), str(bad))

    def test_windows_link_command_passes_the_link_as_one_argument(self):
        py, tool = Path("App") / "venv" / "python.exe", Path("App") / "make_presser_clips.py"
        self.assertEqual(setup_mod.link_command(py, tool), f'"{py}" "{tool}" --link "%1"')

    def test_mac_app_declares_the_link_type_and_quotes_the_link(self):
        info = setup_mod.add_url_type({"CFBundleExecutable": "applet"})
        self.assertEqual(info["CFBundleURLTypes"][0]["CFBundleURLSchemes"], ["presserclips"])
        self.assertIn("quoted form of theURL", setup_mod.MAC_HANDLER)
        self.assertIn("--link", setup_mod.MAC_HANDLER)

    def test_disable_auto_turns_off_an_older_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "settings.json").write_text(json.dumps({"out_dir": "x", "auto_run": True}))
            with mock.patch.object(setup_mod, "APP_DIR", tmp), \
                    mock.patch.multiple(setup_mod, IS_WINDOWS=False, IS_MAC=False):
                setup_mod.disable_auto()
            self.assertFalse(json.loads((tmp / "settings.json").read_text())["auto_run"])

    def test_update_checks_the_model_and_python_files(self):
        class Resp:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self.body
        bodies = {name: (b"print('ok')\n" if name.endswith(".py") else b"tampered")
                  for name in setup_mod.UPDATE_FILES}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with mock.patch.object(setup_mod, "APP_DIR", tmp), \
                    mock.patch.object(setup_mod.urllib.request, "urlopen",
                                      lambda req, **kw: Resp(bodies[req.full_url.split("/pressers_v2/", 1)[1]])), \
                    mock.patch.object(setup_mod, "ensure_packages", lambda: None):
                changed = setup_mod.update()
            self.assertEqual(changed, len(setup_mod.UPDATE_FILES) - 1)
            self.assertFalse((tmp / setup_mod.MODEL_FILE).exists())      # failed its checksum
            self.assertTrue((tmp / "reframe.py").is_file())


class InstallerTests(unittest.TestCase):
    SHIPPED = ["make_presser_clips.py", "caption_align.py", "reframe.py", "presser_pc_job.py",
               "presser_clips_setup.py", "install-presser-clips.bat", "run-presser-clips.bat",
               "install-presser-clips-mac.command", "run-presser-clips-mac.command", "CLIPS-GUIDE.md"]

    def test_no_hardcoded_user_paths_or_tokens(self):
        for name in self.SHIPPED:
            text = (PV2 / name).read_text(encoding="utf-8")
            for bad in ("Jorge", "C:\\Users", "/Users/", "/home/", "Authorization", "ghp_", "github_pat_"):
                self.assertNotIn(bad, text, f"{name} contains {bad!r}")

    def test_line_endings_and_exec_bits(self):
        for name in ("install-presser-clips.bat", "run-presser-clips.bat"):
            raw = (PV2 / name).read_bytes()
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), name)
        for name in ("install-presser-clips-mac.command", "run-presser-clips-mac.command"):
            raw = (PV2 / name).read_bytes()
            self.assertNotIn(b"\r", raw, name)
            self.assertTrue(raw.startswith(b"#!/bin/bash\n"), name)
            if os.name != "nt":
                self.assertTrue(os.access(PV2 / name, os.X_OK), name)
                res = subprocess.run(["bash", "-n", str(PV2 / name)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_installers_fetch_every_file_the_app_updates(self):
        win = (PV2 / "install-presser-clips.bat").read_text(encoding="utf-8")
        mac = (PV2 / "install-presser-clips-mac.command").read_text(encoding="utf-8")
        for name in setup_mod.UPDATE_FILES:
            self.assertIn(name.replace("/", "\\") if name.startswith("models/") else name, win)
            self.assertIn(name, mac)
            self.assertTrue((PV2 / name).is_file())
        self.assertIn("opencv-python-headless", win)
        self.assertIn("opencv-python-headless", mac)
        self.assertNotIn("presser_pc_job", win + mac)                    # automatic mode is retired

    def test_shipped_model_matches_its_checksum(self):
        import hashlib
        self.assertEqual(hashlib.sha256((PV2 / setup_mod.MODEL_FILE).read_bytes()).hexdigest(),
                         setup_mod.MODEL_SHA256)

    def test_pages_downloads_match_the_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            built = build_installers.build(Path(tmp))
            for path in built:
                published = PV2.parent / "docs" / "presser-clips" / path.name
                self.assertEqual(path.read_bytes(), published.read_bytes(),
                                 f"{published.name} is stale: run python pressers_v2/tools/build_installers.py")


class ClipQueueTests(TempDirs):
    """Several Send to Slack clicks at once: one window works, the others line up."""
    A = "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1"
    B = "presserclips://clip?v=aY5DWYY3ce0&t=247&q=2&slack=1"
    C = "presserclips://clip?v=jVF7WzC0jHM&t=95&q=2&slack=1"

    def test_lock_is_taken_once_and_dead_locks_are_replaced(self):
        self.assertFalse(mc.lock_is_held())
        self.assertTrue(mc.take_lock())
        self.assertTrue(mc.lock_is_held())
        self.assertFalse(mc.take_lock())                      # a live window already has it
        old = time.time() - mc.LOCK_STALE_SECS - 10
        os.utime(str(mc._lock_path()), (old, old))            # its window died
        self.assertFalse(mc.lock_is_held())
        self.assertTrue(mc.take_lock())
        mc.release_lock()
        self.assertFalse(mc.lock_is_held())

    def test_queue_keeps_the_order_and_has_a_limit(self):
        self.assertEqual([mc.enqueue_link(u) for u in (self.A, self.B, self.C)], [1, 2, 3])
        self.assertEqual([mc.next_queued_link() for _ in range(4)], [self.A, self.B, self.C, None])
        for i in range(mc.QUEUE_MAX):
            self.assertTrue(mc.enqueue_link(self.A))
        self.assertEqual(mc.enqueue_link(self.B), 0)

    def run_click(self, url, jobs):
        def job(v, t, q, slack):
            jobs.append((v, t, q, slack))
            return 0
        with mock.patch.object(mc, "run_clip_job", side_effect=job), \
                mock.patch.object(mc, "update_app", return_value=False), \
                mock.patch.object(mc, "say"):
            return mc.run_link(url)

    def test_a_click_while_another_window_works_only_queues(self):
        jobs = []
        self.assertTrue(mc.take_lock())                       # another window is busy
        with mock.patch.object(mc, "update_app", side_effect=AssertionError("a queued click must not update")):
            with mock.patch.object(mc, "run_clip_job", side_effect=AssertionError("must not work")), \
                    mock.patch.object(mc, "say"):
                self.assertEqual(mc.run_link(self.B), 0)
        self.assertEqual(mc.next_queued_link(), self.B)
        self.assertTrue(mc.lock_is_held())                    # still the other window's
        mc.release_lock()

    def test_the_working_window_drains_the_list_in_order_and_frees_the_lock(self):
        jobs = []
        mc.enqueue_link(self.B)
        mc.enqueue_link(self.C)
        self.assertEqual(self.run_click(self.A, jobs), 0)
        self.assertEqual(jobs, [("J5unk3vEQmk", 118, 2, True), ("aY5DWYY3ce0", 247, 2, True),
                                ("jVF7WzC0jHM", 95, 2, True)])
        self.assertFalse(mc.lock_is_held())
        self.assertIsNone(mc.next_queued_link())

    def test_an_unreadable_queued_link_is_skipped_not_fatal(self):
        jobs = []
        mc.enqueue_link("presserclips://clip?v=bad&t=1&q=1")
        mc.enqueue_link(self.B)
        self.assertEqual(self.run_click(self.A, jobs), 1)
        self.assertEqual([j[0] for j in jobs], ["J5unk3vEQmk", "aY5DWYY3ce0"])
        self.assertFalse(mc.lock_is_held())


class DownloadRetryTests(TempDirs):
    CLIP = {"video_id": "J5unk3vEQmk"}

    def run_download(self, results):
        calls = []
        work = Path(self.tmp.name) / "w"
        work.mkdir(exist_ok=True)
        for old in work.glob("src.*"):
            old.unlink()

        def fake(cmd, **kw):
            calls.append(1)
            r = results[len(calls) - 1]
            if isinstance(r, Exception):
                raise r
            if r == 0:
                (work / "src.mp4").write_bytes(b"x")
            return mock.Mock(returncode=r, stderr="boom", stdout="")
        with mock.patch.object(mc.subprocess, "run", side_effect=fake), mock.patch.object(mc.time, "sleep"):
            try:
                out = mc.download_section(self.CLIP, 0, 5, work, "ffmpeg")
            except RuntimeError as e:
                return len(calls), str(e)
        return len(calls), out.name

    def test_one_failure_is_retried(self):
        self.assertEqual(self.run_download([1, 0]), (2, "src.mp4"))
        self.assertEqual(self.run_download([subprocess.TimeoutExpired("yt-dlp", 1), 0])[0], 2)

    def test_two_failures_give_up_with_the_reason(self):
        n, why = self.run_download([1, 1])
        self.assertEqual(n, 2)
        self.assertIn("failed twice", why)
        self.assertIn("boom", why)


class YouTubeRefusalTests(TempDirs):
    BOT = "ERROR: [youtube] J5unk3vEQmk: Sign in to confirm you\u2019re not a bot. Use --cookies"

    def answers(self, *results):
        it = iter(results)
        return lambda *a, **kw: next(it)

    def bad(self):
        return subprocess.CompletedProcess([], 1, "", self.BOT)

    def test_a_refusal_waits_then_gives_up_in_plain_words(self):
        with mock.patch.object(mc, "_run_ytdlp", side_effect=self.answers(self.bad(), self.bad())) as run, \
                mock.patch.object(mc.time, "sleep") as sleep, mock.patch.object(mc, "say"):
            with self.assertRaises(mc.YouTubeRefused) as cm:
                mc.fetch_caption_words("zzzzzzzzzzz", "ffmpeg")      # and no Whisper attempt after it
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(mc.BOT_RETRY_WAIT)
        self.assertIn("YouTube is refusing downloads", str(cm.exception))

    def test_a_passing_refusal_recovers(self):
        ok = subprocess.CompletedProcess([], 0, "{}", "")
        with mock.patch.object(mc, "_run_ytdlp", side_effect=self.answers(self.bad(), ok)), \
                mock.patch.object(mc.time, "sleep"), mock.patch.object(mc, "say"):
            self.assertIs(mc._run_ytdlp_patiently(["x"]), ok)

    def test_download_refused_twice(self):
        work = Path(self.tmp.name) / "w"
        work.mkdir()
        with mock.patch.object(mc.subprocess, "run", side_effect=self.answers(self.bad(), self.bad())), \
                mock.patch.object(mc.time, "sleep") as sleep, mock.patch.object(mc, "say"):
            self.assertRaises(mc.YouTubeRefused, mc.download_section, {"video_id": "J5unk3vEQmk"}, 0, 5, work, "ffmpeg")
        sleep.assert_called_once_with(mc.BOT_RETRY_WAIT)

    def test_a_skipped_clip_is_not_called_a_slack_failure(self):
        settings = {"out_dir": str(self.out), "formats": ["vertical"], "keep_days": 7}
        with mock.patch.multiple(mc, load_settings=lambda path=None: settings, check_tools=lambda s=None: "ffmpeg",
                                 load_manifest=lambda src: {"clips": [dict(CLIP)]},
                                 housekeeping=lambda out, days: None,
                                 make_clip=mock.Mock(side_effect=mc.LowConfidence("quote not found")),
                                 send_to_slack=mock.Mock(side_effect=AssertionError("nothing to send"))):
            self.assertEqual(mc.run_clip_job("J5unk3vEQmk", 118, 2, True), 1)
        log = (self.app / "logs" / "link-log.txt").read_text(encoding="utf-8")
        self.assertIn("clip skipped", log)
        self.assertIn("quote not found", log)

    def test_ytdlp_is_refreshed_once_a_day_and_never_blocks_the_click(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            if "pip" in cmd:
                raise subprocess.TimeoutExpired("pip", 300)
            return subprocess.CompletedProcess(cmd, 0, "2026.12.12\n", "")
        with mock.patch.object(mc.subprocess, "run", side_effect=run), mock.patch.object(mc, "say"):
            with mock.patch.object(mc.sys, "prefix", mc.sys.base_prefix):
                mc.refresh_ytdlp()                        # not the app's own environment
            self.assertEqual(calls, [])
            with mock.patch.object(mc.sys, "prefix", "/venv"):
                mc.refresh_ytdlp()
                n = len(calls)
                mc.refresh_ytdlp()
        self.assertTrue(n >= 1 and "yt-dlp[default]" in calls[0])
        self.assertEqual(len(calls), n)


class OneVisitTests(TempDirs):
    V = "J5unk3vEQmk"

    def test_one_visit_serves_captions_and_download(self):
        """Real yt-dlp against a local server: the video page is opened once,
        captions and the clip come from the saved visit, and a dead file never
        makes yt-dlp open the page again."""
        import functools, http.server, importlib.util, shutil, threading
        ffmpeg = shutil.which("ffmpeg")
        if importlib.util.find_spec("yt_dlp") is None or not ffmpeg:
            self.skipTest("needs yt-dlp and ffmpeg")
        site = Path(self.tmp.name) / "site"
        site.mkdir()
        subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:d=6", "-f", "lavfi",
                        "-i", "sine=d=6", "-shortest", "-pix_fmt", "yuv420p", str(site / "v.mp4")], check=True)
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site))
        handler.log_message = None
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        info = {"id": self.V, "title": "t", "_type": "video", "extractor": "youtube", "extractor_key": "Youtube",
                "webpage_url": f"https://www.youtube.com/watch?v={self.V}", "duration": 6,
                "formats": [{"format_id": "18", "url": f"{base}/v.mp4", "ext": "mp4", "height": 180, "width": 320,
                             "vcodec": "h264", "acodec": "aac", "protocol": "http"}]}
        asked = []

        def page(args, timeout=180):
            asked.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps(info), "")
        work = Path(self.tmp.name) / "w"
        work.mkdir()
        with mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}), \
                mock.patch.object(mc, "_run_ytdlp", page), mock.patch.object(mc, "say"), \
                mock.patch.object(mc.time, "sleep"):
            self.assertIsNotNone(mc.visit_video(self.V)[0])
            self.assertIsNotNone(mc.visit_video(self.V)[0])
            self.assertEqual(len(asked), 1)
            out = mc.download_section({"video_id": self.V}, 1.0, 3.0, work, ffmpeg)
            self.assertGreater(out.stat().st_size, 1000)
            (site / "v.mp4").unlink()
            res = subprocess.run(mc.ytdlp_cmd() + ["-o", str(work / "z.%(ext)s"), *mc.visit_args(self.V)],
                                 capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertNotIn("trying with URL", res.stderr)

    def test_a_failed_download_drops_the_saved_visit(self):
        mc.save_visit(self.V, {"id": self.V})
        work = Path(self.tmp.name) / "w"
        work.mkdir()
        cmds = []

        def fake(cmd, **kw):
            cmds.append(cmd)
            if len(cmds) == 2:
                (work / "src.mp4").write_bytes(b"x")
            return mock.Mock(returncode=len(cmds) % 2, stderr="HTTP Error 403", stdout="")
        with mock.patch.object(mc.subprocess, "run", side_effect=fake), mock.patch.object(mc.time, "sleep"):
            mc.download_section({"video_id": self.V}, 0, 5, work, "ffmpeg")
        self.assertIn("--load-info-json", cmds[0])
        self.assertIn(f"https://www.youtube.com/watch?v={self.V}", cmds[1])

    def test_an_old_visit_is_not_used(self):
        path = mc.save_visit(self.V, {"id": self.V})
        self.assertEqual(mc.saved_visit(self.V), path)
        old = time.time() - mc.VISIT_TTL_SECS - 5
        os.utime(path, (old, old))
        self.assertIsNone(mc.saved_visit(self.V))


class KeptClipTests(TempDirs):
    A = "presserclips://clip?v=J5unk3vEQmk&t=118&q=2&slack=1"
    B = "presserclips://clip?v=aY5DWYY3ce0&t=247&q=2&slack=1"

    def work(self, answers, on_sleep=None):
        """answers: per job, True = made, False = refused by YouTube. Clock and sleep are fake."""
        jobs, clock, it = [], [1000.0], iter(answers)

        def job(v, *a):
            jobs.append((v, round((clock[0] - 1000) / 60)))
            ok = next(it)
            mc._REFUSED["hit"] = not ok
            return 0 if ok else 1

        def sleep(secs):
            clock[0] += secs
            if on_sleep:
                on_sleep(clock[0] - 1000)
        self.assertTrue(mc.take_lock())
        with mock.patch.object(mc, "run_clip_job", side_effect=job), mock.patch.object(mc, "say"), \
                mock.patch.object(mc.time, "sleep", sleep), mock.patch.object(mc.time, "time", lambda: clock[0]):
            rc = mc.work_through_line(self.A)
        self.assertFalse(mc._lock_path().exists())
        return rc, jobs

    def test_refused_then_made(self):
        self.assertEqual(self.work([False, False, True]),
                         (0, [("J5unk3vEQmk", 0), ("J5unk3vEQmk", 3), ("J5unk3vEQmk", 13)]))

    def test_gives_up_after_about_an_hour(self):
        rc, jobs = self.work([False] * 5)
        self.assertEqual((rc, [m for _, m in jobs]), (1, [0, 3, 13, 33, 63]))

    def test_a_new_click_goes_first_and_brings_the_kept_one_along(self):
        done = []

        def click(elapsed):
            if elapsed >= 60 and not done:
                done.append(mc.enqueue_link(self.B))
        rc, jobs = self.work([False, True, True], click)
        self.assertEqual((rc, jobs), (0, [("J5unk3vEQmk", 0), ("aY5DWYY3ce0", 1), ("J5unk3vEQmk", 1)]))

    def test_other_failures_are_not_kept(self):
        with mock.patch.object(mc, "run_clip_job", return_value=1), mock.patch.object(mc, "say"):
            self.assertEqual(mc.work_through_line(self.A), 1)

    def test_a_refusal_in_the_real_job_is_noticed(self):
        settings = {"out_dir": str(self.out), "formats": ["vertical"], "keep_days": 7}
        with mock.patch.multiple(mc, load_settings=lambda path=None: settings, check_tools=lambda s=None: "ffmpeg",
                                 load_manifest=lambda src: {"clips": [dict(CLIP)]}, say=lambda m="": None,
                                 housekeeping=lambda out, days: None,
                                 make_clip=mock.Mock(side_effect=mc.YouTubeRefused())):
            self.assertEqual(mc._run_line_link(self.A), (1, True))


class SharedDownloadTests(TempDirs):
    def test_slack_copies_reuse_the_clip_download(self):
        src = Path(self.tmp.name) / "shared.mp4"
        src.write_bytes(b"x")
        clip = {"video_id": "J5unk3vEQmk", "start_seconds": 118}
        mc._SHARE.clear()
        mc._SHARE.update(src=str(src), video_id="J5unk3vEQmk")
        try:
            with mock.patch.object(mc, "download_section", side_effect=AssertionError("no second download")), \
                    mock.patch.object(mc, "locate_quote", side_effect=AssertionError("no second locate")), \
                    mock.patch.object(mc, "render_format"):
                out = mc.render_raw_clips(clip, ["youtube"], "ffmpeg", Path(self.tmp.name))
            self.assertEqual([f for f, _ in out], ["youtube"])
            mc._SHARE["video_id"] = "otherVideo11"            # another video: not reused
            with mock.patch.object(mc, "download_section", return_value=src) as dl, \
                    mock.patch.object(mc, "locate_quote", return_value=mock.Mock(start=1.0, end=3.0)), \
                    mock.patch.object(mc, "render_format"):
                mc.render_raw_clips(clip, ["youtube"], "ffmpeg", Path(self.tmp.name))
            self.assertEqual(dl.call_count, 1)
        finally:
            mc._SHARE.clear()


if __name__ == "__main__":
    unittest.main()
