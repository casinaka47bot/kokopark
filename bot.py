"""Бот Casinaka 47: пять игр на виртуальные фишки, облики и чаевые в Telegram Stars.

Переменные окружения:
  BOT_TOKEN  токен от @BotFather (обязательно)
  ADMIN_ID   твой числовой Telegram ID, чтобы получать уведомления (команда /id)
  PUBLIC_URL адрес сервера; на Render подставляется сам
  PORT       порт; на Render подставляется сам
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import ClientSession, ClientTimeout, web

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("kokopark")

TOKEN = os.environ["BOT_TOKEN"].strip()
ADMIN = int(os.environ.get("ADMIN_ID") or 0)
URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
PORT = int(os.environ.get("PORT") or 8080)
API = os.environ.get("TG_API", "https://api.telegram.org") + f"/bot{TOKEN}/"
SECRET = hashlib.sha256(("hook" + TOKEN).encode()).hexdigest()
PAGE = Path(__file__).with_name("index.html")

# Товары: цена в звёздах, название, описание. Цены должны совпадать с index.html.
ITEMS = {
    "cowboy": (25, "Скин «Дюна»", "Скин для Casinaka 47, навсегда. На шансы не влияет"),
    "astro": (40, "Скин «Северное сияние»", "Скин для Casinaka 47, навсегда. На шансы не влияет"),
    "king": (60, "Скин «Жар-птица»", "Скин для Casinaka 47, навсегда. На шансы не влияет"),
    "neon": (100, "Скин «Неоновый квартал»", "Скин для Casinaka 47, навсегда. На шансы не влияет"),
    "magma": (150, "Скин «Магма»", "Скин для Casinaka 47, навсегда. На шансы не влияет"),
    "void": (250, "Скин «Затмение»", "Скин для Casinaka 47, навсегда. На шансы не влияет"),
    "titan": (75, "Кейс «Титан»", "Случайный скин или нож без повторов. Шансы: розовый 70%, красный 25%, нож 5%"),
    "legend": (150, "Кейс «Легенда»", "Случайный красный скин или нож без повторов. Шансы: красный 75%, нож 25%"),
    "tip10": (10, "Чаевые автору", "Спасибо за поддержку игры!"),
    "tip50": (50, "Чаевые автору", "Спасибо за поддержку игры!"),
    "tip200": (200, "Чаевые автору", "Спасибо за поддержку игры!"),
}

# Состав кейсов за звёзды: предмет, название, вес. Должно совпадать с CASES в index.html.
CASES = {
    "titan": [
        ("pistol_holo", "Пистолет «Голограмма»", 70 / 3), ("smg_holo", "ПП «Голограмма»", 70 / 3),
        ("sniper_neon", "Снайперка «Неоновый квартал»", 70 / 3),
        ("rifle_gold", "Винтовка «Золото»", 12.5), ("sniper_holo", "Снайперка «Голограмма»", 12.5),
        ("claw_magma", "Коготь «Магма»", 5),
    ],
    "legend": [
        ("sniper_gold", "Снайперка «Золото»", 25), ("pistol_gold", "Пистолет «Золото»", 25), ("smg_magma", "ПП «Магма»", 25),
        ("knife_gold", "Нож «Золото»", 6.25), ("claw_void", "Коготь «Затмение»", 6.25),
        ("fly_holo", "Бабочка «Голограмма»", 6.25), ("knife_holo", "Нож «Голограмма»", 6.25),
    ],
}

TERMS = (
    "Условия\n\n"
    "• Только для 18+. Игра идёт на виртуальные фишки.\n"
    "• Фишки бесплатные: их нельзя купить, продать, вывести или обменять на деньги и подарки.\n"
    "• За звёзды продаются только скины, они остаются навсегда и не влияют на шансы. Продать, передать или обменять их нельзя.\n"
    "• Кейсы за звёзды дают случайный предмет без повторов, шансы показаны в игре до покупки. Фишками и деньгами предметы не обмениваются.\n"
    "• Чаевые добровольные и ничего не открывают в игре.\n"
    "• Если покупка не пришла или куплена по ошибке, напиши: /paysupport и опиши проблему.\n"
    "• За покупки отвечает автор бота. Поддержка Telegram с ними не поможет."
)

# Данные в памяти. Покупки после перезапуска восстанавливаются из истории звёзд Telegram,
# рекорды возвращаются, когда игрок снова открывает игру.
owned: dict[int, set] = {}
players: dict[int, dict] = {}
paid_ids: set = set()
dropped: dict[int, set] = {}  # всё, что выпадало из кейсов за звёзды, даже если платёж потом вернули
state = {"username": "", "restored": False, "stars": 0}
http: ClientSession
restore_lock = asyncio.Lock()


async def tg(method, **params):
    async with http.post(API + method, json=params) as r:
        data = await r.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description')}")
    return data["result"]


async def say(chat, text, **kw):
    try:
        await tg("sendMessage", chat_id=chat, text=text, **kw)
        return True
    except Exception as e:
        log.warning("не отправлено: %s", e)
        return False


def parse_payload(payload):
    item, _, uid = (payload or "").partition(":")
    return (item, int(uid)) if item in ITEMS and uid.isdigit() else (None, 0)


def pool_of(case, uid):
    return [x for x in CASES[case] if x[0] not in dropped.get(uid, ())]


def roll(case, uid, tid):
    """Выбирает предмет по номеру платежа: после перезапуска получится тот же самый."""
    pool = pool_of(case, uid)
    if not pool:
        return None
    x = int.from_bytes(hashlib.sha256(("case" + tid).encode()).digest()[:8], "big") / 2**64 * sum(p[2] for p in pool)
    for p in pool:
        x -= p[2]
        if x < 0:
            break
    dropped.setdefault(uid, set()).add(p[0])
    return p


async def restore():
    """Собирает покупки заново из истории звёзд бота."""
    async with restore_lock:
        if state["restored"]:
            return
        paid, refunded, offset = {}, set(), 0
        while True:
            part = (await tg("getStarTransactions", offset=offset, limit=100))["transactions"]
            for t in part:
                if "source" in t:
                    item, uid = parse_payload(t["source"].get("invoice_payload"))
                    if item:
                        paid[t["id"]] = (item, uid, t["amount"])
                elif t.get("receiver", {}).get("type") == "user":
                    refunded.add(t["id"])
            if len(part) < 100:
                break
            offset += 100
        for tid, (item, uid, amount) in paid.items():
            if tid in paid_ids:
                continue
            got = roll(item, uid, tid) if item in CASES else None
            if tid in refunded:
                continue
            paid_ids.add(tid)
            state["stars"] += amount
            if item in CASES:
                if got:
                    owned.setdefault(uid, set()).add(got[0])
            elif not item.startswith("tip"):
                owned.setdefault(uid, set()).add(item)
        state["restored"] = True
        log.info("восстановлено покупок: %s", len(paid_ids))


def check_user(init_data):
    """Проверяет подпись Telegram и возвращает игрока."""
    try:
        data = dict(parse_qsl(init_data, strict_parsing=True))
        got = data.pop("hash")
        text = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        good = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, got) or time.time() - int(data["auth_date"]) > 86400:
            raise ValueError
        return json.loads(data["user"])
    except Exception:
        raise web.HTTPForbidden()


async def body_and_user(request):
    try:
        body = await request.json()
        init = str(body.get("initData", ""))
    except Exception:
        raise web.HTTPBadRequest()
    return body, check_user(init)


async def ensure_restored():
    if not state["restored"]:
        try:
            await restore()
        except Exception as e:
            log.warning("история звёзд недоступна: %s", e)
            raise web.HTTPServiceUnavailable()


async def page(_):
    return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})


async def api_me(request):
    body, user = await body_and_user(request)
    await ensure_restored()
    uid = user["id"]
    best = body.get("best")
    best = best if isinstance(best, int) and 0 <= best <= 100_000_000 else 0
    p = players.setdefault(uid, {"best": 0})
    p["name"] = str(user.get("first_name") or "Игрок")[:24]
    p["best"] = max(p["best"], best)
    top = sorted((x for x in players.items() if x[1]["best"]), key=lambda x: -x[1]["best"])[:20]
    return web.json_response({
        "owned": sorted(owned.get(uid, ())),
        "best": p["best"],
        "bot": state["username"],
        "top": [{"name": v["name"], "best": v["best"], "me": k == uid} for k, v in top],
    })


async def api_buy(request):
    body, user = await body_and_user(request)
    await ensure_restored()
    item = body.get("item")
    if not isinstance(item, str) or item not in ITEMS:
        raise web.HTTPBadRequest()
    if item in owned.get(user["id"], ()) or (item in CASES and not pool_of(item, user["id"])):
        raise web.HTTPConflict()
    price, title, text = ITEMS[item]
    link = await tg(
        "createInvoiceLink", title=title, description=text, payload=f"{item}:{user['id']}",
        provider_token="", currency="XTR", prices=[{"label": title, "amount": price}],
    )
    return web.json_response({"link": link})


async def on_checkout(q):
    item, uid = parse_payload(q["invoice_payload"])
    error = None
    if not item or uid != q["from"]["id"] or q["total_amount"] != ITEMS[item][0]:
        error = "Счёт устарел. Открой магазин в игре ещё раз."
    elif item in owned.get(uid, ()):
        error = "Это уже куплено."
    elif item in CASES and not pool_of(item, uid):
        error = "Ты уже собрал всё из этого кейса."
    if error:
        await tg("answerPreCheckoutQuery", pre_checkout_query_id=q["id"], ok=False, error_message=error)
    else:
        await tg("answerPreCheckoutQuery", pre_checkout_query_id=q["id"], ok=True)


async def on_paid(msg):
    pay = msg["successful_payment"]
    tid = pay["telegram_payment_charge_id"]
    item, uid = parse_payload(pay["invoice_payload"])
    if not item or tid in paid_ids:
        return
    paid_ids.add(tid)
    state["stars"] += pay["total_amount"]
    got = roll(item, uid, tid) if item in CASES else None
    if got:
        owned.setdefault(uid, set()).add(got[0])
    elif item not in CASES and not item.startswith("tip"):
        owned.setdefault(uid, set()).add(item)
    await say(msg["chat"]["id"], f"Спасибо! {ITEMS[item][1]}: оплачено {pay['total_amount']} ⭐" + (f"\nВыпало: {got[1]}" if got else ""))
    if ADMIN:
        await say(ADMIN, f"⭐ {pay['total_amount']} от {msg['from'].get('first_name')} ({uid})\n"
                         f"{ITEMS[item][1]}\nВернуть деньги:\n/refund {uid} {tid}")


async def on_message(msg):
    if "successful_payment" in msg:
        return await on_paid(msg)
    text = msg.get("text", "")
    if msg["chat"]["type"] != "private" or not text.startswith("/"):
        return
    chat, uid = msg["chat"]["id"], msg["from"]["id"]
    cmd, _, rest = text.partition(" ")
    cmd, rest = cmd.split("@")[0].lower(), rest.strip()

    if cmd == "/start":
        await say(chat, "Casinaka 47: дурак, покер, блэкджек, полёт, плинко, дорога и кейсы.\n"
                        "Игра на бесплатные фишки, выиграть деньги нельзя. 18+",
                  reply_markup={"inline_keyboard": [[{"text": "Играть", "web_app": {"url": URL + "/"}}]]})
    elif cmd == "/terms":
        await say(chat, TERMS)
    elif cmd in ("/paysupport", "/support"):
        if not rest:
            await say(chat, "Опиши проблему в одном сообщении, например:\n/paysupport не пришёл скин «Дюна»")
        elif ADMIN and await say(ADMIN, f"Вопрос от {msg['from'].get('first_name')} ({uid}):\n{rest[:1500]}\n\nОтветить:\n/reply {uid} текст"):
            await say(chat, "Сообщение передано автору, ответ придёт сюда.")
        else:
            await say(chat, "Сейчас не получилось передать сообщение. Попробуй позже.")
    elif cmd == "/id":
        await say(chat, f"Твой ID: {uid}")
    elif uid == ADMIN and ADMIN:
        if cmd == "/stats":
            await ensure_restored()
            await say(chat, f"Игроков с последнего запуска: {len(players)}\nПокупок и чаевых: {len(paid_ids)}\nЗвёзд: {state['stars']}")
        elif cmd == "/reply":
            to, _, answer = rest.partition(" ")
            ok = to.isdigit() and answer and await say(int(to), "Ответ автора:\n" + answer)
            await say(chat, "Отправлено" if ok else "Формат: /reply ID текст")
        elif cmd == "/refund":
            parts = rest.split()
            if len(parts) != 2 or not parts[0].isdigit():
                return await say(chat, "Формат: /refund ID номер_платежа")
            try:
                await tg("refundStarPayment", user_id=int(parts[0]), telegram_payment_charge_id=parts[1])
            except Exception as e:
                return await say(chat, f"Не получилось: {e}")
            # пересобираем покупки, чтобы возвращённый товар закрылся
            owned.clear(); paid_ids.clear(); dropped.clear(); state.update(restored=False, stars=0)
            await say(chat, "Звёзды возвращены")


async def hook(request):
    if not hmac.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), SECRET):
        raise web.HTTPForbidden()
    upd = await request.json()
    try:
        if "pre_checkout_query" in upd:
            await on_checkout(upd["pre_checkout_query"])
        elif "message" in upd:
            await on_message(upd["message"])
    except Exception:
        log.exception("ошибка обработки")
    return web.Response(text="ok")


async def lifespan(_):
    global http
    http = ClientSession(timeout=ClientTimeout(total=20))
    state["username"] = (await tg("getMe"))["username"]
    try:
        await restore()
    except Exception as e:
        log.warning("покупки восстановлю позже: %s", e)
    if URL.startswith("https://"):
        await tg("setWebhook", url=URL + "/hook", secret_token=SECRET, allowed_updates=["message", "pre_checkout_query"])
        await tg("setChatMenuButton", menu_button={"type": "web_app", "text": "Играть", "web_app": {"url": URL + "/"}})
        await tg("setMyCommands", commands=[
            {"command": "start", "description": "Открыть игру"},
            {"command": "terms", "description": "Условия"},
            {"command": "paysupport", "description": "Помощь с оплатой"},
        ])
        log.info("бот @%s готов: %s", state["username"], URL)
    else:
        log.error("нет адреса https: задай PUBLIC_URL")
    yield
    await http.close()


def make_app():
    app = web.Application(client_max_size=64 * 1024)
    app.cleanup_ctx.append(lifespan)
    app.add_routes([web.get("/", page), web.post("/api/me", api_me), web.post("/api/buy", api_buy), web.post("/hook", hook)])
    return app


if __name__ == "__main__":
    web.run_app(make_app(), port=PORT)
