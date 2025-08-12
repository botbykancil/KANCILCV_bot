import os
import json
import re
import tempfile
import logging
import asyncio
from collections import Counter
from typing import Optional, Tuple, List
from telegram.ext import ConversationHandler

import pandas as pd
import phonenumbers
from phonenumbers import is_valid_number

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ================== CONFIG ==================
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is not set.")

ADMIN_ID = 7535427945
USERS_FILE = "allowed_users.json"
SUPPORTED_EXTENSIONS = ["csv", "xlsx", "txt", "vcf"]
OUTPUT_FORMATS = ["vcf", "xlsx", "csv", "txt"]
MANUAL_PREFIXES = ["+62", "+1", "+44", "+91", "+81", "+49", "+55", "+"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
logger = logging.getLogger(__name__)

# ================ AUTH (persistent) ================
def load_allowed_users():
    try:
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return set(int(x) for x in data)
    except Exception:
        initial = {ADMIN_ID}
        save_allowed_users(initial)
        return initial

def save_allowed_users(users):
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(users)), f, ensure_ascii=False, indent=2)

allowed_users = load_allowed_users()

def is_admin(uid: int) -> bool:
    return uid == ADMIN_ID

def is_authorized(uid: int) -> bool:
    return uid in allowed_users

# ================ SESSION ================
class FileConversionSession:
    def __init__(self, original_name: str = ""):
        self.original_name = original_name
        self.df: Optional[pd.DataFrame] = None
        self.ext: Optional[str] = None
        self.output_name: Optional[str] = None
        self.contact_prefix: str = "Contact"
        self.start_number: int = 1
        self.padding: int = 0
        self.selected_prefix: Optional[str] = None
        self.file_number: int = 1
        self.exact_filename: bool = False

    def set_from_df(self, df: pd.DataFrame, ext: str, original_name: str):
        self.df = df
        self.ext = ext
        self.original_name = original_name

    def apply_prefix_to_df(self):
        if self.df is not None:
            phone_col, _ = detect_column_names(self.df)
            if phone_col:
                self.df[phone_col] = self.df[phone_col].astype(str).apply(
                    lambda x: normalize_phone(x, selected_prefix=self.selected_prefix)
                )

user_sessions = {}  # user_id -> dict session

# ================== UTIL: file parsing & phone utilities ==================
def split_dataframe(df, size):
    return [df.iloc[i:i+size] for i in range(0, len(df), size)]
    
def parse_vcf(path: str) -> pd.DataFrame:
    contacts = []
    name = phone = None
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line.upper().startswith("FN:"):
                    name = line[3:]
                elif line.upper().startswith("TEL"):
                    phone = line.split(":")[-1]
                elif line.upper() == "END:VCARD":
                    if name or phone:
                        contacts.append({"name": name or "", "phone": phone or ""})
                    name = phone = None
    except Exception:
        logger.exception("parse_vcf failed for %s", path)
    return pd.DataFrame(contacts)

def process_file(path: str, ext: str) -> Optional[pd.DataFrame]:
    try:
        if ext == "xlsx":
            return pd.read_excel(path)
        elif ext == "csv":
            try:
                return pd.read_csv(path, delimiter=";")
            except Exception:
                return pd.read_csv(path)
        elif ext == "txt":
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                lines = [l.strip() for l in f if l.strip()]
            return pd.DataFrame({"nomor": lines})
        elif ext == "vcf":
            return parse_vcf(path)
        else:
            return None
    except Exception:
        logger.exception("gagal memproses file: %s", path)
        return None

def detect_column_names(df: pd.DataFrame) -> Tuple[Optional[str], Optional[str]]:
    cols = list(df.columns)
    lower = [str(c).lower() for c in cols]
    phone_col = None
    name_col = None
    for i, c in enumerate(lower):
        if phone_col is None and any(k in c for k in ["nomor", "no", "phone", "telepon", "hp", "telephone"]):
            phone_col = cols[i]
        if name_col is None and any(k in c for k in ["nama", "name", "contact", "full name"]):
            name_col = cols[i]
        if phone_col and name_col:
            break
    if phone_col is None and len(cols) >= 1:
        phone_col = cols[0]
    if name_col is None and len(cols) >= 2:
        name_col = cols[1]
    return phone_col, name_col

def guess_prefix_from_number(num: str) -> Optional[str]:
    digits = re.sub(r"\D", "", str(num))
    if not digits:
        return None
    if digits.startswith("0") or digits.startswith("8"):
        return "+62"
    if digits.startswith("1") and len(digits) >= 10:
        return "+1"
    return None

def infer_prefix(df: pd.DataFrame, sample_size=50) -> Optional[str]:
    phone_col, _ = detect_column_names(df)
    if not phone_col:
        return None
    candidates = []
    for i, val in enumerate(df[phone_col].astype(str)):
        if i >= sample_size:
            break
        v = val.strip()
        if not v:
            continue
        if v.startswith("+"):
            try:
                parsed = phonenumbers.parse(v, None)
                if is_valid_number(parsed):
                    return f"+{parsed.country_code}"
            except Exception:
                continue
        guessed = guess_prefix_from_number(v)
        if guessed:
            candidates.append(guessed)
    if not candidates:
        return None
    most_common, count = Counter(candidates).most_common(1)[0]
    if count / len(candidates) >= 0.6:
        return most_common
    return None

