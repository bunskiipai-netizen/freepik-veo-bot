"""Telegram bot: photo + prompt -> Veo 3.1 Fast video (1080p, with audio)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from io import BytesIO
from typing import cast

import httpx
from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from telegram.constants import ChatAction
from telegram.error import BadRequest as TelegramBadRequest
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from .config import Settings
from .freepik import AspectRatio, Duration, FreepikClient, FreepikError
from .storage import Storage, UserRecord

logger = logging.getLogger(__name__)


# Telegram Bot API caps inbound file downloads (getFile) at 20MB, plenty for photos.
MAX_PHOTO_BYTES = 20 * 1024 * 1024
# Rough ETA for a Veo 3.1 Fast render (used only for progress bar display).
ESTIMATED_RENDER_SECONDS = 180
# Minimum gap between progress message edits to dodge Telegram anti-spam.
MIN_PROGRESS_EDIT_INTERVAL = 15.0


# --- Conversation states ---------------------------------------------------

STATE_AWAIT_KEY = 1
STATE_AWAIT_PHOTO = 2
STATE_AWAIT_OPTIONS = 3


# --- Callback data ---------------------------------------------------------

CB_SET_KEY = "menu:setkey"
CB_CLEAR_KEY = "menu:clearkey"
CB_GENERATE = "menu:generate"
CB_STATUS = "menu:status"
CB_HELP = "menu:help"
CB_CANCEL = "menu:cancel"
# Options buttons: ``opt:<duration>:<aspect>`` e.g. ``opt:8:16x9``.
CB_OPT_PREFIX = "opt:"


# --- UI strings ------------------------------------------------------------

WELCOME = (
    "*Freepik Veo 3.1 Fast Bot*\n\n"
    "Ubah satu foto menjadi video 1080p (dengan audio) pakai model "
    "Google Veo 3.1 Fast lewat Freepik API.\n\n"
    "*Cara pakai:*\n"
    "1. Tap *🎬 Generate Video*.\n"
    "2. Kirim foto + tulis prompt sebagai *caption* foto.\n"
    "3. Pilih durasi (4/6/8 detik) + aspect ratio (16:9 / 9:16).\n"
    "4. Tunggu ±2–3 menit, bot kirim video MP4 dengan audio."
)

ADMIN_EXTRA = (
    "\n\n*Anda admin.* Perintah:\n"
    "`/adduser <ID>` — whitelist user baru\n"
    "`/removeuser <ID>` — hapus user\n"
    "`/listusers` — daftar user + status API key"
)

GUEST_MESSAGE = (
    "Halo. Bot ini hanya untuk user terdaftar.\n\n"
    "ID Telegram Anda: `{uid}`\n"
    "Kirim ID ini ke admin untuk didaftarkan."
)

HELP_TEXT = (
    "*Tips prompt Veo 3.1:*\n"
    "- Deskripsikan aksi/gerakan (contoh: `perlahan dolly in ke wajah, "
    "rambut tertiup angin`).\n"
    "- Sebutkan suasana / pencahayaan (contoh: `golden hour, sinematik`).\n"
    "- Prompt dalam bahasa Inggris biasanya lebih akurat.\n\n"
    "*Batasan:*\n"
    "- Foto: JPG/PNG/WEBP, maks 20 MB (batas Telegram).\n"
    "- Durasi output: 4, 6, atau 8 detik.\n"
    "- Resolusi: *1080p* (fixed).\n"
    "- Audio: *selalu di-generate* (built-in Veo 3.1)."
)

ASK_PHOTO = (
    "Kirim *foto* sekarang dan tulis *prompt* sebagai caption foto.\n"
    "Contoh caption: `perlahan dolly in, rambut tertiup angin, cinematic`."
)

ASK_OPTIONS = (
    "Foto & prompt diterima ✓\n"
    "Pilih durasi + aspect ratio:"
)


# --- Callback payload helpers ---------------------------------------------


def _encode_aspect(aspect: AspectRatio) -> str:
    return "16x9" if aspect == "16:9" else "9x16"


def _decode_aspect(code: str) -> AspectRatio | None:
    if code == "16x9":
        return "16:9"
    if code == "9x16":
        return "9:16"
    return None


# --- Pending media --------------------------------------------------------


@dataclass
class PendingMedia:
    image_telegram_url: str | None = None
    prompt: str | None = None


def _full_name(user: User) -> str:
    parts = [user.first_name or "", user.last_name or ""]
    return " ".join(p for p in parts if p).strip() or (user.username or str(user.id))


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:d}:{seconds % 60:02d}"


# --- Telegram file URL helper ---------------------------------------------


async def _telegram_public_url(context: ContextTypes.DEFAULT_TYPE, file_id: str) -> str:
    """Resolve a Telegram file_id to a publicly-fetchable HTTPS URL.

    Returns ``https://api.telegram.org/file/bot<TOKEN>/<file_path>`` — Freepik
    can fetch this directly. The token in the URL is expected for this API.
    """
    tg_file = await context.bot.get_file(file_id)
    return tg_file.file_path or ""


async def _send_restart_button(bot: Bot, chat_id: int) -> None:
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔁 Mulai Lagi", callback_data=CB_GENERATE)]]
    )
    with contextlib.suppress(Exception):
        await bot.send_message(
            chat_id=chat_id,
            text="Mau buat video lagi?",
            reply_markup=keyboard,
        )


# --- Permissions ----------------------------------------------------------


async def _ensure_user_record(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> UserRecord | None:
    settings: Settings = context.application.bot_data["settings"]
    storage: Storage = context.application.bot_data["storage"]

    user = update.effective_user
    if user is None:
        return None

    record = await asyncio.to_thread(storage.get_user, user.id)
    if record is not None:
        await asyncio.to_thread(
            storage.upsert_user,
            user.id,
            username=user.username,
            full_name=_full_name(user),
        )
        return record

    is_first_start = (
        update.message is not None and (update.message.text or "").startswith("/start")
    )
    bootstrap_admin = (
        is_first_start
        and not settings.admin_user_ids
        and not await asyncio.to_thread(storage.has_admin)
    )

    if bootstrap_admin:
        record = await asyncio.to_thread(
            storage.upsert_user,
            user.id,
            is_admin=True,
            username=user.username,
            full_name=_full_name(user),
        )
        if update.effective_message is not None:
            await update.effective_message.reply_text(
                f"Anda terdaftar sebagai *ADMIN* (ID `{user.id}`).",
                parse_mode="Markdown",
            )
        return record

    if update.effective_message is not None:
        await update.effective_message.reply_text(
            GUEST_MESSAGE.format(uid=user.id), parse_mode="Markdown"
        )
    return None


async def _require_admin(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> UserRecord | None:
    record = await _ensure_user_record(update, context)
    if record is None:
        return None
    if not record.is_admin:
        if update.effective_message is not None:
            await update.effective_message.reply_text("Perintah ini khusus admin.")
        return None
    return record


def _effective_api_key(record: UserRecord, settings: Settings) -> str | None:
    """User's own key wins; fallback to the shared ``FREEPIK_API_KEY`` env."""
    return record.api_key or settings.shared_freepik_api_key


