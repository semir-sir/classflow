import os
import asyncio
import logging
import sys
import atexit
import json
import hmac
import math
import re
import time
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv
except ImportError:  # Host panels may inject the environment without python-dotenv.
    def load_dotenv(*_args, **_kwargs):
        return False
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)

import database
import teacher_registry
from database import (
    init_db, get_balances, get_credit_analysis, confirm_session, get_confirmation,
    get_confirmation_for_occurrence,
    cancel_scheduled_occurrence, get_makeup_occurrence, get_makeup_obligation,
    list_makeup_obligations, set_makeup_status,
    get_available_makeup_slots, schedule_makeup_class,
    reset_forbidden_makeup_reminders,
)
from timetable import (
    load_timetable, find_conflicts,
    next_occurrence_date, confirmation_matches_timetable_date,
)
from makeup import (
    deliver_due_makeup_reminders, notify_pending_cancelled_groups, notify_cancelled_groups,
    broadcast_scheduled_makeup,
)
from lesson_tracker import (
    handle_callback as handle_lesson_callback,
    handle_document_upload as handle_syllabus_document,
    handle_text_input as handle_lesson_text,
    post_confirmation_markup,
)
from chapter_management import (
    handle_chapter_callback,
    handle_chapter_document,
    handle_chapter_text,
)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN or BOT_TOKEN == "put_your_new_bot_token_here":
    raise RuntimeError("BOT_TOKEN is missing. Copy .env.example to .env and set it.")

_ACTIVE_TEACHER = ContextVar("classflow_active_teacher", default=None)


def _numeric_chat_id(value, label, optional=True):
    if value in (None, "") and optional:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{label} must be a numeric Telegram ID.") from exc


ADMIN_TELEGRAM_ID = _numeric_chat_id(
    os.getenv("ADMIN_TELEGRAM_ID") or "7408590806",
    "ADMIN_TELEGRAM_ID", optional=False,
)
TEACHER_INVITE_CODE = os.getenv("TEACHER_INVITE_CODE", "").strip()


def _load_teacher_profiles():
    """Build configured profiles from a JSON registry plus the legacy .env teacher."""
    profiles = {}
    profile_file = Path(os.getenv("TEACHER_PROFILES_PATH", "data/teacher_profiles.json"))
    if not profile_file.is_absolute():
        profile_file = BASE_DIR / profile_file
    if profile_file.exists():
        try:
            raw_profiles = json.loads(profile_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Could not read teacher profiles from {profile_file}.") from exc
        if not isinstance(raw_profiles, dict):
            raise RuntimeError("Teacher profile registry must be a JSON object keyed by Telegram user ID.")
        for raw_id, details in raw_profiles.items():
            if str(raw_id).startswith("REPLACE_WITH_"):
                continue
            teacher_id = _numeric_chat_id(raw_id, "Teacher Telegram user ID", optional=False)
            if not isinstance(details, dict):
                raise RuntimeError(f"Teacher profile {teacher_id} must be a JSON object.")
            missing_fields = [field for field in ("name", "course_name") if not str(details.get(field, "")).strip()]
            if not details.get("credit_hours") and not details.get("initial_balances"):
                missing_fields.append("credit_hours")
            if missing_fields:
                raise RuntimeError(
                    f"Teacher profile {teacher_id} needs these fields: {', '.join(missing_fields)}."
                )
            profiles[teacher_id] = dict(details)

    legacy_raw_id = os.getenv("TEACHER_TELEGRAM_ID")
    if legacy_raw_id:
        legacy_id = _numeric_chat_id(legacy_raw_id, "TEACHER_TELEGRAM_ID", optional=False)
        legacy = profiles.get(legacy_id, {})
        profiles[legacy_id] = {
            **legacy,
            "name": legacy.get("name") or os.getenv("TEACHER_NAME", "Teacher"),
            "course_name": legacy.get("course_name") or os.getenv("TEACHER_COURSE_NAME", "System Analysis and Design"),
            "schedule": legacy.get("schedule") or "data/timetable.json",
            "database_path": legacy.get("database_path") or "data/classflow.sqlite3",
            "timezone": legacy.get("timezone") or os.getenv("TIMEZONE", "Africa/Addis_Ababa"),
            "initial_balances": legacy.get("initial_balances") or {
                "A": float(os.getenv("INITIAL_CREDITS_A", "64")),
                "B": float(os.getenv("INITIAL_CREDITS_B", "64")),
            },
        }

    database_owners = {}
    for teacher_id, profile in profiles.items():
        profile["telegram_id"] = teacher_id
        profile.setdefault("name", f"Teacher {teacher_id}")
        profile.setdefault("course_name", "Set this teacher's course name in teacher_profiles.json")
        profile.setdefault("timezone", "Africa/Addis_Ababa")
        try:
            ZoneInfo(profile["timezone"])
        except Exception as exc:
            raise RuntimeError(f"Teacher {teacher_id} has an invalid IANA timezone.") from exc
        schedule_path = Path(profile.get("schedule", "data/timetable.json"))
        if not schedule_path.is_absolute():
            schedule_path = BASE_DIR / schedule_path
        profile["schedule_path"] = schedule_path
        profile["schedule_data"] = load_timetable(schedule_path)
        if not profile["schedule_data"]:
            raise RuntimeError(f"Teacher {teacher_id}'s timetable {schedule_path} has no schedule entries.")
        wanted_course = " ".join(str(profile["course_name"]).casefold().split())
        wanted_title = wanted_course.split("(", 1)[0].strip()
        profile["regular_sessions"] = []
        for item in profile["schedule_data"]:
            timetable_course = " ".join(str(item.get("course", "")).casefold().split())
            timetable_title = timetable_course.split("(", 1)[0].strip()
            if (timetable_course == wanted_course or timetable_title == wanted_title
                    or timetable_title.startswith(wanted_title + " (")):
                profile["regular_sessions"].append(item)
        profile["database_path"] = Path(profile.get("database_path", f"data/teachers/{teacher_id}.sqlite3"))
        if not profile["database_path"].is_absolute():
            profile["database_path"] = BASE_DIR / profile["database_path"]
        profile["database_path"] = profile["database_path"].resolve()
        if profile["database_path"] in database_owners:
            raise RuntimeError(
                f"Teachers {database_owners[profile['database_path']]} and {teacher_id} cannot share a database file."
            )
        database_owners[profile["database_path"]] = teacher_id
        credit_hours = profile.get("credit_hours")
        if isinstance(credit_hours, (int, float)):
            initial_balances = {"A": credit_hours, "B": credit_hours}
        elif isinstance(credit_hours, dict):
            initial_balances = credit_hours
        else:
            initial_balances = profile.get("initial_balances") or {"A": 64, "B": 64}
        profile["initial_balances"] = {
            section: float(hours) for section, hours in initial_balances.items()
        }
        if set(profile["initial_balances"]) != {"A", "B"} or any(
            value < 0 for value in profile["initial_balances"].values()
        ):
            raise RuntimeError(f"Teacher {teacher_id} credit_hours must contain nonnegative A and B values.")
    return profiles


TEACHER_PROFILES = _load_teacher_profiles()
_INITIALIZED_TEACHER_DATABASES = set()


def _profile_from_account(account):
    """Resolve an approved registry account to an isolated runtime workspace."""
    teacher_id = int(account["telegram_id"])
    configured = TEACHER_PROFILES.get(teacher_id)
    if configured:
        return configured
    course_name = account["course_name"]
    timezone = os.getenv("TIMEZONE", "Africa/Addis_Ababa")
    try:
        ZoneInfo(timezone)
    except Exception as exc:
        raise RuntimeError("TIMEZONE is not a valid IANA time zone.") from exc
    schedule_path = BASE_DIR / "data" / "timetable.json"
    schedule_data = load_timetable(schedule_path)
    wanted = " ".join(str(course_name).casefold().split())
    wanted_title = wanted.split("(", 1)[0].strip()
    regular_sessions = []
    for item in schedule_data:
        course = " ".join(str(item.get("course", "")).casefold().split())
        title = course.split("(", 1)[0].strip()
        if course == wanted or title == wanted_title or title.startswith(wanted_title + " ("):
            regular_sessions.append(item)
    return {
        "telegram_id": teacher_id,
        "name": account["name"],
        "course_name": course_name,
        "schedule_path": schedule_path,
        "schedule_data": schedule_data,
        "regular_sessions": regular_sessions,
        "database_path": (BASE_DIR / "data" / "teachers" / f"{teacher_id}.sqlite3").resolve(),
        "timezone": timezone,
        "initial_balances": {
            section: float(account["credit_hours"][section]) for section in ("A", "B")
        },
    }


def current_profile():
    profile = _ACTIVE_TEACHER.get()
    if profile is None:
        raise RuntimeError("No teacher profile is active for this update.")
    return profile


def current_teacher_id():
    return current_profile()["telegram_id"]


def current_schedule():
    return current_profile()["schedule_data"]


def current_regular_sessions():
    return current_profile()["regular_sessions"]


def current_timezone():
    return current_profile()["timezone"]


def current_groups():
    """Return only this teacher's explicitly linked section groups."""
    return database.get_teacher_section_groups(current_teacher_id())


def current_group_links():
    return database.get_section_group_links(current_teacher_id())


def initialize_teacher_database(profile):
    """Apply the idempotent additive schema setup once per tenant DB per process."""
    path = Path(profile["database_path"]).resolve()
    if path in _INITIALIZED_TEACHER_DATABASES:
        return
    with database.use_database(path):
        init_db(profile["initial_balances"])
    _INITIALIZED_TEACHER_DATABASES.add(path)


async def _dispatch_for_teacher(handler, update, context):
    user = update.effective_user
    account = teacher_registry.get_teacher(user.id) if user else None
    if not account or account["status"] != "approved":
        message = update.effective_message
        query = update.callback_query
        status = account["status"] if account else None
        if status == "pending":
            denial = "⏳ Your teacher registration is waiting for admin approval."
        elif status == "suspended":
            denial = "🔒 Teacher access is currently suspended. Contact the ClassFlow admin."
        elif status == "rejected":
            denial = "ℹ️ Your previous teacher registration was declined. Use /register to submit a new request."
        else:
            denial = "🔒 Register as a teacher and wait for admin approval before using ClassFlow."
        if query:
            await query.answer(denial, show_alert=True)
        elif message:
            await message.reply_text(denial)
        return
    profile = _profile_from_account(account)
    initialize_teacher_database(profile)
    token = _ACTIVE_TEACHER.set(profile)
    try:
        with database.use_database(profile["database_path"]):
            return await handler(update, context)
    finally:
        _ACTIVE_TEACHER.reset(token)


def teacher_only(handler):
    @wraps(handler)
    async def wrapped(update, context):
        return await _dispatch_for_teacher(handler, update, context)
    return wrapped


def _teacher_dashboard_text(profile):
    balances = get_balances()
    analysis_a = get_credit_analysis("A", profile["initial_balances"].get("A", 64))
    analysis_b = get_credit_analysis("B", profile["initial_balances"].get("B", 64))
    return (
        f"🎓 Welcome, {profile['name']}!\n"
        f"📘 Course: {profile['course_name']}\n\n"
        f"💳 Credit hours\n🅰️ Section A: {balances.get('A', 0):g} remaining / "
        f"{profile['initial_balances'].get('A', 0):g} starting\n"
        f"🅱️ Section B: {balances.get('B', 0):g} remaining / "
        f"{profile['initial_balances'].get('B', 0):g} starting\n\n"
        f"📊 Confirmed sessions\n🅰️ Section A: {analysis_a['active_sessions']}\n"
        f"🅱️ Section B: {analysis_b['active_sessions']}\n\n"
        "Choose an action:"
    )

try:
    SYLLABUS_MAX_UPLOAD_MB = int(os.getenv("SYLLABUS_MAX_UPLOAD_MB", "10"))
except ValueError as exc:
    raise RuntimeError("SYLLABUS_MAX_UPLOAD_MB must be an integer between 1 and 19.") from exc
if not 1 <= SYLLABUS_MAX_UPLOAD_MB <= 19:
    raise RuntimeError("SYLLABUS_MAX_UPLOAD_MB must be an integer between 1 and 19.")
SYLLABUS_MAX_UPLOAD_BYTES = SYLLABUS_MAX_UPLOAD_MB * 1024 * 1024

_BOT_LOCK_HANDLE = None


def _acquire_process_lock():
    """Avoid two polling processes sharing the same local data directory."""
    global _BOT_LOCK_HANDLE
    lock_path = BASE_DIR / "data" / ".bot-process.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    _BOT_LOCK_HANDLE = open(lock_path, "a+b")
    try:
        if sys.platform.startswith("win"):
            import msvcrt
            _BOT_LOCK_HANDLE.seek(0)
            msvcrt.locking(_BOT_LOCK_HANDLE.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_BOT_LOCK_HANDLE.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, PermissionError, BlockingIOError) as exc:
        _BOT_LOCK_HANDLE.close()
        _BOT_LOCK_HANDLE = None
        raise RuntimeError(
            "Another ClassFlow process is already using this data directory. Stop it before starting this copy."
        ) from exc


def _release_process_lock():
    global _BOT_LOCK_HANDLE
    if _BOT_LOCK_HANDLE is None:
        return
    try:
        if sys.platform.startswith("win"):
            import msvcrt
            _BOT_LOCK_HANDLE.seek(0)
            msvcrt.locking(_BOT_LOCK_HANDLE.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(_BOT_LOCK_HANDLE.fileno(), fcntl.LOCK_UN)
    finally:
        _BOT_LOCK_HANDLE.close()
        _BOT_LOCK_HANDLE = None

def is_teacher(update: Update) -> bool:
    user = update.effective_user
    profile = _ACTIVE_TEACHER.get()
    return bool(user and profile and user.id == profile["telegram_id"])

def main_keyboard():
    links = current_group_links()
    rows = [
        [InlineKeyboardButton("✅ Confirm Regular Class", callback_data="confirm:start")],
        [InlineKeyboardButton("❌ Cancel Regular Class", callback_data="makeup:cancel:list")],
        [InlineKeyboardButton("🗓️ Makeup Obligations", callback_data="makeup:list")],
        [InlineKeyboardButton("📊 Credit Check", callback_data="credit:start")],
        [InlineKeyboardButton("📚 Courses & Lessons", callback_data="lesson:library:0")],
    ]
    for section in ("A", "B"):
        linked = links.get(section)
        label = f"🔁 Relink Section {section} · {linked['title'][:18]}" if linked else f"🔗 Link Section {section} Group"
        row = [InlineKeyboardButton(label, callback_data=f"group:link:{section}")]
        if linked:
            row.append(InlineKeyboardButton("🔓 Unlink", callback_data=f"group:unlink:{section}"))
        rows.append(row)
    return InlineKeyboardMarkup(rows)

async def edit_message_if_changed(query, text, reply_markup=None):
    try:
        await query.edit_message_text(text, reply_markup=reply_markup)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise

@teacher_only
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("chapter_upload", None)
    context.user_data.pop("chapter_add", None)
    context.user_data.pop("course_edit", None)
    context.user_data.pop("course_material_upload", None)
    await update.message.reply_text(
        _teacher_dashboard_text(current_profile()),
        reply_markup=main_keyboard()
    )
    if update.effective_chat and update.effective_chat.type != "private":
        await update.message.reply_text(
            "💬 Open this bot in a private chat and send /start to receive private makeup reminders."
        )
    elif update.effective_chat and update.effective_chat.type == "private":
        # A Forbidden response before /start means Telegram had not opened the
        # teacher's private chat. Retry those known-undelivered reminders now.
        reset_forbidden_makeup_reminders()
        await deliver_due_makeup_reminders(context.application, current_teacher_id(), current_timezone())


def _registration_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📝 Register as a Teacher", callback_data="register:start")
    ]])


