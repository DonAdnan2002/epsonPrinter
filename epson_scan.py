"""WIA scanning and print-quality report for EpsonPrinter.

Pure scan pipeline: Windows WIA (PowerShell COM) acquires the test sheet to a
PNG, then Pillow-based heuristics read per-channel coverage, ink density,
missing-nozzle streaks and banding lines, and grade the print.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from typing import Callable, Optional

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RESOURCE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_DIR = BASE_DIR

CHANNEL_NAMES = {"K": "الأسود (K)", "C": "السماوي (C)", "M": "الأرجواني (M)", "Y": "الأصفر (Y)"}

_WIA_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$dm = New-Object -ComObject WIA.DeviceManager
$scanners = @()
foreach ($di in $dm.DeviceInfos) {
    if ($di.Type -ne 1) { continue }
    $nm = ''
    foreach ($p in $di.Properties) { if ($p.Name -eq 'Name') { $nm = [string]$p.Value } }
    $scanners += New-Object psobject -Property @{ Name = $nm; Info = $di }
}
if ($env:EPR_LIST -eq '1') {
    foreach ($s in $scanners) { Write-Output ("SCANNER=" + $s.Name) }
    exit 0
}
$hint = [string]$env:EPR_HINT
$dpi = [int]$env:EPR_DPI
if ($dpi -le 0) { $dpi = 300 }
$out = [string]$env:EPR_OUT
$chosen = $null
if ($hint -ne '') { foreach ($s in $scanners) { if ($s.Name -match [regex]::Escape($hint)) { $chosen = $s; break } } }
if (-not $chosen) { foreach ($s in $scanners) { if ($s.Name -match 'EPSON') { $chosen = $s; break } } }
if (-not $chosen -and $scanners.Count -gt 0) { $chosen = $scanners[0] }
if (-not $chosen) { Write-Output 'ERROR=NO_SCANNER'; exit 2 }
Write-Output ("DEVICE=" + $chosen.Name)
$dev = $chosen.Info.Connect()
$item = $dev.Items.Item(1)
function Try-Set($it, $id, $val) {
    try { $it.Properties.Item($id).Value = $val; return $true } catch { return $false }
}
# WIA_IPS_CURRENT_INTENT: 1 = color
[void](Try-Set $item '6146' 1)
$setx = Try-Set $item '6147' $dpi
$sety = Try-Set $item '6148' $dpi
$x = [int]([math]::Floor(210.0 / 25.4 * $dpi))
$y = [int]([math]::Floor(297.0 / 25.4 * $dpi))
[void](Try-Set $item '6149' 0)
[void](Try-Set $item '6150' 0)
[void](Try-Set $item '6151' $x)
[void](Try-Set $item '6152' $y)
Write-Output ("DPI_REQUESTED=" + $dpi + " DPI_SET=" + ($setx -and $sety))
$png = '{B96B3CAF-0728-11D3-9D7B-0000F81EF32E}'
$bmp = '{B96B3CAB-0728-11D3-9D7B-0000F81EF32E}'
$img = $null
try { $img = $item.Transfer($png) } catch { $img = $null }
if ($null -eq $img) { $img = $item.Transfer($bmp) }
$img.SaveFile($out)
Write-Output ("SCANNED=" + $out + " " + $img.Width + "x" + $img.Height)
"""


def _run_wia(env_extra: dict, timeout: int = 240):
    script = os.path.join(tempfile.gettempdir(), "epsonprinter_wia.ps1")
    with open(script, "w", encoding="ascii") as fh:
        fh.write(_WIA_PS)
    env = dict(os.environ)
    env.update({k: str(v) for k, v in env_extra.items()})
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=timeout)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def list_scanners() -> list:
    try:
        _rc, out, _err = _run_wia({"EPR_LIST": "1"}, timeout=60)
    except Exception:
        return []
    return [line[8:].strip() for line in out.splitlines() if line.startswith("SCANNER=")]


