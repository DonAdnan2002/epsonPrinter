#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
برنامج صيانة طابعات Epson على مستوى الفيرموير (متعدد الطرازات).

واجهة رسومية عربية + سطر أوامر. يتصل بالطابعة عبر USB مباشرة (جلسة
IEEE 1284.4 ثم أوامر EPSON-CTRL الأصلية) لأداء:
  - كشف الطراز تلقائياً من تعريف USB أو اختياره من قاعدة بيانات EWR (1466 طرازاً)
  - فحص الفوهات (Nozzle Check)
  - تنظيف رأس الطباعة بمستويات الفيرموير: خفيف / عادي / قوي / شديد
  - التنظيف العميق (شحن الحبر / Power Clean)
  - قراءة حالة الطابعة ومستويات الحبر وصندوق الصيانة
  - قراءة عدّادات وسادة الحبر (Main / Platen Pad Counter)
  - تصفير عدّادات الوسادة (Reset Pad): قراءة أولية، بوابات أمان، نسخة
    احتياطية، كتابة EEPROM مؤكدة، خطوة إغلاق، وتحقق بإعادة القراءة.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time

import epson_core as core

RESOURCE_DIR = getattr(core, "_RESOURCE_DIR", core.BASE_DIR)
SCANS_DIR = os.path.join(core.BASE_DIR, "scans")
REPORTS_DIR = os.path.join(core.BASE_DIR, "reports")

CREDITS = "برمجة وتصميم: رئيس مهندسين عدنان سلطان - 07740851231"

STATE_AR = {
    "ERROR": "خطأ", "SELF PRINTING": "طباعة ذاتية", "BUSY": "مشغولة", "WAITING": "بالانتظار",
    "IDLE": "جاهزة", "PAUSE": "إيقاف مؤقت", "INK DRYING": "تجفيف الحبر", "CLEANING": "تنظيف الرأس",
    "FACTORY SHIPMENT": "وضع شحن المصنع", "MOTOR DRIVE OFF": "المحرك متوقف", "SHUTDOWN": "إيقاف التشغيل",
    "WAIT PAPER INIT": "انتظار تهيئة الورق", "INIT PAPER": "تهيئة الورق", "NOZZLE CHECK": "فحص الفوهات",
    "CHARGING": "شحن الحبر (تنظيف عميق)", "UNKNOWN STATE": "حالة غير معروفة",
}
ERROR_AR = {
    "FATAL": "عطل جسيم", "INTERFACE": "خطأ واجهة", "PAPER JAM": "انحشار ورق", "INK OUT": "نفاد الحبر",
    "PAPER OUT": "لا يوجد ورق", "PAPER SIZE": "مقاس الورق غير مناسب", "PAPER PATH": "مسار الورق",
    "SERVICE REQUEST": "طلب صيانة (عدّاد الوسادة ممتلئ)", "DOUBLE FEED": "تغذية مزدوجة للورق",
    "INK COVER OPEN": "غطاء الحبر مفتوح", "NO MAINTENANCE BOX": "لا يوجد صندوق صيانة",
    "COVER OPEN": "الغطاء مفتوح", "NO TRAY": "لا يوجد درج", "CARD LOADING": "تحميل بطاقة",
    "CD/DVD CONFIG": "إعداد الأقراص", "CARTRIDGE OVERFLOW": "فيض الخرطوشة (الوسادة ممتلئة)",
    "MAINTENANCE BOX COVER OPEN": "غطاء صندوق الصيانة مفتوح", "SCANNER OPEN": "المسح الضوئي مفتوح",
    "UNKNOWN ERROR": "خطأ غير معروف",
}
INKS_AR = {
    "Black": "أسود", "Cyan": "سماوي", "Magenta": "أرجواني", "Yellow": "أصفر",
    "Light Cyan": "سماوي فاتح", "Light Magenta": "أرجواني فاتح", "Dark Yellow": "أصفر غامق",
    "Gray": "رمادي", "Light Black": "أسود فاتح", "Red": "أحمر", "Blue": "أزرق",
    "Gloss Optimizer": "محسّن اللمعان", "Light Gray": "رمادي فاتح", "Orange": "برتقالي",
}
INK_COLORS = {
    "Black": "#222222", "Cyan": "#00a0e9", "Magenta": "#e5007d", "Yellow": "#f2c200",
    "Light Cyan": "#7fd4f5", "Light Magenta": "#f48fb1", "Dark Yellow": "#b58a00",
    "Gray": "#888888", "Light Black": "#555555", "Red": "#d32f2f", "Blue": "#1e5bd6",
    "Gloss Optimizer": "#99aabb", "Light Gray": "#bbbbbb", "Orange": "#f57c00",
}
LEVEL_AR = {"gentle": "خفيف", "normal": "عادي", "medium": "قوي", "strong": "شديد"}
PHASE_AR = {
    "aborted": "أُوقف قبل الإرسال", "not_supported": "غير مدعوم لهذه الطابعة",
    "device_not_found": "الطابعة لم تستجب", "send_failed": "فشل الإرسال",
    "never_started": "لم تبدأ الطابعة العمل", "error": "خطأ من الطابعة",
    "timed_out": "انتهت المهلة", "done": "تم بنجاح", "not_started": "لم يبدأ",
}
RESET_PHASE_AR = {
    "not_started": "لم تبدأ القراءة الأولية",
    "aborted": "أُلغي قبل أي كتابة",
    "device_not_found": "الطابعة لم تستجب وقت الكتابة",
    "write_failed": "فشلت الكتابة",
    "done": "انتهت عملية الكتابة",
    "not_supported": "غير مدعوم لهذا الطراز",
}
CONSUMABLE_AR = {"EMPTY": "فارغ", "MISSING": "غير موجود", "UNKNOWN": "غير معروف", "FAIL": "قراءة فاشلة"}
NOT_ANSWERING_HINT = (
    "إن تكرر عدم الرد: قد تكون الطابعة عالقة في مهمة طباعة سابقة (مثل صفحة فحص الفوهات) "
    "فلا تترك جلسة التحكم تُفتح؛ أكمل المهمة أو ألغِها بزر الإيقاف على الطابعة. "
    "أو أعد تشغيل منفذ USB برمجياً دون إطفاء الطابعة بإضافة الخيار --usb-soft-reset إلى الأمر، "
    "أو أطفئها وأعد تشغيلها ثم أعد المحاولة.")
COUNTER_AR = {
    "Main Pad Counter": "عدّاد الوسادة الرئيسية",
    "Platen Pad Counter": "عدّاد وسادة مسار الورق",
    "Waste Counter": "عدّاد نفايات الحبر",
    "Waste Ink Pad Counter": "عدّاد وسادة نفايات الحبر",
    "Ink Overflow Counter": "عدّاد فيض الحبر",
    "Borderless Printing Counter": "عدّاد الطباعة بدون حدود",
    "Maintenance Box Counter": "عدّاد صندوق الصيانة",
    "Ink System Counter": "عدّاد نظام الحبر",
    "Power Clean Counter": "عدّاد التنظيف العميق",
    "Head Cleaning Counter": "عدّاد تنظيف الرأس",
    "Total Print Page Counter": "عدّاد صفحات الطباعة الكلي",
    "Paper Feed Counter": "عدّاد تغذية الورق",
    "Clean Counter": "عدّاد تنظيف الرأس",
    "Ink Charge Counter": "عدّاد شحن الحبر",
}


def translate_counter(desc: str) -> str:
    return COUNTER_AR.get(desc, desc)


def _ink_text(ink: core.InkReading) -> str:
    name = INKS_AR.get(ink.color_name, ink.color_name)
    if ink.level >= 0:
        return "%s %d%%" % (name, ink.level)
    return "%s: %s" % (name, CONSUMABLE_AR.get(ink.status_text, ink.status_text))


def format_status_lines_ar(st: core.PrinterStatus) -> list:
    if not st.valid:
        return ["لا توجد قراءة صالحة من الطابعة."]
    lines = ["الحالة        : %s (%s)" % (STATE_AR.get(st.state_name, st.state_name), st.state_name)]
    if st.has_error:
        lines.append("خطأ           : %s (%s) [0x%02X]"
                     % (ERROR_AR.get(st.error_name, st.error_name), st.error_name, st.error_code))
    if st.cleaning_seconds > 0:
        lines.append("المدة المتوقعة : ~%d ثانية" % st.cleaning_seconds)
    if st.maintenance_box_text:
        if st.maintenance_box_level >= 0:
            lines.append("صندوق الصيانة : %d%% مساحة حرة" % st.maintenance_box_level)
        else:
            lines.append("صندوق الصيانة : %s" % CONSUMABLE_AR.get(st.maintenance_box_text,
                                                                    st.maintenance_box_text))
    if st.inks:
        lines.append("الحبر         : " + " | ".join(_ink_text(i) for i in st.inks))
    if st.serial:
        lines.append("الرقم التسلسلي: %s" % st.serial)
    return lines