def normalize_phone(phone: str, selected_prefix: Optional[str] = None) -> str:
    p = str(phone).strip()
    if not p:
        return p
    p_clean = re.sub(r"\s+", "", p)
    digits_only = re.sub(r"\D", "", p_clean)
    if p_clean.startswith("+"):
        try:
            parsed = phonenumbers.parse(p_clean, None)
            if is_valid_number(parsed):
                return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        except Exception:
            pass
    if digits_only and re.match(r"^\d+$", digits_only):
        try:
            parsed_plus = phonenumbers.parse("+" + digits_only, None)
            if is_valid_number(parsed_plus):
                return phonenumbers.format_number(parsed_plus, phonenumbers.PhoneNumberFormat.E164)
        except Exception:
            pass
    if digits_only.startswith("0"):
        no0 = digits_only.lstrip("0")
        if selected_prefix:
            return f"{selected_prefix}{no0}"
        else:
            try:
                parsed = phonenumbers.parse("0" + no0, "ID")
                if is_valid_number(parsed):
                    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
            except Exception:
                pass
            return f"+62{no0}"
    if digits_only.startswith("8"):
        no_with0 = "0" + digits_only
        if selected_prefix:
            return f"{selected_prefix}{digits_only}"
        try:
            parsed = phonenumbers.parse(no_with0, "ID")
            if is_valid_number(parsed):
                return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        except Exception:
            pass
        if selected_prefix:
            return f"{selected_prefix}{digits_only}"
        return f"+62{digits_only}"
    return p_clean

# ================ Output helpers ================
def df_to_vcf(
    df: pd.DataFrame,
    default_name="Contact",
    start_number=1,
    selected_prefix=None,
    force_default_name=False,
    padding=0
) -> List[str]:
    vcards = []
    phone_col, name_col = detect_column_names(df)
    if not phone_col:
        return []
    counter = int(start_number)
    for _, row in df.iterrows():
        if not force_default_name and name_col and str(row.get(name_col, "")).strip():
            raw_name = str(row.get(name_col)).strip()
        else:
            raw_name = default_name
        number_part = str(counter).zfill(padding) if padding else str(counter)
        name_with_number = f"{raw_name} {number_part}"
        raw_phone = str(row.get(phone_col, "")).strip()
        phone = normalize_phone(raw_phone, selected_prefix)
        vcard = (
            "BEGIN:VCARD\n"
            "VERSION:3.0\n"
            f"N:{name_with_number}\n"
            f"FN:{name_with_number}\n"
            f"TEL;TYPE=CELL:{phone}\n"
            "END:VCARD\n"
        )
        vcards.append(vcard)
        counter += 1
    return vcards

def save_df_as(df: pd.DataFrame, out_path: str, out_format: str) -> bool:
    try:
        if out_format == "xlsx":
            df.to_excel(out_path, index=False)
        elif out_format == "csv":
            df.to_csv(out_path, index=False)
        elif out_format == "txt":
            with open(out_path, "w", encoding="utf-8") as f:
                for val in df.iloc[:, 0].astype(str):
                    f.write(val + "\n")
        else:
            return False
        return True
    except Exception:
        logger.exception("gagal menyimpan dataframe ke %s (%s)", out_path, out_format)
        return False

async def safe_send_document(message_obj, input_file_obj, filename, retries=3):
    for attempt in range(1, retries+1):
        try:
            await message_obj.reply_document(InputFile(input_file_obj, filename=filename))
            return True
        except Exception as e:
            logger.warning("send_document attempt %s failed: %s", attempt, e)
            if attempt == retries:
                raise
            await asyncio.sleep(1 * attempt)
    return False

# ================ User instruction parser (reuse) ================
def parse_user_instruction(text: str) -> Tuple[str, str, int, int, int, bool, bool]:
    normalized = re.sub(r'[;|]', ',', text)
    parts = [p.strip() for p in normalized.split(',') if p.strip()]
    if len(parts) != 3:
        space_parts = text.strip().split()
        if len(space_parts) == 3:
            parts = space_parts
    if len(parts) != 3:
        raise ValueError("Format harus: NamaFile, NamaContact, StartNumber")
    raw_filename, raw_contact_prefix, raw_start = parts

    file_number = 1
    exact_file_format = False
    double_bracket = False
    filename = raw_filename.strip()

    double_bracket_match = re.match(r"^(.*)\s*\(\((\d+)\)\)\s*$", filename)
    if double_bracket_match:
        double_bracket = True
        exact_file_format = True
        filename = f"{double_bracket_match.group(1).strip()} ({double_bracket_match.group(2)})"
        file_number = int(double_bracket_match.group(2))
    else:
        single_bracket_match = re.match(r"^(.*)\s*\((\d+)\)\s*$", filename)
        if single_bracket_match:
            file_number = int(single_bracket_match.group(2))
            filename = single_bracket_match.group(1).strip()
            exact_file_format = False
        else:
            exact_file_format = True

    contact_prefix = raw_contact_prefix.strip()
    start_number = int(raw_start.strip())
    padding = 0

    return filename, contact_prefix, start_number, padding, file_number, exact_file_format, double_bracket
def parse_user_split_instruction(text: str):
    normalized = re.sub(r'[;|]', ',', text)
    parts = [p.strip() for p in normalized.split(',') if p.strip()]
    if len(parts) != 4:
        raise ValueError("Format harus: NamaFile, NamaContact, StartNumber, JumlahKontakPerFile")
    raw_filename, raw_contact_prefix, raw_start, raw_split = parts

    file_number = 1
    exact_file_format = False
    double_bracket = False
    filename = raw_filename.strip()

    double_bracket_match = re.match(r"^(.*)\s*\(\((\d+)\)\)\s*$", filename)
    if double_bracket_match:
        double_bracket = True
        exact_file_format = True
        filename = f"{double_bracket_match.group(1).strip()} ({double_bracket_match.group(2)})"
        file_number = int(double_bracket_match.group(2))
    else:
        single_bracket_match = re.match(r"^(.*)\s*\((\d+)\)\s*$", filename)
        if single_bracket_match:
            file_number = int(single_bracket_match.group(2))
            filename = single_bracket_match.group(1).strip()
            exact_file_format = False
        else:
            exact_file_format = True

    contact_prefix = raw_contact_prefix.strip()
    start_number = int(raw_start.strip())
    split_size = int(raw_split.strip())
    padding = 0

    return filename, contact_prefix, start_number, padding, file_number, exact_file_format, double_bracket, split_size

# ================ HANDLERS ================
async def add_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Kamu bukan admin.")
        return
    if not context.args:
        await update.message.reply_text("Gunakan: /adduser <user_id>")
        return
    try:
        new = int(context.args[0])
        allowed_users.add(new)
        save_allowed_users(allowed_users)
        await update.message.reply_text(f"✅ User {new} ditambahkan.")
    except Exception:
        await update.message.reply_text("Format user_id salah.")

