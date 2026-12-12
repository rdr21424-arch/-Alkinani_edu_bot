import os
import random
import sqlite3
import logging
import threading
import urllib.parse
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Optional
from datetime import datetime

import pypdf
import arabic_reshaper
from bidi.algorithm import get_display
from google import genai
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Poll
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# =====================================================================
# 1. الإعدادات الأساسية (تقرأ تلقائياً من إعدادات الاستضافة السحابية)
# =====================================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "YOUR_GEMINI_API_KEY")

ai_client = genai.Client(api_key=GEMINI_API_KEY)

BOOKS_DIR = "stored_books"
EXAMS_DIR = "generated_exams"
os.makedirs(BOOKS_DIR, exist_ok=True)
os.makedirs(EXAMS_DIR, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)


# =====================================================================
# 2. قاعدة البيانات الدائمة (الكتب + المدرسين + الطلاب + مستوياتهم + الأخطاء)
# =====================================================================
def init_db():
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS books (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            stage TEXT NOT NULL,
            subject TEXT NOT NULL,
            file_path TEXT NOT NULL,
            full_text TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS teachers (
            user_id INTEGER PRIMARY KEY,
            teacher_name TEXT NOT NULL,
            school_name TEXT NOT NULL,
            watermark_text TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS active_quizzes (
            user_id INTEGER PRIMARY KEY,
            stage TEXT NOT NULL,
            subject TEXT NOT NULL,
            questions_text TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS students (
            user_id INTEGER PRIMARY KEY,
            full_name TEXT NOT NULL,
            points INTEGER DEFAULT 0,
            quizzes_taken INTEGER DEFAULT 0,
            study_level TEXT DEFAULT 'متوسط'
        )
    """)

    try:
        cursor.execute("ALTER TABLE students ADD COLUMN study_level TEXT DEFAULT 'متوسط'")
    except Exception:
        pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS exam_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_name TEXT NOT NULL,
            stage TEXT NOT NULL,
            subject TEXT NOT NULL,
            summary_result TEXT NOT NULL,
            taken_at TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS student_mistakes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            subject TEXT NOT NULL,
            mistake_summary TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS homework_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            teacher_name TEXT NOT NULL,
            stage TEXT NOT NULL,
            subject TEXT NOT NULL,
            homework_text TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    conn.commit()
    conn.close()


def extract_text_from_pdf(pdf_path: str) -> str:
    text_pages = []
    try:
        reader = pypdf.PdfReader(pdf_path)
        for idx, page in enumerate(reader.pages):
            page_txt = page.extract_text() or ""
            if page_txt.strip():
                text_pages.append(f"--- صفحة {idx + 1} ---\n{page_txt}")
    except Exception as e:
        logger.error(f"خطأ في قراءة PDF: {e}")
    return "\n".join(text_pages)


def save_book_to_db(stage: str, subject: str, file_path: str, full_text: str):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("DELETE FROM books WHERE stage = ? AND subject = ?", (stage, subject))
    cursor.execute(
        "INSERT INTO books (stage, subject, file_path, full_text) VALUES (?, ?, ?, ?)",
        (stage, subject, file_path, full_text),
    )
    conn.commit()
    conn.close()


def delete_book_from_db(book_id: int) -> bool:
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("SELECT file_path FROM books WHERE id = ?", (book_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return False
    if os.path.exists(row[0]):
        try:
            os.remove(row[0])
        except Exception:
            pass
    cursor.execute("DELETE FROM books WHERE id = ?", (book_id,))
    conn.commit()
    conn.close()
    return True


def get_all_books():
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("SELECT id, stage, subject FROM books ORDER BY stage, subject")
    rows = cursor.fetchall()
    conn.close()
    return rows


def find_book_text(query_text: str) -> Optional[tuple]:
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("SELECT stage, subject, full_text FROM books")
    books = cursor.fetchall()
    conn.close()

    if not books:
        return None
    if len(books) == 1:
        return books[0]

    best_match = None
    best_score = 0
    for stage, subject, full_text in books:
        score = 0
        if subject in query_text:
            score += 3
        if stage in query_text:
            score += 2
        if score > best_score:
            best_score = score
            best_match = (stage, subject, full_text)
    return best_match


def save_teacher_profile(user_id: int, teacher_name: str, school_name: str, watermark_text: str):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO teachers (user_id, teacher_name, school_name, watermark_text)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            teacher_name=excluded.teacher_name,
            school_name=excluded.school_name,
            watermark_text=excluded.watermark_text
        """,
        (user_id, teacher_name, school_name, watermark_text),
    )
    conn.commit()
    conn.close()


def get_teacher_profile(user_id: int) -> dict:
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        "SELECT teacher_name, school_name, watermark_text FROM teachers WHERE user_id = ?",
        (user_id,),
    )
    row = cursor.fetchone()
    conn.close()
    if row:
        return {"teacher_name": row[0], "school_name": row[1], "watermark_text": row[2]}
    return {
        "teacher_name": "إعداد: بوت الكناني التعليمي",
        "school_name": "جمهورية العراق - وزارة التربية",
        "watermark_text": "بوت الكناني التعليمي",
    }


def save_active_quiz(user_id: int, stage: str, subject: str, questions_text: str):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO active_quizzes (user_id, stage, subject, questions_text, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            stage=excluded.stage,
            subject=excluded.subject,
            questions_text=excluded.questions_text,
            created_at=excluded.created_at
        """,
        (user_id, stage, subject, questions_text, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()


def get_active_quiz(user_id: int) -> Optional[dict]:
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        "SELECT stage, subject, questions_text FROM active_quizzes WHERE user_id = ?",
        (user_id,),
    )
    row = cursor.fetchone()
    conn.close()
    if row:
        return {"stage": row[0], "subject": row[1], "questions_text": row[2]}
    return None


def clear_active_quiz(user_id: int):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("DELETE FROM active_quizzes WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


def register_or_add_points(user_id: int, full_name: str, points_to_add: int = 0):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    inc_quiz = 1 if points_to_add >= 20 else 0
    cursor.execute(
        """
        INSERT INTO students (user_id, full_name, points, quizzes_taken, study_level)
        VALUES (?, ?, ?, ?, 'متوسط')
        ON CONFLICT(user_id) DO UPDATE SET
            full_name=excluded.full_name,
            points=students.points + excluded.points,
            quizzes_taken=students.quizzes_taken + ?
        """,
        (user_id, full_name, points_to_add, inc_quiz, inc_quiz),
    )
    conn.commit()
    conn.close()


def set_student_level(user_id: int, full_name: str, level: str):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO students (user_id, full_name, points, quizzes_taken, study_level)
        VALUES (?, ?, 0, 0, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            full_name=excluded.full_name,
            study_level=excluded.study_level
        """,
        (user_id, full_name, level),
    )
    conn.commit()
    conn.close()


def get_student_level(user_id: int) -> str:
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("SELECT study_level FROM students WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if (row and row[0]) else "متوسط"


def get_student_rank_info(user_id: int) -> dict:
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("SELECT full_name, points, quizzes_taken, study_level FROM students WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return {"name": "طالب مجتهد", "points": 0, "quizzes": 0, "rank": "مبتدئ طموح 🌱", "level": "متوسط"}
    pts = row[1]
    if pts >= 300:
        rank = "عالم المستقبل الأسطوري 👑"
    elif pts >= 150:
        rank = "نجم التفوق الذهبي 🌟"
    elif pts >= 75:
        rank = "طالب متميز 🏅"
    elif pts >= 25:
        rank = "مجتهد نشيط 📚"
    else:
        rank = "مبتدئ طموح 🌱"
    return {
        "name": row[0],
        "points": pts,
        "quizzes": row[2],
        "rank": rank,
        "level": row[3] or "متوسط",
    }


def get_leaderboard(limit: int = 10):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        "SELECT full_name, points, quizzes_taken FROM students ORDER BY points DESC LIMIT ?",
        (limit,),
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def get_all_student_ids():
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("SELECT user_id FROM students")
    ids = [r[0] for r in cursor.fetchall()]
    conn.close()
    return ids


def save_exam_record(student_name: str, stage: str, subject: str, grading_result: str):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    first_line = grading_result.strip().split("\n")[0][:120]
    cursor.execute(
        "INSERT INTO exam_records (student_name, stage, subject, summary_result, taken_at) VALUES (?, ?, ?, ?, ?)",
        (student_name, stage, subject, first_line, datetime.now().strftime("%Y-%m-%d %H:%M")),
    )
    conn.commit()
    conn.close()


def get_recent_grades(limit: int = 20):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        "SELECT student_name, stage, subject, summary_result, taken_at FROM exam_records ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def save_student_mistake(user_id: int, subject: str, grading_result: str):
    if "❌" not in grading_result:
        return
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    mistake_lines = [line.strip() for line in grading_result.split("\n") if "❌" in line]
    summary = " | ".join(mistake_lines)[:300]
    if summary:
        cursor.execute(
            "INSERT INTO student_mistakes (user_id, subject, mistake_summary, recorded_at) VALUES (?, ?, ?, ?)",
            (user_id, subject, summary, datetime.now().strftime("%Y-%m-%d")),
        )
    conn.commit()
    conn.close()


def get_student_mistakes(user_id: int, limit: int = 10):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        "SELECT subject, mistake_summary, recorded_at FROM student_mistakes WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, limit),
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def save_homework(teacher_name: str, stage: str, subject: str, homework_text: str):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO homework_tasks (teacher_name, stage, subject, homework_text, created_at) VALUES (?, ?, ?, ?, ?)",
        (teacher_name, stage, subject, homework_text, datetime.now().strftime("%Y-%m-%d %H:%M")),
    )
    conn.commit()
    conn.close()


def get_latest_homeworks(limit: int = 10):
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute(
        "SELECT teacher_name, stage, subject, homework_text, created_at FROM homework_tasks ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def get_system_stats() -> dict:
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM students")
    s_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM books")
    b_count = cursor.fetchone()[0]
    cursor.execute("SELECT SUM(quizzes_taken) FROM students")
    q_count = cursor.fetchone()[0] or 0
    conn.close()
    return {"students": s_count, "books": b_count, "quizzes": q_count}


# =====================================================================
# 3. محرك توليد أوراق PDF الرسمية والبصمات الصوتية الحقيقية MP3
# =====================================================================
def reshape_arabic(text: str) -> str:
    if not text:
        return ""
    reshaped = arabic_reshaper.reshape(text)
    return get_display(reshaped)


def get_arabic_font() -> str:
    possible_fonts = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "arial.ttf",
    ]
    for f_path in possible_fonts:
        if os.path.exists(f_path):
            try:
                pdfmetrics.registerFont(TTFont("ArabicFont", f_path))
                return "ArabicFont"
            except Exception:
                continue
    return "Helvetica"


def text_to_arabic_voice_mp3(text: str, output_mp3: str) -> bool:
    clean_text = text.replace("*", "").replace("#", "").replace("-", " ").strip()
    chunks = [clean_text[i : i + 180] for i in range(0, min(len(clean_text), 1800), 180)]
    try:
        with open(output_mp3, "wb") as out_f:
            for chunk in chunks:
                encoded = urllib.parse.quote(chunk)
                url = f"https://translate.google.com/translate_tts?ie=UTF-8&q={encoded}&tl=ar&client=tw-ob"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    out_f.write(resp.read())
        return os.path.exists(output_mp3) and os.path.getsize(output_mp3) > 500
    except Exception as e:
        logger.error(f"خطأ في توليد الصوت: {e}")
        return False


def create_exam_pdf(
    output_path: str,
    teacher_info: dict,
    stage: str,
    subject: str,
    exam_type: str,
    model_label: str,
    questions_text: str,
):
    font_name = get_arabic_font()
    c = canvas.Canvas(output_path, pagesize=A4)
    width, height = A4

    def draw_page_template():
        c.setStrokeColorRGB(0.1, 0.1, 0.1)
        c.setLineWidth(1.5)
        c.rect(25, 25, width - 50, height - 50)

        c.saveState()
        c.translate(width / 2, height / 2)
        c.rotate(35)
        c.setFillColorRGB(0.88, 0.88, 0.90)
        c.setFont(font_name, 34)
        c.drawCentredString(0, 0, reshape_arabic(teacher_info["watermark_text"]))
        c.restoreState()

        c.setFillColorRGB(0, 0, 0)
        c.setFont(font_name, 11)
        c.drawRightString(width - 40, height - 48, reshape_arabic(teacher_info["school_name"]))
        c.drawRightString(width - 40, height - 66, reshape_arabic(f"المادة: {subject} | الصف: {stage}"))

        c.drawCentredString(width / 2, height - 48, reshape_arabic("بسم الله الرحمن الرحيم"))
        c.drawCentredString(width / 2, height - 66, reshape_arabic(f"{exam_type} ({model_label})"))

        date_str = datetime.now().strftime("%Y/%m/%d")
        c.drawString(40, height - 48, reshape_arabic(teacher_info["teacher_name"]))
        c.drawString(40, height - 66, reshape_arabic(f"التاريخ: {date_str}"))

        c.setLineWidth(1)
        c.line(35, height - 78, width - 35, height - 78)

        c.setFont(font_name, 9)
        c.drawCentredString(
            width / 2,
            34,
            reshape_arabic(f"تم توليد الأسئلة بواسطة بوت الكناني التعليمي • {teacher_info['watermark_text']}"),
        )

    draw_page_template()
    c.setFont(font_name, 11)
    y_pos = height - 102

    for raw_line in questions_text.split("\n"):
        line = raw_line.strip()
        if not line:
            y_pos -= 10
            continue

        words = line.split(" ")
        wrapped_lines = []
        current_line = ""
        for w in words:
            if len(current_line) + len(w) + 1 <= 78:
                current_line = f"{current_line} {w}".strip()
            else:
                wrapped_lines.append(current_line)
                current_line = w
        if current_line:
            wrapped_lines.append(current_line)

        for w_line in wrapped_lines:
            if y_pos < 60:
                c.showPage()
                draw_page_template()
                c.setFont(font_name, 11)
                y_pos = height - 102

            c.drawRightString(width - 42, y_pos, reshape_arabic(w_line))
            y_pos -= 18

    c.save()


def create_certificate_pdf(output_path: str, student_name: str, subject: str, stage: str, teacher_name: str):
    font_name = get_arabic_font()
    c = canvas.Canvas(output_path, pagesize=A4)
    width, height = A4

    c.setStrokeColorRGB(0.12, 0.25, 0.45)
    c.setLineWidth(4)
    c.rect(30, 30, width - 60, height - 60)
    c.setStrokeColorRGB(0.80, 0.62, 0.15)
    c.setLineWidth(1.5)
    c.rect(38, 38, width - 76, height - 76)

    c.setFillColorRGB(0.12, 0.25, 0.45)
    c.setFont(font_name, 24)
    c.drawCentredString(width / 2, height - 130, reshape_arabic("شهادة تفوق وتقدير"))

    c.setFillColorRGB(0.80, 0.62, 0.15)
    c.setFont(font_name, 14)
    c.drawCentredString(width / 2, height - 165, reshape_arabic("أكاديمية وبوت الكناني التعليمي"))

    c.setFillColorRGB(0.1, 0.1, 0.1)
    c.setFont(font_name, 14)
    c.drawCentredString(width / 2, height - 230, reshape_arabic("تُمنح هذه الشهادة بكل فخر واعتزاز إلى الطالب/ـة المتفوق/ـة:"))

    c.setFillColorRGB(0.05, 0.40, 0.25)
    c.setFont(font_name, 22)
    c.drawCentredString(width / 2, height - 275, reshape_arabic(student_name))

    c.setFillColorRGB(0.1, 0.1, 0.1)
    c.setFont(font_name, 13)
    c.drawCentredString(
        width / 2,
        height - 330,
        reshape_arabic(f"وذلك لاجتيازه الاختبار بنجاح وتفوق في مادة ({subject}) — ({stage})"),
    )
    c.drawCentredString(
        width / 2,
        height - 360,
        reshape_arabic("متمنين له دوام التوفيق والنجاح الباهر في مسيرته الدراسية."),
    )

    date_str = datetime.now().strftime("%Y/%m/%d")
    c.setFont(font_name, 12)
    c.drawRightString(width - 70, 110, reshape_arabic(f"التاريخ: {date_str}"))
    c.drawString(70, 110, reshape_arabic(teacher_name))
    c.save()


# =====================================================================
# 4. محرك الذكاء الاصطناعي (مخصص لكل طالب: شرح عراقي متغير + أسئلة فريدة)
# =====================================================================
def get_student_persona_rules(student_name: str, student_level: str) -> str:
    seed_code = random.randint(1000, 9999)
    level_guides = {
        "مبتدئ": (
            f"الطالب ({student_name}) مستواه الدراسي (مبتدئ / يحتاج تبسيط من الصفر). "
            "اشرح له باللهجة العراقية الدافئة والمشجعة جداً خطوة بخطوة، واستخدم تشبيهات بسيطة جداً من حياتنا اليومية بالعراق، "
            "وابتعد عن التعقيد، واجعل الأسئلة متدرجة من السهل للمتوسط حتى تقوي ثقته بنفسه."
        ),
        "متوسط": (
            f"الطالب ({student_name}) مستواه الدراسي (متوسط / يريد زبدة الامتحان). "
            "اشرح له باللهجة العراقية الواضحة والمباشرة مع التركيز على التعاريف والتعاليل الوزارية والقوانين، "
            "واجعل الأسئلة متوازنة بين السهل والمتوسط والوزاري المتكرر."
        ),
        "متفوق": (
            f"الطالب ({student_name}) مستواه الدراسي (متفوق / يبحث عن الدرجة الكاملة 100 والأسئلة الفكرية). "
            "اشرح له باللهجة العراقية العميقة والاحترافية، ونبّهه على الأفكار الخفية والفخاخ الوزارية وربط المواضيع، "
            "واجعل أسئلته تحتوي على أسئلة استنتاجية وفكرية عالية المستوى تميّزه عن البقية."
        ),
    }
    base_rule = level_guides.get(student_level, level_guides["متوسط"])
    return (
        f"{base_rule}\n"
        f"**تنويع بصمة الطالب (رقم التنوع {seed_code}):** يجب أن تكون صياغة الشرح، الأمثلة الواقعية العراقية، "
        f"وترتيب وصياغة الأسئلة مختلفة وفريدة تماماً لهذا الطالب ({student_name}) عن أي طالب آخر يسأل نفس السؤال!"
    )


def generate_exam_content(
    stage: str,
    subject: str,
    book_text: str,
    user_request: str,
    exam_mode: str,
    model_letter: str,
    student_name: str = "طالب",
    student_level: str = "متوسط",
) -> str:
    context_slice = book_text[:135000]
    persona = get_student_persona_rules(student_name, student_level)
    mode_instructions = {
        "monthly": "صغ أسئلة امتحان شهري (من 100 درجة، 4 أسئلة مركزة) تغطي الفصل أو الفصول المحددة بدقة.",
        "midyear": "صغ أسئلة امتحان نصف السنة شاملة ومتوازنة (5 أسئلة مع ترك سؤال) ملتزماً بالفصول المطلوبة فقط.",
        "ministerial": "صغ أسئلة وزارية / نهاية السنة شاملة (6 أسئلة على النمط الوزاري العراقي الرسمي مع الترك الضمني).",
        "infinite": "صغ بنك أسئلة تدريبي غير منتهي (15 سؤالاً متنوعاً بين تعاريف وتعاليل وفراغات واختيارات ومسائل) لاختبار الطالب بلا حدود.",
    }

    selected_instruction = mode_instructions.get(exam_mode, mode_instructions["monthly"])

    prompt = f"""
    أنت أستاذ خبير في المناهج الدراسية العراقية لمادة ({subject}) للصف ({stage}).
    {persona}
    المطلوب إعداد: **{model_letter}** — ({selected_instruction})
    تفاصيل طلب المستخدم: "{user_request}"

    تعليمات صارمة جداً:
    1. **تحديد الفصول واستبعاد المحذوف:** اقرأ طلب المستخدم بعناية فائقة؛ إذا حدد فصولاً معينة (مثلاً: "من الفصل الأول إلى الخامس" أو "حذف الفصل السابع")، فيجب **الالتزام الحصري بالفصول المطلوبة فقط واستبعاد الفصول المحذوفة نهائياً**.
    2. اعتمد حصراً على المعلومات الموجودة في نص الكتاب المرفق أدناه.
    3. يجب أن تكون أسئلة ({model_letter}) مختلفة في الصياغة والأرقام والأمثلة عن أي نموذج آخر أو طالب آخر لضمان التفرد التام.
    4. اكتب الأسئلة بتنسيق واضح ومرتب بدون رموز ماركداون معقدة (مثل ** أو ###) لكي تُطبع بنظافة داخل ملف PDF.
    5. في نهاية الأسئلة، اكتب عنواناً واضحاً: "الأجوبة النموذجية ({model_letter})" وأدرج الحلول المختصرة.

    نص الكتاب المرجعي:
    {context_slice}
    """

    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في Gemini API: {e}")
        return "تعذر توليد الأسئلة حالياً، يرجى التأكد من مفتاح الذكاء الاصطناعي."


def generate_mindmap_and_diagrams(stage: str, subject: str, book_text: str, topic: str) -> str:
    context_slice = book_text[:125000]
    prompt = f"""
    أنت مصمم خرائط ذهنية ومخططات تعليمية محترف لمادة ({subject}) للصف ({stage}).
    المطلوب تحويل موضوع: "{topic}" إلى **مخطط شجري متكامل ورسومات توضيحية بصرية (ASCII / Unicode Diagrams)** تسهل الحفظ السريع للطالب.
    
    التزم بالتصميم التالي:
    1. **المخطط الشجري الرئيسي للموضوع:** استخدم خطوط التشجير (┌── ، ├── ، └── ، ▼ ، ══►) لربط العناوين الرئيسية بالفروع والتعاريف والأقسام.
    2. **رسم توضيحي / مخطط آلية العمل أو المقارنة:** ارسم شكلاً تخطيطياً بصرياً بالرموز والأسهم يوضح خطوات العملية أو المقارنة بين المفاهيم.
    3. **مفتاح الحفظ السريع:** لخص أهم 3 روابط ذهنية في أسفل المخطط.
    
    اعتمد بدقة على نص الكتاب المرفق:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في توليد المخطط: {e}")
        return "تعذر رسم المخطط الذهني حالياً."


def generate_iraqi_tahshish_explanation(
    stage: str, subject: str, book_text: str, topic: str, student_name: str = "طالب", student_level: str = "متوسط"
) -> str:
    context_slice = book_text[:125000]
    persona = get_student_persona_rules(student_name, student_level)
    iraqi_settings = random.sample(
        [
            "ازدحام الكوسترات الصبح",
            "المولدة الأهلية من تفصل بالصيف",
            "سوق مريدي ومكاسر الأسعار",
            "التكتك من يفوت بالفرع الضيق",
            "استكان الجاي المهيل بالديوان",
            "سفرة عائلية للزوراء أو شط العرب",
            "حارس المدرسة من يقفل الباب",
            "طباخ أم البيت من يفور الجدر",
        ],
        k=2,
    )
    prompt = f"""
    أنت أشهر مدرس عراقي محبوب عند الطلاب ("أستاذ التحشيش العلمي") لمادة ({subject}) للصف ({stage})!
    {persona}
    مهمتك شرح موضوع: "{topic}" للطالب ({student_name}) بأسلوب **تحشيش عراقي ذكي وممتع يضحك ويفهم بنفس الوقت**، مع **رسومات وتصورات واقعية فريدة من حياتنا اليومية بالعراق** (استخدم تشبيهات جديدة مثل: {iraqi_settings[0]} أو {iraqi_settings[1]}) حتى يكون شرح هذا الطالب مختلفاً ومميزاً عن أي طالب آخر!

    قواعد الشرح العراقي والتحشيش:
    1. خاطب الطالب باسمه ({student_name}) بلهجة عراقية طبيعية قريبة من القلب (مثل: "باوع حبيبي {student_name}"، "تخيل وياي"، "السالفة وما بيها").
    2. **ارسم مشهد واقعي عراقي (رسم بالكلمات والرموز):** شبّه القوانين أو التفاعلات بمواقف عراقية مع رسم تخطيطي بسيط بالأسهم يوضح التشبيه!
    3. **الزبدة الوزارية (الجديات):** بعد ما تفهمه الفكرة بالتحشيش، اكتبله جواها مباشرة **(الصيغة الرسمية للامتحان)** اللي يكتبها بالورقة حتى ياخذ درجة كاملة 100%.
    4. حافظ على الدقة العلمية 100% حسب نص الكتاب المرفق:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في الشرح العراقي: {e}")
        return "تعذر تجهيز الشرح التحشيشي حالياً، جرب مرة ثانية!"


def generate_interactive_quiz_questions(
    stage: str, subject: str, book_text: str, topic: str, student_name: str = "طالب", student_level: str = "متوسط"
) -> str:
    context_slice = book_text[:130000]
    persona = get_student_persona_rules(student_name, student_level)
    prompt = f"""
    أنت أستاذ مادة ({subject}) للصف ({stage}).
    {persona}
    المطلوب: إعداد **اختبار تفاعلي خاص ومخصص للطالب ({student_name})** حسب الطلب: "{topic}" يتكون من 5 أسئلة متنوعة (تعاريف، علل، اختيارات، وفراغات أو مسألة قصيرة) من 100 درجة (كل سؤال 20 درجة).
    
    مهم جداً:
    - التزم بدقة بالفصول التي حددها الطالب أو استبعد الفصول التي طلب حذفها في طلبه ("{topic}").
    - اجعل أسئلة هذا الطالب ({student_name}) مختلفة في الصياغة والأمثلة عن أسئلة أي طالب آخر يختبر نفس الموضوع!
    - اكتب **الأسئلة فقط** بوضوح وترقيم من 1 إلى 5.
    - **لا تكتب الإجابات النموذجية نهائياً** لأن الطالب سيجيب عليها وسيتم تصحيحها لاحقاً.
    - اعتمد حصراً على نص الكتاب المرفق:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في توليد الاختبار: {e}")
        return "تعذر إنشاء الاختبار حالياً."


def grade_student_submission(
    stage: str, subject: str, questions_text: str, student_answer_text: str = "", image_bytes: bytes = None
) -> str:
    grading_prompt = f"""
    أنت أستاذ خبير ومصحح وزاري لمادة ({subject}) للصف ({stage}).
    هذه هي **أسئلة الاختبار** التي طُرحت على الطالب (الدرجة الكلية من 100):
    {questions_text}

    المطلوب منك:
    1. راجع إجابة الطالب المرفقة (سواء كانت مكتوبة نصاً أو مصورة في الورقة).
    2. صحح كل سؤال بدقة، وبيّن للطالب أين أصاب (✅) وأين أخطأ (❌) مع كتابة الجواب الصحيح لأي خطأ.
    3. احسب **الدرجة النهائية من 100** في أعلى الرد بخط واضح مع تقدير تشجيعي للطالب.
    """

    try:
        contents = [grading_prompt]
        if student_answer_text:
            contents.append(f"إجابة الطالب المكتوبة:\n{student_answer_text}")
        if image_bytes:
            from google.genai import types
            contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))

        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=contents,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في تصحيح الإجابة: {e}")
        return "حدث خطأ أثناء تصحيح الإجابة، يرجى المحاولة مرة أخرى."


def generate_chapter_summary(stage: str, subject: str, book_text: str, topic: str) -> str:
    context_slice = book_text[:130000]
    prompt = f"""
    أنت أستاذ خبير في المناهج العراقية لمادة ({subject}) للصف ({stage}).
    المطلوب إعداد **ملخص مركز ومرتب (ملزمة مراجعة سريعة)** حول: "{topic}".
    اجعل الملخص مقسماً بوضوح إلى:
    1. أهم المفاهيم والتعاريف الوزارية.
    2. أهم التعاليل والأسئلة المتكررة.
    3. القوانين والملاحظات الرياضية المهمة (إن وجدت).
    اعتمد حصراً على نص الكتاب المرفق:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في التلخيص: {e}")
        return "تعذر إنشاء الملخص حالياً."


def generate_flashcards(stage: str, subject: str, book_text: str, topic: str) -> str:
    context_slice = book_text[:110000]
    prompt = f"""
    من كتاب ({subject}) للصف ({stage}) حول "{topic}"، أنشئ **10 بطاقات استذكار سريعة (Flashcards)** للحفظ السريع قبل الامتحان:
    كل بطاقة تحتوي على:
    ❓ [السؤال أو المصطلح المختصر]
    💡 [الجواب الدقيق في سطر واحد]
    اعتمد على نص الكتاب:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception:
        return "تعذر إنشاء بطاقات الاستذكار حالياً."


def generate_quick_poll_mcq(stage: str, subject: str, book_text: str, topic: str) -> Optional[dict]:
    context_slice = book_text[:100000]
    prompt = f"""
    من نص كتاب ({subject}) للصف ({stage}) حول "{topic}"، اكتب سؤالاً واحداً بصيغة اختيار من متعدد (4 خيارات).
    التزم بالصيغة التالية بالضبط بدون أي مقدمات:
    السؤال: [نص السؤال هنا]
    1| [الخيار الأول]
    2| [الخيار الثاني]
    3| [الخيار الثالث]
    4| [الخيار الرابع]
    الصحيح: [رقم الخيار الصحيح من 1 إلى 4]
    الشرح: [توضيح مختصر لماذا هذه الإجابة صحيحة]

    النص المرجعي:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        lines = [l.strip() for l in response.text.strip().split("\n") if l.strip()]
        question = ""
        options = []
        correct_idx = 0
        explanation = ""
        for line in lines:
            if line.startswith("السؤال:"):
                question = line.replace("السؤال:", "").strip()[:290]
            elif line[:2] in ["1|", "2|", "3|", "4|"]:
                options.append(line[2:].strip()[:95])
            elif line.startswith("الصحيح:"):
                num = "".join(filter(str.isdigit, line))
                if num:
                    correct_idx = max(0, min(3, int(num) - 1))
            elif line.startswith("الشرح:"):
                explanation = line.replace("الشرح:", "").strip()[:190]
        if question and len(options) == 4:
            return {
                "question": question,
                "options": options,
                "correct_id": correct_idx,
                "explanation": explanation or "إجابة موفقة من المنهج الدراسي!",
            }
    except Exception as e:
        logger.error(f"خطأ في توليد سؤال الاستفتاء: {e}")
    return None


def explain_topic_or_photo(
    prompt_text: str = "",
    image_bytes: bytes = None,
    book_context: str = "",
    student_name: str = "طالب",
    student_level: str = "متوسط",
) -> str:
    persona = get_student_persona_rules(student_name, student_level)
    sys_prompt = (
        f"أنت أستاذ عراقي خصوصي متميز في بوت الكناني التعليمي تشرح للطالب ({student_name}).\n"
        f"{persona}\n"
        "اشرح الموضوع أو حل المسألة باللهجة العراقية الواضحة والمحببة خطوة بخطوة، "
        "مع ذكر القوانين والمعطيات والناتج النهائي بدقة تامة."
    )
    if book_context:
        sys_prompt += f"\nاستعن بهذه المعلومات من الكتاب المنهجي إذا لزم الأمر:\n{book_context[:60000]}"

    contents = [sys_prompt]
    if prompt_text:
        contents.append(f"سؤال الطالب: {prompt_text}")
    if image_bytes:
        from google.genai import types
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))

    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=contents,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في الشرح: {e}")
        return "تعذر شرح المسألة حالياً، يرجى المحاولة مرة أخرى."