def format_status_ar(st: core.PrinterStatus) -> str:
    return " | ".join(x.strip() for x in format_status_lines_ar(st))


def build_device(args) -> core.EpsonDevice:
    opts = core.ExecOptions(interface_candidate=args.interface or 0)

    def log(m):
        print("    " + m, file=sys.stderr, flush=True)

    return core.EpsonDevice(opts, log if args.verbose else None)


def detect_model(db: core.ModelDatabase, dev: core.EpsonDevice):
    """(model or None, parsed device ID or None, raw device ID)."""
    found_id = ""
    for info in dev.list_interfaces():
        if info.get("device_id"):
            found_id = info["device_id"]
            break
    if not found_id:
        return None, None, ""
    parsed = core.parse_device_id(found_id)
    mdl = parsed.get("model") or ""
    if mdl:
        for name in db.match_names(mdl):
            model = db.get(name)
            if model is not None:
                return model, parsed, found_id
    for field in (parsed.get("description"), mdl):
        if field:
            model = db.find(field)
            if model is not None:
                return model, parsed, found_id
    return None, parsed, found_id


def coverage_text(model: core.PrinterModel) -> str:
    names = []
    for g in model.pad_groups:
        k = g.kind or core.pad_kind_from_description(g.description)
        label = {"main": "الوسادة الرئيسية", "platen": "وسادة مسار الورق"}.get(k)
        if label and label not in names:
            names.append(label)
    if names:
        return "التصفير يعيد إلى الصفر: " + "، و".join(names)
    if model.has_resettable_counters():
        return "التصفير يعيد إلى الصفر عناوين وسادة الحبر المحددة في قاعدة البيانات لهذا الطراز"
    return ""


def print_model_detail(model: core.PrinterModel) -> None:
    print("الطراز: %s%s%s" % (model.name, "  (وضع JIG غير مدعوم)" if model.jig else "",
                              "  (تعارض في قاعدة البيانات)" if model.conflict else ""))
    if model.aliases:
        print("  أسماء بديلة: %s" % ", ".join(model.aliases))
    print("  مفتاح القراءة: %d | مفتاح الكتابة: %d بايت | مفتاح بديل: %s"
          % (model.rkey, len(model.wkey), ("%d بايت" % len(model.wkey1)) if model.wkey1 else "لا يوجد"))
    for g in model.pad_groups:
        print("  مجموعة وسادة: %s (%s) عناوين: %s  تصفير: %s"
              % (g.description or "-", g.kind or "-",
                 " ".join("0x%02X" % a for a in g.addresses),
                 " ".join("0x%02X" % v for v in g.reset_values)))
    for spec in model.all_counters():
        print("  عدّاد: %s  الحد الأقصى: %d  البايتات: %s"
              % (spec.description, spec.max_value,
                 ", ".join("0x%02X(mask 0x%02X, weight %d)" % (p.address, p.mask, p.weight)
                           for p in spec.parts)))
    if model.close_ops:
        print("  خطوة إغلاق: " + ", ".join("0x%04X &= 0x%02X |= 0x%02X"
                                           % (o.address, o.and_mask, o.or_mask) for o in model.close_ops))
    if model.ink_groups:
        print("  تصفير الحبر: %d مجموعة (%s)"
              % (len(model.ink_groups), ", ".join(g.color for g in model.ink_groups)))
    clean = model.cleaning.get("clean", {})
    if clean:
        print("  مستويات التنظيف: " + ", ".join("%s=%s" % (k, v.hex()) for k, v in clean.items()))


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------

def cmd_list(dev: core.EpsonDevice) -> int:
    infos = dev.list_interfaces()
    if not infos:
        print("لم يتم العثور على طابعة Epson موصولة عبر USB (VID_04B8).")
        return 1
    for info in infos:
        mi = "mi_%02d" % info["mi"] if info["mi"] >= 0 else "جهاز غير مركّب"
        print("[%d] %-10s %-10s  PID %s" % (info["index"], info["class"], mi, info["pid"]))
        if info["device_id"]:
            print("      معرف الجهاز: %s" % info["device_id"])
    return 0


def cmd_detect(db: core.ModelDatabase, dev: core.EpsonDevice) -> int:
    infos = dev.list_interfaces()
    if not infos:
        print("لم يتم العثور على واجهة إبسون USB (VID_04B8).")
        return 1
    for info in infos:
        mi = "mi_%02d" % info["mi"] if info["mi"] >= 0 else "غير مركّب"
        print("[%d] %-10s %-10s PID %s" % (info["index"], info["class"], mi, info["pid"]))
        if info["device_id"]:
            parsed = core.parse_device_id(info["device_id"])
            print("      معرف الجهاز: %s" % parsed["raw"])
            if parsed["model"]:
                names = db.match_names(parsed["model"])
                print("      الطراز في التعريف: %s -> %s"
                      % (parsed["model"], (", ".join(names[:5]) if names else "غير موجود في قاعدة البيانات")))
    model, _parsed, _raw = detect_model(db, dev)
    print()
    if model is None:
        print("[!] لم يتم العثور على طراز مطابق في قاعدة البيانات. استخدم --model لتحديده يدوياً.")
        return 1
    print("[✓] الطراز المختار:")
    print_model_detail(model)
    return 0


def cmd_models(db: core.ModelDatabase, filt: str) -> int:
    if filt:
        model = db.find(filt)
        if model is not None:
            print_model_detail(model)
            print()
        matches = [n for n in db.names() if filt.lower() in n.lower()]
        if not matches:
            print("لا توجد أسماء تحتوي '%s'." % filt)
            return 0
        print("الأسماء المطابقة (%d):" % len(matches))
        for n in matches:
            print("  " + n)
        return 0
    names = db.names()
    print("عدد الطرازات في قاعدة البيانات: %d" % len(names))
    for n in names:
        print(n)
    return 0


def cmd_status(dev: core.EpsonDevice) -> int:
    print("[*] الاستعلام من الطابعة عبر جلسة IEEE 1284.4 ...", flush=True)
    snap = dev.read_status()
    if not snap.available:
        print("[!] الطابعة لم تستجب لاستعلام الحالة.")
        print("[i] " + NOT_ANSWERING_HINT)
        return 1
    for line in format_status_lines_ar(snap.status):
        print(line)
    return 0


def cmd_counters(dev: core.EpsonDevice, model: core.PrinterModel) -> int:
    print("[*] قراءة حالة الطابعة وعدّادات الوسادة من الفيرموير ...", flush=True)
    snap = dev.read_state(model) if model.get_read_addresses() else dev.read_status()
    if not snap.available:
        print("[!] الطابعة لم تستجب.")
        print("[i] " + NOT_ANSWERING_HINT)
        return 1
    for line in format_status_lines_ar(snap.status):
        print(line)
    print()
    print("عدّادات الوسادة (%s):" % model.name)
    specs = model.all_counters()
    if not specs:
        print("  لا توجد عدّادات معروفة لهذا الطراز في قاعدة البيانات.")
        if model.has_resettable_counters():
            print("  عناوين التصفير: %s" % " ".join("0x%02X" % a for a in model.all_addresses()))
        return 0
    any_ok = False
    for spec in specs:
        r = spec.evaluate(snap.values)
        name = translate_counter(spec.description)
        if r.complete and r.max_value:
            any_ok = True
            print("  %s : %d من %d  (%.1f%%)" % (name, r.value, r.max_value, r.percent))
        elif r.complete:
            any_ok = True
            print("  %s : %d (بلا حد أقصى)" % (name, r.value))
        else:
            print("  %s : تعذّرت القراءة" % name)
    return 0 if any_ok else 1


def run_maintenance_cli(dev: core.EpsonDevice, model: core.PrinterModel, action: str,
                        level: str = "normal", group: str = "all") -> int:
    out = core.Maintenance(dev, model, log=lambda m: print(m, flush=True)).run(action, level, group)
    print()
    if out.fallback_from:
        print("[i] المسار البديل: %s -> %s" % (out.fallback_from, out.route))
    if out.success:
        print("[✓] النتيجة: %s (%d ثانية)" % (PHASE_AR["done"], out.seconds))
        return 0
    print("[!] النتيجة: %s" % PHASE_AR.get(out.phase, out.phase))
    if out.error:
        print("    " + out.error)
    return 1