async def remove_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Kamu bukan admin.")
        return
    if not context.args:
        await update.message.reply_text("Gunakan: /removeuser <user_id>")
        return
    try:
        target = int(context.args[0])
        if target == ADMIN_ID:
            await update.message.reply_text("⚠️ Tidak bisa menghapus admin.")
            return
        allowed_users.discard(target)
        save_allowed_users(allowed_users)
        await update.message.reply_text(f"✅ User {target} dihapus.")
    except Exception:
        await update.message.reply_text("Format user_id salah.")

async def list_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Kamu bukan admin.")
        return
    await update.message.reply_text("📋 Allowed users:\n" + "\n".join(map(str, sorted(allowed_users))))

# start + mode selection
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("⛔ Akses ditolak.")
        return
    # create fresh session container
    user_sessions[uid] = {"mode": None, "pending_files": [], "naming_settings": None}
    kb = [
        [InlineKeyboardButton("📄 Single File", callback_data="mode_single"),
         InlineKeyboardButton("📂 Multi File", callback_data="mode_multi")],
        [InlineKeyboardButton("✂️ Split File", callback_data="mode_split")]
    ]
    await update.message.reply_text("Pilih mode sebelum upload file:", reply_markup=InlineKeyboardMarkup(kb))

async def mode_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    if not is_authorized(uid):
        await q.answer("Akses ditolak", show_alert=True)
        return
    mode = q.data
    if uid not in user_sessions:
        user_sessions[uid] = {"mode": None, "pending_files": [], "naming_settings": None}
    if mode == "mode_single":
        user_sessions[uid]["mode"] = "single"
        await q.edit_message_text("✅ Mode Single dipilih. Upload 1 file sekarang.")
    elif mode == "mode_multi":
        user_sessions[uid]["mode"] = "multi"
        await q.edit_message_text("✅ Mode Multi dipilih. Upload file satu-per-satu, ketika selesai kirim instruksi penamaan.")
    elif mode == "mode_split":
        user_sessions[uid]["mode"] = "split"
        await q.edit_message_text("✅ Mode Split dipilih. Upload file yang ingin di-split.")

# main document handler
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        uid = update.effective_user.id
        if not is_authorized(uid):
            await update.message.reply_text("⛔ Akses ditolak.")
            return

        if uid not in user_sessions or not user_sessions[uid].get("mode"):
            await update.message.reply_text("⚠️ Silakan pilih mode dulu dengan /start.")
            return

        doc = update.message.document
        ext = doc.file_name.split(".")[-1].lower()
        if ext not in SUPPORTED_EXTENSIONS:
            await update.message.reply_text(f"❌ Format .{ext} tidak didukung.")
            return

        # download
        tmpdir = tempfile.gettempdir()
        local_path = os.path.join(tmpdir, f"{uid}_{doc.file_unique_id}.{ext}")
        await (await context.bot.get_file(doc.file_id)).download_to_drive(local_path)

        # process
        df = process_file(local_path, ext)
        if df is None:
            await update.message.reply_text(f"❌ Gagal membaca {doc.file_name}.")
            # cleanup
            if os.path.exists(local_path):
                os.remove(local_path)
            return

        # detect columns & infer prefix
        phone_col, name_col = detect_column_names(df)
        inferred = infer_prefix(df)

        # normalize all numbers automatically
        df[phone_col] = df[phone_col].astype(str).apply(lambda x: normalize_phone(x, selected_prefix=inferred))

        # Save session object
        session_item = FileConversionSession(original_name=doc.file_name)
        session_item.set_from_df(df, ext, doc.file_name)
        session_item.selected_prefix = inferred  # could be None
        # store into user_sessions
        user_sessions[uid]["pending_files"].append(session_item)

        # Report summary
        if user_sessions[uid]["mode"] == "single":
            total = len(df)
            valid_count = df[phone_col].apply(lambda x: bool(x and str(x).strip() != "None")).sum()
            inf_text = inferred if inferred else "Tidak terdeteksi (diasumsikan +62 untuk nomor lokal)"
            await update.message.reply_text(
                f"📂 File `{doc.file_name}` diterima.\n"
                f"• Mode: single\n"
                f"• Kolom nomor: `{phone_col}` | Kolom nama: `{name_col}`\n"
                f"• Terbaca: {total} baris, valid (non-empty) setelah normalisasi: {valid_count}\n"
                f"• Prefix infer: {inf_text}\n\n"
                f"Kirim instruksi penamaan dalam format:\n`NamaFile, NamaContact, StartNumber`",
                parse_mode="Markdown"
            )
        else:
            # Mode multi: jangan kirim apa-apa, diam saja
            # Kalau mau kasih reaksi, bisa kasih await update.message.reply_text("File diterima. Upload file lain atau ketik /finish")
            pass
        if user_sessions[uid]["mode"] == "split":
            # Setelah upload, minta instruksi split
            await update.message.reply_text(
                "Kirim instruksi split dengan format:\n"
                "`NamaFile, NamaContact, StartNumber, JumlahKontakPerFile`\n"
                "Contoh: Kancil ((1)), Cerdik, 1, 50",
                parse_mode="Markdown"
            )
            return  # stop flow ke bawah

    except Exception:
        logger.exception("handle_document error")
        await update.message.reply_text("⚠️ Terjadi error saat memproses file. Cek log.")

