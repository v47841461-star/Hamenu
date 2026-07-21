#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import time
import json
import random
import string
import re
import logging
import threading
import sqlite3
import concurrent.futures
from datetime import datetime
from typing import Optional, Tuple, List

# Импорт библиотек
import telebot
from telebot import types
import requests

# Пытаемся импортировать curl_cffi для обхода блокировок, если не выйдет - используем обычный requests
try:
    from curl_cffi import requests as cffi_requests
    tls_session = cffi_requests.Session(impersonate="chrome110")
except ImportError:
    tls_session = requests.Session()

# ==========================================
# КОНФИГУРАЦИЯ
# ==========================================
TOKEN = os.environ.get('BOT_TOKEN', '8911310005:AAGInVUK4cUiRITnuGzJKoSxPFZ1kcUCxcQ')
MY_ID = int(os.environ.get('MY_ID', '7294012594'))
DB_PATH = 'users.db'

# КЛЮЧ OPENROUTER
OPENROUTER_API_KEY = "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"

FREE_ATTEMPTS = 10
MAX_WATCHLIST = 5

ADMIN_STATES = {}
FAKE_VIDEO_MODE = {} 
GLOBAL_PROXIES = [] 

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s')
logger = logging.getLogger(__name__)

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36"
]

http_session = requests.Session()
http_session.headers.update({"Accept-Language": "ru-RU,ru;q=0.9", "Connection": "keep-alive"})

bot = telebot.TeleBot(TOKEN, parse_mode='HTML')

# ==========================================
# СПИСОК ВСЕХ КНОПОК ДЛЯ АНТИ-ЗАЛИПАНИЯ
# ==========================================
ALL_MENU_BUTTONS = [
    "⌕ Поиск", "🤖 Оценка юзеров", "⎈ По маске", "⌕ Проверить юзернейм",
    "★ Избранное", "⚑ Мониторинг", "⚙ Настройки", "⌂ Профиль",
    "⚡ Премиум", "🔗 Рефералы", "▤ Промокод", "♕ Рейтинг",
    "⊛ Поддержка", "ℹ Инструкция", "⚙ Админ", "⚇ База",
    "▤ Создать код", "✉ Тикеты", "⚑ Рассылка", "📢 Авто-Реклама",
    "🎬 Визуал для TikTok", "⚄ Случайные ники", "↶ Назад"
]

def check_cancel(m):
    """Если юзер нажал кнопку меню вместо ввода текста - отменяем ожидание!"""
    text = m.text.strip() if m.text else ""
    if text in ALL_MENU_BUTTONS or text.startswith('/'):
        bot.clear_step_handler_by_chat_id(m.chat.id)
        handle_all(m)
        return True
    return False

