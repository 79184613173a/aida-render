"""Проверки схемы, быстрого прохода и даккинга от звука клипа."""
import json
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from app.models import (
    AudioTrack,
    BlurRegion,
    CaptionSegment,
    Captions,
    Music,
    RenderRequest,
    Scene,
    Sfx,
)
from app.render import (
    _parse_loudnorm,
    fast_path_eligible,
    linear_gain_db,
    probe,
    render,
    scene_audio_ducking,
)


def _ff(*args):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr[-800:])


def _rms(path, ss, dur, freq=None):
    af = f"bandpass=f={freq}:width_type=h:w=160,astats" if freq else "astats"
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-ss", str(ss), "-t", str(dur), "-i", path,
         "-vn", "-af", af, "-f", "null", "-"],
        capture_output=True, text=True)
    found = re.findall(r"RMS level dB:\s*(-?\d+(?:\.\d+)?)", p.stderr)
    if not found:
        raise AssertionError(p.stderr[-500:])
    return float(found[-1])


def _lufs(path, ss, dur):
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-ss", str(ss), "-t", str(dur), "-i", path,
         "-vn", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
        capture_output=True, text=True)
    data = _parse_loudnorm(p.stderr or "")
    if not data:
        raise AssertionError(p.stderr[-500:])
    return float(data["input_i"]), float(data["input_lra"]), float(data["input_tp"])


def _render(req, work, out):
    from app import render as render_mod
    real = render_mod.run
    calls = []

    def wrapped(cmd, timeout=1800):
        calls.append(list(cmd))
        return real(cmd, timeout=timeout)

    logs = []
    with patch("app.render.run", wrapped):
        res = render(req, work, out, log=logs.append)
    return res, calls, logs


def _encodes(calls):
    return [c for c in calls if "libx264" in c]


def _mixes(calls):
    return [c for c in calls if "pcm_s16le" in c and any(str(x).endswith("mix.wav") for x in c)]


def _audio_packets(path):
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets",
         "-show_entries", "packet=pts_time,duration_time", "-of", "json", path],
        capture_output=True, text=True)
    if p.returncode != 0:
        raise AssertionError(p.stderr[-500:])
    return json.loads(p.stdout).get("packets") or []


def _decoded_audio_duration(path):
    wav = str(path) + ".decoded.wav"
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", path,
         "-vn", "-acodec", "pcm_s16le", wav],
        capture_output=True, text=True)
    if p.returncode != 0:
        raise AssertionError(p.stderr[-500:])
    d = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", wav],
        capture_output=True, text=True)
    return float(d.stdout.strip())


def _assert_clean_audio(test, path, expected_dur, windows):
    packets = _audio_packets(path)
    test.assertGreater(len(packets), 8, "нет аудиопакетов")
    gaps, stacked = [], 0
    prev = None
    for i, pkt in enumerate(packets):
        pts = float(pkt.get("pts_time") or 0)
        dur = float(pkt.get("duration_time") or 0)
        if i > 0 and dur <= 0.0:
            stacked += 1
        if prev is not None:
            delta = pts - prev
            if delta > 0.05 or delta < 0.005:
                gaps.append((round(prev, 3), round(pts, 3), round(delta, 3), round(dur, 4)))
        prev = pts
    test.assertEqual(gaps, [], f"дыры PTS в аудио: {gaps[:8]}")
    test.assertEqual(stacked, 0, "сложенные пакеты нулевой длительности")
    decoded = _decoded_audio_duration(path)
    test.assertAlmostEqual(decoded, expected_dur, delta=0.1)
    for ss, dur, freq in windows:
        level = _rms(path, ss, dur, freq)
        test.assertGreater(level, -40.0, f"пропал сигнал {freq} Гц на {ss}+{dur}: RMS {level}")


def _req(**kw):
    scenes = kw.pop("scenes", None) or [Scene(src="file:///a.mp4", type="video", duration=10, keep_audio=True)]
    return RenderRequest(scenes=scenes, **kw)


