#!/usr/bin/env python3
"""動画の音声・字幕・場面の同期と、失敗時に成果物を残さないことを確かめる。"""

from array import array
import http.server
import importlib.util
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.parse
import wave


HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts/make-video.py"
spec = importlib.util.spec_from_file_location("video", SCRIPT)
video = importlib.util.module_from_spec(spec)
spec.loader.exec_module(video)


def tone(path, duration):
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, video.RATE, 0, "NONE", "not compressed"))
        out.writeframes(array("h", (round(8000 * math.sin(2 * math.pi * 440 * i / video.RATE))
                                  for i in range(round(duration * video.RATE)))).tobytes())


class StoryFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.image = self.root / "図 ' 日本語.svg"
        self.image.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="400" height="180">'
                              '<rect width="400" height="180" fill="#abefcd"/></svg>', encoding="utf-8")
        self.story = {"title": "動画の試験", "scenes": [
            {"title": "最初の場面", "image": self.image.name, "telop": "短い要点", "narration": [
                {"text": "最初の解説です。", "seconds": 0.5}]},
            {"title": "次の場面", "image": self.image.name, "telop": "次の要点", "narration": [
                {"text": "次の解説です。", "seconds": 0.8}]}]}
        self.path = self.root / "story.json"

    def save(self):
        self.path.write_text(json.dumps(self.story, ensure_ascii=False), encoding="utf-8")

    def fake_voicevox(self, seconds, requests):
        """話者「試験話者」が、どの文も同じ長さの音で読む VOICEVOX エンジンの代役を起動し、URL を返す。"""
        audio = self.root / "voice.wav"
        tone(audio, seconds)
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps([{"name": "試験話者", "styles": [{"id": 11, "name": "ノーマル"}]}]).encode()
                self.send_response(200); self.end_headers(); self.wfile.write(body)

            def do_POST(self):
                url = urllib.parse.urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                requests.append((url.path, urllib.parse.parse_qs(url.query), json.loads(body) if body else None))
                self.send_response(200); self.end_headers()
                self.wfile.write(audio.read_bytes() if url.path == "/synthesis" else '{"speedScale":1,"kana":"テ\'スト"}'.encode())
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d" % server.server_port


