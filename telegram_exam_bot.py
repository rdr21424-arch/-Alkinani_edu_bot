import os
import sys
import json
import sqlite3
import logging
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Optional

# إضافة مسار المكتبات المثبتة داخل /tmp/pkgs في حال وجودها على السيرفر
if "/tmp/pkgs" not in sys.path:
    sys.path.insert(0, "/tmp/pkgs")

import pypdf
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# =====================================================================
# 1. إعدادات البيئة والاتصال بـ Gemini عبر REST API المباشر
# =====================================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

BOOKS_DIR = "/tmp/alkinani_books"
DB_PATH = "/tmp/alkinani_bot.db"
os.makedirs(BOOKS_DIR, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def call_gemini(prompt: str, model: str = "gemini-2.5-flash") -> str:
    """إرسال طلب إلى Gemini API مباشرة بدون استهلاك رام لمكتبات ثقيلة."""
    if not GEMINI_API_KEY:
        return "⚠️ لم يتم ضبط متغير البيئة GEMINI_API_KEY بعد. أضفه من تبويب البيئة ثم أعد التشغيل."

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={urllib.parse.quote(GEMINI_API_KEY)}"
    )
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": prompt}],
            }
        ]
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        candidates = data.get("candidates", [])
        if not candidates:
            return "تعذر الحصول على رد من النموذج حالياً."
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "\n".join(p.get("text", "") for p in parts if "text" in p).strip()
        return text or "تعذر استخراج نص الرد."
    except Exception as exc:
        logger.error("Gemini API error: %s", exc)
        return f"❌ حدث خطأ أثناء الاتصال بالذكاء الاصطناعي: {exc}"


# =====================================================================
# 2. قاعدة بيانات بسيطة وخفيفة في /tmp
# =====================================================================
def init_db() -> None:
    """إنشاء جدول الكتب المرفوعة في قاعدة بيانات SQLite."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def save_book(title: str, content: str) -> int:
    """حفظ نص كتاب PDF في قاعدة البيانات وإرجاع معرّفه."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(
            "INSERT INTO books (title, content, created_at) VALUES (?, ?, ?)",
            (title, content, datetime.utcnow().isoformat()),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def list_books() -> list[tuple[int, str]]:
    """جلب قائمة الكتب المحفوظة."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute("SELECT id, title FROM books ORDER BY id DESC LIMIT 15")
        return [(int(r[0]), str(r[1])) for r in cur.fetchall()]
    finally:
        conn.close()


def get_book_content(book_id: Optional[int] = None) -> tuple[str, str]:
    """جلب محتوى كتاب محدد أو أحدث كتاب مرفوع."""
    conn = sqlite3.connect(DB_PATH)
    try:
        if book_id is not None:
            cur = conn.execute("SELECT title, content FROM books WHERE id = ?", (book_id,))
        else:
            cur = conn.execute("SELECT title, content FROM books ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        if not row:
            return "", ""
        return str(row[0]), str(row[1])
    finally:
        conn.close()


def extract_pdf_text(file_path: str) -> str:
    """استخراج النصوص من ملف PDF صفحة بصفحة."""
    reader = pypdf.PdfReader(file_path)
    chunks: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if txt:
            chunks.append(f"--- صفحة {idx} ---\n{txt}")
    return "\n\n".join(chunks)


# =====================================================================
# 3. أوامر ومعالجات التليجرام
# =====================================================================
def main_keyboard() -> InlineKeyboardMarkup:
    """لوحة أزرار سريعة للعمليات الأساسية."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📝 توليد أسئلة", callback_data="action_exam"),
                InlineKeyboardButton("📌 ملخص سريع", callback_data="action_summary"),
            ],
            [
                InlineKeyboardButton("📚 الكتب المرفوعة", callback_data="action_books"),
            ],
        ]
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """الترحيب بالمستخدم وشرح طريقة الاستخدام."""
    user = update.effective_user
    name = user.first_name if user and user.first_name else "طالبنا العزيز"
    msg = (
        f"أهلاً بك يا {name} في **بوت الكناني التعليمي الذكي** 🎓\n\n"
        "• أرسل أي ملف **PDF** لحفظه في المكتبة.\n"
        "• أرسل أي سؤال أو موضوع لشرحه فوراً.\n"
        "• استخدم الأمر `/exam الفصل الأول` لتوليد أسئلة امتحان.\n"
        "• استخدم الأمر `/summary الفصل الأول` لعمل ملخص مركز."
    )
    if update.message:
        await update.message.reply_text(msg, reply_markup=main_keyboard())


