# -*- coding: utf-8 -*-
"""
دفتر صوتي — سيرفر محلي.
- يقرأ ملفات PDF والصور ويجهّز نصها لقراءة محاسبية مسموعة (عن طريق Claude إن كان مسجّلاً، وإلا قراءة محلية).
- يقرأ النص بصوت «حامد» العربي (أصوات Microsoft Edge المجانية، تحتاج إنترنت): سريع جداً ونطق عربي أصلي.
"""
import asyncio
import hashlib
import json
import os
import random
import re
import shutil
import glob
import subprocess
import threading
import time
import unicodedata
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CACHE = DATA / "hamed"
JOBS = DATA / "jobs"
EXPORTS = DATA / "exports"
for d in (CACHE, JOBS, EXPORTS):
    d.mkdir(parents=True, exist_ok=True)

MAX_PAGES = 40
VOICE = "ar-SA-HamedNeural"
PARALLEL = 6  # sentences requested from the voice service at the same time

# On the online server these come from its secret settings; on the Mac they are empty and nothing changes.
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()  # fast free speech-to-text (optional)
SM_KEY = os.environ.get("SPEECHMATICS_API_KEY", "").strip()  # most accurate on Saudi speech (free starting credit)
SM_URL = os.environ.get("SPEECHMATICS_URL", "https://eu1.asr.api.speechmatics.com/v2").rstrip("/")
# the owner's own device sees the listening-credit indicator; this code is derived from the secret key, so only
# someone who has the owner's special link can open it
ADMIN_TOKEN = hashlib.sha256(("hams-owner:" + SM_KEY).encode()).hexdigest()[:20] if SM_KEY else ""
SM_SECONDS = [0.0]  # recorded seconds heard by Speechmatics since the server last started
GEMINI_MODELS = [m for m in (os.environ.get("GEMINI_MODEL", ""), "gemini-flash-latest", "gemini-2.5-flash", "gemini-2.0-flash") if m]
_MODEL_CACHE = {"at": 0, "list": []}
APP_PASSWORD = os.environ.get("APP_PASSWORD", "").strip()
LAST_AI_ERROR = [""]

app = FastAPI()


# ---------------------------------------------------------------- jobs
JOBS_STATE = {}


def new_job(kind):
    jid = uuid.uuid4().hex[:12]
    JOBS_STATE[jid] = {"id": jid, "kind": kind, "status": "running", "progress": 0.0,
                       "stage": "", "live": "", "result": None, "error": None, "cancel": False}
    return jid, JOBS_STATE[jid]


# ---------------------------------------------------------------- Claude CLI
def find_claude():
    p = shutil.which("claude")
    if p:
        return p
    pats = [os.path.expanduser("~/.local/bin/claude"), os.path.expanduser("~/.claude/local/claude")]
    for c in pats:
        if os.path.exists(c):
            return c
    found = sorted(glob.glob(os.path.expanduser(
        "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude")),
        key=os.path.getmtime)
    return found[-1] if found else None


class ClaudeUnavailable(Exception):
    pass


PROMPT_RULES = """أنت قارئ محاسبي محترف يجهّز نص مستند محاسبي ليُقرأ بصوت بشري لمستمع لا يرى الصفحة.
المطلوب: نص عربي مفهوم بالسماع وحده، بنفس محتوى المستند، بلا زيادة معلومات ولا حذف.

القواعد:
1. انقل الكلام كما هو في المستند دون تغيير المعنى، ولا تضف معلومة ولا رأياً ولا تحذف بنداً أو رقماً.
2. ترتيب القراءة (مهم جداً): المستند العربي يُقرأ صفاً صفاً من الأعلى إلى الأسفل، وفي كل صف ابدأ بالجزء الأيمن ثم الأيسر: أعلى اليمين، ثم أعلى اليسار، ثم الوسط يمين، ثم الوسط يسار، ثم الأسفل يمين، ثم الأسفل يسار. لا تقرأ الجهة اليسرى قبل اليمنى في المستند العربي، ولا تقرأ عموداً كاملاً ثم تعود للأعلى. أما المستند الإنجليزي فبنفس الطريقة لكن يبدأ كل صف من اليسار ثم اليمين.
3. القيود اليومية: ابدأ بالتاريخ إن وُجد، ثم اقرأ القيد بصيغة: «من حساب كذا مبلغ كذا، إلى حساب كذا مبلغ كذا». وفي القيد المركّب: «من مذكورين: حساب كذا مبلغ كذا، وحساب كذا مبلغ كذا، إلى حساب كذا مبلغ كذا». واذكر الشرح (البيان) بعده إن وُجد: «وذلك عن كذا».
4. «حـ/» و«ح/» تُكتب «حساب». «مدين» و«دائن» تبقى كما هي. الرقم بين قوسين في القوائم المالية يعني قيمة سالبة: اكتب كلمة «سالب» قبل الرقم بدل القوسين.
5. الجداول (أهم قاعدة): لا تنسخ الخلايا. حوّل كل صف إلى جملة عربية كاملة مفهومة وحدها: اسم البند، ثم اسم العمود، ثم القيمة. مثال: «رصيد النقدية في نهاية السنة الحالية خمسون ألف ريال، مقابل أربعين ألفاً في السنة السابقة». إذا كان للجدول عنوان أو شرط عام فاذكره قبل جمله. وإذا كان للجدول إجمالي فاختم به: «وبذلك يكون الإجمالي كذا».
6. حسابات T وميزان المراجعة: اذكر اسم الحساب ثم الجانب المدين ثم الجانب الدائن ثم الرصيد وطبيعته.
7. اكتب الرموز كلمات تُنطق: ر.س = ريال سعودي، % = بالمئة، + = يُضاف، − = يُطرح، = = يساوي، ↑ = يرتفع، ↓ = ينخفض، → = يؤدي إلى. لا تترك رمزاً بلا نطق.
8. الأرقام: اتركها أرقاماً كما في المستند (مثل 500,000) ولا تكتبها حروفاً أبداً، والتواريخ كذلك، فالنظام يحوّلها لاحقاً.
9. المصطلحات الإنجليزية اتركها بالإنجليزية وصحّح إملاءها، ولا تترجمها إلا إذا كان المستند يذكر ترجمتها.
10. شكّل فقط الكلمات التي قد تُقرأ خطأ بدون تشكيل (مثل: دَين ودِين، مُدين، دائِن، قِيد)، ولا تشكّل كل النص.
11. كل سطر جملة واحدة تامة تُقرأ في نَفَس واحد، لا تزيد على نحو 150 حرفاً، وتنتهي بنقطة. لا تجمع بندين أو جملتين في سطر واحد.
11ب. الإبراز يُؤخذ من شكل المستند نفسه فقط: ضع العلامة # ثم مسافة في أول السطر فقط إذا كان هذا الكلام مميّزاً بصرياً في الصورة عمّا حوله (خط أكبر، أو لون مختلف، أو خط عريض، أو تحته خط، أو عليه تظليل أو إطار). أما الكلام الذي شكله مثل ما فوقه وما تحته وما بجانبه فاكتبه سطراً عادياً بلا # حتى لو بدا كعنوان، ليبقى ما له نفس الأهمية بنفس الشكل. وفي النص المكتوب بلا صورة لا تضع # إلا لعنوان واضح.
12. الروابط بين الجمل: أضف رابطاً قصيراً متنوعاً فقط حيث يخدم الانتقال (ثم، وبعد ذلك، وفي قيد آخر، وفي المقابل، وعليه، وأخيراً)، ولا تكرر الرابط نفسه في سطرين متتاليين، وكثير من الجمل لا تحتاج رابطاً.
13. تجاهل أرقام الصفحات والترويسات والتذييلات المتكررة والأختام والعلامات المائية.
14. الدقة الإملائية: انقل كل كلمة بحروفها الصحيحة كما في الصورة، وراجع كل كلمة قبل كتابتها، فلا تسقط حرفاً ولا تبدّله (مثلاً: «مشتريات» لا «مشريات»، و«اشتريت» لا «شريت»). إذا كان خط اليد غير واضح فاختر الكلمة المحاسبية الصحيحة التي يدل عليها السياق.
15. إذا كان جزء غير مقروء فاكتب: «هنا جزء غير مقروء». ولا تخمّن الأرقام أبداً.

صيغة الإخراج: لكل صفحة سطر واحد فقط بالشكل === الصفحة N === (N بالأرقام اللاتينية 1 و2 و3، لا الرومانية) ثم نص تلك الصفحة. لا مقدمة ولا شرح ولا ملاحظات، ولا أي تنسيق آخر غير علامة # في أول سطر العنوان."""


def run_claude(prompt, cwd, job=None):
    job = job if job is not None else {"live": "", "cancel": False}
    exe = find_claude()
    if not exe:
        raise ClaudeUnavailable("not_found")
    env = dict(os.environ)
    try:
        p = subprocess.Popen([exe, "-p", prompt, "--allowedTools", "Read", "--output-format", "text"],
                             cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except OSError:
        raise ClaudeUnavailable("not_found")
    out = []
    start = time.time()
    for line in p.stdout:
        out.append(line)
        job["live"] = "".join(out)[-240:]
        if job["cancel"]:
            p.kill()
            raise RuntimeError("cancelled")
        if time.time() - start > 900:
            p.kill()
            raise RuntimeError("timeout")
    p.wait()
    text = "".join(out)
    if re.search(r"Not logged in|Please run /login|Invalid API key|authentication", text, re.I):
        raise ClaudeUnavailable("login")
    if p.returncode != 0:
        raise ClaudeUnavailable("failed: " + text[-300:])
    return text


# ---------------------------------------------------------------- PDF
def norm_ar(s):
    s = unicodedata.normalize("NFKC", s)  # Arabic presentation forms → base letters
    s = s.replace("ـ", "") if "حـ/" not in s else s
    return s


def page_text(page):
    return norm_ar(page.get_text("text", sort=True)).strip()


# ---------------------------------------------------------------- reading a PDF's own text (no assistant needed)
_AR_LET = re.compile(r"[\u0621-\u064A\u0671-\u06D3]")
_AR_ANY = re.compile(r"[\u0600-\u06FF]")
_ICON = re.compile(r"[\uE000-\uF8FF\uFFFD\u25A0-\u25FF\u2022\u2023\u2043\u27A2\u27A4\u2713\u2714\u2756]")
_LIST_START = re.compile(r"^(\d{1,3}\s*[-.)]|[-–*]|[أبجدهوزح]\s*[-)])\s*")
_ENDS = (".", "؟", "?", "!", ":", "؛", "…")


_AR_MARK = re.compile(r"[\u064B-\u065F\u0670\u06D6-\u06ED]")
_LTR_CH = re.compile(r"[0-9A-Za-z\u00C0-\u024F\u0660-\u0669\u06F0-\u06F9]")
_MIRROR = str.maketrans("()[]{}<>", ")(][}{><")


def _rgb(sp):
    c = tuple(sp.get("color") or (0,))
    try:
        if len(c) == 1:
            g = int(c[0] * 255); return (g << 16) | (g << 8) | g
        if len(c) == 3:
            r, g, b = (int(v * 255) for v in c); return (r << 16) | (g << 8) | b
        if len(c) == 4:
            C, M, Y, K = c
            return (int(255 * (1 - C) * (1 - K)) << 16) | (int(255 * (1 - M) * (1 - K)) << 8) | int(255 * (1 - Y) * (1 - K))
    except Exception:
        pass
    return 0


def _page_clusters(page):
    """Every letter as it is drawn on the page, with its marks (ـً ـّ …) and the extra letters of a joined shape
    (لا، لم …) kept with it, so nothing comes out swapped or lost. Returns them in drawing order."""
    out, marks, rd = [], [], [None]

    def unknown(bb):  # a joined shape with no letter code in the file: take its letters from the page's own text
        if rd[0] is None:
            rd[0] = [c for blk in page.get_text("rawdict")["blocks"] if blk.get("type") == 0
                     for l in blk["lines"] for sp in l["spans"] for c in sp["chars"]]
        yc = (bb[1] + bb[3]) / 2
        got = [c["c"] for c in rd[0] if abs((c["bbox"][1] + c["bbox"][3]) / 2 - yc) < 3 and _AR_LET.match(c["c"] or "") and (
            (abs(c["bbox"][0] - bb[0]) < 0.3 and abs(c["bbox"][2] - bb[2]) < 0.3)
            or (c["bbox"][2] - c["bbox"][0] < 0.05 and bb[0] - 0.3 <= c["origin"][0] <= bb[2] + 0.3)
            or (c["bbox"][0] >= bb[0] - 0.3 and c["bbox"][2] <= bb[2] + 0.3 and c["bbox"][2] - c["bbox"][0] > 0.05))]
        if "ل" in got and len(got) == 2 and any(x in "اأإآ" for x in got):
            return "ل" + next(x for x in got if x in "اأإآ")
        return "".join(got)

    for sp in page.get_texttrace():
        style = (round(sp.get("size", 0), 1),
                 bool(re.search(r"bold|black|heavy|semibold|demi", sp.get("font", ""), re.I)) or bool(sp.get("flags", 0) & 16),
                 _rgb(sp))
        for u, gid, org, bb in sp["chars"]:
            ch = chr(u) if u > 0 else ""
            if gid == -1 and out:
                out[-1]["t"] += ch
                continue
            if _AR_MARK.match(ch):
                marks.append((ch, org[0]))
                continue
            x0, y0, x1, y1 = bb
            if ch == "\ufffd":
                ch = unknown(bb)
            if _ICON.search(ch or "x") or not ch:
                ch = " "
            cl = {"t": ch, "x0": x0, "x1": x1, "y0": y0, "y1": y1, "st": style, "sz": sp.get("size", 10)}
            if marks:  # in a right-to-left run a mark is drawn just before its letter
                mine = "".join(m for m, x in marks if x0 - 1.5 <= x <= x1 + 1.5)
                rest = "".join(m for m, x in marks if not (x0 - 1.5 <= x <= x1 + 1.5))
                if rest and out:
                    out[-1]["t"] += rest
                cl["t"] += mine
                marks = []
            if out and out[-1]["t"] == cl["t"] and abs(out[-1]["x0"] - x0) < 1 and abs(out[-1]["y0"] - y0) < 1:
                continue  # the same letter drawn twice (fake bold)
            out.append(cl)
    if marks and out:
        out[-1]["t"] += "".join(m for m, _ in marks)
    return out


def _logical(tokens, rtl):
    """Visual order → reading order for one cell: numbers and English words inside an Arabic line are put back
    left to right, and mirrored brackets are turned the right way."""
    if not rtl:
        out, i = [], 0
        while i < len(tokens):
            if _AR_ANY.search(tokens[i]):
                j = i
                while j + 1 < len(tokens) and not _LTR_CH.search(tokens[j + 1]) and (
                        _AR_ANY.search(tokens[j + 1]) or any(_AR_ANY.search(x) for x in tokens[j + 2:j + 4])):
                    j += 1
                while j > i and not _AR_ANY.search(tokens[j]):
                    j -= 1
                out.extend(reversed(tokens[i:j + 1])); i = j + 1
            else:
                out.append(tokens[i]); i += 1
        return "".join(out)
    strong = [bool(_LTR_CH.search(t)) and not _AR_ANY.search(t) for t in tokens]
    out, i = [], 0
    while i < len(tokens):
        if strong[i] or (tokens[i] in "%٪$€" and ((i + 1 < len(tokens) and strong[i + 1]) or (i and strong[i - 1]))):
            j = i
            def bridge(j):  # a « / » « , » « : » between two parts of the same number or English phrase
                if tokens[j + 1] not in " ,.:/-٫٬&":
                    return False
                for m in range(j + 2, min(j + 5, len(tokens))):
                    if _AR_ANY.search(tokens[m]):
                        return False
                    if strong[m]:
                        return True
                return False
            while j + 1 < len(tokens) and not _AR_ANY.search(tokens[j + 1]) and (
                    strong[j + 1] or tokens[j + 1] in "%٪$€" or bridge(j)):
                j += 1
            while j > i and not strong[j] and tokens[j] not in "%٪$€":
                j -= 1
            out.extend(reversed(tokens[i:j + 1])); i = j + 1
        else:
            out.append(tokens[i]); i += 1
    t = "".join(out)
    first = re.search(r"[()\[\]{}]", t)
    if first and first.group() in ")]}":
        t = t.translate(_MIRROR)
    return t


def _fix_text(t):
    t = re.sub(r"\s+([\u064B-\u065F\u0670])", r"\1", t)          # تغ ّير → تغيّر
    t = re.sub(r"\s+([.،:؛,؟!])", r"\1", t)                      # كذا . → كذا.
    t = re.sub(r"([(\[])\s+", r"\1", t); t = re.sub(r"\s+([)\]])", r"\1", t)
    t = re.sub(r"ح\s?ـ?\s?/\s?", "حساب ", t)                     # حـ/المشتريات → حساب المشتريات
    t = re.sub(r"ر\s?\.\s?س\b\.?", "ريال", t)
    t = re.sub(r"[%٪](\d+(?:[,.]\d+)*)", r"\1%", t)                # %10 → 10%
    t = re.sub(r"\s*[←⬅→➜➔⟵⟶]\s*", "، ثم ", t)
    t = t.replace("ـ", "")
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]", "", t)   # ⭐ 💡 … are not read aloud
    return re.sub(r"\s{2,}", " ", t).strip()


def _rows(page, page_rtl=True):
    """The page's lines from top to bottom; each line read right to left (left to right on an English line),
    and split into cells where there is a wide gap (a table)."""
    rows = []
    for w in sorted(_page_clusters(page), key=lambda w: (w["y0"] + w["y1"]) / 2):
        if not w["t"].strip() and rows:
            pass
        yc, h = (w["y0"] + w["y1"]) / 2, w["y1"] - w["y0"]
        for r in reversed(rows[-6:]):
            if abs(r["y"] - yc) < 0.45 * max(h, r["h"]):
                r["w"].append(w); r["y0"] = min(r["y0"], w["y0"]); r["y1"] = max(r["y1"], w["y1"])
                break
        else:
            rows.append({"y": yc, "h": h, "w": [w], "y0": w["y0"], "y1": w["y1"]})
    rows.sort(key=lambda r: r["y"])
    for r in rows:
        ws = [w for w in r["w"]]
        ar = sum(len(_AR_ANY.findall(w["t"])) for w in ws)
        r["rtl"] = ar > 0 and (page_rtl or ar >= sum(len(re.findall(r"[A-Za-z]", w["t"])) for w in ws))
        ws.sort(key=lambda w: -(w["x0"] + w["x1"]) if r["rtl"] else (w["x0"] + w["x1"]))
        cells, cur, prev = [], [], None
        for w in ws:
            if prev is not None:
                gap = (prev["x0"] - w["x1"]) if r["rtl"] else (w["x0"] - prev["x1"])
                if gap > 2.2 * max(r["h"], 6):
                    cells.append(cur); cur = []
                elif gap > 0.18 * max(w["sz"], 4) and cur and cur[-1]["t"] != " " and w["t"] != " ":
                    cur.append({"t": " ", "x0": w["x1"], "x1": w["x1"], "st": {}})
            if w["t"] == " " and (not cur or cur[-1]["t"] == " "):
                prev = w; continue
            cur.append(w); prev = w
        cells.append(cur)
        r["cells"] = []
        for c in cells:
            real = [w for w in c if w["t"].strip()]
            if not real:
                continue
            r["cells"].append({"x": (min(w["x0"] for w in real) + max(w["x1"] for w in real)) / 2,
                               "x0": min(w["x0"] for w in real), "x1": max(w["x1"] for w in real),
                               "t": _fix_text(_logical([w["t"] for w in c], r["rtl"]))})
        st = {}
        for w in ws:
            if w["t"].strip() and isinstance(w["st"], tuple):
                st[w["st"]] = st.get(w["st"], 0) + len(w["t"])
        r["st"] = st
    return [r for r in rows if r["cells"]]