def cmd_reset(dev: core.EpsonDevice, model: core.PrinterModel, auto_yes: bool,
              ink: bool = False) -> int:
    title = "تصفير عدّادات الحبر" if ink else "تصفير عدّادات الوسادة (Reset Pad)"
    print("[*] %s للطراز %s" % (title, model.name))
    if ink:
        addrs = model.ink_addresses()
        resets = model.ink_reset_values()
        pairs = [(a, resets[i] if i < len(resets) else 0) for i, a in enumerate(addrs)]
    else:
        pairs = model.writable_reset_pairs()
    print("[i] عمليات الكتابة المزمعة على EEPROM: %d" % len(pairs))
    for addr, value in pairs[:24]:
        print("      0x%04X <- 0x%02X" % (addr, value))
    if len(pairs) > 24:
        print("      ... و %d عملية أخرى" % (len(pairs) - 24))

    def on_blocker(b: core.Blocker) -> bool:
        print()
        print("[!] تحذير: %s" % b.error_name)
        if b.explanation:
            print("    " + b.explanation.replace("\n", "\n    "))
        if auto_yes:
            print("[i] --yes: المتابعة رغم التحذير.")
            return True
        try:
            ans = input("هل تريد المتابعة على أي حال؟ [y/N]: ").strip().lower()
        except EOFError:
            return False
        return ans in ("y", "yes", "نعم")

    def confirm(snap: core.StateSnapshot) -> bool:
        if auto_yes:
            return True
        print()
        print("القيم الحالية للعناوين التي ستُكتب:")
        for addr, value in pairs[:24]:
            old = snap.values.get(addr, -1)
            print("      0x%04X : %s -> 0x%02X" % (addr, ("0x%02X" % old) if old >= 0 else "؟", value))
        if snap.status.valid and snap.status.serial:
            print("الرقم التسلسلي: %s" % snap.status.serial)
        print("سيُكتب مباشرة في ذاكرة الطابعة (EEPROM)، وتُحفظ نسخة احتياطية قبل الكتابة.")
        try:
            ans = input("للتأكيد النهائي اكتب 'نعم' ثم Enter (أي شيء آخر للإلغاء): ").strip()
        except EOFError:
            return False
        return ans in ("نعم", "yes", "y")

    runner = core.ResetRunner(dev, model, log=lambda m: print(m, flush=True),
                              on_blocker=on_blocker, confirm_write=confirm)
    out = runner.reset_ink() if ink else runner.reset()
    print()
    print("[i] الحالة: %s | الكتابات المؤكدة: %d/%d%s"
          % (RESET_PHASE_AR.get(out.phase, out.phase), out.writes_verified, out.writes_total,
             " | استُخدمت الكلمة البديلة" if out.alternate_key_used else ""))
    if out.verification_ran:
        print("[i] التحقق بإعادة القراءة: %s"
              % ("كل القيم مطابقة" if (out.verify_mismatches == 0 and out.verify_unread == 0)
                 else "اختلافات: %d، بلا رد: %d" % (out.verify_mismatches, out.verify_unread)))
    if out.backup_location:
        print("[i] النسخة الاحتياطية: %s" % out.backup_location)
    if out.phase == "done" and out.success:
        print("[✓] تم %s بنجاح." % title)
        return 0
    print("[!] لم يكتمل %s." % title)
    if out.error:
        print("    " + out.error)
    return 1


def cmd_scan(db: core.ModelDatabase, dev: core.EpsonDevice, args) -> int:
    import epson_scan as scanner

    image = args.image
    if image:
        if not os.path.exists(image):
            print("[!] ملف الصورة غير موجود: %s" % image)
            return 1
        print("[*] تحليل الصورة: %s" % image)
    else:
        os.makedirs(SCANS_DIR, exist_ok=True)
        out = os.path.join(SCANS_DIR, "scan-%s.png" % time.strftime("%Y%m%d-%H%M%S"))
        print("[*] البحث عن ماسح ضوئي (WIA) والمسح بدقة %d dpi ..." % args.dpi, flush=True)
        ok, info = scanner.scan_to_file(out, args.scanner, args.dpi,
                                        log=lambda m: print("    " + m, flush=True))
        if not ok:
            print("[!] فشل المسح الضوئي: %s" % info)
            return 1
        image = info
        print("[✓] تم المسح: %s" % image)

    model_name = args.model or ""
    if not model_name:
        try:
            model, _parsed, _raw = detect_model(db, dev)
            if model is not None:
                model_name = model.name
        except Exception:  # noqa: BLE001 - model name is informational only
            pass
    serial = ""
    try:
        snap = dev.read_status()
        if snap.available and snap.status.valid and snap.status.serial:
            serial = snap.status.serial
    except Exception:  # noqa: BLE001
        pass

    try:
        rep = scanner.analyze_image(image)
    except Exception as exc:  # noqa: BLE001
        print("[!] تعذّر تحليل الصورة: %s" % exc)
        return 1
    text, _summary = scanner.format_report_ar(rep, model_name, serial)
    print()
    print(text)
    saved = scanner.write_report(REPORTS_DIR, text)
    print("[i] حُفظ التقرير في: %s" % saved)
    return 0 if rep.get("has_print") else 1


def resolve_model(db: core.ModelDatabase, dev: core.EpsonDevice,
                  name_arg: str) -> core.PrinterModel:
    if name_arg:
        model = db.find(name_arg)
        if model is None:
            print("[!] الطراز '%s' غير موجود في قاعدة البيانات. استخدم الأمر models للبحث." % name_arg)
            return None
        print("[i] الطراز: %s" % model.name)
        return model
    model, parsed, _raw = detect_model(db, dev)
    if model is not None:
        print("[i] الطراز المكتشف تلقائياً: %s" % model.name)
        return model
    if parsed and parsed.get("model"):
        print("[!] الطابعة تُعرّف نفسها بـ '%s' لكن الطراز غير موجود في قاعدة البيانات. حدّده بـ --model."
              % parsed["model"])
    else:
        print("[!] لم يُعثر على طابعة إبسون عبر USB. حدّد الطراز بـ --model.")
    return None


# ---------------------------------------------------------------------------
# Tkinter GUI (Arabic, RTL)
# ---------------------------------------------------------------------------