async def books_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """عرض الكتب المتوفرة في قاعدة البيانات."""
    books = list_books()
    if not books:
        text = "لا توجد كتب مرفوعة حالياً. أرسل ملف PDF للبدء."
    else:
        lines = ["📚 **الكتب المتوفرة:**"] + [f"• `{b_id}` — {title}" for b_id, title in books]
        text = "\n".join(lines)

    if update.message:
        await update.message.reply_text(text)
    elif update.callback_query:
        await update.callback_query.message.reply_text(text)


async def exam_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """توليد أسئلة امتحان من أحدث كتاب مرفوع."""
    topic = " ".join(context.args).strip() or "شامل"
    title, content = get_book_content()
    if not content:
        await update.message.reply_text("⚠️ ارفع ملف PDF أولاً حتى أتمكن من توليد الأسئلة منه.")
        return

    await update.message.reply_text("⏳ جاري إعداد الأسئلة...")
    prompt = (
        f"أنت مدرس خبير. من الكتاب المرفق ({title})، أعد أسئلة امتحان متنوعة حول: {topic}.\n"
        "أرفق الأجوبة النموذجية في النهاية بوضوح.\n\n"
        f"النص:\n{content[:70000]}"
    )
    ans = call_gemini(prompt)
    for i in range(0, len(ans), 3800):
        await update.message.reply_text(ans[i : i + 3800])


async def summary_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """توليد ملخص من أحدث كتاب مرفوع."""
    topic = " ".join(context.args).strip() or "أهم النقاط"
    title, content = get_book_content()
    if not content:
        await update.message.reply_text("⚠️ ارفع ملف PDF أولاً حتى أتمكن من تلخيصه.")
        return

    await update.message.reply_text("⏳ جاري إعداد الملخص...")
    prompt = (
        f"لخص الموضوع ({topic}) من الكتاب ({title}) بنقاط واضحة ومرتبة:\n\n"
        f"النص:\n{content[:70000]}"
    )
    ans = call_gemini(prompt)
    for i in range(0, len(ans), 3800):
        await update.message.reply_text(ans[i : i + 3800])


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """استقبال ملفات PDF وحفظ نصها."""
    doc = update.message.document if update.message else None
    if not doc:
        return

    file_name = doc.file_name or "book.pdf"
    if not file_name.lower().endswith(".pdf"):
        await update.message.reply_text("يرجى إرسال ملف بصيغة PDF فقط.")
        return

    await update.message.reply_text("📥 جاري تحميل الملف واستخراج النص...")
    tg_file = await doc.get_file()
    local_path = os.path.join(BOOKS_DIR, f"{doc.file_unique_id}_{file_name}")
    await tg_file.download_to_drive(custom_path=local_path)

    try:
        extracted = extract_pdf_text(local_path)
    finally:
        if os.path.exists(local_path):
            os.remove(local_path)

    if not extracted.strip():
        await update.message.reply_text("⚠️ لم أتمكن من استخراج نص واضح من هذا الملف.")
        return

    book_id = save_book(file_name, extracted)
    await update.message.reply_text(
        f"✅ تم حفظ الكتاب بنجاح!\n• المعرّف: `{book_id}`\n• الاسم: {file_name}\n• طول النص: {len(extracted)} حرف"
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """الإجابة على أسئلة المستخدم النصية بالاعتماد على الكتاب إن وُجد."""
    query = (update.message.text or "").strip() if update.message else ""
    if not query:
        return

    _, book_text = get_book_content()
    context_part = f"\nمرجع الكتاب:\n{book_text[:45000]}" if book_text else ""
    prompt = (
        "أنت مساعد تعليمي عربي واضح ومباشر. أجب عن السؤال بدقة وإيجاز.\n"
        f"السؤال: {query}{context_part}"
    )
    reply = call_gemini(prompt)
    for i in range(0, len(reply), 3800):
        await update.message.reply_text(reply[i : i + 3800])


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """معالجة ضغط الأزرار التفاعلية."""
    cq = update.callback_query
    if not cq:
        return
    await cq.answer()
    data = cq.data or ""
    if data == "action_books":
        await books_cmd(update, context)
    elif data == "action_exam":
        await cq.message.reply_text("اكتب الأمر: `/exam اسم الفصل أو الموضوع`")
    elif data == "action_summary":
        await cq.message.reply_text("اكتب الأمر: `/summary اسم الفصل أو الموضوع`")


def main() -> None:
    """تشغيل بوت التليجرام."""
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("يرجى ضبط متغير البيئة TELEGRAM_BOT_TOKEN قبل تشغيل البوت.")

    init_db()
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("books", books_cmd))
    app.add_handler(CommandHandler("exam", exam_cmd))
    app.add_handler(CommandHandler("summary", summary_cmd))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Starting Alkinani Telegram Bot...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