def generate_study_schedule(stage: str, subject: str, book_text: str, request_text: str) -> str:
    context_slice = book_text[:90000]
    prompt = f"""
    أنت مستشار تعليمي خبير في بوت الكناني.
    الطالب يطلب جدول مراجعة لمادة ({subject}) للصف ({stage}) حسب طلبه: "{request_text}".
    اطلع على فهرس وفصول الكتاب المرفق وصمم له **جدولاً دراسياً يومياً منظماً وعملياً** يوزع الفصول والمواضيع على الأيام مع نصائح للحفظ والمراجعة.
    نص الكتاب:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في إنشاء الجدول: {e}")
        return "تعذر إنشاء جدول المراجعة حالياً."


def search_inside_books(keyword: str) -> str:
    conn = sqlite3.connect("alkinani_academy.db")
    cursor = conn.cursor()
    cursor.execute("SELECT stage, subject, full_text FROM books")
    books = cursor.fetchall()
    conn.close()

    if not books:
        return "📭 لا توجد كتب مخزنة للبحث بداخلها حالياً."

    results = []
    for stage, subject, full_text in books:
        pages = full_text.split("--- صفحة ")
        for p in pages[1:]:
            if keyword in p:
                page_num = p.split(" ---")[0].strip()
                snippet = p.split("---\n", 1)[-1][:220].replace("\n", " ")
                results.append(f"📖 **{subject} ({stage}) — صفحة {page_num}:**\n...{snippet}...")
                if len(results) >= 6:
                    break
        if len(results) >= 6:
            break

    if not results:
        return f"🔍 لم يتم العثور على الكلمة `{keyword}` داخل الكتب المخزنة."
    return f"🔎 **نتائج البحث عن ({keyword}) في الكتب:**\n\n" + "\n\n".join(results)


def generate_lesson_plan(stage: str, subject: str, book_text: str, topic: str) -> str:
    context_slice = book_text[:80000]
    prompt = f"""
    أنت مشرف تربوي خبير في وزارة التربية العراقية.
    المطلوب إعداد **خطة تحضير درس يومية نموذجية** لمادة ({subject}) للصف ({stage}) حول موضوع: "{topic}".
    يجب أن تتضمن الخطة:
    1. الأهداف السلوكية (المعرفية، المهارية، الوجدانية).
    2. الوسائل التعليمية.
    3. التمهيد (5 دقائق).
    4. العرض والشرح (25 دقيقة).
    5. التقويم والواجب البيتي (10 دقائق).
    اعتمد على نص الكتاب المرفق:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception as e:
        logger.error(f"خطأ في تحضير الدرس: {e}")
        return "تعذر إعداد خطة الدرس حالياً."