def gui_main(db: core.ModelDatabase, dev: core.EpsonDevice,
             initial_model: core.PrinterModel = None) -> int:
    import queue
    import tkinter as tk
    from tkinter import messagebox, scrolledtext

    root = tk.Tk()
    root.title("صيانة طابعات إبسون — تنظيف الفوهات وتصفير الوسادة على مستوى الفيرموير")
    root.geometry("1080x830")
    root.minsize(960, 720)
    try:
        icon_ico = os.path.join(RESOURCE_DIR, "assets", "app.ico")
        if os.path.exists(icon_ico):
            root.iconbitmap(icon_ico)
    except tk.TclError:
        pass
    try:
        icon_png = os.path.join(RESOURCE_DIR, "assets", "app_icon.png")
        if os.path.exists(icon_png):
            root._icon_image = tk.PhotoImage(file=icon_png)
            root.iconphoto(True, root._icon_image)
    except tk.TclError:
        pass
    try:
        root.tk.call("tk", "scaling", 1.1)
    except tk.TclError:
        pass

    font = ("Segoe UI", 10)
    font_bold = ("Segoe UI", 10, "bold")
    fg = "#1c2b3a"
    muted = "#5b6b7b"
    ok_color = "#0b6b3a"
    err_color = "#a3241c"
    warn_color = "#8a5a00"
    card_bg = "#ffffff"
    root.configure(bg="#eef1f6")

    q = queue.Queue()
    state = {"busy": False, "model": initial_model, "widgets": []}

    # ---- header ------------------------------------------------------------
    header = tk.Frame(root, bg="#17233d")
    header.pack(fill="x")
    hdr_inner = tk.Frame(header, bg="#17233d")
    hdr_inner.pack(fill="x", padx=18, pady=12)

    title_box = tk.Frame(hdr_inner, bg="#17233d")
    title_box.pack(side="right")
    tk.Label(title_box, text="صيانة طابعات إبسون", font=("Segoe UI", 18, "bold"),
             bg="#17233d", fg="#ffffff").pack(anchor="e")
    tk.Label(title_box, text="تنظيف الفوهات وتصفير عدّادات الوسادة مباشرة عبر الفيرموير (USB / IEEE 1284.4)",
             font=("Segoe UI", 9), bg="#17233d", fg="#9fb3cc").pack(anchor="e")

    model_chip = tk.Frame(hdr_inner, bg="#22314f", highlightthickness=1, highlightbackground="#33496f")
    model_chip.pack(side="left", padx=(0, 8))
    tk.Label(model_chip, text="الطراز الحالي", font=("Segoe UI", 8), bg="#22314f", fg="#9fb3cc",
             anchor="e").pack(anchor="e", padx=10, pady=(6, 0))
    lbl_model = tk.Label(model_chip, text="— لم يُحدَّد —", font=("Segoe UI", 12, "bold"),
                         bg="#22314f", fg="#ffffff", anchor="e", width=18)
    lbl_model.pack(anchor="e", padx=10, pady=(0, 6))

    btn_change = tk.Button(hdr_inner, text="تغيير الطراز…", font=font_bold, bg="#2f4a78", fg="#ffffff",
                           activebackground="#3c5d94", activeforeground="#ffffff", relief="flat", bd=0,
                           padx=12, pady=8, cursor="hand2")
    btn_change.pack(side="left", padx=3)
    btn_detect = tk.Button(hdr_inner, text="كشف الطراز تلقائياً", font=font_bold, bg="#2f4a78", fg="#ffffff",
                           activebackground="#3c5d94", activeforeground="#ffffff", relief="flat", bd=0,
                           padx=12, pady=8, cursor="hand2")
    btn_detect.pack(side="left", padx=3)

    # ---- body grid -----------------------------------------------------------
    body = tk.Frame(root, bg="#eef1f6")
    body.pack(fill="both", expand=True, padx=14, pady=10)
    body.columnconfigure(1, weight=1)
    body.rowconfigure(1, weight=1)

    # ===== actions card (left column) ==========================================
    actions = tk.Frame(body, bg=card_bg, highlightthickness=1, highlightbackground="#d9e1ea")
    actions.grid(row=0, column=0, sticky="nsw", padx=(0, 10))
    tk.Label(actions, text="أوامر الصيانة", font=("Segoe UI", 12, "bold"), bg=card_bg, fg="#17233d",
             anchor="e").pack(fill="x", padx=12, pady=(10, 2))

    def register(widget, availability=None, enabled_bg=None, disabled_bg=None):
        state["widgets"].append((widget, availability or (lambda: True), enabled_bg, disabled_bg))
        return widget

    register(btn_change)
    register(btn_detect)

    def style_button(parent, text, command, bg="#ffffff", fg_=fg, hover="#e3ebf3", **kw):
        b = tk.Button(parent, text=text, font=font_bold, bg=bg, fg=fg_, activebackground=hover,
                      activeforeground=fg_, relief="flat", bd=0, padx=8, pady=9, cursor="hand2",
                      highlightthickness=1, highlightbackground="#cfd8e3", command=command, **kw)
        return b

    # group selector
    tk.Label(actions, text="مجموعة الفوهات", font=("Segoe UI", 9), bg=card_bg, fg=muted,
             anchor="e").pack(fill="x", padx=12, pady=(8, 2))
    group_row = tk.Frame(actions, bg=card_bg)
    group_row.pack(fill="x", padx=12, pady=(0, 4))
    group_var = tk.StringVar(value="all")
    for val, label in (("color", "الألوان"), ("black", "الأسود"), ("all", "الكل")):
        rb = tk.Radiobutton(group_row, text=label, value=val, variable=group_var, indicatoron=0,
                            font=font_bold, bg="#eef1f6", fg=fg, selectcolor="#2f4a78",
                            activebackground="#dde5ef", relief="flat", bd=0, padx=10, pady=6,
                            cursor="hand2", command=lambda: refresh_availability())
        rb.pack(side="right", expand=True, fill="x", padx=2)
        register(rb)

    tk.Label(actions, text="تنظيف رأس الطباعة", font=("Segoe UI", 9), bg=card_bg, fg=muted,
             anchor="e").pack(fill="x", padx=12, pady=(8, 2))
    levels_frame = tk.Frame(actions, bg=card_bg)
    levels_frame.pack(fill="x", padx=10, pady=(0, 2))
    for c in range(2):
        levels_frame.columnconfigure(c, weight=1)
    level_info = (("gentle", "خفيف (1)"), ("normal", "عادي (2)"), ("medium", "قوي (3)"), ("strong", "شديد (4)"))
    for idx, (lvl, label) in enumerate(level_info):
        r, c = divmod(idx, 2)
        b = style_button(levels_frame, label, lambda l=lvl: start(lambda: task_maintenance("clean", l)))
        b.grid(row=r, column=c, sticky="nsew", padx=3, pady=3)
        register(b, availability=lambda l=lvl: route_available("clean", l))

    b_power = style_button(actions, "تنظيف عميق — شحن الحبر (يستهلك حبراً كثيراً)",
                           lambda: start(lambda: task_maintenance("power")),
                           bg="#fff4e5", fg_="#7a4a00", hover="#ffe7c7")
    b_power.pack(fill="x", padx=12, pady=(6, 3))
    register(b_power, availability=lambda: route_available("power", "normal"))

    b_nozzle = style_button(actions, "فحص الفوهات (يطبع صفحة تجريبية)",
                            lambda: start(lambda: task_maintenance("nozzle")))
    b_nozzle.pack(fill="x", padx=12, pady=(3, 3))
    register(b_nozzle)

    tk.Label(actions, text="فحص جودة الطباعة (ورقة اختبار ← مسح ضوئي ← تقرير)", font=("Segoe UI", 9),
             bg=card_bg, fg=muted, anchor="e").pack(fill="x", padx=12, pady=(2, 0))
    scan_row = tk.Frame(actions, bg=card_bg)
    scan_row.pack(fill="x", padx=10, pady=(0, 2))
    for c in range(2):
        scan_row.columnconfigure(c, weight=1)
    b_testpage = style_button(scan_row, "فتح ورقة اختبار A4", lambda: start(task_open_test_page))
    b_testpage.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
    register(b_testpage)
    b_scan = style_button(scan_row, "مسح ضوئي + تقرير", lambda: start(task_scan_report),
                          bg="#e8f5ee", fg_="#0b5a32", hover="#d6eedf")
    b_scan.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
    register(b_scan)

    sep = tk.Frame(actions, bg="#e2e8f0", height=1)
    sep.pack(fill="x", padx=12, pady=8)

    tk.Label(actions, text="عدّادات الوسادة (Waste Pads)", font=("Segoe UI", 11, "bold"), bg=card_bg,
             fg="#17233d", anchor="e").pack(fill="x", padx=12, pady=(0, 2))

    b_reset = tk.Button(actions, text="تصفير عدّادات الوسادة (Reset Pad)", font=("Segoe UI", 11, "bold"),
                        bg="#b3261e", fg="#ffffff", activebackground="#8f1d17", activeforeground="#ffffff",
                        relief="flat", bd=0, padx=10, pady=12, cursor="hand2",
                        command=lambda: start(task_reset_waste))
    b_reset.pack(fill="x", padx=12, pady=(4, 3))
    register(b_reset, availability=lambda: model_ready(lambda m: m.has_resettable_counters() and not m.jig))

    b_ink = style_button(actions, "تصفير عدّادات الحبر (Ink Reset)", lambda: start(task_reset_ink))
    b_ink.pack(fill="x", padx=12, pady=(3, 3))
    register(b_ink, availability=lambda: model_ready(lambda m: m.has_ink_reset() and not m.jig))

    b_counters = style_button(actions, "قراءة العدّادات", lambda: start(task_counters))
    b_counters.pack(fill="x", padx=12, pady=(3, 10))
    register(b_counters)

    # ===== status card (right column, top) =====================================
    right = tk.Frame(body, bg="#eef1f6")
    right.grid(row=0, column=1, sticky="nsew")
    right.columnconfigure(0, weight=1)
    right.rowconfigure(1, weight=1)

    status_card = tk.Frame(right, bg=card_bg, highlightthickness=1, highlightbackground="#d9e1ea")
    status_card.grid(row=0, column=0, sticky="new")
    st_head = tk.Frame(status_card, bg=card_bg)
    st_head.pack(fill="x", padx=14, pady=(10, 2))
    tk.Label(st_head, text="حالة الطابعة", font=("Segoe UI", 12, "bold"), bg=card_bg, fg="#17233d",
             anchor="e").pack(side="right")
    b_refresh = tk.Button(st_head, text="تحديث الحالة", font=font_bold, bg="#eef1f6", fg="#1c2b3a",
                          activebackground="#dde5ef", relief="flat", bd=0, padx=12, pady=5,
                          cursor="hand2", command=lambda: start(task_refresh))
    b_refresh.pack(side="left")
    register(b_refresh)

    state_row = tk.Frame(status_card, bg=card_bg)
    state_row.pack(fill="x", padx=14, pady=(2, 0))
    lbl_state = tk.Label(state_row, text="—", font=("Segoe UI", 18, "bold"), bg=card_bg, fg=fg, anchor="e")
    lbl_state.pack(side="right")
    lbl_badge = tk.Label(state_row, text="", font=("Segoe UI", 9), bg=card_bg, fg=muted, anchor="e")
    lbl_badge.pack(side="right", padx=(10, 0))

    lbl_details = tk.Label(status_card, text="اضغط «تحديث الحالة» للاستعلام من الطابعة.", font=font,
                           bg=card_bg, fg="#33475b", anchor="e", justify="right")
    lbl_details.pack(fill="x", padx=14, pady=(2, 2))

    inks_frame = tk.Frame(status_card, bg=card_bg)
    inks_frame.pack(fill="x", padx=10, pady=(2, 10))

    # ===== counters card (right column, bottom) ================================
    counters_card = tk.Frame(right, bg=card_bg, highlightthickness=1, highlightbackground="#d9e1ea")
    counters_card.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
    cnt_head = tk.Frame(counters_card, bg=card_bg)
    cnt_head.pack(fill="x", padx=14, pady=(10, 0))
    tk.Label(cnt_head, text="عدّادات الوسادة (Waste Counters)", font=("Segoe UI", 12, "bold"),
             bg=card_bg, fg="#17233d", anchor="e").pack(side="right")
    lbl_counters_note = tk.Label(counters_card, text="", font=("Segoe UI", 9), bg=card_bg, fg=muted,
                                 anchor="e", justify="right")
    lbl_counters_note.pack(fill="x", padx=14, pady=(0, 2))
    counters_body = tk.Frame(counters_card, bg=card_bg)
    counters_body.pack(fill="both", expand=True, padx=2, pady=(2, 8))
    tk.Label(counters_body, text="لا توجد قراءة بعد — اضغط «تحديث الحالة» أو «قراءة العدّادات».",
             font=font, bg=card_bg, fg=muted, anchor="e").pack(fill="x", padx=12, pady=8)

    # ===== log card (row 1, spans both columns) ================================
    log_card = tk.Frame(body, bg=card_bg, highlightthickness=1, highlightbackground="#d9e1ea")
    log_card.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(10, 0))
    tk.Label(log_card, text="سجل العمليات", font=("Segoe UI", 11, "bold"), bg=card_bg, fg="#17233d",
             anchor="e").pack(fill="x", padx=12, pady=(8, 2))
    log_box = scrolledtext.ScrolledText(log_card, height=9, font=("Segoe UI", 10), bg="#ffffff", fg=fg,
                                        relief="flat", bd=0, state="disabled")
    log_box.pack(fill="both", expand=True, padx=10, pady=(0, 8))
    log_box.tag_configure("rtl", justify="right")
    log_box.tag_configure("ok", justify="right", foreground=ok_color)
    log_box.tag_configure("err", justify="right", foreground=err_color)
    log_box.tag_configure("head", justify="right", font=font_bold)

    tk.Label(root, text="تنبيه: لا تفصل كابل USB ولا تغلق البرنامج أثناء التنظيف أو التصفير. "
                        "تنظيف الرأس لا يحتاج ورقاً، أما فحص الفوهات فيحتاج ورقة عادية.",
             font=("Segoe UI", 9), bg="#eef1f6", fg=muted).pack(pady=(0, 2))
    tk.Label(root, text=CREDITS, font=("Segoe UI", 9, "bold"), bg="#eef1f6", fg="#44566a").pack(pady=(0, 8))

    # ---- a simple flat progress bar -------------------------------------------

    class Bar(tk.Canvas):
        def __init__(self, parent, **kw):
            super().__init__(parent, height=14, bg="#e6ebf2", highlightthickness=0, **kw)
            self._pct = None
            self.bind("<Configure>", lambda e: self._draw())

        def set(self, pct):
            self._pct = pct
            self._draw()

        def _draw(self):
            self.delete("all")
            w = self.winfo_width()
            h = self.winfo_height()
            if w <= 2:
                return
            self.create_rectangle(0, 0, w, h, fill="#e6ebf2", outline="")
            if self._pct is None:
                return
            color = "#2e9e5b" if self._pct < 75 else ("#e09a1a" if self._pct < 100 else "#c62828")
            frac = max(0.0, min(100.0, self._pct)) / 100.0
            if frac > 0:
                self.create_rectangle(0, 0, max(3, int(w * frac)), h, fill=color, outline="")

    # ---- worker plumbing ------------------------------------------------------

    def emit(kind, payload=None):
        q.put((kind, payload))

    def log(text):
        emit("log", text)

    def show_status(st):
        emit("status", st)

    def ui_sync(fn):
        """Runs fn on the Tk main thread from a worker and waits for it."""
        done = threading.Event()
        box = {}

        def run():
            try:
                box["r"] = fn()
            except Exception as exc:  # noqa: BLE001
                box["e"] = exc
            finally:
                done.set()

        root.after(0, run)
        done.wait()
        if "e" in box:
            raise box["e"]
        return box.get("r")

    def append_log(text: str):
        tag = "rtl"
        if text.startswith("[✓]") or text.startswith("[SUCCESS]"):
            tag = "ok"
        elif text.startswith("[!]") or text.startswith("[FATAL]") or text.startswith("[ERROR]"):
            tag = "err"
        elif text.startswith("\n") or text.endswith(":") or text.endswith("..."):
            tag = "head"
        log_box.configure(state="normal")
        log_box.insert("end", text + "\n", tag)
        log_box.see("end")
        log_box.configure(state="disabled")

    def model_ready(pred) -> bool:
        m = state["model"]
        return m is not None and not m.jig and bool(pred(m))

    def route_available(action: str, level: str) -> bool:
        m = state["model"]
        if m is None or m.jig:
            return False
        return bool(core.Maintenance(dev, m).route_for(action, level, group_var.get())[0])

    def refresh_availability():
        busy = state["busy"]
        for widget, avail, _bg, _dbg in state["widgets"]:
            ok = (not busy) and avail()
            try:
                widget.configure(state="normal" if ok else "disabled", cursor="hand2" if ok else "")
            except tk.TclError:
                pass

    # ---- status / counters rendering ------------------------------------------

    def render_status(st):
        if st is None or not st.valid:
            lbl_state.configure(text="لا توجد قراءة صالحة", fg=err_color)
            lbl_badge.configure(text="")
            lbl_details.configure(text="الطابعة لم تُجب على استعلام الحالة.")
            for w in inks_frame.winfo_children():
                w.destroy()
            return
        color = err_color if st.has_error else (ok_color if st.is_idle else warn_color)
        lbl_state.configure(text=STATE_AR.get(st.state_name, st.state_name), fg=color)
        lbl_badge.configure(text=st.state_name, fg=color)
        parts = []
        if st.has_error:
            parts.append("خطأ: %s (0x%02X)" % (ERROR_AR.get(st.error_name, st.error_name), st.error_code))
        if st.cleaning_seconds > 0:
            parts.append("المدة المتوقعة: ~%d ثانية" % st.cleaning_seconds)
        if st.maintenance_box_text:
            if st.maintenance_box_level >= 0:
                parts.append("صندوق الصيانة: %d%% مساحة حرة" % st.maintenance_box_level)
            else:
                parts.append("صندوق الصيانة: %s"
                             % CONSUMABLE_AR.get(st.maintenance_box_text, st.maintenance_box_text))
        if st.serial:
            parts.append("الرقم التسلسلي: %s" % st.serial)
        if st.truncated:
            parts.append("تقرير الحالة غير مكتمل")
        lbl_details.configure(text="   |   ".join(parts) if parts else "لا ملاحظات إضافية.")

        for w in inks_frame.winfo_children():
            w.destroy()
        for ink in st.inks[:8]:
            cell = tk.Frame(inks_frame, bg=card_bg)
            cell.pack(side="right", padx=6, pady=2)
            dot = tk.Canvas(cell, width=14, height=14, bg=card_bg, highlightthickness=0)
            dot.pack(side="right", padx=(0, 4))
            dot.create_oval(2, 2, 12, 12, fill=INK_COLORS.get(ink.color_name, "#607080"), outline="")
            if ink.level >= 0:
                txt = "%s %d%%" % (INKS_AR.get(ink.color_name, ink.color_name), ink.level)
            else:
                txt = "%s: %s" % (INKS_AR.get(ink.color_name, ink.color_name),
                                  CONSUMABLE_AR.get(ink.status_text, ink.status_text))
            tk.Label(cell, text=txt, font=font, bg=card_bg, fg="#33475b").pack(side="right")

    def render_counters(model: core.PrinterModel, values: dict):
        for w in counters_body.winfo_children():
            w.destroy()
        lbl_counters_note.configure(text=coverage_text(model))
        specs = model.all_counters()
        if not specs:
            text = "لا توجد عدّادات وسادة معروفة لهذا الطراز في قاعدة البيانات."
            if model.has_resettable_counters():
                text += " مع ذلك يعمل التصفير على عناوين محددة في تعريفه."
            tk.Label(counters_body, text=text, font=font, bg=card_bg, fg=muted,
                     anchor="e", justify="right").pack(fill="x", padx=12, pady=8)
            return
        for spec in specs:
            r = spec.evaluate(values)
            row = tk.Frame(counters_body, bg=card_bg)
            row.pack(fill="x", padx=12, pady=(6, 2))
            tk.Label(row, text=translate_counter(spec.description), font=font_bold, bg=card_bg,
                     fg="#1c2b3a", anchor="e").pack(side="right")
            if r.complete and r.max_value:
                tk.Label(row, text="%.1f%%  (%d / %d)" % (r.percent, r.value, r.max_value),
                         font=font, bg=card_bg, fg="#33475b", anchor="w").pack(side="left")
            elif r.complete:
                tk.Label(row, text="القيمة: %d (بلا حد أقصى)" % r.value, font=font, bg=card_bg,
                         fg="#33475b", anchor="w").pack(side="left")
            else:
                tk.Label(row, text="تعذّرت القراءة", font=font, bg=card_bg, fg=err_color,
                         anchor="w").pack(side="left")
            bar = Bar(counters_body)
            bar.pack(fill="x", padx=12, pady=(0, 6))
            bar.set(r.percent if (r.complete and r.max_value) else None)

    # ---- dialogs (run on the main thread) ---------------------------------------

    def pick_model_dialog():
        top = tk.Toplevel(root)
        top.title("اختيار طراز الطابعة")
        top.configure(bg="#f4f6f8")
        top.geometry("600x660")
        top.transient(root)
        top.grab_set()
        result = {"name": None}
        names = db.names()

        tk.Label(top, text="ابحث عن الطراز أو اكتب رقمه (مثال: L3150 أو ET-2800 أو XP-4100)",
                 font=font, bg="#f4f6f8", fg="#33475b", anchor="e", justify="right").pack(fill="x", padx=12, pady=(12, 4))
        entry = tk.Entry(top, font=("Segoe UI", 12), justify="left", relief="solid", bd=1)
        entry.pack(fill="x", padx=12)
        count_lbl = tk.Label(top, text="", font=("Segoe UI", 9), bg="#f4f6f8", fg=muted, anchor="e")
        count_lbl.pack(fill="x", padx=12, pady=(6, 0))
        info = tk.Label(top, text="", font=("Segoe UI", 9), bg="#f4f6f8", fg="#33475b", anchor="e",
                        justify="right", wraplength=560)
        info.pack(fill="x", padx=12, pady=(2, 4))

        mid = tk.Frame(top, bg="#f4f6f8")
        mid.pack(fill="both", expand=True, padx=12, pady=4)
        sb = tk.Scrollbar(mid)
        sb.pack(side="left", fill="y")
        lb = tk.Listbox(mid, font=("Segoe UI", 11), yscrollcommand=sb.set, activestyle="none",
                        selectmode="browse", exportselection=False, bg="#ffffff", fg="#1c2b3a",
                        selectbackground="#2f5d9e", selectforeground="#ffffff", relief="solid", bd=1)
        lb.pack(side="right", fill="both", expand=True)
        sb.config(command=lb.yview)

        shown = []

        def show_info(*_):
            sel = lb.curselection()
            if not sel:
                info.configure(text="")
                return
            m = db.get(shown[sel[0]])
            if m is None:
                return
            bits = []
            if m.jig:
                bits.append("وضع JIG (التصفير غير مدعوم)")
            if m.conflict:
                bits.append("تعارض في قاعدة البيانات")
            bits.append("عناوين تصفير: %d" % len(m.writable_reset_pairs()))
            bits.append("عدّادات: %d" % len(m.all_counters()))
            bits.append("تصفير حبر: %s" % ("نعم" if m.has_ink_reset() else "لا"))
            lv = [k for k, v in m.cleaning.get("clean", {}).items() if len(v) == 1 and v[0] != 0xFF]
            bits.append("مستويات تنظيف: %s" % (", ".join(LEVEL_AR.get(k, k) for k in lv) if lv else "عادي فقط"))
            info.configure(text=" | ".join(bits))

        def refilter(*_):
            text = entry.get().strip().lower()
            norm = core.normalize_model_name(text) if text else ""
            shown.clear()
            for n in names:
                if not text:
                    shown.append(n)
                    continue
                m = db.get(n)
                if (text in n.lower()
                        or (m is not None and any(text in a.lower() for a in m.aliases))
                        or (norm and norm in core.normalize_model_name(n))):
                    shown.append(n)
            lb.delete(0, "end")
            for n in shown:
                lb.insert("end", n)
            count_lbl.configure(text="النتائج: %d" % len(shown))
            if shown:
                lb.selection_set(0)
                lb.activate(0)
            show_info()

        def accept(*_):
            sel = lb.curselection()
            if not sel:
                return
            result["name"] = shown[sel[0]]
            top.destroy()

        entry.bind("<KeyRelease>", refilter)
        entry.bind("<Return>", accept)
        lb.bind("<<ListboxSelect>>", show_info)
        lb.bind("<Return>", accept)
        lb.bind("<Double-Button-1>", accept)
        top.bind("<Escape>", lambda e: top.destroy())

        btns = tk.Frame(top, bg="#f4f6f8")
        btns.pack(fill="x", padx=12, pady=10)
        tk.Button(btns, text="اختيار", font=font_bold, bg="#2f4a78", fg="#ffffff",
                  activebackground="#3c5d94", activeforeground="#ffffff", relief="flat", bd=0,
                  padx=18, pady=9, cursor="hand2", command=accept).pack(side="left")
        tk.Button(btns, text="إلغاء", font=font, bg="#e8edf3", fg=fg, activebackground="#d7dee8",
                  relief="flat", bd=0, padx=18, pady=9, cursor="hand2",
                  command=top.destroy).pack(side="right")

        refilter()
        entry.focus_set()
        top.wait_window()
        return result["name"]

    def confirm_reset_dialog(model: core.PrinterModel, snap: core.StateSnapshot, kind: str) -> bool:
        top = tk.Toplevel(root)
        top.title("تأكيد تصفير العدّادات")
        top.configure(bg="#ffffff")
        top.geometry("620x580")
        top.transient(root)
        top.grab_set()
        result = {"ok": False}

        heading = ("تأكيد تصفير عدّادات الوسادة (Reset Pad)" if kind == "waste"
                   else "تأكيد تصفير عدّادات الحبر (Ink Reset)")
        tk.Label(top, text=heading, font=("Segoe UI", 14, "bold"), bg="#ffffff", fg="#a3241c",
                 anchor="e").pack(fill="x", padx=16, pady=(14, 4))
        serial = snap.status.serial if (snap is not None and snap.status.valid) else ""
        sub = "الطراز: %s" % model.name + (("    |    الرقم التسلسلي: %s" % serial) if serial else "")
        tk.Label(top, text=sub, font=font, bg="#ffffff", fg="#33475b", anchor="e").pack(fill="x", padx=16)

        if kind == "waste":
            pairs = model.writable_reset_pairs()
            counters = model.all_counters()
        else:
            addrs = model.ink_addresses()
            resets = model.ink_reset_values()
            pairs = [(a, resets[i] if i < len(resets) else 0) for i, a in enumerate(addrs)]
            counters = []

        tk.Label(top, text="الكتابات المزمعة في ذاكرة EEPROM (العنوان: القيمة الحالية -> الجديدة):",
                 font=font_bold, bg="#ffffff", fg="#1c2b3a", anchor="e").pack(fill="x", padx=16, pady=(12, 2))
        lines = []
        for addr, value in pairs[:40]:
            old = snap.values.get(addr, -1) if snap is not None else -1
            old_txt = ("0x%02X" % old) if old >= 0 else "??"
            lines.append("0x%04X    %s  ->  0x%02X" % (addr, old_txt, value))
        if len(pairs) > 40:
            lines.append("... and %d more" % (len(pairs) - 40))
        tbl = tk.Text(top, height=min(12, max(3, len(lines))), font=("Consolas", 10), bg="#f4f6f8",
                      fg="#1c2b3a", relief="solid", bd=1)
        tbl.insert("1.0", "\n".join(lines))
        tbl.configure(state="disabled")
        tbl.pack(fill="x", padx=16)

        if counters:
            txt = []
            for spec in counters:
                r = spec.evaluate(snap.values if snap is not None else {})
                if r.complete and r.max_value:
                    txt.append("%s: %d من %d (%.1f%%)"
                               % (translate_counter(spec.description), r.value, r.max_value, r.percent))
            if txt:
                tk.Label(top, text="العدّادات الآن:\n" + "\n".join(txt), font=font, bg="#ffffff",
                         fg="#33475b", anchor="e", justify="right").pack(fill="x", padx=16, pady=(10, 0))

        warn = ("سيُكتب مباشرة في ذاكرة الطابعة (EEPROM) ولا يمكن التراجع من البرنامج. "
                "تُحفظ نسخة احتياطية من القيم الحالية في مجلد backups قبل الكتابة، وتُعاد قراءة القيم للتحقق. "
                "لا تفصل كابل USB أثناء العملية.")
        tk.Label(top, text=warn, font=("Segoe UI", 9), bg="#fff4e5", fg="#7a4a00", anchor="e",
                 justify="right", wraplength=580, padx=10, pady=8).pack(fill="x", padx=16, pady=(12, 8))

        btns = tk.Frame(top, bg="#ffffff")
        btns.pack(fill="x", padx=16, pady=(4, 14))

        def ok(*_):
            result["ok"] = True
            top.destroy()

        tk.Button(btns, text="نعم، صفّر الآن", font=("Segoe UI", 11, "bold"), bg="#b3261e", fg="#ffffff",
                  activebackground="#8f1d17", activeforeground="#ffffff", relief="flat", bd=0,
                  padx=18, pady=10, cursor="hand2", command=ok).pack(side="left")
        tk.Button(btns, text="إلغاء", font=("Segoe UI", 11), bg="#e8edf3", fg=fg,
                  activebackground="#d7dee8", relief="flat", bd=0, padx=18, pady=10, cursor="hand2",
                  command=top.destroy).pack(side="right")
        top.bind("<Escape>", lambda e: top.destroy())
        top.wait_window()
        return result["ok"]

    def ask_blocker_dialog(blocker: core.Blocker) -> bool:
        top = tk.Toplevel(root)
        top.title("تحذير قبل الكتابة")
        top.configure(bg="#ffffff")
        top.geometry("560x320")
        top.transient(root)
        top.grab_set()
        result = {"ok": False}
        tk.Label(top, text="توقف: %s" % blocker.error_name, font=("Segoe UI", 13, "bold"),
                 bg="#ffffff", fg="#a3241c", anchor="e").pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(top, text=blocker.explanation or "الطابعة في حالة لا يُنصح بالكتابة فيها الآن.",
                 font=font, bg="#ffffff", fg="#1c2b3a", anchor="e", justify="right",
                 wraplength=520).pack(fill="x", padx=16)
        tk.Label(top, text="إن تابعت رغم التحذير فقد ترفض الطابعة الكتابة أو تُطبَّق بشكل غير متوقع.",
                 font=("Segoe UI", 9), bg="#ffffff", fg=muted, anchor="e", justify="right",
                 wraplength=520).pack(fill="x", padx=16, pady=(10, 0))
        btns = tk.Frame(top, bg="#ffffff")
        btns.pack(fill="x", padx=16, pady=14)

        def ok():
            result["ok"] = True
            top.destroy()

        tk.Button(btns, text="متابعة على أي حال", font=font, bg="#fff4e5", fg="#7a4a00",
                  activebackground="#ffe7c7", relief="flat", bd=0, padx=14, pady=9,
                  cursor="hand2", command=ok).pack(side="left")
        tk.Button(btns, text="إلغاء (موصى به)", font=font_bold, bg="#17233d", fg="#ffffff",
                  activebackground="#24365a", activeforeground="#ffffff", relief="flat", bd=0,
                  padx=14, pady=9, cursor="hand2", command=top.destroy).pack(side="right")
        top.bind("<Escape>", lambda e: top.destroy())
        top.wait_window()
        return result["ok"]

    # ---- tasks (worker thread) --------------------------------------------------

    def task_refresh():
        model = state["model"]
        log("[*] قراءة حالة الطابعة من الفيرموير...")
        if model is not None and model.get_read_addresses():
            snap = dev.read_state(model)
        else:
            snap = dev.read_status()
        if not snap.available:
            log("[!] الطابعة لم تستجب لاستعلام الحالة.")
            log("[i] " + NOT_ANSWERING_HINT)
            emit("status", None)
            return False
        show_status(snap.status)
        for line in format_status_lines_ar(snap.status)[1:]:
            log(line)
        if model is not None:
            emit("counters", (model, snap.values))
        log("[✓] تم تحديث الحالة.")
        return True

    def task_counters():
        model = state["model"]
        if model is None:
            log("[!] اختر الطراز أولًا (تغيير الطراز… أو كشف الطراز تلقائياً).")
            return False
        log("[*] قراءة عدّادات الوسادة للطراز %s..." % model.name)
        snap = dev.read_state(model)
        if not snap.available:
            log("[!] الطابعة لم تستجب.")
            log("[i] " + NOT_ANSWERING_HINT)
            return False
        show_status(snap.status)
        emit("counters", (model, snap.values))
        specs = model.all_counters()
        if not specs:
            log("  لا توجد عدّادات معروفة لهذا الطراز في قاعدة البيانات.")
        for spec in specs:
            r = spec.evaluate(snap.values)
            name = translate_counter(spec.description)
            if r.complete and r.max_value:
                log("  %s: %d من %d (%.1f%%)" % (name, r.value, r.max_value, r.percent))
            elif r.complete:
                log("  %s: %d (بلا حد أقصى)" % (name, r.value))
            else:
                log("  %s: تعذّرت القراءة" % name)
        log("[✓] تمت قراءة العدّادات.")
        return True

    def task_detect():
        log("[*] كشف الطراز من تعريف USB ...")
        model, parsed, _raw = detect_model(db, dev)
        if model is None:
            if parsed and parsed.get("model"):
                log("[!] الطابعة تُعرّف نفسها بـ '%s' لكن الطراز غير موجود في قاعدة البيانات. اختر الطراز يدوياً."
                    % parsed["model"])
            else:
                log("[!] لم يُعثر على طابعة إبسون متصلة عبر USB. وصّلها ثم أعد المحاولة أو اختر الطراز يدوياً.")
            return False
        if parsed:
            log("[i] تعريف الجهاز: %s" % parsed["raw"])
        ui_sync(lambda: apply_model(model))
        log("[✓] الطراز المكتشف: %s" % model.name)
        task_refresh()
        return True

    def task_startup():
        if state["model"] is not None:
            log("[i] الطراز المحدد: %s" % state["model"].name)
            task_refresh()
            return True
        log("[*] البحث عن طابعة إبسون عبر USB ...")
        model, parsed, _raw = detect_model(db, dev)
        if model is None:
            no_model_text = None
            if parsed and parsed.get("model"):
                no_model_text = ("تعرّفت الطابعة على نفسها بـ '%s' لكن هذا الطراز غير موجود في قاعدة البيانات."
                                 % parsed["model"])
            else:
                no_model_text = "لم يُعثر على طابعة. وصّلها عبر USB ثم اضغط «كشف الطراز تلقائياً» أو اختر الطراز يدوياً."
            log("[!] " + no_model_text)
            emit("no_model", no_model_text)
            return False
        if parsed:
            log("[i] تعريف الجهاز: %s" % parsed["raw"])
        ui_sync(lambda: apply_model(model))
        log("[✓] الطراز المكتشف: %s" % model.name)
        task_refresh()
        return True

    def task_maintenance(action: str, level: str = "normal", group: str = None):
        model = state["model"]
        if model is None:
            log("[!] اختر الطراز أولًا.")
            return False
        grp = group if group is not None else group_var.get()
        m = core.Maintenance(dev, model, log=log, on_status=show_status,
                             on_progress=lambda st, secs: show_status(st))
        out = m.run(action, level, grp)
        log("")
        if out.success:
            log("[✓] النتيجة: %s (%d ثانية)" % (PHASE_AR["done"], out.seconds))
            snap = dev.read_state(model) if model.get_read_addresses() else dev.read_status()
            if snap.available:
                show_status(snap.status)
                if model.all_counters():
                    emit("counters", (model, snap.values))
        else:
            log("[!] النتيجة: %s" % PHASE_AR.get(out.phase, out.phase))
            if out.error:
                log("    " + out.error)
        return out.success

    def task_reset(kind: str):
        model = state["model"]
        if model is None:
            log("[!] اختر الطراز أولًا.")
            return False

        def on_blocker(b: core.Blocker) -> bool:
            return bool(ui_sync(lambda: ask_blocker_dialog(b)))

        def confirm(snap: core.StateSnapshot) -> bool:
            return bool(ui_sync(lambda: confirm_reset_dialog(model, snap, kind)))

        def on_pre(snap: core.StateSnapshot):
            if snap.status.valid:
                show_status(snap.status)

        def on_ver(snap: core.StateSnapshot):
            if snap.status.valid:
                show_status(snap.status)
            if model.all_counters():
                emit("counters", (model, snap.values))

        runner = core.ResetRunner(dev, model, log=log, on_blocker=on_blocker, confirm_write=confirm,
                                  on_preflight=on_pre, on_verify=on_ver)
        log("")
        log("[*] بدء %s للطراز %s..."
            % ("تصفير عدّادات الوسادة" if kind == "waste" else "تصفير عدّادات الحبر", model.name))
        out = runner.reset() if kind == "waste" else runner.reset_ink()
        emit("reset_done", out)
        return out.success

    def task_open_test_page():
        import epson_scan as scanner

        path = scanner.find_test_page()
        if not path:
            log("[!] لم يُعثر على ورقة الاختبار (extras/print-head-test-A4.html).")
            return False
        log("[*] فتح ورقة الاختبار A4 في المتصفح: %s" % path)
        try:
            os.startfile(path)  # noqa: S606 - opens the local HTML test page
        except OSError as exc:
            log("[!] تعذّر فتح ورقة الاختبار: %s" % exc)
            return False
        log("[i] اطبع الصفحة بمقاس A4 ومقياس 100% مع تفعيل «رسومات الخلفية»، ثم ضع الورقة على زجاج "
            "الماسح واضغط «مسح ضوئي + تقرير».")
        return True

    def task_scan_report():
        import epson_scan as scanner

        log("[*] بدء المسح الضوئي عبر WIA بدقة 300 dpi ... (ضع الورقة المطبوعة على الزجاج)")
        ok, info = scanner.scan_to_file(None, "", 300, log=log)
        if not ok:
            log("[!] فشل المسح الضوئي: %s" % info)
            return False
        log("[✓] تم المسح: %s" % info)
        log("[*] تحليل جودة الطباعة وإعداد التقرير ...")
        model = ui_sync(lambda: state["model"])
        model_name = model.name if model is not None else ""
        serial = ""
        try:
            snap = dev.read_status()
            if snap.available and snap.status.valid and snap.status.serial:
                serial = snap.status.serial
        except Exception:  # noqa: BLE001
            pass
        try:
            rep = scanner.analyze_image(info)
        except Exception as exc:  # noqa: BLE001
            log("[!] تعذّر تحليل الصورة: %s" % exc)
            return False
        text, summary = scanner.format_report_ar(rep, model_name, serial)
        for line in text.splitlines():
            log(line)
        saved = scanner.write_report(REPORTS_DIR, text)
        log("[i] حُفظ التقرير في: %s" % saved)
        ui_sync(lambda: messagebox.showinfo(
            "تقرير حالة الطباعة", summary + "\n\nحُفظ التقرير في:\n" + saved, parent=root))
        return bool(rep.get("has_print"))

    def task_reset_waste():
        return task_reset("waste")

    def task_reset_ink():
        return task_reset("ink")

    def start(fn):
        if state["busy"]:
            return
        state["busy"] = True
        refresh_availability()
        threading.Thread(target=worker, args=(fn,), daemon=True).start()

    def worker(fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - surfaced to the log pane
            log("[!] خطأ غير متوقع: %s" % exc)
        emit("done")

    def apply_model(model: core.PrinterModel):
        state["model"] = model
        lbl_model.configure(text=model.name)
        lbl_counters_note.configure(text=coverage_text(model))
        for w in counters_body.winfo_children():
            w.destroy()
        tk.Label(counters_body, text="اضغط «تحديث الحالة» أو «قراءة العدّادات» لقراءة قيم هذا الطراز.",
                 font=font, bg=card_bg, fg=muted, anchor="e").pack(fill="x", padx=12, pady=8)
        refresh_availability()

    def on_change_model():
        if state["busy"]:
            return
        name = pick_model_dialog()
        if not name:
            return
        model = db.get(name)
        if model is None:
            return
        apply_model(model)
        log("[i] الطراز المختار يدوياً: %s" % model.name)
        start(task_refresh)

    btn_change.configure(command=on_change_model)
    btn_detect.configure(command=lambda: start(task_detect))

    def poll():
        try:
            while True:
                kind, payload = q.get_nowait()
                if kind == "log":
                    append_log(payload)
                elif kind == "status":
                    render_status(payload)
                elif kind == "counters":
                    model, values = payload
                    render_counters(model, values)
                elif kind == "model":
                    apply_model(payload)
                elif kind == "no_model":
                    lbl_model.configure(text="— لا طابعة —")
                    lbl_details.configure(text=payload or "")
                    refresh_availability()
                elif kind == "reset_done":
                    out = payload
                    if out.after is not None and out.after.available:
                        if out.after.status.valid:
                            render_status(out.after.status)
                        if state["model"] is not None and state["model"].all_counters():
                            render_counters(state["model"], out.after.values)
                    elif out.before is not None and out.before.available and out.before.status.valid:
                        render_status(out.before.status)
                    if out.phase == "done" and out.success:
                        if out.backup_location:
                            append_log("[i] النسخة الاحتياطية: %s" % out.backup_location)
                        append_log("[✓] تم التصفير بنجاح (%d/%d كتابة مؤكدة)."
                                   % (out.writes_verified, out.writes_total))
                elif kind == "done":
                    state["busy"] = False
                    refresh_availability()
        except queue.Empty:
            pass
        root.after(80, poll)

    if initial_model is not None:
        apply_model(initial_model)
    else:
        refresh_availability()

    root.after(80, poll)
    root.after(300, lambda: start(task_startup))
    root.mainloop()
    return 0


# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        prog="epson_cleaner",
        description="صيانة طابعات Epson على مستوى الفيرموير: تنظيف الفوهات وتصفير عدّادات الوسادة عبر USB مباشرة.",
        epilog="الأمثلة:  epson_cleaner.py gui | epson_cleaner.py detect | epson_cleaner.py models --filter L3150 | "
               "epson_cleaner.py status | epson_cleaner.py counters | epson_cleaner.py clean normal | "
               "epson_cleaner.py reset | epson_cleaner.py scan\n" + CREDITS)
    parser.add_argument("command", nargs="?", default="gui",
                        choices=["gui", "list", "detect", "models", "status", "counters",
                                 "nozzle", "clean", "power", "reset", "reset-ink", "scan"],
                        help="الأمر المطلوب (الافتراضي: الواجهة الرسومية gui)")
    parser.add_argument("level", nargs="?", default="normal",
                        choices=["gentle", "normal", "medium", "strong"],
                        help="مستوى التنظيف عند استخدام الأمر clean")
    parser.add_argument("--model", default="",
                        help="اسم الطراز من قاعدة البيانات (بدون هذا الخيار يُكتشف تلقائياً من USB)")
    parser.add_argument("--filter", default="", help="تصفية أسماء الطرازات في الأمر models")
    parser.add_argument("--group", default="all", choices=["all", "black", "color"],
                        help="مجموعة الفوهات (all / black / color)")
    parser.add_argument("--interface", type=int, default=0,
                        help="تثبيت واجهة USB برقمها من الأمر list (0 = تلقائي)")
    parser.add_argument("--yes", action="store_true",
                        help="للأمر reset: تأكيد تلقائي والمتابعة رغم التحذيرات (بدون أسئلة)")
    parser.add_argument("--usb-soft-reset", action="store_true",
                        help="إعادة تشغيل منفذ USB برمجياً للطابعة قبل تنفيذ الأمر (تستخدمها إن لم تستجب الطابعة لجلسة D4)")
    parser.add_argument("--image", default="",
                        help="للأمر scan: تحليل صورة جاهزة بدلاً من المسح الضوئي المباشر")
    parser.add_argument("--scanner", default="",
                        help="للأمر scan: جزء من اسم الماسح الضوئي المطلوب (الافتراضي: EPSON ثم أول ماسح متاح)")
    parser.add_argument("--dpi", type=int, default=300,
                        help="للأمر scan: دقة المسح الضوئي (الافتراضي 300)")
    parser.add_argument("-v", "--verbose", action="store_true", help="عرض تفاصيل بروتوكول الاتصال")
    args = parser.parse_args(argv)

    try:
        db = core.load_database()
    except (OSError, ValueError) as exc:
        print("[!] تعذّر تحميل قاعدة بيانات الطرازات (%s): %s" % (core.DATABASE_PATH, exc))
        print("    انسخ database.json من مستودع EWR بجانب البرنامج ثم أعد المحاولة.")
        return 2

    dev = build_device(args)
    cmd = args.command

    if args.usb_soft_reset:
        if not core.usb_soft_reset():
            print("[!] تعذّر إرسال إعادة تشغيل USB (لم يُعثر على واجهة USBPRINT).")
        else:
            print("[i] تم إرسال إعادة تشغيل منفذ USB؛ بانتظار اكتمال تهيئة الطابعة...")
            deadline = time.time() + 60
            ready = False
            while time.time() < deadline:
                time.sleep(2.0)
                snap = dev.read_status()
                if snap.available and snap.status.valid and (snap.status.is_idle or snap.status.has_error):
                    ready = True
                    break
            print("[✓] الطابعة استجابت بعد إعادة التهيئة." if ready
                  else "[!] الطابعة لم تُكمل التهيئة خلال 60 ثانية؛ سيُكمل الأمر على أي حال.")

    if cmd == "models":
        return cmd_models(db, args.filter)
    if cmd == "list":
        return cmd_list(dev)
    if cmd == "status":
        return cmd_status(dev)
    if cmd == "scan":
        return cmd_scan(db, dev, args)

    if cmd == "gui":
        initial = None
        if args.model:
            initial = db.find(args.model)
            if initial is None:
                print("[!] الطراز '%s' غير موجود في قاعدة البيانات. ستُفتح الواجهة بدون تحديد طراز." % args.model)
        return gui_main(db, dev, initial)

    if cmd == "detect":
        return cmd_detect(db, dev)

    model = resolve_model(db, dev, args.model)
    if model is None:
        return 1

    if cmd == "counters":
        return cmd_counters(dev, model)
    if cmd == "nozzle":
        return run_maintenance_cli(dev, model, "nozzle")
    if cmd == "clean":
        return run_maintenance_cli(dev, model, "clean", args.level, args.group)
    if cmd == "power":
        return run_maintenance_cli(dev, model, "power")
    if cmd == "reset":
        return cmd_reset(dev, model, args.yes, ink=False)
    if cmd == "reset-ink":
        return cmd_reset(dev, model, args.yes, ink=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