async def start_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user:
        return
    if chat and chat.type in {"group", "supergroup"} and context.args:
        await handle_group_start(message, context, context.args[0])
        return
    account = teacher_registry.get_teacher(user.id)
    if account and account["status"] == "approved":
        await start(update, context)
    elif account and account["status"] == "pending":
        await message.reply_text("⏳ Your teacher registration is waiting for admin approval.")
    elif account and account["status"] == "suspended":
        await message.reply_text("🔒 Teacher access is currently suspended. Contact the ClassFlow admin.")
    else:
        if not chat or chat.type != "private":
            await message.reply_text("💬 Open a private chat with ClassFlow to register as a teacher.")
            return
        await message.reply_text(
            "🎓 Welcome to ClassFlow. Teacher access requires admin approval.\n"
            "Students and other users cannot confirm classes or send group notifications.",
            reply_markup=_registration_keyboard(),
        )


async def handle_group_start(message, context, code):
    chat = message.chat
    if chat.type not in {"group", "supergroup"}:
        await message.reply_text("Open the invite link in the section's Telegram group to link it.")
        return
    now = datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds")
    claimed = teacher_registry.consume_group_link_code(code, chat.id, now)
    if not claimed:
        await message.reply_text("⚠️ This section link is invalid, expired, or already used. Ask the teacher for a new link.")
        return

    account = teacher_registry.get_teacher(claimed["teacher_id"])
    if not account or account["status"] != "approved":
        await message.reply_text("⚠️ This teacher link is no longer active. Ask the teacher for a new link.")
        return
    profile = _profile_from_account(account)
    group_title = (getattr(chat, "title", None) or getattr(chat, "full_name", None) or "Telegram group").strip()
    group_title = group_title[:160]
    initialize_teacher_database(profile)
    with database.use_database(profile["database_path"]):
        database.link_teacher_section_group(
            claimed["teacher_id"], claimed["section"], chat.id, group_title, now
        )

    can_send = False
    try:
        member = await context.bot.get_chat_member(chat.id, context.bot.id)
        can_send = member.status in {"creator", "administrator", "member"} or (
            member.status == "restricted" and getattr(member, "can_send_messages", False)
        )
    except TelegramError:
        can_send = False
    section_name = f"Section {claimed['section']}"
    if can_send:
        await message.reply_text(f"✅ ClassFlow is linked to {section_name} for {account['name']}.")
        try:
            await context.bot.send_message(
                chat_id=claimed["teacher_id"],
                text=f"✅ {section_name} is now linked to {group_title}.",
            )
        except TelegramError:
            logging.getLogger(__name__).info("Teacher could not receive the group link confirmation.")
    else:
        instruction = (
            f"⚠️ ClassFlow was linked to {section_name}, but it cannot send messages here. "
            "Please grant the bot permission to send messages. The link is saved; retry the class action after permission is granted."
        )
        try:
            await message.reply_text(instruction)
        except TelegramError:
            pass
        try:
            await context.bot.send_message(
                chat_id=claimed["teacher_id"],
                text=f"{instruction}\nGroup: {group_title}",
            )
        except TelegramError:
            logging.getLogger(__name__).info("Teacher could not receive the group permission warning.")