# --- Main menu ------------------------------------------------------------


def _main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎬 Generate Video", callback_data=CB_GENERATE)],
            [
                InlineKeyboardButton("🔐 Set API Key", callback_data=CB_SET_KEY),
                InlineKeyboardButton("🗑 Hapus Key", callback_data=CB_CLEAR_KEY),
            ],
            [
                InlineKeyboardButton("ℹ️ Status", callback_data=CB_STATUS),
                InlineKeyboardButton("❓ Bantuan", callback_data=CB_HELP),
            ],
        ]
    )


def _api_key_line(record: UserRecord, settings: Settings) -> str:
    if record.api_key:
        return "*🔐 API key*: ✅ milik sendiri (tersimpan)"
    if settings.shared_freepik_api_key:
        return "*🔐 API key*: ♻️ pakai key bersama dari server"
    return (
        "*🔐 API key*: ❌ belum ada. Tap *Set API Key* atau kirim "
        "`/setkey <api_key_Freepik>`."
    )


async def _show_main_menu(
    target: Message, record: UserRecord, settings: Settings, *, prefix: str = ""
) -> None:
    text = prefix + ("\n\n" if prefix else "") + WELCOME
    if record.is_admin:
        text += ADMIN_EXTRA
    text += "\n\n" + _api_key_line(record, settings)
    await target.reply_text(text, parse_mode="Markdown", reply_markup=_main_menu())