def generate_ministerial_predictions(stage: str, subject: str, book_text: str, topic: str) -> str:
    context_slice = book_text[:130000]
    prompt = f"""
    أنت رئيس لجنة وضع الأسئلة الوزارية في وزارة التربية العراقية لمادة ({subject}) للصف ({stage}).
    المطلوب استخراج **المرشحات الذهبية والأسئلة الوزارية المتكررة والمهمة جداً** حول: "{topic}".
    نظمها إلى:
    1. أهم 5 تعاريف مرشحة بقوة + تعريفها الدقيق.
    2. أهم 5 تعاليل وزارية + جوابها النموذجي.
    3. أهم الأسئلة الفكرية أو المسائل المرشحة للامتحان القادم مع الحل المختصر.
    اعتمد حصراً على نص الكتاب المرفق:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception:
        return "تعذر استخراج المرشحات حالياً."


def generate_night_before_podcast(stage: str, subject: str, book_text: str, topic: str) -> str:
    context_slice = book_text[:120000]
    prompt = f"""
    أنت مقدم بودكاست تعليمي عراقي سريع وذكي لمادة ({subject}) للصف ({stage}).
    الطالب الآن في **ليلة الامتحان** ويريد مراجعة سريعة جداً لموضوع: "{topic}" في دقيقتين فقط!
    اكتب له نصاً حماسياً ومرتباً بأسلوب إذاعي عراقي شيّق يمر على كل مفاتيح الفصل، الفخاخ الامتحانية، والقوانين المهمة بسرعة ووضوح تام:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception:
        return "تعذر تجهيز مراجعة ليلة الامتحان حالياً."