# parse instruction text for naming (single or multi)
async def handle_instruction_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("⛔ Akses ditolak.")
        return
    if uid not in user_sessions or not user_sessions[uid].get("pending_files"):
        await update.message.reply_text("⚠️ Tidak ada file yang diproses. Upload file terlebih dahulu.")
        return
    text = update.message.text.strip()
    try:
        output_name, contact_prefix, start_number, padding, file_number, exact_filename, double_bracket = parse_user_instruction(text)
    except ValueError as e:
        await update.message.reply_text(str(e))
        return

    # Logic update exact_filename untuk mode single vs multi
    if len(user_sessions[uid]["pending_files"]) > 1:
        exact_filename = double_bracket
    else:
        if double_bracket:
            exact_filename = True
        else:
            exact_filename = exact_filename

    user_sessions[uid]["naming_settings"] = {
        "output_name": output_name,
        "contact_prefix": contact_prefix,
        "start_number": int(start_number),
        "padding": padding,
        "file_number": file_number,
        "exact_filename": exact_filename,
        "double_bracket": double_bracket,
    }

    kb = [[InlineKeyboardButton(fmt.upper(), callback_data=f"to_{fmt}")] for fmt in OUTPUT_FORMATS]
    kb.append([InlineKeyboardButton("Batal", callback_data="cancel_action")])
    await update.message.reply_text(
        "✅ Setting penamaan diterima. Pilih format output yang diinginkan:",
        reply_markup=InlineKeyboardMarkup(kb)
    )

async def handle_split_instruction_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("⛔ Akses ditolak.")
        return
    sess = user_sessions.get(uid)
    if not sess or not sess.get("pending_files"):
        await update.message.reply_text("⚠️ Tidak ada file yang diproses. Upload file terlebih dahulu.")
        return
    text = update.message.text.strip()
    try:
        # Pakai fungsi baru parse_user_split_instruction
        output_name, contact_prefix, start_number, padding, file_number, exact_filename, double_bracket, split_size = parse_user_split_instruction(text)
    except ValueError as e:
        await update.message.reply_text(str(e))
        return
    sess["naming_settings"] = {
        "output_name": output_name,
        "contact_prefix": contact_prefix,
        "start_number": int(start_number),
        "padding": padding,
        "file_number": file_number,
        "exact_filename": exact_filename,
        "double_bracket": double_bracket,
        "split_size": int(split_size)
    }
    kb = [[InlineKeyboardButton(fmt.upper(), callback_data=f"split_to_{fmt}")] for fmt in OUTPUT_FORMATS]
    kb.append([InlineKeyboardButton("Batal", callback_data="cancel_action")])
    await update.message.reply_text(
        "✅ Setting split diterima. Pilih format output yang diinginkan:",
        reply_markup=InlineKeyboardMarkup(kb)
    )

async def handle_callback_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    data = q.data

    if not is_authorized(uid):
        await q.edit_message_text("⛔ Akses ditolak.")
        return

    if data == "cancel_action":
        user_sessions.pop(uid, None)
        await q.edit_message_text("✅ Dibatalkan. Session di-reset.")
        return
    if data.startswith("split_to_"):
        fmt = data.replace("split_to_", "")
        sess = user_sessions.get(uid)
        if not sess or not sess.get("naming_settings"):
            await q.edit_message_text("⚠️ Tidak ada setting split.")
            return
        sess["target_format"] = fmt
        await q.edit_message_text(f"🔄 Mulai split ke {fmt.upper()} ...")
        await process_split_files(uid, context, q)
        return
    
    if data == "naming_manual":
        sess = user_sessions.get(uid)
        if not sess:
            await q.edit_message_text("Session tidak ditemukan.")
            return
        # Start manual naming
        sess['manual_naming_state'] = {
            'step': 'file_name',
            'current_file_index': 0,
            'naming_settings_list': []
        }
        await q.edit_message_text(
            "Ketik instruksi penamaan lengkap untuk file pertama dalam format:\n"
            "`NamaFile, NamaContact, StartNumber`",
            parse_mode="Markdown"
        )
        return
    if data.startswith("manual_to_"):
        fmt = data.replace("manual_to_", "")
        sess = user_sessions.get(uid)
        if not sess or not sess.get("naming_settings"):
            await q.edit_message_text("⚠️ Tidak ada setting penamaan manual.")
            return
        sess["target_format"] = fmt
        await q.edit_message_text(f"🔄 Mulai konversi ke {fmt.upper()} (penamaan manual)...")
        await process_all_files_manual(uid, context, q)
        return
    # Existing handling for auto naming
    if data.startswith("to_"):
        fmt = data.replace("to_", "")
        if uid not in user_sessions or not user_sessions[uid].get("naming_settings"):
            await q.edit_message_text("⚠️ Tidak ada setting penamaan. Kirim instruksi penamaan dulu.")
            return
        user_sessions[uid]["target_format"] = fmt
        await q.edit_message_text(f"🔄 Mulai konversi ke {fmt.upper()}...")
        await process_all_files(uid, context, q)

async def naming_method_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id

    if not is_authorized(uid):
        await query.edit_message_text("⛔ Akses ditolak.")
        return

    choice = query.data
    if choice == "naming_manual":
        # Initialize manual naming state for this session
        sess = user_sessions[uid]
        sess['manual_naming_state'] = {
            'step': 'file_name',
            'current_file_index': 0,
            'naming_settings_list': []
        }
        await query.edit_message_text(
            "Ketik instruksi penamaan untuk file pertama (format:\n`NamaFile, NamaContact, StartNumber`)",
            parse_mode="Markdown"
        )
    elif choice == "naming_auto":
        await query.edit_message_text(
            "Kirim instruksi penamaan umum dalam format:\n`NamaFile, NamaContact, StartNumber`"
        )