async def begin_teacher_registration(message, user, context):
    if not message or not user:
        return
    chat = message.chat
    if not chat or chat.type != "private":
        await message.reply_text("💬 Please continue registration in a private chat with ClassFlow.")
        return
    now = time.monotonic()
    attempts = context.application.bot_data.setdefault("teacher_registration_attempts", {})
    for attempt_user, stamps in list(attempts.items()):
        active_stamps = [stamp for stamp in stamps if now - stamp < 60]
        if active_stamps:
            attempts[attempt_user] = active_stamps
        else:
            attempts.pop(attempt_user, None)
    recent = [stamp for stamp in attempts.get(user.id, []) if now - stamp < 60]
    if len(recent) >= 3:
        await message.reply_text("⏳ Too many registration attempts. Please wait a minute and try again.")
        return
    recent.append(now)
    attempts[user.id] = recent
    if not TEACHER_INVITE_CODE:
        context.user_data.pop("teacher_registration", None)
        await message.reply_text("Invalid invite code.")
        return
    context.user_data["teacher_registration"] = {"step": "invite"}
    await message.reply_text("🔐 Enter the teacher invite code to continue:")


async def _continue_teacher_registration(message, user, context):
    existing = teacher_registry.get_teacher(user.id)
    if existing and existing["status"] == "approved":
        await message.reply_text("✅ Your teacher dashboard is already active. Send /start to open it.")
        return
    if existing and existing["status"] == "pending":
        await message.reply_text("⏳ Your application is already waiting for admin approval.")
        return
    if existing and existing["status"] == "suspended":
        await message.reply_text("🔒 Your access is suspended. Contact the ClassFlow admin.")
        return
    context.user_data["teacher_registration"] = {"step": "name"}
    await message.reply_text("📝 Teacher registration · Step 1 of 4\nEnter your full name:")


async def register_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await begin_teacher_registration(update.effective_message, update.effective_user, context)


async def handle_registration_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("teacher_registration")
    message = update.effective_message
    user = update.effective_user
    if not state or not message or not user:
        return False
    if not update.effective_chat or update.effective_chat.type != "private":
        await message.reply_text("💬 Please enter registration details in a private chat.")
        return True
    value = (message.text or "").strip()
    step = state["step"]
    if step == "invite":
        if len(value) > 128 or not TEACHER_INVITE_CODE or not hmac.compare_digest(
            value.encode("utf-8"), TEACHER_INVITE_CODE.encode("utf-8")
        ):
            context.user_data.pop("teacher_registration", None)
            await message.reply_text("Invalid invite code.")
            return True
        await _continue_teacher_registration(message, user, context)
        return True
    if step == "name":
        if not 2 <= len(value) <= 80:
            await message.reply_text("Please enter a name between 2 and 80 characters:")
            return True
        state["name"] = value
        state["step"] = "course"
        await message.reply_text("📘 Step 2 of 4\nEnter the course name as it appears in your timetable:")
        return True
    if step == "course":
        if not 2 <= len(value) <= 120:
            await message.reply_text("Please enter a course name between 2 and 120 characters:")
            return True
        state["course_name"] = value
        state["step"] = "phone"
        await message.reply_text("📱 Step 3 of 4\nEnter a phone number where the admin can reach you:")
        return True
    if step == "phone":
        if len(value) > 32:
            await message.reply_text("Enter a phone number with no more than 32 characters:")
            return True
        compact_phone = re.sub(r"[\s().-]", "", value)
        if not re.fullmatch(r"\+?[0-9]{7,18}", compact_phone):
            await message.reply_text("Enter a valid phone number, including country code if possible:")
            return True
        state["phone"] = value
        state["step"] = "credits"
        await message.reply_text(
            "💳 Step 4 of 4\nEnter starting credit hours for Sections A and B, separated by a comma.\n"
            "Example: 3,3"
        )
        return True

    if len(value) > 40:
        await message.reply_text("Enter two credit-hour values such as 3,3:")
        return True
    pieces = [part.strip() for part in re.split(r"[,/]", value)]
    if len(pieces) == 1:
        pieces *= 2
    try:
        credits = {section: float(amount) for section, amount in zip(("A", "B"), pieces, strict=True)}
    except (ValueError, TypeError):
        await message.reply_text("Enter two numbers such as 3,3 (Section A hours, Section B hours):")
        return True
    if any(not math.isfinite(hours) or hours < 0 for hours in credits.values()):
        await message.reply_text("Credit hours must be finite, nonnegative numbers. Try again:")
        return True

    status, account = teacher_registry.submit_registration(
        user.id, state["name"], state["course_name"], state["phone"], credits
    )
    context.user_data.pop("teacher_registration", None)
    if status == "approved":
        await message.reply_text("✅ Your account is already approved. Send /start to open your dashboard.")
        return True
    if status == "pending":
        admin_text = (
            "🆕 Teacher registration awaiting review\n\n"
            f"👤 Name: {account['name']}\n"
            f"🆔 Telegram ID: {account['telegram_id']}\n"
            f"📘 Course: {account['course_name']}\n"
            f"📱 Phone: {account['phone']}\n"
            f"💳 Credits: Section A {credits['A']:g} · Section B {credits['B']:g}"
        )
        admin_notified = True
        try:
            await context.bot.send_message(
                chat_id=ADMIN_TELEGRAM_ID,
                text=admin_text,
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Approve", callback_data=f"admin:approve:{user.id}"),
                    InlineKeyboardButton("❌ Reject", callback_data=f"admin:reject:{user.id}"),
                ]]),
            )
        except TelegramError as exc:
            admin_notified = False
            logging.getLogger(__name__).warning(
                "Admin registration alert could not be delivered (%s); request remains pending.",
                type(exc).__name__,
            )
        await message.reply_text(
            "⏳ Your registration is saved and the admin has been notified. I’ll message you after review."
            if admin_notified else
            "⏳ Your registration is saved as pending, but Telegram could not notify the admin. "
            "The admin can still review it with /admin."
        )
        return True
    if status == "suspended":
        await message.reply_text("🔒 Your teacher access is suspended. Contact the admin to restore it.")
    else:
        await message.reply_text("⏳ Your registration is already under review.")
    return True


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await handle_registration_text(update, context):
        return
    user = update.effective_user
    account = teacher_registry.get_teacher(user.id) if user else None
    if account and account["status"] == "approved":
        await plan_makeup_text(update, context)
    elif update.effective_message:
        await update.effective_message.reply_text("Use /start to register or check your ClassFlow access.")