def _style_of(st):
    if not st:
        return (0, False, 0), 0
    k = max(st, key=st.get)
    return k, st[k] / max(1, sum(st.values()))


def _far_color(a, b):
    return max(abs(((a >> s) & 255) - ((b >> s) & 255)) for s in (16, 8, 0)) > 60


def _table_lines(run, body, rtl=True):
    """Table rows → sentences a listener understands. A data table (numbers) is read row by row:
    «البند: العمود القيمة، العمود القيمة.»; a number in brackets is a negative amount, an empty cell is skipped.
    Side-by-side lists and text columns are read column by column, the right one first."""
    head = max(run, key=lambda r: len(r["cells"]))
    edge = (lambda c: c["x1"]) if rtl else (lambda c: c["x0"])
    cols = [edge(c) for c in head["cells"]]
    grid = []
    for r in run:
        slot = [""] * len(cols)
        for c in r["cells"]:
            k = min(range(len(cols)), key=lambda k: abs(cols[k] - edge(c)))
            slot[k] = (slot[k] + " " + c["t"]).strip()
        grid.append({"c": slot, "r": r})
    emph0 = lambda st: st[0] >= body[0] * 1.15 or (st[1] and not body[1]) or _far_color(st[2], body[2])
    while len(grid) > 1 and grid[1]["r"]["st"] and _style_of(grid[1]["r"]["st"])[0] == _style_of(grid[0]["r"]["st"])[0] \
            and emph0(_style_of(grid[0]["r"]["st"])[0]) and sum(1 for c in grid[1]["c"] if c) < sum(1 for c in grid[0]["c"] if c):
        grid[0] = {"c": [(a + " " + b).strip() for a, b in zip(grid[0]["c"], grid[1]["c"])], "r": grid[0]["r"]}  # a title on two lines
        del grid[1]
    mark = lambda c: re.sub(r"^\s*(\d{1,3}\s*[-.)]|[-–*])\s*", "", c)
    first_style = _style_of(grid[0]["r"]["st"])[0]
    next_style = _style_of(grid[1]["r"]["st"])[0] if len(grid) > 1 else first_style
    values = [mark(c) for g in grid[1:] for c in g["c"][1:] if c]
    numeric = bool(values) and sum(1 for v in values if re.search(r"\d", v)) >= max(1, 0.3 * len(values))
    head_row = len(grid) > 1 and sum(1 for c in grid[0]["c"] if c) >= 2 and not any(re.search(r"\d", c) for c in grid[0]["c"]) and (
        numeric or first_style != next_style)
    header = grid[0]["c"] if head_row else None
    rows = grid[1:] if header else grid
    merged = []  # a wrapped cell line (empty first cell, no numbers) belongs to the row it is closest to
    for k, g in enumerate(rows):
        if merged and not g["c"][0] and not any(re.search(r"\d", c) for c in g["c"]):
            nxt = rows[k + 1] if k + 1 < len(rows) else None
            gap_prev = g["r"]["y0"] - merged[-1]["r"]["y1"]
            gap_next = (nxt["r"]["y0"] - g["r"]["y1"]) if nxt and nxt["c"][0] else 1e9
            if gap_prev <= gap_next:
                merged[-1]["c"] = [(a + " " + b).strip() for a, b in zip(merged[-1]["c"], g["c"])]
                merged[-1]["r"] = dict(merged[-1]["r"], y1=g["r"]["y1"])
                continue
            if nxt is not None:
                nxt["c"] = [(b + " " + a).strip() for a, b in zip(nxt["c"], g["c"])]
                continue
        merged.append({"c": list(g["c"]), "r": g["r"]})
    rows = [g["c"] for g in merged]
    if not rows:
        return [c for c in (header or []) if c]
    filled = [c for row in rows for c in row if c]
    listy = bool(filled) and sum(1 for c in filled if _LIST_START.match(c)) >= 0.8 * len(filled)
    col0 = [row[0] for row in rows if row[0]]
    rest = [c for row in rows for c in row[1:] if c]
    avg = lambda xs: sum(map(len, xs)) / max(1, len(xs))
    labelled = bool(col0) and bool(rest) and avg(col0) <= 30 and avg(rest) > 1.3 * avg(col0)
    head_is_title = header is not None and (first_style != body)
    end = lambda t: t if t.endswith(_ENDS) else t + "."
    out = []
    uneven = any(not c for row in rows for c in row)  # one column longer than the other: two separate lists
    if not numeric and (listy or not labelled or uneven):
        for k in range(len(cols)):
            if header and header[k]:
                out.append(("# " + header[k].rstrip(".:،")) if head_is_title else end(header[k]))
            out.extend(end(row[k]) for row in rows if k < len(row) and row[k])
        return out
    if header and header[0] and not numeric:
        out.append(end(header[0]))
    if len(rows[0]) > 2 and all(re.fullmatch(r"\d{1,3}[.)-]?", row[0] or "1") for row in rows):  # a numbering column
        rows = [row[1:] for row in rows]; header = header[1:] if header else None
    for row in rows:
        vals = [re.sub(r"^\(([\d,.]+)\)$", r"سالب \1", v) for v in row]
        label, parts = vals[0], []
        for k in range(1, len(vals)):
            if vals[k] and vals[k] not in ("—", "-"):
                name = header[k] if header and k < len(header) and header[k] else ""
                parts.append(f"{name} {vals[k]}".strip())
        if label and parts:
            out.append(end(f"{label.rstrip(':')}: {'، '.join(p.rstrip('.') for p in parts)}"))
        elif label or parts:
            out.append(end("، ".join(([label] if label else []) + parts)))
    return out


def layer_pages(doc, n):
    """Reads each page from the PDF's own text: exact words and numbers, top to bottom, right to left, in under a
    second, with no assistant. Headings come only from how the page itself looks (a bigger font, bold or another
    colour than the body text). Returns {page: text} for the pages read, and the pages that need reading from
    their picture instead (scanned pages, broken text, or pages that are mostly pictures)."""
    pages, need, styles = {}, [], {}
    img_pages, soft_rows = {}, {}
    for i in range(n):
        try:
            for info in doc[i].get_image_info(xrefs=True):
                img_pages.setdefault(info.get("xref") or id(info), set()).add(i)
        except Exception:
            pass
    shared = {x for x, ps in img_pages.items() if n >= 3 and len(ps) >= max(2, 0.5 * n)}  # logos, page backgrounds
    all_rows = {}
    for i in range(n):
        pg = doc[i]
        try:
            probe = pg.get_text("text")
            page_rtl = len(_AR_ANY.findall(probe)) >= len(re.findall(r"[A-Za-z]", probe))
            rows = _rows(pg, page_rtl)
            for r in rows:
                r["page_rtl"] = page_rtl
        except Exception:
            need.append(i + 1); continue
        text = " ".join(c["t"] for r in rows for c in r["cells"])
        letters = len(_AR_LET.findall(text)) + len(re.findall(r"[A-Za-z]", text))
        ar_words = re.findall(r"[\u0621-\u064A]+", text)
        broken = (len(re.findall(r"[À-ÿ]", text)) > 0.1 * max(1, letters)
                  or (len(ar_words) > 20 and sum(1 for w in ar_words if len(w) == 1) > 0.25 * len(ar_words)))
        area = abs(pg.rect)
        pic = 0.0
        try:
            for info in pg.get_image_info(xrefs=True):
                if (info.get("xref") or 0) in shared:
                    continue
                pic += abs(fitz_rect(info["bbox"]) & pg.rect)
        except Exception:
            pass
        if broken or letters < 25 or pic > 0.3 * area:
            if letters >= 25 or pic > 0.05 * area:   # a truly blank page is just skipped
                need.append(i + 1)
            if not broken and letters >= 25:
                soft_rows[i + 1] = rows
            continue
        all_rows[i + 1] = rows
        for r in rows:
            for k, v in r["st"].items():
                styles[k] = styles.get(k, 0) + v
    if not all_rows and not soft_rows:
        return pages, need, {}
    for rows in soft_rows.values():
        for r in rows:
            for k, v in r["st"].items():
                styles[k] = styles.get(k, 0) + v
    body = max(styles, key=styles.get)
    seen = {}
    for rows in all_rows.values():
        for t in {re.sub(r"\d+", "#", " ".join(c["t"] for c in r["cells"])) for r in rows}:
            seen[t] = seen.get(t, 0) + 1
    repeated = {t for t, k in seen.items() if len(all_rows) >= 3 and k >= max(3, 0.4 * len(all_rows)) and len(t) < 70}
    soft = {}
    for pno, rows in list(all_rows.items()) + list(soft_rows.items()):
        lines, para, prev, i = [], None, None, 0
        def flush():
            nonlocal para
            if para:
                lines.append(para)
            para = None
        while i < len(rows):
            r = rows[i]
            flat = " ".join(c["t"] for c in r["cells"]).strip()
            if (not flat or re.fullmatch(r"[\-–—\s]*(صفحة\s*)?[\d٠-٩]{1,4}(\s*(/|من)\s*[\d٠-٩]{1,4})?[\-–—\s]*", flat)
                    or re.sub(r"\d+", "#", flat) in repeated):
                i += 1; continue
            if len(r["cells"]) >= 2:
                rtl = r.get("page_rtl", True)
                edge_of = lambda q: [c["x1"] if rtl else c["x0"] for c in q["cells"]]
                emph = lambda q: (lambda st: st[0] >= body[0] * 1.15 or (st[1] and not body[1]) or _far_color(st[2], body[2]))(_style_of(q["st"])[0])
                edges = list(edge_of(r))
                spans = [(c["x0"], c["x1"]) for c in r["cells"]]
                j = i + 1
                while j < len(rows):
                    q = rows[j]
                    gap, hmax = q["y0"] - rows[j - 1]["y1"], max(q["h"], rows[j - 1]["h"])
                    if len(q["cells"]) >= 2:
                        limit = 1.6 * hmax
                        if j == i + 1 and len(edge_of(r)) == len(edge_of(q)) and all(
                                abs(x - y) < 20 for x, y in zip(edge_of(r), edge_of(q))):
                            limit *= 2  # the titles row of two side-by-side lists sits a little higher
                        if gap >= limit:
                            break
                        edges.extend(edge_of(q)); spans.extend((c["x0"], c["x1"]) for c in q["cells"]); j += 1
                        continue
                    # a single line that lines up under one of the columns (a list longer than the one next to it)
                    e = edge_of(q)[0]
                    wrapped_title = j == i + 1 and emph(q) and emph(r) and _style_of(q["st"])[0] == _style_of(r["st"])[0]
                    c0 = q["cells"][0]
                    inside = any(a - 15 <= c0["x0"] and c0["x1"] <= b + 15 for a, b in spans)  # stays inside one column
                    if gap < 1.6 * hmax and (not emph(q) or wrapped_title) and len(r["cells"]) >= 2 and inside and min(abs(e - x) for x in edges) < 20:
                        j += 1
                        continue
                    break
                flush()
                lines.extend(_table_lines(rows[i:j], body, rtl))
                prev, i = None, j
                continue
            (size, bold, color), share = _style_of(r["st"])
            heading = (share >= 0.7 and len(flat) <= 90 and not flat.endswith(("،", ","))
                       and (size >= body[0] * 1.15 or (bold and not body[1]) or _far_color(color, body[2])))
            if heading:
                flush(); lines.append("# " + flat.rstrip(".:،")); prev = None; i += 1
                continue
            join = (para is not None and prev is not None and not para.endswith(_ENDS)
                    and not _LIST_START.match(flat) and r["y0"] - prev["y1"] < 0.9 * max(prev["h"], r["h"])
                    and abs(size - _style_of(prev["st"])[0][0]) <= 0.15 * max(size, 1))
            if join:
                para += " " + flat
            else:
                flush(); para = flat
            prev = r; i += 1
        flush()
        txt = "\n".join(l for l in lines if l.strip())
        if txt.strip():
            (soft if pno in soft_rows else pages)[pno] = txt
    return pages, need, soft


def fitz_rect(b):
    import fitz
    return fitz.Rect(b)


def has_ocr():
    try:
        import Vision  # noqa: F401  (only on the Mac)
        return True
    except Exception:
        return False


def tess_ok():
    return bool(shutil.which("tesseract"))


def tess_ocr(path):
    """Free text recognizer that runs on the server itself (no outside service): fine for printed pages, weak on handwriting."""
    try:
        r = subprocess.run(["tesseract", str(path), "-", "-l", "ara+eng", "--psm", "3"], capture_output=True, text=True, timeout=180)
        return r.stdout
    except Exception:
        return ""


DOC_OCR_RULES = """أنت قارئ محترف يجهّز نص صفحات ليُقرأ بصوت بشري لمستمع لا يرى الصفحة.
النص التالي مستخرج آلياً من صور الصفحات بقارئ نصوص، ففيه أخطاء في الحروف والأرقام ورموز زائدة، وقد تتداخل أعمدة الجداول أو يختلف ترتيبها.
المطلوب لكل صفحة:
1. صحّح الكلمات الخاطئة بحسب السياق، واحذف الرموز والحروف الزائدة التي لا معنى لها، ولا تخترع معلومة غير موجودة، ولا تخمّن رقماً غير واضح.
2. اقرأ المستند العربي من اليمين لليسار صفاً صفاً، ورتّب الكلام ترتيباً منطقياً مفهوماً بالسماع. حوّل الجداول إلى جمل كاملة: اسم البند ثم قيمته.
3. كل سطر جملة واحدة تامة تنتهي بنقطة. العنوان البارز فقط يبدأ بالعلامة # ثم مسافة.
4. اكتب الرموز كلمات (% = بالمئة، - بين رقمين = إلى). الأرقام تبقى أرقاماً.
5. تجاهل أرقام الصفحات المنفردة والترويسات المتكررة.
صيغة الإخراج: لكل صفحة سطر === الصفحة N === ثم نصها، بلا أي مقدمة أو شرح."""


def ocr_then_groq(job, pages, n):
    """Plan B for files when Google's assistant is busy: read each page on the server, then let Groq fix and arrange it."""
    from concurrent.futures import ThreadPoolExecutor
    texts, done = {}, [0]

    def read(p):
        t = local_clean(norm_ar(tess_ocr(p["path"]))).strip()
        done[0] += 1
        job["stage"] = f"نقرأ الصفحات بطريقة بديلة ({done[0]} من {n})"
        job["progress"] = 0.15 + 0.55 * done[0] / n
        return p["n"], t

    with ThreadPoolExecutor(max_workers=2) as ex:
        for k, t in ex.map(read, pages):
            if t:
                texts[k] = t
    if not texts:
        raise RuntimeError("empty")
    groups, cur, size = [], [], 0
    for k in sorted(texts):
        if cur and size + len(texts[k]) > 1800:
            groups.append(cur)
            cur, size = [], 0
        cur.append(k)
        size += len(texts[k])
    if cur:
        groups.append(cur)
    out = {}
    job["stage"] = "نرتّب الصفحات…"

    def arrange(g):
        body = "\n\n".join(f"=== الصفحة {k} ===\n{texts[k]}" for k in g)
        prompt = (DOC_OCR_RULES + "\n\n" + body)
        try:
            return {x["n"]: x for x in parse_pages(groq_chat(prompt, budget=240, max_tokens=min(5000, 600 + len(body))), g)
                    if x["n"] in g and x["text"].strip()}
        except ClaudeUnavailable as e:
            alog(f"[groq-chat] pages {g[0]}-{g[-1]} not arranged: {e!r}"[:160])
            return {}

    with ThreadPoolExecutor(max_workers=2) as ex:
        for got in ex.map(arrange, groups):
            out.update(got)
    arranged = len(out)
    for k in sorted(texts):
        if k not in out:
            out[k] = {"n": k, "text": texts[k]}
    return [out[k] for k in sorted(out)], arranged


def ocr_image(path):
    """macOS built-in text recognition (Arabic + English), lines in reading order."""
    try:
        import Vision
        from Foundation import NSURL
    except Exception:
        return ""
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    req.setRecognitionLanguages_(["ar-SA", "en-US"])
    req.setUsesLanguageCorrection_(True)
    h = Vision.VNImageRequestHandler.alloc().initWithURL_options_(NSURL.fileURLWithPath_(str(path)), None)
    if not h.performRequests_error_([req], None)[0]:
        return ""
    items = []
    for o in req.results() or []:
        bb = o.boundingBox()
        c = o.topCandidates_(1)
        if c and len(c):
            items.append((bb.origin.y + bb.size.height / 2, bb.origin.x, bb.size.height, str(c[0].string())))
    items.sort(key=lambda t: -t[0])
    lines, cur = [], []
    for it in items:
        if cur and abs(cur[-1][0] - it[0]) > max(0.006, 0.5 * min(cur[-1][2], it[2])):
            lines.append(cur)
            cur = []
        cur.append(it)
    if cur:
        lines.append(cur)
    out = []
    for ln in lines:
        rtl = any("؀" <= ch <= "ۿ" for t in ln for ch in t[3])
        ln.sort(key=lambda t: -t[1] if rtl else t[1])
        out.append(" ".join(t[3] for t in ln))
    return "\n".join(out)


def local_clean(text):
    lines = []
    for ln in text.splitlines():
        t = re.sub(r"\s+", " ", ln).strip()
        if not t:
            continue
        if re.fullmatch(r"[-–—\s]*(صفحة|page)?\s*[0-9٠-٩]+\s*(من|of)?\s*[0-9٠-٩]*[-–—\s]*", t, re.I):
            continue
        lines.append(t)
    return "\n".join(lines)