def scan_to_file(out_path: Optional[str] = None, scanner_hint: str = "", dpi: int = 300,
                  log: Optional[Callable[[str], None]] = None):
    """Acquire a page through WIA. Returns (ok, path_or_error_message)."""
    log = log or (lambda m: None)
    if not out_path:
        scans = os.path.join(BASE_DIR, "scans")
        os.makedirs(scans, exist_ok=True)
        out_path = os.path.join(scans, "scan-%s.png" % time.strftime("%Y%m%d-%H%M%S"))
    if os.path.exists(out_path):
        try:
            os.remove(out_path)
        except OSError:
            pass
    try:
        rc, out, err = _run_wia({"EPR_OUT": out_path, "EPR_HINT": scanner_hint, "EPR_DPI": dpi}, timeout=300)
    except subprocess.TimeoutExpired:
        return False, "انتهت مهلة المسح الضوئي (أكثر من 5 دقائق)."
    except Exception as exc:  # noqa: BLE001
        return False, "تعذّر تشغيل خدمة WIA: %s" % exc
    device = ""
    for line in out.splitlines():
        if line.startswith("DEVICE="):
            device = line[7:].strip()
            log("[i] الماسح: %s" % device)
        elif line.startswith("DPI_REQUESTED="):
            log("[i] " + line.strip())
        elif line.startswith("SCANNED="):
            log("[i] " + line.strip())
        elif line.startswith("ERROR="):
            if "NO_SCANNER" in line:
                return False, "لم يُعثر على ماسح ضوئي عبر WIA. تأكد من تثبيت تعريف الماسح وتشغيل الطابعة."
            return False, line[6:].strip()
    if rc != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        detail = (err or out or "").strip().splitlines()
        tail = detail[-1] if detail else "خطأ غير معروف"
        return False, "فشل المسح الضوئي: %s" % tail
    return True, out_path


def find_test_page() -> Optional[str]:
    for base in (RESOURCE_DIR, BASE_DIR):
        path = os.path.join(base, "extras", "print-head-test-A4.html")
        if os.path.exists(path):
            return path
    return None


# ---------------------------------------------------------------------------
# Image analysis
# ---------------------------------------------------------------------------

def _percentile(hist, pct, ignore_zero: bool = True) -> int:
    start = 1 if ignore_zero else 0
    total = sum(hist[start:])
    if total <= 0:
        return 0
    target = total * pct / 100.0
    acc = 0
    for v in range(start, 256):
        acc += hist[v]
        if acc >= target:
            return v
    return 255