def _admin_dashboard_content(page=0):
    pending_page_size = 5
    approved_page_size = 8
    counts = teacher_registry.teacher_counts()
    pending = teacher_registry.list_teachers("pending")
    approved = teacher_registry.list_teachers("approved")
    page = max(0, int(page))
    pending_pages = max(1, (len(pending) + pending_page_size - 1) // pending_page_size)
    approved_pages = max(1, (len(approved) + approved_page_size - 1) // approved_page_size)
    page = min(page, max(pending_pages, approved_pages) - 1)
    lines = [
        "🔐 ClassFlow Admin Dashboard",
        f"⏳ Pending teachers: {counts.get('pending', 0)}",
        f"✅ Approved teachers: {counts.get('approved', 0)}",
        f"⏸️ Suspended teachers: {counts.get('suspended', 0)}",
        "",
        f"Pending requests · page {min(page + 1, pending_pages)}/{pending_pages}:",
    ]
    rows = []
    for account in pending[page * pending_page_size:(page + 1) * pending_page_size]:
        lines.append(
            f"• {account['name']} · {account['course_name']} · ID {account['telegram_id']} · "
            f"Phone {account['phone']} · A {account['credit_hours']['A']:g}/B {account['credit_hours']['B']:g} hrs"
        )
        rows.append([
            InlineKeyboardButton(f"✅ {account['name'][:24]}", callback_data=f"admin:approve:{account['telegram_id']}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"admin:reject:{account['telegram_id']}"),
        ])
    if not pending:
        lines.append("No pending requests.")
    lines.extend(["", f"Approved teachers · page {min(page + 1, approved_pages)}/{approved_pages}:"])
    for account in approved[page * approved_page_size:(page + 1) * approved_page_size]:
        lines.append(f"• {account['name']} · {account['course_name']} · ID {account['telegram_id']}")
        rows.append([InlineKeyboardButton(
            f"⏸️ Suspend {account['name'][:32]}",
            callback_data=f"admin:suspend:{account['telegram_id']}",
        )])
    if not approved:
        lines.append("No approved teachers.")
    if max(pending_pages, approved_pages) > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"admin:page:{page - 1}"))
        if page + 1 < max(pending_pages, approved_pages):
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"admin:page:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="admin:refresh")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, message, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or user.id != ADMIN_TELEGRAM_ID:
        if message:
            await message.reply_text("🔒 Admin access only.")
        return
    if not chat or chat.type != "private":
        await message.reply_text("💬 Open a private chat with ClassFlow and send /admin.")
        return
    context.user_data["admin_page"] = 0
    text, markup = _admin_dashboard_content()
    await message.reply_text(text, reply_markup=markup)


async def handle_registration_callback(query, context):
    if not query.data or not query.data.startswith("register:"):
        return False
    await query.answer()
    if query.data == "register:start":
        await begin_teacher_registration(query.message, query.from_user, context)
    elif query.data == "register:cancel":
        context.user_data.pop("teacher_registration", None)
        await query.edit_message_text("Registration cancelled. Send /start whenever you’re ready.")
    return True


async def handle_admin_callback(query, context):
    if not query.data or not query.data.startswith("admin:"):
        return False
    if not query.from_user or query.from_user.id != ADMIN_TELEGRAM_ID:
        await query.answer("🔒 Admin access only.", show_alert=True)
        return True
    if not query.message or query.message.chat.type != "private":
        await query.answer("Open /admin in a private chat to manage teacher access.", show_alert=True)
        return True
    await query.answer()
    parts = query.data.split(":")
    action = parts[1]
    try:
        page = max(0, int(parts[2])) if action == "page" and len(parts) == 3 else 0
    except ValueError:
        page = 0
    notice = ""
    if action in {"approve", "reject", "suspend"} and len(parts) == 3:
        try:
            teacher_id = int(parts[2])
        except ValueError:
            await query.answer("Invalid teacher ID.", show_alert=True)
            return True
        account = teacher_registry.get_teacher(teacher_id)
        if not account:
            notice = "That teacher account no longer exists."
        elif action == "approve":
            profile = _profile_from_account(account)
            initialize_teacher_database(profile)
            changed, account = teacher_registry.approve_teacher(teacher_id)
            if changed:
                notice = f"Approved {account['name']}."
                try:
                    await context.bot.send_message(
                        chat_id=teacher_id,
                        text=(
                            f"✅ Your ClassFlow teacher account is approved, {account['name']}!\n"
                            f"📘 Course: {account['course_name']}\n"
                            "Send /start to open your personal dashboard."
                        ),
                    )
                except TelegramError:
                    notice += " They need to start a private chat with the bot before a private notice can be delivered."
            else:
                notice = "That request is no longer pending."
        elif action == "reject":
            changed, account = teacher_registry.reject_teacher(teacher_id)
            if changed:
                notice = f"Rejected {account['name']}'s request."
                try:
                    await context.bot.send_message(
                        chat_id=teacher_id,
                        text="ℹ️ Your ClassFlow teacher registration was not approved. You may contact the admin for details.",
                    )
                except TelegramError:
                    notice += " Telegram could not deliver the private notice."
            else:
                notice = "That request is no longer pending."
        else:
            changed, account = teacher_registry.suspend_teacher(teacher_id)
            if changed:
                notice = f"Suspended {account['name']}'s teacher access."
                try:
                    await context.bot.send_message(
                        chat_id=teacher_id,
                        text="🔒 Your ClassFlow teacher access has been suspended. Contact the admin if you think this is a mistake.",
                    )
                except TelegramError:
                    notice += " Telegram could not deliver the private notice."
            else:
                notice = "That teacher is no longer approved."
    elif action not in {"refresh", "page"}:
        notice = "Unknown admin action."
    text, markup = _admin_dashboard_content(page)
    if notice:
        text = f"{notice}\n\n{text}"
    await edit_message_if_changed(query, text, reply_markup=markup)
    return True


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if await handle_registration_callback(query, context):
        return
    if await handle_admin_callback(query, context):
        return
    await callback(update, context)

async def show_cancellation_choices(query):
    now = datetime.now(ZoneInfo(current_timezone()))
    today = now.date()
    occurrences = []
    for offset in range(15):
        occurrence_date = today + timedelta(days=offset)
        day = occurrence_date.strftime("%A")
        for session in current_regular_sessions():
            if session["day"] != day or get_makeup_occurrence(session["id"], occurrence_date.isoformat()):
                continue
            end_at = datetime.combine(occurrence_date, datetime.strptime(session["end"], "%H:%M").time(), tzinfo=now.tzinfo)
            if end_at <= now:
                continue
            item = dict(session)
            item["class_date"] = occurrence_date.isoformat()
            occurrences.append(item)
    if not occurrences:
        await edit_message_if_changed(
            query,
            f"✅ There are no upcoming {current_profile()['course_name']} occurrences available to cancel.",
            reply_markup=main_keyboard()
        )
        return
    buttons = []
    for item in occurrences:
        buttons.append([InlineKeyboardButton(
            f"📚 {datetime.strptime(item['class_date'], '%Y-%m-%d').strftime('%a %b %d')} · Sec {item['section']} · {item['start']}–{item['end']}",
            callback_data=f"makeup:cancel:pick:{item['id']}:{item['class_date']}"
        )])
    buttons.append([InlineKeyboardButton("⬅️ Back to menu", callback_data="makeup:home")])
    await edit_message_if_changed(query, "❌ Choose a scheduled occurrence to cancel:", reply_markup=InlineKeyboardMarkup(buttons))

async def show_makeup_obligations(query):
    obligations = list_makeup_obligations()
    if not obligations:
        await query.edit_message_text("✅ There are no pending makeup obligations.", reply_markup=main_keyboard())
        return
    buttons = []
    for item in obligations:
        sections = ",".join(item["sections"].split(","))
        buttons.append([InlineKeyboardButton(
            f"🗓️ {item['original_date']} · Sec {sections} · {item['status']} · {item['course'][:28]}",
            callback_data=f"makeup:view:{item['id']}"
        )])
    buttons.append([InlineKeyboardButton("⬅️ Back to menu", callback_data="makeup:home")])
    await query.edit_message_text(
        "🗓️ Pending makeup obligations (including planned classes):",
        reply_markup=InlineKeyboardMarkup(buttons)
    )

@teacher_only
async def makeups_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_teacher(update):
        await update.effective_message.reply_text("🔒 Sorry, this bot is for the authorized teacher only.")
        return
    context.user_data.pop("chapter_upload", None)
    context.user_data.pop("chapter_add", None)
    obligations = list_makeup_obligations()
    if not obligations:
        await update.effective_message.reply_text("✅ There are no pending makeup obligations.")
        return
    await update.effective_message.reply_text(
        f"🗓️ Pending makeup obligations: {len(obligations)}. Select one to review or update:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                f"📌 #{item['id']} · {item['original_date']} · Section {item['sections']} · {item['status']}",
                callback_data=f"makeup:view:{item['id']}"
            )]
            for item in obligations
        ])
    )

async def show_makeup_detail(query, obligation_id):
    item = get_makeup_obligation(obligation_id)
    if not item:
        await query.edit_message_text("⚠️ That makeup obligation was not found.", reply_markup=main_keyboard())
        return
    sections = ", ".join(item["sections"].split(","))
    duration_hours = item["duration_minutes"] / 60
    plan = item["planned_datetime"] or "Not recorded"
    plan_duration = (f"{item['planned_duration_minutes'] / 60:g} hour(s)"
                     if item.get("planned_duration_minutes") else "Not recorded")
    text = (
        f"📘 {item['course']}\n👥 Sections: {sections}\n🗓️ Original date: {item['original_date']}\n"
        f"🕒 Original time: {item['start']}–{item['end']}\n⏱️ Duration: {duration_hours:g} hour(s)\n"
        f"📍 Status: {item['status']}\n📝 Planned makeup: {plan}\n⏳ Makeup duration: {plan_duration}"
    )
    if item["reminder_error"]:
        text += "\n⚠️ Private reminder could not be delivered. Open a private chat with the bot using /start."
    rows = []
    if item["status"] in {"Pending", "Planned"}:
        rows.extend([
            [InlineKeyboardButton("📝 Plan a Makeup", callback_data=f"makeup:status:{obligation_id}:planned")],
            [InlineKeyboardButton("✅ Completed", callback_data=f"makeup:status:{obligation_id}:completed")],
            [InlineKeyboardButton("🚫 No Makeup Required", callback_data=f"makeup:status:{obligation_id}:none")],
        ])
    rows.append([InlineKeyboardButton("⬅️ Back to obligations", callback_data="makeup:list")])
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))