class StoryTest(StoryFixture, unittest.TestCase):
    def test_bad_inputs_fail_before_creating_output(self):
        for invalid in [[], {"title": "試験", "scenes": []},
                        {"title": "試験", "scenes": [{"title": "場面", "image": "https://example.com/x.png", "telop": "要点"}]}]:
            with self.subTest(invalid=invalid):
                self.path.write_text(json.dumps(invalid), encoding="utf-8")
                result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.path), "--out", str(self.root / "out"), "--speech", "none"],
                                        capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "out").exists())

    def test_existing_directory_is_preserved(self):
        self.save()
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.path), "--out", str(self.root), "--speech", "none"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(self.path.read_text()), self.story)

    def test_invalid_durations_and_missing_recording(self):
        for value in [-1, 0, True, float("nan"), float("inf"), "3"]:
            self.story["scenes"][0]["seconds"] = value
            self.save()
            with self.subTest(value=value), self.assertRaises(ValueError):
                video.load_story(self.path, "none")
        del self.story["scenes"][0]["seconds"]
        self.save()
        with self.assertRaisesRegex(ValueError, "audio"):
            video.load_story(self.path, "recorded")

    def test_overlay_story_inputs_are_checked(self):
        base = self.root / "元の録画.mp4"
        base.write_bytes(b"")
        page = self.root / "表.html"
        page.write_text("<p>表</p>", encoding="utf-8")
        good = lambda: {"title": "重ねる", "base": base.name,
                        "scenes": [{"title": "最初", "start": 0, "end": 3, "narration": [{"text": "解説です。", "at": 1}]},
                                   {"title": "次", "start": 3, "end": 6}],
                        "overlays": [{"image": page.name, "start": 0, "end": 6, "x": 0, "y": 0, "width": 100, "height": 50}],
                        "keep_clear": [{"box": "100:20:0:80", "label": "テロップ"}]}
        cases = [(("base",), self.image.name, "base は"),
                 (("scenes", 0, "image"), self.image.name, "overlays に書く"),
                 (("scenes", 1, "start"), 2, "重ねずに並べる"),
                 (("scenes", 0, "end"), 0, "end は start"),
                 (("overlays", 0, "height"), None, "width と height"),
                 (("overlays", 0, "image"), self.image.name, "HTML の図でだけ"),
                 (("overlays", 0, "fade"), 3.5, "fade"),
                 (("overlays", 0, "fade"), {"in": 0.3, "side": 1}, "fade は秒数か"),
                 (("overlays", 0, "fade"), {"out": 4}, "fade.out"),
                 (("overlays", 0, "x"), 1.5, "整数"),
                 (("overlays", 0, "to"), {"x": 1}, "to.y"),
                 (("keep_clear", 0, "box"), "100x20", "box")]
        for keys, value, message in cases:
            story = good()
            target = story
            for key in keys[:-1]:
                target = target[key]
            if value is None:
                del target[keys[-1]]
            else:
                target[keys[-1]] = value
            self.path.write_text(json.dumps(story, ensure_ascii=False), encoding="utf-8")
            with self.subTest(keys=keys), self.assertRaisesRegex(ValueError, message):
                video.load_story(self.path, "none")
        self.path.write_text(json.dumps(good(), ensure_ascii=False), encoding="utf-8")
        story = video.load_story(self.path, "none")
        self.assertEqual(story["scenes"][1]["telop"], "次")
        self.assertEqual(story["keep_clear"][0]["box"], (100, 20, 0, 80))
        self.assertEqual(story["overlays"][0]["fade"], {"in": 0, "out": 0})
        # 0.05 秒刻みの時刻の引き算の誤差（16.7 - 16.1 = 0.5999…）では弾かない。入りと出の合計が表示時間を超えれば止める。
        for fade, accepted in ((0.3, True), ({"in": 0.6}, True), ({"in": 0.3, "out": 0.31}, False)):
            story = good()
            story["overlays"][0].update(start=16.1, end=16.7, fade=fade)
            self.path.write_text(json.dumps(story, ensure_ascii=False), encoding="utf-8")
            with self.subTest(fade=fade):
                if accepted:
                    video.load_story(self.path, "none")
                else:
                    with self.assertRaisesRegex(ValueError, r"表.html.*fade（入り 0.30 秒・出 0.31 秒）が、表示する 0.60 秒より長い"):
                        video.load_story(self.path, "none")
        # 台本全体の読みの辞書は、文ごとの reading が無い文にだけ、長い語から当てる。
        story = good()
        story["readings"] = {"採番": "さいばん", "自動採番": "じどうさいばん", "番号": "ばんごう"}
        story["scenes"][0]["narration"] = [{"text": "番号を自動採番し、採番した番号を書き戻します。"},
                                           {"text": "採番します。", "reading": "とばんします。"}, {"text": "取得します。"}]
        self.path.write_text(json.dumps(story, ensure_ascii=False), encoding="utf-8")
        cues = video.load_story(self.path, "none")["scenes"][0]["narration"]
        self.assertEqual([c.get("reading") for c in cues],
                         ["ばんごうをじどうさいばんし、さいばんしたばんごうを書き戻します。", "とばんします。", None])
        story["readings"] = ["採番"]
        self.path.write_text(json.dumps(story, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "readings は"):
            video.load_story(self.path, "none")
        # 場面を並べ替える台本では、文の時刻（at）は使えない。
        self.story["scenes"][0]["narration"][0]["at"] = 1
        self.save()
        with self.assertRaisesRegex(ValueError, "at"):
            video.load_story(self.path, "none")

    def test_recording_scene_inputs_are_checked(self):
        clip = self.root / "録画.webm"
        clip.write_bytes(b"")
        base = {"title": "録画", "video": clip.name, "telop": "要点"}
        for extra, message in [({"image": self.image.name}, "どちらか一つ"), ({"video": self.image.name}, "WebM"),
                               ({"start": 3, "end": 2}, "end は start"), ({"speed": 32}, "speed"),
                               ({"crop": "100x100"}, "crop"), ({"crop": "8:8:0:0"}, "crop"), ({"crop": [1, 2, 3, 4]}, "crop")]:
            self.story["scenes"][0] = dict(base, **extra)
            self.save()
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                video.load_story(self.path, "none")
        self.story["scenes"][0] = dict(base, crop="160:90:8:4", start=1, speed=2.5)
        self.save()
        scene = video.load_story(self.path, "none")["scenes"][0]
        self.assertEqual((scene["crop"], scene["start"], scene["speed"]), ((160, 90, 8, 4), 1.0, 2.5))
        self.assertEqual(video.speed_label(2.5), "早送り ×2.5")
        self.assertEqual(video.speed_label(0.5), "スロー ×0.5")

    def test_caption_escapes_markup_and_rejects_overlong_text(self):
        video.write_subtitles([{"start": 0.9996, "end": 2, "text": "<b>文字</b> & 矢印 -->"}], self.root)
        value = (self.root / "captions.vtt").read_text()
        self.assertIn("00:00:01.000 --> 00:00:02.000", value)
        self.assertIn("&lt;b&gt;文字&lt;/b&gt; &amp;", value)
        self.assertNotIn("<b>", value)
        with self.assertRaisesRegex(ValueError, "2 行"):
            video.wrap_caption("あ" * 63)
        video.burn_subtitles([{"start": 0, "end": 1, "text": r"{\pos(0,0)}注釈"}], self.root / "test.ass", "sans-serif")
        self.assertNotIn(r"{\pos", (self.root / "test.ass").read_text())

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg がない")
    def test_synthesis_uses_text_on_stdin_and_measures_audio(self):
        # 本物の読み上げや外部サービスの代わりに、一定の長さの WAV を出す。
        fake = self.root / "fake-tts"
        fake.write_text("#!" + sys.executable + "\nimport sys,wave\nfrom pathlib import Path\n"
                        "Path(__file__ + '.text').write_bytes(sys.stdin.buffer.read())\n"
                        "p=sys.argv[sys.argv.index('-ow')+1]\n"
                        "with wave.open(p,'wb') as w:\n w.setparams((1,2,16000,0,'NONE',''))\n w.writeframes(b'\\x01\\x01'*11200)\n"
                        "Path(sys.argv[sys.argv.index('-ot')+1]).write_text('0 1000000 xx^sil-k+a=x\\n')\n")
        fake.chmod(0o755)
        self.save()
        story = video.load_story(self.path, "open-jtalk")
        args = SimpleNamespace(speech="open-jtalk", open_jtalk=str(fake), dictionary="辞書", voice="音声", speed=1.05, ffmpeg="ffmpeg")
        timeline, cues = video.make_audio(story, args, self.root)
        self.assertAlmostEqual(cues[0]["end"] - cues[0]["start"], 0.7, places=5)
        self.assertGreaterEqual(timeline[0]["duration"], video.LEAD + 0.7 + video.GAP + video.TAIL)
        self.assertEqual(Path(str(fake) + ".text").read_text().strip(), "次の解説です。")
        self.assertNotIn("kana", cues[0])

    def test_abnormally_stretched_phonemes_are_rejected(self):
        trace = self.root / "speech.trace"
        trace.write_text("\n".join("%d %d xx^a-k+a=x" % (i * 5000000, (i+1) * 5000000) for i in range(13)))
        with self.assertRaisesRegex(ValueError, "引き延ばされ"):
            video.check_pronunciation(trace, 1.05)
        # 余白や息継ぎは、発音の引き延ばしとして扱わない。
        trace.write_text("\n".join("%d %d xx^a-sil+a=x" % (i * 5000000, (i+1) * 5000000) for i in range(13)))
        video.check_pronunciation(trace, 1.05)

    def test_voicevox_rejects_external_addresses_before_sending_text(self):
        for url in ["https://example.com", "http://192.168.1.2:50021", "http://user:pass@127.0.0.1", "http://127.0.0.1/?token=x"]:
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "ローカル"):
                video.prepare_voicevox(SimpleNamespace(voicevox_url=url, voicevox_speaker=11))

    def test_startup_connection_reset_is_retried_as_an_unavailable_engine(self):
        with patch("urllib.request.OpenerDirector.open", side_effect=ConnectionResetError("起動途中の切断")):
            with self.assertRaises(video.VoicevoxUnavailable):
                video.prepare_voicevox(SimpleNamespace(voicevox_url="http://127.0.0.1:0", voicevox_speaker=11))

    def test_sentence_timeout_is_shared_by_query_synthesis_and_audio_decoding(self):
        args = SimpleNamespace(speech="voicevox", speech_timeout=0.1, voicevox_url="http://127.0.0.1:0",
                               voicevox_speaker=11, speed=1.05, ffmpeg="ffmpeg")
        with patch.object(video.time, "monotonic", side_effect=[100, 100, 100.04, 100.12]), \
             patch.object(video, "voicevox_request", side_effect=[b'{}', b'wave']) as request, \
             patch.object(video, "pcm_audio") as decoder:
            with self.assertRaisesRegex(video.SpeechError, "時間切れ"):
                video.synthesize({"text": "解説"}, args, self.root / "voice.wav")
        self.assertAlmostEqual(request.call_args_list[0].kwargs["timeout"], 0.1)
        self.assertAlmostEqual(request.call_args_list[1].kwargs["timeout"], 0.06)
        decoder.assert_not_called()

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg がない")
    def test_voicevox_uses_local_synthesis_reading_and_credit(self):
        requests = []
        args = SimpleNamespace(speech="voicevox", voicevox_url=self.fake_voicevox(0.9, requests),
                               voicevox_speaker=11, speed=1.05, ffmpeg="ffmpeg")
        video.prepare_voicevox(args)
        self.assertEqual(args.speech_credit, "VOICEVOX:試験話者")
        self.story["scenes"][0]["narration"][0]["reading"] = "さいしょの、かいせつです。"
        self.story["readings"] = {"解説": "かいせつ"}
        self.save()
        timeline, cues = video.make_audio(video.load_story(self.path, "voicevox"), args, self.root)
        self.assertAlmostEqual(cues[0]["end"] - cues[0]["start"], 0.9)
        self.assertEqual(cues[0]["text"], "最初の解説です。")
        self.assertEqual(requests[0][1]["text"], ["さいしょの、かいせつです。"])
        self.assertEqual(requests[2][1]["text"], ["次のかいせつです。"])
        self.assertEqual(cues[1]["text"], "次の解説です。")
        # エンジンが決めた読みを、字幕の文と並べて残す（読み間違いを聞く前に見つけるため）。
        self.assertEqual([c["kana"] for c in cues], ["テ'スト", "テ'スト"])
        self.assertEqual(timeline[0]["cues"][0]["kana"], "テ'スト")
        self.assertEqual(requests[1][2]["speedScale"], 1.05)


