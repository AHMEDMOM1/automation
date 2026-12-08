config/settings.py — Centralised configuration loader.

Reads environment variables from `.env` (via python-dotenv) and exposes
all settings used across the three layers.
"""

import json
import os
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any
from dotenv import load_dotenv

# ── Helpers ───────────────────────────────────────────────────────────

def _parse_env_list(key: str, default: str = "[]") -> list[str]:
    """Safely parse a list from env, supporting JSON or comma-separated strings."""
    val = os.getenv(key, default).strip()
    if not val:
        return []
    if val.startswith("["):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
    return [x.strip() for x in val.split(",") if x.strip()]

def _parse_env_dict(key: str, default: str = "{}") -> dict[str, Any]:
    """Safely parse a dict from env JSON."""
    val = os.getenv(key, default).strip()
    try:
        parsed = json.loads(val)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {}

# ── Load .env from project root ───────────────────────────────────────
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_PROJECT_ROOT / ".env")

# ── Telegram ──────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_ALLOWED_CHAT_IDS: list[str] = _parse_env_list("TELEGRAM_ALLOWED_CHAT_IDS", "")
REQUIRE_ALLOWED_CHAT_IDS: bool = (
    os.getenv("REQUIRE_ALLOWED_CHAT_IDS", "false").lower() == "true"
)
TELEGRAM_WEBHOOK_URL: str = os.getenv("TELEGRAM_WEBHOOK_URL", "").strip().rstrip("/")
TELEGRAM_WEBHOOK_SECRET: str = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
PORT: int = int(os.getenv("PORT", os.getenv("WEBSITES_PORT", "8000")))

# ── WhatsApp Backend ("selenium" or "neonize") ────────────────────────
WHATSAPP_SOURCE: str = os.getenv("WHATSAPP_SOURCE", "selenium")
WA_DATA_DIR: Path = Path(
    os.getenv("WA_DATA_DIR", str(_PROJECT_ROOT / ".tmp" / "wa_data"))
)
NEONIZE_SYNC_WAIT: int = int(os.getenv("NEONIZE_SYNC_WAIT", "12"))

# Browser profile directory (persists QR login between runs)
SELENIUM_PROFILE_DIR: str = os.getenv(
    "SELENIUM_PROFILE_DIR",
    str(_PROJECT_ROOT / "selenium-profile"),
)
SELENIUM_HEADLESS: bool = os.getenv("SELENIUM_HEADLESS", "false").lower() == "true"
CHROME_BINARY: str = os.getenv("CHROME_BINARY", "")
CHROMEDRIVER_PATH: str = os.getenv("CHROMEDRIVER_PATH", "")

# Seconds to wait for WhatsApp Web to load / QR scan
SELENIUM_INITIAL_WAIT: int = int(os.getenv("SELENIUM_INITIAL_WAIT", "15"))

# Seconds to wait after opening a group chat
SELENIUM_CHAT_WAIT: int = int(os.getenv("SELENIUM_CHAT_WAIT", "4"))

# How many messages to read from the bottom of each chat
LAST_N_MESSAGES: int = int(os.getenv("LAST_N_MESSAGES", "50"))

# ── WhatsApp Group Names (JSON array or comma-separated) ──────────────
WHATSAPP_GROUP_NAMES: list[str] = _parse_env_list("WHATSAPP_GROUP_NAMES", "[]")

# ── WhatsApp Group Mapping (optional, for state tracking) ─────────────
WHATSAPP_GROUP_MAP: dict[str, str] = _parse_env_dict("WHATSAPP_GROUP_MAP", "{}")

# ── Filter Keywords (flat list for quick Selenium scraping filter) ────
FILTER_KEYWORDS: list[str] = _parse_env_list("FILTER_KEYWORDS", "[]")

# ── FreeLLMAPI (LLM) ─────────────────────────────────────────────────
FREELLMAPI_BASE_URL: str = os.getenv(
    "FREELLMAPI_BASE_URL", "http://127.0.0.1:31415/v1"
).rstrip("/")
FREELLMAPI_API_KEY: str = os.getenv("FREELLMAPI_API_KEY", "")
FREELLMAPI_MODEL: str = os.getenv("FREELLMAPI_MODEL", "auto")

# ── Digest behaviour ─────────────────────────────────────────────────
_state_store_env = os.getenv("DIGEST_STATE_STORE", ".tmp/state.json")
DIGEST_STATE_STORE: Path = (
    Path(_state_store_env)
    if Path(_state_store_env).is_absolute()
    else _PROJECT_ROOT / _state_store_env
)
_artifacts_dir_env = os.getenv("DIGEST_ARTIFACTS_DIR", ".tmp/digests")
DIGEST_ARTIFACTS_DIR: Path = (
    Path(_artifacts_dir_env)
    if Path(_artifacts_dir_env).is_absolute()
    else _PROJECT_ROOT / _artifacts_dir_env
)
_user_prefs_env = os.getenv("USER_PREFS_STORE", ".tmp/user_prefs.json")
USER_PREFS_STORE: Path = (
    Path(_user_prefs_env)
    if Path(_user_prefs_env).is_absolute()
    else _PROJECT_ROOT / _user_prefs_env
)

# Ensure directories exist
WA_DATA_DIR.mkdir(parents=True, exist_ok=True)
DIGEST_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
DIGEST_STATE_STORE.parent.mkdir(parents=True, exist_ok=True)
USER_PREFS_STORE.parent.mkdir(parents=True, exist_ok=True)

SEND_EMPTY_GROUPS: bool = os.getenv("SEND_EMPTY_GROUPS", "false").lower() == "true"
MAX_MESSAGES_PER_GROUP: int = int(os.getenv("MAX_MESSAGES_PER_GROUP", "500"))
DEFAULT_TIME_WINDOW: str = os.getenv("DEFAULT_TIME_WINDOW", "24h")
TIMEZONE_OFFSET_HOURS: int = int(os.getenv("TIMEZONE_OFFSET_HOURS", "3"))
LOCAL_TZ = timezone(timedelta(hours=TIMEZONE_OFFSET_HOURS))
RETENTION_DAYS: int = int(os.getenv("RETENTION_DAYS", "30"))
AUTO_DIGEST_ENABLED: bool = os.getenv("AUTO_DIGEST_ENABLED", "false").lower() == "true"
AUTO_DIGEST_TIME: str = os.getenv("AUTO_DIGEST_TIME", "21:00")
AUTO_DIGEST_WINDOW: str = os.getenv("AUTO_DIGEST_WINDOW", "24h")

# ── University Keywords (multi-language) ──────────────────────────────────
UNIVERSITY_KEYWORDS: dict[str, list[str]] = {
    "ar": [
        "جامعة الفرات", "الفرات", "كلية", "امتحان", "محاضرة",
        "تسجيل", "دوام", "نتائج", "قسم", "مقرر", "جلسة",
        "دكتور", "أستاذ", "مخبر", "حرم جامعي",
        "مادة", "درس", "علامة", "درجة", "واجب", "بحث",
        "حضور", "غياب", "قاعة", "مختبر", "مشروع",
        "تخرج", "تخريج", "فصل", "سنة", "برنامج", "جدول",
        "طالب", "طالبة", "طلاب", "معيد", "تدريب",
        "إعلان", "تعميم", "تنويه", "تأجيل", "إلغاء", "ملغى", "ملغاة", "مؤجل",
        "عطلة", "عطله", "إجازة", "اجازة",
        "موعد", "مذاكرة", "مراجعة", "منحة", "تومر", "دورات",
        "أسئلة", "ملخص", "سلايد", "شعبة", "سكرتير", "تكميلي",
        "تكنولوجي", "تشيكمش", "جكمش", "انقلاب", "انكلاب",
        "سكورتا", "مشفى", "تأمين", "كشفية", "كود", "رابط",
        "فيزا", "فيزة", "فاينال", "ميدتيرم",
        "فيزيك", "لاب", "كملك", "مستوصف", "اذن السفر",
    ],
    "en": [
        "Al-Furat University", "Furat University", "faculty",
        "exam", "lecture", "registration", "results",
        "lesson", "subject", "course", "class", "grade",
        "homework", "assignment", "project", "lab",
        "professor", "teacher", "attendance", "schedule",
        "semester", "midterm", "final", "campus",
        "quiz", "syllabus", "deadline", "makeup", "internship",
        "slides", "announcement", "matlab",
        "code", "link", "@all", "pdf",
    ],
    "tr": [
        "Fırat Üniversitesi", "fakülte", "sınav", "sınavlar", "ders",
        "kayıt", "sonuçlar", "hoca", "lab", "laboratuvar", "vize", "final",
        "ödev", "derslik", "yoklama", "notlar", "notu", "bölüm", "müfredat",
        "devamsızlık", "staj", "iş yeri", "başlıyor", "başlıyo", "saat",
        "proje", "öğretim", "sınıf", "akademik", "dönem",
        "gelmiş", "geliyor", "program", "öğrenci",
        "katılım", "imza", "tatil", "doktor", "asistan",
        "mezuniyet", "kampus", "kampüs", "mühendislik", "yazılım",
        "çıkmış", "işyeri", "bütünleme", "büt", "sorumlu", "sorumluyuz",
        "konu", "işlenecek", "işlicem", "iptal", "duyuru", "slayt",
        "quiz", "telafi", "erteleme", "ertelendi", "ertelenmiştir",
        "olmayacak", "olmayacaktır", "yapılmayacak", "ders yok",
        "dileكçe", "obs", "tömer",
        "burs", "link", "rapor", "hafta", "soru", "soruları",
        "kredi", "danışman", "alttan", "bitirme", "inkılap",
        "vtys", "ntp", "bsg", "kod", "kodu", "@all",
        "transkript", "yurt", "kyk",
        "desenler", "kimlik", "fizik", "debsis", "girişimcilik",
    ],
}


def get_effective_keywords() -> dict[str, list[str]]:
    """Return UNIVERSITY_KEYWORDS merged with any custom FILTER_KEYWORDS from .env."""
    merged = {lang: list(words) for lang, words in UNIVERSITY_KEYWORDS.items()}
    if FILTER_KEYWORDS:
        merged["custom"] = [str(kw).strip() for kw in FILTER_KEYWORDS if str(kw).strip()]
    return merged


# ── Message Types (Categories & Priority Bonuses) ─────────────────────────
MESSAGE_TYPE_DEFS: dict[str, dict[str, Any]] = {
    "all_important": {
        "label": "🌟 أهم الرسائل (شامل)",
        "short_label": "شامل (الأهم)",
        "priority_bonus": 0,
        "semantic_hint": "جميع الرسائل الجامعية المهمة مع أولوية للإلغاءات والعطل والأساتذة والامتحانات",
        "keywords": [],
    },
    "professors": {
        "label": "👨‍🏫 أساتذة المواد",
        "short_label": "أساتذة",
        "priority_bonus": 8,
        "semantic_hint": "أي ذكر لأستاذ أو دكتور أو معيد أو كلام منقول عنه (مثل: X hoca، د. فلان، الأستاذ قال...)",
        "keywords": [
            "أستاذ", "استاذ", "دكتور", "دكتورة", "معيد", "معيدة", "مدرس", "مدرسة",
            "hocamız", "دكاترة", "الدكتور", "الأستاذ", "الاستاذ", "المعيد",
            "hoca", "hocam", "hocanın", "hocaya", "hocadan", "hocalar", "prof", "doç",
            "asistan", "öğretim görevlisi", "professor", "lecturer", "instructor",
        ],
    },
    "courses": {
        "label": "📚 أسماء المواد",
        "short_label": "مواد",
        "priority_bonus": 7,
        "semantic_hint": "أي حديث عن اسم مادة أو مقرر أو مختبر أو كود مادة (مثل: VTYS، NTP، BSG، Mikro، Fizik، الديفرنسيال...)",
        "keywords": [
            "vtys", "ntp", "bsg", "inkılap", "انقلاب", "انكلاب", "diferansiyel",
            "ديفرنسيال", "الديفرنسيال", "fizik", "فيزيك", "فيزياء", "lineer", "جبر خطي",
            "otomata", "أوتوماتا", "istatistik", "إحصاء", "احصاء", "mikroişlemci", "mikro",
            "المكرو", "ميكرو", "yapay zeka", "ذكاء اصطناعي", "işletim sistemleri",
            "نظم تشغيل", "veri yapıları", "بنى المعطيات", "veri tabanı", "قواعد بيانات",
            "veri bilimi", "علم البيانات", "algoritma", "خوارزميات", "matematik", "رياضيات",
            "bilgisayar mimarisi", "معمارية الحاسوب", "bilgisayar ağları", "شبكات",
            "tasarım desenleri", "desenler", "girişimcilik", "yazılım kalite", "matlab",
            "متلاب", "برمجة", "mongodb", "python", "java", "sql", "eem", "tömer", "تومر",
            "dersi", "dersinin", "مادة", "مقرر",
        ],
    },
    "cancellations": {
        "label": "🚫 إلغاء أو تأجيل درس",
        "short_label": "إلغاء/تأجيل",
        "priority_bonus": 20,
        "semantic_hint": "أي إلغاء أو تأجيل أو عدم انعقاد درس أو مختبر، سواء صراحةً (iptal/ملغى/مؤجل) أو ضمناً عبر سؤال وجواب (مثل سؤال «Mikro lab var mı / هل يوجد درس؟» والإجابة «Yok / لا / ما في») أو اعتذار/غياب الأستاذ أو التحويل لأونلاين",
        "keywords": [
            "إلغاء", "الغاء", "ملغى", "ملغي", "ملغاة", "تأجيل", "تاجيل", "مؤجل", "تأجل",
            "مافي درس", "ما في درس", "مافي محاضرة", "ما في محاضرة", "لن يعقد", "لن تعقد",
            "ما رح يعطي", "مارح يعطي", "لن يحضر", "ما اجى", "ما إجا", "اعتذر",
            "ما في لاب", "مافي لاب", "لا يوجد درس", "لا يوجد محاضرة", "لا يوجد مختبر", "لا يوجد لاب",
            "تعويض", "أونلاين", "اونلاين", "iptal", "ertelendi", "erteleme", "ertelenmiştir",
            "ders yok", "dersimiz yok", "lab yok", "lab olmayacak", "olmayacak", "olmayacaktır",
            "olmayacakmış", "yapılmayacak", "yapılmayacaktır", "yapılmıyor", "işlenmeyecek",
            "işlenmezse", "ders işlenmeyecek", "gelmeyecek", "gelmedi", "gelmiyor", "girmeyecek",
            "telafi", "uzaktan", "online ders", "cancelled", "canceled", "postponed",
            "rescheduled", "no class", "makeup",
        ],
    },
    "holidays": {
        "label": "🏖️ العطل الرسمية",
        "short_label": "عطل",
        "priority_bonus": 20,
        "semantic_hint": "أي عطلة رسمية أو إجازة أو تعليق دوام أو إغلاق جامعة/كليات بسبب الطقس أو الأعياد، سواء بإعلان مباشر أو بسؤال وجواب يؤكد عدم وجود دوام",
        "keywords": [
            "عطلة", "عطله", "عطل", "عطل رسمية", "إجازة", "اجازة", "تعطيل", "تعليق الدوام",
            "توقف الدوام", "لا يوجد دوام", "مافي دوام", "ما في دوام", "الدوام معلق",
            "عيد", "عطلة رسمية", "عطلة ثلجية", "tatil", "resmi tatil", "bayram", "kar tatili",
            "idari izin", "ara tatil", "yarıyıl tatili", "eğitime ara", "okullar tatil",
            "okul kapalı", "okullar kapalı", "üniversite kapalı", "valilik", "kar yağışı",
            "holiday", "vacation", "day off", "public holiday",
        ],
    },
    "exams_questions": {
        "label": "📝 الامتحانات والأسئلة",
        "short_label": "امتحانات وأسئلة",
        "priority_bonus": 10,
        "semantic_hint": "أي حديث عن الامتحانات، الأسئلة، الدورات السابقة (çıkmış/جكمش)، المواضيع الداخلة والمحذوفة (nereye kadar/çıkacak)، المواعيد، العلامات والنتائج",
        "keywords": [
            "امتحان", "امتحانات", "اختبار", "اختبارات", "مذاكرة", "أسئلة", "اسئلة", "اسئله",
            "سؤال", "أجوبة", "اجوبة", "حلول", "وين داخل", "لوين داخل", "شو داخل",
            "دورات", "تشيكمش", "جكمش", "فيزا", "فيزة", "فاينال", "ميدتيرم", "تكميلي", "كويز",
            "مراجعة", "علامة", "علامات", "درجة", "درجات", "نتائج", "نتيجة", "sınav",
            "sınavlar", "sınavı", "vize", "final", "bütünleme", "büt", "quiz", "çıkmış",
            "soru", "soruları", "sorular", "cevap", "notlar", "notu", "sonuçlar", "sonuç",
            "sorumlu", "sorumluyuz", "nereye kadar", "soracak", "soracaktı", "çıkacak",
            "çıkmayacak", "dahil", "müfredat", "konular",
            "exam", "midterm", "test", "questions", "grade", "grades", "results",
        ],
    },
    "assignments_projects": {
        "label": "💻 الواجبات والمشاريع",
        "short_label": "واجبات ومشاريع",
        "priority_bonus": 8,
        "semantic_hint": "أي واجب، وظيفة، مشروع تخرج، تدريب صيفي (staj/işyeri)، تقرير، عرض (sunum)، GitHub، أو موعد تسليم",
        "keywords": [
            "واجب", "واجبات", "وظيفة", "مشروع", "مشاريع", "تخرج", "تخريج", "بحث", "تقرير",
            "تسليم", "موعد نهائي", "تدريب", "ödev", "proje", "teslim", "bitirme", "staj",
            "işyeri", "iş yeri", "rapor", "sunum", "github", "homework", "assignment",
            "project", "deadline", "submission", "internship",
        ],
    },
    "attendance_codes": {
        "label": "✅ الحضور والأكواد والقاعات",
        "short_label": "حضور وأكواد",
        "priority_bonus": 8,
        "semantic_hint": "أي موضوع عن الحضور والغياب، التوقيع (yoklama/imza)، أكواد الدخول (Classroom/katılım kodu)، أو القاعات والمختبرات",
        "keywords": [
            "حضور", "غياب", "توقيع", "كود", "قاعة", "مدرج", "مختبر", "لاب", "تحضير", "تسجيل حضور",
            "yoklama", "yoklama alıp", "yoklama almayacak", "imza almayacak", "gitmeyin",
            "devamsızlık", "imza", "katılım", "kod", "kodu", "classroom", "class room",
            "derslik", "amfi", "amfide", "lab", "laboratuvar", "@all", "attendance", "room", "code",
        ],
    },
    "files_slides": {
        "label": "📎 الملفات والسلايدات والروابط",
        "short_label": "ملفات وسلايدات",
        "priority_bonus": 7,
        "semantic_hint": "أي ملف، سلايد، ملخص، PDF، رابط تحميل، Debsis، Drive، أو طلب ملفات محاضرات والرد عليها",
        "keywords": [
            "ملف", "ملفات", "سلايد", "سلايدات", "ملخص", "ملخصات", "كتاب", "رابط", "slayt",
            "ders notu", "notları", "debsis", "drive", "link", "slides", "notes", "syllabus",
        ],
    },
    "admin_student_life": {
        "label": "🏛️ شؤون الطلبة والـ OBS والسكن",
        "short_label": "شؤون طلبة",
        "priority_bonus": 6,
        "semantic_hint": "أي شأن إداري أو طلابي: التسجيل، الكريدي، OBS، المرشد الأكاديمي، المنح، السكن KYK، التأمين/السكورتا، الكملك، التومر، المستوصف",
        "keywords": [
            "تسجيل", "تثبيت", "منحة", "سكن", "كشف علامات", "مرشد", "سكرتير", "عريضة",
            "سكورتا", "تأمين", "مشفى", "كشفية", "كملك", "مستوصف", "اذن السفر", "obs",
            "kayıt", "transkript", "danışman", "kredi", "alttan", "dilekçe", "burs", "yurt",
            "kyk", "sigorta", "kimlik", "erasmus", "harç", "registration", "transcript",
            "scholarship",
        ],
    },
}

DEFAULT_MESSAGE_TYPES: list[str] = ["all_important"]


def normalize_message_types(raw: Any) -> list[str]:
    """Normalize selected message-type keys preserving canonical catalog order."""
    if raw is None:
        return list(DEFAULT_MESSAGE_TYPES)
    if isinstance(raw, str):
        tokens = [t.strip() for t in raw.split(",") if t.strip()]
    elif isinstance(raw, (list, tuple, set)):
        tokens = [str(t).strip() for t in raw if str(t).strip()]
    else:
        return list(DEFAULT_MESSAGE_TYPES)

    valid_set = {t for t in tokens if t in MESSAGE_TYPE_DEFS}
    specific = [k for k in MESSAGE_TYPE_DEFS if k != "all_important" and k in valid_set]
    if specific:
        return specific
    return list(DEFAULT_MESSAGE_TYPES)


def format_message_types_label(codes: list[str] | None, short: bool = False) -> str:
    """Format normalized message types into an Arabic label for UI and headers."""
    norm = normalize_message_types(codes)
    if norm == ["all_important"]:
        return MESSAGE_TYPE_DEFS["all_important"]["short_label" if short else "label"]
    if short and len(norm) > 2:
        return f"{len(norm)} فئات محددة"
    use_short = short or len(norm) > 1
    key = "short_label" if use_short else "label"
    return " + ".join(MESSAGE_TYPE_DEFS[c][key] for c in norm)