async def show_makeup_days(query, obligation_id):
    item = get_makeup_obligation(obligation_id)
    if not item or item["status"] not in {"Pending", "Planned"} or item["planned_datetime"]:
        await query.edit_message_text("ℹ️ This obligation is already scheduled or closed.", reply_markup=main_keyboard())
        return
    today = datetime.now(ZoneInfo(current_timezone())).date()
    buttons = []
    for offset in range(1, 5):
        day = today + timedelta(days=offset)
        buttons.append([InlineKeyboardButton(
            f"📅 {day.strftime('%A %b %d')}", callback_data=f"makeup:plan:day:{obligation_id}:{day.isoformat()}"
        )])
    buttons.append([InlineKeyboardButton("⬅️ Back to obligation", callback_data=f"makeup:view:{obligation_id}")])
    await query.edit_message_text(
        f"📝 Plan a makeup for {item['course']} · Section(s) {item['sections']}.\n📅 Choose a day:",
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def show_makeup_durations(query, obligation_id, class_date):
    item = get_makeup_obligation(obligation_id)
    if not item:
        await query.edit_message_text("⚠️ That makeup obligation was not found.", reply_markup=main_keyboard())
        return
    buttons = [[InlineKeyboardButton(
        f"⏱️ {minutes / 60:.1f} hours", callback_data=f"makeup:plan:duration:{obligation_id}:{class_date}:{minutes}"
    )] for minutes in range(60, 181, 30)]
    buttons.append([InlineKeyboardButton("📅 Change Day", callback_data=f"makeup:status:{obligation_id}:planned")])
    await query.edit_message_text(
        f"📘 {item['course']} · Section(s) {item['sections']}\n📅 {class_date}\n⏱️ Choose makeup duration:",
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def show_makeup_slots(query, obligation_id, class_date, duration_minutes):
    item = get_makeup_obligation(obligation_id)
    if not item:
        await query.edit_message_text("⚠️ That makeup obligation was not found.", reply_markup=main_keyboard())
        return
    day = date.fromisoformat(class_date).strftime("%A")
    slots = get_available_makeup_slots(
        current_schedule(), item["sections"].split(","), day, class_date, duration_minutes,
        now=datetime.now(ZoneInfo(current_timezone())),
    )
    if not slots:
        duration_hours = duration_minutes / 60
        await query.edit_message_text(
            f"⚠️ No continuous {duration_hours:g}-hour free slot on this day for Section(s) {item['sections']}. "
            "The timetable or lunch window blocks the requested duration.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Pick Another Duration", callback_data=f"makeup:plan:durations:{obligation_id}:{class_date}")],
                [InlineKeyboardButton("📅 Change Day", callback_data=f"makeup:status:{obligation_id}:planned")],
            ])
        )
        return
    buttons = [[InlineKeyboardButton(
        f"{slot['start']}–{slot['end']}",
        callback_data=f"makeup:plan:slot:{obligation_id}:{class_date}:{duration_minutes}:{slot['start']}"
    )] for slot in slots]
    buttons.append([InlineKeyboardButton("🔄 Pick Another Duration", callback_data=f"makeup:plan:durations:{obligation_id}:{class_date}")])
    buttons.append([InlineKeyboardButton("📅 Change Day", callback_data=f"makeup:status:{obligation_id}:planned")])
    await query.edit_message_text(
        f"🟢 Available {duration_minutes / 60:g}-hour slots on {day} {class_date} · Section(s) {item['sections']}:",
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def show_credit_analysis(query, section):
    analysis = get_credit_analysis(
        section, current_profile()["initial_balances"].get(section, 64)
    )
    bar_width = 20
    filled = round(analysis["percent_used"] / 100 * bar_width)
    progress = "🟩" * filled + "⬜" * (bar_width - filled)
    text = (
        f"📊 Credit Analysis · Section {section}\n"
        f"🎯 Baseline pool: {analysis['baseline_hours']:.1f} hours\n"
        f"📉 Total hours used: {analysis['used_hours']:.1f} hours\n"
        f"💳 Remaining hours: {analysis['remaining_hours']:.1f} hours\n"
        f"🔴 Percentage used: {analysis['percent_used']:.1f}%\n"
        f"🟢 Percentage remaining: {analysis['percent_remaining']:.1f}%\n"
        f"{progress}\n"
        f"📚 Active sessions logged: {analysis['active_sessions']}"
    )
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 Check Another Section", callback_data="credit:start")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="makeup:home")],
    ]))

@teacher_only
async def plan_makeup_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await handle_chapter_text(update, context, current_teacher_id(), current_timezone()):
        return
    if await handle_lesson_text(update, context, current_teacher_id(), current_timezone()):
        return
    obligation_id = context.user_data.get("pending_makeup_plan")
    if not obligation_id or not update.effective_message:
        return
    if not is_teacher(update):
        return
    if not update.effective_chat or update.effective_chat.type != "private":
        await update.effective_message.reply_text("💬 Enter the makeup date and time in a private chat with this bot.")
        return
    try:
        local_plan = datetime.strptime(update.effective_message.text.strip(), "%Y-%m-%d %H:%M")
        local_plan = local_plan.replace(tzinfo=ZoneInfo(current_timezone())).isoformat(timespec="minutes")
        item = set_makeup_status(obligation_id, "Planned", local_plan)
    except ValueError:
        await update.effective_message.reply_text("🕒 Use YYYY-MM-DD HH:MM in local time, for example 2026-11-02 09:30.")
        return
    context.user_data.pop("pending_makeup_plan", None)
    await update.effective_message.reply_text(
        f"✅ Makeup recorded as Planned for {item['planned_datetime']} ({current_timezone()})."
    )

@teacher_only
async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the caller's sender ID only in a private chat for setup diagnostics."""
    if not update.effective_message:
        return
    context.user_data.pop("chapter_upload", None)
    context.user_data.pop("chapter_add", None)
    if not update.effective_chat or update.effective_chat.type != "private":
        await update.effective_message.reply_text("🔒 For privacy, use /myid in a private chat with this bot.")
        return
    user = update.effective_user
    if not user:
        await update.effective_message.reply_text("⚠️ Telegram did not provide a sender ID for this message.")
        return
    await update.effective_message.reply_text(f"🆔 Your Telegram user ID is: {user.id}")

async def begin_confirmation(query, context):
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    available_days = sorted({s["day"] for s in current_regular_sessions()}, key=lambda d: days.index(d) if d in days else 99)
    if not available_days:
        await query.edit_message_text(
            f"📘 No timetable entries match {current_profile()['course_name']}. "
            "The admin must add this course to the timetable before regular classes can be confirmed.",
            reply_markup=main_keyboard(),
        )
        return
    keyboard = [[InlineKeyboardButton(f"📅 {day}", callback_data=f"confirm:day:{day}")] for day in available_days]
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="confirm:cancel")])
    await query.edit_message_text(
        f"✅ Choose the day of your regular {current_profile()['course_name']} class:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )

def confirmation_mode_keyboard(session):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"👥 Section {session['section']} Only", callback_data="confirm:mode:single")],
        [InlineKeyboardButton("👥 Combine Sections A + B", callback_data="confirm:mode:combined")],
        [InlineKeyboardButton("❌ Cancel", callback_data="confirm:cancel")],
    ])