class RenderTest(StoryFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise unittest.SkipTest("FFmpeg・ffprobe がない")
        try:
            video.browser(None)
        except ValueError:
            raise unittest.SkipTest("ヘッドレス Chrome がない")

    def generate(self, speech, burn=False, extra=()):
        self.save()
        out = self.root / "再生 ' フォルダ"
        argv = [sys.executable, "-I", str(SCRIPT), str(self.path), "--out", str(out), "--speech", speech]
        if burn:
            argv.append("--burn-captions")
        argv.extend(extra)
        result = subprocess.run(argv, capture_output=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.stdout = result.stdout.decode()
        data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out / "explanation.mp4")]))
        return out, data, json.loads((out / "timeline.json").read_text())

    def make_clip(self, seconds=4):
        # 秒数の表示と流れる帯が動く、録画の代わりの映像。
        clip = self.root / "録画 ' 画面.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30:duration=%d" % seconds,
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True)
        return clip

    def frame(self, movie, at):
        """録画を置く枠の中の画面を、明るさだけの画素の並びで取り出す。"""
        left, top, width, height = video.CLIP_BOX
        return subprocess.check_output(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(movie), "-frames:v", "1",
            "-vf", "crop=%d:%d:%d:%d,format=gray" % (width, height, left, top), "-f", "rawvideo", "-"])

    def changed_pixels(self, first, second):
        return sum(abs(a - b) > 40 for a, b in zip(first, second))

    def test_recording_scene_is_sped_up_cropped_and_held_until_narration_ends(self):
        clip = self.make_clip()
        for i, duration in enumerate([3.0, 0.5]):
            audio = self.root / ("解説 %d.wav" % i)
            tone(audio, duration)
            self.story["scenes"][i]["narration"][0]["audio"] = audio.name
        self.story["scenes"][0] = dict(self.story["scenes"][0], video=clip.name, start=0.5, end=3.5, speed=2, crop="160:180:160:0")
        del self.story["scenes"][0]["image"]
        out, data, timing = self.generate("recorded")
        self.assertNotIn("録画の場面（video）が無い", self.stdout)
        self.assertEqual(timing["scenes"][0]["video"], {"source": clip.name, "start": 0.5, "end": 3.5, "speed": 2.0,
                                                         "crop": "160:180:160:0", "seconds": 1.5})
        self.assertNotIn("video", timing["scenes"][1])
        # 1.5 秒の録画より解説（3 秒）が長いので、場面は解説が終わるまで続く。
        self.assertGreaterEqual(timing["scenes"][0]["duration"], video.LEAD + 3.0 + video.GAP + video.TAIL)
        self.assertAlmostEqual(float(data["format"]["duration"]), timing["duration"], delta=0.08)
        self.assertIn("audio", {s["codec_type"] for s in data["streams"]})
        movie = out / "explanation.mp4"
        first, second, held, later = (self.frame(movie, at) for at in (0.2, 1.3, 2.2, 3.6))
        self.assertGreater(self.changed_pixels(first, second), 200)  # 録画が動いている
        # 録画が終わった後も、黒い画面ではなく録画の最後の画面を止めて見せる。
        self.assertLess(self.changed_pixels(held, later), 20)
        self.assertGreater(sum(v > 60 for v in later), len(later) // 5)
        page = (out / "explanation.html").read_text()
        self.assertIn("場面 01 は実際の画面の録画", page)
        self.assertIn("実際の画面の録画（早送り ×2）", page)
        self.assertIn("映像: 実際の画面の録画（早送り ×2）", (out / "transcript.txt").read_text())
        self.assertFalse(list(out.glob("poster-*")))

    def test_recording_scene_outside_the_clip_fails_before_output(self):
        clip = self.make_clip(2)
        for extra, message in [({"crop": "400:100:0:0"}, "はみ出す"), ({"end": 9}, "収まらない"), ({"start": 5}, "収まらない")]:
            self.story["scenes"][0] = dict({"title": "録画", "video": clip.name, "telop": "要点"}, **extra)
            self.save()
            out = self.root / "failed"
            result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.path), "--out", str(out), "--speech", "none"],
                                    capture_output=True, timeout=60)
            with self.subTest(extra=extra):
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr.decode())
                self.assertFalse(out.exists())

    def test_recorded_audio_is_not_cut_and_captions_follow_actual_durations(self):
        for i, duration in enumerate([0.7, 1.3]):
            audio = self.root / ("音声 %d.wav" % i)
            tone(audio, duration)
            self.story["scenes"][i]["narration"][0]["audio"] = audio.name
        out, data, timing = self.generate("recorded")
        streams = {s["codec_type"]: s for s in data["streams"]}
        self.assertEqual(streams["video"]["codec_name"], "h264")
        self.assertEqual((streams["video"]["width"], streams["video"]["height"]), (1280, 720))
        self.assertEqual(streams["audio"]["codec_name"], "aac")
        self.assertEqual(streams["subtitle"]["codec_name"], "mov_text")
        self.assertAlmostEqual(float(data["format"]["duration"]), timing["duration"], delta=0.08)
        for cue, duration in zip(timing["cues"], [0.7, 1.3]):
            self.assertAlmostEqual(cue["end"] - cue["start"], duration, places=5)
        decoded = self.root / "decoded.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(out / "explanation.mp4"), "-ac", "1", "-ar", str(video.RATE), str(decoded)], check=True)
        with wave.open(str(decoded), "rb") as wav:
            for cue in timing["cues"]:
                # 文の最後まで音が残り、場面の境界で途切れていないことを確かめる。
                wav.setpos(round((cue["end"] - 0.1) * video.RATE))
                samples = array("h", wav.readframes(round(0.05 * video.RATE)))
                rms = math.sqrt(sum(x*x for x in samples) / len(samples))
                self.assertGreater(rms, 1000)
        self.assertIn('<track kind="captions"', (out / "explanation.html").read_text())
        self.assertEqual(len(list((out / "frames").glob("*.png"))), 2)
        self.assertFalse(list(out.glob("*.wav")))

    def test_auto_without_speech_environment_outputs_video_and_selection_reasons(self):
        out, data, timing = self.generate("auto", extra=("--docker", "/nonexistent/docker",
            "--open-jtalk", "/nonexistent/open_jtalk", "--voicevox-url", "http://127.0.0.1:0"))
        self.assertNotIn("audio", {s["codec_type"] for s in data["streams"]})
        self.assertEqual((timing["requested_speech"], timing["speech"]), ("auto", "none"))
        failures = [e for e in timing["speech_events"] if e["status"] == "failed"]
        self.assertEqual([e["method"] for e in failures], ["voicevox", "open-jtalk"])
        page = (out / "explanation.html").read_text()
        self.assertIn("Docker が見つからない", page)
        self.assertIn("音声はありません", page)
        self.assertEqual(len(timing["cues"]), 2)

    def test_voicevox_credit_is_kept_off_the_frames(self):
        # 話者名は画面に描かず、再生ページ・解説原稿・MP4 のメタデータにクレジットとして残す。
        silent, _, _ = self.generate("none")
        silent.rename(self.root / "silent")
        out, data, timing = self.generate("voicevox", extra=("--voicevox-url", self.fake_voicevox(0.4, [])))
        self.assertEqual(timing["speech"], "voicevox")
        for i in (1, 2):
            frame = "frames/%03d.png" % i
            self.assertEqual((out / frame).read_bytes(), (self.root / "silent" / frame).read_bytes(), frame)
        self.assertIn("VOICEVOX:試験話者", (out / "explanation.html").read_text())
        self.assertIn("VOICEVOX:試験話者", (out / "transcript.txt").read_text())
        self.assertIn("VOICEVOX:試験話者", data["format"]["tags"]["comment"])

    def test_auto_preserves_complete_recordings_without_preparing_synthesis(self):
        for i, scene in enumerate(self.story["scenes"]):
            audio = self.root / ("提供音声%d.wav" % i)
            tone(audio, 0.3)
            scene["narration"][0]["audio"] = audio.name
        out, data, timing = self.generate("auto", extra=("--docker", "/nonexistent/docker",
            "--open-jtalk", "/nonexistent/open_jtalk", "--voicevox-url", "http://127.0.0.1:0"))
        self.assertIn("audio", {s["codec_type"] for s in data["streams"]})
        self.assertEqual((timing["requested_speech"], timing["speech"]), ("auto", "recorded"))
        self.assertEqual(len(timing["speech_events"]), 1)

    def test_silent_burned_video_has_no_audio_or_duplicate_caption_track(self):
        out, data, timing = self.generate("none", burn=True)
        self.assertIn("冒頭に機能の全体が分かる", self.stdout)
        self.assertEqual({s["codec_type"] for s in data["streams"]}, {"video"})
        self.assertNotIn("<track", (out / "explanation.html").read_text())
        self.assertIn("音声はありません", (out / "explanation.html").read_text())
        self.assertGreater(timing["cues"][1]["start"], timing["scenes"][0]["end"])

    def test_broken_image_fails_without_publishing_partial_output(self):
        self.image.write_text("画像ではない")
        self.save()
        out = self.root / "failed"
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.path), "--out", str(out),
            "--docker", "/nonexistent/docker", "--open-jtalk", "/nonexistent/open_jtalk",
            "--voicevox-url", "http://127.0.0.1:0"], capture_output=True, timeout=90)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("図を読み込めない", result.stderr.decode())
        self.assertFalse(out.exists())
        self.assertFalse(list(self.root.glob(".ve-video-*")))


