import os
import sys
import json
import base64
import zipfile
import sqlite3
import logging
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional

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

_CACHED_MODEL: Optional[str] = None


def discover_best_model() -> str:
    global _CACHED_MODEL
    if _CACHED_MODEL:
        return _CACHED_MODEL

    preferred = [
        "gemini-2.5-flash",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        "gemini-1.5-flash",
        "gemini-1.5-pro",
    ]
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={urllib.parse.quote(GEMINI_API_KEY)}"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        available = [
            m["name"].replace("models/", "")
            for m in data.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]
        for cand in preferred:
            if cand in available:
                _CACHED_MODEL = cand
                return cand
        if available:
            _CACHED_MODEL = available[0]
            return available[0]
    except Exception as exc:
        logger.warning("Model discovery fallback: %s", exc)

    _CACHED_MODEL = "gemini-2.0-flash"
    return _CACHED_MODEL


def call_gemini(prompt: str, pdf_bytes: Optional[bytes] = None) -> str:
    if not GEMINI_API_KEY:
        return "⚠️ لم يتم ضبط متغير البيئة GEMINI_API_KEY بعد. أضفه من تبويب البيئة ثم أعد التشغيل."

    model = discover_best_model()
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={urllib.parse.quote(GEMINI_API_KEY)}"
    )

    parts: list[dict] = [{"text": prompt}]
    if pdf_bytes:
        parts.append(
            {
                "inline_data": {
                    "mime_type": "application/pdf",
                    "data": base64.b64encode(pdf_bytes).decode("ascii"),
                }
            }
        )

    payload = {"contents": [{"role": "user", "parts": parts}]}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        candidates = data.get("candidates", [])
        if not candidates:
            return "تعذر الحصول على رد من النموذج حالياً."
        res_parts = candidates[0].get("content", {}).get("parts", [])
        text = "\n".join(p.get("text", "") for p in res_parts if "text" in p).strip()
        return text or "تعذر استخراج نص الرد."
    except Exception as exc:
        logger.error("Gemini API error (%s): %s", model, exc)
        return f"❌ حدث خطأ أثناء الاتصال بالذكاء الاصطناعي ({model}): {exc}"


def init_db() -> None:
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
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute("SELECT id, title FROM books ORDER BY id DESC LIMIT 15")
        return [(int(r[0]), str(r[1])) for r in cur.fetchall()]
    finally:
        conn.close()


def get_book_content(book_id: Optional[int] = None) -> tuple[str, str]:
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
    reader = pypdf.PdfReader(file_path)
    chunks: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if txt:
            chunks.append(f"--- صفحة {idx} ---\n{txt}")
    return "\n\n".join(chunks)