# --- Commands -------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    record = await _ensure_user_record(update, context)
    if record is None or update.effective_message is None:
        return ConversationHandler.END
    settings: Settings = context.application.bot_data["settings"]
    await _show_main_menu(update.effective_message, record, settings)
    return ConversationHandler.END


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record = await _ensure_user_record(update, context)
    if record is None or update.effective_message is None:
        return
    await update.effective_message.reply_text(HELP_TEXT, parse_mode="Markdown")


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None or update.effective_message is None:
        return
    await update.effective_message.reply_text(
        f"ID Anda: `{user.id}`\nUsername: @{user.username or '(tidak ada)'}",
        parse_mode="Markdown",
    )


async def _check_api_key_live(api_key: str) -> tuple[bool, str]:
    try:
        async with FreepikClient(api_key) as freepik:
            return await freepik.validate_key()
    except Exception as exc:  # noqa: BLE001
        return False, f"error ({type(exc).__name__})"


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record = await _ensure_user_record(update, context)
    if record is None or update.effective_message is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    role = "admin" if record.is_admin else "user"
    api_key = _effective_api_key(record, settings)
    source = (
        "milik sendiri" if record.api_key
        else ("shared (env)" if settings.shared_freepik_api_key else "—")
    )

    checking = await update.effective_message.reply_text(
        "⏳ Mengecek status...", parse_mode="Markdown"
    )

    if api_key:
        ok, reason = await _check_api_key_live(api_key)
        key_status = (
            f"✅ *Aktif* — {reason}\nSumber: *{source}*"
            if ok
            else f"❌ *Tidak aktif* — {reason}.\nSumber: *{source}*"
        )
    else:
        key_status = "❌ *Belum ada.* Set lewat `/setkey <api_key>`."

    text = (
        f"*Status akun*\n\n"
        f"👤 ID: `{record.user_id}`  _(role: {role})_\n\n"
        f"*🔐 Freepik API key*\n{key_status}"
    )
    try:
        await checking.edit_text(text, parse_mode="Markdown")
    except Exception:  # noqa: BLE001
        await update.effective_message.reply_text(text, parse_mode="Markdown")


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if context.user_data is not None:
        context.user_data.pop("pending_media", None)
    if update.effective_message is not None:
        await update.effective_message.reply_text("Dibatalkan. /start untuk mulai lagi.")
    return ConversationHandler.END


# --- Admin commands -------------------------------------------------------


async def cmd_adduser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record = await _require_admin(update, context)
    if record is None or update.effective_message is None:
        return
    args = context.args or []
    if not args:
        await update.effective_message.reply_text("Pakai: /adduser <ID>")
        return
    try:
        target = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("ID harus angka.")
        return
    storage: Storage = context.application.bot_data["storage"]
    await asyncio.to_thread(storage.upsert_user, target, is_admin=False)
    await update.effective_message.reply_text(
        f"✅ User `{target}` didaftarkan.", parse_mode="Markdown"
    )