def generate_smart_comparison(stage: str, subject: str, book_text: str, topic: str) -> str:
    context_slice = book_text[:120000]
    prompt = f"""
    أنت أستاذ خبير في مادة ({subject}) للصف ({stage}).
    المطلوب عمل **مقارنة نموذجية دقيقة** حسب طلب الطالب: "{topic}".
    اجعل المقارنة مرتبة بنقاط متقابلة واضحة جداً (وجه المقارنة — الطرف الأول — الطرف الثاني) لكي يحفظها الطالب بسهولة ويضمن الدرجة الكاملة بالامتحان.
    اعتمد على نص الكتاب:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception:
        return "تعذر إعداد المقارنة حالياً."


def generate_math_laws_trainer(stage: str, subject: str, book_text: str, topic: str) -> str:
    context_slice = book_text[:125000]
    prompt = f"""
    أنت أستاذ متخصص في المسائل الحسابية والقوانين لمادة ({subject}) للصف ({stage}).
    المطلوب تدريب الطالب على **القوانين والمسائل الحسابية** في: "{topic}".
    اكتب له:
    1. **ملخص القوانين ووحدات القياس** (مع توضيح كل رمز في القانون).
    2. **أهم التحويلات الرياضية** (مثل تحويل cm إلى m وغيرها).
    3. **3 مسائل نموذجية محلولة بالتفصيل** (المعطيات -> القانون -> التعويض -> الناتج النهائي مع الوحدة).
    اعتمد على نص الكتاب:
    {context_slice}
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception:
        return "تعذر تجهيز مدرب المسائل حالياً."


def generate_career_advisor_reply(user_query: str, student_name: str) -> str:
    prompt = f"""
    أنت مستشار أكاديمي وتربوي عراقي خبير في بوت الكناني التعليمي.
    الطالب ({student_name}) يسألك حول مستقبله الدراسي أو اختيار الفرع (علمي / أدبي) أو التخصصات الجامعية في العراق:
    "{user_query}"
    أجبه باللهجة العراقية الودودة والمشجعة مع نصائح عملية واقعية تناسب نظام التعليم والجامعات في العراق.
    """
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text.replace("**", "").replace("###", "")
    except Exception:
        return "تعذر التواصل مع المستشار الأكاديمي حالياً."