class OverlayTest(StoryFixture, unittest.TestCase):
    """元の録画を切らずに、図と解説を時刻に合わせて重ねる。"""

    @classmethod
    def setUpClass(cls):
        RenderTest.setUpClass()

    def setUp(self):
        super().setUp()
        self.base = self.root / "元の録画 ' 画面.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x400:rate=15:duration=6",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(self.base)], check=True)
        self.panel = self.root / "連携の流れ.html"
        self.panel.write_text('<!doctype html><meta charset="utf-8"><style>body { margin:0 } div { width:200px; height:120px;'
                              ' background:#ff0000; color:#fff; font-size:16px }</style><div>受注 870</div>', encoding="utf-8")
        self.chip = self.root / "番号.png"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=0x804020:size=40x20", "-frames:v", "1",
                        str(self.chip)], check=True)
        self.story = {"title": "重ねる試験", "base": self.base.name,
            "scenes": [{"title": "取得", "start": 0, "end": 3, "narration": [{"text": "受注を取得します。", "at": 1}]},
                       {"title": "書き戻し", "start": 3, "end": 6, "narration": [{"text": "番号を書き戻します。"}]}],
            "overlays": [{"image": self.panel.name, "start": 1.02, "end": 4.98, "x": 420, "y": 20, "width": 200, "height": 120},
                         {"image": self.chip.name, "start": 3, "end": 5, "x": 420, "y": 200, "to": {"x": 420, "y": 300}}],
            "keep_clear": [{"box": "640:60:0:340", "label": "テロップ"}]}

    def run_script(self, speech="none", extra=()):
        self.save()
        out = self.root / "出力 ' フォルダ"
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.path), "--out", str(out), "--speech", speech, *extra],
                                capture_output=True, timeout=180)
        return out, result

    def region(self, movie, at, box):
        """動画の at 秒の、幅:高さ:左:上 の範囲の画素（RGB）を返す。"""
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(movie), "-frames:v", "1",
                                       "-vf", "crop=%d:%d:%d:%d,format=rgb24" % box, "-f", "rawvideo", "-"])
        return [raw[i:i + 3] for i in range(0, len(raw), 3)]

    def frames(self, movie, box):
        """動画の全フレームの、幅:高さ:左:上 の範囲の画素（RGB）を返す。"""
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(movie), "-vf", "crop=%d:%d:%d:%d,format=rgb24" % box,
                                       "-f", "rawvideo", "-"])
        size = box[0] * box[1] * 3
        return [[raw[j:j + 3] for j in range(i, i + size, 3)] for i in range(0, len(raw), size)]

    def share(self, pixels, test):
        return sum(1 for p in pixels if test(*p)) / len(pixels)

    def same(self, first, second):
        return self.share([a + b for a, b in zip(first, second)], lambda *v: max(abs(v[i] - v[i + 3]) for i in range(3)) < 40)

    def test_base_video_is_kept_and_figures_and_narration_follow_its_clock(self):
        for i, duration in enumerate([0.8, 1.0]):
            audio = self.root / ("解説 %d.wav" % i)
            tone(audio, duration)
            self.story["scenes"][i]["narration"][0]["audio"] = audio.name
        out, result = self.run_script("recorded")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        movie = out / "explanation.mp4"
        data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(movie)]))
        streams = {s["codec_type"]: s for s in data["streams"]}
        # 大きさ・フレームレート・長さは元の録画のまま。
        self.assertEqual((streams["video"]["width"], streams["video"]["height"], streams["video"]["r_frame_rate"]), (640, 400, "15/1"))
        self.assertAlmostEqual(float(data["format"]["duration"]), 6, delta=0.1)
        self.assertEqual(streams["subtitle"]["codec_name"], "mov_text")
        timing = json.loads((out / "timeline.json").read_text())
        # 時刻を書いた文はその時刻から、書かない文は場面の始まりから少し置いて読む。
        self.assertEqual([(c["start"], round(c["end"], 3)) for c in timing["cues"]], [(1.0, 1.8), (3.35, 4.35)])
        self.assertEqual(timing["base"]["source"], self.base.name)
        self.assertEqual(timing["overlays"][1]["to"], {"x": 420, "y": 300})
        decoded = self.root / "decoded.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(movie), "-ac", "1", "-ar", str(video.RATE), str(decoded)], check=True)
        with wave.open(str(decoded), "rb") as wav:
            def loudness(at):
                wav.setpos(round(at * video.RATE))
                samples = array("h", wav.readframes(round(0.05 * video.RATE)))
                return math.sqrt(sum(x * x for x in samples) / len(samples))
            self.assertLess(loudness(0.5), 100)
            self.assertGreater(loudness(1.4), 1000)
            self.assertLess(loudness(2.5), 100)
            self.assertGreater(loudness(3.8), 1000)
        panel, red = (200, 120, 420, 20), lambda r, g, b: r > 200 and g < 80 and b < 80
        start, end = (40, 20, 420, 200), (40, 20, 420, 300)
        covered = lambda at, box: self.same(self.region(movie, at, box), self.region(self.base, at, box)) < 0.2
        # 表の図（1.02〜4.98 秒）は、その間に始まるフレーム（15 フレーム毎秒の 16〜74 枚目）にだけ出る。前後は元の録画のまま。
        matches = [self.same(a, b) for a, b in zip(self.frames(movie, panel), self.frames(self.base, panel))]
        shown = [i for i, m in enumerate(matches) if m < 0.9]
        self.assertTrue(all(m > 0.98 for i, m in enumerate(matches) if i not in shown))
        self.assertEqual((shown[0], shown[-1], len(shown)), (16, 74, 59))
        self.assertGreater(self.share(self.region(movie, 2, panel), red), 0.9)
        # 番号の図は、表示している間に始点から終点へ動く。
        self.assertEqual([covered(3.05, start), covered(3.05, end)], [True, False])
        # -ss は指定した時刻以降の最初のフレームを返す（4.9 秒 → 4.933 秒のフレーム。図は 5 秒の直前まで）。
        self.assertEqual([covered(4.9, start), covered(4.9, end)], [False, True])
        self.assertEqual([covered(5.5, start), covered(5.5, end)], [False, False])
        # 図の無い所は元の録画のまま。
        for at in (0.5, 2, 4):
            self.assertGreater(self.same(self.region(movie, at, (400, 340, 0, 0)), self.region(self.base, at, (400, 340, 0, 0))), 0.98)
        self.assertEqual(len(list((out / "frames").glob("*.png"))), 2)
        self.assertIn("元の録画", (out / "explanation.html").read_text())
        self.assertFalse(list(out.glob("*.wav")) or (out / "overlays").exists())

    def test_fade_can_be_limited_to_entry(self):
        # 状態ごとに図を切り替えるとき、最初の図に入りだけのフェードを付けても、次の図との継ぎ目で薄くならない。
        panel, red = (200, 120, 420, 20), lambda r, g, b: r > 200 and g < 80 and b < 80
        opacity = {}
        for name, fade in (("両方", 0.5), ("入りだけ", {"in": 0.5})):
            self.story["overlays"][0]["fade"] = fade
            out, result = self.run_script()
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            frames = self.frames(out / "explanation.mp4", panel)
            # 表の図は 15 フレーム毎秒の 16〜74 枚目に出る（1.02〜4.98 秒）。16 枚目は入りのフェードの途中、74 枚目は終わりの直前。
            opacity[name] = [round(self.share(frames[i], red), 2) for i in (16, 45, 74)]
            shutil.rmtree(out)
        self.assertTrue(all(v < 0.5 for v in (opacity["両方"][0], opacity["入りだけ"][0])), opacity)
        self.assertTrue(opacity["両方"][1] > 0.9 and opacity["入りだけ"][1] > 0.9, opacity)
        self.assertLess(opacity["両方"][2], 0.5, opacity)
        self.assertGreater(opacity["入りだけ"][2], 0.9, opacity)

    def test_check_reports_times_and_readings_without_output(self):
        url = self.fake_voicevox(0.5, [])
        self.save()
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.path), "--check", "--speech", "voicevox",
                                 "--voicevox-url", url], capture_output=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        lines = result.stdout.decode()
        self.assertIn("場面 1「取得」1.00〜1.50 秒（0.50 秒、場面の終わりまで 1.50 秒）: 受注を取得します。", lines)
        self.assertIn("場面 2「書き戻し」3.35〜3.85 秒（0.50 秒、場面の終わりまで 2.15 秒）: 番号を書き戻します。", lines)
        self.assertEqual(lines.count("読み（VOICEVOX）: テ'スト"), 2)
        self.assertIn("検査完了: 動画は作っていない（文 2 件、図 2 枚、音声: voicevox）", lines)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), sorted(
            ["story.json", "voice.wav", self.base.name, self.panel.name, self.chip.name, self.image.name]))
        # --check でなければ、出力フォルダが要る。
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.path), "--speech", "none"], capture_output=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--out に新しく作る出力フォルダを指定する", result.stderr.decode())

    def test_problems_are_found_before_output(self):
        cases = [
            ("収まらない", lambda s: s["scenes"][0]["narration"][0].update(seconds=2.5), "none", ()),
            ("前の文と重なる", lambda s: s["scenes"][0]["narration"].append({"text": "続きです。", "at": 1.5}), "none", ()),
            ("隠さない領域「テロップ」", lambda s: s["overlays"][1].update(to={"x": 420, "y": 330}), "none", ()),
            ("より小さい", lambda s: self.panel.write_text('<p style="font-size:4px;margin:0">小さい字</p>', encoding="utf-8"), "none", ()),
            # はみ出した要素を名指しする（中身ごと並べず、親がはみ出していない外側の要素だけ）。
            ("からはみ出す: div#flow.wide（右端 300・下端 10）", lambda s: self.panel.write_text(
                '<body style="margin:0"><div id="flow" class="wide" style="width:300px;height:10px"><span>表</span></div>',
                encoding="utf-8"), "none", ()),
            # 不備は 1 件目で止めず、まとめて出す。
            (("図の不備が 2 件ある", "より小さい", "隠さない領域「テロップ」"), lambda s: (
                self.panel.write_text('<p style="font-size:4px;margin:0">小さい字</p>', encoding="utf-8"),
                s["overlays"][1].update(to={"x": 420, "y": 330})), "none", ()),
            ("録画（640×400）からはみ出す", lambda s: s["overlays"][0].update(x=500), "none", ()),
            ("録画の長さ", lambda s: s["scenes"][1].update(end=9), "none", ()),
            ("--burn-captions", lambda s: None, "none", ("--burn-captions",)),
        ]
        original = self.panel.read_text(encoding="utf-8")
        for message, change, speech, extra in cases:
            story = json.loads(json.dumps(self.story))
            self.panel.write_text(original, encoding="utf-8")
            change(self.story)
            out, result = self.run_script(speech, extra)
            with self.subTest(message=message):
                self.assertNotEqual(result.returncode, 0)
                for part in (message,) if isinstance(message, str) else message:
                    self.assertIn(part, result.stderr.decode())
                self.assertFalse(out.exists())
                self.assertFalse(list(self.root.glob(".ve-video-*")))
            self.story = story