def parse_pages(text, nums):
    out, cur = [], None
    for line in text.splitlines():
        m = re.match(r"^\s*=+\s*الصفحة\s*([0-9٠-٩]+)\s*=+\s*$", line)
        if not m and re.match(r"^\s*=+\s*الصفحة\s*[^=]*=+\s*$", line):
            continue  # a stray page-title line (e.g. roman numerals): never part of the text
        if m:
            n = int(m.group(1).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
            cur = {"n": n, "lines": []}
            out.append(cur)
        elif cur is not None:
            cur["lines"].append(line)
        elif line.strip():
            cur = {"n": nums[0], "lines": [line]}
            out.append(cur)
    return [{"n": p["n"], "text": "\n".join(p["lines"]).strip()} for p in out if "\n".join(p["lines"]).strip()]


def gemini_models():
    """Ask Google which models this key can use right now (names change when old versions are retired),
    and order them: the regular «flash» ones first (more accurate reading), then «flash-lite» as a fallback when busy."""
    import requests

    if _MODEL_CACHE["list"] and time.time() - _MODEL_CACHE["at"] < 3600:
        return _MODEL_CACHE["list"]
    found = []
    try:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params={"pageSize": 200},
                         headers={"x-goog-api-key": GEMINI_KEY}, timeout=30)
        for m in r.json().get("models", []):
            name = m.get("name", "").replace("models/", "")
            if "generateContent" not in m.get("supportedGenerationMethods", []) or "flash" not in name:
                continue
            if any(w in name for w in ("image", "tts", "audio", "live", "embedding", "thinking", "exp")):
                continue
            found.append(name)
    except Exception as e:
        print("[assistant] could not list models:", repr(e)[:200], flush=True)

    def rank(n):
        ver = [int(x) for x in re.findall(r"\d+", n)[:2]] + [0, 0]
        return ("lite" in n, "preview" in n, -ver[0], -ver[1], "latest" not in n, n)

    found.sort(key=rank)
    lst = list(dict.fromkeys([m for m in (os.environ.get("GEMINI_MODEL", ""),) if m] + found + GEMINI_MODELS))
    _MODEL_CACHE.update(at=time.time(), list=lst)
    print("[assistant] models:", ", ".join(lst[:6]), flush=True)
    return lst


ASSIST_LOG = []
EXHAUSTED = {}  # version name -> time until which its free limit is considered used up


def alog(msg):
    print(msg, flush=True)
    ASSIST_LOG.append(time.strftime("%H:%M:%S ") + msg)
    del ASSIST_LOG[:-30]


def ask_gemini(prompt, image_path=None, image_paths=None, audio_paths=None, timeout=None, budget=150, rounds=4, retry_busy=True):
    """One request to Google's free Gemini assistant; tries the next model name if one is unknown,
    and waits a little when the free limit is hit for a moment."""
    import base64
    import requests

    parts = [{"text": prompt}]
    for ip in ([image_path] if image_path else []) + list(image_paths or []):
        mime = "image/png" if str(ip).lower().endswith(".png") else "image/jpeg"
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(Path(ip).read_bytes()).decode()}})
    for ap in audio_paths or []:
        parts.append({"inline_data": {"mime_type": "audio/mp3", "data": base64.b64encode(Path(ap).read_bytes()).decode()}})
    def body_for(model, level):
        cfg = {"temperature": 0.2}
        if level:  # reading and arranging text needs almost no «thinking»; skipping it makes the answer much faster
            cfg["thinkingConfig"] = {"thinkingBudget": 0} if model.startswith("gemini-2") else {"thinkingLevel": level}
        return {"contents": [{"role": "user", "parts": parts}], "generationConfig": cfg}

    start = time.time()

    def left():
        return budget - (time.time() - start)

    def ask_model(model):
        """One version: the answer text, or (reason, busy) when it can't answer now."""
        levels = ["minimal", "low", None]  # least thinking first; step down only if this version refuses the setting
        last = "?"
        for attempt in range(6):
            if left() < 5:
                return ("out of time", False)
            t0 = time.time()
            try:  # a version that is slow today is skipped instead of making the reader wait minutes
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                  headers={"x-goog-api-key": GEMINI_KEY}, json=body_for(model, levels[0]),
                                  timeout=(10, max(5, min(timeout or (120 if "lite" in model else 75), left()))))
            except requests.exceptions.RequestException as e:
                alog(f"[assistant] {model} no answer ({time.time() - t0:.0f}s): {type(e).__name__}")
                return ("timeout", True)
            alog(f"[assistant] {model} {r.status_code} in {time.time() - t0:.0f}s ({levels[0]})")
            if r.status_code == 400 and levels[0] and "think" in r.text.lower():
                levels.pop(0)  # this version doesn't accept that setting: ask again with the next one
                continue
            if r.status_code == 404:
                EXHAUSTED[model] = time.time() + 86400  # this version no longer exists: stop asking it
                return (f"model {model} not found", False)
            if r.status_code == 429:
                body = r.text
                if "PerDay" in body or "per day" in body.lower():
                    EXHAUSTED[model] = time.time() + 3 * 3600  # today's free limit is used up: skip it for hours
                    alog(f"[assistant] {model}: daily limit used up")
                    return ("daily limit", False)
                m = re.search(r'"retryDelay":\s*"(\d+)', body)
                wait = min(int(m.group(1)) if m else 15, 40)
                EXHAUSTED[model] = time.time() + wait  # too many requests this minute: rest it a few seconds
                alog(f"[assistant] {model}: per-minute limit, rest {wait}s | {body[:160]!r}")
                return ("minute limit", True)
            if r.status_code in (500, 503):
                last = f"busy {r.status_code}"
                alog(f"[assistant] {model} says: {r.text[:140]!r}")
                if attempt >= 1 or not retry_busy or time.time() - t0 > 15:  # slow «busy» answers: don't wait for a second one
                    return (last, True)  # still busy after one retry: try the next version
                time.sleep(2)
                continue
            if r.status_code != 200:
                raise ClaudeUnavailable(f"gemini {r.status_code}: {r.text[:200]}")
            try:
                return "".join(x.get("text", "") for x in r.json()["candidates"][0]["content"]["parts"] if not x.get("thought"))
            except Exception:
                return ("empty", True)
        return (last, True)

    last = "no version available"
    for rnd in range(rounds):  # Google sometimes says «busy» for every version at once: wait a little and go round again
        busy, soonest = False, None
        for model in gemini_models():
            until = EXHAUSTED.get(model, 0)
            if until > time.time():  # resting (limit hit) or gone: don't waste time asking it now
                if until - time.time() < 60:
                    busy, soonest = True, min(soonest or until, until)
                continue
            got = ask_model(model)
            if isinstance(got, str):
                return got
            last, b = got
            busy = busy or b
        if not busy or rnd == rounds - 1 or left() < 20:
            break
        wait = max(5, min(40, (soonest - time.time()) if soonest else 10 * (rnd + 1)))
        wait = min(wait, max(0, left() - 15))
        alog(f"[assistant] all versions busy: waiting {wait:.0f}s, round {rnd + 2}")
        time.sleep(wait)
    raise ClaudeUnavailable(f"gemini failed: {last}")