# =====================================================================
# 5. أوامر البوت والقوائم التفاعلية ومعالجات الرسائل
# =====================================================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    register_or_add_points(user.id, user.full_name or "طالب مجتهد", 0)
    current_lvl = get_student_level(user.id)

    keyboard = [
        [
            InlineKeyboardButton("🌱 مستوى: مبتدئ", callback_data="lvl|مبتدئ"),
            InlineKeyboardButton("📚 مستوى: متوسط", callback_data="lvl|متوسط"),
            InlineKeyboardButton("👑 مستوى: متفوق", callback_data="lvl|متفوق"),
        ],
        [InlineKeyboardButton("🎙️ بصمة صوتية MP3 | 😂 تحشيش عراقي مخصص", callback_data="tahshish_help")],
        [InlineKeyboardButton("🗺️ مخططات شجرية | 🔥 مرشحات وزارية", callback_data="mindmap_help")],
        [InlineKeyboardButton("⚖️ صانع المقارنات | 🧪 مدرب القوانين والمسائل", callback_data="compare_laws_help")],
        [InlineKeyboardButton("🎧 مراجعة ليلة الامتحان | ⏱️ تحدي السرعة", callback_data="speed_night_help")],
        [InlineKeyboardButton("📝 اختبار مخصص لي وتصحيح تلقائي", callback_data="start_quiz_help")],
        [InlineKeyboardButton("⚡ سؤال اختيارات سريع | 🃏 بطاقات حفظ", callback_data="flashcards_help")],
        [InlineKeyboardButton("📖 ملخص مركز (ملزمة) | 🧠 اشرح لي بالعراقي", callback_data="summary_help")],
        [InlineKeyboardButton("📅 جدول مراجعة | 🎓 مستشار التخصص والمستقبل", callback_data="search_book_help")],
        [InlineKeyboardButton("🎖️ رتبتي ونقاطي | 🎯 مراجعة أخطائي", callback_data="my_profile_help")],
        [InlineKeyboardButton("🏆 لوحة المتصدرين | 📊 كشف الدرجات", callback_data="show_leaderboard")],
        [InlineKeyboardButton("👨‍🏫 إعدادات المدرس والواجبات", callback_data="setup_teacher")],
        [InlineKeyboardButton("📚 الكتب المخزنة | 📌 الواجبات اليومية", callback_data="show_books")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        f"🌟 **أهلاً بك يا {user.first_name} في بوت الكناني التعليمي الذكي (23 ميزة 24/7)**\n"
        f"🎚️ **مستواك الدراسي الحالي:** `{current_lvl}` *(اختر مستواك من الأزرار بالأسفل ليتكيّف الشرح والأسئلة لك وحدك!)*\n\n"
        "🔥 **ميزات التخصيص الذكي (كل طالب يختلف عن الآخر 100%):**\n"
        "• 🎯 **شرح عراقي مخصص لمستواك:** `اشرح لي [الموضوع] [المادة]` أو `حششلي [الفصل] [المادة]` (لكل طالب أمثلة وتشبيهات عراقية مختلفة!).\n"
        "• 📝 **أسئلة واختبارات خاصة بك:** `اختبرني [الفصل] [المادة]` أو `أسئلة [الفصل] [المادة]` (صياغة وأسئلة فريدة لكل طالب!).\n"
        "• 🎙️ **بصمة صوتية حقيقية (MP3):** `صوت الفصل الأول فيزياء`.\n"
        "• 🔥 **المرشحات الذهبية والوزاريات:** `مرشحات الفصل الثاني فيزياء`.\n"
        "• 🎧 **مراجعة ليلة الامتحان:** `ليلة الامتحان الفصل الأول فيزياء`.\n"
        "• ⚖️ **صانع المقارنات الذكي:** `قارن بين الخلية النباتية والحيوانية أحياء`.\n"
        "• 🧪 **مدرب القوانين والمسائل:** `مسائل الفصل الثاني فيزياء`.\n"
        "• ⏱️ **تحدي السرعة (+30 نقطة):** `تحدي السرعة أحياء`.\n"
        "• 🎓 **مستشار التخصص والمستقبل:** `انصحني علمي لو ادبي` أو `شنو افضل قسم جامعي`.\n\n"
        "🔹 **أدوات المدرس:**\n"
        "• `/setname اسمك | مدرستك | العلامة المائية` | `/addhw المرحلة | المادة | الواجب` | `/grades` | `/stats` | `/broadcast` | `/delbook رقم`.\n"
        "• أرسل أي **PDF** بوصف `المرحلة - المادة`، أو أرسل صورة أي مسألة ليحلها البوت بالعراقي فوراً!"
    )
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=reply_markup)


async def set_teacher_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(context.args).strip()
    if "|" not in raw:
        await update.message.reply_text(
            "✍️ لتسجيل اسمك وعلامتك المائية على أوراق PDF، أرسل:\n"
            "`/setname اسم المدرس | اسم المدرسة | نص العلامة المائية`",
            parse_mode="Markdown",
        )
        return

    parts = [p.strip() for p in raw.split("|")]
    teacher_name = parts[0]
    school_name = parts[1] if len(parts) > 1 else "وزارة التربية العراقية"
    watermark_text = parts[2] if len(parts) > 2 else teacher_name

    save_teacher_profile(update.effective_user.id, teacher_name, school_name, watermark_text)
    await update.message.reply_text(
        f"✅ **تم حفظ هويتك بنجاح!**\n👨‍🏫 {teacher_name}\n🏫 {school_name}\n💧 {watermark_text}",
        parse_mode="Markdown",
    )


async def add_homework_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(context.args).strip()
    if raw.count("|") < 2:
        await update.message.reply_text(
            "📌 لإضافة واجب بيتي للطلاب، أرسل:\n"
            "`/addhw الرابع العلمي | الأحياء | حل أسئلة الفصل الثالث صفحة 45`",
            parse_mode="Markdown",
        )
        return

    stage, subject, hw_text = [p.strip() for p in raw.split("|", 2)]
    teacher_info = get_teacher_profile(update.effective_user.id)
    save_homework(teacher_info["teacher_name"], stage, subject, hw_text)

    student_ids = get_all_student_ids()
    for sid in student_ids:
        try:
            await context.bot.send_message(
                chat_id=sid,
                text=f"📌 **واجب بيتي جديد في مادة {subject} ({stage}):**\n👨‍🏫 {teacher_info['teacher_name']}\n\n📝 {hw_text}",
                parse_mode="Markdown",
            )
        except Exception:
            continue

    await update.message.reply_text("✅ تم حفظ الواجب البيتي وإشعار الطلاب بنجاح!")


async def list_homeworks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    hws = get_latest_homeworks(10)
    target_msg = update.message or update.callback_query.message
    if not hws:
        await target_msg.reply_text("📌 لا توجد واجبات بيتية مسجلة حالياً.")
        return

    msg = "📌 **قائمة الواجبات البيتية الحديثة:**\n\n"
    for idx, (t_name, st, subj, hw_txt, dt) in enumerate(hws, 1):
        msg += f"{idx}. **{subj} ({st})** — `{dt}`\n   👨‍🏫 {t_name}\n   📝 {hw_txt}\n\n"
    await target_msg.reply_text(msg, parse_mode="Markdown")


async def rank_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    info = get_student_rank_info(user.id)
    target_msg = update.message or update.callback_query.message
    await target_msg.reply_text(
        f"🎖️ **بطاقة الطالب الأكاديمية:**\n\n"
        f"👤 **الاسم:** {info['name']}\n"
        f"🎚️ **المستوى الدراسي:** `{info['level']}`\n"
        f"🏅 **الرتبة العلمية:** {info['rank']}\n"
        f"⭐ **مجموع النقاط:** `{info['points']}` نقطة\n"
        f"📝 **الاختبارات المنجزة:** `{info['quizzes']}`",
        parse_mode="Markdown",
    )


async def list_books_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    books = get_all_books()
    target_msg = update.message or update.callback_query.message
    if not books:
        await target_msg.reply_text("📭 لا توجد كتب مخزنة بعد. أرسل ملف PDF واكتب في الوصف: `المرحلة - المادة`")
        return

    msg = "📚 **الكتب المخزنة في بوت الكناني:**\n\n"
    for b_id, stage, subject in books:
        msg += f"`[{b_id}]` 📖 **{subject}** — ({stage})\n"
    await target_msg.reply_text(msg, parse_mode="Markdown")


async def delbook_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = " ".join(context.args).strip()
    if not arg.isdigit():
        await update.message.reply_text("🗑️ اكتب `/books` لمعرفة رقم الكتاب ثم أرسل `/delbook الرقم`", parse_mode="Markdown")
        return

    if delete_book_from_db(int(arg)):
        await update.message.reply_text(f"✅ تم حذف الكتاب رقم `{arg}` بنجاح.", parse_mode="Markdown")
    else:
        await update.message.reply_text("⚠️ لم يتم العثور على كتاب بهذا الرقم.")


async def grades_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    records = get_recent_grades(20)
    if not records:
        await update.message.reply_text("📊 لا توجد درجات مسجلة بعد في سجل الاختبارات.")
        return

    msg = "📊 **كشف درجات الطلاب في الاختبارات:**\n\n"
    for idx, (s_name, stage, subj, res, dt) in enumerate(records, 1):
        msg += f"{idx}. **{s_name}** | {subj} ({stage})\n   └ {res} (`{dt}`)\n\n"
    await update.message.reply_text(msg, parse_mode="Markdown")


async def mistakes_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    mistakes = get_student_mistakes(user_id, 10)
    if not mistakes:
        await update.message.reply_text("🎉 سجل أخطائك نظيف تماماً!")
        return

    msg = "🎯 **بنك أخطائك السابقة:**\n\n"
    for idx, (subj, summary, dt) in enumerate(mistakes, 1):
        msg += f"{idx}. **{subj}** (`{dt}`):\n   └ {summary}\n\n"
    await update.message.reply_text(msg, parse_mode="Markdown")