async def cmd_removeuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record = await _require_admin(update, context)
    if record is None or update.effective_message is None:
        return
    args = context.args or []
    if not args:
        await update.effective_message.reply_text("Pakai: /removeuser <ID>")
        return
    try:
        target = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("ID harus angka.")
        return
    if target == record.user_id:
        await update.effective_message.reply_text("Anda tidak bisa menghapus diri sendiri.")
        return
    storage: Storage = context.application.bot_data["storage"]
    removed = await asyncio.to_thread(storage.remove_user, target)
    await update.effective_message.reply_text(
        "🗑 Dihapus." if removed else "User tidak ditemukan."
    )


async def cmd_listusers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record = await _require_admin(update, context)
    if record is None or update.effective_message is None:
        return
    storage: Storage = context.application.bot_data["storage"]
    users = await asyncio.to_thread(storage.list_users)
    if not users:
        await update.effective_message.reply_text("Belum ada user terdaftar.")
        return
    lines = [f"Total: {len(users)} user"]
    for u in users:
        role = "ADMIN" if u.is_admin else "user"
        key = "key:✓" if u.api_key else "key:—"
        name = u.full_name or u.username or "?"
        lines.append(f"`{u.user_id}` [{role}] {name} ({key})")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cmd_setkey(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record = await _ensure_user_record(update, context)
    if record is None or update.effective_message is None:
        return
    args = context.args or []
    if not args:
        await update.effective_message.reply_text(
            "Pakai: `/setkey <api_key_Freepik>`\nPesan akan dihapus otomatis.",
            parse_mode="Markdown",
        )
        return
    api_key = args[0].strip()
    if len(api_key) < 10:
        await update.effective_message.reply_text("API key terlalu pendek.")
        return
    storage: Storage = context.application.bot_data["storage"]
    await asyncio.to_thread(storage.set_api_key, record.user_id, api_key)
    with contextlib.suppress(Exception):
        await update.effective_message.delete()
    await context.bot.send_message(
        chat_id=update.effective_chat.id,  # type: ignore[union-attr]
        text="✅ API key tersimpan. Pesan asli saya hapus untuk keamanan.",
    )


async def cmd_clearkey(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record = await _ensure_user_record(update, context)
    if record is None or update.effective_message is None:
        return
    storage: Storage = context.application.bot_data["storage"]
    await asyncio.to_thread(storage.set_api_key, record.user_id, None)
    await update.effective_message.reply_text("🗑 API key Anda dihapus.")


# --- Conversation: set key (via button) -----------------------------------


async def on_set_key_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    record = await _ensure_user_record(update, context)
    if record is None:
        return ConversationHandler.END
    query = update.callback_query
    if query is None or query.message is None:
        return ConversationHandler.END
    await query.answer()
    await cast(Message, query.message).reply_text(
        "Kirim API key Freepik Anda di pesan berikutnya.\n"
        "Pesan tersebut akan saya hapus otomatis setelah disimpan.\n\n"
        "/cancel untuk batal."
    )
    return STATE_AWAIT_KEY


async def on_key_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    record = await _ensure_user_record(update, context)
    if record is None or update.effective_message is None:
        return ConversationHandler.END

    text = (update.effective_message.text or "").strip()
    if len(text) < 10 or " " in text:
        await update.effective_message.reply_text("API key tidak valid. Coba lagi atau /cancel.")
        return STATE_AWAIT_KEY

    storage: Storage = context.application.bot_data["storage"]
    await asyncio.to_thread(storage.set_api_key, record.user_id, text)
    with contextlib.suppress(Exception):
        await update.effective_message.delete()

    settings: Settings = context.application.bot_data["settings"]
    new_record = await asyncio.to_thread(storage.get_user, record.user_id)
    assert new_record is not None
    await context.bot.send_message(
        chat_id=update.effective_chat.id if update.effective_chat else record.user_id,
        text="✅ API key tersimpan. Pesan asli saya hapus.",
    )
    await _show_main_menu(update.effective_message, new_record, settings)
    return ConversationHandler.END


async def on_clear_key_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    record = await _ensure_user_record(update, context)
    if record is None:
        return ConversationHandler.END
    query = update.callback_query
    if query is None or query.message is None:
        return ConversationHandler.END
    await query.answer()
    storage: Storage = context.application.bot_data["storage"]
    await asyncio.to_thread(storage.set_api_key, record.user_id, None)
    settings: Settings = context.application.bot_data["settings"]
    new_record = await asyncio.to_thread(storage.get_user, record.user_id)
    assert new_record is not None
    await _show_main_menu(
        cast(Message, query.message), new_record, settings, prefix="API key Anda dihapus."
    )
    return ConversationHandler.END


# --- Conversation: generate flow ------------------------------------------


async def on_generate_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    record = await _ensure_user_record(update, context)
    if record is None:
        return ConversationHandler.END
    query = update.callback_query
    if query is None or query.message is None:
        return ConversationHandler.END
    await query.answer()

    settings: Settings = context.application.bot_data["settings"]
    if not _effective_api_key(record, settings):
        await cast(Message, query.message).reply_text(
            "API key Freepik belum ada. Kirim `/setkey <api_key>` dulu atau "
            "minta admin pasang `FREEPIK_API_KEY` di server.",
            parse_mode="Markdown",
        )
        return ConversationHandler.END

    if context.user_data is not None:
        context.user_data["pending_media"] = PendingMedia()

    await cast(Message, query.message).reply_text(
        ASK_PHOTO,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Batal", callback_data=CB_CANCEL)]]
        ),
    )
    return STATE_AWAIT_PHOTO


def _options_keyboard() -> InlineKeyboardMarkup:
    """3 durations × 2 aspect ratios grid."""
    rows: list[list[InlineKeyboardButton]] = []
    for aspect_label, aspect_code in (("16:9", "16x9"), ("9:16", "9x16")):
        row: list[InlineKeyboardButton] = []
        for dur in (4, 6, 8):
            row.append(
                InlineKeyboardButton(
                    f"{dur}s {aspect_label}",
                    callback_data=f"{CB_OPT_PREFIX}{dur}:{aspect_code}",
                )
            )
        rows.append(row)
    rows.append([InlineKeyboardButton("Batal", callback_data=CB_CANCEL)])
    return InlineKeyboardMarkup(rows)


async def on_photo_received(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    record = await _ensure_user_record(update, context)
    if record is None or update.effective_message is None:
        return ConversationHandler.END

    message = update.effective_message
    file_id: str | None = None
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document is not None and (message.document.mime_type or "").startswith(
        "image/"
    ):
        file_id = message.document.file_id

    if file_id is None:
        await message.reply_text(
            "Itu bukan gambar. Kirim foto (sebagai gambar atau dokumen image/*), atau /cancel."
        )
        return STATE_AWAIT_PHOTO

    caption = (message.caption or "").strip()
    if not caption:
        await message.reply_text(
            "Prompt kosong. Kirim ulang foto *dengan caption* berisi prompt, "
            "atau /cancel.",
            parse_mode="Markdown",
        )
        return STATE_AWAIT_PHOTO

    image_url = await _telegram_public_url(context, file_id)
    pending: PendingMedia | None = (
        context.user_data.get("pending_media") if context.user_data is not None else None
    )
    if pending is None:
        pending = PendingMedia()
    pending.image_telegram_url = image_url
    pending.prompt = caption
    if context.user_data is not None:
        context.user_data["pending_media"] = pending

    await message.reply_text(
        ASK_OPTIONS,
        parse_mode="Markdown",
        reply_markup=_options_keyboard(),
    )
    return STATE_AWAIT_OPTIONS


async def on_options_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    record = await _ensure_user_record(update, context)
    if record is None:
        return ConversationHandler.END
    query = update.callback_query
    if query is None or query.data is None or query.message is None:
        return ConversationHandler.END
    await query.answer()

    payload = query.data[len(CB_OPT_PREFIX) :]
    try:
        dur_str, aspect_code = payload.split(":", 1)
        duration_int = int(dur_str)
    except ValueError:
        await cast(Message, query.message).reply_text("Tombol rusak. /cancel lalu /start lagi.")
        return ConversationHandler.END
    if duration_int not in (4, 6, 8):
        await cast(Message, query.message).reply_text("Durasi tidak didukung.")
        return ConversationHandler.END
    aspect = _decode_aspect(aspect_code)
    if aspect is None:
        await cast(Message, query.message).reply_text("Aspect ratio tidak didukung.")
        return ConversationHandler.END

    pending: PendingMedia | None = (
        context.user_data.get("pending_media") if context.user_data is not None else None
    )
    if pending is None or not pending.image_telegram_url or not pending.prompt:
        await cast(Message, query.message).reply_text(
            "Saya tidak ingat foto sebelumnya. Mulai ulang lewat /start."
        )
        return ConversationHandler.END

    await _run_veo_job(
        update,
        context,
        record,
        pending,
        duration=cast(Duration, duration_int),
        aspect=aspect,
    )
    if context.user_data is not None:
        context.user_data.pop("pending_media", None)
    return ConversationHandler.END


# --- Job execution --------------------------------------------------------


async def _run_veo_job(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    record: UserRecord,
    pending: PendingMedia,
    *,
    duration: Duration,
    aspect: AspectRatio,
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    bot = context.bot
    chat_id = update.effective_chat.id if update.effective_chat else record.user_id

    api_key = _effective_api_key(record, settings)
    if not api_key:
        await bot.send_message(
            chat_id=chat_id,
            text="API key Freepik belum ada. Kirim /setkey dulu.",
        )
        return

    assert pending.image_telegram_url and pending.prompt

    progress_msg = await bot.send_message(
        chat_id=chat_id,
        text="⏳ Mengirim ke Freepik (Veo 3.1 Fast, 1080p, audio)...",
    )

    last_edit = [0.0]
    job_started = time.monotonic()

    async def edit_progress(text: str) -> None:
        with contextlib.suppress(TelegramBadRequest, Exception):
            await progress_msg.edit_text(text, parse_mode="Markdown")

    async with FreepikClient(api_key) as freepik:
        try:
            task_id = await freepik.create_task(
                image=pending.image_telegram_url,
                prompt=pending.prompt,
                duration=duration,
                resolution="1080p",
                aspect_ratio=aspect,
                generate_audio=True,
            )
        except FreepikError as exc:
            logger.exception("create task failed")
            await edit_progress(f"❌ Gagal kirim ke Freepik:\n`{exc}`")
            await _send_restart_button(bot, chat_id)
            return

        await edit_progress(
            f"✅ Task dibuat\nTask ID: `{task_id}`\n"
            f"Durasi: *{duration}s*, aspect: *{aspect}*, res: *1080p*, audio: *on*\n\n"
            f"⏳ *Rendering...*"
        )

        latest: dict[str, object] = {"status": "", "progress": None, "elapsed": 0.0}

        def _on_progress(status: str, progress: float | None, elapsed: float) -> None:
            latest["status"] = status
            latest["progress"] = progress
            latest["elapsed"] = elapsed

        async def _ticker() -> None:
            while True:
                await asyncio.sleep(MIN_PROGRESS_EDIT_INTERVAL)
                now = time.monotonic()
                if now - last_edit[0] < MIN_PROGRESS_EDIT_INTERVAL:
                    continue
                last_edit[0] = now
                elapsed = float(latest.get("elapsed") or 0.0)
                status = str(latest.get("status") or "")
                progress = latest.get("progress")
                if isinstance(progress, int | float):
                    pct = max(1, min(99, int(float(progress) * 100)))
                else:
                    pct = max(
                        1,
                        min(
                            95,
                            int((elapsed / ESTIMATED_RENDER_SECONDS) * 100),
                        ),
                    )
                eta_remaining = max(
                    0, int(ESTIMATED_RENDER_SECONDS * (1 - pct / 100))
                )
                bar_filled = int(pct / 5)
                bar = "█" * bar_filled + "░" * (20 - bar_filled)
                await edit_progress(
                    f"⏳ *Rendering*\n"
                    f"Task ID: `{task_id}`\n"
                    f"Durasi: *{duration}s* {aspect} @1080p + audio\n"
                    f"Status Freepik: `{status or '...'}`\n"
                    f"`{bar}` {pct}%\n"
                    f"Elapsed: *{_format_duration(elapsed)}*\n"
                    f"Estimasi sisa: *~{_format_duration(eta_remaining)}*"
                )

        ticker_task = asyncio.create_task(_ticker())
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
            result = await freepik.wait_for_task(
                task_id,
                interval=settings.poll_interval,
                timeout=settings.poll_timeout,
                on_progress=_on_progress,
            )
        except FreepikError as exc:
            logger.exception("freepik task failed")
            await edit_progress(
                f"❌ Task gagal/timeout:\n`{exc}`\nTask ID: `{task_id}`"
            )
            await _send_restart_button(bot, chat_id)
            return
        finally:
            ticker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ticker_task

    total_elapsed = time.monotonic() - job_started
    video_url = result.primary_video
    if not video_url:
        await edit_progress(f"❌ Task selesai tapi tidak ada URL video. Task ID: `{task_id}`")
        await _send_restart_button(bot, chat_id)
        return

    logger.info("veo task %s COMPLETED, video_url=%s", task_id, video_url)
    await edit_progress(
        f"✅ *Selesai* dalam {_format_duration(total_elapsed)}\n"
        f"Task ID: `{task_id}`\n\nMengunduh & mengirim video..."
    )

    caption = f"Veo 3.1 Fast — 1080p {aspect}, {duration}s, with audio"
    if pending.prompt:
        caption += f"\nPrompt: {pending.prompt}"
    caption = caption[:1024]

    # Strategy 1: ask Telegram to fetch the URL itself (fast, no upload via our VM).
    sent_ok = False
    try:
        logger.info("sending video to chat %s via URL fetch", chat_id)
        await bot.send_video(
            chat_id=chat_id,
            video=video_url,
            caption=caption,
            supports_streaming=True,
            read_timeout=180,
            write_timeout=180,
            connect_timeout=30,
            pool_timeout=10,
        )
        sent_ok = True
        logger.info("send_video via URL succeeded for chat %s", chat_id)
    except TelegramError as exc:
        logger.warning("send_video via URL failed (%s); falling back to download+upload", exc)

    # Strategy 2: download from Freepik then upload to Telegram as multipart.
    if not sent_ok:
        video_bytes: bytes | None = None
        try:
            logger.info("downloading video from %s", video_url)
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=10.0),
                follow_redirects=True,
            ) as http:
                resp = await http.get(video_url)
                resp.raise_for_status()
                video_bytes = resp.content
            logger.info("download done: %d bytes", len(video_bytes))
        except httpx.HTTPError as exc:
            logger.exception("download video failed")
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    "Gagal unduh video, tetapi link langsung:\n"
                    f"{video_url}\n\nError: `{exc}`"
                ),
                parse_mode="Markdown",
            )
            await _send_restart_button(bot, chat_id)
            return

        size_mb = len(video_bytes) / (1024 * 1024)
        try:
            logger.info("uploading video to chat %s (%.1f MB)", chat_id, size_mb)
            await bot.send_video(
                chat_id=chat_id,
                video=BytesIO(video_bytes),
                caption=caption,
                supports_streaming=True,
                read_timeout=180,
                write_timeout=180,
                connect_timeout=30,
                pool_timeout=10,
            )
            sent_ok = True
            logger.info("send_video via upload succeeded for chat %s", chat_id)
        except TelegramError as exc:
            logger.warning("send_video upload failed (%s); sending CDN link instead", exc)
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"Video tidak bisa dikirim langsung "
                    f"({size_mb:.1f} MB, batas Telegram ~50 MB).\n\n"
                    f"Link download (berlaku terbatas dari Freepik):\n{video_url}"
                ),
                disable_web_page_preview=False,
            )

    await edit_progress(
        f"✅ Video terkirim. Task ID: `{task_id}`\n"
        f"Total waktu: *{_format_duration(total_elapsed)}*"
    )
    await _send_restart_button(bot, chat_id)