class SchemaAndPolicy(unittest.TestCase):
    def test_duration_limit_180(self):
        self.assertEqual(Scene(src="file:///a.mp4", duration=180).duration, 180)
        self.assertEqual(Scene(src="file:///a.mp4", duration=60).duration, 60)
        with self.assertRaises(ValidationError):
            Scene(src="file:///a.mp4", duration=180.01)

    def test_version_string(self):
        text = Path("app/main.py").read_text(encoding="utf-8")
        self.assertIn('"version": "2026-12-23.1"', text)

    def test_fast_path_only_ready_frame(self):
        info = {"width": 1080, "height": 1920, "fps": 30.0, "fps_r": 30.0,
                "has_video": True, "sar": "1:1"}
        self.assertTrue(fast_path_eligible(_req(), info, False))
        self.assertFalse(fast_path_eligible(_req(), info, True))
        self.assertFalse(fast_path_eligible(
            _req(scenes=[Scene(src="file:///a.mp4", duration=3), Scene(src="file:///b.mp4", duration=3)]),
            info, False))
        self.assertFalse(fast_path_eligible(_req(width=720, height=1280), info, False))
        self.assertFalse(fast_path_eligible(_req(fps=24), info, False))
        self.assertFalse(fast_path_eligible(_req(), {**info, "width": 1920, "height": 1080}, False))
        self.assertFalse(fast_path_eligible(_req(), {**info, "fps": 24.0, "fps_r": 24.0}, False))
        self.assertFalse(fast_path_eligible(_req(), {**info, "fps": 29.97, "fps_r": 29.97}, False))
        self.assertFalse(fast_path_eligible(_req(), {**info, "sar": "2:1"}, False))
        self.assertFalse(fast_path_eligible(_req(), {**info, "has_video": False}, False))

    def test_ducking_keys_off_scene_only_without_voiceover(self):
        music = Music(src="file:///m.wav", duck=True)
        keep = [Scene(src="file:///a.mp4", duration=4, keep_audio=True)]
        self.assertTrue(scene_audio_ducking(RenderRequest(scenes=keep, music=music)))
        self.assertFalse(scene_audio_ducking(RenderRequest(
            scenes=keep, music=music, voiceover=AudioTrack(src="file:///v.wav"))))
        self.assertFalse(scene_audio_ducking(RenderRequest(
            scenes=[Scene(src="file:///a.mp4", duration=4, keep_audio=False)], music=music)))
        self.assertFalse(scene_audio_ducking(RenderRequest(
            scenes=keep, music=Music(src="file:///m.wav", duck=False))))

    def test_linear_gain_leaves_near_target_and_respects_peak(self):
        self.assertEqual(linear_gain_db({"input_i": "-14.2", "input_tp": "-3.0"}, -14), 0.0)
        self.assertEqual(linear_gain_db(None, -14), 0.0)
        self.assertAlmostEqual(linear_gain_db({"input_i": "-17.0", "input_tp": "-8.0"}, -14), 3.0)
        # +6 дБ упёрлось бы true peak в +4; потолок −1.5 dBTP даёт только +0.5
        self.assertAlmostEqual(linear_gain_db({"input_i": "-20", "input_tp": "-2"}, -14, deadzone=0.0), 0.5)

    def test_parse_loudnorm_json(self):
        stderr = 'frame=1\n{\n\t"input_i" : "-14.05",\n\t"input_tp" : "-2.10",\n\t"input_lra" : "4.0",\n\t"input_thresh" : "-24.0"\n}\n'
        data = _parse_loudnorm(stderr)
        self.assertEqual(data["input_i"], "-14.05")