async def translate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    term = " ".join(context.args).strip()
    if not term:
        await update.message.reply_text("🌐 اكتب المصطلح بعد الأمر، مثل: `/translate Osmosis`", parse_mode="Markdown")
        return

    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=f"ترجم المصطلح أو الجملة العلمية التالية بين العربية والإنجليزية مع شرح معناها باختصار للطلاب: {term}",
        )
        await update.message.reply_text(f"🌐 **الترجمة العلمية:**\n\n{response.text}")
    except Exception:
        await update.message.reply_text("تعذرت الترجمة حالياً.")


async def tip_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents="اكتب نصيحة دراسية قصيرة ومحفزة لطلاب المدارس في العراق لتنظيم وقت الدراسة والتفوق.",
        )
        await update.message.reply_text(f"🌟 **نصيحة بوت الكناني اليومية:**\n\n{response.text}")
    except Exception:
        await update.message.reply_text("🌟 نظّم وقتك وابدأ بالمواد الصعبة أولاً، فالنجاح يبدأ بخطوة!")


async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    leaders = get_leaderboard(10)
    target_msg = update.message or update.callback_query.message
    if not leaders:
        await target_msg.reply_text("🏆 لوحة المتصدرين فارغة حالياً. ابدأ أول اختبار واجمع النقاط!")
        return

    medals = ["🥇", "🥈", "🥉"]
    msg = "🏆 **لوحة شرف وأوائل طلاب بوت الكناني:**\n\n"
    for idx, (name, pts, cnt) in enumerate(leaders):
        badge = medals[idx] if idx < 3 else f"{idx + 1}."
        msg += f"{badge} **{name}** — `{pts}` نقطة ({cnt} اختبارات)\n"
    await target_msg.reply_text(msg, parse_mode="Markdown")


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_text = " ".join(context.args).strip()
    if not msg_text:
        await update.message.reply_text("📢 اكتب رسالتك بعد `/broadcast` لإرسالها لجميع الطلاب.", parse_mode="Markdown")
        return

    teacher_info = get_teacher_profile(update.effective_user.id)
    student_ids = get_all_student_ids()
    sent_count = 0
    for sid in student_ids:
        try:
            await context.bot.send_message(
                chat_id=sid,
                text=f"📢 **تبليغ من {teacher_info['teacher_name']}:**\n\n{msg_text}",
                parse_mode="Markdown",
            )
            sent_count += 1
        except Exception:
            continue

    await update.message.reply_text(f"✅ تم إرسال التبليغ بنجاح إلى **{sent_count}** طالب!", parse_mode="Markdown")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    stats = get_system_stats()
    await update.message.reply_text(
        f"📊 **إحصائيات بوت الكناني التعليمي:**\n\n"
        f"👨‍🎓 **عدد الطلاب:** `{stats['students']}`\n"
        f"📚 **عدد الكتب:** `{stats['books']}`\n"
        f"✅ **الاختبارات المصححة:** `{stats['quizzes']}`",
        parse_mode="Markdown",
    )


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user = query.from_user

    if data.startswith("lvl|"):
        chosen_lvl = data.split("|", 1)[1]
        set_student_level(user.id, user.full_name or "طالب", chosen_lvl)
        await query.message.reply_text(
            f"✅ **تم ضبط ملفك الشخصي على المستوى ({chosen_lvl}) يا {user.first_name}!**\n"
            f"من الآن فصاعداً، الشرح العراقي والأمثلة والأسئلة ستُصمّم خصيصاً لتناسب مستواك وتختلف عن بقية الطلاب!",
            parse_mode="Markdown",
        )
        return

    if data == "tahshish_help":
        await query.message.reply_text(
            "🎙️ **للبصمة الصوتية MP3:** `صوت الفصل الأول فيزياء`\n"
            "😂 **للتحشيش العراقي المخصص لك:** `حششلي الفصل الثاني فيزياء`",
            parse_mode="Markdown",
        )
    elif data == "mindmap_help":
        await query.message.reply_text(
            "🗺️ **للمخططات الشجرية:** `مخطط الفصل الأول فيزياء`\n"
            "🔥 **للمرشحات الوزارية:** `مرشحات الفصل الثاني فيزياء`",
            parse_mode="Markdown",
        )
    elif data == "compare_laws_help":
        await query.message.reply_text(
            "⚖️ **للمقارنات:** `قارن بين [أ] و [ب] في [المادة]`\n"
            "🧪 **للقوانين والمسائل:** `مسائل الفصل الثالث فيزياء`",
            parse_mode="Markdown",
        )
    elif data == "speed_night_help":
        await query.message.reply_text(
            "🎧 **مراجعة ليلة الامتحان:** `ليلة الامتحان الفصل الأول أحياء`\n"
            "⏱️ **تحدي السرعة (+30 نقطة):** `تحدي السرعة فيزياء`",
            parse_mode="Markdown",
        )
    elif data == "start_quiz_help":
        await query.message.reply_text("📝 اكتب: `اختبرني [اسم الفصل] [المادة] [الصف]` (أسئلة خاصة بك وحدك!)", parse_mode="Markdown")
    elif data == "flashcards_help":
        await query.message.reply_text(
            "⚡ للسؤال السريع: `سؤال سريع [الفصل] [المادة]`\n"
            "🃏 لبطاقات الحفظ: `بطاقات [الفصل] [المادة]`",
            parse_mode="Markdown",
        )
    elif data == "summary_help":
        await query.message.reply_text("📖 للتلخيص: `لخص [الفصل] [المادة]`\n🧠 للشرح العراقي المخصص: `اشرح لي [الموضوع]`", parse_mode="Markdown")
    elif data == "search_book_help":
        await query.message.reply_text(
            "🔎 للبحث داخل الكتب: `ابحث عن [المصطلح]`\n"
            "📅 للجدول: `سويلي جدول مراجعة [المادة] في 5 أيام`\n"
            "🎓 للمستشار الأكاديمي: `انصحني علمي لو ادبي`",
            parse_mode="Markdown",
        )
    elif data == "my_profile_help":
        await rank_command(update, context)
        await query.message.reply_text("🎯 لمراجعة أخطائك السابقة اكتب: `/mistakes`", parse_mode="Markdown")
    elif data == "show_leaderboard":
        await leaderboard_command(update, context)
    elif data == "setup_teacher":
        await query.message.reply_text(
            "👨‍🏫 لتسجيل اسمك: `/setname اسمك | مدرستك | العلامة المائية`\n"
            "📌 لإضافة واجب بيتي: `/addhw المرحلة | المادة | نص الواجب`",
            parse_mode="Markdown",
        )
    elif data == "show_books":
        await list_books_command(update, context)
        await list_homeworks_command(update, context)
    elif data == "cancel_quiz":
        clear_active_quiz(query.from_user.id)
        await query.message.reply_text("❌ تم إلغاء الاختبار الحالي.")
    elif data.startswith("more_inf|"):
        _, stage, subject, req = data.split("|", 3)
        book_match = find_book_text(f"{subject} {stage}")
        if book_match:
            lvl = get_student_level(user.id)
            q_text = generate_exam_content(
                stage, subject, book_match[2], req, "infinite", "دفعة إضافية", user.first_name or "طالب", lvl
            )
            for i in range(0, len(q_text), 4000):
                await query.message.reply_text(q_text[i : i + 4000])


async def handle_pdf_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    caption = (update.message.caption or "").strip()

    if "-" not in caption:
        await update.message.reply_text(
            "⚠️ يرجى كتابة المرحلة والمادة في وصف الملف قبل إرساله، مثل:\n`الرابع العلمي - الأحياء`",
            parse_mode="Markdown",
        )
        return

    parts = [p.strip() for p in caption.split("-", 1)]
    stage, subject = parts[0], parts[1]

    wait = await update.message.reply_text(f"⏳ جاري تحميل وحفظ كتاب **{subject}** ({stage})...")
    tg_file = await doc.get_file()
    local_path = os.path.join(BOOKS_DIR, f"{stage}_{subject}.pdf".replace(" ", "_"))
    await tg_file.download_to_drive(local_path)

    full_text = extract_text_from_pdf(local_path)
    save_book_to_db(stage, subject, local_path, full_text)
    await wait.delete()
    await update.message.reply_text(
        f"✅ تم حفظ كتاب **{subject}** للصف **{stage}** في قاعدة بيانات بوت الكناني بنجاح!",
        parse_mode="Markdown",
    )


async def handle_photo_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name or "طالب متفوق"
    student_lvl = get_student_level(user_id)
    active_quiz = get_active_quiz(user_id)

    photo_file = await update.message.photo[-1].get_file()
    img_byte_array = await photo_file.download_as_bytearray()
    img_bytes = bytes(img_byte_array)

    if not active_quiz:
        caption = (update.message.caption or "").strip()
        wait = await update.message.reply_text(f"🧠 جاري قراءة المسألة وشرح الحل بالعراقي لمستواك ({student_lvl})...")
        explanation = explain_topic_or_photo(
            prompt_text=caption, image_bytes=img_bytes, student_name=user_name, student_level=student_lvl
        )
        await wait.delete()
        await update.message.reply_text(f"💡 **شرح وحل المسألة (مخصص لـ {user_name}):**\n\n{explanation}")
        return

    wait = await update.message.reply_text("🔍 جاري قراءة خطك في الورقة وتصحيح الإجابات بدقة...")
    result_text = grade_student_submission(
        stage=active_quiz["stage"],
        subject=active_quiz["subject"],
        questions_text=active_quiz["questions_text"],
        image_bytes=img_bytes,
    )

    register_or_add_points(user_id, user_name, 25)
    save_exam_record(user_name, active_quiz["stage"], active_quiz["subject"], result_text)
    save_student_mistake(user_id, active_quiz["subject"], result_text)
    clear_active_quiz(user_id)
    await wait.delete()
    await update.message.reply_text(
        f"📋 **نتيجة التصحيح (بوت الكناني):**\n*(+25 نقطة أضيفت لرصيدك في لوحة المتصدرين 🏆)*\n\n{result_text}"
    )

    teacher_info = get_teacher_profile(user_id)
    cert_path = os.path.join(EXAMS_DIR, f"Cert_{user_id}.pdf")
    create_certificate_pdf(cert_path, user_name, active_quiz["subject"], active_quiz["stage"], teacher_info["teacher_name"])
    with open(cert_path, "rb") as cert_file:
        await update.message.reply_document(
            document=cert_file,
            filename=f"شهادة_تقدير_{user_name}.pdf",
            caption="🎓 **تهانينا على إتمام الاختبار! تفضل شهادة التقدير الخاصة بك.**",
            parse_mode="Markdown",
        )