async def defer_confirmation_if_started(query, context, now_local=None):
    """Prevent a delayed section choice from confirming a class that has started."""
    pending = context.user_data.get("pending_confirm")
    if not pending:
        return False
    session = pending["session"]
    class_date = pending["class_date"]
    timezone = ZoneInfo(current_timezone())
    now_local = now_local or datetime.now(timezone)
    occurrence_date = date.fromisoformat(class_date)
    start_at = datetime.combine(
        occurrence_date, datetime.strptime(session["start"], "%H:%M").time(), tzinfo=timezone
    )
    if now_local < start_at:
        return False

    obligation = get_makeup_occurrence(session["id"], class_date)
    existing = get_confirmation_for_occurrence(session["id"], class_date, session["day"])
    if existing and not obligation:
        context.user_data.pop("pending_confirm", None)
        await query.edit_message_text(
            f"ℹ️ This regular session is already confirmed for {class_date} ({existing['sections']}), "
            f"{session['start']}–{session['end']}.",
            reply_markup=post_confirmation_markup(existing["id"]),
        )
        return True

    end_at = datetime.combine(
        occurrence_date, datetime.strptime(session["end"], "%H:%M").time(), tzinfo=timezone
    )
    notice = ""
    if obligation:
        notice = f"ℹ️ This occurrence is already tracked as makeup obligation #{obligation['id']}.\n"
    elif now_local >= end_at:
        obligation, created = cancel_scheduled_occurrence(
            session_id=session["id"], original_date=class_date, day=session["day"],
            course=session["course"], sections=[session["section"]], start=session["start"],
            end=session["end"], duration_minutes=session["duration_minutes"],
            reminder_date=(occurrence_date + timedelta(days=1)).isoformat(),
            created_at=now_local.isoformat(timespec="seconds"),
        )
        if created:
            failures = await notify_cancelled_groups(
                context.bot, obligation, current_groups(), current_timezone()
            )
            notice = f"⏰ The class on {class_date} ended before confirmation. Makeup obligation #{obligation['id']} was saved."
            notice += (
                f" Group notification failed for Section {', '.join(failures)}.\n"
                if failures else " The section group was notified.\n"
            )
        else:
            notice = f"ℹ️ This occurrence is already tracked as makeup obligation #{obligation['id']}.\n"
    else:
        notice = f"⏰ The class on {class_date} has already started and cannot be confirmed late.\n"

    next_date = next_occurrence_date(session["day"], occurrence_date + timedelta(days=1))
    for _ in range(52):
        next_iso = next_date.isoformat()
        if get_makeup_occurrence(session["id"], next_iso):
            next_date = next_occurrence_date(session["day"], next_date + timedelta(days=1))
            continue
        next_confirmation = get_confirmation_for_occurrence(session["id"], next_iso, session["day"])
        if next_confirmation:
            await query.edit_message_text(
                f"ℹ️ The next occurrence on {next_iso} is already confirmed "
                f"({next_confirmation['sections']}). Choose the following occurrence from Confirm Regular Class.",
                reply_markup=main_keyboard(),
            )
            context.user_data.pop("pending_confirm", None)
            return True
        break
    else:
        await query.edit_message_text(
            "⚠️ I couldn't find an upcoming uncancelled occurrence in the next year.",
            reply_markup=main_keyboard(),
        )
        context.user_data.pop("pending_confirm", None)
        return True

    context.user_data["pending_confirm"] = {"session": session, "class_date": next_date.isoformat()}
    await query.edit_message_text(
        f"{notice}\n✅ Choose sections for the next occurrence:\n📘 {session['course']}\n"
        f"🕒 {session['day']} {session['start']}–{session['end']}\n🗓️ Class date: {next_date.isoformat()}",
        reply_markup=confirmation_mode_keyboard(session),
    )
    return True

