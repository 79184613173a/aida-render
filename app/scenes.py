"""Границы планов рефа: где в рефе жёсткие склейки, и какие отрезки «чистые» (внутри одного плана).

Монтажёр берёт куски рефа только из чистых окон, чтобы в ролик не попадали мелькающие кадры соседних планов.

Обратная совместимость: без min_ssim поведение как раньше (только threshold).
С min_ssim: детектируем с min(threshold, 0.12), оставляем срез если
score >= score_keep (по умолчанию 0.20) или (score >= 0.12 и SSIM соседних кадров < min_ssim).
"""
from __future__ import annotations

import io
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

from pydantic import BaseModel
from PIL import Image


class ScenesRequest(BaseModel):
    url: str
    threshold: float = 0.25   # чувствительность детектора склеек ffmpeg (меньше = ловит больше)
    min_len: float = 0.7      # чистое окно короче этого отбрасываем
    margin: float = 0.1       # отступ от склейки внутрь плана (кадры-вспышки на стыке)
    min_ssim: Optional[float] = None  # если задан — подтверждать слабые срезы по SSIM соседних кадров
    score_keep: float = 0.20  # score >= этого — оставляем без SSIM (явный стык)


def detect_cuts(src: str, threshold: float) -> List[float]:
    """Как раньше: только таймкоды, без score. Нужен для обратной совместимости."""
    return [round(t, 3) for t, _ in detect_cuts_scored(src, threshold)]


def detect_cuts_scored(src: str, threshold: float) -> List[Tuple[float, float]]:
    """Возвращает [(pts_time, scene_score), ...] для кадров с score > threshold."""
    fd, log_path = tempfile.mkstemp(prefix="scenes_", suffix=".log")
    os.close(fd)
    try:
        vf = f"select='gt(scene,{threshold})',metadata=print:file={log_path}"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-i", src, "-vf", vf, "-an", "-f", "null", "-"],
            capture_output=True, text=True, timeout=300,
        )
        text = Path(log_path).read_text(errors="replace") if os.path.exists(log_path) else ""
    finally:
        try:
            os.remove(log_path)
        except OSError:
            pass
    pairs = re.findall(
        r"pts_time:\s*([0-9.]+)\s+lavfi\.scene_score=\s*([0-9.]+)",
        text,
    )
    out: List[Tuple[float, float]] = []
    seen = set()
    for ts, sc in pairs:
        # Сырой pts_time. Округление до 3 знаков (1.66667 → 1.667) сдвигает -ss
        # на следующий кадр, и SSIM сравнивает не ту пару. В ответ отдаём round(t, 3).
        t = float(ts)
        key = round(t, 3)
        if key in seen:
            continue
        seen.add(key)
        out.append((t, float(sc)))
    return sorted(out, key=lambda x: x[0])


def _read_png(path: str) -> Optional[Image.Image]:
    try:
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            return None
        with Image.open(path) as im:
            return im.convert("RGB")
    except Exception:
        return None


def _grab(src: str, t: float, w: int = 160) -> Optional[Image.Image]:
    """Один кадр. -ss до -i: в ffmpeg 5+ это точный seek, без декодирования с нуля.

    Шесть знаков: .4f округляет t-1/30 (1.9666…) до 1.9667 и попадает уже в кадр склейки.
    """
    r = subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-ss", f"{max(0.0, t):.6f}", "-i", src,
            "-frames:v", "1", "-vf", f"scale={w}:-1",
            "-f", "image2pipe", "-vcodec", "png", "-",
        ],
        capture_output=True, timeout=60,
    )
    if r.returncode != 0 or not r.stdout:
        return None
    try:
        return Image.open(io.BytesIO(r.stdout)).convert("RGB")
    except Exception:
        return None


def _grab_pair(src: str, t0: float, t1: float, w: int = 160) -> Tuple[Optional[Image.Image], Optional[Image.Image]]:
    """Оба кадра одним ffmpeg: input-seek на ранний штамп и второй выход на поздний.

    Штампы те же, что у двух отдельных _grab (шесть знаков). -frames:v 2 здесь
    не годится: это следующий кадр, а не кадр на t1, если шаг кадра не равен dt.
    """
    s0 = f"{max(0.0, t0):.6f}"
    s1 = f"{max(0.0, t1):.6f}"
    swapped = False
    if float(s1) < float(s0):
        s0, s1 = s1, s0
        swapped = True
    gap = f"{max(0.0, float(s1) - float(s0)):.6f}"
    im0: Optional[Image.Image] = None
    im1: Optional[Image.Image] = None
    with tempfile.TemporaryDirectory(prefix="ssim_") as td:
        a = os.path.join(td, "a.png")
        b = os.path.join(td, "b.png")
        r = subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-ss", s0, "-i", src,
                "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale={w}:-1", a,
                "-map", "0:v:0", "-ss", gap, "-frames:v", "1", "-vf", f"scale={w}:-1", b,
            ],
            capture_output=True, timeout=60,
        )
        if r.returncode == 0:
            im0, im1 = _read_png(a), _read_png(b)
    if im0 is None:
        im0 = _grab(src, float(s0), w)
    if im1 is None:
        im1 = _grab(src, float(s1), w)
    if swapped:
        im0, im1 = im1, im0
    return im0, im1