def prepare_worker(job, src: Path, name: str, use_claude: bool):
    import fitz

    try:
        work = src.parent
        is_pdf = src.suffix.lower() == ".pdf"
        job["stage"] = "نفتح الملف…"
        if is_pdf:
            try:
                doc = fitz.open(str(src))
                total = 0 if doc.needs_pass else doc.page_count
            except Exception:  # an empty or damaged file
                total = 0
            if not total:
                raise RuntimeError("bad_pdf")
            n = min(total, MAX_PAGES)
            job["stage"] = "نقرأ نص الملف…"
            try:
                layer, need, soft = layer_pages(doc, n)
            except Exception as e:
                print("[layer]", repr(e)[:300], flush=True)
                layer, need, soft = {}, list(range(1, n + 1)), {}
            pages = []
            for k, pno in enumerate(need):  # only these pages are turned into pictures for the assistant
                job["stage"] = f"نجهّز الصفحة {pno} من {n}"
                job["progress"] = 0.02 + 0.13 * k / max(1, len(need))
                pg = doc[pno - 1]
                pix = pg.get_pixmap(dpi=200)
                img = work / f"page-{pno}.jpg"
                pix.save(str(img), jpg_quality=88)  # much smaller than PNG: uploads faster, same clarity for reading
                pages.append({"n": pno, "img": img.name, "raw": soft.get(pno) or page_text(pg)})
        else:
            layer, soft = {}, {}
            total = n = 1
            pages = [{"n": 1, "img": src.name, "raw": ""}]

        done_layer = [{"n": k, "text": v} for k, v in sorted(layer.items())]
        result, note, engine = [], "", ("layer" if done_layer else "local")
        if pages and not use_claude and not has_ocr():
            # the box was unticked, but this server has no page reader of its own: a page with its own text keeps
            # that text, and a page that is only a picture still goes to the assistant instead of coming back empty
            result.extend({"n": p["n"], "text": soft[p["n"]]} for p in pages if p["n"] in soft)
            pages = [p for p in pages if p["n"] not in soft]
            use_claude = True
        if use_claude and pages:
            try:
                # every page goes to Claude at the same time (one request per page), so two pages
                # take about as long as one instead of twice as long
                from concurrent.futures import ThreadPoolExecutor

                def one_page(p):
                    if GEMINI_KEY:  # online server: Google's free assistant reads the page image directly
                        parts = [PROMPT_RULES, "", f"الصورة المرفقة هي الصفحة {p['n']}. اقرأها بعناية."]
                    else:          # the Mac: the Claude assistant linked to this computer
                        parts = [PROMPT_RULES, "", "استخدم أداة Read لفتح صورة الصفحة التالية، واقرأها بعناية:",
                                 f"- الصفحة {p['n']}: {p['img']}"]
                    if p["raw"]:
                        parts.append("\nللمساعدة فقط: هذا النص المستخرج آلياً من نفس الصفحة (قد يكون ترتيبه أو اتجاهه خاطئاً، والمرجع هو الصورة؛ استفد منه في دقة الأرقام والإملاء):")
                        parts.append(f"=== نص آلي للصفحة {p['n']} ===\n{p['raw'][:6000]}")
                    prompt = "\n".join(parts)
                    out = ask_gemini(prompt, work / p["img"], **QUICK) if GEMINI_KEY else run_claude(prompt, work, job)
                    got = parse_pages(out, [p["n"]])
                    if not got:
                        raise ClaudeUnavailable("empty")
                    for g in got:
                        g["n"] = p["n"]
                    return got

                # small files: split into up to 3 requests that run at once (faster); big files: 8 pages per request
                # (a 27-page file = 4 requests, so Google's per-minute and daily free limits are not hit)
                GEMINI_BATCH = max(1, min(8, -(-len(pages) // 3)))
                # with a plan B ready, Google gets one quick try instead of waiting through its busy spells
                QUICK = dict(budget=90, timeout=45, rounds=1, retry_busy=False) if (GROQ_KEY and tess_ok() and not has_ocr() and len(pages) <= 4) else {}

                def page_block(batch):
                    nums = [p["n"] for p in batch]
                    parts = [PROMPT_RULES, "",
                             f"الصور المرفقة هي الصفحات التالية بالترتيب: {'، '.join(map(str, nums))}. "
                             "اقرأ كل صفحة بعناية على حدة، وأخرج لكل صفحة عنوانها === الصفحة N === ثم نصها، "
                             "ولا تدمج صفحتين ولا تتخطَّ أي صفحة."]
                    for p in batch:
                        if p["raw"]:
                            parts.append(f"\nللمساعدة فقط، نص آلي للصفحة {p['n']} (قد يكون ترتيبه خاطئاً، والمرجع هو الصورة):\n{p['raw'][:4000]}")
                    out = ask_gemini("\n".join(parts), image_paths=[work / p["img"] for p in batch], **QUICK)
                    got = {g["n"]: g for g in parse_pages(out, nums) if g["n"] in nums and g["text"].strip()}
                    for p in batch:  # a page that came back missing or empty is read again, alone
                        if p["n"] not in got:
                            for g in one_page(p):
                                got[p["n"]] = g
                    return [got[p["n"]] for p in batch if p["n"] in got]

                if GEMINI_KEY:
                    batches = [pages[b:b + GEMINI_BATCH] for b in range(0, len(pages), GEMINI_BATCH)]
                    job["stage"] = f"المساعد الذكي يقرأ الصفحات المصوّرة ({len(pages)})"
                    left = []
                    with ThreadPoolExecutor(max_workers=min(3, len(batches))) as ex:  # up to 3 requests at once
                        futs = [(b, ex.submit(page_block, b)) for b in batches]
                        for k, (b, f) in enumerate(futs):
                            try:
                                got = f.result()
                            except ClaudeUnavailable as e:  # keep the pages that did come back
                                got = []
                                LAST_AI_ERROR[0] = re.sub(r"(key=|AIza|AQ\.)[\w.-]+", "***", repr(e))[:300]
                            result.extend(got)
                            have = {g["n"] for g in got}
                            left.extend(p for p in b if p["n"] not in have)
                            job["progress"] = 0.15 + 0.8 * (k + 1) / len(batches)
                            job["stage"] = f"جهزت {min((k + 1) * GEMINI_BATCH, len(pages))} من {len(pages)} صفحات"
                    pages = left
                    if pages:
                        raise ClaudeUnavailable("some_pages")
                    pages_to_do = []
                else:
                    pages_to_do = pages

                done = [0]
                job["stage"] = f"المساعد الذكي يقرأ الصفحات كلها مع بعض ({n})"
                with ThreadPoolExecutor(max_workers=max(1, min(6, len(pages_to_do)))) as ex:
                    futs = [ex.submit(one_page, p) for p in pages_to_do]
                    for f in futs:
                        result.extend(f.result())
                        done[0] += 1
                        job["progress"] = 0.15 + 0.8 * done[0] / len(pages)
                        job["stage"] = f"جهزت {done[0]} من {n} صفحات"
                engine = "claude"
            except ClaudeUnavailable as e:
                print("[assistant]", repr(e)[:300], flush=True)
                if str(e) != "some_pages":
                    LAST_AI_ERROR[0] = re.sub(r"(key=|AIza|AQ\.)[\w.-]+", "***", repr(e))[:300]
                if not GEMINI_KEY:
                    result = []
                # a page with pictures that also has its own text keeps that text (only the pictures are missed)
                for p in list(pages):
                    if p["n"] in soft:
                        result.append({"n": p["n"], "text": soft[p["n"]]})
                        pages.remove(p)
                        note = "بعض الصفحات فيها صور، والمساعد كان زحمة، فقرأنا كلامها المكتوب بس بدون اللي داخل الصور."
                if pages and GEMINI_KEY and not has_ocr():
                    if GROQ_KEY and tess_ok() and len(pages) <= 4:
                        # the free server reads about a page a minute: plan B only for a few scanned pages
                        for p in pages:
                            p["path"] = work / p["img"]
                        got, arranged = ocr_then_groq(job, pages, n)
                        result.extend(got)
                        note = ("المساعد الأساسي كان زحمة، فقرأنا الصفحات المصوّرة بطريقة بديلة. الكلام المطبوع يكون جيد، "
                                "بس الجداول وخط اليد ممكن تكون أقل دقة. تقدر تعيد التجهيز بعد شوي للحصول على أفضل قراءة.")
                        if not arranged:
                            note = "المساعد الذكي كان زحمة، فقرأنا الصفحات المصوّرة بدون ترتيب. أعد التجهيز بعد شوي للحصول على أفضل قراءة."
                        engine = "ocr"
                        pages = []
                    elif result or done_layer:
                        note = (f"الصفحات المصوّرة ({'، '.join(str(p['n']) for p in pages)}) ما قدرنا نقرأها الحين "
                                "لأن المساعد زحمة. أعد التجهيز بعد شوي عشان تنقرأ.")
                        pages = []
                    else:
                        # no reliable way to read the page pictures here: say so clearly instead of reading nonsense
                        raise RuntimeError("ai_busy")
                elif pages:
                    note = "تعذّر التجهيز الذكي هذه المرة، فقُرئت الصفحات كما هي." if GEMINI_KEY else ("Claude غير مربوط في هذا الجهاز، فقُرئت الصفحات كما هي بدون تجهيز محاسبي للجداول والقيود. "
                            "شغّل ملف «ربط Claude» مرة واحدة ثم أعد التحويل للحصول على أفضل قراءة.") if str(e) in ("login", "not_found") else \
                           "تعذّر التجهيز عن طريق Claude هذه المرة، فقُرئت الصفحات كما هي."
        if pages and not (use_claude and engine == "claude"):
            # Local reading of the remaining page pictures (the Mac's own text recognition)
            for k, p in enumerate(pages):
                if job["cancel"]:
                    raise RuntimeError("cancelled")
                job["stage"] = f"نقرأ الصفحة {p['n']} من {n}"
                job["progress"] = 0.15 + 0.8 * k / len(pages)
                txt = soft.get(p["n"]) or local_clean(norm_ar(ocr_image(work / p["img"]) or ""))
                if txt.strip():
                    result.append({"n": p["n"], "text": txt})
        result = sorted(done_layer + [r for r in result if r["n"] not in layer], key=lambda r: r["n"])
        if not result:
            raise RuntimeError("empty")
        if total > MAX_PAGES:
            note = (note + " " if note else "") + f"قُرئت أول {MAX_PAGES} صفحة من {total}."
        transcript = "\n\n".join(f"=== الصفحة {p['n']} ===\n{p['text']}" for p in result)
        job["result"] = {"name": name, "text": transcript, "note": note, "engine": engine}
        job["progress"] = 1.0
        job["status"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e) if str(e) in ("cancelled", "bad_pdf", "empty", "timeout", "ai_busy") else "failed"
        job["detail"] = repr(e)[:400]
    finally:  # the uploaded file is not kept on the server
        shutil.rmtree(src.parent, ignore_errors=True)


# ---------------------------------------------------------------- password (only on the online server)
PUBLIC = {"/login", "/og.png", "/icon.png", "/apple-touch-icon.png", "/favicon.png", "/manifest.json", "/health"}


@app.get("/health")
def health():
    """The free alarm knocks here every few minutes so the online server never falls asleep."""
    return {"ok": True}


def _abs_images(html, request):
    """Link previews (WhatsApp and others) need the full address of the preview image."""
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return html.replace('content="/og.png"', f'content="{proto}://{host}/og.png"') if host else html


def _token():
    return hashlib.sha256(("hams:" + APP_PASSWORD).encode()).hexdigest()


LOGIN_PAGE = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>همس</title>
<meta property="og:title" content="همس"><meta property="og:description" content="يقرأ لك… ويكتب عنك">
<meta property="og:image" content="/og.png"><meta name="twitter:card" content="summary_large_image">
<link rel="icon" href="/favicon.png"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Aref+Ruqaa:wght@700&family=IBM+Plex+Sans+Arabic:wght@400;500&display=swap">
<style>*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#07060d;color:#f4efe6;font-family:'IBM Plex Sans Arabic',sans-serif;
background-image:radial-gradient(45% 45% at 50% 35%,rgba(233,180,76,.18),transparent 70%)}
form{width:min(360px,90vw);text-align:center}.w{font-family:'Aref Ruqaa';font-weight:700;font-size:96px;line-height:1.5;display:inline-block;padding:.5em .15em .1em;margin-top:-.6em;transform:rotate(-6deg);
background:linear-gradient(90deg,#f3c766,#e2557a);-webkit-background-clip:text;background-clip:text;color:transparent}
p{color:#8d8798;margin:0 0 22px}input{width:100%;height:50px;border-radius:14px;border:1px solid rgba(255,255,255,.16);background:rgba(255,255,255,.04);color:#f4efe6;font:inherit;font-size:17px;padding:0 16px;text-align:center}
button{margin-top:12px;width:100%;height:50px;border:0;border-radius:999px;background:#e9b44c;color:#07060d;font:inherit;font-weight:600;font-size:17px;cursor:pointer}
.err{color:#ff8a7a;margin-top:12px;min-height:1.5em}</style></head><body>
<form method="post" action="/login"><div class="w">همس</div><p>يقرأ لك… ويكتب عنك</p>
<input type="password" name="password" placeholder="كلمة السر" autofocus aria-label="كلمة السر"><button type="submit">ادخل</button><div class="err">%ERR%</div></form></body></html>"""


@app.middleware("http")
async def password_gate(request: Request, call_next):
    if not APP_PASSWORD or request.url.path in PUBLIC or request.cookies.get("hams") == _token():
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "login"}, status_code=401)
    return HTMLResponse(_abs_images(LOGIN_PAGE.replace("%ERR%", ""), request))


@app.post("/login")
def login(password: str = Form("")):
    if not APP_PASSWORD or password.strip() != APP_PASSWORD:
        return HTMLResponse(LOGIN_PAGE.replace("%ERR%", "كلمة السر غير صحيحة"), status_code=401)
    r = RedirectResponse("/", status_code=303)
    r.set_cookie("hams", _token(), max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=True)
    return r


# the word «همس» as preview image and icons
for _name in ("og.png", "icon.png", "apple-touch-icon.png", "favicon.png"):
    def _serve(_n=_name):
        return FileResponse(ROOT / "static" / _n, headers={"Cache-Control": "public, max-age=86400"})
    app.add_api_route("/" + _name, _serve, methods=["GET"])


@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "همس", "short_name": "همس", "description": "يقرأ لك… ويكتب عنك", "lang": "ar", "dir": "rtl",
                         "display": "standalone", "background_color": "#07060d", "theme_color": "#07060d",
                         "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png"},
                                   {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"}]})


# ---------------------------------------------------------------- voice → text
AUDIO_EXT = (".mp3", ".m4a", ".wav", ".aac", ".ogg", ".oga", ".opus", ".webm", ".mp4", ".3gp", ".amr",
             ".flac", ".caf", ".mpeg", ".mpga", ".wma", ".mov")
MAX_AUDIO_MIN = 90

VOICE_STYLES = {
    "tidy": "مرتّب: اكتب كل ما قيل بنفس كلمات المتكلم وبنفس ترتيبه، واحذف فقط الحشو والتلعثم والتكرار (مثل: يعني، امم، إيه، اللي هو، "
            "والكلمة أو الجملة التي يعيدها المتكلم مرتين)، وضع علامات الترقيم (، . ؟ :) في مكانها. لا تلخّص ولا تعِد الصياغة ولا تحذف أي معلومة "
            "أو اسم أو حكم أو مثال أو رقم: النص المرتّب يكون قريباً جداً من طول الكلام الأصلي بعد حذف الحشو فقط.",
    "short": "مختصر: نفس الكلام المرتّب بنفس الفقرات والعناوين وبكلمات المتكلم، لكن مختصر إلى نحو نصف طوله: احذف الحشو والتكرار وعبارات الحمد والدعاء المتكررة وقليل الفائدة، وأبقِ المعلومات المهمة. بدون نقاط.",
    "summary": "مرتّب مع ملخص: نفس الكلام المرتّب بنفس الفقرات والعناوين وبكلمات المتكلم، لكن أقصر قليلاً (نحو ثلثي طوله): احذف الحشو والتكرار وعبارات الحمد والدعاء المتكررة وقليل الفائدة، وأبقِ كل معلومة مهمة. بدون نقاط.",
    "verbatim": "حرفي: اكتب كل كلمة كما قيلت بالضبط، بما فيها التكرار والحشو، وأضف علامات الترقيم فقط.",
}
VOICE_LANGS = {
    "spoken": "اكتب الكلام بلهجته كما قيل بنفس كلمات المتكلم (مثل: ما يصير، يجيب، رجعته، كلمته، شوي)، ولا تحوّل أي كلمة إلى الفصحى، لكن بإملاء عربي سليم.",
    "fusha": "حوّل الكلام إلى فصحى مبسّطة وواضحة، مع الحفاظ على المعنى والمصطلحات وأسلوب الشرح.",
}


def voice_prompt(style, lang):
    return f"""أنت كاتب محترف يفرّغ تسجيلاً صوتياً بالعربية (محاضرة أو شرح أو ملاحظات أو حديث) إلى نص مكتوب سليم ومرتّب ترتيباً ممتازاً.

الأسلوب المطلوب: {VOICE_STYLES.get(style, VOICE_STYLES['tidy'])}
اللغة: {VOICE_LANGS.get(lang, VOICE_LANGS['spoken'])}

القواعد:
1. لا تضف معلومة ولا رأياً ليس في التسجيل.
2. الفقرات: اجمع كل الجمل المتتالية التي تتكلم عن نفس الفكرة أو نفس الشخص في فقرة واحدة متصلة (عادةً من 2 إلى 6 جمل)، ولا تجعل كل جملة قصيرة في سطر وحدها. ضع عنواناً قصيراً فقط عند انتقال واضح إلى موضوع جديد (مثل: الانتقال للكلام عن شخص آخر أو محور آخر)، والعنوان مأخوذ من الكلام نفسه (مثل اسم الشخص).
3. المصطلحات الإنجليزية اكتبها بالإنجليزية بإملاء صحيح، والأرقام أرقاماً.
4. إذا تكلم شخص آخر غير المتكلم الأساسي (مثل سؤال من طالب) فابدأ فقرته بكلمة «سؤال:» أو «مداخلة:».
5. الجزء غير المسموع اكتبه: [غير واضح]. لا تخمّن.
6. انتبه للإملاء ولا تسقط حرفاً من أي كلمة، وانقل أسماء الأشخاص كما وردت.

صيغة الإخراج (مهمة جداً): كل سطر يبدأ بوقت بدايته في التسجيل بين قوسين مربعين بالأرقام اللاتينية بالشكل [دقائق:ثواني] مثل [03:12] (أو [ساعات:دقائق:ثواني] بعد الساعة الأولى)،
ثم إما عنوان بالشكل: # العنوان، أو نص الفقرة كاملة في نفس السطر.
مثال:
[00:00] # المقدمة
[00:04] نص الفقرة الأولى.
لا مقدمة ولا خاتمة ولا أي تنسيق آخر."""


def audio_seconds(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, text=True, timeout=60)
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def parse_voice(out, dur):
    segs = []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line or line.startswith("```"):
            continue
        m = re.match(r"^\[?\s*(\d{1,2})\s*:\s*(\d{1,2})(?:\s*:\s*(\d{1,2}))?\s*\]?\s*:?\s*(.*)$", line)
        if m:
            a, b, c, rest = m.groups()
            t = int(a) * 3600 + int(b) * 60 + int(c) if c else int(a) * 60 + int(b)
        else:
            t, rest = (segs[-1]["t"] if segs else 0), line
        rest = rest.strip()
        if not rest:
            continue
        head = rest.startswith("#")
        if head:
            rest = rest.lstrip("#").strip()
        if not rest:
            continue
        rest = re.sub(r"^[-–•*]\s+", "• ", rest)  # summary points
        if dur:
            t = min(t, int(dur))
        if not m and segs and not head and not segs[-1]["h"]:
            segs[-1]["x"] += " " + rest  # a paragraph that went on to a second line
            continue
        segs.append({"t": t, "h": head, "x": rest})
    return segs


LATIN_SAID = {"hello": "هلا", "hi": "هاي", "hey": "هاي", "ok": "أوكي", "okay": "أوكي", "bye": "باي", "yes": "يس", "no": "نو",
              "thanks": "ثانكس", "sorry": "سوري", "please": "بليز", "wow": "واو"}


def fix_latin(t):
    """Words the recognizer wrote in English letters although they were said in Arabic speech (e.g. «هلا» → Hello)."""
    return re.sub(r"[A-Za-z]+", lambda m: LATIN_SAID.get(m.group(0).lower(), m.group(0)), t)


def sm_transcribe(path, dur=0.0, vocab=None, job=None):
    """Speechmatics: hears Saudi Arabic far better than the others. Returns [(start_seconds, sentence), ...]."""
    import requests
    cfg = {"type": "transcription", "transcription_config": {"language": "ar", "operating_point": "enhanced"}}
    if vocab:  # the user's recurring words and names: the recognizer listens for them
        cfg["transcription_config"]["additional_vocab"] = [{"content": w} for w in vocab[:500]]
    hdr = {"Authorization": f"Bearer {SM_KEY}"}
    t0 = time.time()
    with open(path, "rb") as fh:
        r = requests.post(f"{SM_URL}/jobs", headers=hdr, files={"data_file": (Path(path).name, fh)},
                          data={"config": json.dumps(cfg)}, timeout=(10, 300))
    if r.status_code not in (200, 201):
        raise ClaudeUnavailable(f"speechmatics {r.status_code}: {r.text[:160]}")
    jid = r.json().get("id")
    SM_SECONDS[0] += dur or 0
    deadline = time.time() + 90 + (dur or 600) * 0.8
    while True:
        time.sleep(1.5)
        if job and job.get("cancel"):  # stopped by the user: their side drops the recording too
            try:
                requests.delete(f"{SM_URL}/jobs/{jid}", params={"force": "true"}, headers=hdr, timeout=15)
            except Exception:
                pass
            raise RuntimeError("cancelled")
        st = requests.get(f"{SM_URL}/jobs/{jid}", headers=hdr, timeout=30).json().get("job", {}).get("status")
        if st == "done":
            break
        if st in ("rejected", "deleted", "expired") or time.time() > deadline:
            raise ClaudeUnavailable(f"speechmatics job {st}")
    d = requests.get(f"{SM_URL}/jobs/{jid}/transcript", params={"format": "json-v2"}, headers=hdr, timeout=60).json()
    alog(f"[speechmatics] heard in {time.time() - t0:.0f}s")
    raw, cur, start = [], "", None
    for x in d.get("results") or []:
        alt = (x.get("alternatives") or [{}])[0]
        w = (alt.get("content") or "").strip()
        if not w:
            continue
        if x.get("type") == "punctuation" or x.get("attaches_to") == "previous":
            cur += w
        else:
            if start is None:
                start = float(x.get("start_time") or 0)
            cur = (cur + " " + w).strip()
        if x.get("is_eos") or (x.get("type") == "punctuation" and w in ".?!؟"):
            if cur.strip():
                raw.append((start or 0.0, cur.strip()))
            cur, start = "", None
    if cur.strip():
        raw.append((start or 0.0, cur.strip()))
    raw = [(t, fix_latin(x)) for t, x in raw]
    try:  # delete the recording from their side straight away
        requests.delete(f"{SM_URL}/jobs/{jid}", headers=hdr, timeout=15)
    except Exception:
        pass
    if not raw:
        raise ClaudeUnavailable("empty")
    return raw


WHISPER_MODELS = ["whisper-large-v3"]  # the faster «turbo» skips whole stretches of Saudi speech: not used
WHISPER_REST = {}
# phrases the recognizer sometimes invents on silence or at the end of a piece
JUNK = re.compile(r"ترجمة\s+نانسي|نانسي\s+قنقر|اشترك(?:وا)?\s+في\s+القناة|شكرا\s+(?:لكم\s+)?(?:على\s+)?(?:ل?المشاهدة|للمتابعة)|"
                  r"لا\s+تنس(?:وا)?\s+الاشتراك|^\s*موسيقى\s*$|تفريغ\s+.{0,20}قنقر|subscribe|subtitles", re.I)


def cut_points(path, dur, target=60.0, lo=40.0, hi=80.0):
    """Split points every ~40 seconds, each placed in a natural pause of the speech when there is one."""
    pauses = []
    try:
        r = subprocess.run(["ffmpeg", "-i", str(path), "-af", "silencedetect=n=-32dB:d=0.35", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=300)
        st = None
        for line in r.stderr.splitlines():
            m = re.search(r"silence_start: ([\d.]+)", line)
            if m:
                st = float(m.group(1))
            m = re.search(r"silence_end: ([\d.]+)", line)
            if m and st is not None:
                pauses.append((st + float(m.group(1))) / 2)
                st = None
    except Exception:
        pass
    cuts, last = [0.0], 0.0
    while dur - last > hi:
        cands = [x for x in pauses if last + lo <= x <= last + hi]
        nxt = min(cands, key=lambda x: abs(x - last - target)) if cands else last + target
        cuts.append(nxt)
        last = nxt
    return cuts + [dur]


def _whisper_piece(path):
    import requests
    last = ""
    for attempt in range(8):
        now = time.time()
        free = [m for m in WHISPER_MODELS if WHISPER_REST.get(m, 0) <= now]
        if not free:
            wait = min(WHISPER_REST.values()) - now
            if wait > 61:  # today's allowance is used up: no point in waiting
                raise ClaudeUnavailable("groq daily limit")
            time.sleep(max(0.5, wait))
            continue
        model = free[attempt % len(free)]
        try:
            with open(path, "rb") as fh:
                r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions",
                                  headers={"Authorization": f"Bearer {GROQ_KEY}"},
                                  files={"file": (Path(path).name, fh)},
                                  data={"model": model, "language": "ar", "response_format": "verbose_json", "temperature": "0"},
                                  timeout=(10, 90))
        except requests.exceptions.RequestException as e:
            last = type(e).__name__
            continue
        if r.status_code == 200:
            return [(float(x.get("start", 0)), (x.get("text") or "").strip()) for x in r.json().get("segments") or []]
        last = f"{r.status_code}: {r.text[:120]}"
        if r.status_code == 429:
            wait = _reset_secs(r.headers.get("retry-after", "")) or _reset_secs(r.headers.get("x-ratelimit-reset-requests", "")) or 10
            WHISPER_REST[model] = time.time() + min(wait, 1800) + 0.3
        elif r.status_code >= 500:
            time.sleep(1.5)
        else:
            break
    raise ClaudeUnavailable(f"groq failed: {last}")


def groq_transcribe(path, dur=0.0, job=None):
    """Groq's free speech recognizer. The recording is cut into ~40-second pieces at pauses (on long audio the
    recognizer sometimes skips whole stretches), and all pieces are heard at once. Returns [(start_seconds, text), ...]."""
    from concurrent.futures import ThreadPoolExecutor
    dur = dur or audio_seconds(path)
    if dur <= 150 and Path(path).stat().st_size < 24 * 1024 * 1024 and \
            Path(path).suffix.lower() in (".m4a", ".mp3", ".wav", ".webm", ".ogg", ".flac", ".mp4", ".mpeg", ".mpga", ".opus"):
        t0 = time.time()
        segs = _whisper_piece(path)  # short: one piece, sent as it is (no converting on the slow server)
        alog(f"[groq] heard whole file in {time.time() - t0:.1f}s")
        raw = [(t, JUNK.sub("", x).strip(" .،")) for t, x in segs]
        raw = [(t, x) for t, x in raw if x]
        if raw:
            return raw
    cuts = cut_points(path, dur)
    folder = Path(path).parent
    pieces = []
    for k in range(len(cuts) - 1):
        if job and job.get("cancel"):
            raise RuntimeError("cancelled")
        a, b = cuts[k], cuts[k + 1]
        if b - a < 0.4:
            continue
        out = folder / f"piece-{Path(path).stem}-{k}.flac"  # lossless: compressed audio made the recognizer miss names and words
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(path),
                        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "flac", str(out)], capture_output=True, timeout=120)
        if out.exists() and out.stat().st_size > 500:
            pieces.append((a, out))
    if not pieces:
        raise RuntimeError("bad_audio")
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=min(8, len(pieces))) as ex:
        results = list(ex.map(lambda pc: _whisper_piece(pc[1]), pieces))
    alog(f"[groq] heard {len(pieces)} pieces in {time.time() - t0:.1f}s")
    raw = []
    for (a, _), segs in zip(pieces, results):
        for t, x in segs:
            x = JUNK.sub("", x).strip(" .،")
            if x and not (raw and raw[-1][1] == x):  # the recognizer also repeats a line at a piece's end
                raw.append((a + t, x))
    if not raw:
        raise ClaudeUnavailable("empty")
    return raw


GROQ_CHAT_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]  # «qwen» allows only ~1000 written words a minute: too little
GROQ_REST = {}  # model -> time until its per-minute free limit has room again


def _reset_secs(v):
    """«20.98s», «1m26.4s», «495ms» → seconds."""
    v = (v or "").strip()
    if not v:
        return 0.0
    if v.endswith("ms") and "m" not in v[:-2]:
        return float(v[:-2]) / 1000
    m = re.match(r"(?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?$", v)
    if not m:
        try:
            return float(v)
        except ValueError:
            return 10.0
    h, mi, se = m.groups()
    return int(h or 0) * 3600 + int(mi or 0) * 60 + float(se or 0)


def smart_chat(prompt, budget=90, max_tokens=6000, effort="medium", temperature=0.2):
    """The writing jobs (spelling, word choice, summary): Groq's big assistant first; if its daily limit is used up,
    Google's assistant (one quick try, no waiting); only then Groq's smaller one, whose writing is weaker."""
    try:
        # waits at most ~10 seconds for it when it is busy this minute; then the next one answers
        return groq_chat(prompt, budget=12, max_tokens=max_tokens, effort=effort,
                         models=["openai/gpt-oss-120b"], temperature=temperature)
    except ClaudeUnavailable as e:
        alog(f"[groq-chat] big assistant unavailable: {e!r}"[:140])
    if GEMINI_KEY:
        try:
            out = ask_gemini(prompt, budget=45, timeout=45, rounds=1, retry_busy=False)
            if out and out.strip():
                alog("[assistant] written by google")
                return out
        except ClaudeUnavailable as e:
            alog(f"[assistant] google unavailable: {e!r}"[:140])
    return groq_chat(prompt, budget=max(20, budget * 0.5), max_tokens=max_tokens, effort=effort,
                     models=["openai/gpt-oss-20b"], temperature=temperature)


def groq_chat(prompt, budget=90, max_tokens=8000, effort="low", models=None, temperature=0.2):
    """Groq's free text assistants (very fast). Each has a small per-minute limit, so requests are spread over all of them."""
    import requests
    start, last = time.time(), "?"
    order = models or GROQ_CHAT_MODELS
    while time.time() - start < budget:
        for model in order:
            if GROQ_REST.get(model, 0) > time.time():
                continue
            body = {"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": temperature, "max_tokens": max_tokens}
            if "gpt-oss" in model:
                body["reasoning_effort"] = effort
            elif "qwen" in model:
                body["reasoning_effort"] = "none"  # a short answer: no «thinking» (its written-words limit is small)
            t0 = time.time()
            try:
                r = requests.post("https://api.groq.com/openai/v1/chat/completions", json=body,
                                  headers={"Authorization": f"Bearer {GROQ_KEY}"},
                                  timeout=(10, max(10, min(120, budget - (time.time() - start)))))
            except requests.exceptions.RequestException as e:
                last = type(e).__name__
                GROQ_REST[model] = time.time() + 5
                alog(f"[groq-chat] {model} no answer: {last}")
                continue
            alog(f"[groq-chat] {model} {r.status_code} in {time.time() - t0:.1f}s")
            if r.status_code == 200:
                try:
                    txt = r.json()["choices"][0]["message"]["content"] or ""
                except Exception:
                    txt = ""
                txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S).strip()
                if txt:
                    return txt
                last = "empty"
                fin = (r.json().get("choices") or [{}])[0].get("finish_reason")
                alog(f"[groq-chat] {model} empty answer ({fin})")
                GROQ_REST[model] = time.time() + 3
                continue
            last = f"{r.status_code}: {r.text[:120]}"
            if r.status_code == 429:
                wait = _reset_secs(r.headers.get("retry-after", "")) or _reset_secs(r.headers.get("x-ratelimit-reset-tokens", "")) or 15
                daily = "per day" in r.text or "TPD" in r.text or "RPD" in r.text
                # the daily limit: rest it until it really has room (the next assistant answers meanwhile)
                GROQ_REST[model] = time.time() + (wait if daily else min(wait, 70)) + 0.5
            elif r.status_code == 413:
                GROQ_REST[model] = time.time() + 20
            else:
                GROQ_REST[model] = time.time() + 5
        soonest = min([GROQ_REST.get(m, 0) for m in order])
        pause = max(0.5, soonest - time.time())
        if time.time() - start + pause >= budget:
            break
        time.sleep(pause)
    raise ClaudeUnavailable(f"groq chat failed: {last}")


CLEAN_PROMPT = """أمامك أسطر مرقّمة من تفريغ {kind} لتسجيل صوتي باللهجة السعودية.
لكل سطر اكتب رقمه ثم | ثم نفس كلمات السطر بالضبط وبنفس ترتيبها، مع تصحيح الإملاء والترقيم فقط:
- الإملاء: التاء المربوطة في آخر الكلمة (ملاحظه ← ملاحظة)، والهمزات (اذكر ← أذكر، انه ← أنه، الى ← إلى)، والألف المقصورة.
- الترقيم: ضع (؟) بعد السؤال، و(:) قبل كلام منقول فقط. لا تضف فواصل ولا نقاط داخل السطر، واترك علامة آخر السطر كما هي.
{fix}{alt}ممنوع: حذف أي كلمة أو تغييرها أو تبديلها بمرادف، وتحويل اللهجة للفصحى (اترك: هذي، أبيك، ما يجي، وحنا، شوي، إيه، اللي... كما هي)، وإضافة كلام أو تنوين أو تشكيل.
لا تكتب أي شيء آخر غير الأسطر.

الأسطر:
"""

SHAPE_PROMPT = """أمامك أسطر مرقّمة من تفريغ تسجيل صوتي باللهجة السعودية (ملاحظات أو محاضرة أو حديث).
النقاط في آخر الأسطر وُضعت آلياً عند كل وقفة صوت، فكثير منها في غير مكانه.
أعد JSON فقط بهذا الشكل:
{"headings": [{"line": 3, "title": "..."}], "paragraphs": [1, 8], "continues": [2, 5]}
- headings: كلما بدأ المتكلم الكلام عن شخص جديد، ضع عنواناً هو اسم الشخص كما ورد في الكلام (وهذا يشمل أول شخص). وإذا لم يكن الكلام عن أشخاص، فعنوان قصير من الكلام نفسه عند الانتقال لموضوع جديد واضح. "line" هو أول سطر في الكلام عنه. لا تضع عنواناً لجملة الترحيب في أول التسجيل ولا لجملة الشكر أو الدعاء في آخره، ولا عناوين عامة مثل: تحية، مقدمة، ملاحظة، صديقي، ختام.
- paragraphs: أرقام الأسطر التي تبدأ بها فقرة جديدة داخل كلام نفس الشخص أو الموضوع عند انتقال الفكرة. الفقرة من 2 إلى 6 أسطر عادةً. (أول سطر بعد كل عنوان يبدأ فقرة تلقائياً فلا تكرره.)
- continues: أرقام الأسطر التي انقطعت فيها الجملة في منتصفها ولم يكتمل معناها أبداً (مثل سطر ينتهي بـ «إن كان في» أو «قلت إنه» أو «بحكم»)، فتصير نقطتها فاصلة. هذه قليلة عادةً، والسطر الذي معناه مكتمل لا تضعه هنا حتى لو كان الكلام بعده عن نفس الموضوع.

الأسطر:
"""
HARAKAT = re.compile(r"[ً-ْٰ]")


def _skeleton(t):
    return [x for x in (_skeleton_word(w) for w in (t or "").split()) if x]


def _skeleton_word(w):
    w = HARAKAT.sub("", w)
    w = re.sub("[أإآٱ]", "ا", w).replace("ة", "ه").replace("ى", "ي").replace("ؤ", "و").replace("ئ", "ي").replace("ـ", "")
    return "".join(re.findall(r"[ء-ي0-9A-Za-z]+", w))


ALT_RULE = ("- تحت كل سطر يوجد سطر يبدأ بـ «ب:» فيه سماع ثانٍ لنفس الكلام من برنامج آخر. السماع الثاني فيه أخطاء أكثر عموماً، "
            "لكنه أحياناً يصيب كلمة أخطأ فيها السطر الأساسي. إذا كانت كلمة في السطر الأساسي لا تناسب المعنى، وفي «ب» كلمة في نفس "
            "الموضع تناسب المعنى بوضوح (مثل: «الربع الماضي» وفي ب «الاربع الماضي» ← الأربعاء الماضي، أو «الظهر» وفي ب «الظاهر»)، فخذ "
            "كلمة «ب» بإملاء صحيح. لا تأخذ من «ب» أي شيء آخر، ولا تكتب سطر «ب» في جوابك.\n")


def keep_words(orig, cleaned, accurate, alt=""):
    """Take the assistant's spelling and punctuation, but never its word changes: word by word, anything it dropped or
    changed comes back exactly as heard, and nothing it added is kept."""
    import difflib
    o = orig.split()
    c = HARAKAT.sub("", cleaned).split()
    ok, ck = [_skeleton_word(w) for w in o], [_skeleton_word(w) for w in c]
    # words the second hearing had (and spoken variants of them: «الاربع» ← «الأربعاء»)
    alt_sk = {_skeleton_word(w) for w in (alt or "").split()}
    alt_sk |= {w + "ا" for w in alt_sk} | {w + "اء" for w in alt_sk} | {w.rstrip("اء") for w in alt_sk}

    def from_alt(words):
        return all((not _skeleton_word(w)) or _skeleton_word(w) in alt_sk for w in words)
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ok, ck, autojunk=False).get_opcodes():
        if tag == "equal":
            out += c[j1:j2]
        elif tag in ("replace", "delete"):
            if tag == "replace" and alt and from_alt(c[j1:j2]) and (j2 - j1) <= (i2 - i1) + 1:
                out += c[j1:j2]  # taken from the second hearing, which got this word right
            elif not accurate and tag == "replace" and (i2 - i1) == (j2 - j1) == 1:
                out += c[j1:j2]  # the weaker recognizer: a single misheard word may be corrected
            else:
                out += o[i1:i2]
        else:  # inserted: only punctuation is welcome
            out += [w for w in c[j1:j2] if not ck[j1 + c[j1:j2].index(w)]]
    return " ".join(out)


def drop_fillers(t):
    """«يعني» and hesitation sounds as filler (not «وش يعني؟»)."""
    t = re.sub(r"(?<!وش )(?<!ايش )(?<!إيش )(?<!شو )(?<!ماذا )(?<!ما )\bيعني\b(?!\s*[؟?])[،,]?\s*", "", t)
    t = re.sub(r"\b(?:ام+|امم+|مم+|اه+|آه+|ااا+)\b[،,]?\s*", "", t)
    t = re.sub(r"(?<!\S)(\S+)( \1)+(?!\S)", r"\1", t)  # a word said twice in a row
    t = re.sub(r"\s+([،,.؟?!:])", r"\1", re.sub(r"\s{2,}", " ", t))
    t = re.sub(r"([،,])\s*([.؟?!])", r"\2", t)
    t = re.sub(r"^[،,\s]+", "", t).strip()
    return t


DAYS = {"السبت", "الاحد", "الاثنين", "الثلاثاء", "الاربعاء", "الخميس", "الجمعه"}
SPOKEN_FIX = {"الاربع": "الأربعاء", "الربوع": "الأربعاء", "الثلوث": "الثلاثاء", "الخميسه": "الخميس"}  # spoken day names


def choose_words(raw, alts, budget, vocab=None):
    """Two hearings of the same sentence: every single word they disagree on becomes a short either/or question for the
    assistant («الربع» or «الاربع»?). It can only answer أ or ب, so nothing new can be written in."""
    import difflib
    known = {_skeleton_word(w) for v in (vocab or []) for w in v.split()}
    known |= DAYS  # days of the week: one hearing caught a day name → it is the day (e.g. «الربع» / «الأربعاء»)
    qs = []  # (line, word index in the main hearing, main word, other word, context)
    sure = []  # the second hearing has one of the user's own words: taken without asking
    for k, ((t, a), b) in enumerate(zip(raw, alts)):
        if not b:
            continue
        aw, bw = a.split(), b.split()
        ask, bsk = [_skeleton_word(w) for w in aw], [_skeleton_word(w) for w in bw]
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ask, bsk, autojunk=False).get_opcodes():
            if tag != "replace":
                continue
            # pair the differing words one to one (also inside a group: «الايام الظهر» / «الانيام الظاهر»)
            pairs = list(zip(range(i1, i2), range(j1, j2))) if (i2 - i1) == (j2 - j1) else \
                [(i1, j1)] if min(i2 - i1, j2 - j1) == 1 else []
            for ia, jb in pairs:
                if not (ask[ia] and bsk[jb]):
                    continue
                wa = aw[ia]
                wb = SPOKEN_FIX.get(re.sub(r"[^\u0621-\u064A]", "", bw[jb]), re.sub(r"[^\u0621-\u064A]", "", bw[jb]))
                sa, sb = _skeleton_word(wa), _skeleton_word(wb)
                if not wb or sa == sb or difflib.SequenceMatcher(None, sa, sb).ratio() < 0.5:
                    continue  # same word, or something unrelated (a different stretch of speech)
                if sb in known and sa not in known:
                    sure.append((k, ia, wa, wb, ""))
                    continue
                ctx = " ".join(aw[max(0, ia - 6):ia] + ["[" + wa + "]"] + aw[ia + 1:ia + 7])
                qs.append((k, ia, wa, wb, ctx))
    lines = [list(x.split()) for _, x in raw]

    def put(k, i, wb):
        lead = re.match(r"^[^\u0621-\u064A]*", lines[k][i]).group(0)
        tail = re.search(r"[^\u0621-\u064A]*$", lines[k][i]).group(0)
        lines[k][i] = lead + wb + tail  # keep the main hearing's punctuation around the word

    for k, i, wa, wb, _ in sure:
        put(k, i, wb)
    if not qs:
        return [(t, " ".join(w)) for (t, _), w in zip(raw, lines)]
    qs = qs[:60]
    prompt = ("هذه جمل من تسجيل صوتي باللهجة السعودية سمعها برنامجان، واختلفا في كلمة واحدة في كل جملة (بين القوسين المربعين). "
              "لكل رقم، اقرأ الجملة وفكّر: أي الكلمتين هي التي تجعل الجملة صحيحة ومفهومة؟ اكتب «أ» للأولى أو «ب» للثانية. "
              "لا تهتم بالإملاء (همزة أو تاء مربوطة)، المهم الكلمة نفسها. وإذا كانت الكلمتان صحيحتين بنفس الدرجة فاختر «أ».\n"
              "اكتب لكل رقم سطراً بالشكل: الرقم: أ أو الرقم: ب، ولا شيء غير ذلك.\n\n"
              + "\n".join(f"{n + 1}) «{q[4]}» ← أ: {q[2]} / ب: {q[3]}" for n, q in enumerate(qs)))
    try:
        out = smart_chat(prompt, budget=min(60, budget), max_tokens=5000, effort="medium",
                        temperature=0)  # the same answer every time
    except ClaudeUnavailable as e:
        alog(f"[groq-chat] word choice skipped: {e!r}"[:160])
        return [(t, " ".join(w)) for (t, _), w in zip(raw, lines)]
    pick = {}
    for line in out.splitlines():
        m = re.match(r"^\s*(\d+)\s*[):.\-]?\s*:?\s*([أاب])", line.strip())
        if m:
            pick[int(m.group(1)) - 1] = m.group(2) == "ب"
    changed = len(sure)
    for n, (k, i, wa, wb, _) in enumerate(qs):
        if pick.get(n):
            put(k, i, wb)
            changed += 1
    alog(f"[groq-chat] two hearings: {len(qs)} differences, {changed} taken from the second")
    return [(t, " ".join(w)) for (t, _), w in zip(raw, lines)]


def line_tidy(raw, style, accurate, budget, vocab=None, alts=None):
    """The speaker's own words: one assistant only fixes spelling and punctuation, another only says where the headings,
    paragraphs and real sentence ends are. Both run at the same time."""
    from concurrent.futures import ThreadPoolExecutor
    numbered = "\n".join(f"{i + 1}| {x}" for i, (t, x) in enumerate(raw))
    with_alt = "\n".join(f"{i + 1}| {x}" + (f"\nب: {alts[i]}" if alts and alts[i] else "") for i, (t, x) in enumerate(raw))
    clean_p = CLEAN_PROMPT.format(kind="دقيق" if accurate else "آلي", alt="", fix="" if accurate else
                                  "- إذا كانت كلمة بلا أي معنى في السياق بسبب خطأ السماع، فاكتب الكلمة الصحيحة المقصودة، فقط عند الوضوح التام.\n") + numbered
    shape_p = SHAPE_PROMPT + numbered

    def clean():
        got = {}
        try:
            # spelling needs the bigger assistant: it waits for it rather than taking the smaller one
            # spelling is simple: little «thinking», so it and the word choice fit the per-minute limit together
            for line in smart_chat(clean_p, budget=budget, max_tokens=4500, effort="low").splitlines():
                if line.strip().startswith("ب:"):
                    continue
                m = re.match(r"^\s*\[?(\d+)\]?\s*[|｜:.)-]\s*(.*)$", line.strip())
                if m and 0 <= int(m.group(1)) - 1 < len(raw):
                    got[int(m.group(1)) - 1] = m.group(2).strip()
        except ClaudeUnavailable as e:
            alog(f"[groq-chat] spelling skipped: {e!r}"[:160])
        return got

    def shape():
        try:
            # «qwen» answers this short layout question in about a second, and has its own separate limit
            txt = groq_chat(shape_p, budget=budget, max_tokens=900, effort="medium", temperature=0,
                            models=["qwen/qwen3.8-27b", "openai/gpt-oss-20b"])
            m = re.search(r"\{.*\}", txt, re.S)
            return json.loads(m.group(0)) if m else {}
        except Exception as e:
            alog(f"[groq-chat] shape skipped: {e!r}"[:160])
            return {}

    with ThreadPoolExecutor(max_workers=3) as ex:  # word choice, spelling and shape all at once
        fw = ex.submit(choose_words, raw, alts, budget, vocab) if alts else None
        fc, fs = ex.submit(clean), ex.submit(shape)
        got, sh = fc.result(), fs.result()
        chosen = fw.result() if fw else raw
    if not got and not sh:
        raise ClaudeUnavailable("line tidy: nothing came back")
    heads = {}
    said = {_skeleton_word(w) for _, x in raw for w in x.split()}
    said |= {w[1:] for w in said if w[:1] in "وفبل"}  # «وكذلك إبراهيم» still counts as «إبراهيم»
    for h in sh.get("headings") or []:
        try:
            k = int(h.get("line")) - 1
            title = HARAKAT.sub("", str(h.get("title") or "")).replace("_", " ").strip(" .:#")
            known = {_skeleton_word(w) for w in (vocab or [])}
            # a heading is a full name (two words or more) or one of the user's own words; a lone word like «تسميع» is not
            # its words must have been said (a name from the speech), never a title the assistant made up
            if all(_skeleton_word(w) in said for w in title.split()) and \
                    0 <= k < len(raw) and title and (len(title.split()) >= 2 or _skeleton_word(title) in known) and \
                    title not in ("تحية", "مقدمة", "ملاحظة", "ملاحظات", "ختام", "شكر", "صديقي"):
                heads[k] = title
        except Exception:
            pass
    starts = set()
    for v in sh.get("paragraphs") or []:
        try:
            starts.add(int(v) - 1)
        except Exception:
            pass
    cont = set()
    for v in sh.get("continues") or []:
        try:
            cont.add(int(v) - 1)
        except Exception:
            pass
    if len(cont) > 0.4 * len(raw):  # it marked nearly everything: not trustworthy, keep the full stops
        cont = set()
    segs, para, pstart, last = [], [], None, ""

    def flush():
        nonlocal para, pstart
        if para:
            segs.append({"t": int(pstart), "h": False, "x": " ".join(para)})
        para, pstart = [], None

    for k, (t, heard) in enumerate(raw):
        heard = chosen[k][1]  # the main hearing with the words picked from the second one
        txt = keep_words(heard, got[k], accurate) if k in got else heard
        if style != "verbatim":
            txt = drop_fillers(txt)
        lw, tw = set(_skeleton(last)), _skeleton(txt)
        short_repeat = 0 < len(tw) <= 4 and bool(lw) and all(w in lw or w.lstrip("وف") in lw for w in tw)  # «… إبراهيم الخليفي. إبراهيم الخليفي.»
        if not txt or not re.search(r"[؀-ۿA-Za-z0-9]", txt) or txt == last or (style != "verbatim" and short_repeat):
            continue
        last = txt
        if k in heads:
            flush()
            segs.append({"t": int(t), "h": True, "x": heads[k]})
        elif k in starts and len(para) >= 3 and len(" ".join(para)) >= 160:  # never cut a thought short
            flush()
        if k in cont and k + 1 < len(raw):  # the sentence goes on: its full stop becomes a comma
            txt = re.sub(r"[.]+$", "،", txt)
        elif not re.search(r"[.؟?!:،]$", txt):
            txt += "."
        if pstart is None:
            pstart = t
        para.append(txt)
    flush()
    # a heading over only a line of thanks at the end is not a section
    while len(segs) >= 2 and segs[-2]["h"] and not segs[-1]["h"] and len(segs[-1]["x"]) < 40:
        segs.pop(-2)
    # write heading names the way they are spelled in the text (with their hamza)
    body = " ".join(x["x"] for x in segs if not x["h"]).split()
    for x in segs:
        if x["h"]:
            n = len(x["x"].split())
            sk = [_skeleton_word(w) for w in x["x"].split()]
            for i in range(len(body) - n + 1):
                win = [re.sub(r"^[وفب]?(?=" + re.escape(sk[0][:1]) + ")", "", re.sub(r"[^\u0621-\u064A]", "", w)) for w in body[i:i + n]]
                if [_skeleton_word(w) for w in win] == sk:
                    x["x"] = " ".join(win)
                    break
    return segs


def align_alt(raw, second):
    """For each sentence of the main hearing, the second hearing's words from the same stretch of time."""
    if not second:
        return None
    starts = [t for t, _ in raw] + [10 ** 9]
    out = [[] for _ in raw]
    for t, x in second:
        k = max(0, next((i for i in range(len(raw)) if starts[i + 1] > t + 0.7), len(raw) - 1))
        out[k].append(x)
    return [" ".join(v) for v in out]


CONDENSE_PROMPT = """أمامك فقرات مرقّمة من تفريغ مرتّب لتسجيل صوتي باللهجة السعودية.
المطلوب: ملخص يمشي مع الكلام خطوة خطوة من البداية للنهاية بنفس الترتيب، فقرة مقابل كل فقرة.
- لكل فقرة: اذكر كل فكرة فيها بالترتيب في جملة كاملة واضحة، مع حذف الحشو والتكرار وعبارات الحمد والتسبيح والتحيات فقط. لا تتخطَّ أي فكرة أو معلومة مهمة (الأسماء، والملاحظات، والتقييمات، والأسباب، والأيام، والسور والأجزاء).
- إذا احتاجت الجملة فاعلاً واضحاً ليُفهم المعنى (مثل: عتبت على مين؟)، فاستخدم ما يدل عليه الكلام نفسه، ولا تضف معلومة جديدة.
- بنفس لهجة المتكلم وكلماته وبصيغة المتكلم (أنا، قلت، عتبت عليهم)، لا تتكلم عنه بصيغة الغائب، ولا نقاط.
- إملاء صحيح تماماً (الهمزات في أول الكلمة ووسطها، والتاء المربوطة)، وترقيم صحيح: نقطة في نهاية كل جملة، وفاصلة فقط داخل الجملة الطويلة.
- الطول: {how}.
اكتب لكل فقرة رقمها ثم | ثم ملخصها في سطر واحد. الفقرة التي كلها تحية أو دعاء أو شكر اكتب بعد رقمها: -
لا تكتب أي شيء آخر.

الفقرات:
"""
PRAISE = re.compile(r"(?:^|(?<=[\s،,.؟]))(?:و?اللهم لك الحمد(?: والمن[هة])?|و?ل?ل?ه? ?الحمد لله|ولله الحمد|و?سبحان الله|والله العظيم)(?=$|[\s،,.؟])[،,]?")


def _drop_praise(t):
    t = PRAISE.sub("", t)
    t = re.sub(r"\s{2,}", " ", t)
    t = re.sub(r"\s+([،,.؟?!:])", r"\1", t)
    t = re.sub(r"([،,])\s*([.؟?!])", r"\2", t)
    t = re.sub(r"(^|[.؟?!]\s*)[،,]\s*", r"\1", t)
    return t.strip()


def condense(segs, style):
    """«مرتّب مع ملخص» and «مختصر»: each tidy paragraph summarised in the speaker's own words, as complete sentences, in the
    same order and under the same headings. A paragraph whose summary brings in words that were never said stays tidy."""
    paras = [i for i, x in enumerate(segs) if not x["h"]]
    if not paras:
        return segs
    how = "نحو ثلث طول الفقرة، يبقى فيه المهم فقط" if style == "short" else "نحو ثلثي طول الفقرة"
    groups, cur, size = [], [], 0
    for i in paras:
        if cur and size + len(segs[i]["x"]) > 2400:
            groups.append(cur)
            cur, size = [], 0
        cur.append(i)
        size += len(segs[i]["x"])
    if cur:
        groups.append(cur)

    def one(g):
        prompt = CONDENSE_PROMPT.format(how=how) + "\n".join(f"{n + 1}| {segs[i]['x']}" for n, i in enumerate(g))
        try:  # the big assistant writes clearly; the second one only if its daily limit is used up
            txt = smart_chat(prompt, budget=90, max_tokens=7000, effort="medium")
            alog(f"[condense] answer: {len(txt)} characters")  # never the text itself: it is the user's
        except ClaudeUnavailable as e:
            alog(f"[groq-chat] condense skipped: {e!r}"[:160])
            return {}
        got = {}
        for line in txt.splitlines():
            m = re.match(r"^\W*(\d+)\W*?\s*[|｜:.)\-–]\s*(.*)$", line.strip())
            if m and 0 <= int(m.group(1)) - 1 < len(g):
                got[g[int(m.group(1)) - 1]] = HARAKAT.sub("", m.group(2)).strip().strip("*").strip()
        return got

    out = {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(2, len(groups))) as ex:
        for got in ex.map(one, groups):
            out.update(got)
    res = []
    for i, x in enumerate(segs):
        if x["h"]:
            res.append(x)
            continue
        new = out.get(i)
        if new in ("-", "—"):
            continue  # only a greeting, prayer or thanks
        said = set(_skeleton(x["x"]))
        nw = _skeleton(new or "")
        foreign = [w for w in nw if w not in said and w.lstrip("وفبل") not in said]
        if not nw or len(foreign) > max(3, int(len(nw) * 0.5)):  # nothing back, or a new story: keep the tidy paragraph
            alog(f"[condense] paragraph {i} kept as is ({'nothing back' if not nw else f'{len(foreign)}/{len(nw)} new words'})")
            new = x["x"]
        new = _drop_praise(new)
        words = re.findall(r"[\u0621-\u064A]+", new)
        if words and not all(w in ("لكن", "بس", "و", "يا", "يعني", "ف", "ثم", "هذا", "هذي", "طيب") for w in words):
            res.append({"t": x["t"], "h": False, "x": new if re.search(r"[.؟?!]$", new) else new + "."})
    # a heading left with nothing under it goes too
    return [x for k, x in enumerate(res) if not (x["h"] and (k + 1 >= len(res) or res[k + 1]["h"]))]


def groq_tidy(style, lang, raw, dur, job=None, accurate=False, vocab=None, alts=None):
    """Tidy a long recording in pieces (each fits the per-minute limit), all at once; then a short summary if asked."""
    from concurrent.futures import ThreadPoolExecutor
    chunks, cur, size, achunks, acur = [], [], 0, [], []
    limit = 2400  # one piece for a recording of a few minutes
    for i, seg in enumerate(raw):
        if cur and size + len(seg[1]) > limit:
            chunks.append(cur)
            achunks.append(acur)
            cur, size, acur = [], 0, []
        cur.append(seg)
        acur.append(alts[i] if alts else "")
        size += len(seg[1])
    if cur:
        chunks.append(cur)
        achunks.append(acur)
    base_style = "tidy" if style in ("summary", "short") else style  # a shorter text is made from the tidy one
    n = len(chunks)

    def one(k):
        if lang != "fusha" and base_style in ("tidy", "verbatim"):
            try:  # the speaker's own words, only cleaned (the way the user wants «مرتّب»)
                return line_tidy(chunks[k], base_style, accurate, budget=max(60, 25 * n), vocab=vocab,
                                 alts=achunks[k] if alts else None)
            except ClaudeUnavailable as e:
                alog(f"[groq-chat] line tidy fell back: {e!r}"[:160])
        prompt = tidy_prompt(base_style, lang, chunks[k], accurate)
        if n > 1:
            prompt += (f"\n\nهذا هو الجزء {k + 1} من {n} من نفس التسجيل: اكتب هذا الجزء فقط، "
                       + ("" if k == 0 else "ولا تبدأ بمقدمة، وضع عنواناً فقط إذا بدأ موضوع جديد فعلاً."))
        # more «thinking» understands the dialect better; on long recordings less, to stay inside the per-minute limit
        return parse_voice(groq_chat(prompt, budget=max(60, 25 * n), max_tokens=5000, effort="medium" if n <= 2 else "low"), dur)

    with ThreadPoolExecutor(max_workers=min(3, n)) as ex:
        parts = list(ex.map(one, range(n)))
    segs = [x for p in parts for x in p]
    if not segs:
        raise ClaudeUnavailable("empty")
    if style in ("summary", "short"):
        segs = condense(segs, style)
    return segs


def fmt_ts(t):
    t = int(t)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def paragraphs(raw):
    """Plain recognizer output grouped into readable paragraphs (used for «حرفي», and when the assistant is busy)."""
    out, cur = [], None
    for t, x in raw:
        if cur and (len(cur["x"]) > 320 or (len(cur["x"]) > 160 and re.search(r"[.!؟?]$", cur["x"]))):
            out.append(cur)
            cur = None
        if cur is None:
            cur = {"t": int(t), "h": False, "x": x}
        else:
            cur["x"] += " " + x
    if cur:
        out.append(cur)
    return out


def tidy_prompt(style, lang, raw, accurate=False):
    lines = "\n".join(f"[{fmt_ts(t)}] {x}" for t, x in raw)
    if accurate:  # a precise recognizer: arrange it, don't «correct» what was said
        return voice_prompt(style, lang).replace(
            "يفرّغ تسجيلاً صوتياً بالعربية (محاضرة أو شرح أو ملاحظات أو حديث) إلى نص مكتوب",
            "يرتّب تفريغاً دقيقاً لتسجيل صوتي بالعربية (محاضرة أو شرح أو ملاحظات أو حديث) إلى نص مكتوب") + f"""

ملاحظات على التفريغ التالي (مهمة جداً):
- هذا التفريغ دقيق: الكلمات هي ما قاله المتكلم فعلاً. لا تغيّر أي كلمة لها معنى، ولا تستبدل عبارة بعبارة أخرى، ولا تضف كلاماً لم يُقل، ولا تحوّل اللهجة إلى الفصحى.
- المسموح فقط: تصحيح الإملاء (مثل: ة وه في آخر الكلمة، والهمزات، وى وي)، ووضع علامات الترقيم، وجمع الجمل في فقرات، وحذف الحشو والتكرار حسب الأسلوب المطلوب.
- كل سطر يبدأ بوقته في التسجيل. وقت الفقرة هو وقت أول سطر منها.

التفريغ:
{{lines}}""".replace("{lines}", lines)
    return voice_prompt(style, lang).replace(
        "يفرّغ تسجيلاً صوتياً بالعربية (محاضرة أو شرح أو ملاحظات أو حديث) إلى نص مكتوب",
        "يحوّل تفريغاً آلياً لتسجيل صوتي بالعربية (محاضرة أو شرح أو ملاحظات أو حديث) إلى نص مكتوب") + f"""

ملاحظات على التفريغ الآلي التالي:
- كل سطر يبدأ بوقته في التسجيل، والأسطر مقطوعة آلياً في أماكن عشوائية (قد تنقطع الجملة بين سطرين): اجمعها في فقرات. وقت الفقرة هو وقت أول سطر منها.
- افهم موضوع التسجيل من الكلام نفسه أولاً (قد يكون عن المحاسبة أو عن تحفيظ القرآن أو غيره)، ثم صحّح على أساسه.
- التفريغ الآلي يخطئ كثيراً في الحروف المتقاربة في النطق (ك وق، ن وم، ب وت، ذ وز، ض وظ، ج وي) وفي الأسماء والمصطلحات. راجع كل كلمة: إذا كانت بلا معنى في السياق فاكتب الكلمة الصحيحة المقصودة (أمثلة: «بنقمل» صوابها «بنكمل»، و«بالمجرم ممتاز» صوابها «بالمجمل ممتاز»، و«سبع الماضي» صوابها «الأسبوع الماضي»، و«اللهم لك حمد» صوابها «اللهم لك الحمد»).
- إذا تكرر اسم شخص بأكثر من شكل بسبب خطأ السماع (مثل «ابراهيم الخليفي» و«برهما خليفي»)، فاكتبه بالشكل الصحيح في كل مكان.
- المصطلحات الإنجليزية المكتوبة بحروف عربية (مثل «الأودت») اكتبها كما ينطقها المتكلم بالعربية بإملاء سليم أو بالإنجليزية إن كانت مصطلحاً معروفاً (مثل audit).
- لا تحذف أي جملة أو معلومة أو مثال أو سؤال من التفريغ أبداً، حتى في الأسلوب المرتّب: الحذف للحشو والتكرار فقط.

التفريغ الآلي:
{lines}"""


def transcribe_worker(job, files, style, lang, vocab=None):
    from concurrent.futures import ThreadPoolExecutor
    try:
        n = len(files)
        done = [0]
        notes = []
        job["stage"] = "نجهّز التسجيل…" if n == 1 else f"نجهّز التسجيلات ({n})"
        job["progress"] = 0.05

        def go_on():  # «إيقاف» stops the work here too, not only on the screen
            if job.get("cancel"):
                raise RuntimeError("cancelled")

        def one(f):
            go_on()
            src, name = f
            dur = audio_seconds(src)
            if dur > MAX_AUDIO_MIN * 60:
                raise RuntimeError("too_long")
            small = src.with_suffix(".small.mp3")

            def make_small():  # a compressed copy: only Google's path needs it (the free server converts slowly)
                if small.exists():
                    return small
                kbps = "48k" if dur <= 40 * 60 else "24k"
                r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
                                    "-b:a", kbps, str(small)], capture_output=True, timeout=600)
                if r.returncode != 0 or not small.exists() or small.stat().st_size < 1000:
                    raise RuntimeError("bad_audio")
                return small

            if not dur:  # e.g. a recording made in the browser has no length written in it
                dur = audio_seconds(make_small())
            if not dur:
                raise RuntimeError("bad_audio")
            note = ""
            segs = None
            raw, accurate, second = None, False, None
            if SM_KEY:  # 1) hear it: Speechmatics first (most accurate on Saudi speech)
                job["stage"] = "نسمع التسجيل ونكتبه…" if n == 1 else job["stage"]
                from concurrent.futures import ThreadPoolExecutor as _TP
                with _TP(max_workers=2) as ex2:  # the second hearing (Groq) at the same time: it catches some words
                    f_sm = ex2.submit(sm_transcribe, src, dur, vocab, job)
                    f_wh = ex2.submit(groq_transcribe, src, dur, job) if GROQ_KEY else None
                    try:
                        raw, accurate = f_sm.result(), True
                    except Exception as e:
                        alog(f"[speechmatics] failed, using groq: {e!r}"[:200])
                    try:
                        second = f_wh.result() if f_wh else None
                    except Exception as e:
                        second = None
                        alog(f"[groq] second hearing skipped: {e!r}"[:160])
                if raw is None and second:
                    raw, second = second, None
            go_on()
            if raw is None and GEMINI_KEY and GROQ_KEY and not SM_KEY:
                # Google hears Saudi speech well: one quick try (no waiting when it is busy), Groq right after if not
                job["stage"] = "المساعد الذكي يسمع ويكتب…" if n == 1 else job["stage"]
                try:
                    segs = parse_voice(ask_gemini(voice_prompt(style, lang), audio_paths=[make_small()], timeout=60 + dur / 4,
                                                  budget=60 + dur / 4, rounds=1, retry_busy=False), dur) or None
                    if segs:
                        alog(f"[assistant] voice by google: {len(segs)} lines")
                except ClaudeUnavailable as e:
                    alog(f"[assistant] google busy, using groq: {e!r}"[:160])
            if segs:
                pass
            elif GROQ_KEY or raw:
                # 1) hear it (Speechmatics above, or Groq), 2) tidy the words with Groq's assistant (text only: quick)
                if raw is None:
                    job["stage"] = "نسمع التسجيل ونكتبه…" if n == 1 else job["stage"]
                    raw = groq_transcribe(src, dur, job)  # from the original recording, not the compressed copy
                go_on()
                segs = None
                job["stage"] = "نرتّب النص…" if n == 1 else job["stage"]
                try:
                    segs = groq_tidy(style, lang, raw, dur, job, accurate, vocab, align_alt(raw, second)) if GROQ_KEY else None
                except ClaudeUnavailable as e:
                    alog(f"[groq-chat] tidy failed: {e!r}"[:200])
                go_on()
                if not segs and GEMINI_KEY:  # last try: Google's assistant, briefly
                    try:
                        segs = parse_voice(ask_gemini(tidy_prompt(style, lang, raw, accurate), timeout=60, budget=45), dur)
                    except ClaudeUnavailable as e:
                        alog(f"[assistant] tidy skipped: {e!r}"[:200])
                if not segs:
                        note = "المساعد الذكي كان زحمة، فطلع لك النص مثل ما انقال بدون ترتيب. تقدر تعيد الكتابة بعد شوي عشان يترتب."
                segs = segs or paragraphs(raw)
            else:
                out = ask_gemini(voice_prompt(style, lang), audio_paths=[make_small()], timeout=min(420, 90 + dur / 4), budget=max(150, 60 + dur / 3))
                segs = parse_voice(out, dur)
            if not segs:
                raise ClaudeUnavailable("empty")
            if note:
                notes.append(note)
            done[0] += 1
            job["progress"] = 0.1 + 0.85 * done[0] / n
            job["stage"] = "خلصنا الكتابة…" if done[0] == n else f"كتبنا {done[0]} من {n} تسجيلات"
            return {"name": name, "dur": round(dur, 1), "segs": segs}

        job["stage"] = "المساعد الذكي يسمع ويكتب…" if n == 1 else f"المساعد الذكي يسمع ويكتب التسجيلات ({n}) مع بعض"
        job["progress"] = 0.1
        with ThreadPoolExecutor(max_workers=min(3, n)) as ex:  # each recording is its own request, all at the same time
            parts = list(ex.map(one, files))
        lines = []
        for p in parts:
            if n > 1:
                lines.append("# " + p["name"])
            lines += [("# " if s["h"] else "") + s["x"] for s in p["segs"]]
        more = "" if n == 1 else (" ومعه تسجيل آخر" if n == 2 else " ومعه " + str(n - 1).translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")) + " تسجيلات")
        base = parts[0]["name"] + more
        job["result"] = {"name": base, "kind": "voice", "parts": parts, "text": "\n".join(lines), "note": notes[0] if notes else ""}
        job["progress"] = 1.0
        job["status"] = "done"
    except ClaudeUnavailable as e:
        LAST_AI_ERROR[0] = re.sub(r"(key=|AIza|AQ\.)[\w.-]+", "***", repr(e))[:300]
        job["status"], job["error"] = "error", "ai_busy"
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e) if str(e) in ("too_long", "bad_audio", "cancelled") else "failed"
        job["detail"] = repr(e)[:400]
    finally:  # the recordings are not kept on the server
        for src, _ in files:
            shutil.rmtree(src.parent, ignore_errors=True)


# ---------------------------------------------------------------- API
@app.get("/")
def index(request: Request):
    html = (ROOT / "index.html").read_text("utf-8")
    return HTMLResponse(_abs_images(html, request), headers={"Cache-Control": "no-store"})


def save_upload(up, dst):
    """Copies an upload in small pieces, so a long recording never fills the small server's memory."""
    up.file.seek(0)
    with open(dst, "wb") as out:
        shutil.copyfileobj(up.file, out, 1 << 20)


PHOTO_LOCK = threading.Lock()  # one picture at a time: opening a phone photo takes much of the small server's memory


def photo_to_jpeg(src, out):
    """Phone photos: iPhone's own kind (HEIC) and other pictures become an upright JPEG that every reader understands."""
    try:
        from PIL import Image, ImageOps
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception:
            pass
        with PHOTO_LOCK, Image.open(src) as im:
            if im.format != "JPEG" and im.width * im.height > 26_000_000:
                raise HTTPException(400, "photo_big")
            im.draft("RGB", (3000, 3000))  # a JPEG opens at a smaller size straight away
            im.thumbnail((3000, 3000))  # made smaller before anything else: the server's memory is small
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "P", "PA"):  # a see-through background becomes white paper, not black
                im = im.convert("RGBA")
                paper = Image.new("RGB", im.size, "white")
                paper.paste(im, mask=im.getchannel("A"))
                im = paper
            elif im.mode != "RGB":
                im = im.convert("RGB")
            im.save(out, "JPEG", quality=90)
        return out
    except HTTPException:
        raise
    except Exception as e:
        print("[photo]", repr(e)[:200], flush=True)
    if shutil.which("sips"):  # the Mac's own converter
        subprocess.run(["sips", "-s", "format", "jpeg", str(src), "--out", str(out)], capture_output=True)
        if out.exists():
            return out
    return None