# ==========================================
# БАЗА ДАННЫХ
# ==========================================
class Database:
    def __init__(self, path: str):
        self.path = path
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self):
        conn = self._conn()
        cursor = conn.cursor()
        cursor.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY, username TEXT, attempts INTEGER DEFAULT 10,
            unlimited_until INTEGER DEFAULT 0, banned_until INTEGER DEFAULT 0,
            last_active INTEGER DEFAULT 0, total_searches INTEGER DEFAULT 0, 
            reg_date INTEGER DEFAULT 0, favorite_nicks TEXT DEFAULT '[]',
            rating_points INTEGER DEFAULT 0, total_found INTEGER DEFAULT 0,
            search_settings TEXT DEFAULT '{"min_len": 6, "max_len": 6, "use_nums": true}',
            last_daily_reward INTEGER DEFAULT 0, referrer_id INTEGER DEFAULT 0,
            ref_reward_given INTEGER DEFAULT 0, refs_count INTEGER DEFAULT 0
        )""")
        cursor.execute("CREATE TABLE IF NOT EXISTS promocodes (code TEXT PRIMARY KEY, amount INTEGER, max_activations INTEGER, activated INTEGER DEFAULT 0)")
        cursor.execute("CREATE TABLE IF NOT EXISTS watchlist (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, status TEXT DEFAULT 'checking', last_check INTEGER DEFAULT 0, created_at INTEGER DEFAULT 0)")
        cursor.execute("CREATE TABLE IF NOT EXISTS support_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, text TEXT, created_at INTEGER DEFAULT 0, status TEXT DEFAULT 'open')")
        cursor.execute("CREATE TABLE IF NOT EXISTS auto_ad (id INTEGER PRIMARY KEY, text TEXT, interval_minutes INTEGER, last_sent INTEGER)")
        cursor.execute("INSERT OR IGNORE INTO auto_ad (id, text, interval_minutes, last_sent) VALUES (1, '', 0, 0)")
        try:
            cursor.execute("PRAGMA table_info(users)")
            cols = [col[1] for col in cursor.fetchall()]
            if 'refs_count' not in cols: cursor.execute("ALTER TABLE users ADD COLUMN refs_count INTEGER DEFAULT 0")
        except Exception: pass
        conn.commit(); conn.close()

    def execute(self, sql: str, params: tuple = ()):
        conn = self._conn()
        try: c = conn.cursor(); c.execute(sql, params); conn.commit()
        finally: conn.close()

    def fetchone(self, sql: str, params: tuple = ()):
        conn = self._conn()
        try: return conn.cursor().execute(sql, params).fetchone()
        finally: conn.close()

    def fetchall(self, sql: str, params: tuple = ()):
        conn = self._conn()
        try: return conn.cursor().execute(sql, params).fetchall()
        finally: conn.close()

db = Database(DB_PATH)

def get_user_settings(uid: int) -> dict:
    row = db.fetchone("SELECT search_settings FROM users WHERE id = ?", (uid,))
    if row and row[0]:
        try: return json.loads(row[0])
        except: pass
    return {"min_len": 6, "max_len": 6, "use_nums": True}

def save_user_settings(uid: int, settings: dict):
    db.execute("UPDATE users SET search_settings = ? WHERE id = ?", (json.dumps(settings), uid))

def now_ts() -> int: return int(time.time())
def fmt_time(ts: int) -> str: return datetime.fromtimestamp(ts).strftime('%d.%m.%Y %H:%M') if ts else "?"
def get_attempts(uid: int) -> int: return db.fetchone('SELECT attempts FROM users WHERE id = ?', (uid,))[0] or 0
def has_unlimited(uid: int) -> bool: return bool(db.fetchone('SELECT unlimited_until FROM users WHERE id = ?', (uid,))[0] > now_ts())
def can_search(uid: int) -> bool: return uid == MY_ID or has_unlimited(uid) or get_attempts(uid) > 0

def check_and_reward_referrer(uid: int):
    user = db.fetchone('SELECT referrer_id, ref_reward_given, total_searches FROM users WHERE id = ?', (uid,))
    if user and user[0] != 0 and user[1] == 0 and user[2] >= 1:
        ref_id = user[0]
        db.execute("UPDATE users SET ref_reward_given = 1 WHERE id = ?", (uid,))
        db.execute("UPDATE users SET attempts = attempts + 20, refs_count = refs_count + 1 WHERE id = ?", (ref_id,))
        try: bot.send_message(ref_id, f"🎉 <b>Успех!</b>\nВаш приглашенный друг только что начал искать ники.\nВам начислено <b>+20 запросов</b>!", parse_mode='HTML')
        except: pass

def spend_attempt(uid: int):
    if uid != MY_ID and not has_unlimited(uid): 
        db.execute('UPDATE users SET attempts = attempts - 1, total_searches = total_searches + 1, rating_points = rating_points + 1 WHERE id = ?', (uid,))
    else: 
        db.execute('UPDATE users SET total_searches = total_searches + 1, rating_points = rating_points + 1 WHERE id = ?', (uid,))
    check_and_reward_referrer(uid)

def restore_attempt(uid: int):
    if uid != MY_ID and not has_unlimited(uid): 
        db.execute('UPDATE users SET attempts = attempts + 1, rating_points = rating_points - 1 WHERE id = ?', (uid,))

def get_progress_bar(current: int, total: int, length: int = 10) -> str:
    if total == 0: return "▱" * length
    filled = int(length * current / total)
    return "▰" * filled + "▱" * (length - filled)

# ==========================================
# ПРОКСИ (ЗАЩИТА ОТ ПАДЕНИЯ VPN)
# ==========================================
def fetch_proxies():
    global GLOBAL_PROXIES
    try:
        r = requests.get("https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt", timeout=3)
        if r.status_code == 200:
            px = r.text.strip().split('\n')
            random.shuffle(px)
            GLOBAL_PROXIES = ["http://" + p.strip() for p in px[:30]]
    except: pass

def get_random_proxy():
    global GLOBAL_PROXIES
    if not GLOBAL_PROXIES: fetch_proxies()
    return random.choice(GLOBAL_PROXIES) if GLOBAL_PROXIES else None

# ==========================================
# УСКОРЕННЫЙ СКАНЕР
# ==========================================
def check_username_web(username: str, use_proxy=False) -> Tuple[Optional[bool], str]:
    username = username.lstrip('@').lower().strip()
    if not re.match(r'^[a-z][a-z0-9_]{4,31}$', username): return None, "Неверный формат"

    px_dict = None
    if use_proxy:
        p = get_random_proxy()
        if p: px_dict = {"http": p, "https": p}

    try:
        try:
            f_resp = tls_session.get(f"https://fragment.com/username/{username}", timeout=2.5, proxies=px_dict)
            if 'tm-status-avail' in f_resp.text: return False, "Резерв Fragment"
            if 'tm-status-auction' in f_resp.text: return False, "Аукцион Fragment"
            if 'tm-status-sold' in f_resp.text: return False, "Продан на Fragment"
        except Exception: pass

        headers = {"User-Agent": random.choice(USER_AGENTS)}
        resp = http_session.get(f"https://t.me/{username}", headers=headers, timeout=2.0, proxies=px_dict)
        if resp.status_code == 429: return None, "LIMIT"
            
        html = resp.text
        if 'fragment.com' in html or 'available for purchase' in html: return False, "На Fragment"
        if '<div class="tgme_page_title"' in html or '<div class="tgme_page_extra"' in html: return False, "Занят"
        if 'violates' in html or 'inaccessible' in html: return False, "Заблокирован"
            
        return True, "Свободен"
    except Exception:
        if not use_proxy: return check_username_web(username, use_proxy=True)
        return None, "Сбой соединения"

# ==========================================
# OPENROUTER ИИ И ГЕНЕРАТОРЫ 
# ==========================================

def generate_from_mask(mask: str) -> str:
    res = ""
    vowels = "aeiouy"
    consonants = "bcdfghklmnprstvwz"
    for ch in mask:
        if ch == '?': res += random.choice(string.ascii_lowercase)
        elif ch == '#': res += random.choice(string.digits)
        elif ch == '*': res += random.choice(string.ascii_lowercase + string.digits)
        elif ch == '@': res += random.choice(vowels)
        elif ch == '$': res += random.choice(consonants)
        else: res += ch
    return res

def generate_smart_nick(settings: dict) -> str:
    min_l = max(5, settings.get('min_len', 6))
    max_l = min(10, settings.get('max_len', 6))
    use_nums = settings.get('use_nums', True)
    
    length = random.randint(min_l, max_l)
    
    if length == 5:
        chars = string.ascii_lowercase
        if use_nums: chars += string.digits
        res = random.choice(string.ascii_lowercase)
        for _ in range(4): res += random.choice(chars)
        return res
        
    vowels, consonants = "aeiouy", "bcdfghklmnprstvwz"
    res = ""
    start_vowel = random.choice([True, False])
    for i in range(length):
        if (i % 2 == 0) == start_vowel: res += random.choice(vowels)
        else: res += random.choice(consonants)
            
    if use_nums and random.random() > 0.7:
        num = random.choice(["1", "7", "9", "00", "99"])
        res = res[:-len(num)] + num
    return res

def get_fallback_eval(nick: str) -> str:
    l = len(nick)
    low = nick.lower()
    
    if any(b in low for b in ['bank','trade','shop','auto','bot','invest','crypto','nike','prada']) or l == 4:
        return f"Цена: ${random.randint(100, 500)}.00\nРедкость: Эпическая\nЧитаемость: Отличная\nМнение: Премиальный юзернейм! Высокий спрос на рынке, такие уходят очень дорого."
    if l <= 6 and not any(char.isdigit() for char in low):
        return f"Цена: ${random.randint(15, 60)}.00\nРедкость: Редкая\nЧитаемость: Хорошая\nМнение: Короткий, звучный и запоминающийся ник. Вполне можно выставить на продажу, найдутся ценители."
    if l <= 8:
        return f"Цена: ${random.randint(5, 15)}.00\nРедкость: Обычная\nЧитаемость: Нормальная\nМнение: Неплохой вариант для личного использования. На бирже стоит не очень много, но спрос бывает."
    return f"Цена: ${random.randint(1, 3)}.00\nРедкость: Частая\nЧитаемость: Плохая\nМнение: Слишком длинный или непонятный набор символов. Вряд ли заинтересует кого-то на вторичном рынке."

def get_real_ai_evaluation(nick: str) -> str:
    prompt = (
        f"Оцени Telegram юзернейм '@{nick}' для продажи на бирже. Отвечай как эксперт-перекупщик. БЕЗ СМАЙЛИКОВ И ЭМОДЗИ. "
        "ПРАВИЛА ОЦЕНКИ (учитывай смысл, длину и благозвучность): "
        "1) 4 буквы или крутые английские слова/ниши (auto, shop, bot, crypto) — это элита, цена от $100 до $1000+. "
        "2) 5-6 букв, короткие читаемые слова (например, 'testo', 'prada', 'bravo') или имена — цена $15-$60. "
        "3) Средние читаемые ники, комбинации слов — цена $5-$15. "
        "4) Бессмысленный набор букв, очень длинные слова или слишком много цифр — цена $1-$3. "
        "Выведи СТРОГО 4 строки (без лишнего текста):\nЦена: $[число]\nРедкость: [Обычная/Редкая/Эпическая/Легендарная]\nЧитаемость: [Оценка читаемости]\nМнение: [2-3 предложения с аргументацией цены и привлекательности для покупателя]."
    )
    try:
        response = requests.post(
            url="https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
            json={"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": prompt}], "temperature": 0.7},
            timeout=8.0
        )
        if response.status_code == 200:
            result = response.json()['choices'][0]['message']['content'].strip()
            if "Цена:" not in result or "Мнение:" not in result: return get_fallback_eval(nick)
            return result
        return get_fallback_eval(nick)
    except: return get_fallback_eval(nick)

def animated_ai_evaluation(uid, msg_id, un, base_text):
    frames = ["<i>▪ ИИ анализирует ник.</i>", "<i>▪ ИИ анализирует ник..</i>", "<i>▪ ИИ анализирует ник...</i>"]
    ai_result = [None]
    def fetch_ai(): ai_result[0] = get_real_ai_evaluation(un)

    ai_thread = threading.Thread(target=fetch_ai)
    ai_thread.start()
    
    for i in range(25):
        if not ai_thread.is_alive(): break
        try: bot.edit_message_text(f"{base_text}\n\n{frames[i % len(frames)]}", uid, msg_id, parse_mode='HTML', disable_web_page_preview=True)
        except: pass
        time.sleep(0.3)
            
    ai_thread.join()
    res_text = ai_result[0] if ai_result[0] else get_fallback_eval(un)
    formatted_ai = "\n".join([f"▪ {line.strip()}" for line in res_text.split('\n') if line.strip()])
    
    kb = types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("★ Сохранить в Избранное", callback_data=f"fav_add_{un}"))
    try: bot.edit_message_text(f"{base_text}\n\n⟡ <b>ОЦЕНКА НЕЙРОСЕТИ:</b>\n⏤\n{formatted_ai.strip()}", uid, msg_id, parse_mode='HTML', disable_web_page_preview=True, reply_markup=kb)
    except: pass

def get_fast_price_only(nick: str) -> str:
    return get_fallback_eval(nick).split('\n')[0].replace("Цена: ", "").strip()

# ==========================================
# ВИЗУАЛ ДЛЯ TIKTOK 
# ==========================================
def fake_animated_eval(uid, msg_id, un, base_text, is_premium):
    for frame in ["<i>▪ ИИ анализирует ник.</i>", "<i>▪ ИИ анализирует ник..</i>", "<i>▪ ИИ анализирует ник...</i>"]:
        time.sleep(0.3)
        try: bot.edit_message_text(f"{base_text}\n\n{frame}", uid, msg_id, parse_mode='HTML', disable_web_page_preview=True)
        except: pass
        
    if is_premium: 
        eval_text = f"Цена: ${random.randint(1500, 5000)}.{random.choice(['00', '50'])}\nРедкость: Элитная\nЧитаемость: Идеальный бренд\nМнение: Жесть! Это же джекпот! Срочно забирай, баксов 2000+ точно стоит!"
    else: 
        eval_text = f"Цена: ${random.choice([2.5, 3.8, 5.0]):.2f}\nРедкость: Обычная\nЧитаемость: Нормальная\nМнение: Средний ник. Можно попробовать продать."
    
    formatted_ai = "\n".join([f"▪ {line.strip()}" for line in eval_text.split('\n') if line.strip()])
    kb = types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("★ Сохранить в Избранное", callback_data=f"fav_add_{un}"))
    try: bot.edit_message_text(f"{base_text}\n\n⟡ <b>ОЦЕНКА НЕЙРОСЕТИ:</b>\n⏤\n{formatted_ai.strip()}", uid, msg_id, parse_mode='HTML', disable_web_page_preview=True, reply_markup=kb)
    except: pass

def setup_fake_nick(m):
    if check_cancel(m): return
    if m.text.strip().lower() == 'выкл':
        FAKE_VIDEO_MODE[m.chat.id] = {'active': False}
        bot.send_message(m.chat.id, "❌ <b>Режим визуала отключен.</b>", parse_mode='HTML')
        return
    ADMIN_STATES.setdefault(m.chat.id, {})['fake_nick'] = m.text.strip().lstrip('@')
    bot.register_next_step_handler(bot.send_message(m.chat.id, f"Ок, крутой ник: <b>@{ADMIN_STATES[m.chat.id]['fake_nick']}</b>.\nСколько дешевых ников выпадет ДО него?", parse_mode='HTML'), setup_fake_count)

def setup_fake_count(m):
    if check_cancel(m): return
    try:
        FAKE_VIDEO_MODE[m.chat.id] = {'active': True, 'target_nick': ADMIN_STATES[m.chat.id]['fake_nick'], 'clicks_left': int(m.text.strip())}
        bot.send_message(m.chat.id, f"✅ <b>РЕЖИМ ВИЗУАЛА НАСТРОЕН!</b>\nТеперь кнопка «⚄ Случайные ники» сработает по сценарию.", parse_mode='HTML')
    except: 
        bot.send_message(m.chat.id, "⨯ Ошибка. Введите число.")

# ==========================================
# АВТО-РЕКЛАМА (РАССЫЛКА)
# ==========================================
def setup_ad_text(m):
    if check_cancel(m): return
    if m.text.strip().lower() == 'выкл':
        db.execute("UPDATE auto_ad SET text = '', interval_minutes = 0 WHERE id = 1")
        bot.send_message(m.chat.id, "❌ <b>Авто-реклама выключена.</b>", parse_mode='HTML')
        return
    ADMIN_STATES.setdefault(m.chat.id, {})['ad_text'] = m.text
    bot.register_next_step_handler(bot.send_message(m.chat.id, "Введите интервал в <b>минутах</b>:", parse_mode='HTML'), setup_ad_interval)

def setup_ad_interval(m):
    if check_cancel(m): return
    try:
        interval = int(m.text.strip())
        db.execute("UPDATE auto_ad SET text = ?, interval_minutes = ?, last_sent = ? WHERE id = 1", (ADMIN_STATES[m.chat.id]['ad_text'], interval, now_ts()))
        bot.send_message(m.chat.id, f"✅ <b>Авто-реклама настроена!</b> Каждые {interval} мин.", parse_mode='HTML')
    except: 
        bot.send_message(m.chat.id, "⨯ Ошибка. Введите число.")

def auto_ad_loop():
    while True:
        try:
            ad = db.fetchone("SELECT text, interval_minutes, last_sent FROM auto_ad WHERE id = 1")
            if ad and ad[0] and ad[1] > 0 and (now_ts() - ad[2] >= ad[1] * 60):
                db.execute("UPDATE auto_ad SET last_sent = ? WHERE id = 1", (now_ts(),))
                users = db.fetchall('SELECT id FROM users')
                for (u_id,) in users:
                    try: 
                        bot.send_message(u_id, ad[0], parse_mode='HTML', disable_web_page_preview=True)
                        time.sleep(0.05)
                    except: pass
        except: pass
        time.sleep(60)

# ==========================================
# ИНТЕРФЕЙС И КЛАВИАТУРЫ 
# ==========================================
def main_markup(uid: int):
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.add("⌕ Поиск", "⚑ Мониторинг")
    m.add("⌂ Профиль", "⚡ Премиум")
    m.add("🔗 Рефералы", "▤ Промокод")
    m.add("♕ Рейтинг", "⊛ Поддержка")
    m.add("ℹ Инструкция")
    if uid == MY_ID: 
        m.add("⚙ Админ")
    return m

def search_markup():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.add("⚄ Случайные ники", "⎈ Поиск по маске")
    m.add("🤖 Оценка юзеров", "⌕ Проверить юзернейм")
    m.add("⚙ Настройки", "★ Избранное")
    m.add("↶ Назад")
    return m

def settings_markup(uid: int):
    s = get_user_settings(uid)
    is_prem = has_unlimited(uid) or uid == MY_ID
    kb = types.InlineKeyboardMarkup(row_width=2)
    
    len_txt = f"{s['min_len']}-{s['max_len']}"
    if s['min_len'] == s['max_len']: len_txt = str(s['min_len'])
        
    btn_5 = "✓ 5 симв." if len_txt == "5" else ("5 симв." if is_prem else "🔒 5 симв. (Премиум)")
    btn_6 = "✓ 6 симв." if len_txt == "6" else "6 симв."
    btn_8_10 = "✓ 8-10 симв." if len_txt == "8-10" else "8-10 симв."
    
    kb.row(types.InlineKeyboardButton(btn_5, callback_data="set_len_5"), types.InlineKeyboardButton(btn_6, callback_data="set_len_6"))
    kb.row(types.InlineKeyboardButton(btn_8_10, callback_data="set_len_8_10"))
    kb.add(types.InlineKeyboardButton(f"⚇ Цифры: {'✓ Включены' if s['use_nums'] else '⨯ Отключены'}", callback_data="set_num_toggle"))
    return kb

def admin_markup():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.add("⚇ База", "▤ Создать код")
    m.add("✉ Тикеты", "⚑ Рассылка")
    m.add("📢 Авто-Реклама", "🎬 Визуал для TikTok")
    m.add("↶ Назад")
    return m

def get_users_page_kb(page=0):
    limit, offset = 10, page * 10
    users = db.fetchall('SELECT id, username, total_searches FROM users ORDER BY total_searches DESC LIMIT ? OFFSET ?', (limit, offset))
    total_users = db.fetchone('SELECT COUNT(*) FROM users')[0]
    kb = types.InlineKeyboardMarkup(row_width=1)
    for u_id, uname, searches in users:
        kb.add(types.InlineKeyboardButton(f"⌂ @{uname if uname != 'Без_ника' else u_id} | Поисков: {searches}", callback_data=f"adm_user_{u_id}"))
    nav = []
    if page > 0: nav.append(types.InlineKeyboardButton("↶ Назад", callback_data=f"usrpage_{page-1}"))
    if offset + limit < total_users: nav.append(types.InlineKeyboardButton("Вперед ↷", callback_data=f"usrpage_{page+1}"))
    if nav: kb.row(*nav)
    return kb, total_users

def get_user_control_kb(target_id):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("⊘ Блок", callback_data=f"adm_act_ban_{target_id}"), types.InlineKeyboardButton("✓ Разблок", callback_data=f"adm_act_unban_{target_id}"))
    kb.add(types.InlineKeyboardButton("⟡ +10 поп.", callback_data=f"adm_act_add10_{target_id}"), types.InlineKeyboardButton("⟡ +50 поп.", callback_data=f"adm_act_add50_{target_id}"))
    kb.add(types.InlineKeyboardButton("⚡ Премиум", callback_data=f"adm_act_unlim_{target_id}"), types.InlineKeyboardButton("⨯ Снять", callback_data=f"adm_act_nounlim_{target_id}"))
    kb.add(types.InlineKeyboardButton("✉ Сообщение", callback_data=f"adm_act_msg_{target_id}"))
    kb.add(types.InlineKeyboardButton("↶ К списку", callback_data="usrpage_0"))
    return kb

def show_watchlist(uid, message_id=None):
    rows = db.fetchall("SELECT id, username FROM watchlist WHERE user_id = ? AND status = 'checking'", (uid,))
    txt = f"⚑ <b>АКТИВНЫЙ МОНИТОРИНГ ({len(rows)}/{MAX_WATCHLIST})</b>\n⏤\nАвтоматическое отслеживание доступности адресов.\n\n"
    kb = types.InlineKeyboardMarkup(row_width=1)
    if rows:
        for w_id, un in rows:
            txt += f"▪ <a href=\"https://t.me/{un}\">@{un}</a>\n"
            kb.add(types.InlineKeyboardButton(f"✕ Исключить @{un}", callback_data=f"watch_del_{w_id}"))
    else: txt += "Список отслеживания пуст.\n"
    if len(rows) < MAX_WATCHLIST: kb.add(types.InlineKeyboardButton("✛ Добавить адрес", callback_data="watch_add_new"))
    if message_id:
        try: bot.edit_message_text(txt, uid, message_id, parse_mode='HTML', reply_markup=kb, disable_web_page_preview=True)
        except: pass
    else: bot.send_message(uid, txt, parse_mode='HTML', reply_markup=kb, disable_web_page_preview=True)

def process_add_watchlist(m):
    if check_cancel(m): return
    uid, un = m.chat.id, m.text.strip().lstrip('@').lower()
    if not re.match(r'^[a-z][a-z0-9_]{4,31}$', un): bot.send_message(uid, "⨯ Некорректный формат.", parse_mode='HTML'); return
    if db.fetchone("SELECT COUNT(*) FROM watchlist WHERE user_id = ? AND status = 'checking'", (uid,))[0] >= MAX_WATCHLIST:
        bot.send_message(uid, f"⨯ Достигнут лимит ({MAX_WATCHLIST}).", parse_mode='HTML'); return
    if not db.fetchone("SELECT id FROM watchlist WHERE user_id = ? AND username = ? AND status = 'checking'", (uid, un)):
        db.execute("INSERT INTO watchlist (user_id, username, status, created_at) VALUES (?, ?, 'checking', ?)", (uid, un, now_ts()))
        bot.send_message(uid, f"✓ Адрес <b>@{un}</b> успешно добавлен в мониторинг.", parse_mode='HTML')
        show_watchlist(uid)
    else: bot.send_message(uid, "⚑ Данный идентификатор уже отслеживается.")

def process_support(m):
    if check_cancel(m): return
    uid, username = m.chat.id, m.from_user.username or "Без_ника"
    db.execute("INSERT INTO support_messages (user_id, username, text, created_at, status) VALUES (?, ?, ?, ?, 'open')", (uid, username, m.text, now_ts()))
    bot.send_message(uid, "✓ <b>Обращение отправлено.</b>", parse_mode='HTML')
    try: bot.send_message(MY_ID, f"⊛ <b>ПОДДЕРЖКА:</b>\nОт: @{username}\n{m.text}", parse_mode='HTML', reply_markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("✉ Ответить", callback_data=f"reply_ticket_{uid}")))
    except: pass

def send_support_reply(m, target_id):
    if check_cancel(m): return
    try:
        bot.send_message(target_id, f"⊛ <b>ОТВЕТ СПЕЦИАЛИСТА:</b>\n{m.text}", parse_mode='HTML', reply_markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("✉ Ответить", callback_data="reply_to_admin")))
        bot.send_message(m.chat.id, "✓ Ответ зарегистрирован.")
        db.execute("UPDATE support_messages SET status = 'closed' WHERE user_id = ?", (target_id,))
    except: bot.send_message(m.chat.id, "⨯ Ошибка отправки.")

def admin_send_msg_step(m, target_id):
    if check_cancel(m): return
    try:
        bot.send_message(target_id, f"⚑ <b>СИСТЕМНОЕ УВЕДОМЛЕНИЕ:</b>\n{m.text}", parse_mode='HTML', reply_markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("✉ Ответить", callback_data="reply_to_admin")))
        bot.send_message(m.chat.id, "✓ Отправлено.")
    except: bot.send_message(m.chat.id, "⨯ Ошибка доставки.")

# ==========================================
# ОПЛАТА 
# ==========================================
@bot.pre_checkout_query_handler(func=lambda query: True)
def checkout(pre_checkout_query):
    bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@bot.message_handler(content_types=['successful_payment'])
def got_payment(message):
    uid = message.chat.id
    payload = message.successful_payment.invoice_payload
    cur_time = now_ts()
    if payload == "prem_1d": db.execute('UPDATE users SET unlimited_until = ? WHERE id = ?', (cur_time + 86400, uid))
    elif payload == "prem_1w": db.execute('UPDATE users SET unlimited_until = ? WHERE id = ?', (cur_time + 604800, uid))
    elif payload == "prem_1m": db.execute('UPDATE users SET unlimited_until = ? WHERE id = ?', (cur_time + 2592000, uid))
    elif payload == "prem_forever": db.execute('UPDATE users SET unlimited_until = 2000000000 WHERE id = ?', (uid,))
    bot.send_message(uid, "🎉 <b>Оплата прошла успешно!</b>\n⏤\nВам выдан Премиум статус.", parse_mode='HTML')

# ==========================================
# ОБРАБОТЧИКИ ШАГОВ (NEXT_STEP) ПРОДОЛЖЕНИЕ
# ==========================================
def process_ai_eval(m):
    if check_cancel(m): return
    uid, un = m.chat.id, m.text.strip().lower()
    un = un.lstrip('@')
    if " " in un or len(un) > 32 or not re.match(r'^[a-z0-9_]+$', un):
        bot.send_message(uid, "❌ <b>Ошибка:</b> Отправьте только один юзернейм без пробелов.", parse_mode='HTML'); return
    if not has_unlimited(uid) and uid != MY_ID:
        bot.send_message(uid, "⚡ <b>ОГРАНИЧЕНИЕ ДОСТУПА</b>\nТолько для Премиум статуса.", parse_mode='HTML'); return
    spend_attempt(uid)
    msg_wait = bot.send_message(uid, "<i>▪ Нейросеть генерирует развернутую оценку...</i>", parse_mode='HTML')
    threading.Thread(target=animated_ai_evaluation, args=(uid, msg_wait.message_id, un, f"⟡ <b>ЭКСПЕРТНАЯ ИИ-ОЦЕНКА @{un}:</b>"), daemon=True).start()

def check_handler(m):
    if check_cancel(m): return
    uid, un = m.chat.id, m.text.strip().lstrip('@').lower()
    spend_attempt(uid)
    msg_wait = bot.send_message(uid, "◴ Соединение...", parse_mode='HTML')
    av, info = check_username_web(un)
    if av is True: bot.edit_message_text(f"✓ <b>@{un} ДОСТУПЕН</b>", uid, msg_wait.message_id, parse_mode='HTML')
    elif av is False: bot.edit_message_text(f"⨯ <b>@{un} ЗАНЯТ</b>\nСтатус: {info}", uid, msg_wait.message_id, parse_mode='HTML')
    else: bot.edit_message_text(f"⚑ Ошибка: {info}", uid, msg_wait.message_id, parse_mode='HTML')

def search_by_mask_thread(uid: int, mask: str, count: int, msg_id: int):
    try:
        mask = mask.lower().strip()
        spend_attempt(uid)
        checked_gen, generated = set(), []
        while len(generated) < count and len(checked_gen) < count * 5:
            un = generate_from_mask(mask)
            checked_gen.add(un)
            if 5 <= len(un) <= 32 and un not in generated: generated.append(un)
        if not generated:
            try: bot.edit_message_text("⨯ Не удалось сгенерировать ники.", uid, msg_id, parse_mode='HTML')
            except: pass
            return

        total_checks = len(generated)
        results, checked, error_count, last_edit_time = [], 0, 0, time.time()

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            future_to_user = {executor.submit(check_username_web, u): u for u in generated}
            for future in concurrent.futures.as_completed(future_to_user):
                u = future_to_user[future]
                checked += 1
                try:
                    av, info = future.result()
                    results.append((u, av, info))
                except:
                    results.append((u, None, "Сбой"))
                if time.time() - last_edit_time >= 0.8:
                    try: bot.edit_message_text(f"⎈ <b>СКАНИРОВАНИЕ ПО МАСКЕ...</b>\n⏤\n[{get_progress_bar(checked, total_checks)}] {checked}/{total_checks}", uid, msg_id, parse_mode='HTML')
                    except: pass
                    last_edit_time = time.time()

        free_nicks = [r[0] for r in results if r[1] is True]
        busy_count = len([r for r in results if r[1] is False])
        msg_base = f"⎈ <b>ОТЧЕТ ПО МАСКЕ: {mask}</b>\n⏤\n[{get_progress_bar(total_checks, total_checks)}] {total_checks}/{total_checks}\n\n✧ Доступно к регистрации: <b>{len(free_nicks)}</b>\n⨯ Занято: <b>{busy_count}</b>\n\n"
        
        if free_nicks:
            msg_base += "✓ <b>ДОСТУПНЫЕ ИДЕНТИФИКАТОРЫ:</b>\n\n"
            for nick in free_nicks[:15]: msg_base += f"▪ <a href=\"https://t.me/{nick}\">@{nick}</a> — ~{get_fast_price_only(nick)}\n"
            if len(free_nicks) > 15: msg_base += f"<i>...скрыто {len(free_nicks)-15} результатов.</i>\n"
        else: msg_base += "⨯ Подходящие варианты не найдены.\n"
            
        msg_base += f"\nОстаток запросов: <b>{get_attempts(uid)}</b>"
        try: bot.edit_message_text(msg_base[:4000], uid, msg_id, parse_mode='HTML', disable_web_page_preview=True)
        except: pass
        if free_nicks: threading.Thread(target=animated_ai_evaluation, args=(uid, msg_id, free_nicks[0], msg_base), daemon=True).start()
    except Exception as e:
        restore_attempt(uid)
        try: bot.edit_message_text(f"⨯ <b>СИСТЕМНЫЙ СБОЙ</b>\n⏤\nПроизошла внутренняя ошибка.", uid, msg_id, parse_mode='HTML')
        except: pass

def mask_handler(m):
    if check_cancel(m): return
    uid, parts = m.chat.id, m.text.strip().rsplit(' ', 1)
    if len(parts) != 2: bot.send_message(uid, "⨯ Ошибка. Пример: test? 20"); return
    try: count = int(parts[1])
    except: bot.send_message(uid, "⨯ Параметр лимита должен быть числом."); return
    if count < 1 or count > 50: bot.send_message(uid, "⚑ Диапазон: 1-50."); return
    msg = bot.send_message(uid, f"⎈ <b>СКАНИРОВАНИЕ...</b>\n[▱▱▱▱▱▱▱▱▱▱] 0/{count}", parse_mode='HTML')
    threading.Thread(target=search_by_mask_thread, args=(uid, parts[0], count, msg.message_id), daemon=True).start()

def process_promocode(m):
    if check_cancel(m): return
    uid, code = m.chat.id, m.text.strip().upper()
    promo_data = db.fetchone("SELECT amount, max_activations, activated FROM promocodes WHERE code = ?", (code,))
    if not promo_data: bot.send_message(uid, "⨯ Промокод недействителен.", parse_mode='HTML'); return
    if promo_data[2] >= promo_data[1]: bot.send_message(uid, "⨯ Лимит активаций исчерпан.", parse_mode='HTML'); return
    db.execute("UPDATE promocodes SET activated = activated + 1 WHERE code = ?", (code,))
    db.execute("UPDATE users SET attempts = attempts + ? WHERE id = ?", (promo_data[0], uid))
    bot.send_message(uid, f"✓ <b>Активировано!</b>\nНачислено <b>{promo_data[0]}</b> запросов.", parse_mode='HTML')

def promo_step1(m):
    if check_cancel(m): return
    try:
        ADMIN_STATES[m.chat.id] = {'amount': int(m.text)}
        bot.register_next_step_handler(bot.send_message(m.chat.id, "Количество активаций:"), promo_step2)
    except: bot.send_message(m.chat.id, "⨯ Ошибка: требуется числовое значение.")

def promo_step2(m):
    if check_cancel(m): return
    try:
        ADMIN_STATES[m.chat.id]['activations'] = int(m.text)
        bot.register_next_step_handler(bot.send_message(m.chat.id, "Идентификатор кода (0 для автогенерации):"), promo_step3)
    except: bot.send_message(m.chat.id, "⨯ Ошибка: требуется числовое значение.")

def promo_step3(m):
    if check_cancel(m): return
    name = m.text.strip().upper()
    if name == '0': name = "SYS" + str(random.randint(1000, 9999))
    db.execute('INSERT INTO promocodes (code, amount, max_activations) VALUES (?, ?, ?)', (name, ADMIN_STATES[m.chat.id]['amount'], ADMIN_STATES[m.chat.id]['activations']))
    bot.send_message(m.chat.id, f"✓ Код сгенерирован: <code>{name}</code>", parse_mode='HTML')

def broadcast_handler(m):
    if check_cancel(m): return
    users, sent = db.fetchall('SELECT id FROM users'), 0
    for (u_id,) in users:
        try: bot.send_message(u_id, f"⚑ {m.text}", parse_mode='HTML'); sent += 1; time.sleep(0.05)
        except: pass
    bot.send_message(m.chat.id, f"✓ Доставлено {sent} пользователям.")

# ==========================================
# ИНЛАЙН КНОПКИ
# ==========================================
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    uid, data = call.message.chat.id, call.data
    try: bot.answer_callback_query(call.id)
    except: pass
    
    if data.startswith("set_len_") or data == "set_num_toggle":
        s = get_user_settings(uid)
        if data == "set_len_5":
            if has_unlimited(uid) or uid == MY_ID: s['min_len'], s['max_len'] = 5, 5
            else: bot.answer_callback_query(call.id, "⚡ Эта настройка доступна только с Премиумом!", show_alert=True); return
        elif data == "set_len_6": s['min_len'], s['max_len'] = 6, 6
        elif data == "set_len_8_10": s['min_len'], s['max_len'] = 8, 10
        elif data == "set_num_toggle": s['use_nums'] = not s['use_nums']
        save_user_settings(uid, s)
        bot.edit_message_reply_markup(uid, call.message.message_id, reply_markup=settings_markup(uid))
    elif data.startswith("fav_add_"):
        nicks = json.loads((db.fetchone('SELECT favorite_nicks FROM users WHERE id = ?', (uid,)) or ['[]'])[0])
        nick = data.replace("fav_add_", "")
        if nick not in nicks:
            nicks.append(nick); db.execute("UPDATE users SET favorite_nicks = ? WHERE id = ?", (json.dumps(nicks), uid))
            bot.answer_callback_query(call.id, f"Ник @{nick} сохранен!")
        else: bot.answer_callback_query(call.id, f"Ник @{nick} уже сохранен!")
    elif data.startswith("fav_del_"):
        nicks = json.loads((db.fetchone('SELECT favorite_nicks FROM users WHERE id = ?', (uid,)) or ['[]'])[0])
        nick = data.replace("fav_del_", "")
        if nick in nicks:
            nicks.remove(nick); db.execute("UPDATE users SET favorite_nicks = ? WHERE id = ?", (json.dumps(nicks), uid))
            try: bot.delete_message(uid, call.message.message_id)
            except: pass
    elif data.startswith("watch_del_"):
        db.execute("DELETE FROM watchlist WHERE id = ? AND user_id = ?", (int(data.replace("watch_del_", "")), uid))
        show_watchlist(uid, call.message.message_id)
    elif data == "watch_add_new":
        bot.register_next_step_handler(bot.send_message(uid, "✎ Укажите идентификатор (без @):", parse_mode='HTML'), process_add_watchlist)
    elif data == "reply_to_admin":
        bot.register_next_step_handler(bot.send_message(uid, "✎ Введите ответ:", parse_mode='HTML'), process_support)
    elif data.startswith("reply_ticket_"):
        target_id = int(data.split("_")[2])
        bot.register_next_step_handler(bot.send_message(uid, f"✎ Сообщение для ID {target_id}:"), lambda m: send_support_reply(m, target_id))
    elif data.startswith("buy_prem_"):
        prices = {"buy_prem_1d": {"title": "1 День", "price": 10}, "buy_prem_1w": {"title": "1 Неделя", "price": 20}, "buy_prem_1m": {"title": "1 Месяц", "price": 25}, "buy_prem_forever": {"title": "Навсегда", "price": 55}}
        if data in prices:
            try: bot.send_invoice(uid, title=f"Премиум: {prices[data]['title']}", description="Расширенные функции бота", invoice_payload=data, provider_token="", currency="XTR", prices=[types.LabeledPrice("Доступ", prices[data]["price"])])
            except: pass
    elif data.startswith("usrpage_"):
        if uid != MY_ID: return
        page = int(data.split("_")[1])
        kb, total = get_users_page_kb(page)
        try: bot.edit_message_text(f"⚇ <b>РЕЕСТР ПОЛЬЗОВАТЕЛЕЙ ({total})</b>", uid, call.message.message_id, reply_markup=kb, parse_mode='HTML')
        except: pass
    elif data.startswith("adm_act_") or data.startswith("adm_user_"):
        if uid != MY_ID: return
        if data.startswith("adm_act_"):
            parts = data.split("_")
            action, target_id = parts[2], int(parts[3])
            if action == "ban": db.execute("UPDATE users SET banned_until = 2000000000 WHERE id = ?", (target_id,))
            elif action == "unban": db.execute("UPDATE users SET banned_until = 0 WHERE id = ?", (target_id,))
            elif action == "add10": db.execute("UPDATE users SET attempts = attempts + 10 WHERE id = ?", (target_id,))
            elif action == "add50": db.execute("UPDATE users SET attempts = attempts + 50 WHERE id = ?", (target_id,))
            elif action == "unlim": db.execute("UPDATE users SET unlimited_until = 2000000000 WHERE id = ?", (target_id,))
            elif action == "nounlim": db.execute("UPDATE users SET unlimited_until = 0 WHERE id = ?", (target_id,))
            elif action == "msg":
                bot.register_next_step_handler(bot.send_message(uid, f"✎ Сообщение для ID {target_id}:", parse_mode='HTML'), lambda m: admin_send_msg_step(m, target_id))
                return
        else: target_id = int(data.split("_")[2])
            
        u = db.fetchone('SELECT username, attempts, total_searches, banned_until, unlimited_until FROM users WHERE id = ?', (target_id,))
        if u:
            status = "⨯ ЗАБЛОКИРОВАН" if u[3] > now_ts() else "✓ АКТИВЕН"
            unlim_stat = "✧ ПОСТОЯННЫЙ" if u[4] > 2000000000 - 10000 else ("ϟ ВРЕМЕННЫЙ" if u[4] > now_ts() else "⨯ ОТСУТСТВУЕТ")
            text = f"⌂ <b>ПРОФИЛЬ</b>\n⏤\nID: <code>{target_id}</code>\nЮзернейм: @{u[0]}\nСтатус: {status}\nЗапросов: {u[1]}\nПоисков: {u[2]}\nПремиум: {unlim_stat}"
            try: bot.edit_message_text(text, uid, call.message.message_id, reply_markup=get_user_control_kb(target_id), parse_mode='HTML')
            except: pass

# ==========================================
# ГЛАВНЫЙ ОБРАБОТЧИК 
# ==========================================
@bot.message_handler(func=lambda m: True)
def handle_all(m):
    uid, text = m.chat.id, (m.text or "").strip()
    
    if text.startswith('/start'):
        parts = text.split()
        ref_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        if ref_id == uid: ref_id = 0
        db.execute("INSERT OR IGNORE INTO users (id, username, attempts, reg_date, last_daily_reward, referrer_id) VALUES (?, ?, ?, ?, ?, ?)", (uid, m.from_user.username or "Без_ника", FREE_ATTEMPTS, now_ts(), now_ts(), ref_id))
        bot.send_message(uid, "Добро пожаловать в NameHunt. Выберите действие.", reply_markup=main_markup(uid), parse_mode='HTML')
        return
        
    db.execute("INSERT OR IGNORE INTO users (id, username, attempts, reg_date, last_daily_reward) VALUES (?, ?, ?, ?, ?)", (uid, m.from_user.username or "Без_ника", FREE_ATTEMPTS, now_ts(), now_ts()))
    user_data = db.fetchone('SELECT banned_until, last_daily_reward FROM users WHERE id = ?', (uid,))
    if uid != MY_ID and user_data and user_data[0] > now_ts(): return
    
    if user_data and now_ts() - user_data[1] >= 86400:
        db.execute('UPDATE users SET attempts = attempts + 1, last_daily_reward = ? WHERE id = ?', (now_ts(), uid))
        try: bot.send_message(uid, "🎁 <b>Ежедневный бонус!</b>\nВам начислен +1 бесплатный запрос.", parse_mode='HTML')
        except: pass

    # ТАЙНЫЕ КОМАНДЫ АДМИНА
    if text == "🎬 Визуал для TikTok" and uid == MY_ID:
        bot.register_next_step_handler(bot.send_message(uid, "🎬 <b>Режим визуала</b>\nНапиши юзернейм или 'выкл':", parse_mode='HTML'), setup_fake_nick)
        return
        
    elif text == "📢 Авто-Реклама" and uid == MY_ID:
        ad = db.fetchone("SELECT text, interval_minutes FROM auto_ad WHERE id = 1")
        status = f"Активна (каждые {ad[1]} мин)\nТекст: {ad[0]}" if ad and ad[0] and ad[1] > 0 else "Выключена"
        bot.register_next_step_handler(bot.send_message(uid, f"📢 <b>АВТО-РЕКЛАМА</b>\nТекущая: {status}\n\nВведите новый текст рекламы (или 'выкл'):", parse_mode='HTML'), setup_ad_text)
        return

    # МЕНЮ 1 УРОВНЯ
    if text == "⌕ Поиск": 
        bot.send_message(uid, "⌕ <b>ПОИСКОВАЯ СИСТЕМА</b>\n⏤\nВыберите нужный инструмент ниже:", reply_markup=search_markup(), parse_mode='HTML')
    
    # МЕНЮ 2 УРОВНЯ (ВНУТРИ ПОИСКА)
    elif text == "⚄ Случайные ники":
        if uid == MY_ID and FAKE_VIDEO_MODE.get(uid, {}).get('active'):
            clicks_left = FAKE_VIDEO_MODE[uid]['clicks_left']
            msg_wait = bot.send_message(uid, "⎈ Поиск...", parse_mode='HTML')
            def run_fake():
                time.sleep(1.0)
                if clicks_left > 0:
                    free_nick, is_premium = generate_smart_nick({'min_len': 7, 'max_len': 10, 'use_nums': True}), False
                    FAKE_VIDEO_MODE[uid]['clicks_left'] -= 1
                else:
                    free_nick, is_premium = FAKE_VIDEO_MODE[uid]['target_nick'], True
                    FAKE_VIDEO_MODE[uid]['active'] = False
                base_text = f"⟡ <b>НАЙДЕН СВОБОДНЫЙ ИДЕНТИФИКАТОР</b>\n⏤\n▪ <a href=\"https://t.me/{free_nick}\">@{free_nick}</a> — <code>@{free_nick}</code>\n\nОстаток запросов: <b>{get_attempts(uid)}</b>"
                try: bot.edit_message_text(base_text, uid, msg_wait.message_id, parse_mode='HTML', disable_web_page_preview=True)
                except: pass
                fake_animated_eval(uid, msg_wait.message_id, free_nick, base_text, is_premium)
            threading.Thread(target=run_fake, daemon=True).start()
            return
            
        if not can_search(uid): 
            bot.send_message(uid, "⨯ Закончились запросы. Подождите до завтра (дадут +1) или купите Премиум.", parse_mode='HTML')
            return
        
        spend_attempt(uid)
        settings = get_user_settings(uid)
        msg_wait = bot.send_message(uid, "⎈ Ускоренный поиск...", parse_mode='HTML')
        
        def safe_random_search():
            free_nick = None
            rate_limited = False
            max_batches = 10 # До 100 проверок за одно нажатие кнопки!
            
            for attempt in range(max_batches):
                # Обновляем текст, чтобы юзер видел, что бот реально ищет и перебирает
                if attempt > 0:
                    try: bot.edit_message_text(f"⎈ Углубленный поиск... (шаг {attempt+1}/{max_batches})", uid, msg_wait.message_id, parse_mode='HTML')
                    except: pass

                generated = [generate_smart_nick(settings) for _ in range(10)]
                
                with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                    future_to_un = {executor.submit(check_username_web, un): un for un in generated}
                    for future in concurrent.futures.as_completed(future_to_un):
                        if free_nick or rate_limited: 
                            break # Если уже нашли, прерываем цикл проверки
                        un = future_to_un[future]
                        try:
                            av, info = future.result()
                            if av is True: 
                                free_nick = un
                            elif av is None and info == "LIMIT": 
                                rate_limited = True
                        except: pass
                
                if free_nick or rate_limited:
                    break # Выходим из глобального цикла перебора, если нашли ник
            
            if rate_limited and not free_nick:
                restore_attempt(uid)
                try: bot.edit_message_text("⚠ <b>Слишком высокая скорость.</b>\nПодождите пару секунд.", uid, msg_wait.message_id, parse_mode='HTML')
                except: pass
                return
                        
            if free_nick:
                base_text = f"⟡ <b>НАЙДЕН СВОБОДНЫЙ ИДЕНТИФИКАТОР</b>\n⏤\n▪ <a href=\"https://t.me/{free_nick}\">@{free_nick}</a> — <code>@{free_nick}</code>\n\nОстаток запросов: <b>{get_attempts(uid)}</b>"
                try: 
                    bot.edit_message_text(base_text, uid, msg_wait.message_id, parse_mode='HTML', disable_web_page_preview=True)
                    threading.Thread(target=animated_ai_evaluation, args=(uid, msg_wait.message_id, free_nick, base_text), daemon=True).start()
                except: pass
            else:
                restore_attempt(uid)
                try: bot.edit_message_text("⨯ <b>Свободных не найдено.</b> Слишком редкие настройки (например, только 5 букв). Попробуйте еще раз.", uid, msg_wait.message_id, parse_mode='HTML')
                except: pass

        threading.Thread(target=safe_random_search, daemon=True).start()

    elif text == "⚙ Настройки":
        bot.send_message(uid, "⚙ <b>НАСТРОЙКИ ГЕНЕРАЦИИ</b>", parse_mode='HTML', reply_markup=settings_markup(uid))
    elif text == "🤖 Оценка юзеров":
        if not has_unlimited(uid) and uid != MY_ID:
            bot.send_message(uid, "⚡ <b>ОГРАНИЧЕНИЕ ДОСТУПА</b>\nДоступно только с Премиумом.", parse_mode='HTML')
            return
        bot.register_next_step_handler(bot.send_message(uid, "✎ <b>Введите юзернейм (без @):</b>", parse_mode='HTML'), process_ai_eval)
    elif text == "⎈ Поиск по маске":
        if not can_search(uid): bot.send_message(uid, "⨯ Закончились запросы. Купите Премиум.", parse_mode='HTML'); return
        
        help_text = (
            "⎈ <b>ПОИСК ПО ПАТТЕРНУ</b>\n"
            "Введите маску и количество проверок (через пробел).\n\n"
            "<b>Доступные символы для маски:</b>\n"
            "<code>?</code> — любая буква (a-z)\n"
            "<code>#</code> — любая цифра (0-9)\n"
            "<code>*</code> — буква или цифра\n"
            "<code>@</code> — гласная буква\n"
            "<code>$</code> — согласная буква\n\n"
            "<i>Пример использования:</i> <code>test?* 20</code>"
        )
        bot.register_next_step_handler(bot.send_message(uid, help_text, parse_mode='HTML'), mask_handler)
        
    elif text == "⌕ Проверить юзернейм":
        bot.register_next_step_handler(bot.send_message(uid, "✎ <b>Введите идентификатор:</b>", parse_mode='HTML'), check_handler)
    elif text == "★ Избранное":
        nicks = json.loads((db.fetchone('SELECT favorite_nicks FROM users WHERE id = ?', (uid,)) or ['[]'])[0])
        if not nicks: bot.send_message(uid, "★ <b>Реестр пуст.</b>", parse_mode='HTML')
        else:
            kb = types.InlineKeyboardMarkup()
            for nick in nicks: kb.add(types.InlineKeyboardButton(f"✕ Удалить @{nick}", callback_data=f"fav_del_{nick}"))
            bot.send_message(uid, "★ <b>СОХРАНЕННЫЕ АДРЕСА:</b>", parse_mode='HTML', reply_markup=kb)

    # ОСТАЛЬНЫЕ КНОПКИ
    elif text == "🔗 Рефералы":
        refs_count = db.fetchone("SELECT refs_count FROM users WHERE id = ?", (uid,))[0] or 0
        bot.send_message(uid, f"🔗 <b>ПАРТНЕРСКАЯ ПРОГРАММА</b>\n1. Дайте ссылку другу.\n2. Друг делает 1 поиск.\n3. Вы <b>получаете +20 запросов</b>!\nПриглашено: <b>{refs_count}</b>\nСсылка: <code>https://t.me/{bot.get_me().username}?start={uid}</code>", parse_mode='HTML')
    elif text == "⚑ Мониторинг":
        if not has_unlimited(uid) and uid != MY_ID:
            bot.send_message(uid, "⊘ <b>ОГРАНИЧЕНИЕ ДОСТУПА</b>\nТребуется статус «⚡ Премиум».", parse_mode='HTML')
            return
        show_watchlist(uid)
    elif text == "♕ Рейтинг":
        rows = db.fetchall("SELECT username, rating_points FROM users ORDER BY rating_points DESC LIMIT 10")
        msg_text = "♕ <b>ГЛОБАЛЬНЫЙ РЕЙТИНГ</b>\n⏤\n"
        for i, (un, pts) in enumerate(rows): msg_text += f"{i+1}. <code>@{un}</code> — <b>{pts} ед.</b>\n"
        bot.send_message(uid, msg_text, parse_mode='HTML')
    elif text == "⚡ Премиум":
        kb = types.InlineKeyboardMarkup(row_width=1)
        kb.add(types.InlineKeyboardButton("▤ 1 День (10 ★)", callback_data="buy_prem_1d"), types.InlineKeyboardButton("▤ 1 Неделя (20 ★)", callback_data="buy_prem_1w"), types.InlineKeyboardButton("▤ 1 Месяц (25 ★)", callback_data="buy_prem_1m"), types.InlineKeyboardButton("✧ Навсегда (55 ★)", callback_data="buy_prem_forever"))
        bot.send_message(uid, "⚡ <b>ПОВЫШЕНИЕ СТАТУСА (ПРЕМИУМ)</b>", parse_mode='HTML', reply_markup=kb)
    elif text == "▤ Промокод":
        bot.register_next_step_handler(bot.send_message(uid, "✎ <b>ВВОД ПРОМОКОДА:</b>", parse_mode='HTML'), process_promocode)
    elif text == "⊛ Поддержка":
        bot.register_next_step_handler(bot.send_message(uid, "✎ <b>Опишите обращение:</b>", parse_mode='HTML'), process_support)
    elif text == "⌂ Профиль":
        u_data = db.fetchone('SELECT unlimited_until FROM users WHERE id = ?', (uid,))
        unlim_text = "Постоянный ✧" if u_data[0] > 2000000000 - 10000 else (f"До {fmt_time(u_data[0])} ✓" if u_data[0] > now_ts() else "Отсутствует ⨯")
        bot.send_message(uid, f"⌂ <b>ДАННЫЕ ПРОФИЛЯ</b>\nID: <code>{uid}</code>\nЗапросов: <b>{get_attempts(uid)}</b>\nПремиум: <b>{unlim_text}</b>", parse_mode='HTML')
    elif text == "ℹ Инструкция": 
        bot.send_message(uid, "ℹ <b>РУКОВОДСТВО ПОЛЬЗОВАТЕЛЯ</b>\n⁃ Нажимайте «⌕ Поиск» для перехода к инструментам.\n⁃ Кнопка «⚄ Случайные ники» начнет генерацию.", parse_mode='HTML')
    elif text == "⚙ Админ" and uid == MY_ID: 
        bot.send_message(uid, "⚙ <b>ПАНЕЛЬ АДМИНИСТРАТОРА</b>", reply_markup=admin_markup(), parse_mode='HTML')
    elif text == "⚇ База" and uid == MY_ID:
        kb, total = get_users_page_kb(0)
        bot.send_message(uid, f"⚇ <b>РЕЕСТР ПОЛЬЗОВАТЕЛЕЙ ({total})</b>", reply_markup=kb, parse_mode='HTML')
    elif text == "✉ Тикеты" and uid == MY_ID:
        tickets = db.fetchall("SELECT id, user_id, username, text FROM support_messages WHERE status = 'open' LIMIT 5")
        if not tickets: bot.send_message(uid, "Активные запросы отсутствуют."); return
        for t_id, u_id, un, txt in tickets:
            kb = types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("✉ Ответить", callback_data=f"reply_ticket_{u_id}"))
            bot.send_message(uid, f"⊛ <b>Обращение от @{un} ({u_id})</b>\n{txt}", parse_mode='HTML', reply_markup=kb)
    elif text == "▤ Создать код" and uid == MY_ID:
        bot.register_next_step_handler(bot.send_message(uid, "Количество запросов для кода:", parse_mode='HTML'), promo_step1)
    elif text == "⚑ Рассылка" and uid == MY_ID:
        bot.register_next_step_handler(bot.send_message(uid, "Текст рассылки:", parse_mode='HTML'), broadcast_handler)
    elif text == "↶ Назад": 
        bot.send_message(uid, "Главное меню", reply_markup=main_markup(uid))
    else:
        bot.send_message(uid, "Пожалуйста, используйте кнопки.", reply_markup=main_markup(uid))

def watchlist_monitor_loop():
    while True:
        try:
            rows = db.fetchall("SELECT id, user_id, username FROM watchlist WHERE status = 'checking'")
            if rows:
                for w_id, u_id, username in rows:
                    av, info = check_username_web(username)
                    if av is True:
                        db.execute("UPDATE watchlist SET status = 'free', last_check = ? WHERE id = ?", (now_ts(), w_id))
                        try:
                            kb = types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("⎘ Занять адрес", url=f"https://t.me/{username}"))
                            bot.send_message(u_id, f"⚑ <b>МОНИТОРИНГ | СТАТУС ОБНОВЛЕН</b>\n⏤\nАдрес <a href=\"https://t.me/{username}\">@{username}</a> свободен.", parse_mode='HTML', reply_markup=kb)
                        except: pass
                    else: db.execute("UPDATE watchlist SET last_check = ? WHERE id = ?", (now_ts(), w_id))
                    time.sleep(1) 
        except: pass
        time.sleep(60)

def main():
    print("=" * 50)
    print("  TELEGRAM FINDER SYSTEM RUNNING")
    print("=" * 50)
    
    threading.Thread(target=watchlist_monitor_loop, daemon=True).start()
    threading.Thread(target=auto_ad_loop, daemon=True).start()
    
    # Запускаем основной цикл бота, убраны все вещи, которые ломали хостинги
    while True:
        try:
            logger.info("Установка соединения с Telegram API...")
            bot.infinity_polling(timeout=90, skip_pending=True, allowed_updates=["message", "callback_query", "pre_checkout_query"])
        except Exception as e:
            logger.error(f"Сбой: {e}. Переподключение...")
            time.sleep(5)

if __name__ == '__main__':
    main()
