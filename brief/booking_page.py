"""Public booking page: a read-only availability calendar over the Bitrix CRM form.

Busy time comes from CRM deals («Время записи» + «Длительность, часов»). The public
page contains available starts by visit duration.
The guest chooses a program and time, then requests confirmation through the form.

Usage: python -m brief.booking_page <out.html>   (needs BITRIX_WEBHOOK_URL)
"""
import hashlib
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from urllib.error import HTTPError

from brief.bitrix import SLOT_SELECT, make_call, visits
from brief.dates import OMSK, omsk_today

DAYS_AHEAD = 62
OPEN, CLOSE = "10:00", "22:00"
EVENING_LAST_START = "18:00"
FORM_ID, FORM_SEC = 29, "49w4ka"  # CRM form «Заявка на запись (страница с календарём)»
FORM_LOADER = "https://cdn-ru.bitrix24.ru/b38758868/crm/form/loader_29.js"
SITE = "https://danilovhouse.ru"
OFERTA = f"{SITE}/oferta.html"
# Bitrix option IDs of Mikhail's journeys, the only place they are written: fill them in from the output of
# tools/add_mikhail_programs.py --apply (plan docs/plans/2026-12-10-mikhail-journeys-launch.md, X2).
# PLACEHOLDERS until then: the page must not be released with them (test_journey_ids_are_bitrix_options).
JOURNEY_IDS = {"taezhnyj-les": "371", "citrusovyj-sad": "373"}
# Public catalog order; IDs refer to the Bitrix «Желаемая программа» (UF_CRM_WISH_PROGRAM) options.
# Tuple: (slug, Bitrix option ID, label, minutes, base price).
PROGRAMS = (
    ("vdvoem-zaglyanut", "167", "Вдвоём — Заглянуть в гости · 2,5 ч", 150, 20_000),
    ("vdvoem-pogostit", "169", "Вдвоём — Погостить · 3,5 ч", 210, 25_000),
    ("vdvoem-uzhin", "171", "Вдвоём — Остаться на ужин · 4 ч", 240, 32_000),
    ("vdvoem-do-zvezd", "173", "Вдвоём — Гостить до звёзд · 5 ч", 300, 40_000),
    ("odin-dlya-sebya", "175", "Для одного — Только для себя · 2,5 ч", 150, 20_000),
    ("odin-vosem-masel", "177", "Для одного — Восемь масел · 3,5 ч", 210, 25_000),
    ("odin-ves-vecher", "179", "Для одного — Роскошь тишины · 5 ч", 300, 35_000),
    # Companies (owner, 11.12.2026): one program per audience and kind of steam, 3–14 guests each. The minutes are
    # those of 4 guests, the company the page starts with; the visit length follows the guests (COMPANY_MINUTES).
    ("druzhny-par", "181", "Смешанная — Дружный пар · общий пар, 3–14 гостей", 240, 30_000),
    ("blizkiy-krug", "183", "Смешанная — Близкий круг · пар для каждого, 3–14 гостей", 240, 40_000),
    ("muzhskaya-zakalka", "191", "Мужская — Мужская закалка · общий пар, 3–14 гостей", 240, 30_000),
    ("sila-ognya", "197", "Мужская — Сила огня · пар для каждого, 3–14 гостей", 240, 40_000),
    ("deviche-teplo", "201", "Женская — Девичье тепло · общий пар, 3–14 гостей", 240, 30_000),
    ("zhenskaya-stihiya", "203", "Женская — Женская стихия · пар для каждого, 3–14 гостей", 240, 40_000),
    ("olga-serdce", "349", "С Ольгой Кузнецовой — Сердце женского круга · 4–7 гостий · 5 ч", 300, 30_000),
    ("olga-sila", "351", "С Ольгой Кузнецовой — Сила природы. Сила Женщины · 4–7 гостий · 5 ч", 300, 32_000),
    ("olga-uhod", "353", "С Ольгой Кузнецовой — Натуральный уход за телом · 4–7 гостий · 5 ч", 300, 33_000),
    ("olga-antistress", "355", "С Ольгой Кузнецовой — Глубокий антистресс · одна гостья · 5 ч", 300, 30_000),
    ("olga-detoks", "357", "С Ольгой Кузнецовой — Мягкий детокс тела и души · одна гостья · 5 ч", 300, 30_000),
    ("taezhnyj-les", JOURNEY_IDS["taezhnyj-les"], "С Михаилом — Таёжный лес · до 8 гостей · 4 ч", 240, 35_000),
    ("citrusovyj-sad", JOURNEY_IDS["citrusovyj-sad"], "С Михаилом — Цитрусовый сад · до 8 гостей · 4 ч",
     240, 35_000),
)
# Programs where the guest also chooses guests, hot tub and dinner: guests from–to, price of each guest
# above "from", hot tub, dinner per guest (0: included). Today these are Olga's author programs only,
# and the «date is agreed with Olga» texts of the page are tied to this dict.
OPTIONS = {
    "olga-serdce": {"from": 4, "to": 7, "step": 3_000, "tub": 6_000, "dinner": 1_000},
    "olga-sila": {"from": 4, "to": 7, "step": 3_500, "tub": 6_000, "dinner": 1_000},
    "olga-uhod": {"from": 4, "to": 7, "step": 4_000, "tub": 6_000, "dinner": 1_000},
    "olga-antistress": {"from": 1, "to": 1, "step": 0, "tub": 6_000, "dinner": 0},
    "olga-detoks": {"from": 1, "to": 1, "step": 0, "tub": 6_000, "dinner": 0},
}
# Prices of all other programs: change here and on the site together (docs/HOSTING.md, «Prices and holidays»).
# The price in PROGRAMS is the full one: weekends, holidays and Friday from 15:00.
WEEKDAY_PRICES = {  # (morning, evening) of a working day
    "vdvoem-zaglyanut": (17_000, 18_000),
    "vdvoem-pogostit": (21_000, 22_500),
    "vdvoem-uzhin": (27_000, 29_000),
    "vdvoem-do-zvezd": (34_000, 36_000),
    "odin-dlya-sebya": (17_000, 18_000),
    "odin-vosem-masel": (21_000, 22_500),
    "odin-ves-vecher": (30_000, 31_500),
}
# Companies: kind of steam, guests from–to, how many the price covers, full / morning / evening price, each guest
# above "incl". The site's assets/js/kompanii.js (KP_TARIFFS) mirrors this table.
COMPANY_TARIFFS = {
    "common-3-8": {"kind": "common", "from": 3, "to": 8, "incl": 4, "full": 30_000, "morn": 25_500, "eve": 27_000,
                   "step": 3_000},
    "common-9-14": {"kind": "common", "from": 9, "to": 14, "incl": 9, "full": 50_000, "morn": 42_500, "eve": 45_000,
                    "step": 3_000},
    "each-3-4": {"kind": "each", "from": 3, "to": 4, "incl": 4, "full": 40_000, "morn": 34_000, "eve": 36_000,
                 "step": 0},
    "each-5-8": {"kind": "each", "from": 5, "to": 8, "incl": 5, "full": 50_000, "morn": 42_500, "eve": 45_000,
                 "step": 5_000, "extraFrom": 6, "extra": 5_000},
    "each-9-14": {"kind": "each", "from": 9, "to": 14, "incl": 9, "full": 80_000, "morn": 68_000, "eve": 72_000,
                  "step": 5_000, "extraFrom": 13, "extra": 5_000},
}
# Kind of steam of each company program: the tariff is the one of that kind for the number of guests (kpTariffKey).
COMPANY_PROGRAMS = {
    "druzhny-par": "common", "blizkiy-krug": "each", "muzhskaya-zakalka": "common", "sila-ognya": "each",
    "deviche-teplo": "common", "zhenskaya-stihiya": "each",
}
COMPANY_GUESTS = (3, 14)  # from–to, every company program
# Guests an address of a kept company program starts with when it has no &guests= (others: 4): «Сила огня» was the
# group of 9–14 before the merge, so its old links keep meaning 9.
COMPANY_START_GUESTS = {"sila-ognya": 9}
# Visit date in Omsk, not the date of the booking. Each pair is (guest limit, minutes).
COMPANY_CUTOVER = "2027-01-01"
LEGACY_MINUTES = ((4, 300), (8, 360), (14, 420))
COMPANY_MINUTES = {
    "common": ((6, 240), (8, 300), (14, 360)),
    "each": ((4, 240), (8, 300), (14, 360)),
}
# Addresses of the company programs merged on 11.12.2026 (site links, ads, chats): old slug -> (program, guests
# preselected when the address has no &guests=, the lower bound of the old program).
PROGRAM_REDIRECTS = {
    "bolshaya-kompaniya": ("druzhny-par", 9), "semeyny-sbor": ("blizkiy-krug", 5), "bolshoy-stol": ("blizkiy-krug", 9),
    "artel": ("muzhskaya-zakalka", 9), "krepkiy-par": ("sila-ognya", 3), "druzhina": ("sila-ognya", 5),
    "horovod": ("deviche-teplo", 9), "lugovye-travy": ("zhenskaya-stihiya", 5), "beregini": ("zhenskaya-stihiya", 9),
}
# Mikhail's author programs («journeys»): one price any day and any start, priced like a company (the page
# merges this tariff into its company prices); repeated on the site's puteshestviya.html. Kept apart from
# COMPANY_TARIFFS, which the site's kompanii.js mirrors. The page tells a journey by JOURNEY_PROGRAMS alone,
# never by the price data.
JOURNEY_TARIFF = {"from": 4, "to": 8, "incl": 4, "full": 35_000, "morn": 35_000, "eve": 35_000, "step": 3_500}
JOURNEY_PROGRAMS = ("taezhnyj-les", "citrusovyj-sad")
# Number of guests of the programs for a fixed number of people, written to «Количество гостей» of the deal.
FIXED_GUESTS = {"vdvoem-zaglyanut": 2, "vdvoem-pogostit": 2, "vdvoem-uzhin": 2, "vdvoem-do-zvezd": 2,
                "odin-dlya-sebya": 1, "odin-vosem-masel": 1, "odin-ves-vecher": 1}
