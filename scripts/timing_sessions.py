"""The two chat sessions measured in docs/nov-18/response_time.md, run against the real agent with the .env settings
(knowledge base mode, top_k, grading concurrency) and the real product config (products/ole5/chat.yaml, including its
required details), on a fresh copy of the sheets whose tickets are two unrelated rows. Prints each turn's time, stage
and Search time, then the median per stage next to the 18 Nov "after" medians.

Clear any KB_* variables in the terminal first: they override .env.
Usage: venv\\Scripts\\python.exe scripts/timing_sessions.py"""

import os
import shutil
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

os.environ.setdefault("TRACING", "false")
sys.path[:0] = ["src", "."]

from openpyxl import Workbook  # noqa: E402

from evals.regression_task import _turn  # noqa: E402
from evals.task import _email  # noqa: E402
from ole5_chat import sessions, sheets  # noqa: E402
from ole5_chat.config import get_settings  # noqa: E402

SESSIONS = {
    "session-1": ["السلام عليكم افتح لي تذكرة عن زر الارشفة لا يعمل بسرعة", "نعم", "نعم",
                  "تطبيق الجوال معلق معي مرة افتح لي تذكرة", "نعم", "IOS", "no thanks"],
    "session-2": ["السلام عليكم كيف حالك", "كيف انشئ مرفق بالمراسلة", "ما ضبطت معي الخطوات ويعلق، افتح لي تذكرة",
                  "لا شكرا الغه", "ايش هي حالة تذاكري الموجودة", "اخر تذكرة رفعتها ايش", "ايش تقدر تسوي",
                  "شكرا جزيلا ما قصرت", "كم الساعة الان", "متاكد؟", "حسب توقيت الرياض الساعة 5 مساء وليس 2",
                  "كيف تاكدت؟", "ايش النظام اللي استخدمته", "ايش النظام اللي استخدمته عشان تعرف الوقت", "ليه؟",
                  "ليش طيب", "؟؟", "حلو", "لا شكرا لك"],
}

# Two tickets on topics no session raises, so duplicate matching does not turn a session's problem into
# "already submitted"; the status questions in session 2 see them and the ticket session 1 creates.
TICKETS = [
    {"ticket_id": "e6679584-93a2-4f20-a2d6-38ecd97d5afb", "ticket_number": "T-MOCK-20261110103732-0001",
     "product": "OLE5", "title": "Automatic translation of message text", "created_at": "2026-11-10T07:37:32+00:00",
     "summary": "Customer requests the system to automatically translate message text."},
    {"ticket_id": "038847e2-45e9-48c5-9f94-b039262b578f", "ticket_number": "T-MOCK-20261112143312-0000",
     "product": "OLE5", "title": "Create favorite group", "created_at": "2026-11-12T11:33:12+00:00",
     "summary": "Customer asks how to create a favorite group in Ole5."},
]

# Medians from docs/nov-18/response_time.md ("after", 18 Nov 16:46-16:58).
AFTER_18_NOV = {"other": 6.8, "answered": 48.9, "summary_shown": 16.2, "preparation_stopped": 11.5,
                "ticket_status": 13.3, "submitted": 12.8, "detail_requested": 16.6, "search_failed": 7.9}


def fresh_sheets() -> None:
    """Customers and values from sheets/, an empty attachments sheet, and the two tickets: the real sheets stay
    untouched."""
    folder = Path(tempfile.mkdtemp(prefix="timing-sheets-"))
    for name in ("customers", "values"):
        shutil.copy(Path("sheets") / f"{name}.xlsx", folder)
    get_settings().sheets_dir = folder
    for name, header in sheets.RUNTIME_HEADERS.items():
        book = Workbook()
        book.active.append(header)
        if name == "tickets":
            for row in TICKETS:
                book.active.append([{**row, "customer_email": _email()}.get(column) for column in header])
        book.save(folder / f"{name}.xlsx")


def main() -> None:
    settings = get_settings()
    print(f"knowledge base: {settings.kb_backend} mode={settings.kb_retrieval_mode} top_k={settings.kb_top_k} "
          f"grading_concurrency={settings.kb_grading_concurrency}", flush=True)
    fresh_sheets()
    by_stage = defaultdict(list)
    for name, turns in SESSIONS.items():  # one sheet for both, so session 2 sees session 1's ticket
        sid, _ = sessions.start(_email())
        print(f"\n=== {name}", flush=True)
        for text in turns:
            started = time.perf_counter()
            state = sessions.send(sid, text)
            seconds = time.perf_counter() - started
            turn = _turn(sid, state)
            by_stage[turn["stage"]].append(seconds)
            search = f"search {turn['search_ms'] / 1000:4.1f}s" if turn.get("search_ms") else " " * 12
            print(f"{seconds:5.1f}s | {turn['stage']:<20} | {search} | {turn['validation']:<8} | {text}", flush=True)
            print(f"        {turn['answer']}".replace("\n", " / "), flush=True)
    print("\n=== median seconds per stage (18 Nov after → now)", flush=True)
    for stage, values in sorted(by_stage.items(), key=lambda kv: -len(kv[1])):
        before = AFTER_18_NOV.get(stage)
        print(f"  {stage:<20} n={len(values):2}  {before if before is not None else '-':>5} → "
              f"{statistics.median(values):5.1f}", flush=True)
    every = [s for values in by_stage.values() for s in values]
    print(f"  {'all turns':<20} n={len(every):2}    8.7 → {statistics.median(every):5.1f}", flush=True)


if __name__ == "__main__":
    main()