@app.post("/api/prepare")
async def prepare(file: UploadFile = File(...), use_claude: bool = True):
    ext = Path(file.filename or "").suffix.lower()
    picture = (file.content_type or "").startswith("image/") or ext in (".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif")
    if ext != ".pdf" and not picture:
        raise HTTPException(400, "bad_type")
    jid, job = new_job("prepare")
    work = JOBS / jid
    work.mkdir()
    src = work / f"source{ext or '.img'}"
    save_upload(file, src)
    if ext not in (".pdf", ".png", ".webp"):
        try:
            ready = await asyncio.to_thread(photo_to_jpeg, src, work / "page.jpg")
            if not ready and ext not in (".jpg", ".jpeg"):
                raise HTTPException(400, "bad_type")
        except HTTPException:
            shutil.rmtree(work, ignore_errors=True)
            JOBS_STATE.pop(jid, None)
            raise
        src = ready or src
    threading.Thread(target=prepare_worker, args=(job, src, file.filename or "ملف", use_claude), daemon=True).start()
    return {"job": jid}


@app.post("/api/transcribe")
async def transcribe(files: list[UploadFile] = File(...), style: str = Form("tidy"), lang: str = Form("spoken"), vocab: str = Form("")):
    if not (GEMINI_KEY or GROQ_KEY or SM_KEY):
        raise HTTPException(400, "voice_needs_key")
    if not files or len(files) > 8:
        raise HTTPException(400, "too_many")
    jid, job = new_job("transcribe")
    work = JOBS / jid
    work.mkdir()
    saved = []
    for k, f in enumerate(files):
        ext = Path(f.filename or "").suffix.lower()
        if ext not in AUDIO_EXT and not (f.content_type or "").startswith(("audio/", "video/")):
            shutil.rmtree(work, ignore_errors=True)
            JOBS_STATE.pop(jid, None)
            raise HTTPException(400, "bad_audio")
        src = work / f"audio-{k + 1}{ext or '.bin'}"
        save_upload(f, src)
        name = re.sub(r"\.[^.]+$", "", f.filename or "") or f"تسجيل {k + 1}"
        saved.append((src, name))
    words = [w.strip() for w in re.split(r"[،,\n]+", vocab or "") if 1 < len(w.strip()) <= 60]
    threading.Thread(target=transcribe_worker, args=(job, saved, style, lang, words), daemon=True).start()
    return {"job": jid}