class AutoSpeechTest(StoryFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.save()
        self.work = self.root / "work"
        self.work.mkdir()
        self.docker = self.root / "docker"
        self.docker.write_text("#!" + sys.executable + "\n" + (HERE / "fixtures/fake_video_docker.py").read_text())
        self.docker.chmod(0o755)
        self.tts = self.root / "open_jtalk"
        self.tts.write_text("#!/bin/sh\nexit 0\n")
        self.tts.chmod(0o755)
        self.voice = self.root / "voice.htsvoice"
        self.voice.touch()
        self.env = patch.dict("os.environ", {"VISUAL_EXPLAIN_FAKE_DOCKER": str(self.root), "DOCKER_HOST": "", "DOCKER_CONTEXT": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.set_state()
        self.args = SimpleNamespace(speech="auto", docker=str(self.docker), open_jtalk=str(self.tts),
            dictionary=self.root, voice=self.voice, voicevox_setup_timeout=10, speech_timeout=2,
            voicevox_url="http://127.0.0.1:0", voicevox_speaker=11, speed=1.05)
        self.existing, self.never_ready = False, False
        self.synthesis_failure, self.failure_at = None, 2
        self.calls = []

    def set_state(self, image=True, failure=None, endpoint=None):
        state = {"image": image, "failure": failure, "containers": {"existing-user-container": {"owner": "user"}}}
        if endpoint:
            state["endpoint"] = endpoint
        (self.root / "state.json").write_text(json.dumps(state))

    def state(self):
        return json.loads((self.root / "state.json").read_text())

    def docker_calls(self):
        path = self.root / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def prepare(self, args, timeout=120):
        if self.never_ready or (not self.existing and args.voicevox_url != "http://127.0.0.1:50599"):
            raise video.VoicevoxUnavailable("エンジンに接続できない")
        args.speech_credit = "VOICEVOX:試験話者"
        args.speech_label = "合成音声（VOICEVOX:試験話者）"

    def synthesize(self, cue, args, source):
        self.calls.append(args.speech)
        if args.speech == self.synthesis_failure and self.calls.count(args.speech) >= self.failure_at:
            raise video.SpeechError("発音の検査に失敗した")
        value = 1000 if args.speech == "voicevox" else 2000
        return array("h", [value] * round(0.4 * video.RATE)).tobytes()

    def choose(self):
        story = video.load_story(self.path, self.args.speech)
        with patch.object(video, "synthesize", self.synthesize):
            return video.choose_audio(story, self.args, self.work, self.prepare, video.make_audio)

    def assert_cleaned(self):
        self.assertEqual(self.state()["containers"], {"existing-user-container": {"owner": "user"}})
        for call in self.docker_calls():
            if call[0] == "rm":
                self.assertTrue(call[-1].startswith("visual-explain-video-"))

    def test_existing_engine_never_touches_docker_or_stops_other_services(self):
        self.existing = True
        self.choose()
        self.assertEqual(self.args.speech, "voicevox")
        self.assertEqual(self.docker_calls(), [])
        self.assert_cleaned()

    def test_docker_downloads_only_missing_image_and_cleans_own_container(self):
        for image in (True, False):
            with self.subTest(image=image):
                self.set_state(image=image)
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                self.args.voicevox_url = "http://127.0.0.1:0"
                self.args.speech = "auto"
                self.choose()
                self.assertEqual(self.args.speech, "voicevox")
                self.assertEqual(any(c[0] == "pull" for c in self.docker_calls()), not image)
                create = next(c for c in self.docker_calls() if c[0] == "create")
                self.assertIn("127.0.0.1::50021", create)
                self.assertTrue(self.state()["image"])
                self.assert_cleaned()

    def test_unavailable_docker_or_start_failure_uses_open_jtalk(self):
        for failure in ("daemon", "pull", "start"):
            with self.subTest(failure=failure):
                self.set_state(image=failure != "pull", failure=failure)
                self.args.speech = "auto"
                self.args.voicevox_url = "http://127.0.0.1:0"
                self.choose()
                self.assertEqual(self.args.speech, "open-jtalk")
                self.assert_cleaned()

    def test_pull_timeout_and_startup_timeout_are_bounded_and_cleaned(self):
        for failure in ("pull-timeout", "startup-timeout"):
            with self.subTest(failure=failure):
                self.set_state(image=failure != "pull-timeout", failure=failure)
                self.args.speech = "auto"
                self.args.voicevox_url = "http://127.0.0.1:0"
                self.args.voicevox_setup_timeout = 1
                self.never_ready = failure == "startup-timeout"
                start = time.monotonic()
                self.choose()
                self.assertLess(time.monotonic() - start, 5)
                self.assertEqual(self.args.speech, "open-jtalk")
                self.assertTrue(any("時間切れ" in e["reason"] for e in self.args.speech_events))
                self.assert_cleaned()

    def test_partial_synthesis_failure_regenerates_all_scenes_without_mixing_voices(self):
        self.synthesis_failure = "voicevox"
        self.choose()
        self.assertEqual(self.calls, ["voicevox", "voicevox", "open-jtalk", "open-jtalk"])
        self.assertEqual(self.args.speech_credit, "")
        for i in (1, 2):
            with wave.open(str(self.work / ("audio-%03d.wav" % i))) as audio:
                audio.setpos(round((video.LEAD + 0.05) * video.RATE))
                self.assertEqual(array("h", audio.readframes(10)).tolist(), [2000] * 10)
        self.assertEqual(len(list(self.work.iterdir())), 2)
        self.assert_cleaned()

    def test_all_speech_unavailable_or_failed_quality_check_uses_silent_captions(self):
        for missing in (True, False):
            with self.subTest(missing=missing):
                self.args.speech = "auto"
                self.args.docker = "/nonexistent/docker"
                self.args.open_jtalk = "/nonexistent/open_jtalk" if missing else str(self.tts)
                self.synthesis_failure, self.failure_at = "open-jtalk", 1
                _, cues = self.choose()
                self.assertEqual(self.args.speech, "none")
                self.assertEqual(self.args.speech_credit, "")
                self.assertAlmostEqual(cues[0]["end"] - cues[0]["start"], 0.5)
                with wave.open(str(self.work / "audio-001.wav")) as audio:
                    self.assertEqual(set(audio.readframes(audio.getnframes())), {0})

    def test_remote_docker_is_not_used_and_foreign_container_is_not_removed(self):
        for failure in ("remote", "owner", "cleanup"):
            with self.subTest(failure=failure):
                self.set_state(failure=failure, endpoint="ssh://other-host" if failure == "remote" else None)
                self.args.speech, self.args.voicevox_url = "auto", "http://127.0.0.1:0"
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                self.choose()
                if failure == "remote":
                    self.assertEqual(self.args.speech, "open-jtalk")
                    self.assertFalse(any(c[0] == "create" for c in self.docker_calls()))
                else:
                    self.assertTrue(any(e["status"] == "cleanup-failed" for e in self.args.speech_events))
                if failure == "owner":
                    self.assertFalse(any(c[0] == "rm" for c in self.docker_calls()))

    def test_explicit_silent_and_strict_modes_do_not_start_docker(self):
        self.args.speech = "none"
        self.choose()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.docker_calls(), [])
        self.args.speech = "voicevox"
        with self.assertRaises(video.VoicevoxUnavailable):
            self.choose()
        self.assertEqual(self.docker_calls(), [])

    def test_story_without_narration_does_not_prepare_audio_environment(self):
        for scene in self.story["scenes"]:
            scene["narration"] = []
        self.story["scenes"][0]["telop"] = "字幕が無い場面でも要点を読むための時間を確保する"
        self.save()
        timeline, cues = self.choose()
        self.assertEqual(self.args.speech, "none")
        self.assertEqual(cues, [])
        self.assertGreaterEqual(timeline[0]["duration"], len(self.story["scenes"][0]["telop"]) / 6)
        self.assertEqual(self.docker_calls(), [])

    def test_partial_recordings_are_not_silently_discarded(self):
        self.story["scenes"][0]["narration"][0]["audio"] = self.voice.name
        self.save()
        with self.assertRaisesRegex(ValueError, "全ての文に audio"):
            self.choose()
        self.assertEqual(self.docker_calls(), [])


if __name__ == "__main__":
    unittest.main()
