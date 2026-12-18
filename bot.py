import os
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
import urllib3
from dotenv import load_dotenv

load_dotenv()

APP_NUMBER = os.getenv("APP_NUMBER")
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
INITIAL_STATUS = os.getenv("INITIAL_STATUS", "паспорт поступил")

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))
TZ_OFFSET = int(os.getenv("TZ_OFFSET", "5"))
HEARTBEAT_HOUR = int(os.getenv("HEARTBEAT_HOUR", "12"))

STATE_FILE = "last_status.txt"


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def now_local() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=TZ_OFFSET)


def send_telegram(chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        resp.raise_for_status()
    except Exception as e:
        print(f"Ошибка отправки в Telegram: {e}")


def get_updates(offset: int, timeout: int = 10):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates"
    try:
        resp = requests.get(
            url,
            params={"offset": offset, "timeout": timeout},
            timeout=timeout + 5,
        )
        if resp.status_code == 409:
            print("Конфликт getUpdates (409): старый экземпляр ещё завершается, жду 5 сек...")
            time.sleep(5)
            return []
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok"):
            return data.get("result", [])
    except Exception as e:
        print(f"Ошибка getUpdates: {e}")
        time.sleep(3)
    return []


def fetch_passport_status(attempts: int = 3):
    url = f"https://info.midpass.ru/api/request/{APP_NUMBER}"
    for attempt in range(attempts):
        try:
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.SSLError:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            try:
                response = requests.get(url, timeout=10, verify=False)
                response.raise_for_status()
                return response.json()
            except Exception as e:
                print(f"Попытка {attempt + 1}/{attempts} (SSL fallback) не удалась: {e}")
        except Exception as e:
            print(f"Попытка {attempt + 1}/{attempts} не удалась: {e}")

        if attempt < attempts - 1:
            time.sleep(2)
    return None


def load_last_status() -> str:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved = f.read().strip()
            if saved:
                return saved
    return INITIAL_STATUS


def save_last_status(status_name: str) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(status_name)


def bot_loop():
    last_status = load_last_status()
    last_percent = "?"
    first_run = not os.path.exists(STATE_FILE)

    last_check_time = None
    last_check_mono = None
    consecutive_errors = 0
    error_alert_sent = False

    current_day = now_local().date()
    checks_today = 0
    last_heartbeat_date = current_day if now_local().hour >= HEARTBEAT_HOUR else None

    next_check_mono = 0.0
    update_offset = 0

    def run_check() -> bool:
        nonlocal last_status, last_percent, first_run
        nonlocal last_check_time, last_check_mono
        nonlocal consecutive_errors, error_alert_sent
        nonlocal current_day, checks_today, last_heartbeat_date

        now = now_local()
        if now.date() != current_day:
            current_day = now.date()
            checks_today = 0

        data = fetch_passport_status()
        last_check_time = now_local()
        last_check_mono = time.monotonic()
        checks_today += 1
        status_changed = False

        if data:
            if error_alert_sent:
                send_telegram(CHAT_ID, "✅ Связь с info.midpass.ru восстановлена.")
                error_alert_sent = False
            consecutive_errors = 0

            internal = data.get("internalStatus") or {}
            current_name = internal.get("name")
            percent = internal.get("percent", "?")
            last_percent = percent

            print(f"[{last_check_time.strftime('%Y-%m-%d %H:%M:%S')}] Статус: {current_name} ({percent}%)")

            if current_name:
                if current_name != last_status:
                    send_telegram(
                        CHAT_ID,
                        f"🔔 Статус паспорта обновился!\n"
                        f"Было: {last_status}\n"
                        f"Стало: {current_name} ({percent}%)"
                    )
                    last_status = current_name
                    save_last_status(last_status)
                    first_run = False
                    status_changed = True
                elif first_run:
                    send_telegram(
                        CHAT_ID,
                        f"🚀 Бот запущен и следит за заявкой.\n"
                        f"Текущий статус: {current_name} ({percent}%)\n"
                        f"Команды: /status, /check"
                    )
                    save_last_status(last_status)
                    first_run = False
        else:
            consecutive_errors += 1
            print(f"[{last_check_time.strftime('%Y-%m-%d %H:%M:%S')}] Ошибка получения статуса (подряд: {consecutive_errors})")
            if consecutive_errors >= 10 and not error_alert_sent:
                send_telegram(CHAT_ID, "⚠️ Сайт info.midpass.ru не отвечает уже 10 минут подряд.")
                error_alert_sent = True

        if HEARTBEAT_HOUR >= 0 and last_check_time.hour >= HEARTBEAT_HOUR and last_heartbeat_date != current_day:
            send_telegram(
                CHAT_ID,
                f"💓 Ежедневный отчёт: бот работает.\n"
                f"Текущий статус: {last_status} ({last_percent}%)\n"
                f"Проверок сегодня: {checks_today}"
            )
            last_heartbeat_date = current_day

        return status_changed

    while True:
        if time.monotonic() >= next_check_mono:
            run_check()
            next_check_mono = time.monotonic() + CHECK_INTERVAL

        wait_sec = max(1, min(15, int(next_check_mono - time.monotonic())))
        updates = get_updates(offset=update_offset, timeout=wait_sec)

        for upd in updates:
            update_offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            msg_chat_id = str((msg.get("chat") or {}).get("id", ""))
            text = (msg.get("text") or "").strip()

            if not text or msg_chat_id != str(CHAT_ID):
                continue

            cmd = text.split()[0].split("@")[0].lower()
            if cmd in ("/start", "/help"):
                send_telegram(
                    CHAT_ID,
                    "Бот мониторинга готовности паспорта.\n"
                    "/status — статус и время последней проверки\n"
                    "/check — проверить сайт прямо сейчас"
                )
            elif cmd == "/status":
                if last_check_time and last_check_mono is not None:
                    ago = int(time.monotonic() - last_check_mono)
                    err_line = f"\n⚠️ Ошибок сайта подряд: {consecutive_errors}" if consecutive_errors > 0 else ""
                    send_telegram(
                        CHAT_ID,
                        f"🟢 Бот работает.\n"
                        f"Статус: {last_status} ({last_percent}%)\n"
                        f"Последняя проверка: {last_check_time.strftime('%d.%m.%Y %H:%M:%S')} ({ago} сек. назад)\n"
                        f"Проверок сегодня: {checks_today}{err_line}"
                    )
                else:
                    send_telegram(CHAT_ID, "Первая проверка ещё идёт, попробуйте через пару секунд.")
            elif cmd == "/check":
                send_telegram(CHAT_ID, "⏳ Проверяю статус на info.midpass.ru...")
                changed = run_check()
                next_check_mono = time.monotonic() + CHECK_INTERVAL
                if not changed:
                    if consecutive_errors == 0:
                        send_telegram(CHAT_ID, f"Актуальный статус: {last_status} ({last_percent}%)")
                    else:
                        send_telegram(CHAT_ID, "⚠️ Сайт info.midpass.ru сейчас не ответил.")


if __name__ == "__main__":
    if not all([APP_NUMBER, BOT_TOKEN, CHAT_ID]):
        raise ValueError("Задайте переменные APP_NUMBER, BOT_TOKEN и CHAT_ID")

    port = int(os.getenv("PORT", "10000"))
    threading.Thread(target=bot_loop, daemon=True).start()
    print(f"HTTP-сервер запущен на порту {port}")
    ThreadingHTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()