@app.get("/api/owner/usage")
def owner_usage(t: str = ""):
    import requests
    if not ADMIN_TOKEN or t != ADMIN_TOKEN:
        raise HTTPException(404, "not_found")
    hrs = None
    try:
        r = requests.get(f"{SM_URL}/usage", params={"since": "2026-11-01"}, headers={"Authorization": f"Bearer {SM_KEY}"}, timeout=20)
        hrs = round(sum(float(x.get("duration_hrs") or 0) for x in (r.json().get("summary") or [])), 2)
    except Exception:
        pass
    return {"hours_until_yesterday": hrs, "today_minutes": round(SM_SECONDS[0] / 60, 1), "credits_start": 100,
            "voice_used": dict(GV["used"]), "voice_out": sorted(GV["out"])}


# ---------------------------------------------------------------- Google's Saudi voice (free, a daily allowance)
GV_MODELS = ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.1-flash-tts-preview"]  # same voice, own allowance each
GV_VOICE = "Fenrir"
GV = {"day": "", "used": {}, "out": set(), "busy": {}}
GV_LOCK = threading.Lock()
GV_SEM = threading.Semaphore(3)
GV_DIR = DATA / "gvoice"
GV_PUBLIC = os.environ.get("GV_PUBLIC", "1") == "1"  # Google's voice for everyone
GV_NOTES = ("# AUDIO PROFILE: a Saudi man reading study notes aloud to a student, calm, warm and clear.\n"
            "### DIRECTOR'S NOTES\n"
            "Accent: native Saudi Arabic, the white (Najdi) Saudi accent, natural and easy; heavy lam in «الله» and «اللهم».\n"
            "Style: steady narrator. Read the transcript exactly as written, every word, nothing added, nothing skipped.\n"
            "Pace: natural, with a short pause at the end of every line.\n"
            "#### TRANSCRIPT\n")