async def handle_text_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text.strip()
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name or "طالب"
    first_name = update.effective_user.first_name or "طالب"
    register_or_add_points(user_id, user_name, 0)
    student_lvl = get_student_level(user_id)
    teacher_info = get_teacher_profile(user_id)

    active_quiz = get_active_quiz(user_id)
    is_new_command = any(
        k in user_text
        for k in [
            "اختبرني", "اختبار", "نماذج", "أسئلة", "اسئلة", "وزاري", "نصف",
            "غير منتهي", "لخص", "ملخص", "سؤال سريع", "اشرح", "جدول", "ابحث",
            "حضر درس", "بطاقات", "مخطط", "تشجير", "حشش", "تحشيش", "عراقي", "واقعي",
            "مرشحات", "وزاريات", "ليلة الامتحان", "بودكاست", "قارن", "مقارنة",
            "مسائل", "قوانين", "تحدي السرعة", "صوت", "اقرأ لي", "بصمة",
            "انصحني", "تخصص", "جامعي", "مستقبل", "علمي لو ادبي"
        ]
    )
    if active_quiz and not is_new_command:
        wait = await update.message.reply_text("✍️ جاري تصحيح إجاباتك ومقارنتها بالمنهج...")
        result_text = grade_student_submission(
            stage=active_quiz["stage"],
            subject=active_quiz["subject"],
            questions_text=active_quiz["questions_text"],
            student_answer_text=user_text,
        )
        register_or_add_points(user_id, user_name, 25)
        save_exam_record(user_name, active_quiz["stage"], active_quiz["subject"], result_text)
        save_student_mistake(user_id, active_quiz["subject"], result_text)
        clear_active_quiz(user_id)
        await wait.delete()
        await update.message.reply_text(
            f"📋 **نتيجة التصحيح (بوت الكناني):**\n*(+25 نقطة أضيفت لرصيدك في لوحة المتصدرين 🏆)*\n\n{result_text}"
        )

        cert_path = os.path.join(EXAMS_DIR, f"Cert_{user_id}.pdf")
        create_certificate_pdf(cert_path, user_name, active_quiz["subject"], active_quiz["stage"], teacher_info["teacher_name"])
        with open(cert_path, "rb") as cert_file:
            await update.message.reply_document(
                document=cert_file,
                filename=f"شهادة_تقدير_{user_name}.pdf",
                caption="🎓 **تهانينا على إتمام الاختبار! تفضل شهادة التقدير الخاصة بك.**",
                parse_mode="Markdown",
            )
        return

    if any(k in user_text for k in ["انصحني", "تخصص", "جامعي", "مستقبل", "علمي لو ادبي"]):
        wait = await update.message.reply_text("🎓 جاري استشارة المرشد الأكاديمي العراقي...")
        adv_txt = generate_career_advisor_reply(user_text, first_name)
        await wait.delete()
        await update.message.reply_text(f"🎓 **نصيحة المستشار الأكاديمي لـ {first_name}:**\n\n{adv_txt}")
        return

    if user_text.startswith("ابحث عن") or user_text.startswith("بحث عن"):
        kw = user_text.replace("ابحث عن", "").replace("بحث عن", "").strip()
        if kw:
            search_res = search_inside_books(kw)
            await update.message.reply_text(search_res, parse_mode="Markdown")
            return

    book_match = find_book_text(user_text)

    if any(k in user_text for k in ["اشرح", "وضح", "حل المسألة", "حل السؤال"]) and not any(
        t in user_text for t in ["عراقي", "تحشيش", "حشش", "واقعي"]
    ):
        wait = await update.message.reply_text(f"💡 جاري إعداد شرح عراقي مبسط مخصص لمستواك ({student_lvl}) يا {first_name}...")
        book_ctx = book_match[2] if book_match else ""
        explanation = explain_topic_or_photo(
            prompt_text=user_text, book_context=book_ctx, student_name=first_name, student_level=student_lvl
        )
        await wait.delete()
        for i in range(0, len(explanation), 4000):
            await update.message.reply_text(explanation[i : i + 4000])
        return

    if not book_match:
        books = get_all_books()
        avail = "\n".join([f"• {s} ({st})" for _, st, s in books]) if books else "لا توجد كتب مخزنة بعد."
        await update.message.reply_text(
            f"🤔 يرجى ذكر اسم المادة والفصل بوضوح.\n\n📚 **الكتب المتوفرة:**\n{avail}",
            parse_mode="Markdown",
        )
        return

    stage, subject, full_text = book_match

    if any(k in user_text for k in ["صوت", "اقرأ لي", "بصمة"]):
        wait = await update.message.reply_text(f"🎙️ جاري تسجيل بصمة صوتية حقيقية لمادة **{subject}**...")
        pod_txt = generate_night_before_podcast(stage, subject, full_text, user_text)
        mp3_path = os.path.join(EXAMS_DIR, f"Voice_{user_id}.mp3")
        ok = text_to_arabic_voice_mp3(pod_txt, mp3_path)
        await wait.delete()
        if ok:
            with open(mp3_path, "rb") as audio_file:
                await update.message.reply_voice(
                    voice=audio_file,
                    caption=f"🎧 **ملخص صوتي: {subject} ({stage})**",
                    parse_mode="Markdown",
                )
        for i in range(0, len(pod_txt), 4000):
            await update.message.reply_text(pod_txt[i : i + 4000])
        return

    if any(k in user_text for k in ["مرشحات", "وزاريات", "توقعات"]):
        wait = await update.message.reply_text(f"🔥 جاري استخراج المرشحات الذهبية والأسئلة الوزارية المتكررة لمادة **{subject}**...")
        pred_txt = generate_ministerial_predictions(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(pred_txt), 4000):
            await update.message.reply_text(pred_txt[i : i + 4000])
        return

    if any(k in user_text for k in ["ليلة الامتحان", "بودكاست", "مراجعة سريعة"]):
        wait = await update.message.reply_text(f"🎧 جاري تجهيز مراجعة ليلة الامتحان السريعة لمادة **{subject}**...")
        pod_txt = generate_night_before_podcast(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(pod_txt), 4000):
            await update.message.reply_text(pod_txt[i : i + 4000])
        return

    if any(k in user_text for k in ["قارن", "مقارنة", "الفرق بين"]):
        wait = await update.message.reply_text(f"⚖️ جاري تنظيم المقارنة النموذجية في مادة **{subject}**...")
        comp_txt = generate_smart_comparison(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(comp_txt), 4000):
            await update.message.reply_text(comp_txt[i : i + 4000])
        return

    if any(k in user_text for k in ["مسائل", "قوانين", "حسابية"]):
        wait = await update.message.reply_text(f"🧪 جاري استخراج القوانين وحل المسائل الحسابية خطوة بخطوة لمادة **{subject}**...")
        laws_txt = generate_math_laws_trainer(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(laws_txt), 4000):
            await update.message.reply_text(laws_txt[i : i + 4000])
        return

    if "تحدي السرعة" in user_text or "تحدي" in user_text:
        wait = await update.message.reply_text(f"⏱️🔥 استعد لتحدي السرعة في **{subject}** (جائزة +30 نقطة)...")
        speed_q = generate_interactive_quiz_questions(
            stage, subject, full_text, f"أسئلة سريعة ومركزة جداً: {user_text}", first_name, student_lvl
        )
        save_active_quiz(user_id, stage, subject, speed_q)
        register_or_add_points(user_id, user_name, 5)
        await wait.delete()
        await update.message.reply_text(
            f"⏱️⚡ **تحدي الدقيقة الواحدة الخاص بـ {first_name} في {subject} ({stage}):**\n"
            f"أجب بسرعة الآن لتحصل على **+30 نقطة إضافية**!\n\n{speed_q}"
        )
        return

    if any(k in user_text for k in ["حشش", "تحشيش", "عراقي", "واقعي", "رسومات"]):
        wait = await update.message.reply_text(
            f"😂🎨 جاري تحضير شرح عراقي تحشيشي مخصص لـ **{first_name}** (مستوى {student_lvl}) في **{subject}**..."
        )
        tahshish_txt = generate_iraqi_tahshish_explanation(
            stage, subject, full_text, user_text, first_name, student_lvl
        )
        await wait.delete()
        for i in range(0, len(tahshish_txt), 4000):
            await update.message.reply_text(tahshish_txt[i : i + 4000])
        return

    if any(k in user_text for k in ["مخطط", "تشجير", "خريطة ذهنية", "خرائط"]):
        wait = await update.message.reply_text(f"🗺️ جاري رسم المخططات الشجرية والخرائط الذهنية لمادة **{subject}**...")
        diagram_txt = generate_mindmap_and_diagrams(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(diagram_txt), 4000):
            await update.message.reply_text(diagram_txt[i : i + 4000])

        diag_pdf = os.path.join(EXAMS_DIR, f"Mindmap_{subject}_{user_id}.pdf".replace(" ", "_"))
        create_exam_pdf(
            output_path=diag_pdf,
            teacher_info=teacher_info,
            stage=stage,
            subject=subject,
            exam_type="المخططات الذهنية والتشجير",
            model_label="نسخة الطالب",
            questions_text=diagram_txt,
        )
        with open(diag_pdf, "rb") as f:
            await update.message.reply_document(
                document=f,
                filename=f"مخطط_{subject}_{stage}.pdf",
                caption=f"🗺️ **تفضل مخططات {subject} جاهزة للطباعة!**",
                parse_mode="Markdown",
            )
        return

    if "بطاقات" in user_text or "فلاش" in user_text:
        wait = await update.message.reply_text(f"🃏 جاري إعداد بطاقات استذكار سريعة لمادة **{subject}**...")
        cards_txt = generate_flashcards(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(cards_txt), 4000):
            await update.message.reply_text(cards_txt[i : i + 4000])
        return

    if "حضر درس" in user_text or "تحضير درس" in user_text:
        wait = await update.message.reply_text(f"📋 جاري إعداد خطة تحضير درس نموذجية لمادة **{subject}**...")
        plan_txt = generate_lesson_plan(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(plan_txt), 4000):
            await update.message.reply_text(plan_txt[i : i + 4000])
        return

    if any(k in user_text for k in ["جدول", "خطة مراجعة", "نظمني"]):
        wait = await update.message.reply_text(f"📅 جاري تصميم جدول مراجعة مخصص لمادة **{subject}**...")
        schedule_txt = generate_study_schedule(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(schedule_txt), 4000):
            await update.message.reply_text(schedule_txt[i : i + 4000])
        return

    if any(k in user_text for k in ["سؤال سريع", "اختيارات", "استفتاء"]):
        wait = await update.message.reply_text(f"⚡ جاري إعداد سؤال تفاعلي سريع في **{subject}**...")
        mcq = generate_quick_poll_mcq(stage, subject, full_text, user_text)
        await wait.delete()
        if mcq:
            register_or_add_points(user_id, user_name, 5)
            await update.message.reply_poll(
                question=mcq["question"],
                options=mcq["options"],
                type=Poll.QUIZ,
                correct_option_id=mcq["correct_id"],
                explanation=mcq["explanation"],
                is_anonymous=False,
            )
        else:
            await update.message.reply_text("تعذر توليد السؤال السريع حالياً، حاول مرة أخرى.")
        return

    if any(k in user_text for k in ["لخص", "تلخيص", "ملخص", "ملزمة"]):
        wait = await update.message.reply_text(f"📖 جاري إعداد **ملخص مركز (ملزمة PDF + نص)** لمادة **{subject} ({stage})**...")
        summary_text = generate_chapter_summary(stage, subject, full_text, user_text)
        await wait.delete()
        for i in range(0, len(summary_text), 4000):
            await update.message.reply_text(summary_text[i : i + 4000])

        sum_pdf = os.path.join(EXAMS_DIR, f"Summary_{subject}_{user_id}.pdf".replace(" ", "_"))
        create_exam_pdf(
            output_path=sum_pdf,
            teacher_info=teacher_info,
            stage=stage,
            subject=subject,
            exam_type="ملزمة المراجعة المركزة",
            model_label="نسخة الطالب",
            questions_text=summary_text,
        )
        with open(sum_pdf, "rb") as f:
            await update.message.reply_document(
                document=f,
                filename=f"ملزمة_{subject}_{stage}.pdf",
                caption=f"📚 **تفضل ملزمة {subject} جاهزة للطباعة!**",
                parse_mode="Markdown",
            )
        return

    if any(k in user_text for k in ["اختبرني", "اختبار", "امتحني"]):
        wait = await update.message.reply_text(
            f"📝 جاري تجهيز اختبار تفاعلي فريد مخصص لـ **{first_name}** (مستوى {student_lvl}) في **{subject}**..."
        )
        quiz_questions = generate_interactive_quiz_questions(
            stage, subject, full_text, user_text, first_name, student_lvl
        )
        save_active_quiz(user_id, stage, subject, quiz_questions)
        await wait.delete()

        cancel_btn = InlineKeyboardMarkup(
            [[InlineKeyboardButton("❌ إلغاء الاختبار", callback_data="cancel_quiz")]]
        )
        await update.message.reply_text(
            f"📝 **اختبار {subject} — {stage} (نسخة خاصة بـ {first_name} — مستوى {student_lvl}):**\n\n"
            f"{quiz_questions}\n\n"
            f"✍️ **طريقة الإجابة:** أرسل إجاباتك الآن في رسالة واحدة (مرقمة 1 إلى 5) "
            f"**أو صوّر ورقة حلك بالكاميرا وأرسلها** ليقوم البوت بتصحيحها فوراً!",
            reply_markup=cancel_btn,
        )
        return

    if "وزاري" in user_text or "نهاية" in user_text or "نهايه" in user_text:
        exam_mode = "ministerial"
        exam_title = "أسئلة الامتحان الوزاري / نهاية السنة"
    elif "نصف" in user_text or "نص" in user_text:
        exam_mode = "midyear"
        exam_title = "أسئلة امتحان نصف السنة"
    elif "غير منتهي" in user_text or "غير منتهيه" in user_text or "مفتوح" in user_text:
        exam_mode = "infinite"
        exam_title = "بنك الأسئلة التدريبي غير المنتهي"
    else:
        exam_mode = "monthly"
        exam_title = "أسئلة الامتحان الشهري"

    wants_three_models = any(k in user_text for k in ["3 نماذج", "ثلاث نماذج", "3نماذج", "نماذج"])

    if wants_three_models:
        wait = await update.message.reply_text(
            f"🖨️ جاري إعداد **3 نماذج امتحانية مختلفة (A, B, C)** لمادة **{subject}**..."
        )

        for model_char in ["A", "B", "C"]:
            model_name = f"نموذج {model_char}"
            q_text = generate_exam_content(
                stage, subject, full_text, user_text, exam_mode, model_name, first_name, student_lvl
            )

            pdf_filename = f"{subject}_{stage}_Model_{model_char}_{user_id}.pdf".replace(" ", "_")
            pdf_path = os.path.join(EXAMS_DIR, pdf_filename)

            create_exam_pdf(
                output_path=pdf_path,
                teacher_info=teacher_info,
                stage=stage,
                subject=subject,
                exam_type=exam_title,
                model_label=model_name,
                questions_text=q_text,
            )

            with open(pdf_path, "rb") as pdf_file:
                await update.message.reply_document(
                    document=pdf_file,
                    filename=f"أسئلة_{subject}_{model_name}.pdf",
                    caption=f"📄 **{exam_title} — {model_name}**\n👨‍🏫 {teacher_info['teacher_name']}",
                    parse_mode="Markdown",
                )

        await wait.delete()
        return

    wait = await update.message.reply_text(
        f"🧠 جاري إعداد **{exam_title}** مخصصة لـ **{first_name}** (مستوى {student_lvl}) في **{subject}**..."
    )
    q_text = generate_exam_content(
        stage, subject, full_text, user_text, exam_mode, "نسخة خاصة", first_name, student_lvl
    )

    pdf_filename = f"{subject}_{stage}_Exam_{user_id}.pdf".replace(" ", "_")
    pdf_path = os.path.join(EXAMS_DIR, pdf_filename)
    create_exam_pdf(
        output_path=pdf_path,
        teacher_info=teacher_info,
        stage=stage,
        subject=subject,
        exam_type=exam_title,
        model_label=f"نسخة {first_name}",
        questions_text=q_text,
    )

    await wait.delete()

    reply_markup = None
    if exam_mode == "infinite":
        cb_data = f"more_inf|{stage}|{subject}|{user_text[:30]}"
        reply_markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("♾️ توليد أسئلة جديدة أخرى (غير منتهي)", callback_data=cb_data)]]
        )

    for i in range(0, len(q_text), 4000):
        is_last = i + 4000 >= len(q_text)
        await update.message.reply_text(
            q_text[i : i + 4000], reply_markup=reply_markup if is_last else None
        )

    with open(pdf_path, "rb") as pdf_file:
        await update.message.reply_document(
            document=pdf_file,
            filename=f"ورقة_{subject}_{stage}.pdf",
            caption=f"🖨️ **نسخة PDF جاهزة للطباعة بعلمتك المائية:** `{teacher_info['watermark_text']}`",
            parse_mode="Markdown",
        )


# خادم ويب مصغر لضمان عمل البوت على الخطة المجانية 100% ($0) في Render
class KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Alkinani Edu Bot is Running 24/7 Free!")


def start_dummy_web_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), KeepAliveHandler)
    server.serve_forever()


def main():
    threading.Thread(target=start_dummy_web_server, daemon=True).start()
    init_db()
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("setname", set_teacher_command))
    app.add_handler(CommandHandler("addhw", add_homework_command))
    app.add_handler(CommandHandler("hw", list_homeworks_command))
    app.add_handler(CommandHandler("rank", rank_command))
    app.add_handler(CommandHandler("books", list_books_command))
    app.add_handler(CommandHandler("top", leaderboard_command))
    app.add_handler(CommandHandler("grades", grades_command))
    app.add_handler(CommandHandler("mistakes", mistakes_command))
    app.add_handler(CommandHandler("translate", translate_command))
    app.add_handler(CommandHandler("delbook", delbook_command))
    app.add_handler(CommandHandler("tip", tip_command))
    app.add_handler(CommandHandler("broadcast", broadcast_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_pdf_upload))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo_answer))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_request))

    logger.info("بوت الكناني التعليمي الذكي يعمل الآن على الخطة المجانية 24/7...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
