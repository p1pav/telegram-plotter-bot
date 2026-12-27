import os
import gspread
import logging
import re
import threading
from datetime import datetime
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv

load_dotenv()

CREDENTIALS_FILE = 'credentials.json'

def get_sheet():
    try:
        spreadsheet_id = os.getenv("SPREADSHEET_ID")
        sheet_name = os.getenv("SHEET_NAME", "Заявки")
        if not spreadsheet_id:
            logging.error("SPREADSHEET_ID не найден в .env")
            return None
        scope = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
        creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=scope)
        client = gspread.authorize(creds)
        return client.open_by_key(spreadsheet_id).worksheet(sheet_name)
    except Exception as e:
        logging.error(f"Ошибка подключения к Google Sheets: {e}")
        return None

# Google Sheets does not provide an atomic max+1/append operation. Keep the
# allocation, write and any retry together for this bot process.
_order_lock = threading.Lock()
_last_reserved_order_number = 0


class OrderSaveError(Exception):
    """The write was not confirmed. Preserve the attempted ID for a retry check."""

    def __init__(self, order_id=None):
        self.order_id = order_id
        super().__init__("Не удалось подтвердить запись заявки")


def _number_from_id(value):
    match = re.fullmatch(r"#([0-9]+)", value)
    return int(match.group(1)) if match else 0


def _matching_rows(ids, order_id):
    return [row for row, value in enumerate(ids, start=1) if value == order_id]


def save_order_to_sheet(user_id, full_name, username, work_type, pages, topic,
                        text_preview, reserved_order_id=None):
    """Allocate and append an order under one lock, returning its confirmed ID.

    A retry reuses a confirmed row; an invisible attempt's ID is never reused.
    Orders from other processes must not write concurrently to this sheet.
    """
    global _last_reserved_order_number
    order_id = reserved_order_id

    with _order_lock:
        try:
            sheet = get_sheet()
            if sheet is None:
                raise RuntimeError("Google Sheets недоступен")

            ids = sheet.col_values(1)
            if reserved_order_id is not None:
                number = _number_from_id(reserved_order_id)
                if not number:
                    raise ValueError("Некорректный резервный ID")
                _last_reserved_order_number = max(_last_reserved_order_number, number)
                rows = _matching_rows(ids, order_id)
                if rows:
                    if len(rows) == 1 and str(sheet.cell(rows[0], 3).value) == str(user_id):
                        # Google Sheets may have committed the earlier append even
                        # though the client did not receive its response.
                        return order_id
                    raise RuntimeError("Резервный номер заявки уже занят")

            # Never issue two append requests with the same ID. If the previous
            # attempt is not visible yet, keep its number reserved: the remote
            # request may still complete after a timeout.
            largest = max((_number_from_id(value) for value in ids), default=0)
            _last_reserved_order_number = max(_last_reserved_order_number, largest) + 1
            order_id = f"#{_last_reserved_order_number}"

            row = [
                order_id,
                datetime.now().strftime("%d.%m.%Y %H:%M"),
                str(user_id),
                full_name,
                f"@{username}" if username else "скрыт",
                work_type.capitalize(),
                pages,
                topic,
                text_preview[:200]
            ]
            sheet.append_row(row, value_input_option='USER_ENTERED')
            logging.info("Заявка %s успешно записана в Sheets.", order_id)
            return order_id
        except Exception as e:
            logging.error("Не удалось подтвердить запись заявки %s: %s", order_id, e)
            raise OrderSaveError(order_id) from e


def get_user_id_by_order_text(text: str):
    """Ищет ID пользователя в таблице, извлекая номер заявки из текста (например, '#1')."""
    match = re.search(r'#(\d+)', text)
    if not match:
        logging.warning("В тексте не найден номер заявки (формат #123).")
        return None
    
    order_id = f"#{match.group(1)}"
    logging.info(f"Ищем пользователя по заявке: {order_id}")
    
    sheet = get_sheet()
    if not sheet:
        return None
    try:
        # Match only column A, and reject existing duplicate IDs rather than
        # routing a moderator's reply to an arbitrary user.
        rows = _matching_rows(sheet.col_values(1), order_id)
        if len(rows) == 1:
            return int(sheet.cell(rows[0], 3).value)
        if len(rows) > 1:
            logging.error("Дублирующийся ID заявки %s", order_id)
        else:
            logging.warning("Заявка %s не найдена в таблице.", order_id)
        return None
    except Exception as e:
        logging.error(f"Ошибка поиска заявки {order_id}: {e}")
        return None