class VoiceLimit(Exception):
    pass


def _gv_pacific_offset():
    """California's clock: 7 hours behind in summer (second Sunday of March to first Sunday of November), else 8."""
    import datetime
    now = datetime.datetime.utcnow()
    y = now.year
    mar = datetime.datetime(y, 3, 8) + datetime.timedelta(days=(6 - datetime.datetime(y, 3, 8).weekday()) % 7, hours=10)
    nov = datetime.datetime(y, 11, 1) + datetime.timedelta(days=(6 - datetime.datetime(y, 11, 1).weekday()) % 7, hours=9)
    return 7 if mar <= now < nov else 8


def _gv_day():
    import datetime
    return (datetime.datetime.utcnow() - datetime.timedelta(hours=_gv_pacific_offset())).strftime("%Y-%m-%d")


def _gv_reset_text():
    # Google's day starts at midnight in California: 11 in the morning in Saudi Arabia in winter, 10 in summer
    return "الساعة ١١ الصبح" if _gv_pacific_offset() == 8 else "الساعة ١٠ الصبح"


def _gv_fresh():
    if GV["day"] != _gv_day():
        GV.update(day=_gv_day(), used={}, out=set(), busy={})


def gv_all_out(models=None):
    with GV_LOCK:
        _gv_fresh()
        return all(m in GV["out"] for m in (models or GV_MODELS))


def _gv_text(sents, mode="notes"):
    lines = []
    for x in sents:
        x = re.sub(r"\s+", " ", x).strip()
        if x and not x.endswith((".", "؟", "?", "!", ":", "؛", "…", "،")):
            x += "."
        lines.append(x)
    body = "\n".join(lines)
    return (GV_NOTES + body) if mode == "notes" else body