# --- Generic handlers -----------------------------------------------------


async def on_status_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_status(update, context)


async def on_help_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record = await _ensure_user_record(update, context)
    if record is None:
        return
    query = update.callback_query
    if query is None or query.message is None:
        return
    await query.answer()
    await cast(Message, query.message).reply_text(HELP_TEXT, parse_mode="Markdown")


async def on_cancel_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query is not None:
        await query.answer("Dibatalkan.")
    if context.user_data is not None:
        context.user_data.pop("pending_media", None)
    if update.effective_chat is not None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text="Dibatalkan. /start untuk mulai lagi."
        )
    return ConversationHandler.END


async def on_unrelated_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    record = await _ensure_user_record(update, context)
    if record is None or update.effective_message is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    await _show_main_menu(update.effective_message, record, settings)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled error: %s", context.error)
    if isinstance(update, Update) and update.effective_message is not None:
        with contextlib.suppress(Exception):
            await update.effective_message.reply_text(
                "Maaf, terjadi error internal. Silakan coba lagi."
            )


# --- App wiring -----------------------------------------------------------


def build_application(
    settings: Settings,
    *,
    storage: Storage | None = None,
) -> Application:
    application = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .concurrent_updates(True)
        .build()
    )

    storage = storage or Storage(settings.db_path)
    if settings.admin_user_ids:
        storage.ensure_admins(settings.admin_user_ids)

    application.bot_data["settings"] = settings
    application.bot_data["storage"] = storage

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(on_set_key_button, pattern=f"^{CB_SET_KEY}$"),
            CallbackQueryHandler(on_generate_button, pattern=f"^{CB_GENERATE}$"),
        ],
        states={
            STATE_AWAIT_KEY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, on_key_text),
            ],
            STATE_AWAIT_PHOTO: [
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo_received),
            ],
            STATE_AWAIT_OPTIONS: [
                CallbackQueryHandler(on_options_button, pattern=f"^{CB_OPT_PREFIX}"),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cmd_cancel),
            CommandHandler("start", cmd_start),
            CallbackQueryHandler(on_cancel_button, pattern=f"^{CB_CANCEL}$"),
        ],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
    )
    application.add_handler(conv)

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("myid", cmd_myid))
    application.add_handler(CommandHandler("status", cmd_status))
    application.add_handler(CommandHandler("cancel", cmd_cancel))
    application.add_handler(CommandHandler("adduser", cmd_adduser))
    application.add_handler(CommandHandler("removeuser", cmd_removeuser))
    application.add_handler(CommandHandler("listusers", cmd_listusers))
    application.add_handler(CommandHandler("setkey", cmd_setkey))
    application.add_handler(CommandHandler("clearkey", cmd_clearkey))

    application.add_handler(CallbackQueryHandler(on_status_button, pattern=f"^{CB_STATUS}$"))
    application.add_handler(CallbackQueryHandler(on_help_button, pattern=f"^{CB_HELP}$"))
    application.add_handler(
        CallbackQueryHandler(on_clear_key_button, pattern=f"^{CB_CLEAR_KEY}$")
    )
    application.add_handler(
        CallbackQueryHandler(on_cancel_button, pattern=f"^{CB_CANCEL}$")
    )

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_unrelated_text)
    )
    application.add_error_handler(on_error)

    return application