def extract_docx_text(file_path: str) -> str:
    paragraphs: list[str] = []
    with zipfile.ZipFile(file_path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    for p in root.findall(".//w:p", ns):
        texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
        line = "".join(texts).strip()
        if line:
            paragraphs.append(line)
    return "\n".join(paragraphs)


def main_keyboard() -> InlineKeyboardMarkup:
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


async def send_long_text(message, text: str) -> None:
    for i in range(0, len(text), 3800):
        await message.reply_text(text[i : i + 3800])


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    name = user.first_name if user and user.first_name else "طالبنا العزيز"
    msg = (
        f"أهلاً بك يا {name} في **بوت الكناني التعليمي الذكي** 🎓\n\n"
        "• أرسل أي ملف **PDF** أو **Word (.docx)** لحفظه في المكتبة.\n"
        "• يمكنك كتابة طلبك مباشرة مع الملف (مثل: *سويلي أسئلة*).\n"
        "• استخدم الأمر `/exam الفصل الأول` لتوليد أسئلة امتحان.\n"
        "• استخدم الأمر `/summary الفصل الأول` لعمل ملخص مركز."
    )
    if update.message:
        await update.message.reply_text(msg, reply_markup=main_keyboard())


async def books_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    books = list_books()
    if not books:
        text = "لا توجد كتب مرفوعة حالياً. أرسل ملف PDF أو DOCX للبدء."
    else:
        lines = ["📚 **الكتب والملزمات المتوفرة:**"] + [f"• `{b_id}` — {title}" for b_id, title in books]
        text = "\n".join(lines)

    if update.message:
        await update.message.reply_text(text)
    elif update.callback_query:
        await update.callback_query.message.reply_text(text)


async def exam_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    topic = " ".join(context.args).strip() or "شامل"
    title, content = get_book_content()
    if not content:
        await update.message.reply_text("⚠️ ارفع ملف PDF أو DOCX أولاً حتى أتمكن من توليد الأسئلة منه.")
        return

    await update.message.reply_text("⏳ جاري إعداد الأسئلة...")
    prompt = (
        f"أنت مدرس خبير. من الملف المرفق ({title})، أعد أسئلة امتحان متنوعة حول: {topic}.\n"
        "أرفق الأجوبة النموذجية في النهاية بوضوح.\n\n"
        f"النص:\n{content[:70000]}"
    )
    ans = call_gemini(prompt)
    await send_long_text(update.message, ans)


async def summary_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    topic = " ".join(context.args).strip() or "أهم النقاط"
    title, content = get_book_content()
    if not content:
        await update.message.reply_text("⚠️ ارفع ملف PDF أو DOCX أولاً حتى أتمكن من تلخيصه.")
        return

    await update.message.reply_text("⏳ جاري إعداد الملخص...")
    prompt = (
        f"لخص الموضوع ({topic}) من الملف ({title}) بنقاط واضحة ومرتبة:\n\n"
        f"النص:\n{content[:70000]}"
    )
    ans = call_gemini(prompt)
    await send_long_text(update.message, ans)


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.document:
        return
    doc = update.message.document
    caption = (update.message.caption or "").strip()
    file_name = doc.file_name or "document.pdf"
    lower_name = file_name.lower()

    if not (lower_name.endswith(".pdf") or lower_name.endswith(".docx")):
        await update.message.reply_text("يرجى إرسال ملف بصيغة PDF أو Word (.docx) فقط.")
        return

    await update.message.reply_text("📥 جاري تحميل الملف واستخراج النص...")
    tg_file = await doc.get_file()
    local_path = os.path.join(BOOKS_DIR, f"{doc.file_unique_id}_{file_name}")
    await tg_file.download_to_drive(custom_path=local_path)

    extracted = ""
    try:
        if lower_name.endswith(".docx"):
            extracted = extract_docx_text(local_path)
        else:
            extracted = extract_pdf_text(local_path)
            if not extracted.strip() and os.path.getsize(local_path) <= 18 * 1024 * 1024:
                await update.message.reply_text("🔍 الملف مصوّر، جاري استخراج النص بالذكاء الاصطناعي...")
                with open(local_path, "rb") as f:
                    pdf_raw = f.read()
                ocr_res = call_gemini(
                    "استخرج النص التعليمي الكامل والواضح من صفحات هذا الملف بدقة وبدون اختصار.",
                    pdf_bytes=pdf_raw,
                )
                if not ocr_res.startswith("❌"):
                    extracted = ocr_res
    finally:
        if os.path.exists(local_path):
            os.remove(local_path)

    if not extracted.strip():
        await update.message.reply_text("⚠️ لم أتمكن من استخراج نص واضح من هذا الملف.")
        return

    book_id = save_book(file_name, extracted)
    await update.message.reply_text(
        f"✅ تم حفظ الملف بنجاح!\n• المعرّف: `{book_id}`\n• الاسم: {file_name}\n• طول النص: {len(extracted)} حرف"
    )

    if caption:
        await update.message.reply_text("⏳ جاري تنفيذ طلبك على الملف...")
        prompt = (
            f"أنت مدرس خبير. بناءً على الملف ({file_name})، نفّذ الطلب التالي بدقة ووضوح:\n"
            f"الطلب: {caption}\n\n"
            f"النص:\n{extracted[:65000]}"
        )
        ans = call_gemini(prompt)
        await send_long_text(update.message, ans)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = (update.message.text or "").strip() if update.message else ""
    if not query:
        return

    title, book_text = get_book_content()
    context_part = f"\nمرجع الملف ({title}):\n{book_text[:55000]}" if book_text else ""
    prompt = (
        "أنت مساعد تعليمي عربي واضح ومباشر. أجب عن السؤال أو نفّذ الطلب بدقة وإيجاز.\n"
        f"الطلب: {query}{context_part}"
    )
    reply = call_gemini(prompt)
    await send_long_text(update.message, reply)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