# Programs the site links with &massage=1: the page then ticks the massage checkbox of the Bitrix form.
MASSAGE_PROGRAMS = ("vdvoem-uzhin", "vdvoem-do-zvezd", "odin-ves-vecher")
# Days with the full price besides weekends.
HOLIDAY_SEASON = ("12-20", "01-10")  # both days included
HOLIDAYS_YEARLY = ("02-23", "03-08", "05-01", "05-09", "06-12", "11-04")
# Days off moved to a working day by the yearly government decree (1187 of 17.09.2026 for 2027):
# add next year's days each autumn.
HOLIDAYS_MOVED = ("2027-02-22", "2027-05-03", "2027-05-10", "2027-06-14", "2027-11-05")


def busy_days(vs: list[dict]) -> dict[str, list[list[str]]]:
    """{"YYYY-MM-DD": [["HH:MM", "HH:MM"], ...]} sorted and merged.

    A visit without a time or a duration is treated as busy until closing: an unknown
    end must not show a guest a window that is in fact taken. A visit starting
    after closing still blocks new visits whose cleanup would run into it.
    """
    raw: dict[str, list[tuple[str, str]]] = {}
    for v in vs:
        start, end = v["start"], v["end"]
        day = start.date().isoformat()
        if not v["timed"]:
            raw.setdefault(day, []).append((OPEN, CLOSE))
            continue
        if end is None:
            start_time = f"{start:%H:%M}"
            raw.setdefault(day, []).append((start_time, CLOSE if start_time < CLOSE else "24:00"))
            continue
        # Public spans have minute precision: round outward so no occupied second
        # (or the cleanup following it) can accidentally become available.
        if end.second or end.microsecond:
            end = (end + timedelta(minutes=1)).replace(second=0, microsecond=0)
        # A visit past midnight occupies each day it touches until its end.
        cur = start
        while cur.date() < end.date():
            raw.setdefault(cur.date().isoformat(), []).append((f"{cur:%H:%M}", "24:00"))
            cur = datetime.combine(cur.date() + timedelta(days=1), datetime.min.time(), tzinfo=OMSK)
        if end > cur:
            raw.setdefault(cur.date().isoformat(), []).append((f"{cur:%H:%M}", f"{end:%H:%M}"))
    out = {}
    for day, spans in raw.items():
        merged: list[list[str]] = []
        for f, t in sorted(spans):
            if merged and f <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], t)
            else:
                merged.append([f, t])
        out[day] = merged
    return dict(sorted(out.items()))


CLEANUP = 60  # minutes after every visit before the next guests can arrive
SLOTS = (("morning", "Утренний", "10:00", "14:00"),
         ("daytime", "Дневной", "15:00", "21:00"))


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _can_fit(start: int, end: int, busy: list[tuple[int, int]]) -> bool:
    """Half-open intervals permit a visit to start exactly when cleanup ends."""
    return not any(start < booked_end + CLEANUP and booked_start < end + CLEANUP
                   for booked_start, booked_end in busy)


def day_slots(busy: list[tuple[int, int]]) -> list[dict]:
    return [{"id": slot_id, "label": label, "start": start, "end": end,
             "available": _can_fit(_minutes(start), _minutes(end), busy)}
            for slot_id, label, start, end in SLOTS]


def _clock(minutes: int) -> str:
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}"