async def finish_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    sess = user_sessions.get(uid)
    if not sess or not sess.get("pending_files"):
        await update.message.reply_text("⚠️ Belum ada file yang diupload.")
        return

    summary_lines = []
    for idx, f in enumerate(sess["pending_files"], 1):
        total = len(f.df)
        phone_col, _ = detect_column_names(f.df)
        valid = f.df[phone_col].apply(lambda x: bool(x and str(x).strip() != "None")).sum()
        prefix = f.selected_prefix or "-"
        summary_lines.append(f"{idx}. {f.original_name} — Baris: {total}, Valid: {valid}, Prefix: {prefix}")

    summary_text = "📁 *Ringkasan file yang diupload:*\n" + "\n".join(summary_lines) + \
                   "\n\nPilih metode penamaan file untuk semua file yang diupload:"
    keyboard = [
        [InlineKeyboardButton("Otomatis", callback_data="naming_auto")],
        [InlineKeyboardButton("Manual", callback_data="naming_manual")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(summary_text, reply_markup=reply_markup, parse_mode="Markdown")
    
async def handle_manual_naming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    sess = user_sessions.get(uid)
    if not sess or "manual_naming_state" not in sess:
        await handle_instruction_text(update, context)
        return

    state = sess["manual_naming_state"]
    idx = state["current_file_index"]
    pending_files = sess.get("pending_files", [])
    total_files = len(pending_files)
    naming_settings_list = state.setdefault("naming_settings_list", [])

    text = update.message.text.strip()
    try:
        if idx == 0:
            # parsing file pertama lengkap
            filename, contact_prefix, start_number, padding, file_number, exact_filename, double_bracket = parse_user_instruction(text)

            # Revisi: cek double bracket ((n)) untuk output_name
            double_match = re.match(r"^(.*)\s*\(\((\d+)\)\)\s*$", text)
            if double_match:
                name_part, num = double_match.groups()
                output_name = f"{name_part.strip()} ({num})"
                exact_filename = True
                double_bracket = True
            else:
                output_name = filename

            state.update({
                "contact_prefix": contact_prefix,
                "start_number": int(start_number),
                "padding": padding,
                "base_file_number": int(file_number),
                "initial_exact_filename": bool(exact_filename),
                "initial_double_bracket": bool(double_bracket),
                "current_number": int(start_number)
            })
            naming_settings_list.append({
                "output_name": output_name,   # harus yang ada (n)
                "contact_prefix": contact_prefix,
                "start_number": int(start_number),
                "padding": padding,
                "file_number": int(file_number),
                "exact_filename": bool(exact_filename),
                "double_bracket": bool(double_bracket),
                "contacts_per_file": len(pending_files[idx].df),
                "add_number_suffix": not exact_filename and not double_bracket
            })
            print("DEBUG manual naming first file:", {
                "output_name": output_name,
                "exact_filename": exact_filename,
                "double_bracket": double_bracket,
                "add_number_suffix": not exact_filename and not double_bracket
            })

        else:
            # parsing file kedua ke atas, input cuma nama file, contact & start number ikut file pertama
            if not naming_settings_list:
                raise ValueError("Data file sebelumnya tidak ditemukan.")

            prev_settings = naming_settings_list[-1]
            contact_prefix = prev_settings["contact_prefix"]
            contacts_per_file = prev_settings.get("contacts_per_file", 0)
            start_number = prev_settings["start_number"] + contacts_per_file
            padding = state.get("padding", 0)

            filename = text.strip()
            file_number = state.get("base_file_number", idx + 1) + idx
            exact_filename = False
            double_bracket = False
            add_number_suffix = False

            double_match = re.match(r"^(.*)\s*\(\((\d+)\)\)\s*$", filename)
            if double_match:
                name_part, num = double_match.groups()
                output_name = f"{name_part.strip()} ({num})"
                file_number = int(num)
                exact_filename = True
                double_bracket = True
                add_number_suffix = False
            else:
                single_match = re.match(r"^(.*)\s*\((\d+)\)\s*$", filename)
                if single_match:
                    name_part, num = single_match.groups()
                    output_name = f"{name_part.strip()} {num}"
                    file_number = int(num)
                    exact_filename = False
                    double_bracket = False
                    add_number_suffix = False
                else:
                    output_name = filename
                    add_number_suffix = False

            naming_settings_list.append({
                "output_name": output_name,
                "contact_prefix": contact_prefix,
                "start_number": start_number,
                "padding": padding,
                "file_number": file_number,
                "exact_filename": exact_filename,
                "double_bracket": double_bracket,
                "contacts_per_file": len(pending_files[idx].df),
                "add_number_suffix": add_number_suffix
            })

            state["current_number"] = start_number

    except Exception as e:
        await update.message.reply_text(f"Format salah: {e}")
        return

    if idx + 1 < total_files:
        state["current_file_index"] += 1
        await update.message.reply_text(
            f"Ketik NamaFile untuk file ke-{idx+2} (Contact Name & Start Number mengikuti input pertama):"
        )
        return

    sess["naming_settings"] = naming_settings_list
    del sess["manual_naming_state"]

    kb = [[InlineKeyboardButton(fmt.upper(), callback_data=f"manual_to_{fmt}")] for fmt in OUTPUT_FORMATS]
    kb.append([InlineKeyboardButton("Batal", callback_data="cancel_action")])
    await update.message.reply_text(
        "✅ Semua nama file diterima. Pilih format output yang diinginkan:",
        reply_markup=InlineKeyboardMarkup(kb)
    )

async def process_all_files_manual(uid: int, context: ContextTypes.DEFAULT_TYPE, query_obj=None):
    sess = user_sessions.get(uid)
    if not sess:
        return
    pending: List[FileConversionSession] = sess.get("pending_files", [])
    if not pending:
        if query_obj:
            await query_obj.edit_message_text("❌ Tidak ada file untuk dikonversi.")
        return

    naming_list = sess.get("naming_settings", [])
    fmt = sess.get("target_format")
    if not naming_list or not fmt or len(naming_list) != len(pending):
        if query_obj:
            await query_obj.edit_message_text("❌ Data penamaan manual tidak lengkap.")
        return

    output_paths = []
    try:
        for idx, file_session in enumerate(pending):
            df = file_session.df
            original_name = file_session.original_name
            naming = naming_list[idx]

            base_name = naming["output_name"]
            file_num = naming["file_number"]
            print(f"DEBUG process file idx={idx}: base_name='{base_name}', double_bracket={naming.get('double_bracket')}, add_number_suffix={naming.get('add_number_suffix')}")
            # Tentukan nama dasar file
            if naming.get("double_bracket", False):
                # ((n)) → langsung pake base_name apa adanya
                out_base = base_name
            elif naming.get("add_number_suffix", False):
                out_base = f"{base_name} {file_num}"
            else:
                out_base = base_name

            if fmt == "vcf":
                vcards = df_to_vcf(
                    df,
                    default_name=naming["contact_prefix"],
                    start_number=naming["start_number"],
                    selected_prefix=file_session.selected_prefix or None,
                    force_default_name=True,
                    padding=naming.get("padding", 0)
                )
                if not vcards:
                    await context.bot.send_message(chat_id=uid, text=f"⚠️ {original_name} tidak punya nomor valid, dilewati.")
                    continue
                out_name = f"{out_base}.vcf"
                out_path = os.path.join(tempfile.gettempdir(), out_name)
                with open(out_path, "w", encoding="utf-8") as fo:
                    fo.writelines(vcards)
                output_paths.append((out_path, out_name))
            else:
                out_name = f"{out_base}.{fmt}"
                out_path = os.path.join(tempfile.gettempdir(), out_name)
                if not save_df_as(df, out_path, fmt):
                    await context.bot.send_message(chat_id=uid, text=f"❌ Gagal ekspor {original_name}.")
                    continue
                output_paths.append((out_path, out_name))

        for path, name in output_paths:
            try:
                with open(path, "rb") as fh:
                    await context.bot.send_document(chat_id=uid, document=InputFile(fh, filename=name))
            except Exception:
                logger.exception("Gagal kirim file %s", name)
            finally:
                if os.path.exists(path):
                    os.remove(path)

        sess["pending_files"] = []
        await context.bot.send_message(
            chat_id=uid,
            text="✅ Semua file selesai dikonversi.\n\nKamu bisa upload file baru atau gunakan /start untuk memilih mode lain.\nGunakan /cancel untuk reset session."
        )
    except Exception:
        logger.exception("Error process_all_files_manual")
        await context.bot.send_message(chat_id=uid, text="⚠️ Terjadi error saat konversi. Cek log.")
        for p, _ in output_paths:
            if os.path.exists(p):
                os.remove(p)

# core processing
def clean_base_name(name: str) -> str:
    import re
    m = re.match(r"^(.*)\s*\(\d+\)\s*$", name)
    return m.group(1).strip() if m else name
async def process_all_files(uid: int, context: ContextTypes.DEFAULT_TYPE, query_obj=None):
    sess = user_sessions.get(uid)
    if not sess:
        return
    pending: List[FileConversionSession] = sess.get("pending_files", [])
    if not pending:
        if query_obj:
            await query_obj.edit_message_text("❌ Tidak ada file untuk dikonversi.")
        return
    naming = sess.get("naming_settings")
    fmt = sess.get("target_format")
    if not naming or not fmt:
        if query_obj:
            await query_obj.edit_message_text("❌ Data penamaan atau format belum lengkap.")
        return

    current_number = int(naming["start_number"])
    output_paths = []

    padding = naming.get("padding", 0)
    base_name = naming["output_name"]
    base_file_number = int(naming["file_number"])

    try:
        for idx, file_session in enumerate(pending):
            df = file_session.df
            original_name = file_session.original_name

            file_num = base_file_number + idx
            num_str = str(file_num).zfill(padding) if padding > 0 else str(file_num)

            # Tentukan nama file output berdasarkan mode dan flag
            if len(pending) == 1:  # single file
                if naming["double_bracket"]:
                    out_base = base_name
                elif naming["exact_filename"]:
                    out_base = base_name
                else:
                    out_base = f"{base_name} {num_str}"
            else:
                # multi file
                if naming["double_bracket"]:
                    base_clean = clean_base_name(base_name)
                    out_base = f"{base_clean} ({file_num})"
                else:
                    # tambahan ini agar out_base SELALU terdefinisi
                    out_base = f"{base_name} {num_str}"

            if fmt == "vcf":
                vcards = df_to_vcf(
                    df,
                    default_name=naming["contact_prefix"],
                    start_number=current_number,
                    selected_prefix=file_session.selected_prefix or None,
                    force_default_name=True,
                    padding=padding
                )
                if not vcards:
                    await context.bot.send_message(chat_id=uid, text=f"⚠️ {original_name} tidak punya nomor valid, dilewati.")
                    continue
                out_name = f"{out_base}.vcf"
                out_path = os.path.join(tempfile.gettempdir(), out_name)
                with open(out_path, "w", encoding="utf-8") as fo:
                    fo.writelines(vcards)
                output_paths.append((out_path, out_name))
                increment = len(vcards)
            else:
                out_name = f"{out_base}.{fmt}"
                out_path = os.path.join(tempfile.gettempdir(), out_name)
                success = save_df_as(df, out_path, fmt)
                if not success:
                    await context.bot.send_message(chat_id=uid, text=f"❌ Gagal ekspor {original_name}.")
                    continue
                output_paths.append((out_path, out_name))
                increment = len(df)

            current_number += increment

        for path, name in output_paths:
            try:
                with open(path, "rb") as fh:
                    await safe_send_document(context.bot.send_message(chat_id=uid, text=f"📤 Kirim {name}...") or context.bot, fh, name)
            except Exception:
                try:
                    with open(path, "rb") as fh:
                        await context.bot.send_document(chat_id=uid, document=InputFile(fh, filename=name))
                except Exception:
                    logger.exception("Gagal kirim file %s", name)
            finally:
                if os.path.exists(path):
                    os.remove(path)

        sess["pending_files"] = []

        await context.bot.send_message(
            chat_id=uid,
            text=(
                "✅ Semua file selesai dikonversi.\n\n"
                "Kamu bisa upload file baru atau gunakan /start untuk memilih mode lain.\n"
                "Gunakan /cancel untuk reset session."
            ),
        )
    except Exception:
        logger.exception("Error process_all_files")
        await context.bot.send_message(chat_id=uid, text="⚠️ Terjadi error saat konversi. Cek log.")
        for p, _ in output_paths:
            if os.path.exists(p):
                os.remove(p)
async def process_split_files(uid: int, context: ContextTypes.DEFAULT_TYPE, query_obj=None):
    sess = user_sessions.get(uid)
    if not sess:
        return
    pending: List[FileConversionSession] = sess.get("pending_files", [])
    if not pending:
        if query_obj:
            await query_obj.edit_message_text("❌ Tidak ada file untuk di-split.")
        return
    naming = sess.get("naming_settings")
    fmt = sess.get("target_format")
    if not naming or not fmt:
        if query_obj:
            await query_obj.edit_message_text("❌ Data split atau format belum lengkap.")
        return

    split_size = naming["split_size"]
    base_name = naming["output_name"]
    contact_prefix = naming["contact_prefix"]
    start_number = naming["start_number"]
    padding = naming.get("padding", 0)
    file_number = naming.get("file_number", 1)
    exact_filename = naming.get("exact_filename", False)
    double_bracket = naming.get("double_bracket", False)

    df = pending[0].df
    splits = split_dataframe(df, split_size)
    output_paths = []
    current_number = start_number

    try:
        for idx, split_df in enumerate(splits):
            num = file_number + idx
            num_str = str(num).zfill(padding) if padding > 0 else str(num)
            if double_bracket:
                base_clean = clean_base_name(base_name)
                out_base = f"{base_clean} ({num})"
            elif exact_filename:
                out_base = base_name
            else:
                out_base = f"{base_name} {num_str}"

            if fmt == "vcf":
                vcards = df_to_vcf(
                    split_df,
                    default_name=contact_prefix,
                    start_number=current_number,
                    selected_prefix=pending[0].selected_prefix or None,
                    force_default_name=True,
                    padding=padding
                )
                if not vcards:
                    continue
                out_name = f"{out_base}.vcf"
                out_path = os.path.join(tempfile.gettempdir(), out_name)
                with open(out_path, "w", encoding="utf-8") as fo:
                    fo.writelines(vcards)
                output_paths.append((out_path, out_name))
                current_number += len(vcards)
            else:
                out_name = f"{out_base}.{fmt}"
                out_path = os.path.join(tempfile.gettempdir(), out_name)
                if not save_df_as(split_df, out_path, fmt):
                    continue
                output_paths.append((out_path, out_name))
                current_number += len(split_df)

        for path, name in output_paths:
            try:
                with open(path, "rb") as fh:
                    await context.bot.send_document(chat_id=uid, document=InputFile(fh, filename=name))
            except Exception:
                logger.exception("Gagal kirim file %s", name)
            finally:
                if os.path.exists(path):
                    os.remove(path)

        sess["pending_files"] = []
        await context.bot.send_message(
            chat_id=uid,
            text="✅ Semua file hasil split selesai dikirim.\n\nKamu bisa upload file baru atau gunakan /start untuk memilih mode lain.\nGunakan /cancel untuk reset session."
        )
    except Exception:
        logger.exception("Error process_split_files")
        await context.bot.send_message(chat_id=uid, text="⚠️ Terjadi error saat split. Cek log.")
        for p, _ in output_paths:
            if os.path.exists(p):
                os.remove(p)
                
# ===== ADMIN & NAVY (ConversationHandler untuk python-telegram-bot v20 async) =====
ADMIN_NUMBERS, NAVY_NUMBERS, ADMIN_NAME, NAVY_NAME, FILE_NAME = range(5)

def _split_lines_to_list(text: str) -> List[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]

def _detect_prefix_from_list(numbers: List[str]) -> Optional[str]:
    # coba parse tiap nomor -> kembalikan +CC jika ketemu, fallback None
    for raw in numbers:
        s = raw.strip()
        try:
            if s.startswith("+"):
                parsed = phonenumbers.parse(s, None)
                if is_valid_number(parsed):
                    return f"+{parsed.country_code}"
            # coba tanpa +, tebak berdasarkan pola
            digits = re.sub(r"\D", "", s)
            if digits.startswith("0") or digits.startswith("8"):
                return "+62"
            if digits.startswith("1") and len(digits) >= 10:
                return "+1"
        except Exception:
            continue
    return None

def _normalize_list(numbers: List[str], selected_prefix: Optional[str]) -> List[str]:
    out = []
    for raw in numbers:
        # keep leading + if present, else clean digits and pass to normalize_phone
        candidate = str(raw).strip()
        if not candidate:
            continue
        # replace weird whitespace/chars but keep '+' if leading
        if candidate.startswith("+"):
            cleaned = "+" + re.sub(r"[^\d]", "", candidate[1:])
        else:
            cleaned = re.sub(r"[^\d]", "", candidate)
        if not cleaned:
            continue
        try:
            norm = normalize_phone(cleaned, selected_prefix)
            if norm and norm not in out:
                out.append(norm)
        except Exception:
            # fallback: add as-is if not duplicate
            if cleaned not in out:
                out.append(cleaned)
    return out

def _make_vcf_bytes(admin_list: List[str], navy_list: List[str], admin_name: str, navy_name: str) -> bytes:
    lines = []
    # admin
    for idx, p in enumerate(admin_list, start=1):
        lines.append("BEGIN:VCARD")
        lines.append("VERSION:3.0")
        lines.append(f"N:{admin_name} {idx};;;")
        lines.append(f"FN:{admin_name} {idx}")
        lines.append(f"TEL;TYPE=CELL:{p}")
        lines.append("END:VCARD")
    # navy
    for idx, p in enumerate(navy_list, start=1):
        lines.append("BEGIN:VCARD")
        lines.append("VERSION:3.0")
        lines.append(f"N:{navy_name} {idx};;;")
        lines.append(f"FN:{navy_name} {idx}")
        lines.append(f"TEL;TYPE=CELL:{p}")
        lines.append("END:VCARD")
    content = "\n".join(lines) + "\n"
    return content.encode("utf-8")

async def adminnavy_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("⛔ Akses ditolak.")
        return ConversationHandler.END
    await update.message.reply_text(
        "📋 Masukkan nomor *ADMIN* (boleh banyak, satu nomor per baris). Ketik /cancel untuk batal.",
        parse_mode="Markdown"
    )
    return ADMIN_NUMBERS

async def adminnavy_admin_numbers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""
    admin_raw = _split_lines_to_list(text)
    if not admin_raw:
        await update.message.reply_text("⚠️ Tidak ada nomor terdeteksi. Masukkan kembali nomor ADMIN:")
        return ADMIN_NUMBERS
    context.user_data['admin_raw'] = admin_raw
    await update.message.reply_text("📋 Sekarang masukkan nomor *NAVY* (satu per baris):", parse_mode="Markdown")
    return NAVY_NUMBERS

async def adminnavy_navy_numbers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""
    navy_raw = _split_lines_to_list(text)
    context.user_data['navy_raw'] = navy_raw

    # detect prefix from combined
    combined = context.user_data.get('admin_raw', []) + context.user_data.get('navy_raw', [])
    detected = _detect_prefix_from_list(combined)
    context.user_data['detected_prefix'] = detected
    det_msg = f"🌍 Kode negara terdeteksi: {detected if detected else 'tidak terdeteksi (akan coba parse)'}"
    await update.message.reply_text(det_msg + "\n\nMasukkan *nama kontak* untuk ADMIN (bebas):", parse_mode="Markdown")
    return ADMIN_NAME

async def adminnavy_admin_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['admin_name'] = (update.message.text or "").strip() or "Admin"
    await update.message.reply_text("✏️ Masukkan *nama kontak* untuk NAVY (bebas):", parse_mode="Markdown")
    return NAVY_NAME

async def adminnavy_navy_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['navy_name'] = (update.message.text or "").strip() or "Navy"
    await update.message.reply_text("💾 Masukkan *nama file output* (tanpa .vcf):", parse_mode="Markdown")
    return FILE_NAME

async def adminnavy_filename(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_filename = (update.message.text or "adminnavy").strip()
    safe_name = re.sub(r'[\\/*?:"<>|]', "_", raw_filename)
    filename = f"{safe_name}.vcf"

    admin_raw = context.user_data.get('admin_raw', [])
    navy_raw = context.user_data.get('navy_raw', [])
    detected = context.user_data.get('detected_prefix')

    # normalize + dedup
    admin_norm = _normalize_list(admin_raw, detected)
    navy_norm = _normalize_list(navy_raw, detected)

    # create vcf bytes
    vcf_bytes = _make_vcf_bytes(admin_norm, navy_norm, context.user_data.get('admin_name', 'Admin'), context.user_data.get('navy_name', 'Navy'))

    # write to temp file
    out_path = os.path.join(tempfile.gettempdir(), filename)
    with open(out_path, "wb") as fo:
        fo.write(vcf_bytes)

    # send
    try:
        with open(out_path, "rb") as fh:
            await context.bot.send_document(chat_id=update.effective_user.id, document=InputFile(fh, filename=filename))
    except Exception:
        logger.exception("gagal kirim vcf")
        await update.message.reply_text("⚠️ Gagal mengirim file. Cek log.")
    finally:
        # cleanup
        try:
            os.remove(out_path)
        except Exception:
            pass

    # clear user_data
    context.user_data.pop('admin_raw', None)
    context.user_data.pop('navy_raw', None)
    context.user_data.pop('detected_prefix', None)
    context.user_data.pop('admin_name', None)
    context.user_data.pop('navy_name', None)

    await update.message.reply_text("✅ Selesai. File dikirim.")
    return ConversationHandler.END

async def adminnavy_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("❌ Proses dibatalkan.")
    return ConversationHandler.END

# cancel handler
async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    user_sessions.pop(uid, None)  # reset session

    kb = [
        [
            InlineKeyboardButton("📄 Single File", callback_data="mode_single"),
            InlineKeyboardButton("📂 Multi File", callback_data="mode_multi")
        ],
        [
            InlineKeyboardButton("✂️ Split File", callback_data="mode_split")
        ]
    ]
    await update.message.reply_text(
        "✅ Session dibatalkan.\nSilakan pilih mode untuk mulai konversi lagi:",
        reply_markup=InlineKeyboardMarkup(kb)
    )

async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    sess = user_sessions.get(uid)
    if sess and sess.get("mode") == "split" and not sess.get("naming_settings"):
        await handle_split_instruction_text(update, context)
        return
    if sess and "manual_naming_state" in sess:
        await handle_manual_naming(update, context)
    else:
        await handle_instruction_text(update, context)

# ================ MAIN ================
def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    # admin
    app.add_handler(CommandHandler("adduser", add_user))
    app.add_handler(CommandHandler("removeuser", remove_user))
    app.add_handler(CommandHandler("listusers", list_users))

    # start & mode pilih
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CallbackQueryHandler(mode_selected, pattern="^mode_"))
    
    conv = ConversationHandler(
        entry_points=[CommandHandler("adminnavy", adminnavy_start)],
        states={
            ADMIN_NUMBERS: [MessageHandler(filters.TEXT & ~filters.COMMAND, adminnavy_admin_numbers)],
            NAVY_NUMBERS: [MessageHandler(filters.TEXT & ~filters.COMMAND, adminnavy_navy_numbers)],
            ADMIN_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, adminnavy_admin_name)],
            NAVY_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, adminnavy_navy_name)],
            FILE_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, adminnavy_filename)],
        },
        fallbacks=[CommandHandler("cancel", adminnavy_cancel)],
        allow_reentry=True
    )
    app.add_handler(conv)
    
    # upload file
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    # GABUNG handler text
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        handle_text_input,
        block=False
    ))

    # pilihan metode penamaan (multi-file)
    app.add_handler(CallbackQueryHandler(naming_method_selected, pattern="^naming_(manual|auto)$"))
    app.add_handler(CallbackQueryHandler(handle_callback_all, pattern="^(to_|cancel_action|manual_to_|split_to_)"))

    # finish & cancel
    app.add_handler(CommandHandler("finish", finish_upload))
    app.add_handler(CommandHandler("cancel", cancel_cmd))

    print("🤖 Bot siap — jalankan dan tes.")
    app.run_polling()

if __name__ == "__main__":
    main()