def _defect_metrics(mask, px_per_mm: float):
    """Solid-band analysis on a 0/255 channel mask.

    h_defects: thin white lines that split a solid horizontal band (banding).
    v_defects: thin white vertical streaks inside a solid band (missing nozzles).
    """
    from PIL import Image

    mw, mh = mask.size
    if mw < 24 or mh < 24:
        return 0, 0, 0.0
    rp = mask.resize((1, mh), Image.BOX).tobytes()
    thr_solid = 140
    max_split_gap = max(1, int(round(1.2 * px_per_mm)))
    min_band_h = max(2, int(round(1.0 * px_per_mm)))

    runs = []
    i = 0
    while i < mh:
        if rp[i] >= thr_solid:
            j = i
            while j < mh and rp[j] >= thr_solid:
                j += 1
            runs.append([i, j])
            i = j
        else:
            i += 1

    h_defects = 0
    merged = []
    for r in runs:
        if (merged and r[0] - merged[-1][1] <= max_split_gap
                and merged[-1][1] - merged[-1][0] >= min_band_h and r[1] - r[0] >= min_band_h):
            h_defects += 1
            merged[-1][1] = r[1]
        else:
            merged.append(list(r))

    v_defects = 0
    v_widths = []
    win = max(4, int(round(6 * px_per_mm)))
    max_streak_w = max(1, int(round(1.5 * px_per_mm)))
    for y0, y1 in merged:
        if y1 - y0 < min_band_h:
            continue
        band = mask.crop((0, y0, mw, y1))
        cp = band.resize((mw, 1), Image.BOX).tobytes()
        c = 0
        while c < mw:
            if cp[c] <= 30:
                d = c
                while d < mw and cp[d] <= 30:
                    d += 1
                width = d - c
                if width <= max_streak_w and c > 0 and d < mw:
                    left = sorted(cp[max(0, c - win):c])
                    right = sorted(cp[d:min(mw, d + win)])
                    rl = left[len(left) // 2] if left else 0
                    rr = right[len(right) // 2] if right else 0
                    if rl >= 100 and rr >= 100:
                        v_defects += 1
                        v_widths.append(width)
                c = d
            else:
                c += 1
    v_width_mm = round((sum(v_widths) / len(v_widths)) / px_per_mm, 2) if v_widths else 0.0
    return h_defects, v_defects, v_width_mm


def analyze_image(path: str) -> dict:
    from PIL import Image, ImageChops, ImageFilter, ImageStat

    img = Image.open(path).convert("RGB")
    W, H = img.size
    dpi_est = W / 8.2677  # A4 width = 210 mm
    px_per_mm = dpi_est / 25.4

    R, G, B = img.split()
    strengths = {
        "K": ImageChops.invert(ImageChops.lighter(R, ImageChops.lighter(G, B))),
        "C": ImageChops.subtract(ImageChops.darker(G, B), R),
        "M": ImageChops.subtract(ImageChops.darker(R, B), G),
        "Y": ImageChops.subtract(ImageChops.darker(R, G), B),
    }
    gray = img.convert("L")
    dark = gray.point(lambda v: 255 if v < 232 else 0)
    mx, my = int(W * 0.04), int(H * 0.04)
    inner = dark.crop((mx, my, W - mx, H - my))
    ib = inner.getbbox()

    rep = {"image": path, "width": W, "height": H, "dpi": int(round(dpi_est)),
           "has_print": False, "mono": False, "channels": {},
           "notes": [], "recommendations": [], "score": 0, "verdict": "—"}
    if ib is None:
        rep["verdict"] = "لم يُعثر على طباعة في الصورة"
        rep["notes"].append("الصفحة تبدو فارغة — تأكد من وضع الورقة المطبوعة على الزجاج بمحاذاة الزاوية ثم أعد المسح.")
        rep["recommendations"].append("أعد المسح بعد وضع الورقة بشكل صحيح.")
        rep["empty"] = True
        return rep

    bbox = (ib[0] + mx, ib[1] + my, ib[2] + mx, ib[3] + my)
    bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]
    area = float(bw * bh) or 1.0

    channels = {}
    for key in ("K", "C", "M", "Y"):
        sc = strengths[key].crop(bbox)
        thr = 85 if key == "K" else 70
        mask = sc.point(lambda v, t=thr: 255 if v > t else 0)
        cov = mask.histogram()[255] / area
        density = _percentile(sc.histogram(), 99)
        h_def, v_def, v_w = _defect_metrics(mask, px_per_mm)
        channels[key] = {"cov": cov, "density": density,
                         "h_defects": h_def, "v_defects": v_def, "v_width_mm": v_w}

    has_print = max(ch["cov"] for ch in channels.values()) >= 0.004
    rep["has_print"] = has_print
    rep["channels"] = channels
    if not has_print:
        rep["verdict"] = "لا يبدو أن الصفحة مطبوعة"
        rep["notes"].append("لم تُكتشف أحبار كافية داخل الصفحة؛ قد يكون المسح لإطار فارغ أو صورة باهتة جداً.")
        rep["recommendations"].append("تأكد من طباعة ورقة الاختبار ثم ضعها على الزجاج وأعد المسح.")
        rep["empty"] = True
        return rep

    mono = all(channels[k]["cov"] < 0.0035 for k in ("C", "M", "Y"))
    rep["mono"] = mono
    active = ["K"] if mono else ["K", "C", "M", "Y"]

    # sharpness: normalized Laplacian spread on the printed region
    gc = gray.crop(bbox)
    tw = 1000
    th = max(10, int(tw * bh / bw))
    small = gc.resize((tw, th), Image.BILINEAR)
    lap = small.filter(ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128))
    sharp = float(ImageStat.Stat(lap).stddev[0])
    rep["sharpness"] = round(sharp, 1)

    score = 100
    notes = rep["notes"]
    recs = rep["recommendations"]
    median_cov = 1.0

    if mono:
        notes.append("الصفحة أحادية اللون (أبيض وأسود) — فُحص الأسود فقط.")
        k = channels["K"]
        if k["cov"] < 0.02:
            score -= 20
            notes.append("تغطية الأسود منخفضة جداً — قد تكون الطباعة باهتة أو الفوهات مسدودة.")
            recs.append("نفّذ «فحص الفوهات»، وإن كانت باهتة نفّذ تنظيف رأس الطباعة.")
        if k["density"] < 165:
            score -= 15
            notes.append("كثافة الأسود ضعيفة (%.0f%%) — احتمال ضعف تدفق الحبر أو وجود هواء في الأنابيب." % (100.0 * k["density"] / 255.0))
            recs.append("نفّذ تنظيفاً عميقاً (شحن الحبر) ثم أعد الاختبار.")
    else:
        covs = sorted(channels[k]["cov"] for k in active)
        median_cov = covs[len(covs) // 2]
        missing = []
        weak = []
        faint = []
        for key in active:
            ch = channels[key]
            if median_cov > 0.01 and ch["cov"] < 0.30 * median_cov:
                missing.append(key)
                score -= 40
            elif median_cov > 0.01 and ch["cov"] < 0.55 * median_cov:
                weak.append(key)
                score -= 15
            if key not in missing and ch["density"] < 165:
                faint.append(key)
                score -= 12
        for key in missing:
            notes.append("قناة %s شبه مفقودة من الطباعة (تغطية %.2f%%)." % (CHANNEL_NAMES[key], 100.0 * channels[key]["cov"]))
        for key in weak:
            notes.append("قناة %s ضعيفة مقارنة ببقية القنوات (تغطية %.2f%%)." % (CHANNEL_NAMES[key], 100.0 * channels[key]["cov"]))
        for key in faint:
            notes.append("كثافة %s منخفضة (%.0f%%) — احتمال ضعف تدفق الحبر." % (CHANNEL_NAMES[key], 100.0 * channels[key]["density"] / 255.0))
        if missing:
            recs.append("توجد قناة مفقودة تقريباً — نفّذ تنظيفاً عميقاً (شحن الحبر) ثم اطبع ورقة الاختبار مجدداً.")
        elif weak or faint:
            recs.append("نفّذ تنظيف رأس الطباعة (قوي أو عميق) ثم أعد الاختبار.")
        if len(missing) + len(weak) + len(faint) == 0:
            notes.append("جميع قنوات CMYK ظاهرة بكثافة سليمة.")

    total_v = sum(channels[k]["v_defects"] for k in active)
    total_h = sum(channels[k]["h_defects"] for k in active)
    if total_v:
        score -= min(30, 7 + 3 * total_v)
        bad = [CHANNEL_NAMES[k] for k in active if channels[k]["v_defects"]]
        notes.append("خطوط بيضاء عمودية متقطعة داخل المناطق الصلبة (فوهات مفقودة محتملة): %d — في %s." % (total_v, "، ".join(bad)))
        recs.append("كرّر تنظيف الرأس؛ إن بقيت الخطوط نفسها في المواضع نفسها فقد تكون فوهات مسدودة انسداداً مزمناً.")
    if total_h:
        score -= min(30, 8 + 4 * total_h)
        notes.append("انقطاعات أفقية رفيعة داخل الأشرطة الصلبة (تشويش تغذية/تردد): %d." % total_h)
        recs.append("نفّذ تنظيفاً قوياً وأعد اختبار المحاذاة.")

    if sharp < 18:
        score -= 12
        notes.append("حدة الصورة منخفضة (مؤشر الحدة %.1f) — احتمال تمويه أو انحراف في المحاذاة." % sharp)
        recs.append("نفّذ محاذاة رأس الطباعة وتأكد من ثبات الورقة على الزجاج.")
    elif sharp < 26:
        score -= 4
        notes.append("الحدة متوسطة (مؤشر %.1f) — راجع المحاذاة إن ظهرت حواف مزدوجة في النص." % sharp)

    if dpi_est < 180:
        notes.append("دقة المسح منخفضة (~%d dpi)؛ لنتائج أدق امسح بدقة 300 dpi." % int(round(dpi_est)))

    if not mono and any(channels[k]["cov"] < 0.30 * median_cov for k in active) and median_cov > 0.01:
        score = min(score, 45)
    score = max(0, min(100, score))
    rep["score"] = score
    if score >= 85:
        rep["verdict"] = "ممتاز — الطباعة والفوهات بحالة جيدة"
    elif score >= 70:
        rep["verdict"] = "جيد — توجد ملاحظات طفيفة"
    elif score >= 50:
        rep["verdict"] = "يحتاج تنظيف — نفّذ تنظيف رأس الطباعة (عادي)"
    elif score >= 30:
        rep["verdict"] = "يحتاج تنظيف قوي — ثم أعد اختبار الطباعة"
    else:
        rep["verdict"] = "حالة سيئة — فوهات مسدودة/قناة مفقودة: تنظيف عميق ثم فحص الفوهات"
    if score < 85 and not recs:
        recs.append("أعد طباعة ورقة الاختبار ثم كرر المسح لمقارنة النتيجة.")
    return rep


def format_report_ar(rep: dict, model_name: str = "", serial: str = "") -> tuple:
    """Returns (full_report_text, short_summary_lines)."""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = []
    lines.append("=" * 52)
    lines.append(" تقرير حالة الطباعة — EpsonPrinter")
    lines.append("=" * 52)
    lines.append("التاريخ          : %s" % now)
    if model_name:
        lines.append("الطراز           : %s" % model_name)
    if serial:
        lines.append("الرقم التسلسلي   : %s" % serial)
    lines.append("الصورة           : %s" % rep.get("image", ""))
    lines.append("الأبعاد          : %dx%d  (~%d dpi)" % (rep.get("width", 0), rep.get("height", 0), rep.get("dpi", 0)))
    lines.append("النمط            : %s" % ("أبيض وأسود (K فقط)" if rep.get("mono") else "ملون (CMYK)"))
    lines.append("-" * 52)
    lines.append("النتيجة العامة   : %d / 100" % rep.get("score", 0))
    lines.append("التقييم          : %s" % rep.get("verdict", "—"))
    if rep.get("sharpness") is not None:
        lines.append("مؤشر الحدة       : %.1f" % rep.get("sharpness", 0.0))
    lines.append("-" * 52)
    lines.append("تفاصيل القنوات:")
    active_ch = ["K"] if rep.get("mono") else ["K", "C", "M", "Y"]
    for key in active_ch:
        ch = rep.get("channels", {}).get(key)
        if not ch:
            continue
        lines.append("  %-16s تغطية %5.2f%% | كثافة %3.0f%% | خطوط عمودية %d | انقطاعات أفقية %d"
                     % (CHANNEL_NAMES[key], 100.0 * ch["cov"], 100.0 * ch["density"] / 255.0,
                        ch["v_defects"], ch["h_defects"]))
    if rep.get("notes"):
        lines.append("-" * 52)
        lines.append("ملاحظات:")
        for n in rep["notes"]:
            lines.append("  - " + n)
    if rep.get("recommendations"):
        lines.append("-" * 52)
        lines.append("التوصيات:")
        for r in rep["recommendations"]:
            lines.append("  - " + r)
    lines.append("=" * 52)
    summary = ["النتيجة: %d/100 — %s" % (rep.get("score", 0), rep.get("verdict", "—"))]
    for n in (rep.get("notes") or [])[:4]:
        summary.append("- " + n)
    for r in (rep.get("recommendations") or [])[:3]:
        summary.append("• " + r)
    return "\n".join(lines), "\n".join(summary)


def write_report(reports_dir: str, text: str) -> str:
    os.makedirs(reports_dir, exist_ok=True)
    path = os.path.join(reports_dir, "report-%s.txt" % time.strftime("%Y%m%d-%H%M%S"))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    return path