def fixed_starts(busy: list[tuple[int, int]], duration: int) -> list[str]:
    """Starts of any program: 10:00 or an evening hour, over by closing; a later morning hour only if the
    program is over within the morning window. Nothing starts in the middle of the day.

    A visit holds at least its whole window from SLOTS, so a day takes one morning and one evening visit.
    """
    (_, _, _, morning_end), (_, _, evening, evening_end) = SLOTS
    opening, closing, evening, last = (_minutes(t) for t in (OPEN, CLOSE, evening, EVENING_LAST_START))
    morning_end = _minutes(morning_end)
    starts = []
    if opening + duration <= closing and _can_fit(opening, max(opening + duration, morning_end), busy):
        starts += range(opening, max(opening, morning_end - duration) + 1, 60)
    # A long morning visit moves the evening to the first whole hour after its cleanup, even past the last start.
    opens = max([evening] + [-(-(end + CLEANUP) // 60) * 60 for start, end in busy if start < evening])
    for start in [*range(evening, last + 1, 60), *([opens] if opens > last else [])]:
        if (start + duration <= closing
                and _can_fit(start, max(start + duration, _minutes(evening_end)), busy)
                # A short evening visit that is already over does not open the evening again.
                and all(booked_start < evening for booked_start, booked_end in busy if booked_end <= start)):
            starts.append(start)
    return [_clock(start) for start in starts]


# Keep the 420-minute feed for December visits and the previous calendar client.
DURATIONS = sorted({duration for _, _, _, duration, _ in PROGRAMS}
                   | {m for steps in (*COMPANY_MINUTES.values(), LEGACY_MINUTES) for _, m in steps})


def availability(busy: dict[str, list[list[str]]], today: date) -> dict[str, dict]:
    """Publish derived availability only, without the underlying occupied intervals.

    The page reads only "fixed": starts by visit duration. "slots" and "starts" (groups of 9+, 6 and 7
    hours) are for tabs opened before release hosting-2026.12.08-3, whose script requires them; both can
    be dropped later.
    """
    out = {}
    for i in range(DAYS_AHEAD):
        day = (today + timedelta(days=i)).isoformat()
        spans = [(_minutes(start), _minutes(end)) for start, end in busy.get(day, [])]
        fixed = {str(duration): fixed_starts(spans, duration) for duration in DURATIONS}
        out[day] = {
            "slots": day_slots(spans),
            "starts": {duration: fixed[duration] for duration in ("360", "420")},
            "fixed": fixed,
        }
    return out


CSS = """
:root{--bg:#f4f1ea;--card:#fff;--ink:#1f2a24;--muted:#6b746e;--line:#e2ddd2;--green:#133a2e;
--free:#e3f1e6;--free-ink:#1d6b3a;--part:#fbefd5;--part-ink:#8a5a00;--busy:#f3dcdc;--busy-ink:#9b2c2c;--past:#f0eee9}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 -apple-system,"Segoe UI",Roboto,Arial,sans-serif}
.wrap{max-width:560px;margin:0 auto;padding:16px}
h1{font-size:24px;margin:0 0 4px;color:var(--green)}
.lead{color:var(--muted);margin:0 0 16px}
.card{background:var(--card);border-radius:14px;padding:16px;margin-bottom:16px;box-shadow:0 1px 3px rgba(0,0,0,.06)}
h2{font-size:17px;margin:0 0 12px}
.program{margin:0 0 16px}.program label{display:block;font-weight:600;margin-bottom:5px}
.program select{width:100%;border:1px solid var(--line);border-radius:8px;background:#fff;
font:inherit;color:var(--ink);padding:9px 8px}
.program select:focus-visible{outline:2px solid var(--green);outline-offset:2px}
.options{border:2px solid var(--line);border-radius:12px;padding:12px;margin-top:10px}
.options [hidden]{display:none}
.options fieldset{border:0;margin:0 0 6px;padding:0;min-inline-size:0}
.options legend{font-weight:600;padding:0;margin-bottom:5px}
.guests{display:flex;gap:8px}
.guests button{flex:1;min-width:0;min-height:44px;font:inherit;border:2px solid var(--line);border-radius:8px;
background:#fff;color:var(--ink);padding:0;cursor:pointer}
.guests button.sel{border-color:var(--green);background:var(--free);font-weight:600}
.options label{display:flex;align-items:center;gap:10px;min-height:44px;margin:0;font-weight:400;cursor:pointer}
.options input{flex:none;width:20px;height:20px;margin:0;accent-color:var(--green)}
.options label span{margin-left:auto;font-size:14px;color:var(--muted);white-space:nowrap}
.guests button:focus-visible,.options input:focus-visible{outline:2px solid var(--green);outline-offset:2px}
#opt-total,#price-line{font-weight:700;font-size:19px;margin:8px 0 0;white-space:nowrap}
.stepper{align-items:center}.stepper button{flex:0 0 56px;font-size:20px}.stepper button[aria-disabled=true]{opacity:.35;cursor:default}
.stepper span{flex:1;text-align:center;font-weight:600}
.slot small b{font-weight:600;white-space:nowrap}
#form-status:empty{display:none}
#stale-notice{color:var(--part-ink);margin:0 0 10px}
#booking-crm{border:0;margin:0;padding:0;min-inline-size:0}
#booking-crm [data-booking-synced]{display:none!important}
.cal-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px}
.cal-head button{border:1px solid var(--line);background:#fff;border-radius:8px;width:36px;height:32px;font-size:18px;cursor:pointer;color:var(--ink)}
.cal-head button:disabled{opacity:.35;cursor:default}
.month{font-weight:600;text-transform:capitalize}
.grid{display:grid;grid-template-columns:repeat(7,1fr);gap:4px}
.dow{text-align:center;font-size:12px;color:var(--muted);padding:2px 0}
.day{aspect-ratio:1;border-radius:8px;display:flex;flex-direction:column;align-items:center;justify-content:center;
font:inherit;font-size:15px;border:2px solid transparent;cursor:pointer;padding:0}
.day small{font-size:9px;line-height:1;margin-top:2px}
.day.free{background:var(--free);color:var(--free-ink)}
.day.part{background:var(--part);color:var(--part-ink)}
.day.busy{background:var(--busy);color:var(--busy-ink)}
.day.past{background:var(--past);color:#b9b4aa;cursor:default}
.day.empty{background:transparent;cursor:default}
.day.sel{border-color:var(--green)}
.day:focus-visible{outline:2px solid var(--green);outline-offset:1px}
.legend{display:flex;flex-wrap:wrap;gap:12px;font-size:13px;color:var(--muted);margin-top:10px}
.legend i{display:inline-block;width:12px;height:12px;border-radius:3px;vertical-align:-1px;margin-right:4px}
.info{margin-top:10px;padding:10px 12px;border-radius:10px;background:#f7f5f0;font-size:14px;min-height:42px}
.slots{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:10px}
.slot{font:inherit;text-align:left;border:2px solid var(--line);border-radius:12px;padding:12px;background:var(--free);color:var(--ink);cursor:pointer}
.slot span,.slot small{display:block}
.slot-name{font-weight:600}.slot-time{font-size:19px;margin:4px 0}.slot small{font-size:13px;color:var(--free-ink)}
.slot.sel{border-color:var(--green);background:var(--green);color:#fff}.slot.sel small{color:#fff}.slot:focus-visible{outline:2px solid var(--green);outline-offset:2px}
.selection{padding:14px;border:2px solid var(--green);border-radius:12px;background:var(--free);margin-bottom:14px}
.selection strong{display:block;font-size:20px;margin:4px 0}.selection p{font-size:14px;margin:6px 0 0}
.note{font-size:13px;color:var(--muted);margin:8px 0 0}
.terms{font-size:13px;color:var(--muted);background:#f7f5f0;border-radius:10px;padding:10px 12px;margin-bottom:12px}
.terms ul{margin:6px 0 0;padding-left:18px}
a{color:var(--green)}
"""

BODY = """
<div class="wrap">
  <h1>Форма бронирования</h1>
  <p class="lead">«В гостях у Даниловых»</p>

  <div class="card">
    <div class="program">
      <label for="program">Программа</label>
      <select id="program" aria-describedby="program-help">
        <option value="">Выберите программу</option>
      </select>
      <div class="options" id="options" hidden>
        <fieldset id="opt-guests">
          <legend>Сколько гостий</legend>
          <div class="guests">
            <button type="button" id="opt-g4" aria-pressed="false">4</button>
            <button type="button" id="opt-g5" aria-pressed="false">5</button>
            <button type="button" id="opt-g6" aria-pressed="false">6</button>
            <button type="button" id="opt-g7" aria-pressed="false">7</button>
          </div>
        </fieldset>
        <label><input type="checkbox" id="opt-tub" autocomplete="off"> Горячий чан <span id="opt-tub-price"></span></label>
        <label id="opt-dinner-row"><input type="checkbox" id="opt-dinner" autocomplete="off"> Ужин от хозяйки <span id="opt-dinner-price"></span></label>
        <p class="note" id="opt-included" hidden>Ужин от хозяйки входит в программу.</p>
        <p id="opt-total" aria-live="polite"></p>
        <p class="note">Календарь показывает, когда свободна баня. Дату согласуем с Ольгой: администратор
          уточнит у неё и ответит вам. Сумму подтвердит администратор.</p>
      </div>
      <div class="options" id="price-box" hidden>
        <fieldset id="party-guests">
          <legend>Сколько вас</legend>
          <div class="guests stepper">
            <button type="button" id="pg-dec" aria-label="Меньше гостей">−</button>
            <span id="pg-n" aria-live="polite"></span>
            <button type="button" id="pg-inc" aria-label="Больше гостей">+</button>
          </div>
        </fieldset>
        <p id="price-line" aria-live="polite"></p>
        <p class="note" id="price-weekdays"></p>
        <p class="note" id="company-period" hidden></p>
      </div>
      <p class="note" id="program-help">Утром программы начинаются в 10:00, короткие на 2,5 часа — ещё и в 11:00.
        Вечером начало можно выбрать: в 15:00, 16:00, 17:00 или 18:00 — так, чтобы программа завершилась к 22:00.
        Между визитами мы оставляем час на уборку, поэтому после длинной утренней программы вечер начинается позже.</p>
      <p class="note" id="weekday-note">В будни (пн–чт и утро пятницы) программы дешевле. Скидка зависит от программы и числа гостей.
        В праздничные дни — с 20 декабря по 10 января, а также в официальные праздники и перенесённые выходные —
        полная цена, без скидок.
        Цена для выбранного времени — на кнопках начала; итоговую сумму подтвердит администратор.</p>
    </div>
    <h2>Свободные даты</h2>
    <p class="note" id="stale-notice" role="status" hidden>Расписание могло измениться. Точное время подтвердит менеджер.</p>
    <div class="cal-head">
      <button id="prev" aria-label="Предыдущий месяц">‹</button>
      <div class="month" id="month"></div>
      <button id="next" aria-label="Следующий месяц">›</button>
    </div>
    <div class="grid" id="grid"></div>
    <div class="legend">
      <span><i style="background:var(--free)"></i>свободно</span>
      <span><i style="background:var(--part)"></i>частично свободно</span>
      <span><i style="background:var(--busy)"></i>нет свободного времени</span>
    </div>
    <div class="info" id="info" aria-live="polite">Выберите дату и время.</div>
    <div class="slots" id="slots" aria-label="Время начала на выбранную дату"></div>
    <p class="note">Время указано по Омску.</p>
    <p class="note">Календарь для ориентира, обновлён <span id="updated">__UPDATED__</span> (Омск). Записаться в нём нельзя:
      оставьте заявку ниже, менеджер свяжется и согласует дату.</p>
  </div>

  <div class="card" id="form">
    <h2>Заявка</h2>
    <div class="selection" id="selection" aria-live="polite">Выберите программу, дату и время в календаре выше.</div>
    <div class="terms">
      Заявка не бронирует дату: менеджер свяжется, согласует её и пришлёт ссылку на оплату.
      <ul>
        <li>Дата держится за вами 24 часа после получения ссылки на оплату, но не дольше времени заезда.</li>
        <li>Бронь подтверждается оплатой, это принятие <a href="__OFERTA__" target="_blank" rel="noopener">договора-оферты</a>.</li>
        <li>Отмена не позднее чем за 72 часа до визита — деньги возвращаются полностью.</li>
      </ul>
    </div>
    <p class="note" id="form-status" role="status"></p>
    <fieldset id="booking-crm" class="ym-hide-content" aria-label="Контактные данные" disabled>
      <script data-b24-form="inline/__FORM_ID__/__FORM_SEC__" data-skip-moving="true"></script>
    </fieldset>
  </div>
</div>
"""

SCRIPT = r"""
// Availability and read stamps come from #zapis-data (plan 3.3.1); the page re-downloads
// itself to stay fresh (plan 3.3.2). All freshness math uses the server's clock.
// The hosting rebuilds every 10 minutes (:05, :15, :25, :35, :45, :55; owner decision 2026-12-28):
// data is normally up to 10 min old, so the timer starts asking for a newer copy at 11 min,
// and the stale notice waits for missed builds.
const REFRESH_AFTER = 660, STALE_AFTER = 4500, FETCH_TIMEOUT = 8;  // seconds
const LOST_TEXT = "Это время только что заняли. Выберите другое.";
const PAGE_DATA = JSON.parse(document.getElementById("zapis-data").textContent);
let TODAY = PAGE_DATA.today, DAYS = PAGE_DATA.days;
let readStarted = PAGE_DATA.read_started, built = PAGE_DATA.built;
// anchor: server time (Date header, ms) of the last accepted answer and performance.now() then.
// resumed: the tab came back (the stopwatch may have stood still); freshness is unknown until
// the next accepted answer, and resumeFailed once a fetch after the return failed.
let anchor = null, attempted = false, inflight = null, lost = false, resumed = false, resumeFailed = false;
const EVENING = "__EVENING__";
const PROGRAMS = new Map(__PROGRAMS__.map(([slug, id, label, duration, price]) => [slug, {id, label, duration, price}]));
const OPTIONS = __OPTIONS__;
const PRICING = __PRICING__;
// Mikhail's journeys: no weekday price, «до 4 гостей» at the lower bound. Separate from PRICING, so the
// display rules hold whatever is wrong with the prices.
const JOURNEYS = __JOURNEYS__;
const isJourney = () => JOURNEYS.includes(programSelect.value);
// Company programs: guests from–to and the visit length by guests ([up to N guests, minutes]). Not price data:
// the calendar follows the guests whatever is wrong with the prices.
const COMPANY = __COMPANY__;
const isCompany = () => Object.prototype.hasOwnProperty.call(COMPANY.programs, programSelect.value);
const beforeCutover = day => Boolean(day && day < COMPANY.cutover);
// Addresses of the merged company programs: old slug -> [program, guests when the address has none].
const REDIRECTS = new Map(Object.entries(__REDIRECTS__));
// Number of starts on an empty day by duration.
const FIXED_FULL = __FIXED_FULL__;
// Without a program the day is judged by the shortest one: if it does not fit, nothing does.
const SHORTEST = Math.min(...Object.keys(FIXED_FULL));
const CRM_FIELDS = {
  date: "DEAL_UF_CRM_WISH_DATE",
  program: "DEAL_UF_CRM_WISH_PROGRAM",
  comment: "DEAL_COMMENTS",
};
// The phone is a guest helper, not a required field: it is kept out of CRM_FIELDS so a change
// of the widget never makes the page refuse the form.
const PHONE_FIELD = "CONTACT_PHONE";
const PHONE_HINT = "Номер после +7, например 908 123-45-67";
// The form's own massage checkbox, a helper too: it fills the deal field the masseur accounting reads.
const MASSAGE_FIELD = "DEAL_UF_CRM_ADD_MASSAGE";
// Deal fields the page fills when form 29 has them (owner, 11.12.2026), helpers too: a form without one of them
// still sends the request. Names and value formats: docs/HOSTING.md, «Form 29: fields filled by the page».
// «Время записи» is never written: a start in the deal holds the public calendar, so only the administrator sets
// it; the wished start goes in the comment («Желаемый слот»).
const VISIT_FIELDS = {
  hours: "DEAL_UF_CRM_VISIT_HOURS",     // «Длительность, часов»: "6", "2.5"
  guests: "DEAL_UF_CRM_1790612208228",  // «Количество гостей», a string: "7", "до 4", "2"
  sum: "DEAL_UF_CRM_SITE_SUM",          // «Сумма с сайта», rubles: "60000"; a robot on «Новое обращение» adds the product
                                        // «Почасовая аренда дома» at this price (the form resets the deal sum to 0 without products)
};
// Guests of the programs for a fixed number of people (couples, one guest): for «Количество гостей» only.
const FIXED_GUESTS = __FIXED_GUESTS__;
// A Russian mobile typed without the country code (the widget reads 10 digits starting with 9
// as a +90... number) is rewritten to +7. Anything else returns null and is left alone.
// "8" is narrowed to "89": no country code starts with 89, while real foreign numbers start with 8.
function phoneFix(value) {
  const digits = String(value || "").replace(/\D/g, "");
  if (/^9\d{9}$/.test(digits)) return "+7" + digits;
  if (/^89\d{9}$/.test(digits)) return "+7" + digits.slice(1);
  return null;
}
const programSelect = document.getElementById("program");
const crm = document.getElementById("booking-crm");
const formStatus = document.getElementById("form-status");
for (const [slug, program] of PROGRAMS) {
  programSelect.add(new Option(program.label, slug));
}
const requested = new URLSearchParams(location.search);
const [requestedProgram, redirectGuests] = REDIRECTS.get(requested.get("program")) || [requested.get("program"), null];
programSelect.value = PROGRAMS.has(requestedProgram) ? requestedProgram : "";
const currentProgram = () => PROGRAMS.get(programSelect.value);
const optionsOf = () => OPTIONS[programSelect.value] || null;
const clamp = (count, range) => Math.min(Math.max(count, range.from), range.to);
// The tariff of a program for a number of guests: a journey names its own; a company's is the one of its kind of
// steam that covers the guests (the site's kompanii.js, kpTariffKey).
function tariffOf(slug = programSelect.value, count = companyGuests) {
  const name = PRICING.companies[slug];
  if (typeof name !== "string") return null;
  return PRICING.tariffs[name] || Object.values(PRICING.tariffs).find(
    tariff => tariff.kind === name && tariff.from <= count && count <= tariff.to) || null;
}
// Guests from–to of the current program: a company's from COMPANY, a journey's from its tariff; null otherwise.
const rangeOf = () => isCompany() ? COMPANY : tariffOf();
// Visit length of the current program in minutes (undefined without one); a company's follows its guests.
function lengthOf(day = selected) {
  if (!isCompany()) return currentProgram()?.duration;
  const count = clamp(companyGuests, COMPANY);
  const kind = COMPANY.programs[programSelect.value];
  const steps = beforeCutover(day) ? COMPANY.legacyMinutes : COMPANY.minutes[kind];
  return steps.find(([upTo]) => count <= upTo)[1];
}
// The choice made on the site (olga.html) comes in the address; anything unexpected means the default.
let guests = 4, tub = false, dinner = false;
if (optionsOf()) {
  const {from, to, dinner: dinnerPrice} = optionsOf(), asked = requested.get("guests") || "";
  guests = /^\d+$/.test(asked) && Number(asked) >= from && Number(asked) <= to ? Number(asked) : from;
  tub = requested.get("tub") === "1";
  dinner = dinnerPrice > 0 && requested.get("dinner") === "1";
}
// The same for company programs, journeys and the massage. 4 guests (clamped to the range of a journey) is the
// number the base price covers; an old company address means the lower bound of its old program, and so does
// the address of a kept company program whose old range did not hold 4 (COMPANY.start).
const startGuests = Object.keys(COMPANY.start).includes(requestedProgram) ? COMPANY.start[requestedProgram] : 4;
let companyGuests = redirectGuests || startGuests, massageAsked = false;
// Prices are a helper, here and below: whatever is wrong with them, the page works and the request goes through.
try {
  const range = rangeOf(), asked = requested.get("guests") || "";
  if (range && /^\d+$/.test(asked) && Number(asked) >= range.from && Number(asked) <= range.to) companyGuests = Number(asked);
  massageAsked = PRICING.massage.includes(requestedProgram) && requested.get("massage") === "1";
} catch (error) {}
const money = n => String(n).replace(/\B(?=(\d{3})+$)/g, " ") + " ₽";
// What the guest has chosen within the current program; null for programs without options.
function extras() {
  const options = optionsOf();
  if (!options) return null;
  const count = Math.min(Math.max(guests, options.from), options.to), included = options.dinner === 0;
  const withDinner = dinner && !included;
  const total = currentProgram().price + options.step * (count - options.from)
    + (tub ? options.tub : 0) + (withDinner ? options.dinner * count : 0);
  return {guests: count, tub, dinner: withDinner, included, total};
}
// For the administrator, in the deal comment.
function extrasLine() {
  const chosen = extras();
  if (!chosen) return "";
  const yes = value => value ? "да" : "нет";
  return `${chosen.guests === 1 ? "Гостья" : "Гостий"}: ${chosen.guests}, чан: ${yes(chosen.tub)}, `
    + (chosen.included ? "ужин включён" : `ужин: ${yes(chosen.dinner)}`) + `. Сумма на сайте: ${money(chosen.total)}`;
}
// For the guest, in the summary above the form.
function extrasSummary() {
  const chosen = extras();
  if (!chosen) return "";
  const who = chosen.guests === 1 ? "одна гостья" : `${chosen.guests} ${chosen.guests < 5 ? "гостьи" : "гостий"}`;
  const parts = [who, chosen.tub && "чан", chosen.included ? "ужин включён" : chosen.dinner && "ужин"];
  return `<p>${parts.filter(Boolean).join(" · ")} — ${money(chosen.total)}</p>`;
}
// The price of a visit depends on the day and the start: weekends, holidays and Friday evening are full.
function rateOf(day, start) {
  const monthDay = day.slice(5), weekday = new Date(day + "T00:00:00Z").getUTCDay(), morning = start < minutes(EVENING);
  const holiday = monthDay >= PRICING.season[0] || monthDay <= PRICING.season[1]
    || PRICING.yearly.includes(monthDay) || PRICING.moved.includes(day);
  if (holiday || weekday === 0 || weekday === 6 || (weekday === 5 && !morning)) return "full";
  return morning ? "morn" : "eve";
}
// null: a program with options (its sum is in extras()) or an unknown one.
function priceOf(slug, guests, rate, day = selected) {
  if (!PROGRAMS.has(slug) || OPTIONS[slug]) return null;
  const tariff = tariffOf(slug, guests);
  if (tariff) {
    // Weekday discounts apply to the base; charge each threshold supplement only once.
    const extraGuests = Math.max(0, guests - tariff.incl);
    if (beforeCutover(day) && tariff.kind === "each") return tariff[rate] + COMPANY.legacyStep * extraGuests;
    return tariff[rate] + tariff.step * extraGuests + (guests >= tariff.extraFrom ? tariff.extra : 0);
  }
  const [morn, eve] = PRICING.weekday[slug];
  return {full: PROGRAMS.get(slug).price, morn, eve}[rate];
}
// Company size (null for couples and one guest); null without a program or with options.
function party() {
  if (!currentProgram() || optionsOf()) return null;
  const range = rangeOf();
  return {guests: range && clamp(companyGuests, range)};
}
// null: no price to show (a program with options, or broken price data).
function priceAt(start) {
  try {
    const price = priceOf(programSelect.value, party()?.guests, rateOf(selected, minutes(start)));
    return Number.isFinite(price) ? price : null;
  } catch (error) {
    return null;
  }
}
const guestsText = count => `${count} ${count < 5 ? "гостя" : "гостей"}`;
// A journey's price covers any company up to its lower bound: «до 4 гостей». Reads the tariff, so it is
// called only where the prices are known to work.
const upTo = count => isJourney() && count === tariffOf()?.from;
const partyText = count => upTo(count) ? `до ${count} гостей` : guestsText(count);
// For the administrator, in the deal comment.
function sumLine(choice) {
  const price = priceAt(choice.start);
  if (price === null) return "";
  const chosen = party();
  return (chosen.guests ? `Гостей: ${upTo(chosen.guests) ? "до " : ""}${chosen.guests}. ` : "")
    + `Сумма на сайте: ${money(price)}`;
}
// For the guest, in the summary above the form.
function sumSummary(choice) {
  const price = choice ? priceAt(choice.start) : null;
  if (price === null) return "";
  const chosen = party();
  return `<p>${chosen.guests ? partyText(chosen.guests) + " — " : ""}${money(price)}</p>`;
}
// What the page knows of the chosen visit, as the deal fields take it; "" for what it does not know.
function visitValues(choice) {
  const fixed = FIXED_GUESTS[programSelect.value];
  const values = {hours: String(lengthOf() / 60), guests: Number.isInteger(fixed) ? String(fixed) : "", sum: ""};
  // Guests and sum come from the prices too: whatever is wrong there, the hours still go.
  try {
    const chosen = extras();
    if (chosen) return {...values, guests: String(chosen.guests), sum: String(chosen.total)};
    const count = party()?.guests, price = priceAt(choice.start);
    if (count) values.guests = (upTo(count) ? "до " : "") + count;
    if (price !== null) values.sum = String(price);
  } catch (error) {}
  return values;
}
const MONTHS = ["январь","февраль","март","апрель","май","июнь","июль","август","сентябрь","октябрь","ноябрь","декабрь"];
const MONTHS_OF = ["января","февраля","марта","апреля","мая","июня","июля","августа","сентября","октября","ноября","декабря"];
const WEEKDAYS = ["воскресенье","понедельник","вторник","среда","четверг","пятница","суббота"];
// Calendar dates use UTC as date-only values; slot instants use Asia/Omsk (UTC+06).
const iso = d => d.toISOString().slice(0, 10);
const localMidnight = day => Date.parse(`${day}T00:00:00+06:00`);
const minutes = time => Number(time.slice(0, 2)) * 60 + Number(time.slice(3));
const clock = minute => [Math.floor(minute / 60), minute % 60].map(n => String(n).padStart(2, "0")).join(":");
const halfOfDay = start => start < EVENING ? "Утро" : "Вечер";
const nextMinute = (day, now) => Math.floor((now - localMidnight(day)) / 60000) + 1;
function startsOf(day, duration, now) {
  const earliest = nextMinute(day, now);
  return (DAYS[day]?.fixed[duration] || []).filter(time => minutes(time) >= earliest);
}
function state(d, now) {
  const day = iso(d);
  if (!DAYS[day] || localMidnight(day) + 86400000 <= now) return "past";
  const duration = lengthOf(day) || SHORTEST, count = startsOf(day, duration, now).length;
  return !count ? "busy" : count === FIXED_FULL[duration] ? "free" : "part";
}
let first, lastMonth, view = null, selected = null, selectedStart = null, nativeForm = null;
function setBounds() {
  const start = new Date(TODAY + "T00:00:00Z");
  const end = new Date(start); end.setUTCDate(end.getUTCDate() + Object.keys(DAYS).length - 1);
  first = new Date(Date.UTC(start.getUTCFullYear(), start.getUTCMonth(), 1));
  lastMonth = new Date(Date.UTC(end.getUTCFullYear(), end.getUTCMonth(), 1));
  view = !view || view < first ? first : view > lastMonth ? lastMonth : view;
}
setBounds();

// Freshness (plan 3.3.2). The device clock is never used to judge it.
const serverNow = () => anchor.server + performance.now() - anchor.perf;
const dataAge = () => anchor ? serverNow() / 1000 - readStarted : null;
const refreshDue = () => !anchor || resumed || dataAge() > REFRESH_AFTER;
const isStale = () => resumed ? resumeFailed : anchor ? dataAge() > STALE_AFTER : attempted;
const omskTime = (unix, pattern) => {
  const t = new Date((unix + 6 * 3600) * 1000).toISOString();
  return pattern === "date" ? `${t.slice(8, 10)}.${t.slice(5, 7)} ${t.slice(11, 16)}` : t.slice(11, 16);
};
function staleLine() {
  if (!isStale()) return "";
  return anchor ? `Расписание на странице от ${omskTime(readStarted)} (Омск), время не подтверждено`
    : "Расписание на странице не проверено, время не подтверждено";
}
// A whole, well-formed answer only: a broken one must never replace the working schedule.
const HHMM = /^\d{2}:\d{2}$/, ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;
const validDay = data => data?.fixed && typeof data.fixed === "object"
  && Object.values(data.fixed).every(list => Array.isArray(list) && list.every(time => HHMM.test(time)));
function validAnswer(next) {
  if (next?.version !== 1 || !Number.isInteger(next.read_started) || !Number.isInteger(next.built)
      || next.read_started > next.built || next.built < built
      || typeof next.today !== "string" || !ISO_DAY.test(next.today)
      || !next.days || typeof next.days !== "object") return false;
  const days = Object.keys(next.days);
  return days.length > 0 && days[0] === next.today && days.every(day => ISO_DAY.test(day) && validDay(next.days[day]));
}
function accept(next, server, perf) {
  const now = Date.now(), before = activeChoice(now);
  anchor = {server, perf};
  resumed = false;
  readStarted = next.read_started; built = next.built;
  TODAY = next.today; DAYS = next.days;
  setBounds();
  if (before && DAYS[selected] && !activeChoice(now)) { lost = true; selectedStart = null; }
  document.getElementById("updated").textContent = omskTime(built, "date");
}
// One request at a time; resolves true when an answer was accepted.
function fetchSelf() {
  if (inflight) return inflight;
  const abort = new AbortController(), timer = setTimeout(() => abort.abort(), FETCH_TIMEOUT * 1000);
  let ok = false;
  inflight = (async () => {
    try {
      const res = await fetch(location.pathname + "?t=" + Date.now(), {cache: "no-store", signal: abort.signal});
      const perf = performance.now(), server = Date.parse(res.headers.get("Date") || "");
      if (res.status !== 200 || !Number.isFinite(server)) return false;
      const doc = new DOMParser().parseFromString(await res.text(), "text/html");
      const next = JSON.parse(doc.getElementById("zapis-data")?.textContent || "null");
      if (!validAnswer(next)) return false;
      accept(next, server, perf);
      ok = true;
      return true;
    } catch (error) {
      return false;
    } finally {
      clearTimeout(timer);
      attempted = true;
      if (!ok && resumed) resumeFailed = true;
      inflight = null;
      refresh();
    }
  })();
  return inflight;
}

function activeChoice(now) {
  const program = currentProgram();
  if (!selected || selectedStart === null || !program) return null;
  const start = clock(selectedStart);
  if (!startsOf(selected, lengthOf(), now).includes(start)) return null;
  return {start, end: clock(selectedStart + lengthOf())};
}

function crmSelection() {
  return {
    [CRM_FIELDS.date]: selected ? selected.split("-").reverse().join(".") : "",
    [CRM_FIELDS.program]: currentProgram()?.id || "",
  };
}

const FIELDS_TEXT = "Не удалось передать выбор в заявку. Обновите страницу и попробуйте снова.";
function syncForm(choice) {
  if (!nativeForm) return;
  const expected = crmSelection();
  const current = nativeForm.values();
  if (Object.entries(expected).some(([name, value]) => (current[name]?.[0] || "") !== value)) {
    nativeForm.setValues(expected);
  }
  const actual = nativeForm.values();
  const fieldsMatch = Object.entries(expected).every(([name, value]) => (actual[name]?.[0] || "") === value);
  crm.disabled = !fieldsMatch || !currentProgram() || !choice;
  formStatus.textContent = !fieldsMatch ? FIELDS_TEXT
    : lost && !choice ? LOST_TEXT : "";
}

function connectForm(event) {
  const form = event.detail.object;
  if (Number(form.identification.id) !== __FORM_ID__) return;
  const fields = new Map(form.getFields().map(field => [field.name, field]));
  if (Object.values(CRM_FIELDS).some(name => !fields.get(name)?.visible)) {
    formStatus.textContent = "Форма заявки сейчас недоступна. Обновите страницу и попробуйте снова.";
    return;
  }
  nativeForm = form;
  const phoneField = fields.get(PHONE_FIELD);
  // Only the visit fields the form has: the widget drops a value of a field it does not hold.
  const visitFields = Object.entries(VISIT_FIELDS).filter(([, name]) => fields.has(name));
  // The fields stay visible to Bitrix validation and serialization. The calendar
  // supplies their value, so guests can change date and program in one place.
  queueMicrotask(() => {
    const syncedLabels = [CRM_FIELDS.date, CRM_FIELDS.program, ...visitFields.map(([, name]) => name)]
      .map(name => fields.get(name).label);
    for (const label of crm.querySelectorAll(".b24-form-control-label")) {
      if (syncedLabels.includes(label.textContent.trim().replace(/\s*\*$/, ""))) {
        label.closest(".b24-form-field").dataset.bookingSynced = "";
      }
    }
  });
  let restoreComment = null;
  form.subscribe("submit", data => {
    restoreComment?.();
    // The form waits for this promise before it reads the values and sends them.
    data.promise = (async () => {
      // Nothing of an earlier attempt is sent again: the visit fields are written anew below, or stay empty.
      clearVisit();
      // The value read after this promise is the one sent, so CRM always gets the fixed phone.
      fixPhone();
      // Always asks for the newest copy (one fetch per request; a standby pull or a switch-time
      // build can publish before the 31-minute timer would ask). fetchSelf also waits for a check
      // already running. Bounded by FETCH_TIMEOUT; a failure never blocks.
      await fetchSelf();
      const choice = refresh();
      if (lost) throw new Error(LOST_TEXT);
      if (crm.disabled || !choice) throw new Error("Выберите программу, дату и доступное время.");
      const values = fillVisit(choice);
      if (!visitHeld(values)) {
        formStatus.textContent = FIELDS_TEXT;
        throw new Error(FIELDS_TEXT);
      }
      setComment(choice);
    })();
  });
  function fixPhone() {
    // A helper only: whatever the widget does here, the request still goes through.
    try {
      if (!phoneField) return;
      const fixed = phoneFix(form.values()[PHONE_FIELD]?.[0] || "");
      if (fixed) form.setValues({[PHONE_FIELD]: fixed});
    } catch (error) {}
  }
  function writeVisit(values) {
    // A helper only: a field the widget refuses keeps the empty value clearVisit left, the others and the
    // request still go.
    for (const [key, name] of visitFields) {
      try { form.setValues({[name]: values[key] ?? ""}); } catch (error) {}
    }
  }
  const clearVisit = () => writeVisit({});
  function fillVisit(choice) {
    let values = {};
    try { values = visitValues(choice); } catch (error) {}
    // The massage is priced later, by agreement: with it ticked the deal gets no sum (the comment keeps the
    // price of the program).
    if (massageTicked()) values = {...values, sum: ""};
    writeVisit(values);
    return values;
  }
  // The checkbox as the form holds it now, so a guest who unticked it counts; unreadable counts as ticked.
  function massageTicked() {
    if (!fields.has(MASSAGE_FIELD)) return false;
    try {
      return !["", "N", "0", "false"].includes(String(form.values()[MASSAGE_FIELD]?.[0] ?? ""));
    } catch (error) {
      return true;
    }
  }
  // A field the widget would neither clear nor fill can still hold an earlier attempt's value, and the request
  // would put it in the deal: then nothing is sent. An empty field is fine, they are all optional.
  function visitHeld(values) {
    const current = form.values();
    const flat = value => String(value ?? "").replace(/\s/g, "").replace(",", ".");
    const same = (actual, wanted) => flat(actual) === flat(wanted)
      || (flat(actual) !== "" && flat(wanted) !== "" && Number(flat(actual)) === Number(flat(wanted)));
    return visitFields.every(([key, name]) => {
      const actual = current[name]?.[0] ?? "";
      return flat(actual) === "" || same(actual, values[key] ?? "");
    });
  }
  function setComment(choice) {
    const note = [`Желаемый слот: ${choice.start}–${choice.end} (Омск)`, extrasLine() || sumLine(choice), staleLine()].filter(Boolean).join("\n");
    const comment = form.values()[CRM_FIELDS.comment]?.[0] || "";
    const submitted = comment ? `${note}\n\n${comment}` : note;
    form.setValues({[CRM_FIELDS.comment]: submitted});
    restoreComment = () => {
      form.setValues({[CRM_FIELDS.comment]: comment});
      restoreComment = null;
    };
  }
  // The native widget captures values before this event, then sends its own payload.
  form.subscribe("submit:post:before", () => restoreComment?.());
  form.subscribe("send:error", () => { restoreComment?.(); clearVisit(); });
  form.subscribe("send:success", () => {
    restoreComment?.();
    // Metrika goal (source tracking, stage 3): only a request Bitrix accepted counts.
    try { window.dhMetrika?.goal("booking_submit"); } catch (error) {}
  });
  // Phone helpers come after the request hooks and never stop connectForm.
  try {
    // b24:form:init comes before the widget renders, so it draws this hint itself, styled like
    // the note under E-mail. A hint set in Bitrix wins.
    if (phoneField && !phoneField.hint) phoneField.hint = PHONE_HINT;
    // Delegated on the fieldset: survives the widget re-rendering its inputs. Not while typing
    // (rewriting the value would move the caret).
    crm.addEventListener("focusout", event => {
      if (event.target?.name === "phone") fixPhone();
    });
  } catch (error) {}
  // Massage ticked on the site: preset once and never again, so the guest can untick it. The widget takes
  // "Y", not true.
  try {
    if (massageAsked && fields.has(MASSAGE_FIELD)) {
      massageAsked = false;
      form.setValues({[MASSAGE_FIELD]: "Y"});
    }
  } catch (error) {}
  refresh();
}
window.addEventListener("b24:form:init", connectForm);

function render(now) {
  document.getElementById("month").textContent = `${MONTHS[view.getUTCMonth()]} ${view.getUTCFullYear()}`;
  document.getElementById("prev").disabled = view <= first;
  document.getElementById("next").disabled = view >= lastMonth;
  const g = document.getElementById("grid");
  g.innerHTML = ["Пн","Вт","Ср","Чт","Пт","Сб","Вс"].map(x => `<div class="dow">${x}</div>`).join("");
  for (let i = 0; i < (view.getUTCDay() + 6) % 7; i++) g.insertAdjacentHTML("beforeend", '<div class="day empty"></div>');
  const n = new Date(Date.UTC(view.getUTCFullYear(), view.getUTCMonth() + 1, 0)).getUTCDate();
  for (let k = 1; k <= n; k++) {
    const d = new Date(Date.UTC(view.getUTCFullYear(), view.getUTCMonth(), k)), s = state(d, now);
    const el = document.createElement(s === "past" ? "div" : "button");
    el.className = `day ${s}` + (selected === iso(d) ? " sel" : "");
    el.textContent = k;
    if (s !== "past") {
      el.type = "button"; el.dataset.date = iso(d);
      el.setAttribute("aria-pressed", String(selected === iso(d)));
      el.onclick = () => pick(d);
    }
    g.appendChild(el);
  }
}
function pick(d) {
  if (state(d, Date.now()) === "past") return refresh();
  selected = iso(d);
  selectedStart = null;
  lost = false;
  refresh();
}

const guestButtons = [4, 5, 6, 7].map(count => [count, document.getElementById("opt-g" + count)]);
const tubBox = document.getElementById("opt-tub"), dinnerBox = document.getElementById("opt-dinner");
function renderOptions() {
  const options = optionsOf(), chosen = extras();
  document.getElementById("options").hidden = !chosen;
  // Programs with options and journeys have no weekday price. Outside the price protection: no PRICING here.
  document.getElementById("weekday-note").hidden = Boolean(chosen) || isJourney();
  if (!chosen) return;
  document.getElementById("opt-guests").hidden = options.from === options.to;
  document.getElementById("opt-dinner-row").hidden = chosen.included;
  document.getElementById("opt-included").hidden = !chosen.included;
  for (const [count, button] of guestButtons) {
    button.className = count === chosen.guests ? "sel" : "";
    button.setAttribute("aria-pressed", String(count === chosen.guests));
  }
  tubBox.checked = chosen.tub;
  dinnerBox.checked = chosen.dinner;
  document.getElementById("opt-tub-price").textContent = "+" + money(options.tub);
  document.getElementById("opt-dinner-price").textContent = `+${money(options.dinner)} с гостьи`;
  // A live region: written only when the sum changes, not on every timed refresh.
  const total = document.getElementById("opt-total"), text = "Сумма: " + money(chosen.total);
  if (total.textContent !== text) total.textContent = text;
}

const fewer = document.getElementById("pg-dec"), more = document.getElementById("pg-inc");
function renderParty(choice) {
  try {
    drawParty(choice);
  } catch (error) {
    document.getElementById("price-box").hidden = true;
  }
}
function drawParty(choice) {
  const chosen = party(), range = rangeOf();
  document.getElementById("price-box").hidden = !chosen;
  if (!chosen) return;
  // Live regions: written only when the text changes, not on every timed refresh.
  const write = (id, text) => {
    const el = document.getElementById(id);
    if (el.textContent !== text) el.textContent = text;
  };
  document.getElementById("party-guests").hidden = !range;
  if (range) {
    write("pg-n", partyText(chosen.guests));
    fewer.setAttribute("aria-disabled", String(chosen.guests === range.from));
    more.setAttribute("aria-disabled", String(chosen.guests === range.to));
  }
  const period = document.getElementById("company-period");
  period.hidden = !isCompany();
  if (isCompany()) {
    const hours = lengthOf() / 60;
    const prefix = !selected && beforeCutover(TODAY) ? "Для визитов с 1 января 2027 года. " : "";
    write("company-period", prefix + "Длительность — " + hours + (hours === 4 ? " часа." : " часов."));
  }
  const [full, morn, eve] = ["full", "morn", "eve"].map(rate => priceOf(programSelect.value, chosen.guests, rate));
  const sum = choice ? priceAt(choice.start) : full;
  if (![sum, morn, eve].every(Number.isFinite)) throw new Error("no price");
  write("price-line", "Сумма: " + money(sum));
  write("price-weekdays", `В будни: утром ${money(morn)}, вечером ${money(eve)}`);
  document.getElementById("price-weekdays").hidden = Boolean(choice) || isJourney();
}
function changeGuests(step) {
  companyGuests = clamp(party().guests + step, rangeOf());
  refresh();
}

function refresh() {
  const now = Date.now(), program = currentProgram();
  if (selected && state(new Date(selected + "T00:00:00Z"), now) === "past") selected = null;
  const choice = activeChoice(now);
  if (!choice) selectedStart = null;
  const starts = selected && program ? startsOf(selected, lengthOf(), now) : [];
  render(now);
  syncForm(choice);
  renderOptions();
  renderParty(choice);
  document.getElementById("stale-notice").hidden = !isStale();
  const panel = document.getElementById("slots"), summary = document.getElementById("selection");
  const info = document.getElementById("info");
  const programLine = program ? `<strong>${program.label}</strong>${extrasSummary()}${sumSummary(choice)}` : "";
  panel.replaceChildren();
  if (!selected) {
    info.textContent = "Выберите дату и время.";
    summary.innerHTML = programLine + "<p>Выберите программу, дату и время в календаре выше.</p>";
    return choice;
  }
  const d = new Date(selected + "T00:00:00Z");
  const title = `${d.getUTCDate()} ${MONTHS_OF[d.getUTCMonth()]} ${d.getUTCFullYear()}, ${WEEKDAYS[d.getUTCDay()]}`;
  const needsProgram = !program && startsOf(selected, SHORTEST, now).length > 0;
  const nextChoice = lost && !choice ? LOST_TEXT
    : starts.length ? "Выберите время начала."
    : needsProgram ? "Выберите программу, чтобы увидеть свободное время начала."
    : "Подходящего свободного времени нет. Выберите другую дату.";
  info.innerHTML = `<b>${title}</b>. ${nextChoice}`;
  for (const start of starts) {
    const el = document.createElement("button"), chosen = start === choice?.start;
    el.type = "button"; el.dataset.start = start;
    el.className = "slot" + (chosen ? " sel" : "");
    el.setAttribute("aria-pressed", String(chosen));
    const end = clock(minutes(start) + lengthOf()), price = priceAt(start);
    el.innerHTML = `<span class="slot-name">${halfOfDay(start)}</span><span class="slot-time">${start}</span><small>до ${end}${price === null ? "" : ` · <b>${money(price)}</b>`}</small>`;
    el.onclick = () => {
      if (startsOf(selected, lengthOf(), Date.now()).includes(start)) { selectedStart = minutes(start); lost = false; }
      refresh();
    };
    panel.appendChild(el);
  }
  const timeLine = choice ? `<strong>${halfOfDay(choice.start)} ${choice.start}–${choice.end} (Омск)</strong>` : "";
  const nextStep = choice && optionsOf() ? "Оставьте контакты ниже. Дату согласуем с Ольгой: заявка — ещё не бронь. Администратор уточнит у Ольги и ответит вам."
    : choice ? "Оставьте контакты ниже. Менеджер подтвердит запись."
    : needsProgram ? "Выберите программу над календарём." : nextChoice;
  summary.innerHTML = `Ваш выбор<strong>${title}</strong>${timeLine}${programLine}<p>${nextStep}</p>`;
  return choice;
}
programSelect.addEventListener("change", () => { lost = false; refresh(); });
for (const [count, button] of guestButtons) button.addEventListener("click", () => { guests = count; refresh(); });
tubBox.addEventListener("change", () => { tub = tubBox.checked; refresh(); });
dinnerBox.addEventListener("change", () => { dinner = dinnerBox.checked; refresh(); });
fewer.addEventListener("click", () => changeGuests(-1));
more.addEventListener("click", () => changeGuests(1));
document.getElementById("prev").onclick = () => { view = new Date(Date.UTC(view.getUTCFullYear(), view.getUTCMonth() - 1, 1)); refresh(); };
document.getElementById("next").onclick = () => { view = new Date(Date.UTC(view.getUTCFullYear(), view.getUTCMonth() + 1, 1)); refresh(); };
// Returning to the tab always re-checks: the stopwatch may have stood still while asleep,
// so until an answer arrives the data's age is unknown.
function resume() {
  resumed = true;
  resumeFailed = false;
  fetchSelf();
}
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") resume();
  refresh();
});
window.addEventListener("pageshow", event => { if (event.persisted) resume(); });
setInterval(() => { if (refreshDue()) fetchSelf(); refresh(); }, 30000);
refresh();
fetchSelf();

// Source touch hand-over (site plan 2026-12-03-source-tracking-stage3.md, 3.1). The Bitrix tracker reads
// utm_* from the page address when the form loader runs. A stored external touch (site touch.js) is put
// into the address only after Metrika's first hit, and the original address returns once form 29 has
// started, so later hits, reloads and copied links stay clean. Without the site scripts the form starts
// at once, as before; the start never waits longer than START_AFTER.
const UTM_KEYS = ["utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"];
const START_AFTER = 3000;  // ms: the form starts with the address as it is if the page start hangs
// dhMetrika.ready reasons after which the first Metrika hit is done (or never comes): the address may change.
const HIT_DONE = ["inited", "error", "nonprod"];
let restoreAddress = null, formStarted = false, begun = false;
function startForm() {
  if (formStarted) return;
  formStarted = true;
  const loader = document.createElement("script");
  loader.async = true;
  loader.src = "__FORM_LOADER__?" + Math.floor(Date.now() / 180000);
  loader.onerror = () => {
    restoreAddress?.();
    formStatus.textContent = "Форма заявки сейчас недоступна. Обновите страницу и попробуйте снова.";
  };
  document.head.appendChild(loader);
}
function storedTouch() {
  try { return window.dhTouch?.get() || null; } catch (error) { return null; }
}
// The address's own UTM is used only when it is a clean single set with a real source (same value rule
// as the site's touch.js). An internal (site), empty, repeated or malformed label is not a source: all
// utm_* leave the address before the form starts (program, yclid and the hash stay), so Bitrix never
// stores it and it never hides the stored touch.
const UTM_VALUE = /^(?=.*[A-Za-z])[A-Za-z0-9_.-]{1,64}$/;
function cleanAddress() {
  try {
    const params = new URLSearchParams(location.search);
    if (!UTM_KEYS.some(key => params.has(key))) return params;
    const source = params.get("utm_source");
    const clean = source !== null && source.toLowerCase() !== "site"
      && UTM_KEYS.every(key => params.getAll(key).length <= 1)
      && UTM_KEYS.every(key => !params.has(key) || UTM_VALUE.test(params.get(key)));
    if (clean) return params;
    for (const key of UTM_KEYS) params.delete(key);
    const query = params.toString();
    history.replaceState(history.state, "", location.pathname + (query ? "?" + query : "") + location.hash);
    return params;
  } catch (error) {
    return new URLSearchParams(location.search);
  }
}
const hasTouch = touch => typeof touch?.utm_source === "string" && touch.utm_source !== "";
// The form starts without the stored touch (Metrika timed out, no Metrika, bounded start): Bitrix would
// re-send the UTM it keeps itself (b24_crm_guest_utm, 28 days). If that is not the current touch, it is
// an older campaign: drop it, so the deal gets an empty source rather than a wrong one.
const BITRIX_UTM = "b24_crm_guest_utm";
function dropOlderBitrixUtm(touch) {
  try {
    const list = JSON.parse(localStorage.getItem(BITRIX_UTM) || "null")?.list;
    if (list && ["utm_source", "utm_medium", "utm_campaign"]
        .some(key => String(list[key] || "") !== String(touch[key] || ""))) localStorage.removeItem(BITRIX_UTM);
  } catch (error) {}
}
function startWithoutTouch(touch) {
  if (formStarted) return;
  if (hasTouch(touch)) dropOlderBitrixUtm(touch);
  startForm();
}
function addTouchToAddress(touch) {
  try {
    const original = location.href, params = new URLSearchParams(location.search);
    for (const key of UTM_KEYS) {
      if (typeof touch[key] === "string" && touch[key]) params.set(key, touch[key]);
    }
    history.replaceState(history.state, "", location.pathname + "?" + params + location.hash);
    restoreAddress = () => {
      restoreAddress = null;
      try { history.replaceState(history.state, "", original); } catch (error) {}
    };
  } catch (error) {}
}
function begin() {
  if (begun) return;
  begun = true;
  const params = cleanAddress(), touch = storedTouch();
  // The address carries its own clean UTM, or there is no touch: Bitrix reads what it has.
  if (!hasTouch(touch) || UTM_KEYS.some(key => params.has(key))) return startForm();
  const ready = window.dhMetrika?.ready;
  // Old or blocked metrika.js: the first hit cannot be confirmed, so the address stays as it is.
  if (typeof ready !== "function") return startWithoutTouch(touch);
  try {
    ready(reason => {
      if (formStarted) return;
      if (!HIT_DONE.includes(reason)) return startWithoutTouch(touch);
      addTouchToAddress(touch);
      startForm();
    });
  } catch (error) {
    startWithoutTouch(touch);
  }
}
// Separate from connectForm, which can return early: the address comes back whatever form 29 looks like.
window.addEventListener("b24:form:init", event => {
  try {
    const form = event.detail.object.identification;
    if (Number(form.id) === __FORM_ID__ && (!form.sec || form.sec === "__FORM_SEC__")) restoreAddress?.();
  } catch (error) {}
});
// The page start is bounded: if DOMContentLoaded or Metrika hangs (e.g. site scripts stall), the form
// starts with the address as it is, and a late handler neither rewrites it nor starts the form again.
setTimeout(() => {
  begun = true;
  if (formStarted) return;
  const params = cleanAddress();
  if (UTM_KEYS.some(key => params.has(key))) return startForm();
  startWithoutTouch(storedTouch());
}, START_AFTER);
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", begin);
else begin();
"""


def days_fingerprint(days: dict) -> str:
    """SHA-256 of the availability in canonical JSON: two builds that publish the same days print
    the same value (the hosting dry run is compared with a reference build on the Mac, A3)."""
    canonical = json.dumps(days, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def page_data(days: dict, today: date, read_started: int, built: int) -> str:
    """The #zapis-data JSON (plan 3.3.1); `</` is escaped so it cannot close its element."""
    data = {"version": 1, "read_started": read_started, "built": built, "today": today.isoformat(), "days": days}
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def site_scripts(built: int) -> str:
    """Site scripts the page shares with danilovhouse.ru (source tracking, stage 3, plan 3.3): the
    stored guest touch, then Metrika. Absolute addresses so the standby copy behaves the same; the
    cache key changes once a day."""
    version = built // 86400
    return "".join(f"<script src=\"{SITE}/assets/js/{name}.js?v={version}\" defer></script>\n"
                   for name in ("touch", "metrika"))


def render(busy: dict, today: date, updated: datetime, *, read_started: int | None = None,
           built: int | None = None) -> str:
    # Unix seconds of the Bitrix read: it started at `read_started` and returned at `built`.
    # The hosting job and the standby pull compare them (handover rule), so each meta
    # stays alone on its line in exactly this form.
    read_started = int(updated.timestamp()) if read_started is None else int(read_started)
    built = int(updated.timestamp()) if built is None else int(built)
    days = availability(busy, today)
    body = (BODY.replace("__UPDATED__", f"{updated:%d.%m %H:%M}").replace("__OFERTA__", OFERTA)
            .replace("__FORM_ID__", str(FORM_ID)).replace("__FORM_SEC__", FORM_SEC))
    # Journeys are priced as one more company tariff; which programs are journeys goes separately.
    pricing = {"weekday": WEEKDAY_PRICES, "tariffs": {**COMPANY_TARIFFS, "journey-4-8": JOURNEY_TARIFF},
               "companies": {**COMPANY_PROGRAMS, **{slug: "journey-4-8" for slug in JOURNEY_PROGRAMS}},
               "massage": MASSAGE_PROGRAMS, "season": HOLIDAY_SEASON, "yearly": HOLIDAYS_YEARLY,
               "moved": HOLIDAYS_MOVED}
    company = {"programs": COMPANY_PROGRAMS, "from": COMPANY_GUESTS[0], "to": COMPANY_GUESTS[1],
               "minutes": COMPANY_MINUTES, "start": COMPANY_START_GUESTS, "cutover": COMPANY_CUTOVER,
               "legacyMinutes": LEGACY_MINUTES, "legacyStep": 7_500}
    script = (SCRIPT.replace("__PROGRAMS__", json.dumps(PROGRAMS, ensure_ascii=False))
              .replace("__OPTIONS__", json.dumps(OPTIONS)).replace("__PRICING__", json.dumps(pricing))
              .replace("__JOURNEYS__", json.dumps(JOURNEY_PROGRAMS))
              .replace("__COMPANY__", json.dumps(company))
              .replace("__REDIRECTS__", json.dumps(PROGRAM_REDIRECTS))
              .replace("__FIXED_GUESTS__", json.dumps(FIXED_GUESTS))
              .replace("__FIXED_FULL__", json.dumps({str(d): len(fixed_starts([], d)) for d in DURATIONS}))
              .replace("__EVENING__", SLOTS[1][2])
              .replace("__FORM_ID__", str(FORM_ID)).replace("__FORM_SEC__", FORM_SEC)
              .replace("__FORM_LOADER__", FORM_LOADER))
    return ("<!doctype html>\n<html lang=\"ru\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<title>Форма бронирования — В гостях у Даниловых</title>\n"
            "<meta name=\"robots\" content=\"noindex\">\n"
            f"<meta name=\"zapis-read-start\" content=\"{read_started}\">\n"
            f"<meta name=\"zapis-built\" content=\"{built}\">\n"
            f"{site_scripts(built)}"
            f"<style>{CSS}</style>\n</head>\n<body>{body}"
            f"<script type=\"application/json\" id=\"zapis-data\">{page_data(days, today, read_started, built)}</script>\n"
            f"<script>{script}</script>\n</body>\n</html>\n")


def main() -> int:
    out = sys.argv[1]
    call = make_call(os.environ["BITRIX_WEBHOOK_URL"])
    today = omsk_today()
    # Everything on the page is read from Bitrix between these two stamps (plan 3.3.1).
    read_started = int(time.time())
    # From yesterday: a visit that started then may still occupy this morning.
    try:
        vs = visits(call, today - timedelta(days=1), today + timedelta(days=DAYS_AHEAD), SLOT_SELECT)
    except HTTPError as exc:
        # Bitrix's JSON error (e.g. insufficient_scope) never contains the webhook URL.
        print(f"Bitrix HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}", file=sys.stderr)
        return 1
    built = int(time.time())
    busy = busy_days(vs)
    busy = {d: spans for d, spans in busy.items() if d >= today.isoformat()}
    with open(out, "w", encoding="utf-8") as f:
        f.write(render(busy, today, datetime.fromtimestamp(built, OMSK), read_started=read_started, built=built))
    print(json.dumps({"days_busy": len(busy), "days_sha256": days_fingerprint(availability(busy, today))}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