def _ssim(a: Image.Image, b: Image.Image) -> float:
    """Глобальный SSIM по RGB, среднее по каналам. Без numpy/cv2."""
    if a.size != b.size:
        b = b.resize(a.size, Image.Resampling.BILINEAR)
    w, h = a.size
    n = w * h
    if n <= 0:
        return 1.0
    C1, C2 = 6.5025, 58.5225  # (0.01*255)^2, (0.03*255)^2

    def one(ca: bytes, cb: bytes) -> float:
        mu1 = sum(ca) / n
        mu2 = sum(cb) / n
        var1 = sum((x - mu1) ** 2 for x in ca) / n
        var2 = sum((x - mu2) ** 2 for x in cb) / n
        cov = sum((x - mu1) * (y - mu2) for x, y in zip(ca, cb)) / n
        return ((2 * mu1 * mu2 + C1) * (2 * cov + C2)) / ((mu1 * mu1 + mu2 * mu2 + C1) * (var1 + var2 + C2) + 1e-12)

    sa, sb = a.split(), b.split()
    return sum(one(ch.tobytes(), sh.tobytes()) for ch, sh in zip(sa, sb)) / 3.0


def ssim_at_cut(src: str, t: float, dt: float = 1.0 / 30.0) -> Optional[float]:
    """SSIM кадра склейки (t) и предыдущего (t - 1/fps)."""
    prev, cur = _grab_pair(src, max(0.0, t - dt), t)
    if prev is None or cur is None:
        return None
    return _ssim(prev, cur)


def confirm_cuts(
    src: str,
    scored: List[Tuple[float, float]],
    min_ssim: float,
    score_keep: float = 0.20,
    score_min: float = 0.12,
) -> Tuple[List[float], List[dict]]:
    """Оставляем срез, если score >= score_keep или (score >= score_min и SSIM < min_ssim)."""
    kept: List[float] = []
    meta: List[dict] = []
    for t, score in scored:
        tr = round(float(t), 3)
        rec = {"t": tr, "score": round(score, 4), "ssim": None, "kept": False, "why": ""}
        if score >= score_keep:
            rec["kept"] = True
            rec["why"] = "score_keep"
            kept.append(tr)
        elif score >= score_min:
            ssim = ssim_at_cut(src, t)
            rec["ssim"] = None if ssim is None else round(ssim, 4)
            if ssim is None:
                # не смогли посчитать — лучше оставить срез, чем пропустить грязный стык
                rec["kept"] = True
                rec["why"] = "ssim_unavailable"
                kept.append(tr)
            elif ssim < min_ssim:
                rec["kept"] = True
                rec["why"] = "low_ssim"
                kept.append(tr)
            else:
                rec["why"] = "motion"
        else:
            rec["why"] = "below_min"
        meta.append(rec)
    return kept, meta


def run_scenes(src: str, duration: float, req: ScenesRequest) -> dict:
    """Полный проход /scenes: cuts + windows (+ cuts_meta, если включён min_ssim)."""
    if req.min_ssim is None:
        cuts = detect_cuts(src, req.threshold)
        wins = build_windows(cuts, duration, req.min_len, req.margin)
        return {"duration": round(duration, 2), "cuts": cuts, "windows": wins}

    detect_thr = min(float(req.threshold), 0.12)
    scored = detect_cuts_scored(src, detect_thr)
    cuts, meta = confirm_cuts(
        src, scored, float(req.min_ssim),
        score_keep=float(req.score_keep or 0.20),
        score_min=0.12,
    )
    wins = build_windows(cuts, duration, req.min_len, req.margin)
    return {
        "duration": round(duration, 2),
        "cuts": cuts,
        "windows": wins,
        "cuts_meta": meta,
    }


def build_windows(cuts: List[float], duration: float, min_len: float, margin: float) -> List[dict]:
    bounds = [0.0] + [c for c in cuts if 0.0 < c < duration] + [duration]
    out = []
    for i in range(len(bounds) - 1):
        a = bounds[i] + (margin if i > 0 else 0.0)
        b = bounds[i + 1] - (margin if i < len(bounds) - 2 else 0.05)
        if b - a >= min_len:
            out.append({"a": round(a, 2), "b": round(b, 2), "len": round(b - a, 2)})
    return out