@teacher_only
async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_teacher(update):
        await query.edit_message_text("🔒 Sorry, this bot is for the authorized teacher only.")
        return

    data = query.data or ""
    if data.startswith("group:link:"):
        section = data.rsplit(":", 1)[1]
        if section not in {"A", "B"}:
            await query.edit_message_text("⚠️ Invalid section. Use the dashboard to try again.", reply_markup=main_keyboard())
            return
        try:
            bot_user = context.application.bot_data.get("classflow_bot_user")
            if bot_user is None:
                bot_user = await context.bot.get_me()
                context.application.bot_data["classflow_bot_user"] = bot_user
            expires = (datetime.now(ZoneInfo("UTC")) + timedelta(hours=24)).isoformat(timespec="seconds")
            code = teacher_registry.issue_group_link_code(current_teacher_id(), section, expires)
        except (TelegramError, ValueError) as exc:
            await query.edit_message_text(
                f"⚠️ Could not create a group link ({type(exc).__name__}). Please try again.",
                reply_markup=main_keyboard(),
            )
            return
        link = f"https://t.me/{bot_user.username}?startgroup={code}"
        await query.edit_message_text(
            f"🔗 Forward this one-time link to the representative for Section {section}:\n\n{link}\n\n"
            "They should open it, choose the section group, and add ClassFlow. The link expires in 24 hours.",
            reply_markup=main_keyboard(),
        )
        return
    if data.startswith("group:unlink:"):
        section = data.rsplit(":", 1)[1]
        if section not in {"A", "B"}:
            await query.edit_message_text("⚠️ Invalid section.", reply_markup=main_keyboard())
            return
        database.unlink_teacher_section_group(current_teacher_id(), section)
        teacher_registry.cancel_group_link_codes(current_teacher_id(), section)
        await query.edit_message_text(
            f"✅ Section {section} is unlinked. Use Link Section {section} Group to connect another group.",
            reply_markup=main_keyboard(),
        )
        return

    if await handle_chapter_callback(query, context, current_teacher_id(), current_timezone()):
        return

    if await handle_lesson_callback(query, context, current_teacher_id(), current_timezone()):
        return

    data = query.data or ""
    if data == "credit:start":
        await query.edit_message_text(
            "📊 Choose a section for credit analysis:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🅰️ Section A", callback_data="credit:section:A")],
                [InlineKeyboardButton("🅱️ Section B", callback_data="credit:section:B")],
                [InlineKeyboardButton("⬅️ Back", callback_data="makeup:home")],
            ])
        )
        return
    if data in {"credit:section:A", "credit:section:B"}:
        await show_credit_analysis(query, data.rsplit(":", 1)[1])
        return
    if data == "makeup:home":
        context.user_data.pop("pending_makeup_plan", None)
        await query.edit_message_text("🎓 ClassFlow — choose an action:", reply_markup=main_keyboard())
        return
    if data == "makeup:cancel:list":
        await show_cancellation_choices(query)
        return
    if data.startswith("makeup:cancel:pick:"):
        session_id, class_date = data[len("makeup:cancel:pick:"):].rsplit(":", 1)
        item = next((s for s in current_regular_sessions() if s["id"] == session_id), None)
        if not item or item["day"] != date.fromisoformat(class_date).strftime("%A"):
            await query.edit_message_text("⚠️ That timetable occurrence was not found.", reply_markup=main_keyboard())
            return
        section = item["section"]
        await query.edit_message_text(
            f"❓ Cancel this scheduled class?\n📘 {item['course']}\n👥 Section: {section}\n"
            f"🗓️ Date: {class_date} · {item['start']}–{item['end']}\n"
            "📝 This creates a makeup obligation and does not change credit-hour balances.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Confirm Cancellation", callback_data=f"makeup:cancel:confirm:{session_id}:{class_date}")],
                [InlineKeyboardButton("⬅️ Back", callback_data="makeup:cancel:list")],
            ])
        )
        return
    if data.startswith("makeup:cancel:confirm:"):
        session_id, class_date = data[len("makeup:cancel:confirm:"):].rsplit(":", 1)
        item = next((s for s in current_regular_sessions() if s["id"] == session_id), None)
        if not item or item["day"] != date.fromisoformat(class_date).strftime("%A"):
            await query.edit_message_text("That timetable occurrence was not found.", reply_markup=main_keyboard())
            return
        if item["section"] not in current_groups():
            await query.edit_message_text(
                f"🔗 Section {item['section']} has no linked Telegram group, so this class cannot be cancelled yet. "
                "Link the section group first; no cancellation record was created.",
                reply_markup=main_keyboard(),
            )
            return
        original_date = date.fromisoformat(class_date)
        now = datetime.now(ZoneInfo(current_timezone()))
        obligation, created = cancel_scheduled_occurrence(
            session_id=session_id,
            original_date=class_date,
            day=item["day"],
            course=item["course"],
            sections=[item["section"]],
            start=item["start"],
            end=item["end"],
            duration_minutes=item["duration_minutes"],
            reminder_date=(original_date + timedelta(days=1)).isoformat(),
            created_at=now.isoformat(timespec="seconds"),
        )
        if not created:
            await query.edit_message_text(
                f"ℹ️ This occurrence was already cancelled and is tracked as makeup obligation #{obligation['id']}.",
                reply_markup=main_keyboard()
            )
            return
        failures = await notify_cancelled_groups(context.bot, obligation, current_groups(), current_timezone())
        sections = ", ".join(obligation["sections"].split(","))
        text = (
            f"✅ Cancelled and tracked as makeup obligation #{obligation['id']}.\n"
            f"📘 Course: {obligation['course']}\n👥 Sections: {sections}\n"
            f"🗓️ Original date: {obligation['original_date']} · {obligation['start']}–{obligation['end']}\n"
            f"⏱️ Duration: {obligation['duration_minutes'] / 60:g} hour(s). Credit balances were not changed."
        )
        if failures:
            text += f"\n⚠️ Group notification failed for Section {', '.join(failures)}; the cancellation record is saved."
        else:
            text += "\n📣 Affected section group(s) notified."
        await query.edit_message_text(text, reply_markup=main_keyboard())
        return
    if data == "makeup:list":
        await show_makeup_obligations(query)
        return
    if data.startswith("makeup:view:"):
        await show_makeup_detail(query, int(data.rsplit(":", 1)[1]))
        return
    if data.startswith("makeup:plan:day:"):
        _, _, _, obligation_id, class_date = data.split(":", 4)
        await show_makeup_durations(query, int(obligation_id), class_date)
        return
    if data.startswith("makeup:plan:durations:"):
        obligation_id, class_date = data[len("makeup:plan:durations:"):].split(":", 1)
        await show_makeup_durations(query, int(obligation_id), class_date)
        return
    if data.startswith("makeup:plan:duration:"):
        _, _, _, obligation_id, class_date, duration_minutes = data.split(":", 5)
        await show_makeup_slots(query, int(obligation_id), class_date, int(duration_minutes))
        return
    if data.startswith("makeup:plan:slot:"):
        _, _, _, obligation_id_text, class_date, duration_text, start_time = data.split(":", 6)
        obligation_id = int(obligation_id_text)
        item = get_makeup_obligation(obligation_id)
        if not item:
            await query.edit_message_text("⚠️ That makeup obligation was not found.", reply_markup=main_keyboard())
            return
        missing_sections = [section for section in item["sections"].split(",") if section not in current_groups()]
        if missing_sections:
            await query.edit_message_text(
                f"🔗 Link the Telegram group for Section {', '.join(missing_sections)} before scheduling this makeup. "
                "No credits were deducted.",
                reply_markup=main_keyboard(),
            )
            return
        duration_minutes = int(duration_text)
        planned_local = datetime.fromisoformat(f"{class_date}T{start_time}").replace(tzinfo=ZoneInfo(current_timezone()))
        try:
            # Recheck availability on the callback to guard stale menus and duplicate clicks.
            available = get_available_makeup_slots(
                current_schedule(), item["sections"].split(","), planned_local.strftime("%A"), class_date,
                duration_minutes, now=datetime.now(ZoneInfo(current_timezone())),
            )
            if not any(slot["start"] == start_time for slot in available):
                raise ValueError("That time is no longer available. Choose another open slot.")
            saved = schedule_makeup_class(
                obligation_id, planned_local.isoformat(timespec="minutes"), duration_minutes, current_schedule()
            )
        except ValueError as exc:
            await query.edit_message_text(f"⚠️ {exc}", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🕒 Choose Another Time", callback_data=f"makeup:plan:duration:{obligation_id}:{class_date}:{duration_minutes}")],
                [InlineKeyboardButton("🗓️ Pending Obligations", callback_data="makeup:list")],
            ]))
            return
        notice, failures = await broadcast_scheduled_makeup(
            context.bot, current_teacher_id(), current_groups(), saved, current_timezone(),
        )
        await query.edit_message_text(notice, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🗓️ Pending Obligations", callback_data="makeup:list")],
            [InlineKeyboardButton("🏠 Main Menu", callback_data="makeup:home")],
        ]))
        if failures:
            logging.getLogger(__name__).warning(
                "Makeup class notification delivery failed for %s recipient(s).", len(failures)
            )
        return
    if data.startswith("makeup:status:"):
        _, _, obligation_id_text, action = data.split(":", 3)
        obligation_id = int(obligation_id_text)
        if action == "planned":
            await show_makeup_days(query, obligation_id)
            return
        status = "Completed" if action == "completed" else "No Makeup Required"
        context.user_data.pop("pending_makeup_plan", None)
        try:
            item = set_makeup_status(obligation_id, status)
        except ValueError as exc:
            await query.edit_message_text(f"⚠️ {exc}", reply_markup=main_keyboard())
            return
        await query.edit_message_text(
            f"✅ Makeup obligation #{item['id']} marked {item['status']}. Credit-hour balances were not changed.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🗓️ Pending Obligations", callback_data="makeup:list")],
                [InlineKeyboardButton("🏠 Main Menu", callback_data="makeup:home")],
            ])
        )
        return

    if data == "confirm:start":
        await begin_confirmation(query, context)
        return
    if data == "confirm:cancel":
        context.user_data.pop("pending_confirm", None)
        await query.edit_message_text("✅ Cancelled.", reply_markup=main_keyboard())
        return

    if data.startswith("confirm:day:"):
        day = data.split(":", 2)[2]
        sessions = [s for s in current_regular_sessions() if s["day"] == day]
        buttons = [
            [InlineKeyboardButton(
                f"📚 Section {s['section']} · {s['start']}–{s['end']}",
                callback_data=f"confirm:session:{s['id']}"
            )]
            for s in sessions
        ]
        buttons.append([InlineKeyboardButton("⬅️ Back", callback_data="confirm:start")])
        await query.edit_message_text(f"📅 Choose the regular class on {day}:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data.startswith("confirm:session:"):
        session_id = data.split(":", 2)[2]
        session = next((s for s in current_regular_sessions() if s["id"] == session_id), None)
        if not session:
            await query.edit_message_text("⚠️ That timetable entry could not be found. Reload and try again.")
            return
        now_local = datetime.now(ZoneInfo(current_timezone()))
        today = now_local.date()
        class_date = next_occurrence_date(session["day"], today).isoformat()
        occurrence_note = ""

        # A same-day session is confirmable only before it starts. If it has
        # ended without a confirmation, preserve it as a makeup obligation and
        # continue with the next weekly occurrence instead of broadcasting a
        # false confirmation or deducting credits for the missed class.
        if class_date == today.isoformat():
            current_obligation = get_makeup_occurrence(session["id"], class_date)
            current_confirmation = get_confirmation_for_occurrence(
                session["id"], class_date, session["day"]
            )
            if current_obligation:
                occurrence_note = (
                    f"ℹ️ The {class_date} occurrence is already cancelled and tracked as "
                    f"makeup obligation #{current_obligation['id']}.\n"
                )
                class_date = next_occurrence_date(
                    session["day"], today + timedelta(days=1)
                ).isoformat()
            elif current_confirmation:
                await query.edit_message_text(
                    f"ℹ️ This regular session is already confirmed for {class_date} "
                    f"({current_confirmation['sections']}), {session['start']}–{session['end']}.",
                    reply_markup=post_confirmation_markup(current_confirmation["id"]),
                )
                return
            else:
                start_at = datetime.combine(
                    today, datetime.strptime(session["start"], "%H:%M").time(),
                    tzinfo=now_local.tzinfo,
                )
                end_at = datetime.combine(
                    today, datetime.strptime(session["end"], "%H:%M").time(),
                    tzinfo=now_local.tzinfo,
                )
                if now_local >= start_at:
                    if now_local >= end_at:
                        current_obligation, created = cancel_scheduled_occurrence(
                            session_id=session["id"], original_date=class_date,
                            day=session["day"], course=session["course"],
                            sections=[session["section"]], start=session["start"],
                            end=session["end"], duration_minutes=session["duration_minutes"],
                            reminder_date=(today + timedelta(days=1)).isoformat(),
                            created_at=now_local.isoformat(timespec="seconds"),
                        )
                        if created:
                            failures = await notify_cancelled_groups(
                                context.bot, current_obligation, current_groups(), current_timezone()
                            )
                            occurrence_note = (
                                f"⏰ The {class_date} class had already ended. I saved it as makeup "
                                f"obligation #{current_obligation['id']} and notified its section group.\n"
                            )
                            if failures:
                                occurrence_note = (
                                    f"⏰ The {class_date} class had already ended. I saved it as makeup "
                                    f"obligation #{current_obligation['id']}; group notification failed for "
                                    f"Section {', '.join(failures)}.\n"
                                )
                        else:
                            occurrence_note = (
                                f"ℹ️ The {class_date} occurrence is already tracked as makeup obligation "
                                f"#{current_obligation['id']}.\n"
                            )
                    else:
                        occurrence_note = (
                            f"⏰ The {class_date} class has already started, so it cannot be confirmed late.\n"
                        )
                    class_date = next_occurrence_date(
                        session["day"], today + timedelta(days=1)
                    ).isoformat()

        # A future date might itself have been cancelled earlier. Skip any such
        # occurrence, but never roll back to a previous weekday.
        for _ in range(52):
            existing_obligation = get_makeup_occurrence(session["id"], class_date)
            if existing_obligation:
                if not occurrence_note:
                    occurrence_note = (
                        f"ℹ️ The {class_date} occurrence is already tracked as makeup obligation "
                        f"#{existing_obligation['id']}.\n"
                    )
                next_date = date.fromisoformat(class_date) + timedelta(days=1)
                class_date = next_occurrence_date(session["day"], next_date).isoformat()
                continue
            existing = get_confirmation_for_occurrence(session["id"], class_date, session["day"])
            if existing:
                await query.edit_message_text(
                    f"ℹ️ This regular session is already confirmed for {class_date} ({existing['sections']}), "
                    f"{session['start']}–{session['end']}.",
                    reply_markup=post_confirmation_markup(existing["id"])
                )
                return
            break
        else:
            await query.edit_message_text(
                "⚠️ I couldn't find an upcoming uncancelled occurrence in the next year. Please contact support.",
                reply_markup=main_keyboard(),
            )
            return

        context.user_data["pending_confirm"] = {"session": session, "class_date": class_date}
        await query.edit_message_text(
            f"{occurrence_note}✅ Regular class selected:\n📘 {session['course']} — Section {session['section']}\n"
            f"🕒 {session['day']} {session['start']}–{session['end']}\n"
            f"🗓️ Class date: {class_date}\n\n"
            "Teach this section only, or combine both sections?",
            reply_markup=confirmation_mode_keyboard(session)
        )
        return

    if data.startswith("confirm:mode:"):
        pending = context.user_data.get("pending_confirm")
        if not pending:
            await query.edit_message_text("⏳ Your selection expired. Start again.", reply_markup=main_keyboard())
            return
        if await defer_confirmation_if_started(query, context):
            return
        session = pending["session"]
        class_date = pending["class_date"]
        mode = data.split(":", 2)[2]
        sections = [session["section"]] if mode == "single" else ["A", "B"]
        duration = session["duration_minutes"]

        if mode == "combined":
            other_section = "B" if session["section"] == "A" else "A"
            conflicts = find_conflicts(
                current_schedule(), section=other_section, day=session["day"],
                start=session["start"], end=session["end"],
                exclude_session_id=session["id"]
            )
            if conflicts:
                details = "\n".join(
                    f"• {c['course']} (Section {c['section']}), {c['start']}–{c['end']}"
                    for c in conflicts
                )
                await query.edit_message_text(
                    f"🚫 Cannot combine Sections A + B.\nSection {other_section} has a timetable conflict:\n{details}\n\n"
                    "ℹ️ No confirmation or credit deduction was made.",
                    reply_markup=main_keyboard()
                )
                context.user_data.pop("pending_confirm", None)
                return

        target_groups = {section: current_groups().get(section) for section in sections}
        missing_sections = [section for section, chat_id in target_groups.items() if chat_id is None]
        if missing_sections:
            await query.edit_message_text(
                f"🔗 Cannot confirm yet: link a Telegram group for Section {', '.join(missing_sections)} from the dashboard. "
                "No confirmation was saved and no credits were deducted.",
                reply_markup=main_keyboard()
            )
            context.user_data.pop("pending_confirm", None)
            return
        try:
            for chat_id in set(target_groups.values()):
                group_member = await context.bot.get_chat_member(chat_id, context.bot.id)
                if group_member.status in {"left", "kicked"} or (
                    group_member.status == "restricted" and not getattr(group_member, "can_send_messages", False)
                ):
                    raise TelegramError("The bot cannot post in a configured group.")
        except TelegramError:
            await query.edit_message_text(
                "⚠️ Cannot reach one of the linked notification groups or ClassFlow cannot post there. "
                "No confirmation or credit deduction was made. Add ClassFlow to the section group with send-message permission, then relink it from the dashboard.",
                reply_markup=main_keyboard()
            )
            context.user_data.pop("pending_confirm", None)
            return

        balances = get_balances()
        if any(balances[section] < duration / 60 for section in sections):
            insufficient = [f"Section {s}: {balances[s]:g} hours remaining" for s in sections if balances[s] < duration / 60]
            await query.edit_message_text(
                "⚠️ Cannot confirm because there are not enough credit hours:\n" + "\n".join(insufficient) +
                "\nNo credits were deducted.",
                reply_markup=main_keyboard()
            )
            context.user_data.pop("pending_confirm", None)
            return

        now = datetime.now(ZoneInfo(current_timezone())).isoformat(timespec="seconds")
        if await defer_confirmation_if_started(query, context, datetime.now(ZoneInfo(current_timezone()))):
            return
        try:
            confirm_session(
                session_id=session["id"], day=session["day"], class_date=class_date, sections=sections,
                duration_hours=duration / 60, confirmed_at=now,
                course=session["course"], start=session["start"], end=session["end"]
            )
        except ValueError as exc:
            await query.edit_message_text(str(exc), reply_markup=main_keyboard())
            context.user_data.pop("pending_confirm", None)
            return

        new_balances = get_balances()
        notification_failures = []
        # Send once per distinct group. If both sections share a group, the combined
        # confirmation appears there only once.
        for chat_id in dict.fromkeys(target_groups.values()):
            destination_sections = [section for section in sections if target_groups[section] == chat_id]
            group_message = (
                f"✅ Class confirmed: {session['course']}\n"
                f"🕒 Time: {session['day']} {session['start']}–{session['end']}\n"
                f"👥 Sections: {', '.join(destination_sections)}\n"
                f"⏱️ Duration: {duration / 60:g} hour(s) per section"
            )
            try:
                await context.bot.send_message(chat_id=chat_id, text=group_message)
            except TelegramError:
                notification_failures.extend(destination_sections)
        notification_status = (
            "\nGroup notification sent to all selected section groups."
            if not notification_failures else
            f"\nConfirmation was saved, but notification failed for Section {', '.join(notification_failures)}."
        )
        summary = [
            f"✅ Confirmed: {session['course']}",
            f"🕒 Time: {session['day']} {session['start']}–{session['end']}",
            f"👥 Sections: {', '.join(sections)}",
            f"⏱️ Duration: {duration / 60:g} credit hour(s) per section",
            "💳 Remaining credit hours:",
        ]
        summary.extend([f"  ▫️ Section {s}: {new_balances[s]:g}" for s in sections])
        summary.append(notification_status)
        context.user_data.pop("pending_confirm", None)
        confirmation = get_confirmation(session["id"], class_date)
        await query.edit_message_text(
            "\n".join(summary),
            reply_markup=post_confirmation_markup(confirmation["id"]) if confirmation else main_keyboard(),
        )

@teacher_only
async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_teacher(update):
        await update.message.reply_text("🔒 Sorry, this bot is for the authorized teacher only.")
        return
    context.user_data.pop("pending_confirm", None)
    context.user_data.pop("chapter_upload", None)
    context.user_data.pop("chapter_add", None)
    await update.message.reply_text("✅ Current action cancelled.", reply_markup=main_keyboard())

async def start_makeup_reminder_task(application: Application):
    async def run_all_teacher_reminders():
        while True:
            for account in teacher_registry.list_teachers("approved"):
                try:
                    profile = _profile_from_account(account)
                    initialize_teacher_database(profile)
                    token = _ACTIVE_TEACHER.set(profile)
                    try:
                        with database.use_database(profile["database_path"]):
                            await notify_pending_cancelled_groups(
                                application.bot,
                                database.get_teacher_section_groups(profile["telegram_id"]),
                                profile["timezone"],
                            )
                            await deliver_due_makeup_reminders(
                                application, profile["telegram_id"], profile["timezone"]
                            )
                    finally:
                        _ACTIVE_TEACHER.reset(token)
                except Exception as exc:
                    logging.getLogger(__name__).error(
                        "Makeup reminder check failed (%s).", type(exc).__name__
                    )
            await asyncio.sleep(60)

    application.bot_data["makeup_reminder_tasks"] = [
        asyncio.create_task(run_all_teacher_reminders(), name="classflow-makeup-reminders")
    ]

async def stop_makeup_reminder_task(application: Application):
    tasks = application.bot_data.pop("makeup_reminder_tasks", [])
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

@teacher_only
async def syllabus_document_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await handle_chapter_document(
        update, context, current_teacher_id(), current_timezone(), SYLLABUS_MAX_UPLOAD_BYTES
    ):
        return
    await handle_syllabus_document(
        update, context, current_teacher_id(), current_timezone(), SYLLABUS_MAX_UPLOAD_BYTES
    )

def main():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "ClassFlow must be started as a standalone process; do not call main() inside asyncio.run() or another running event loop."
        )

    # Python 3.12+ may start the main thread without a current event loop.
    # PTB's synchronous run_polling() needs one registered before Application setup.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        _acquire_process_lock()
        atexit.register(_release_process_lock)
        teacher_registry.init_registry()
        for teacher_id, profile in TEACHER_PROFILES.items():
            teacher_registry.add_configured_teacher(
                teacher_id, profile["name"], profile["course_name"], profile["initial_balances"]
            )
        # Registry accounts may predate the latest schema and use per-teacher
        # database files not present in the static profile list. Migrate all
        # approved accounts before Telegram handlers or reminder jobs start.
        for account in teacher_registry.list_teachers("approved"):
            initialize_teacher_database(_profile_from_account(account))
        app = (
            Application.builder()
            .token(BOT_TOKEN)
            .post_init(start_makeup_reminder_task)
            .post_shutdown(stop_makeup_reminder_task)
            .build()
        )
        app.add_handler(CommandHandler("start", start_router))
        app.add_handler(CommandHandler("register", register_command))
        app.add_handler(CommandHandler("admin", admin_command))
        app.add_handler(CommandHandler("cancel", cancel))
        app.add_handler(CommandHandler("makeups", makeups_command))
        app.add_handler(CommandHandler("myid", my_id))
        app.add_handler(MessageHandler(filters.Document.ALL, syllabus_document_upload))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
        app.add_handler(CallbackQueryHandler(callback_router))
        print("ClassFlow Confirm Regular Class module is running.", flush=True)
        from telegram.error import Conflict
        try:
            app.run_polling(close_loop=True)
        except Conflict as exc:
            raise RuntimeError(
                "Telegram reports another process polling with this bot token. Stop the duplicate bot process and retry."
            ) from exc
    finally:
        _release_process_lock()
        # PTB normally closes the loop; clean it up too if startup exits early.
        if not loop.is_closed():
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
        asyncio.set_event_loop(None)

if __name__ == "__main__":
    main()