class RenderPaths(unittest.TestCase):
    def _clip(self, path, w, h, fps, dur, audio=False, freq=440, vol="0dB"):
        args = ["-f", "lavfi", "-i", f"color=c=0x335577:s={w}x{h}:r={fps}:d={dur}"]
        if audio:
            args += ["-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={dur}",
                     "-filter_complex", f"[1:a]volume={vol}[a]", "-map", "0:v", "-map", "[a]",
                     "-c:a", "aac", "-b:a", "128k"]
        else:
            args += ["-an"]
        args += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p",
                 "-t", str(dur), str(path)]
        _ff(*args)

    def test_ready_clip_is_one_encode_and_voiceover_still_ducks(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, music, voice, out = td / "src.mp4", td / "m.wav", td / "v.wav", td / "out.mp4"
            self._clip(src, 1080, 1920, 30, 2, audio=True, freq=220, vol="8dB")
            _ff("-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=2",
                "-c:a", "pcm_s16le", str(music))
            _ff("-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=2",
                "-c:a", "pcm_s16le", str(voice))
            info = probe(str(src))
            self.assertTrue(fast_path_eligible(
                _req(scenes=[Scene(src=f"file://{src}", type="video", duration=2, keep_audio=True)]),
                info, False))
            req = RenderRequest(
                scenes=[Scene(src=f"file://{src}", type="video", duration=2, keep_audio=True)],
                voiceover=AudioTrack(src=f"file://{voice}"),
                music=Music(src=f"file://{music}", volume=0.3, fade_in=0.05, fade_out=0.1),
                quality="final",
            )
            res, calls, _logs = _render(req, td / "work", out)
            enc = _encodes(calls)
            mixes = _mixes(calls)
            self.assertEqual(len(enc), 1, [c[c.index("-crf") + 1] for c in enc if "-crf" in c])
            self.assertEqual(len(mixes), 1)
            blob = " ".join(enc[0])
            mix = " ".join(mixes[0])
            self.assertEqual(enc[0][enc[0].index("-crf") + 1], "21")
            self.assertNotIn("[aout]", blob)
            self.assertNotIn("loudnorm", blob)
            self.assertIn("mix.wav", blob)
            self.assertIn("[mus_raw][vo_sc]sidechaincompress", mix)
            self.assertIn("loudnorm=I=-14:TP=-1.5:LRA=11", mix)
            self.assertNotIn("sasc", mix)
            self.assertNotIn("[0:v]", mix)
            self.assertAlmostEqual(res["duration"], 2.0, delta=0.15)

    def test_offsize_keeps_normalize_and_ducks_scene_audio(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, music, out = td / "src.mp4", td / "m.wav", td / "out.mp4"
            self._clip(src, 96, 96, 30, 1.2, audio=True, freq=220, vol="8dB")
            _ff("-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=2",
                "-c:a", "pcm_s16le", str(music))
            req = RenderRequest(
                width=96, height=96,
                scenes=[Scene(src=f"file://{src}", type="video", duration=1.2, keep_audio=True)],
                music=Music(src=f"file://{music}", volume=0.3, fade_in=0.05, fade_out=0.1),
            )
            res, calls, _logs = _render(req, td / "work", out)
            enc = _encodes(calls)
            mixes = _mixes(calls)
            self.assertGreaterEqual(len(enc), 2)
            self.assertEqual(len(mixes), 1)
            blob = " ".join(mixes[0])
            self.assertIn("loudnorm", blob)
            self.assertIn("sidechaincompress", blob)
            self.assertIn("[sasc0]", blob)
            self.assertNotIn("[vo_sc]", blob)
            self.assertTrue(all("[aout]" not in " ".join(c) for c in enc))
            self.assertAlmostEqual(res["duration"], 1.2, delta=0.15)

    def test_two_scenes_still_normalize(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            a, b, out = td / "a.mp4", td / "b.mp4", td / "out.mp4"
            self._clip(a, 64, 64, 30, 0.6, audio=True, freq=220, vol="8dB")
            self._clip(b, 64, 64, 30, 0.5, audio=False)
            req = RenderRequest(
                width=64, height=64,
                scenes=[
                    Scene(src=f"file://{a}", type="video", duration=0.6, keep_audio=True, transition="none"),
                    Scene(src=f"file://{b}", type="video", duration=0.5),
                ],
                music=Music(src=f"file://{td / 'm.wav'}", volume=0.2, fade_in=0.05, fade_out=0.05),
            )
            _ff("-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=2",
                "-c:a", "pcm_s16le", str(td / "m.wav"))
            res, calls, _logs = _render(req, td / "work", out)
            self.assertGreaterEqual(len(_encodes(calls)), 3)
            self.assertAlmostEqual(res["duration"], 1.1, delta=0.2)
            self.assertEqual(res["scene_starts"], [0.0, 0.6])

    def test_fast_path_pads_when_scene_is_longer_than_source(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, out = td / "src.mp4", td / "out.mp4"
            self._clip(src, 1080, 1920, 30, 1.0, audio=True, freq=220, vol="8dB")
            req = RenderRequest(
                scenes=[Scene(src=f"file://{src}", type="video", duration=1.5, keep_audio=True)],
                quality="final",
            )
            res, calls, _logs = _render(req, td / "work", out)
            self.assertEqual(len(_encodes(calls)), 1)
            self.assertAlmostEqual(res["duration"], 1.5, delta=0.12)

    def test_fast_path_64s_ducking_loudness_one_encode(self):
        """64 с, 1080x1920@30, голос уже в клипе: один encode, музыка под голосом, голос не пережат."""
        dur = 64.0
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, music, out = td / "src.mp4", td / "music.wav", td / "out.mp4"
            # Стерео сразу, как у готового черновика: mono→stereo в фильтре даёт −3 дБ на канал
            # при той же громкости в LUFS, и замер RMS тогда нельзя сравнивать напрямую.
            graph = (
                "[1:a]asplit=3[a][b][c];"
                "[a]volume=8dB,atrim=0:24,asetpts=PTS-STARTPTS[loud1];"
                "[b]volume=-10dB,atrim=0:16,asetpts=PTS-STARTPTS[quiet];"
                "[c]volume=8dB,atrim=0:16,asetpts=PTS-STARTPTS[loud2];"
                "anullsrc=r=48000:cl=mono:d=8[gap];"
                "[loud1][gap][quiet][loud2]concat=n=4:v=0:a=1,"
                "pan=stereo|c0=0.707*c0|c1=0.707*c0[a]"
            )
            t0 = time.perf_counter()
            _ff("-f", "lavfi", "-i", f"color=c=0x224466:s=1080x1920:r=30:d={dur}",
                "-f", "lavfi", "-i", f"sine=frequency=220:sample_rate=48000:duration={dur}",
                "-filter_complex", graph,
                "-map", "0:v", "-map", "[a]",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                "-t", str(dur), str(src))
            _ff("-f", "lavfi", "-i", f"sine=frequency=2000:sample_rate=48000:duration={dur}",
                "-c:a", "pcm_s16le", str(music))
            gen_sec = time.perf_counter() - t0

            in_loud_i, in_lra, in_tp = _lufs(src, 4, 12)
            in_quiet_rms = _rms(src, 36, 8, 220)
            in_loud_rms = _rms(src, 4, 12, 220)
            src_info = probe(str(src))

            req = RenderRequest(
                scenes=[Scene(src=f"file://{src}", type="video", duration=dur, keep_audio=True)],
                music=Music(src=f"file://{music}", volume=0.4, fade_in=0.2, fade_out=0.4),
                captions=Captions(segments=[CaptionSegment(start=0.4, end=3.0, text="Проверка титров")]),
                blurs=[BlurRegion(x=40, y=40, w=420, h=180, strength=10, feather=8, dim=0.2)],
                quality="final",
                loudness=-14,
            )
            t1 = time.perf_counter()
            res, calls, logs = _render(req, td / "work", out)
            render_sec = time.perf_counter() - t1

            enc = _encodes(calls)
            mixes = _mixes(calls)
            blob = " ".join(enc[0]) if enc else ""
            mix = " ".join(mixes[0]) if mixes else ""
            out_loud_i, out_lra, out_tp = _lufs(out, 4, 12)
            out_all_i, out_all_lra, _out_all_tp = _lufs(out, 0, dur)
            out_loud_rms = _rms(out, 4, 12, 220)
            out_quiet_rms = _rms(out, 36, 8, 220)
            music_ducked = _rms(out, 4, 12, 2000)
            music_open = _rms(out, 26, 4, 2000)
            print(
                "\n=== 64s fast path ===\n"
                f"source {src_info['width']}x{src_info['height']} fps={src_info['fps']} "
                f"dur={src_info['duration']:.3f}\n"
                f"gen_sec={gen_sec:.2f} render_sec={render_sec:.2f} encodes={len(enc)} "
                f"crf={enc[0][enc[0].index('-crf') + 1] if enc and '-crf' in enc[0] else '?'}\n"
                f"input  loud-window LUFS={in_loud_i:.2f} LRA={in_lra:.2f} TP={in_tp:.2f}\n"
                f"output loud-window LUFS={out_loud_i:.2f} LRA={out_lra:.2f} TP={out_tp:.2f}\n"
                f"output whole-file  LUFS={out_all_i:.2f} LRA={out_all_lra:.2f}\n"
                f"voice 220Hz RMS loud in/out {in_loud_rms:.2f} -> {out_loud_rms:.2f} "
                f"(shift {out_loud_rms - in_loud_rms:+.2f} dB)\n"
                f"voice 220Hz RMS quiet in/out {in_quiet_rms:.2f} -> {out_quiet_rms:.2f} "
                f"(shift {out_quiet_rms - in_quiet_rms:+.2f} dB)\n"
                f"music 2000Hz RMS ducked={music_ducked:.2f} open={music_open:.2f} "
                f"(duck {music_open - music_ducked:.2f} dB)\n"
                f"output duration={res['duration']} size_mb={res['size_mb']}\n"
                + "\n".join(logs)
            )

            self.assertEqual(len(enc), 1)
            self.assertEqual(len(mixes), 1)
            self.assertEqual(enc[0][enc[0].index("-crf") + 1], "21")
            self.assertNotIn("loudnorm", blob)
            self.assertNotIn("loudnorm", mix)
            self.assertNotIn("[aout]", blob)
            self.assertIn("sidechaincompress", mix)
            self.assertIn("subtitles=", blob)
            self.assertIn("boxblur", blob)
            self.assertAlmostEqual(res["duration"], dur, delta=0.15)
            self.assertAlmostEqual(probe(str(out))["fps"], 30.0, delta=0.02)
            # Музыка заметно тише, пока звучит громкий голос, и возвращается в паузе.
            self.assertGreater(music_open - music_ducked, 6.0)
            # Сдвиг громкого и тихого куска одинаковый: линейный коэффициент, не компрессор.
            shift_loud = out_loud_rms - in_loud_rms
            shift_quiet = out_quiet_rms - in_quiet_rms
            self.assertLess(abs(shift_loud - shift_quiet), 2.5)
            self.assertLess(abs(shift_loud), 1.5)
            # Окно с голосом около −14 LUFS и около исходного уровня; весь файл — тоже около −14,
            # пауза для проверки даккинга немного снижает integrated.
            self.assertLess(abs(out_loud_i - (-14)), 1.5)
            self.assertLess(abs(out_loud_i - in_loud_i), 1.5)
            self.assertLess(abs(out_all_i - (-14)), 2.0)


def shutil_which_ffmpeg():
    from shutil import which
    return bool(which("ffmpeg") and which("ffprobe"))


@unittest.skipUnless(shutil_which_ffmpeg(), "ffmpeg недоступен")
class AudioPtsIntegrity(unittest.TestCase):
    def _clip(self, path, w, h, fps, dur, audio=False, freq=440, vol="0dB"):
        args = ["-f", "lavfi", "-i", f"color=c=0x335577:s={w}x{h}:r={fps}:d={dur}"]
        if audio:
            args += ["-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={dur}",
                     "-filter_complex", f"[1:a]volume={vol}[a]", "-map", "0:v", "-map", "[a]",
                     "-c:a", "aac", "-b:a", "128k"]
        else:
            args += ["-an"]
        args += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p",
                 "-t", str(dur), str(path)]
        _ff(*args)

    def _tones(self, path, duration, marks):
        """Тихий фон и три тональных окна, чтобы пропавший ~3 с кусок был виден по RMS."""
        parts = []
        labels = []
        for i, (start, length, freq) in enumerate(marks):
            parts.append(
                f"sine=frequency={freq}:sample_rate=48000:duration={length},"
                f"aformat=channel_layouts=stereo,adelay={int(start * 1000)}|{int(start * 1000)}[t{i}]")
            labels.append(f"[t{i}]")
        parts.append(f"anullsrc=r=48000:cl=stereo:d={duration}[bed]")
        graph = ";".join(parts) + f";[bed]{''.join(labels)}amix=inputs={len(labels) + 1}:duration=first:normalize=0[a]"
        _ff("-filter_complex", graph, "-map", "[a]", "-c:a", "pcm_s16le", str(path))

    def test_draft_voiceover_loudnorm_keeps_audio_packets(self):
        dur = 23.46
        marks = [(0.5, 1.0, 440), (8.2, 1.0, 880), (17.8, 1.2, 1320)]
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, voice, out = td / "src.mp4", td / "v.wav", td / "out.mp4"
            self._clip(src, 360, 640, 30, dur, audio=False)
            self._tones(voice, dur, marks)
            req = RenderRequest(
                width=360, height=640,
                scenes=[Scene(src=f"file://{src}", type="video", duration=dur)],
                voiceover=AudioTrack(src=f"file://{voice}"),
                quality="draft",
            )
            res, calls, _logs = _render(req, td / "work", out)
            mixes = _mixes(calls)
            enc = _encodes(calls)
            self.assertEqual(len(mixes), 1)
            self.assertIn("loudnorm=I=-14:TP=-1.5:LRA=11", " ".join(mixes[0]))
            self.assertTrue(all("[aout]" not in " ".join(c) and "loudnorm" not in " ".join(c) for c in enc))
            self.assertAlmostEqual(res["duration"], dur, delta=0.15)
            _assert_clean_audio(self, str(out), dur, [(s + 0.15, 0.6, f) for s, _l, f in marks])

    def test_final_fast_path_scene_audio_ducking_keeps_audio_packets(self):
        dur = 12.0
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, music, sfx, out = td / "src.mp4", td / "m.wav", td / "fx.wav", td / "out.mp4"
            self._clip(src, 1080, 1920, 30, dur, audio=True, freq=220, vol="6dB")
            _ff("-f", "lavfi", "-i", f"sine=frequency=2000:sample_rate=48000:duration={dur}",
                "-c:a", "pcm_s16le", str(music))
            _ff("-f", "lavfi", "-i", "sine=frequency=1500:sample_rate=48000:duration=0.4",
                "-c:a", "pcm_s16le", str(sfx))
            req = RenderRequest(
                scenes=[Scene(src=f"file://{src}", type="video", duration=dur, keep_audio=True)],
                music=Music(src=f"file://{music}", volume=0.35, fade_in=0.1, fade_out=0.2),
                sfx=[Sfx(src=f"file://{sfx}", at=9.4, volume=0.9)],
                quality="final",
            )
            res, calls, logs = _render(req, td / "work", out)
            enc = _encodes(calls)
            mixes = _mixes(calls)
            self.assertEqual(len(enc), 1)
            self.assertEqual(len(mixes), 1)
            mix = " ".join(mixes[0])
            blob = " ".join(enc[0])
            self.assertIn("sidechaincompress", mix)
            self.assertNotIn("loudnorm", mix)
            self.assertNotIn("[aout]", blob)
            self.assertIn("mix.wav", blob)
            self.assertTrue(any("микс без повторного loudnorm" in line for line in logs))
            self.assertAlmostEqual(res["duration"], dur, delta=0.15)
            _assert_clean_audio(self, str(out), dur, [(0.4, 0.8, 220), (5.0, 0.8, 220), (10.4, 0.6, 220)])
            self.assertGreater(_rms(str(out), 9.45, 0.25, 1500), -40.0)


if __name__ == "__main__":
    unittest.main()