def _gv_call(text, mode="notes", only=None):
    """One request to Google's voice: tries the models in turn (a model out of today's allowance is skipped,
    a busy one is tried again a little later). Returns (pcm bytes, rate, model)."""
    import base64
    import requests
    body = {"contents": [{"parts": [{"text": text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": GV_VOICE}}}}}
    if mode == "sys":
        body["systemInstruction"] = {"parts": [{"text": GV_NOTES.replace("#### TRANSCRIPT\n", "")}]}
    t_start = time.time()
    for round_ in range(3):
        for m in (only or GV_MODELS):
            for attempt in range(3):  # the same version again before moving on, so the voice stays the same
                with GV_LOCK:
                    _gv_fresh()
                    if m in GV["out"]:
                        break
                    wait = GV["busy"].get(m, 0) - time.time()
                if wait > 25 or time.time() - t_start > 100:
                    break
                if wait > 0:
                    time.sleep(wait)
                t0 = time.time()
                try:
                    with GV_SEM:
                        r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                                          headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=(10, 40 + len(text) / 30))
                except requests.exceptions.RequestException as e:
                    alog(f"[voice] {m} no answer {time.time() - t0:.0f}s {type(e).__name__}")
                    break
                alog(f"[voice] {m} {r.status_code} {time.time() - t0:.1f}s {len(text)} chars")
                if r.status_code == 200:
                    try:
                        parts = r.json()["candidates"][0]["content"]["parts"]
                        part = parts[0].get("inlineData") or parts[0].get("inline_data")
                        pcm = base64.b64decode(part["data"])
                        rate = int((re.search(r"rate=(\d+)", part.get("mimeType") or part.get("mime_type") or "") or [0, 24000])[1])
                    except Exception:
                        break
                    with GV_LOCK:
                        GV["used"][m] = GV["used"].get(m, 0) + 1
                    spoken = len(re.sub(r"[^\u0621-\u064AA-Za-z0-9]", "", text.split("#### TRANSCRIPT")[-1]))
                    if len(pcm) / 2 / rate < spoken * 0.03:
                        alog(f"[voice] {m} too short: {len(pcm) / 2 / rate:.0f}s for {spoken} letters")
                        break
                    return pcm, rate, m
                low = r.text.lower()
                if r.status_code == 429 and ("perday" in low or "per_day" in low or "per day" in low):
                    with GV_LOCK:
                        GV["out"].add(m)  # today's allowance of this version is used up
                    lim = re.search(r'limit: (\d+)|"quotaValue":\s*"(\d+)"', r.text)
                    alog(f"[voice] {m} used up for today (allowance {lim and (lim.group(1) or lim.group(2))}, ours {GV['used'].get(m, 0)})")
                    break
                if r.status_code == 429:  # too many this minute: wait for the same version
                    d = re.search(r"retry in ([\d.]+)s", r.text) or re.search(r'"retryDelay":\s*"(\d+)', r.text)
                    with GV_LOCK:
                        GV["busy"][m] = time.time() + (min(25.0, float(d.group(1)) + 0.5) if d else 15.0)
                    continue
                if r.status_code in (500, 502, 503, 504):  # overloaded for a moment: try it again
                    time.sleep(2)
                    continue
                with GV_LOCK:
                    GV["busy"][m] = time.time() + 300
                alog(f"[voice] {m} {r.text[:200]!r}")
                break
        if gv_all_out(only):
            raise VoiceLimit("limit")
        if time.time() - t_start > 100:
            break
        time.sleep(3 + 3 * round_)
    raise VoiceLimit("busy")


def _gv_cuts(pcm, rate, sents):
    """Where one sentence ends and the next begins: the quiet moments in the audio, matched in order to where the
    sentences should end judging by their length. Returns the sample index of each cut."""
    import audioop
    import math
    n = len(sents)
    if n <= 1:
        return []
    F = int(rate * 0.01) * 2
    nf = len(pcm) // F
    if nf < n * 5:
        return [int(len(pcm) / 2 * (k + 1) / n) for k in range(n - 1)]
    rms = [audioop.rms(pcm[k * F:(k + 1) * F], 2) for k in range(nf)]
    srt = sorted(rms)
    thr = max(120, srt[int(nf * 0.9)] * 0.06)
    cands, f0 = [], -1
    for f in range(nf + 1):
        quiet = f < nf and rms[f] < thr
        if quiet and f0 < 0:
            f0 = f
        if not quiet and f0 >= 0:
            L = f - f0
            if L >= 8 and f0 > 3 and f < nf - 3:
                cands.append(((f0 + f) / 2, L))
            f0 = -1
    w = [len(re.sub(r"[^\u0621-\u064AA-Za-z]", "", x)) + 4 * len(re.findall(r"\d", x)) + 6 for x in sents]  # a digit is said as a word
    tot, cum, exp = sum(w), 0, []
    for i in range(n - 1):
        cum += w[i]
        exp.append(nf * cum / tot)
    unit = nf / n
    m = len(cands)
    if m >= n - 1:
        INF = float("inf")
        dp = [[INF] * m for _ in range(n - 1)]
        bk = [[-1] * m for _ in range(n - 1)]
        for i in range(n - 1):
            best, bj = INF, -1
            for j in range(m):
                if i > 0 and j > 0 and dp[i - 1][j - 1] < best:
                    best, bj = dp[i - 1][j - 1], j - 1
                prev = 0.0 if i == 0 else best
                if prev == INF:
                    continue
                d = (cands[j][0] - exp[i]) / unit
                dp[i][j] = prev + 0.05 * d * d - 0.35 * math.log(cands[j][1])  # weights tried against exact cuts
                bk[i][j] = bj
        j = min(range(m), key=lambda j: dp[n - 2][j])
        if dp[n - 2][j] < INF:
            cuts = [0.0] * (n - 1)
            for i in range(n - 2, -1, -1):
                cuts[i] = cands[j][0]
                j = bk[i][j]
            return [int(c * F / 2) for c in cuts]
    out = []  # too few quiet moments: cut at the quietest point near where each sentence should end
    for e in exp:
        lo, hi = max(0, int(e - unit * 0.3)), min(nf, int(e + unit * 0.3) + 1)
        f = min(range(lo, hi), key=lambda f: rms[f]) if hi > lo else int(e)
        out.append(int(f * F / 2))
    return sorted(out)


_AR_DIAC = re.compile(r"[\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_AR_FOLD = str.maketrans("أإآٱىةؤئ٠١٢٣٤٥٦٧٨٩", "اااايهوي0123456789")


def _gv_norm(w):
    w = re.sub(r"[^\w]", "", _AR_DIAC.sub("", w).translate(_AR_FOLD))
    if len(w) > 3 and w[0] == "و":
        w = w[1:]
    if len(w) > 4 and w.startswith("ال"):
        w = w[2:]
    return w


def _gv_listen(pcm, rate):
    """Groq's listener on the produced audio: [(word, start, end)] or None."""
    import io
    import wave
    import requests
    if not GROQ_KEY:
        return None
    if rate != 16000:
        import audioop
        pcm, rate = audioop.ratecv(pcm, 2, 1, rate, 16000, None)[0], 16000
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    # only the light listener: the main one's 100 requests a day are kept for the user's recordings
    for model in ("whisper-large-v3-turbo",):
        try:
            r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions",
                              headers={"Authorization": f"Bearer {GROQ_KEY}"},
                              files={"file": ("voice.wav", buf.getvalue(), "audio/wav")},
                              data={"model": model, "language": "ar", "response_format": "verbose_json",
                                    "temperature": "0", "timestamp_granularities[]": "word"}, timeout=(10, 60))
        except Exception:
            continue
        if r.status_code == 200:
            words = r.json().get("words") or []
            return [(x.get("word") or "", float(x.get("start", 0)), float(x.get("end", 0))) for x in words]
        alog(f"[voice] listen {model} {r.status_code}")
    return None


def _gv_quiet(pcm, rate):
    import audioop
    F = int(rate * 0.01) * 2
    nf = len(pcm) // F
    rms = [audioop.rms(pcm[k * F:(k + 1) * F], 2) for k in range(nf)]
    thr = max(120, sorted(rms)[int(nf * 0.9)] * 0.06) if nf else 0
    return rms, thr


def _gv_cuts_heard(pcm, rate, sents, words):
    """Cuts from where each sentence's words were heard. Returns (start, cuts, end) in samples, or None.
    A sentence whose words were not heard clearly takes the longest pauses between its neighbours."""
    import difflib
    orig, owner = [], []
    for k, x in enumerate(sents):
        for w in x.split():
            n = _gv_norm(w)
            if n:
                orig.append(n)
                owner.append(k)
    heard = [_gv_norm(w) for w, _, _ in words]
    if len(orig) < 2 or len(heard) < 2:
        return None
    sm = difflib.SequenceMatcher(None, orig, heard, autojunk=False)
    match = {}
    for a, b, size in sm.get_matching_blocks():
        for d in range(size):
            match[a + d] = b + d
    if len(match) < len(orig) * 0.5:
        return None
    rms, thr = _gv_quiet(pcm, rate)
    nf = len(rms)
    runs, f0 = [], -1  # quiet stretches of 30 ms or more: (first frame, last frame)
    for f in range(nf + 1):
        q = f < nf and rms[f] < thr
        if q and f0 < 0:
            f0 = f
        if not q and f0 >= 0:
            if f - f0 >= 3:
                runs.append((f0, f - 1))
            f0 = -1
    n = len(sents)
    beg, fin = [None] * n, [None] * n  # when each sentence's first and last heard words were said (seconds)
    for k in range(n):
        idx = [i for i, o in enumerate(owner) if o == k]
        hit = [match[i] for i in idx if i in match]
        if hit:
            beg[k], fin[k] = words[hit[0]][1], words[hit[-1]][2]
    cuts, prev, k = [], 0, 1
    while k < n:
        # boundaries k..j-1 share one stretch when the sentences between them were not heard
        j = k
        while j < n and beg[j] is None:
            j += 1
        left = next((fin[i] for i in range(k - 1, -1, -1) if fin[i] is not None), 0.0)
        right = beg[j] if j < n else nf / 100
        need = (j - k) + (1 if j < n else 0)
        lo = max(prev + 10, int((min(left, right) - 0.35) * 100))
        hi = min(nf - 1, int((max(left, right) + 0.35) * 100))
        if hi <= lo:
            return None
        # only the part of a pause inside the stretch counts (a long pause that just touches its edge belongs elsewhere)
        inside = [(max(lo, r[0]), min(hi, r[1])) for r in runs if r[1] >= lo and r[0] <= hi]
        cand = sorted([r for r in inside if r[1] - r[0] >= 2], key=lambda r: r[1] - r[0], reverse=True)[:need]
        mids = sorted((r[0] + r[1]) // 2 for r in cand)
        while len(mids) < need:  # too few pauses: share out the stretch by the sentences' lengths
            mids = sorted(mids + [lo + (hi - lo) * (len(mids) + 1) // (need + 1)])
        cuts.extend(mids)
        prev = cuts[-1]
        k = j + 1
    cuts = cuts[:n - 1]
    if len(cuts) != n - 1 or any(b <= a for a, b in zip(cuts, cuts[1:])):
        return None
    # speech before the first sentence (an instruction read aloud) or after the last one is dropped
    start = 0
    if beg[0] is not None and beg[0] > 1.5 and 0 in owner and owner.index(0) in match:
        cand = [r for r in runs if (beg[0] - 1.2) * 100 <= r[1] <= beg[0] * 100 + 10]
        if cand:
            start = max(0, max(cand, key=lambda r: r[1] - r[0])[1] - 8)
            if cuts and start >= cuts[0]:
                start = 0
    end = nf
    if fin[n - 1] is not None and nf / 100 - fin[n - 1] > 2.5:
        end = min(nf, int((fin[n - 1] + 0.6) * 100))
    F = int(rate * 0.01)
    return start * F, [c * F for c in cuts], end * F


def _gv_clips(pcm, rate, cuts, work):
    """The group's audio cut into one small MP3 per sentence (one pass of the encoder)."""
    work.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
           "-c:a", "libmp3lame", "-b:a", "48k", "-reservoir", "0", "-compression_level", "7"]
    if cuts:
        cmd += ["-f", "segment", "-segment_format", "mp3", "-segment_format_options", "id3v2_version=0:write_xing=0",
                "-segment_times", ",".join(f"{c / rate:.3f}" for c in cuts), "-reset_timestamps", "1", str(work / "c%03d.mp3")]
    else:
        cmd += ["-f", "mp3", "-id3v2_version", "0", "-write_xing", "0", str(work / "c000.mp3")]
    subprocess.run(cmd, input=pcm, capture_output=True, timeout=240)
    return sorted(work.glob("c*.mp3"))


def gv_group(sents, mode="notes", only=None, info=None, keep=True):
    """Audio for a group of sentences in one request: [(mp3 bytes), …] one per sentence, kept on the server too."""
    GV_DIR.mkdir(parents=True, exist_ok=True)
    if random.random() < 0.05:
        old = time.time() - 2 * 86400
        for f in GV_DIR.glob("*.mp3"):
            try:
                if f.stat().st_mtime < old:
                    f.unlink()
            except Exception:
                pass
    keys = [hashlib.sha1(f"{GV_VOICE}|{mode}|{x.strip()}".encode()).hexdigest()[:20] for x in sents]
    have = [GV_DIR / f"{k}.mp3" for k in keys]
    if keep and all(h.exists() for h in have):
        return [h.read_bytes() for h in have], "kept"
    t0 = time.time()
    pcm, rate, model = _gv_call(_gv_text(sents, mode), mode, only)
    t1 = time.time()
    words = _gv_listen(pcm, rate) or []
    heard = _gv_cuts_heard(pcm, rate, sents, words)
    if info is not None:
        info.update(model=model, google_s=round(t1 - t0, 1), listen_s=round(time.time() - t1, 1),
                    audio_s=round(len(pcm) / 2 / rate, 1), first_heard=" ".join(w for w, _, _ in words[:14]),
                    last_heard=" ".join(w for w, _, _ in words[-6:]), method="heard" if heard else "estimate")
    if heard:
        start, cuts, end = heard
        if info is not None:
            info.update(trim_start_s=round(start / rate, 2), trim_end_s=round((len(pcm) / 2 - end) / rate, 2))
        pcm = pcm[start * 2:end * 2]
        cuts = [c - start for c in cuts]
    else:
        alog(f"[voice] cuts by estimate ({len(sents)} sentences)")
        cuts = _gv_cuts(pcm, rate, sents)
    work = GV_DIR / f"tmp-{uuid.uuid4().hex[:8]}"
    try:
        files = _gv_clips(pcm, rate, cuts, work)
        clips = [f.read_bytes() for f in files]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if len(clips) != len(sents):  # the encoder made a different number of pieces: fall back to even pieces
        alog(f"[voice] {len(clips)} pieces for {len(sents)} sentences")
        while len(clips) < len(sents):
            clips.append(clips[-1] if clips else b"")
        clips = clips[:len(sents)]
    for h, c in zip(have, clips):
        try:
            h.write_bytes(c)
        except Exception:
            pass
    return clips, model


@app.post("/api/gvoice")
async def gvoice(request: Request):
    import base64
    if not GEMINI_KEY:
        return JSONResponse({"error": "voice_off"}, status_code=503)
    j = await request.json()
    if not GV_PUBLIC and (not ADMIN_TOKEN or j.get("t") != ADMIN_TOKEN):
        raise HTTPException(404, "not_found")
    sents = [str(x)[:600] for x in (j.get("sents") or [])][:80]
    if not sents or sum(len(x) for x in sents) > 5200:
        raise HTTPException(400, "bad_group")
    owner = bool(ADMIN_TOKEN) and j.get("t") == ADMIN_TOKEN
    mode = j.get("mode") if owner and j.get("mode") in ("notes", "sys", "plain") else "notes"
    only = [j["model"]] if owner and j.get("model") in GV_MODELS else None
    info = {} if owner and j.get("debug") else None
    try:
        clips, model = await asyncio.to_thread(gv_group, sents, mode, only, info, not (owner and j.get("fresh")))
    except VoiceLimit as e:
        return JSONResponse({"error": "voice_" + str(e), "reset": _gv_reset_text()},
                            status_code=429 if str(e) == "limit" else 503)
    except Exception as e:
        alog(f"[voice] failed: {e!r}"[:200])
        return JSONResponse({"error": "voice_busy"}, status_code=503)
    out = {"clips": [base64.b64encode(c).decode() for c in clips], "model": model}
    if info is not None:
        out["info"] = info
    return out


@app.post("/api/owner/gtts")
async def owner_gtts(request: Request, t: str = "", voice: str = "Charon", model: str = ""):
    """The owner's private test of Google's speech voices (nobody else can open it): text in, audio out."""
    import base64
    import requests
    if not ADMIN_TOKEN or t != ADMIN_TOKEN or not GEMINI_KEY:
        raise HTTPException(404, "not_found")
    text = (await request.body()).decode("utf-8")[:6000]
    # the slow call to Google runs on the side, so the server keeps answering everyone else meanwhile
    return await asyncio.to_thread(_gtts_work, text, voice, model)


def _gtts_work(text, voice, model):
    import base64
    import requests
    names = [model] if model else []
    if not names:
        try:
            r = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params={"pageSize": 200},
                             headers={"x-goog-api-key": GEMINI_KEY}, timeout=20)
            names = sorted([m["name"].split("/")[-1] for m in r.json().get("models", []) if "tts" in m["name"]], reverse=True)
        except Exception:
            names = []
    body = {"contents": [{"parts": [{"text": text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    tried, heads = [], []
    for name in names:
        t0 = time.time()
        try:  # a long text can take minutes to be spoken
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{name}:generateContent",
                              headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=(10, 900))
        except requests.exceptions.RequestException as e:
            tried.append(f"{name} no answer {time.time() - t0:.0f}s {type(e).__name__}")
            heads.append(f"{name} no answer")
            continue
        tried.append(f"{name} {r.status_code} {time.time() - t0:.0f}s {r.text[:2500] if r.status_code != 200 else ''}")
        heads.append(f"{name} {r.status_code} {time.time() - t0:.0f}s")
        if r.status_code != 200:
            continue
        try:
            part = r.json()["candidates"][0]["content"]["parts"][0]["inline_data"]
        except Exception:
            try:
                part = r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
            except Exception:
                continue
        pcm = base64.b64decode(part["data"])
        rate = int((re.search(r"rate=(\d+)", part.get("mime_type") or part.get("mimeType") or "") or [0, 24000])[1])
        p = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
                            "-b:a", "64k", "-f", "mp3", "pipe:1"], input=pcm, capture_output=True)
        from fastapi.responses import Response
        # a header must be one plain line: Google's messages have line breaks, which made the server fail with 502
        return Response(p.stdout, media_type="audio/mpeg", headers={"X-Model": name, "X-Tried": " | ".join(heads)[:900]})
    return JSONResponse({"tried": tried, "models": names}, status_code=409)  # (the host hides 502 bodies)


@app.get("/api/jobs/{jid}")
def job_status(jid: str):
    j = JOBS_STATE.get(jid)
    if not j:
        raise HTTPException(404)
    return {k: v for k, v in j.items() if k != "cancel"}


@app.post("/api/jobs/{jid}/cancel")
def job_cancel(jid: str):
    j = JOBS_STATE.get(jid)
    if j:
        j["cancel"] = True
    return {"ok": True}


# ---------------------------------------------------------------- voice (Hamed)
def cache_path(text):
    return CACHE / (hashlib.sha1(json.dumps([text.strip()[:600], VOICE, 2], ensure_ascii=False).encode()).hexdigest() + ".mp3")


async def _speak(text, out):
    import edge_tts

    tmp = out.with_suffix(".part")
    for attempt in range(3):
        try:
            await edge_tts.Communicate(text, VOICE).save(str(tmp))
            if tmp.exists() and tmp.stat().st_size > 0:
                # the voice service leaves ~0.2 s of silence before each sentence and ~0.9 s after it;
                # cut both so sentences follow each other without a felt stop
                trim = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.02,areverse,"
                        "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.06,areverse")
                trimmed = out.with_suffix(".trim.mp3")
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-loglevel", "error", "-f", "mp3", "-i", str(tmp), "-af", trim,
                    "-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", str(trimmed))
                await proc.wait()
                if proc.returncode == 0 and trimmed.exists() and trimmed.stat().st_size > 0:
                    trimmed.replace(out)
                    tmp.unlink(missing_ok=True)
                else:
                    tmp.replace(out)
                return
        except Exception:
            await asyncio.sleep(1 + attempt)
    raise RuntimeError("voice_service")


INFLIGHT = {}  # sentence file -> Event, so the same sentence is never requested twice at once
INFLIGHT_LOCK = threading.Lock()


def speak_many(texts, on_done=None):
    """Record several sentences at the same time; on_done(text) is called as each one finishes."""
    async def run():
        sem = asyncio.Semaphore(PARALLEL)

        async def one(t):
            out = cache_path(t)
            if not out.exists():
                with INFLIGHT_LOCK:
                    ev = INFLIGHT.get(out)
                    mine = ev is None
                    if mine:
                        ev = INFLIGHT[out] = threading.Event()
                if mine:
                    try:
                        async with sem:
                            await _speak(t.strip()[:600], out)
                    finally:
                        with INFLIGHT_LOCK:
                            INFLIGHT.pop(out, None)
                        ev.set()
                else:
                    # the same sentence is already being made elsewhere (reading vs background): wait for it
                    await asyncio.to_thread(ev.wait, 40)
                    if not out.exists():
                        raise RuntimeError("voice_service")
            if on_done:
                on_done(t)

        await asyncio.gather(*(one(t) for t in dict.fromkeys(texts)))

    asyncio.run(run())


class TTSIn(BaseModel):
    text: str


@app.post("/api/tts")
def tts(body: TTSIn):
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "empty")
    p = cache_path(text)
    if not p.exists():
        try:
            speak_many([text])
        except Exception:
            raise HTTPException(503, "voice_service")
    return FileResponse(p, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def status():
    # says only whether a Google key is set (never the key itself), and the last assistant error if any
    return {"ok": True, "claude": bool(find_claude()), "gemini_key": bool(GEMINI_KEY), "gvoice": bool(GEMINI_KEY and GV_PUBLIC)}


@app.get("/api/owner/log")
def owner_log(t: str = ""):
    """The work log (which assistant answered, how long it took): for the owner only."""
    if not ADMIN_TOKEN or t != ADMIN_TOKEN:
        raise HTTPException(404, "not_found")
    return {"build": "voice-test-2", "assistant_error": LAST_AI_ERROR[0], "assistant_log": ASSIST_LOG[-40:], "models": _MODEL_CACHE["list"][:8]}


@app.get("/api/owner/gmodels")
def owner_gmodels(t: str = ""):
    """Google's speech models this key can use (owner only)."""
    import requests
    if not ADMIN_TOKEN or t != ADMIN_TOKEN or not GEMINI_KEY:
        raise HTTPException(404, "not_found")
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params={"pageSize": 300},
                     headers={"x-goog-api-key": GEMINI_KEY}, timeout=20)
    return [{"name": m["name"].split("/")[-1], "methods": m.get("supportedGenerationMethods"), "out": m.get("outputTokenLimit"),
             "in": m.get("inputTokenLimit")} for m in r.json().get("models", []) if "tts" in m["name"] or "audio" in m["name"]]


# ---------------------------------------------------------------- background recording
# Sentences are recorded ahead of the listener, several at a time, starting from where they are.
REC = {"doc": None, "items": [], "pos": 0, "ready": [], "error": None, "gen": 0}
REC_LOCK = threading.Lock()
REC_WAKE = threading.Event()


def recorder_loop():
    while True:
        REC_WAKE.wait(5)
        REC_WAKE.clear()
        while True:
            with REC_LOCK:
                items, ready, pos, gen = REC["items"], REC["ready"], REC["pos"], REC["gen"]
                order = list(range(pos, len(items))) + list(range(0, pos))
                todo = [i for i in order if not ready[i]]
                # the next 3 sentences first, alone, so reading starts and continues without waiting
                near = [i for i in todo if pos <= i < pos + 3]
                pick = near if near else todo[:PARALLEL * 2]
            if not pick:
                break

            def done(text, gen=gen, items=items):
                with REC_LOCK:
                    if REC["gen"] == gen:
                        for k, x in enumerate(items):
                            if x == text:
                                REC["ready"][k] = True

            try:
                speak_many([items[i] for i in pick], on_done=done)
                with REC_LOCK:
                    REC["error"] = None
            except Exception as e:
                with REC_LOCK:
                    REC["error"] = "voice_service"
                print("[recorder error]", repr(e)[:300], flush=True)
                time.sleep(3)


threading.Thread(target=recorder_loop, daemon=True).start()


class RecordIn(BaseModel):
    doc: str
    items: list[str]
    pos: int = 0


@app.post("/api/record")
def record(body: RecordIn):
    with REC_LOCK:
        REC["gen"] += 1
        REC["doc"] = body.doc
        REC["items"] = [t.strip()[:600] for t in body.items]
        REC["ready"] = [cache_path(t).exists() for t in REC["items"]]
        REC["pos"] = max(0, min(body.pos, len(REC["items"])))
        REC["error"] = None
    REC_WAKE.set()
    return rec_state(body.doc)


class PosIn(BaseModel):
    doc: str
    pos: int


@app.post("/api/record/pos")
def record_pos(body: PosIn):
    with REC_LOCK:
        if REC["doc"] == body.doc:
            REC["pos"] = max(0, min(body.pos, len(REC["items"])))
    REC_WAKE.set()
    return rec_state(body.doc)


@app.get("/api/record/{doc}")
def rec_state(doc: str):
    with REC_LOCK:
        if REC["doc"] != doc:
            return {"active": False}
        return {"active": True, "ready": REC["ready"], "error": REC["error"]}


# ---------------------------------------------------------------- download as one audio file
class ExportIn(BaseModel):
    name: str
    items: list[dict]  # [{say, pause}]


def export_worker(job, name, items):
    try:
        says = [it["say"].strip()[:600] for it in items]
        job["stage"] = "نسجّل الجمل…"
        n_done = [0]

        def done(_):
            n_done[0] += 1
            job["progress"] = 0.9 * n_done[0] / max(1, len(says))

        speak_many(says, on_done=done)
        work = JOBS / f"export-{uuid.uuid4().hex[:8]}"
        work.mkdir()
        lst = []
        for i, (say, it) in enumerate(zip(says, items)):
            lst.append(f"file '{cache_path(say)}'")
            pause = float(it.get("pause", 0.4))
            if pause > 0:
                sil = work / f"s{i}.mp3"
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                                "-t", f"{pause:.2f}", "-c:a", "libmp3lame", "-b:a", "48k", str(sil)], check=True)
                lst.append(f"file '{sil}'")
        (work / "list.txt").write_text("\n".join(lst), "utf-8")
        base = re.sub(r"\.(pdf|png|jpe?g|webp|heic|gif|txt|docx?|mp3|m4a|wav|ogg|aac)$", "", str(name).strip(), flags=re.I)
        safe = re.sub(r"[^\w\u0600-\u06FF]+", "-", base).strip("-")[:60] or "قراءة"
        mp3 = EXPORTS / f"{safe}-{uuid.uuid4().hex[:10]}.mp3"  # its own name: two people's tapes never mix
        job["stage"] = "نجمع الملف الصوتي…"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(work / "list.txt"),
                        "-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-q:a", "3", str(mp3)], check=True)
        shutil.rmtree(work, ignore_errors=True)
        job["result"] = {"file": mp3.name, "download": f"{safe}.mp3"}
        job["progress"] = 1.0
        job["status"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["error"] = "failed"
        job["detail"] = repr(e)[:400]


@app.post("/api/export")
def export(body: ExportIn):
    jid, job = new_job("export")
    threading.Thread(target=export_worker, args=(job, body.name, body.items), daemon=True).start()
    return {"job": jid}


@app.get("/api/exports/{fname}")
def get_export(fname: str):
    p = (EXPORTS / fname).resolve()
    if p.parent != EXPORTS.resolve() or not p.exists():
        raise HTTPException(404)
    nice = re.sub(r"-[0-9a-f]{10}(?=\.mp3$)", "", fname)
    return FileResponse(p, media_type="audio/mpeg", filename=nice)



if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8765")), log_level="warning")
