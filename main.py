import asyncio
import io
import csv
import os
import logging
import hashlib
import urllib.parse
import time
from collections import OrderedDict, defaultdict
from fastapi import FastAPI, Request, Response, Form, status, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse, JSONResponse
from starlette.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from config import settings
from database import (
    init_db,
    get_all_clients,
    get_all_settings,
    set_setting,
    get_setting,
    get_all_campaigns,
    create_campaign,
    delete_campaign,
    delete_client_by_id,
    clear_all_clients,
    update_client_by_id,
    update_client_manager_comment,
    get_client_by_id,
    append_client_chat_history,
    get_client_chat_history,
    set_client_ai_paused,
    log_activity,
    get_recent_activity_logs,
    get_all_operators,
    find_matching_operator,
    now_uzb,
    now_uzb_str,
    now_uzb_time,
    now_uzb_date,
    now_uzb_iso,
    to_uzb_time_str,
    create_study_group,
    get_all_study_groups,
    get_study_group_by_id,
    update_study_group,
    delete_study_group,
    add_client_to_study_group,
    remove_client_from_study_group,
    get_study_group_members,
    start_study_group,
    get_available_leads_for_group,
    mark_client_reply_read,
    get_operator_activity_report
)
from services.dialog_manager import (
    process_incoming_message,
    process_incoming_comment,
    process_incoming_audio_message,
    process_incoming_video_message,
    extract_phone_from_message_data,
    is_reaction_or_empty
)
from services.instagram import get_recent_media, resolve_media_id_from_url, send_message
from services.admin_view import (
    get_admin_dashboard_html,
    get_login_page_html,
    render_operator_actions_rows_html
)
from services.telegram import (
    handle_telegram_callback,
    handle_telegram_reply_comment,
    handle_telegram_private_message,
    update_telegram_lead_message,
    setup_telegram_webhook
)

# Loglarni sozlash
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

async def run_followup_and_unresponsive_check():
    """
    Suhbati to'xtab qolganlarga eslatma yuborish va javobsiz qolgan lidlarni Telegram guruhga uzatish
    """
    sent_followups = 0
    sent_unresponsive = 0
    try:
        if get_setting("auto_reply_enabled", "0") == "1" and get_setting("ai_followup_enabled", "0") == "1":
            try:
                delay_mins = int(get_setting("ai_followup_delay_minutes", "30"))
            except ValueError:
                delay_mins = 30

            from database import (
                get_abandoned_clients,
                get_unresponsive_followup_clients,
                mark_client_followup_sent,
                mark_client_unresponsive_notified,
                get_client_chat_history,
                append_client_chat_history,
                update_client,
                update_client_by_id
            )
            from services.ai_assistant import generate_ai_followup, analyze_lead_need
            from services.instagram import send_message
            from services.telegram import notify_admin_new_lead

            # 1. Suhbat to'xtab qolgan mijozlarga AI orqali aqlli eslatma (Follow-up) yuborish (Faqat Direct ichida)
            abandoned_clients = get_abandoned_clients(min_minutes=delay_mins, max_hours=12)
            for client in abandoned_clients:
                try:
                    ig_id = client.get("instagram_id")
                    if not ig_id:
                        continue

                    history = get_client_chat_history(ig_id)
                    followup_msg = generate_ai_followup(history, client)
                    if followup_msg:
                        logger.info(f"AI Follow-up yuborilmoqda [{ig_id}]: {followup_msg[:45]}...")
                        send_message(ig_id, followup_msg)
                        append_client_chat_history(ig_id, "assistant", followup_msg)
                        mark_client_followup_sent(client["id"])
                        sent_followups += 1
                        await asyncio.sleep(2)
                except Exception as ab_err:
                    logger.error(f"Mijoz [{client.get('id')}] ga follow-up yuborishda xatolik: {ab_err}")

            # 2. Qat'iy qoida: Telefon raqamini qoldirmagan mijozlar Telegram guruhga UMUMAN yuborilmaydi!
            # Ular faqat CRM jadvalida turadi, guruhga esa faqat raqamini yozgan real lidlar tushadi.
    except Exception as e:
        logger.error(f"Follow-up fon xizmati xatoligi: {e}")
    return {"sent_followups": sent_followups, "sent_unresponsive": sent_unresponsive}

async def follow_up_background_worker():
    """
    Suhbati yakunlanmagan (telefon raqamini qoldirmagan) mijozlarga
    AI orqali avtomatik aqlli eslatma (Follow-up) yuboruvchi xizmat
    """
    await asyncio.sleep(600)  # Server ishga tushgandan so'ng darhol emas, 10 daqiqa kutish
    while True:
        try:
            if get_setting("ai_followup_enabled", "0") == "1":
                await run_followup_and_unresponsive_check()
        except Exception as e:
            logger.error(f"Follow-up background worker xatoligi: {e}")
        # Har 15 daqiqada tekshirish
        await asyncio.sleep(900)

async def token_auto_refresh_worker():
    """
    Instagram 60 kunlik tokenini muddati tugamasdan avtomatik yangilash (Auto-Refresh)
    """
    await asyncio.sleep(120)  # Server ishga tushgandan so'ng 2 daqiqa kutish
    while True:
        try:
            from services.instagram import refresh_long_lived_token
            refresh_long_lived_token()
        except Exception as e:
            logger.error(f"Token auto-refresh xatoligi: {e}")
        # Har 24 soatda tekshirish
        await asyncio.sleep(86400)

# ==========================================
# 🚀 XABARLARNI JAMLOVCHI VA POLER XIZMATI
# ==========================================
_DEBOUNCE_DELAY = 4.0  # soniya: mijoz fikrini to'liq yozib tugatishini kutish
_pending_user_messages = defaultdict(list)
_debounce_timers = {}
_debounce_lock = asyncio.Lock()

async def enqueue_user_message(sender_id: str, text: str = "", mid: str = None, is_audio: bool = False, audio_url: str = None):
    """
    Mijoz ketma-ket bir nechta xabar (yoki audio va matn) yuborsa,
    ularni bitta qilib jamlab, 1 ta to'liq javob qaytarish uchun buferlash.
    """
    async with _debounce_lock:
        if sender_id in _debounce_timers and not _debounce_timers[sender_id].done():
            _debounce_timers[sender_id].cancel()

        _pending_user_messages[sender_id].append({
            "text": text,
            "mid": mid,
            "is_audio": is_audio,
            "audio_url": audio_url,
            "time": time.time()
        })

        _debounce_timers[sender_id] = asyncio.create_task(_process_debounced_messages(sender_id))

async def _process_debounced_messages(sender_id: str):
    try:
        await asyncio.sleep(_DEBOUNCE_DELAY)
    except asyncio.CancelledError:
        return

    async with _debounce_lock:
        batch = _pending_user_messages.pop(sender_id, [])
        _debounce_timers.pop(sender_id, None)

    if not batch:
        return

    audio_items = [b for b in batch if b.get("is_audio") and b.get("audio_url")]
    text_items = [b.get("text", "").strip() for b in batch if b.get("text") and not b.get("is_audio")]

    if audio_items:
        for a_item in audio_items:
            await asyncio.to_thread(process_incoming_audio_message, sender_id, a_item["audio_url"])
        if text_items:
            combined_text = "\n".join(text_items)
            await asyncio.to_thread(process_incoming_message, sender_id, combined_text)
    else:
        combined_text = "\n".join(t for t in text_items if t)
        if combined_text:
            logger.info(f"[Debounce] Mijoz [{sender_id}] ning {len(text_items)} ta xabari bitta qilib birlashtirildi: «{combined_text[:80]}...»")
            await asyncio.to_thread(process_incoming_message, sender_id, combined_text)

def is_ad_template_reply(text: str) -> bool:
    """
    Facebook Ads Manager yoki Instagram Ads avtomatik shablon xabarlarini aniqlash.
    Bularga Meta Ads tezkor savol-javoblari (FAQ), kirish xabarlari, aloqa kartochkalari kiradi:
    - 'Biz bilan bog'laning +998901033000'
    - '💰 Kurs narxi: 2 350 000 so'm'
    - 'Kurs narxi qancha?' / 'Kurs narxi?' / 'Kurs narxi'
    - 'Assalomu alaykum! Xalqaro Turizm Akademiyasi Samarqand kampusiga xush kelibsiz...'
    - 'E'tiboringiz uchun katta rahmat!...'
    - 'Расскажите подробнее о вашей компании'
    - 'Kurs dasturi bilan tanishish mumkinmi?'
    - 'taplink.cc', 'qabulakadembot' va h.k.
    Bunday qisqa/shablon xabarlar Meta Ads tomonidan avtomatik yuboriladi va mijozga to'liq javob bermaydi.
    Bot bunday xabarlarni ko'rganda to'xtamasdan, mijozning asl murojaatiga to'liq AI javobini yuborishi shart!
    """
    if not text or not str(text).strip():
        return True  # Bo'sh xabar yoki faqat tugma/kartochka bo'lsa

    t = str(text).lower().strip()

    # 1. Havolalar va kontakt botlari
    if "taplink" in t or "qabulakadembot" in t:
        return True

    # 2. Bog'lanish / Aloqa kartochkalari
    if any(k in t for k in ["biz bilan bog'laning", "bog'laning", "bog'lanish", "aloqaga chiqing", "aloqa uchun", "aloqa:"]):
        return True
    if any(k in t for k in ["свяжитесь с нами", "связаться с нами", "связаться"]):
        return True
    if len(t) <= 120 and any(k in t for k in ["901033000", "90 103 30 00", "90-103-30-00", "+998901033000", "whatsapp"]):
        return True

    # 3. Meta Ads kirish / welcome shablonlari (matn uzun bo'lsa ham aniqlash)
    if "samarqand kampusiga xush kelibsiz" in t:
        return True
    if "barcha ta'lim yo'nalishlari va modullar bo'yicha to'liq ma'lumot" in t:
        return True
    if "e'tiboringiz uchun katta rahmat" in t or "etiboringiz uchun katta rahmat" in t:
        return True

    # 4. Meta Ads FAQ avto-javoblari va tezkor tugmalar (aks-sado xabarlari)
    ad_phrases = [
        "kurs narxi: 2 350 000",
        "kurs narxi: 2350000",
        "kurs narxi qancha",
        "kurs narxi?",
        "kurs narxi",
        "2 350 000 so'm",
        "2350000 so'm",
        "5 500 000 so'm",
        "5500000 so'm",
        "💰 kurs narxi",
        "расскажите подробнее о вашей компании",
        "расскажите подробнее",
        "kurs dasturi bilan tanishish mumkinmi",
        "kurs dasturi",
        "qabul ochiq gid-ekskursovod",
        "qabul ochiq",
        "batafsil ma'lumot olish",
        "batafsil ma'lumot",
        "o'quv dasturi"
    ]
    if len(t) <= 180 and any(p in t for p in ad_phrases):
        return True

    return False

def _check_and_reply_new_messages(last_seen_mids, PAGE_IDS):
    try:
        import os, requests
        from datetime import datetime, timezone
        from services.instagram import get_access_token
        token = os.getenv('PAGE_ACCESS_TOKEN') or get_access_token()
        if not token:
            return
        ig_id = os.getenv('INSTAGRAM_ACCOUNT_ID', '17841468109131133')
        url = f'https://graph.facebook.com/v26.0/{ig_id}/conversations'

        # Asosiy kiruvchi xabarlar ('inbox') hamda so'rovlar ('pending' / Message Requests) ni tekshiramiz!
        # Sababi: yangi foydalanuvchi sahifaga obuna bo'lmagan bo'lsa, xabari 'pending' (Запросы) papkasiga tushadi.
        for folder in ['inbox', 'pending']:
            try:
                params = {
                    'folder': folder,
                    'fields': 'id,updated_time,participants,messages.limit(5){id,message,created_time,from,attachments}',
                    'limit': 15,
                    'access_token': token
                }
                r = requests.get(url, params=params, timeout=12)
                if r.status_code != 200:
                    continue
                data = r.json().get('data', [])
            except Exception as e:
                logger.error(f"[Poller] Folder '{folder}' yuklashda xatolik: {e}")
                continue

            for conv in data:
                msgs = conv.get('messages', {}).get('data', [])
                if not msgs:
                    continue

                customer_msgs = []
                for m in msgs:
                    sender_id = str(m.get('from', {}).get('id', ''))
                    if sender_id in PAGE_IDS or sender_id == ig_id:
                        m_text = (m.get('message') or '').strip()
                        # Agar bu sahifa xabari Facebook Ads Manager'ning qisqa avtomatik javobi bo'lsa:
                        # Buni hisobga olmasdan, mijozning savolini qidirishda davom etamiz!
                        if is_ad_template_reply(m_text):
                            logger.info(f"[Poller] Ads qisqa avto-javobi o'tkazib yuborildi («{m_text[:35]}»), mijoz xabariga to'liq javob berish uchun davom etamiz.")
                            continue
                        else:
                            # Agar bu botimiz yoki operatorning haqiqiy to'liq javobi bo'lsa, to'xtaymiz
                            break
                    customer_msgs.append(m)

                if not customer_msgs:
                    continue

                unprocessed = [m for m in customer_msgs if m.get('id') and m.get('id') not in last_seen_mids and m.get('id') not in PROCESSED_MIDS]
                if not unprocessed:
                    continue

                # Debounce va 24 soatlik xabar oynasi tekshiruvi:
                try:
                    newest_time_str = unprocessed[0].get('created_time', '')
                    if newest_time_str:
                        msg_dt = datetime.fromisoformat(newest_time_str.replace('+0000', '+00:00'))
                        now_utc = datetime.now(timezone.utc)
                        age_seconds = (now_utc - msg_dt).total_seconds()
                        if 0 <= age_seconds < 3.0:
                            continue
                        # 24 soatdan oshib ketgan xabarlarga Meta ruxsat bermaydi
                        if age_seconds > 86400:
                            continue
                except Exception:
                    pass

                for m in unprocessed:
                    mid = m.get('id')
                    if mid:
                        last_seen_mids.add(mid)
                        PROCESSED_MIDS[mid] = time.time()
                        if len(last_seen_mids) > 3000:
                            last_seen_mids.clear()

                sender_id = str(unprocessed[0].get('from', {}).get('id', ''))
                if not sender_id or sender_id in PAGE_IDS or sender_id == ig_id:
                    for p in conv.get('participants', {}).get('data', []):
                        p_id = str(p.get('id', ''))
                        if p_id and p_id not in PAGE_IDS and p_id != ig_id:
                            sender_id = p_id
                            break

                # Ovozli yoki Video/Reels xabarlar bormi?
                has_voice = False
                has_video = False
                video_url = ""
                video_title = ""

                for m in unprocessed:
                    atts = m.get('attachments', {}).get('data', []) or []
                    for att in atts:
                        att_type = str(att.get('type') or att.get('mime_type', '')).lower()
                        payload = att.get('payload', {})
                        att_url = att.get('file_url') or payload.get('url', '')
                        if not att_url and isinstance(att.get('video_data'), dict):
                            att_url = att.get('video_data', {}).get('url', '')
                        att_title = payload.get('title') or att.get('name') or ''

                        if ('audio' in att_type or 'voice' in att_type) and att_url:
                            has_voice = True
                            logger.info(f'[Poller] Ovozli xabar aniqlandi [{sender_id}]: {att_url[:60]}')
                            process_incoming_audio_message(sender_id, att_url)
                            break
                        elif ('video' in att_type or 'share' in att_type or 'ig_reel' in att_type or any(ext in att_url.lower() for ext in ['.mp4', '.mov', '.webm'])):
                            has_video = True
                            if not video_url and att_url:
                                video_url = att_url
                            if att_title and not video_title:
                                video_title = att_title

                if has_voice:
                    continue

                # Matnlarni va kontakt kartochkalaridagi telefon raqamlarni xronologik tartibda bitta qilish
                text_list = []
                for m in reversed(unprocessed):
                    t = (m.get('message') or '').strip()
                    phone_in_m = extract_phone_from_message_data(m)
                    if phone_in_m:
                        if phone_in_m not in t:
                            t = f"{t} {phone_in_m}".strip() if t else phone_in_m
                    if t:
                        text_list.append(t)

                combined_text = "\n".join(text_list) if text_list else ""

                # Agar bu mijozning xabari Webhook orqali allaqachon navbatda (debouncer) turgan bo'lsa -> pollerdan qayta ishlatmaymiz!
                if sender_id in _pending_user_messages:
                    logger.info(f'[Poller] Mijoz [{sender_id}] xabari Webhook navbatida turibdi, poller o\'tkazib yubordi.')
                    continue

                if has_video:
                    logger.info(f'[Poller] Video/Reels xabari aniqlandi [{sender_id}]: title="{video_title}", text="{combined_text}"')
                    process_incoming_video_message(sender_id, video_title, video_url, combined_text)
                elif combined_text:
                    if is_reaction_or_empty(combined_text):
                        logger.info(f'[Poller] Mijoz [{sender_id}] matnsiz reaksiya yoki emodzi yubordi («{combined_text}»), CRM ga kiritilmaydi.')
                        continue
                    logger.info(f'[Poller Auto-Sync] {len(text_list)} ta xabar birlashtirildi [{sender_id}]: «{combined_text[:80]}...»')
                    process_incoming_message(sender_id, combined_text)
                else:
                    logger.info(f'[Poller] Matnsiz reaksiya yoki ko\'rildi holati [{sender_id}], e\'tiborsiz qoldirildi.')

    except Exception as e:
        logger.error(f'[Poller Auto-Sync] Xatolik: {e}')

async def direct_realtime_poller_worker():
    await asyncio.sleep(5)
    logger.info('Direct Real-Time Auto-Reply va Debouncer xizmati ishga tushirildi (har 5 soniyada kuzatuvda).')
    PAGE_IDS = {'2036629730372506', '39179052008410053', '17841468109131133', '1314546795084427'}
    last_seen_mids = set()
    while True:
        try:
            await asyncio.to_thread(_check_and_reply_new_messages, last_seen_mids, PAGE_IDS)
        except Exception as e:
            logger.error(f'Direct poller xatoligi: {e}')
        await asyncio.sleep(5)

app = FastAPI(
    title="Instagram Automation & Lead Capture API",
    description="Instagram Direct va Video izohlari orqali avtomatik javob berish, havola ulashish va Telegramga lidlarni uzatish tizimi",
    version="1.1.0"
)

# Gzip siqish: 8 MB lik HTML faylni ~190 KB ga tushirib beradi va yuklanish tezligini 40x oshiradi
app.add_middleware(GZipMiddleware, minimum_size=1000)

@app.get("/favicon.ico", include_in_schema=False)
def favicon_endpoint():
    svg_icon = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><text y=".9em" font-size="90">📸</text></svg>'
    return Response(content=svg_icon, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.on_event("startup")
async def on_startup():
    init_db()
    try:
        setup_telegram_webhook("https://instagram-bot-zohg.onrender.com")
    except Exception as e:
        logger.error(f"Telegram webhook ulashda xatolik: {e}")
    asyncio.create_task(follow_up_background_worker())
    asyncio.create_task(token_auto_refresh_worker())
    asyncio.create_task(direct_realtime_poller_worker())

    logger.info("Ma'lumotlar bazasi, AI Follow-up va Token Auto-Refresh xizmati ishga tushirildi.")

@app.get("/")
def home():
    return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)

@app.get("/privacy", response_class=Response)
def privacy_policy():
    html_content = """
    <!DOCTYPE html>
    <html>
    <head><title>Privacy Policy - LeadAuto</title></head>
    <body style="font-family: Arial, sans-serif; padding: 40px; max-width: 800px; margin: auto;">
        <h1>Privacy Policy</h1>
        <p>Last updated: October 2026</p>
        <p>LeadAuto respects your privacy and is committed to protecting user personal data. We only process information (such as name and phone number) that you voluntarily provide to us via Instagram Direct for the purpose of customer service and business communication.</p>
        <h3>Data Protection</h3>
        <p>We do not sell, rent, or share your personal contact details with third-party advertising companies.</p>
        <h3>Contact & Data Deletion</h3>
        <p>If you wish to have your data removed from our database, please contact us at iskandarfazliddinov48@gmail.com.</p>
    </body>
    </html>
    """
    return Response(content=html_content, media_type="text/html")

@app.get("/terms", response_class=Response)
def terms_of_service():
    html_content = """
    <!DOCTYPE html>
    <html>
    <head><title>Terms of Service - LeadAuto</title></head>
    <body style="font-family: Arial, sans-serif; padding: 40px; max-width: 800px; margin: auto;">
        <h1>Terms of Service</h1>
        <p>By interacting with our Instagram automated customer assistant, you agree to receive automated messages regarding your inquiries, product catalogs, and service details.</p>
    </body>
    </html>
    """
    return Response(content=html_content, media_type="text/html")

@app.get("/data-deletion", response_class=Response)
def data_deletion():
    html_content = """
    <!DOCTYPE html>
    <html>
    <head><title>User Data Deletion Instructions</title></head>
    <body style="font-family: Arial, sans-serif; padding: 40px; max-width: 800px; margin: auto;">
        <h1>User Data Deletion Instructions</h1>
        <p>To request deletion of your information stored during customer inquiries, please email iskandarfazliddinov48@gmail.com with your Instagram username or phone number. Your data will be deleted within 24 hours.</p>
    </body>
    </html>
    """
    return Response(content=html_content, media_type="text/html")

# ----------------- META WEBHOOK ROUTELARI -----------------

@app.get("/webhook")
async def verify_webhook(request: Request):
    """
    Meta (Facebook Developers) serverni tekshirish uchun yuboradigan GET so'rovi (Handshake)
    """
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode == "subscribe" and token == settings.VERIFY_TOKEN:
        logger.info("Meta Webhook muvaffaqiyatli tasdiqlandi!")
        return Response(content=challenge, media_type="text/plain")

    logger.warning("Noto'g'ri verify_token bilan so'rov keldi!")
    return Response(status_code=status.HTTP_403_FORBIDDEN)

# ----------------- TAKRORIY XABARLARNI (DUPLICATE / RETRY) OLDINI OLISH -----------------
PROCESSED_MIDS = OrderedDict()
MAX_MID_CACHE = 5000

def is_duplicate_mid(mid: str) -> bool:
    """
    Meta qayta yuborgan takroriy (retry) xabarlarni filtrlash.
    Meta 5 soniyada javob olmasa bir xil mid bilan xabarni 5-6 marta qayta yuboradi.
    """
    if not mid:
        return False
    now = time.time()
    while PROCESSED_MIDS and (len(PROCESSED_MIDS) > MAX_MID_CACHE or now - next(iter(PROCESSED_MIDS.values())) > 900):
        PROCESSED_MIDS.popitem(last=False)
        
    if mid in PROCESSED_MIDS:
        return True
    PROCESSED_MIDS[mid] = now
    return False

@app.post("/webhook")
async def receive_instagram_events(request: Request, background_tasks: BackgroundTasks):
    """
    Instagram Direct va Videolardagi izohlarni qabul qilish.
    Meta 5 soniyada 200 OK kutadi, shuning uchun barcha og'ir AI va media ishlovlari
    background_tasks da fonda bajariladi, Meta so'rovi esa 10ms ichida 200 OK bilan yakunlanadi.
    Bu xabarlar cheksiz takrorlanib (loop) ketishining oldini oladi.
    """
    try:
        body = await request.json()
    except Exception:
        return {"status": "invalid json"}

    logger.info(f"Yangi Webhook so'rovi keldi: object={body.get('object')}, entry_count={len(body.get('entry', []))}")

    if body.get("object") in ["instagram", "page"] or "field" in body:
        # Agar Meta test oynasidan to'g'ridan-to'g'ri test xabar yuborilgan bo'lsa
        if body.get("field") == "messages":
            val = body.get("value", {})
            sender_id = val.get("sender", {}).get("id")
            msg_text = val.get("message", {}).get("text", "")
            mid = val.get("message", {}).get("mid")
            if sender_id and msg_text and not is_duplicate_mid(mid):
                logger.info(f"Test xabar keldi [{sender_id}]: {msg_text}")
                background_tasks.add_task(process_incoming_message, sender_id, msg_text)
            return {"status": "ok"}

        for entry in body.get("entry", []):
            entry_id = str(entry.get("id", ""))
            
            # Sahifamizning o'z ID lari (echo va o'zimizdan chiqqan xabarlarni filtrlash uchun)
            PAGE_IDS = {entry_id, "2036629730372506", "39179052008410053", "17841468109131133", "1314546795084427"}
            PAGE_IDS.discard("")

            # 1. Standart Messenger API formati (entry -> messaging yoki standby)
            events = (entry.get("messaging") or []) + (entry.get("standby") or [])
            for messaging_event in events:
                sender_id = str(messaging_event.get("sender", {}).get("id", ""))
                message = messaging_event.get("message", {})

                # Reaksiya (reaction), o'qildi (read) yoki yetkazildi (delivery) hodisalari bo'lsa - e'tiborsiz qoldiramiz
                if "reaction" in messaging_event or "read" in messaging_event or "delivery" in messaging_event:
                    continue

                # Bot o'zi yuborgan xabarning aks sadosi (echo) yoki sahifamiz nomidan chiqqan xabarlar
                if message.get("is_echo") or (sender_id in PAGE_IDS) or message.get("is_deleted"):
                    continue

                mid = message.get("mid")
                if mid and is_duplicate_mid(mid):
                    logger.info(f"Takroriy xabar (mid={mid}) rad etildi, qayta ishlanmaydi.")
                    continue

                attachments = message.get("attachments") or []
                user_text = (message.get("text") or "").strip()
                quick_reply = message.get("quick_reply", {}).get("payload", "") if message.get("quick_reply") else ""

                # Agar xabarda yoki kontakt kartochkasida telefon raqam bo'lsa
                phone_in_msg = extract_phone_from_message_data(message)
                if phone_in_msg:
                    if phone_in_msg not in user_text:
                        user_text = f"{user_text} {phone_in_msg}".strip() if user_text else phone_in_msg

                postback = messaging_event.get("postback") or {}
                if postback and not user_text:
                    user_text = (postback.get("title") or postback.get("payload") or "").strip()
                    if not mid:
                        mid = postback.get("mid")

                # Referral (Instagram Ad orqali kelgan bo'lsa)
                referral = messaging_event.get("referral") or message.get("referral") or {}
                ad_title = ""
                if referral:
                    ad_title = referral.get("ads_context_data", {}).get("ad_title", "") or referral.get("ref", "")
                if not user_text and ad_title:
                    user_text = ad_title

                is_voice = False
                voice_url = ""
                is_video = False
                video_url = ""
                video_title = ad_title

                if attachments:
                    for att in attachments:
                        att_type = att.get("type", "")
                        payload = att.get("payload", {})
                        att_url = payload.get("url", "")
                        att_title = payload.get("title", "")
                        if att_title and not video_title:
                            video_title = att_title

                        logger.info(f"Yangi attachment qabul qilindi [{sender_id}]: type='{att_type}', title='{att_title}', url={att_url[:60] if att_url else 'None'}")

                        # A) Haqiqiy Ovozli xabar (Voice message)
                        # DIQQAT: Faqat va faqat type='audio' yoki type='voice' bo'lganda!
                        # Video, share, reels yoki rasm HECH QACHON ovozli xabar deb hisoblanmaydi!
                        if att_type in ["audio", "voice"]:
                            is_voice = True
                            voice_url = att_url
                            break
                        # B) Video, Reels yoki Ulashilgan video/post (Shared post / video)
                        elif att_type in ["video", "share", "ig_reel"] or (att_url and any(v_ext in att_url.lower() for v_ext in [".mp4", ".mov", ".webm", ".avi"])):
                            is_video = True
                            if not video_url:
                                video_url = att_url

                # Xabarni mos handlerga yo'naltirish (Debouncer orqali ketma-ket xabarlarni birlashtirish):
                # 1. Haqiqiy ovozli xabar
                if is_voice and voice_url:
                    logger.info(f"Yangi Direct OVOZLI xabar keldi [{sender_id}]")
                    asyncio.create_task(enqueue_user_message(sender_id, is_audio=True, audio_url=voice_url, mid=mid))

                # 2. Video yoki Reels yuborilgan / ulashilgan bo'lsa
                elif is_video:
                    logger.info(f"Yangi Direct VIDEO / REELS keldi [{sender_id}]: title='{video_title}', user_text='{user_text}'")
                    background_tasks.add_task(process_incoming_video_message, sender_id, video_title, video_url, user_text)

                # 3. Quick reply tugmasi bosilgan bo'lsa
                elif quick_reply:
                    logger.info(f"Yangi Direct Quick reply keldi [{sender_id}]: {quick_reply}")
                    asyncio.create_task(enqueue_user_message(sender_id, text=quick_reply, mid=mid))

                # 4. Oddiy matnli xabar
                elif user_text:
                    if is_reaction_or_empty(user_text):
                        logger.info(f"[Webhook] Shunchaki reaksiya / emodzi keldi [{sender_id}]: «{user_text}», CRM ga qo'shilmaydi.")
                        continue
                    logger.info(f"Yangi Direct xabar keldi [{sender_id}]: {user_text}")
                    asyncio.create_task(enqueue_user_message(sender_id, text=user_text, mid=mid))

                # 5. Rasm yoki boshqa fayl biriktirilgan bo'lsa
                elif attachments:
                    att_type = attachments[0].get("type", "")
                    if att_type == "image":
                        logger.info(f"Yangi Direct RASM keldi [{sender_id}]")
                        asyncio.create_task(enqueue_user_message(sender_id, text="[Rasm yuborildi]", mid=mid))

            # 2. Yangi Instagram API formati (entry -> changes)
            for change in entry.get("changes", []):
                field = change.get("field")
                value = change.get("value", {})

                # A) Direct xabarlar (Instagram API v26.0 messages yoki standby)
                if field in ["messages", "standby"]:
                    if "reaction" in value or "read" in value or "delivery" in value:
                        continue
                    sender_id = str(value.get("sender", {}).get("id", ""))
                    message = value.get("message", {})

                    if message.get("is_echo") or (sender_id in PAGE_IDS) or message.get("is_deleted"):
                        continue

                    mid = message.get("mid")
                    if mid and is_duplicate_mid(mid):
                        logger.info(f"Takroriy xabar (v26.0 mid={mid}) rad etildi, qayta ishlanmaydi.")
                        continue

                    attachments = message.get("attachments") or []
                    user_text = (message.get("text") or "").strip()
                    quick_reply = message.get("quick_reply", {}).get("payload", "") if message.get("quick_reply") else ""

                    # Agar xabarda yoki kontakt kartochkasida telefon raqam bo'lsa
                    phone_in_msg = extract_phone_from_message_data(message)
                    if phone_in_msg:
                        if phone_in_msg not in user_text:
                            user_text = f"{user_text} {phone_in_msg}".strip() if user_text else phone_in_msg

                    # Referral
                    referral = value.get("referral") or message.get("referral") or {}
                    ad_title = ""
                    if referral:
                        ad_title = referral.get("ads_context_data", {}).get("ad_title", "") or referral.get("ref", "")

                    is_voice = False
                    voice_url = ""
                    is_video = False
                    video_url = ""
                    video_title = ad_title

                    if attachments:
                        for att in attachments:
                            att_type = att.get("type", "")
                            payload = att.get("payload", {})
                            att_url = payload.get("url", "")
                            att_title = payload.get("title", "")
                            if att_title and not video_title:
                                video_title = att_title

                            logger.info(f"Yangi attachment (v26.0) qabul qilindi [{sender_id}]: type='{att_type}', title='{att_title}', url={att_url[:60] if att_url else 'None'}")

                            if att_type in ["audio", "voice"]:
                                is_voice = True
                                voice_url = att_url
                                break
                            elif att_type in ["video", "share", "ig_reel"] or (att_url and any(v_ext in att_url.lower() for v_ext in [".mp4", ".mov", ".webm", ".avi"])):
                                is_video = True
                                if not video_url:
                                    video_url = att_url

                    if is_voice and voice_url:
                        logger.info(f"Yangi Direct OVOZLI xabar (v26.0) keldi [{sender_id}]")
                        asyncio.create_task(enqueue_user_message(sender_id, is_audio=True, audio_url=voice_url, mid=mid))
                    elif is_video:
                        logger.info(f"Yangi Direct VIDEO / REELS (v26.0) keldi [{sender_id}]: title='{video_title}', user_text='{user_text}'")
                        background_tasks.add_task(process_incoming_video_message, sender_id, video_title, video_url, user_text)
                    elif quick_reply:
                        logger.info(f"Yangi Direct Quick reply (v26.0) keldi [{sender_id}]: {quick_reply}")
                        asyncio.create_task(enqueue_user_message(sender_id, text=quick_reply, mid=mid))
                    elif user_text:
                        if is_reaction_or_empty(user_text):
                            logger.info(f"[Webhook v26.0] Shunchaki reaksiya / emodzi keldi [{sender_id}]: «{user_text}», CRM ga qo'shilmaydi.")
                            continue
                        logger.info(f"Yangi Direct xabar (v26.0) keldi [{sender_id}]: {user_text}")
                        asyncio.create_task(enqueue_user_message(sender_id, text=user_text, mid=mid))
                    elif attachments:
                        att_type = attachments[0].get("type", "")
                        if att_type == "image":
                            logger.info(f"Yangi Direct RASM (v26.0) keldi [{sender_id}]")
                            asyncio.create_task(enqueue_user_message(sender_id, text="[Rasm yuborildi]", mid=mid))

                # B) Video/Reels izohlari
                elif field == "comments":
                    comment_id = value.get("id")
                    comment_text = value.get("text", "")
                    media_id = value.get("media", {}).get("id", "")
                    from_user = value.get("from", {})
                    user_id = from_user.get("id")
                    username = (from_user.get("username") or "").lower().strip()
                    parent_id = value.get("parent_id")

                    # 1. BOTNING O'Z SAHIFASI YOZGAN JAVOBLARINI DARHOL BLOKLASH (Loop prevention)
                    bot_known_users = {"xalqaro_turizm_akademiyasi", "ita_samarkand", "ita_samarkandita_samarkand", "itasamarkand"}
                    if username in bot_known_users or "xalqaro_turizm" in username or "ita_samarkand" in username:
                        logger.info(f"[Webhook] Bot o'z sahifasi (@{username}) izohini e'tiborsiz qoldirdi (Loop prevention).")
                        continue

                    # 2. Agar izoh matnida botning avto-javob jumlalari bo'lsa
                    ct_low = (comment_text or "").lower()
                    if "directingizga" in ct_low or "havolani yubordik" in ct_low:
                        logger.info(f"[Webhook] Bot o'z avto-javob matnini e'tiborsiz qoldirdi (Loop prevention): «{comment_text[:40]}»")
                        continue

                    # 3. Agar ushbu izoh boshqa bir izoh ostidagi javob (reply) bo'lsa:
                    # Bot faqat videoning o'ziga yozilgan asosiy izohlarga javob beradi!
                    if parent_id:
                        logger.info(f"[Webhook] Izoh ostidagi javob (reply) e'tiborsiz qoldirildi (parent_id={parent_id}).")
                        continue

                    if comment_id and user_id:
                        if is_duplicate_mid(f"cmt_{comment_id}"):
                            continue
                        background_tasks.add_task(
                            process_incoming_comment,
                            comment_id=comment_id,
                            media_id=media_id,
                            user_id=user_id,
                            username=username,
                            comment_text=comment_text
                        )

    return {"status": "ok"}

# ----------------- CRM AVTORIZATSIYA VA XAVFSIZLIK -----------------

SECRET_SALT = "xta_crm_secret_session_salt_2026_secure"

def make_session_token(user_id: int, role: str, username: str, display_name: str) -> str:
    import base64
    payload = f"{user_id}:{role}:{username}:{display_name}"
    sig = hashlib.sha256(f"{payload}:{SECRET_SALT}".encode()).hexdigest()
    raw = f"{payload}:{sig}"
    return base64.urlsafe_b64encode(raw.encode()).decode()

def parse_session_token(token: str) -> dict | None:
    if not token:
        return None
    import base64
    try:
        decoded = base64.urlsafe_b64decode(token.encode()).decode()
        parts = decoded.split(":")
        if len(parts) == 5:
            uid, role, username, display_name, sig = parts
            expected_sig = hashlib.sha256(f"{uid}:{role}:{username}:{display_name}:{SECRET_SALT}".encode()).hexdigest()
            if sig == expected_sig:
                return {
                    "id": int(uid),
                    "role": role,
                    "username": username,
                    "display_name": display_name
                }
    except Exception:
        pass

    # Legacy fallback for old tokens
    admin_pwd = get_setting("admin_password", "admin").strip()
    if token == hashlib.sha256(f"admin_{admin_pwd}_crm_salt_2026".encode()).hexdigest() or \
       token == hashlib.sha256(f"{admin_pwd}_crm_salt_2026".encode()).hexdigest():
        return {"id": 0, "role": "admin", "username": "admin", "display_name": "Admin"}

    oper_pwd = get_setting("operator_password", "operator123").strip()
    if token == hashlib.sha256(f"operator_{oper_pwd}_crm_salt_2026".encode()).hexdigest():
        return {"id": 1, "role": "operator", "username": "operator", "display_name": "Operator 1"}

    return None

def get_current_user(request: Request) -> dict | None:
    token = request.cookies.get("crm_session")
    return parse_session_token(token)

def get_current_user_role(request: Request) -> str | None:
    user = get_current_user(request)
    return user["role"] if user else None

def is_authenticated(request: Request) -> bool:
    return get_current_user(request) is not None

def is_admin(request: Request) -> bool:
    user = get_current_user(request)
    return bool(user and user.get("role") == "admin")

def is_supervisor_or_admin(request: Request) -> bool:
    user = get_current_user(request)
    return bool(user and user.get("role") in ["admin", "supervisor"])

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = ""):
    """CRM tizimiga kirish sahifasi"""
    if is_authenticated(request):
        return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
    return HTMLResponse(content=get_login_page_html(error=error))

@app.post("/login")
def login_action(
    username: str = Form(...),
    password: str = Form(...)
):
    """Login va parolni tekshirib sessiya o'rnatish (Admin yoki ko'p operatorlar)"""
    u = username.strip()
    p = password.strip()
    admin_user = get_setting("admin_username", "admin").strip()
    admin_pwd = get_setting("admin_password", "admin").strip()

    # 1. Admin tekshiruvi
    if u.lower() == admin_user.lower() and p == admin_pwd:
        resp = RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
        token = make_session_token(0, "admin", admin_user, "Admin")
        resp.set_cookie(key="crm_session", value=token, max_age=86400 * 30, httponly=True, samesite="lax")
        return resp

    # 2. Operatorlar bazasidan tekshirish
    from database import get_operator_by_username, verify_operator_password, update_operator
    op = get_operator_by_username(u)
    if op:
        if not op.get("is_active", 1):
            return RedirectResponse(
                url="/login?error=Ushbu+operator+akkounti+faolsizlantirilgan.+Administratorga+murojaat+qiling.",
                status_code=status.HTTP_303_SEE_OTHER
            )
        if verify_operator_password(op.get("password_hash", ""), p):
            from datetime import datetime
            now_dt_str = datetime.now().strftime("%d.%m.%Y %H:%M")
            update_operator(op["id"], last_login=now_dt_str)
            resp = RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
            disp_name = op.get("display_name") or op["username"]
            op_role = op.get("role") or "operator"
            token = make_session_token(op["id"], op_role, op["username"], disp_name)
            resp.set_cookie(key="crm_session", value=token, max_age=86400 * 30, httponly=True, samesite="lax")
            return resp

    # 3. Zaxira: eski operator_password
    oper_user = get_setting("operator_username", "operator").strip()
    oper_pwd = get_setting("operator_password", "operator123").strip()
    if u.lower() == oper_user.lower() and p == oper_pwd:
        resp = RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
        token = make_session_token(1, "operator", oper_user, "Operator 1")
        resp.set_cookie(key="crm_session", value=token, max_age=86400 * 30, httponly=True, samesite="lax")
        return resp

    return RedirectResponse(
        url="/login?error=Login+yoki+parol+noto%27g%27ri",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.get("/logout")
def logout():
    """Tizimdan chiqish (sessiyani tozalash)"""
    resp = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie("crm_session")
    return resp

# ----------------- ADMIN VA CRM BOSHQARUVI -----------------

@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request, notice: str = ""):
    """Instagram CRM boshqaruv paneli"""
    curr_user = get_current_user(request)
    if not curr_user:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    settings_data = get_all_settings()
    campaigns_data = get_all_campaigns()
    clients_data = get_all_clients()
    recent_media = []
    from database import get_all_operators, get_operator_by_id, get_lead_direction_key
    operators_data = get_all_operators()
    recent_logs = get_recent_activity_logs(500)

    # Agar mutaxassis (operator) bo'lsa:
    if curr_user.get("role") == "operator" and curr_user.get("username") not in ["admin", "jasurraxmanov", "shirin"]:
        op_info = get_operator_by_id(curr_user.get("id"))
        allowed_dir_str = (op_info.get("allowed_directions") or "all").strip() if op_info else "all"
        curr_user["allowed_directions"] = allowed_dir_str
        allowed_keys = set([k.strip() for k in allowed_dir_str.split(",") if k.strip()]) if allowed_dir_str != "all" and allowed_dir_str else set()

        my_display = (curr_user.get("display_name") or "").strip().lower()
        my_user = (curr_user.get("username") or "").strip().lower()

        filtered_clients = []
        for cl in clients_data:
            # 1. Agar barcha yo'nalishlarga ruxsat berilgan bo'lsa:
            if not allowed_keys:
                filtered_clients.append(cl)
                continue

            # 2. Shu yo'nalishdagi BARCHA lidlar ko'rinsin (kimga biriktirilganidan qat'i nazar: o'zi, boshqa xodim yoki biriktirilmagan!)
            extra_ctx = f"{cl.get('group_name', '')} {cl.get('ai_summary', '')} {cl.get('last_message', '')}"
            c_dir = get_lead_direction_key(cl.get("campaign", ""), extra_ctx)
            if c_dir in allowed_keys:
                filtered_clients.append(cl)
                continue

            # 3. Agar yo'nalishi boshqa bo'lsa ham, lekin aynan shu operatorga biriktirilgan bo'lsa -> o'ziga ko'rinsin
            mgr = (cl.get("manager_name") or "").strip().lower()
            is_unassigned = (not mgr or mgr in ["—", "none", "null", "⚪ biriktirilmagan (yangi)", "biriktirilmagan", "yangi"])
            is_assigned_to_me = bool(not is_unassigned and (mgr == my_display or mgr == my_user or my_display in mgr or mgr in my_display))
            if is_assigned_to_me:
                filtered_clients.append(cl)
                continue

        clients_data = filtered_clients

    groups_data = get_all_study_groups()

    html_content = get_admin_dashboard_html(
        settings_data, campaigns_data, clients_data,
        recent_media=recent_media, notice=notice,
        user_role=curr_user["role"],
        current_user=curr_user,
        operators=operators_data,
        activity_logs=recent_logs,
        groups=groups_data
    )
    return HTMLResponse(content=html_content)

@app.post("/admin/settings/save")
async def save_settings(
    request: Request,
    page_access_token: str = Form(""),
    direct_welcome: str = Form(""),
    ask_phone: str = Form(""),
    final_message: str = Form(""),
    default_promo_link: str = Form("")
):
    """Direct xabar shablonlari va Instagram tokenni yangilash"""
    if not is_admin(request):
        return RedirectResponse(url="/admin?notice=Xatolik:+Faqat+Admin+uchun#templates", status_code=status.HTTP_303_SEE_OTHER)

    if page_access_token.strip():
        set_setting("page_access_token", page_access_token.strip())
    if direct_welcome.strip():
        set_setting("direct_welcome", direct_welcome.strip())
    if ask_phone.strip():
        set_setting("ask_phone", ask_phone.strip())
    if final_message.strip():
        set_setting("final_message", final_message.strip())
    if default_promo_link.strip():
        set_setting("default_promo_link", default_promo_link.strip())

    return RedirectResponse(
        url="/admin?notice=Sozlamalar+va+Instagram+token+muvaffaqiyatli+saqlandi#templates",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.get("/api/check-token")
def check_token_api(request: Request, token: str = ""):
    """Instagram Page Access Token holatini tekshirish API"""
    if not is_admin(request):
        return {"ok": False, "error": "Ruxsat berilmagan (Faqat Admin uchun)"}
    from services.instagram import check_instagram_token
    return check_instagram_token(token=token if token.strip() else None)

@app.post("/admin/campaign/create")
async def add_campaign(
    request: Request,
    name: str = Form(...),
    video_url: str = Form(""),
    trigger_keyword: str = Form(""),
    public_reply: str = Form(...),
    promo_link: str = Form(...),
    dm_welcome: str = Form("")
):
    """Yangi video qoidasi qo'shish"""
    if not is_admin(request):
        return RedirectResponse(url="/admin?notice=Xatolik:+Faqat+Admin+uchun#campaigns", status_code=status.HTTP_303_SEE_OTHER)

    media_id, resolved_url = resolve_media_id_from_url(video_url)
    create_campaign(
        name=name,
        trigger_keyword=trigger_keyword,
        media_id=media_id,
        media_url=resolved_url or video_url,
        public_reply=public_reply,
        dm_welcome=dm_welcome,
        promo_link=promo_link
    )
    msg = "Yangi video qoidasi muvaffaqiyatli saqlandi!"
    return RedirectResponse(
        url=f"/admin?notice={urllib.parse.quote(msg)}#campaigns",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/campaign/delete")
async def remove_campaign(request: Request, campaign_id: int = Form(...)):
    """Video qoidasini o'chirish"""
    if not is_admin(request):
        return RedirectResponse(url="/admin?notice=Xatolik:+Faqat+Admin+uchun#campaigns", status_code=status.HTTP_303_SEE_OTHER)

    delete_campaign(campaign_id)
    return RedirectResponse(
        url="/admin?notice=Video+qoidasi+o%27chirildi#campaigns",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/ai/save")
async def save_ai_settings(
    request: Request,
    auto_reply_enabled: str = Form(None),
    ai_enabled: str = Form(None),
    ai_followup_enabled: str = Form(None),
    ai_followup_delay_minutes: str = Form("30"),
    gemini_api_key: str = Form(""),
    ai_system_prompt: str = Form("")
):
    """Sun'iy intellekt (Gemini AI) va Avto-javob sozlamalarini saqlash"""
    if not is_admin(request):
        return RedirectResponse(url="/admin?notice=Xatolik:+Faqat+Admin+uchun#ai", status_code=status.HTTP_303_SEE_OTHER)

    is_auto_on = "1" if auto_reply_enabled else "0"
    set_setting("auto_reply_enabled", is_auto_on)

    is_on = "1" if ai_enabled else "0"
    set_setting("ai_enabled", is_on)

    is_followup_on = "1" if ai_followup_enabled else "0"
    set_setting("ai_followup_enabled", is_followup_on)
    if ai_followup_delay_minutes.strip():
        set_setting("ai_followup_delay_minutes", ai_followup_delay_minutes.strip())

    if gemini_api_key.strip():
        set_setting("gemini_api_key", gemini_api_key.strip())
    if ai_system_prompt.strip():
        set_setting("ai_system_prompt", ai_system_prompt.strip())

    msg = "Avto-javob va Sun'iy Intellekt sozlamalari muvaffaqiyatli saqlandi!"
    return RedirectResponse(
        url=f"/admin?notice={urllib.parse.quote(msg)}#ai",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/toggle-auto-reply")
async def toggle_auto_reply_endpoint(request: Request):
    """Admin yoki Supervisor uchun avtomatik javob bergichni tezkor yoqish/o'chirish"""
    user = get_current_user(request)
    if not user or user.get("role") not in ["admin", "supervisor"]:
        return JSONResponse({"status": "error", "message": "Ruxsat berilmagan"}, status_code=403)

    current_state = get_setting("auto_reply_enabled", "0")
    new_state = "0" if current_state == "1" else "1"
    set_setting("auto_reply_enabled", new_state)

    label = "yoqildi" if new_state == "1" else "o'chirildi"
    logger.info(f"Avto-javob holati {user.get('name')} tomonidan {label} (yangi holat: {new_state})")
    return JSONResponse({
        "status": "success",
        "enabled": (new_state == "1"),
        "label": "Faol" if new_state == "1" else "O'chiq",
        "message": f"Avto-javob muvaffaqiyatli {label}!"
    })

@app.post("/admin/security/save")
def save_security_settings(
    request: Request,
    username: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...)
):
    """Admin CRM login va parolini yangilash"""
    if not is_admin(request):
        return RedirectResponse(url="/admin?notice=Xatolik:+Faqat+Admin+uchun#security", status_code=status.HTTP_303_SEE_OTHER)

    if new_password.strip() != confirm_password.strip():
        return RedirectResponse(
            url="/admin?notice=Xatolik:+Yangi+parollar+mos+tushmadi#security",
            status_code=status.HTTP_303_SEE_OTHER
        )

    if len(new_password.strip()) < 3:
        return RedirectResponse(
            url="/admin?notice=Xatolik:+Parol+juda+qisqa#security",
            status_code=status.HTTP_303_SEE_OTHER
        )

    set_setting("admin_username", username.strip())
    set_setting("admin_password", new_password.strip())

    resp = RedirectResponse(
        url="/admin?notice=Admin+login+va+parol+muvaffaqiyatli+yangilandi#security",
        status_code=status.HTTP_303_SEE_OTHER
    )
    resp.set_cookie(
        key="crm_session",
        value=get_auth_token("admin"),
        httponly=True,
        max_age=86400 * 30,
        samesite="lax"
    )
    return resp

@app.post("/admin/security/operator/save")
def save_operator_security_settings(
    request: Request,
    operator_username: str = Form(...),
    operator_password: str = Form(...)
):
    """Operator akkaunti login va parolini yangilash (Faqat Admin)"""
    if not is_admin(request):
        return RedirectResponse(url="/admin?notice=Xatolik:+Faqat+Admin+uchun#security", status_code=status.HTTP_303_SEE_OTHER)

    if len(operator_password.strip()) < 3:
        return RedirectResponse(
            url="/admin?notice=Xatolik:+Operator+paroli+juda+qisqa#security",
            status_code=status.HTTP_303_SEE_OTHER
        )

    set_setting("operator_username", operator_username.strip())
    set_setting("operator_password", operator_password.strip())

    return RedirectResponse(
        url="/admin?notice=Operator+login+va+paroli+muvaffaqiyatli+yangilandi#security",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/clients/clear")
def clear_clients(request: Request):
    """Barcha test ma'lumotlarini tozalash"""
    if not is_admin(request):
        return RedirectResponse(url="/admin?notice=Xatolik:+Faqat+Admin+uchun#leads", status_code=status.HTTP_303_SEE_OTHER)

    clear_all_clients()
    return RedirectResponse(
        url="/admin?notice=Barcha+test+lidlar+muvaffaqiyatli+tozalandi!#leads",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/clients/{client_id}/delete")
def delete_single_client(client_id: int, request: Request):
    """Bitta lidni o'chirish"""
    if not is_admin(request):
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Ruxsat yo'q"}, status_code=403)
        return RedirectResponse(url="/admin?notice=Xatolik:+Lidni+o%27chirishga+ruxsat+yo%27q#leads", status_code=status.HTTP_303_SEE_OTHER)

    delete_client_by_id(client_id)
    if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"success": True, "client_id": client_id})

    return RedirectResponse(
        url="/admin?notice=Lid+muvaffaqiyatli+o%27chirildi#leads",
        status_code=status.HTTP_303_SEE_OTHER
    )


@app.post("/admin/clients/{client_id}/status")
def update_status_from_admin(
    client_id: int,
    request: Request,
    status_val: str = Form(..., alias="status"),
    manager_name: str = Form(None, alias="manager_name")
):
    """Admin yoki Operator paneldan mijoz holati va mas'ul xodimni to'g'ridan-to'g'ri o'zgartirish"""
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    u_name = (user.get("username") or "").lower()
    is_assigner = (user.get("role") in ["admin", "supervisor"] or u_name in ["admin", "jasurraxmanov", "shirin"])
    if is_assigner:
        effective_manager = (manager_name or "").strip()
        if not effective_manager or effective_manager in ["Admin", "Operator", "⚪ Biriktirilmagan (Yangi)"]:
            effective_manager = manager_name.strip() if manager_name else user.get("display_name", "Admin")
    else:
        effective_manager = user.get("display_name", "Operator")

    actor_name = user.get("display_name", "Admin")
    now_str = now_uzb_str()
    update_client_by_id(client_id, lead_status=status_val, manager_name=effective_manager, manager_time=now_str)
    log_activity(client_id, actor_name, "status", f"Holat o'zgartirildi: {status_val}")
    
    try:
        update_telegram_lead_message(client_id)
    except Exception as e:
        logger.error(f"Telegram lead update error from CRM status change: {e}")

    # Agar AJAX (Kanban drag-and-drop yoki tezkor ko'chirish) orqali chaqirilgan bo'lsa -> JSON qaytaramiz
    if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({
            "success": True,
            "client_id": client_id,
            "new_status": status_val,
            "manager_name": effective_manager,
            "manager_time": now_str
        })

    return RedirectResponse(
        url="/admin?notice=Mijoz+holati+muvaffaqiyatli+yangilandi#leads",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/clients/{client_id}/comment")
def update_comment_from_admin(
    client_id: int,
    request: Request,
    comment: str = Form(""),
    status_val: str = Form(None, alias="status"),
    phone_val: str = Form(None, alias="phone"),
    manager_name: str = Form(None, alias="manager_name"),
    campaign: str = Form(None, alias="campaign"),
    group_id: str = Form(None, alias="group_id")
):
    """CRM dan mutaxassis izohi, holati, mas'ul xodimi, yo'nalishi, guruhi va telefon raqamini saqlash hamda Telegram guruhidagi xabarni yangilash"""
    user = get_current_user(request)
    if not user:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    u_name = (user.get("username") or "").lower()
    is_assigner = (user.get("role") in ["admin", "supervisor"] or u_name in ["admin", "jasurraxmanov", "shirin"])
    if is_assigner:
        effective_manager = (manager_name or "").strip()
        if not effective_manager or effective_manager in ["Admin", "Operator", "⚪ Biriktirilmagan (Yangi)"]:
            effective_manager = manager_name.strip() if manager_name else user.get("display_name", "Admin")
    else:
        effective_manager = user.get("display_name", "Operator")

    now_str = now_uzb_str()

    update_data = {
        "manager_comment": (comment or "").strip(),
        "manager_name": effective_manager,
        "manager_time": now_str
    }
    if status_val and status_val.strip():
        update_data["lead_status"] = status_val.strip()
    if phone_val is not None:
        p_clean = phone_val.strip()
        if p_clean and p_clean != "—":
            update_data["phone_number"] = p_clean
    if campaign and campaign.strip():
        update_data["campaign"] = campaign.strip()

    actor_name = user.get("display_name", "Admin")

    # O'quv guruhini biriktirish yoki yangilash
    assigned_group_name = ""
    assigned_group_id = None
    if group_id is not None:
        g_clean = group_id.strip()
        if g_clean and g_clean != "0" and g_clean.isdigit():
            gid_int = int(g_clean)
            add_client_to_study_group(gid_int, client_id, added_by=actor_name)
            grp = get_study_group_by_id(gid_int)
            assigned_group_id = gid_int
            assigned_group_name = grp["name"] if grp else ""
            update_data["group_id"] = assigned_group_id
            update_data["group_name"] = assigned_group_name
            # Guruhga qo'shilganda: agar guruh boshlangan bo'lsa -> 'boglandi' (Muvaffaqiyatli), aks holda -> 'zahira'
            target_lead_st = "boglandi" if (grp and grp.get("status") == "boshlandi") else "zahira"
            update_data["lead_status"] = target_lead_st
        elif g_clean == "" or g_clean == "0":
            cl_cur = get_client_by_id(client_id)
            if cl_cur and cl_cur.get("group_id"):
                remove_client_from_study_group(cl_cur.get("group_id"), client_id, removed_by=actor_name)
            update_data["group_id"] = None
            update_data["group_name"] = ""

    update_client_by_id(client_id, **update_data)
    effective_status = update_data.get("lead_status") or status_val or "o'zgarmadi"
    st_text = effective_status
    comm_text = (comment or "")[:60]
    camp_text = f"; Yo'nalish: {campaign.strip()}" if (campaign and campaign.strip()) else ""
    grp_text = f"; Guruh: {assigned_group_name}" if assigned_group_name else ""
    log_activity(client_id, actor_name, "comment", f"Izoh: {comm_text}; Holat: {st_text}{camp_text}{grp_text}")
    if status_val and status_val.strip():
        log_activity(client_id, actor_name, "status", f"Holat o'zgartirildi: {status_val.strip()}")
    try:
        update_telegram_lead_message(client_id)
    except Exception as e:
        logger.error(f"Telegram lead update error from CRM comment: {e}")

    # Agar AJAX orqali chaqirilgan bo'lsa -> sahifani refresh qilmasdan JSON qaytaramiz
    if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({
            "success": True,
            "client_id": client_id,
            "manager_name": effective_manager,
            "manager_comment": (comment or "").strip(),
            "lead_status": update_data.get("lead_status") or (status_val if status_val else None),
            "phone_number": phone_val.strip() if (phone_val and phone_val != "—") else None,
            "campaign": campaign.strip() if (campaign and campaign.strip()) else None,
            "group_id": assigned_group_id,
            "group_name": assigned_group_name,
            "manager_time": now_str
        })

    return RedirectResponse(
        url="/admin?notice=Mijoz+ma%27lumotlari+va+izohi+muvaffaqiyatli+saqlandi#leads",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/clients/{client_id}/assign-operator")
def assign_operator_to_client(
    client_id: int,
    request: Request,
    manager_name: str = Form(None, alias="manager_name")
):
    """Faqat Shirin, Jasur Raxmanov va Admin uchun: Lidni tanlangan operatorga tezkor biriktirish"""
    user = get_current_user(request)
    if not user:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    u_name = (user.get("username") or "").lower()
    is_assigner = (user.get("role") in ["admin", "supervisor"] or u_name in ["admin", "jasurraxmanov", "shirin"])
    if not is_assigner:
        return JSONResponse({
            "success": False, 
            "error": "Faqat Shirin, Jasur Raxmanov va Admin boshqa operatorlarga lid biriktira oladi!"
        }, status_code=403)

    now_str = now_uzb_str()

    clean_target = (manager_name or "").strip()
    if not clean_target or clean_target in ["—", "⚪ Biriktirilmagan", "null", "None", ""]:
        update_client_by_id(client_id, manager_name="", manager_time=None)
        log_activity(client_id, user.get("display_name", "Admin"), "assign", "Mas'ul biriktirilishi olib tashlandi")
        disp_name = "Biriktirilmagan"
        final_val = ""
    else:
        matched_op = find_matching_operator(clean_target)
        if matched_op:
            final_mgr = matched_op.get("display_name") or matched_op.get("username")
        else:
            final_mgr = clean_target

        update_client_by_id(client_id, manager_name=final_mgr, manager_time=now_str)
        log_activity(client_id, user.get("display_name", "Admin"), "assign", f"Mas'ul operator biriktirildi: {final_mgr}")
        disp_name = final_mgr
        final_val = final_mgr

    try:
        update_telegram_lead_message(client_id)
    except Exception as e:
        logger.error(f"Telegram lead update error from assign_operator_to_client: {e}")

    return JSONResponse({
        "success": True,
        "client_id": client_id,
        "manager_name": final_val,
        "display_name": disp_name,
        "manager_time": now_str
    })

@app.post("/admin/clients/{client_id}/campaign")
def update_client_campaign(
    client_id: int,
    request: Request,
    campaign: str = Form(...)
):
    """Lid yo'nalishini (kursini) CRM dan tezkor o'zgartirish"""
    user = get_current_user(request)
    if not user:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    clean_camp = (campaign or "").strip()
    if clean_camp:
        update_client_by_id(client_id, campaign=clean_camp)
        actor = user.get("display_name", "Admin")
        log_activity(client_id, actor, "campaign", f"Yo'nalish o'zgartirildi: {clean_camp}")
        try:
            update_telegram_lead_message(client_id)
        except Exception as e:
            logger.error(f"Telegram update error from campaign change: {e}")

    return JSONResponse({
        "success": True,
        "client_id": client_id,
        "campaign": clean_camp
    })

# ----------------- CRM INSTAGRAM DIRECT CHAT VA AI BOSHQARUVI -----------------

@app.get("/admin/clients/{client_id}/chat")
def get_client_chat(client_id: int, request: Request):
    """Mijozning Direct suhbat tarixi va AI holatini olish"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)
    
    client = get_client_by_id(client_id)
    if not client:
        return JSONResponse({"success": False, "error": "Mijoz topilmadi"}, status_code=404)
    
    ig_id = client.get("instagram_id", "")
    history = get_client_chat_history(ig_id) if ig_id else []
    ai_paused = bool(client.get("ai_paused"))

    # Chat ochilganda mijoz javobini avtomatik 'o'qildi' deb belgilash
    try:
        mark_client_reply_read(client_id)
    except Exception:
        pass

    return JSONResponse({
        "success": True,
        "client_id": client_id,
        "instagram_id": ig_id,
        "username": client.get("username", ""),
        "full_name": client.get("full_name") or "Mijoz",
        "campaign": client.get("campaign") or "Umumiy",
        "ai_paused": ai_paused,
        "chat_history": history
    })

@app.post("/admin/clients/{client_id}/mark-read")
def mark_reply_read_endpoint(client_id: int, request: Request):
    """Mijoz javobini o'qildi deb belgilash"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)
    
    success = mark_client_reply_read(client_id)
    return JSONResponse({"success": success})

@app.get("/admin/audit/operator-activity")
def get_operator_activity_endpoint(
    request: Request,
    period: str = "today",
    date: str = None,
    month: str = None,
    from_date: str = None,
    to_date: str = None
):
    """Xodimlarning bajarilgan ishlari va faolligi (kun, oy, oraliq yoki umumiy)"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    custom_val = date if period == "date" else (month if period == "month" else None)
    data = get_operator_activity_report(
        period_type=period,
        custom_val=custom_val,
        from_date=from_date,
        to_date=to_date
    )
    if not data.get("success"):
        return JSONResponse(data)

    rows_html = render_operator_actions_rows_html(data.get("operators", []), period_type=period)
    data["rows_html"] = rows_html
    return JSONResponse(data)

@app.post("/admin/clients/{client_id}/send-message")
def send_direct_message_from_crm(
    client_id: int,
    request: Request,
    message: str = Form(...)
):
    """
    CRM dan mijozning Instagram Directiga xabar yuborish.
    MUHIM: Mutaxassis xabar yuborgan zahoti ushbu mijoz uchun AI avtomatik to'xtatiladi,
    shunda Sun'iy intellekt va inson aralashib ketmaydi!
    """
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    msg_text = (message or "").strip()
    if not msg_text:
        return JSONResponse({"success": False, "error": "Xabar matni bo'sh bo'lishi mumkin emas"}, status_code=400)

    client = get_client_by_id(client_id)
    if not client:
        return JSONResponse({"success": False, "error": "Mijoz topilmadi"}, status_code=404)

    ig_id = client.get("instagram_id", "")
    if not ig_id:
        return JSONResponse({"success": False, "error": "Mijozning Instagram ID si topilmadi"}, status_code=400)

    # 1. Instagram Graph API orqali xabar yuborish (is_human=True)
    res = send_message(recipient_id=ig_id, text=msg_text, is_human=True)
    if res.get("error"):
        err_msg = str(res.get("error", "Noma'lum xatolik"))
        if "outside of allowed window" in err_msg.lower() or "2534027" in err_msg or "code 10" in err_msg:
            err_msg = "Meta cheklovi: Mijoz Directda hali javob qaytarmagan (Reels izohidan tushgan) yoki oxirgi yozganiga 24 soatdan oshgan."
        return JSONResponse({"success": False, "error": err_msg})

    manager_name = user.get("display_name", "Mutaxassis")
    now_time = now_uzb_time()
    now_str = now_uzb_str()

    # 2. Xabarni suhbat tarixiga yozish
    append_client_chat_history(ig_id, role="manager", text=msg_text, manager_name=manager_name)

    # 3. Ushbu mijoz uchun AI ni AVTOMATIK TO'XTATISH (Inson muloqotda, AI aralashmasligi kerak)
    set_client_ai_paused(client_id, paused=True)

    # 4. Mijoz ma'lumotlarini yangilash (last_message, manager_name, ai_paused, unread_reply=0)
    update_client_by_id(
        client_id,
        last_message=f"Mutaxassis: {msg_text[:60]}",
        manager_name=manager_name,
        manager_time=now_str,
        ai_paused=1,
        unread_reply=0
    )
    log_activity(client_id, manager_name, "direct_message", f"Instagram Direct xabari: {msg_text[:60]}")

    try:
        update_telegram_lead_message(client_id)
    except Exception:
        pass

    return JSONResponse({
        "success": True,
        "ai_paused": True,
        "sent_message": {
            "role": "manager",
            "text": msg_text,
            "time": now_time,
            "manager": manager_name
        }
    })

@app.post("/admin/clients/{client_id}/toggle-ai")
def toggle_client_ai(
    client_id: int,
    request: Request,
    ai_paused: int = Form(...)
):
    """Mijoz uchun AI javoblarini yoqish yoki to'xtatish"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    client = get_client_by_id(client_id)
    if not client:
        return JSONResponse({"success": False, "error": "Mijoz topilmadi"}, status_code=404)

    is_paused = bool(ai_paused == 1)
    set_client_ai_paused(client_id, paused=is_paused)

    return JSONResponse({
        "success": True,
        "client_id": client_id,
        "ai_paused": is_paused
    })

# ----------------- ADMIN: OPERATORLAR VA MUTAXASSISLAR BOSHQARUVI -----------------

@app.post("/admin/operators/create")
async def admin_create_operator(
    request: Request,
    display_name: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    phone: str = Form("")
):
    """Admin tomonidan yangi mutaxassis (operator) qo'shish"""
    if not is_admin(request):
        return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)

    form_data = await request.form()
    selected_dirs = form_data.getlist("directions")
    from database import AVAILABLE_DIRECTIONS, create_operator, get_operator_by_username
    all_keys = [d["key"] for d in AVAILABLE_DIRECTIONS]
    if not selected_dirs or set(selected_dirs) == set(all_keys) or "all" in selected_dirs:
        dirs_val = "all"
    else:
        dirs_val = ",".join([k for k in selected_dirs if k in all_keys])

    u = username.strip().lower()
    p = password.strip()
    name = display_name.strip()
    if not u or not p or not name:
        return RedirectResponse(url="/admin?notice=Barcha+majburiy+maydonlarni+to%27ldiring#tab_operators", status_code=status.HTTP_303_SEE_OTHER)

    if u == "admin" or get_operator_by_username(u):
        return RedirectResponse(url="/admin?notice=Bunday+loginli+operator+allaqachon+mavjud!#tab_operators", status_code=status.HTTP_303_SEE_OTHER)

    create_operator(u, p, name, phone=phone.strip(), role="operator", allowed_directions=dirs_val)
    return RedirectResponse(
        url=f"/admin?notice=Yangi+operator+{name}+muvaffaqiyatli+qo%27shildi!#tab_operators",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/operators/{op_id}/update-directions")
async def admin_update_operator_directions(
    op_id: int,
    request: Request
):
    """Operatorga ko'rinadigan yo'nalishlarni admin tomonidan belgilash"""
    if not is_admin(request):
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Ruxsat yo'q"}, status_code=403)
        return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)

    form_data = await request.form()
    selected_dirs = form_data.getlist("directions")
    from database import get_operator_by_id, update_operator, AVAILABLE_DIRECTIONS, log_activity

    op = get_operator_by_id(op_id)
    if not op:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Operator topilmadi"}, status_code=404)
        return RedirectResponse(url="/admin?notice=Operator+topilmadi#tab_operators", status_code=status.HTTP_303_SEE_OTHER)

    all_keys = [d["key"] for d in AVAILABLE_DIRECTIONS]
    dir_map = {d["key"]: d["short"] for d in AVAILABLE_DIRECTIONS}
    if not selected_dirs or set(selected_dirs) == set(all_keys) or "all" in selected_dirs:
        val = "all"
        display_dirs = "Barcha yo'nalishlar"
        badges_html = '<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-bold bg-blue-50 text-blue-700 border border-blue-200 shadow-2xs">🌐 Barcha yo\'nalishlar</span>'
    else:
        valid_selected = [k for k in selected_dirs if k in all_keys]
        val = ",".join(valid_selected)
        display_dirs = ", ".join([dir_map.get(k, k) for k in valid_selected]) if valid_selected else "Hech biri"
        badges = [f'<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-semibold bg-purple-50 text-purple-700 border border-purple-200 whitespace-nowrap shadow-2xs">{dir_map.get(k, k)}</span>' for k in valid_selected]
        badges_html = f'<div class="flex flex-wrap gap-1 max-w-[240px]">{"".join(badges)}</div>' if badges else '<span class="text-xs text-slate-400 italic">Belgilanmagan</span>'

    update_operator(op_id, allowed_directions=val)
    admin_user = get_current_user(request)
    admin_name = admin_user.get("display_name") if admin_user else "Admin"
    log_activity(None, admin_name, "update_directions", f"{op.get('display_name')} xodimiga yo'nalishlar biriktirildi: {display_dirs}")

    if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"success": True, "op_id": op_id, "directions": val, "display_dirs": display_dirs, "badges_html": badges_html})

    return RedirectResponse(
        url=f"/admin?notice={op.get('display_name')}+uchun+yo%27nalishlar+muvaffaqiyatli+saqlandi!#tab_operators",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/operators/{op_id}/update-password")
def admin_update_operator_password(
    op_id: int,
    request: Request,
    new_password: str = Form(...)
):
    """Operator parolini admin tomonidan o'zgartirish"""
    if not is_admin(request):
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Ruxsat yo'q"}, status_code=403)
        return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
    p = new_password.strip()
    if not p:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Parol bo'sh bo'lishi mumkin emas"}, status_code=400)
        return RedirectResponse(url="/admin?notice=Parol+bo%27sh+bo%27lishi+mumkin+emas#tab_operators", status_code=status.HTTP_303_SEE_OTHER)
    from database import update_operator
    update_operator(op_id, password=p)
    if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"success": True, "op_id": op_id})
    return RedirectResponse(url="/admin?notice=Operator+paroli+muvaffaqiyatli+yangilandi#tab_operators", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/admin/operators/{op_id}/toggle-status")
def admin_toggle_operator_status(
    op_id: int,
    request: Request
):
    """Operatorni bloklash yoki faollashtirish"""
    if not is_admin(request):
        return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
    from database import get_operator_by_id, update_operator
    op = get_operator_by_id(op_id)
    if op:
        new_st = 0 if op.get("is_active", 1) else 1
        update_operator(op_id, is_active=new_st)
        msg = "Operator+faolsizlantirildi+(bloklandi)" if new_st == 0 else "Operator+qayta+faollashtirildi"
        return RedirectResponse(url=f"/admin?notice={msg}#tab_operators", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/admin#tab_operators", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/admin/operators/{op_id}/delete")
def admin_delete_operator(
    op_id: int,
    request: Request
):
    """Operatorni tizimdan o'chirish"""
    if not is_admin(request):
        return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
    from database import delete_operator
    delete_operator(op_id)
    return RedirectResponse(url="/admin?notice=Operator+muvaffaqiyatli+o%27chirildi#tab_operators", status_code=status.HTTP_303_SEE_OTHER)

# ==========================================
# 🎓 O'QUV GURUHLARI (OQIMLAR) ENDPOINTLARI
# ==========================================

@app.post("/admin/groups/create")
def create_group_endpoint(
    request: Request,
    name: str = Form(...),
    direction_key: str = Form(...),
    target_count: int = Form(15),
    start_date: str = Form(""),
    mentor: str = Form(""),
    notes: str = Form("")
):
    """Yangi o'quv guruhi yaratish"""
    user = get_current_user(request)
    if not user:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    group_id = create_study_group(
        name=name.strip(),
        direction_key=direction_key.strip(),
        target_count=target_count,
        start_date=start_date.strip(),
        mentor=mentor.strip(),
        notes=notes.strip()
    )

    if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"success": True, "group_id": group_id, "message": "Guruh muvaffaqiyatli yaratildi"})

    return RedirectResponse(
        url="/admin?notice=Yangi+o%27quv+guruhi+muvaffaqiyatli+yaratildi#groups",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/groups/{group_id}/update")
def update_group_endpoint(
    group_id: int,
    request: Request,
    name: str = Form(None),
    direction_key: str = Form(None),
    target_count: int = Form(None),
    status_val: str = Form(None, alias="status"),
    start_date: str = Form(None),
    mentor: str = Form(None),
    notes: str = Form(None)
):
    """Guruh ma'lumotlarini tahrirlash"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    fields = {}
    if name is not None: fields["name"] = name.strip()
    if direction_key is not None: fields["direction_key"] = direction_key.strip()
    if target_count is not None: fields["target_count"] = target_count
    if status_val is not None: fields["status"] = status_val.strip()
    if start_date is not None: fields["start_date"] = start_date.strip()
    if mentor is not None: fields["mentor"] = mentor.strip()
    if notes is not None: fields["notes"] = notes.strip()

    success = update_study_group(group_id, **fields)

    if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"success": success})

    return RedirectResponse(
        url="/admin?notice=Guruh+ma%27lumotlari+yangilandi#groups",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/groups/{group_id}/delete")
def delete_group_endpoint(group_id: int, request: Request):
    """Guruhni o'chirish"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    success = delete_study_group(group_id)
    if request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"success": success})

    return RedirectResponse(
        url="/admin?notice=Guruh+o%27chirildi#groups",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.post("/admin/groups/{group_id}/start")
def start_group_endpoint(group_id: int, request: Request):
    """Kursga start berish (status: boshlandi, barcha talabalar holati: boglandi / Muvaffaqiyatli)"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    actor_name = user.get("display_name", "Admin")
    members_before = get_study_group_members(group_id)
    success = start_study_group(group_id, started_by=actor_name)
    if success:
        for m in members_before:
            try:
                update_telegram_lead_message(m["client_id"])
            except Exception:
                pass
    return JSONResponse({"success": success, "message": "Guruhga start berildi! Barcha talabalar 'Muvaffaqiyatli' holatiga o'tkazildi 🚀"})

@app.get("/admin/groups/{group_id}/members")
def get_group_members_endpoint(group_id: int, request: Request):
    """Guruhdagi barcha talabalar ro'yxatini olish"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    group = get_study_group_by_id(group_id)
    if not group:
        return JSONResponse({"success": False, "error": "Guruh topilmadi"}, status_code=404)

    members = get_study_group_members(group_id)
    return JSONResponse({"success": True, "group": group, "members": members})

@app.post("/admin/groups/{group_id}/add-member")
def add_group_member_endpoint(
    group_id: int,
    request: Request,
    client_id: int = Form(...),
    notes: str = Form("")
):
    """Lidni guruhga qo'shish (holati avtomatik 'zahira' ga o'tadi)"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    actor_name = user.get("display_name", "Operator")
    success = add_client_to_study_group(group_id, client_id, added_by=actor_name, notes=notes)
    group = get_study_group_by_id(group_id)
    try:
        update_telegram_lead_message(client_id)
    except Exception:
        pass
    new_st = "boglandi" if (group and group.get("status") == "boshlandi") else "zahira"
    return JSONResponse({"success": success, "group": group, "client_id": client_id, "new_status": new_st})

@app.post("/admin/groups/{group_id}/remove-member")
def remove_group_member_endpoint(
    group_id: int,
    request: Request,
    client_id: int = Form(...)
):
    """Lidni guruhdan chiqarish"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    actor_name = user.get("display_name", "Operator")
    success = remove_client_from_study_group(group_id, client_id, removed_by=actor_name)
    group = get_study_group_by_id(group_id)
    try:
        update_telegram_lead_message(client_id)
    except Exception:
        pass
    return JSONResponse({"success": success, "group": group})

@app.get("/admin/groups/{group_id}/candidate-leads")
def get_candidate_leads_endpoint(
    group_id: int,
    request: Request,
    search: str = ""
):
    """Guruhga qo'shish mumkin bo'lgan lidlarni qidirish"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    leads = get_available_leads_for_group(group_id, search=search, limit=50)
    return JSONResponse({"success": True, "leads": leads})

@app.post("/admin/clients/{client_id}/assign-group")
def assign_client_group_endpoint(
    client_id: int,
    request: Request,
    group_id: int = Form(0)
):
    """Lid kartasidan to'g'ridan-to'g'ri guruhga biriktirish yoki ajratish"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"success": False, "error": "Avtorizatsiyadan o'tilmagan"}, status_code=401)

    actor_name = user.get("display_name", "Operator")
    if group_id and group_id > 0:
        success = add_client_to_study_group(group_id, client_id, added_by=actor_name)
        group = get_study_group_by_id(group_id)
        group_name = group["name"] if group else ""
        new_status = "boglandi" if (group and group.get("status") == "boshlandi") else "zahira"
    else:
        cl = get_client_by_id(client_id)
        cur_gid = cl.get("group_id") if cl else None
        if cur_gid:
            remove_client_from_study_group(cur_gid, client_id, removed_by=actor_name)
        else:
            now_iso = now_uzb_iso()
            update_client_by_id(client_id, group_id=None, group_name="", updated_at=now_iso)
        success = True
        group_name = ""
        new_status = None

    try:
        update_telegram_lead_message(client_id)
    except Exception:
        pass

    return JSONResponse({"success": success, "group_id": group_id, "group_name": group_name, "new_status": new_status})

@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    """
    Telegram bot webhooki:
    1. Guruhdagi tugmalar bosilganda (callback_query)
    2. Lid xabariga 'Reply' (javob) qilib izoh yozilganda (message with reply_to_message)
    """
    try:
        data = await request.json()
        if "callback_query" in data:
            handle_telegram_callback(data)
        elif "message" in data:
            msg = data.get("message", {})
            if msg.get("chat", {}).get("type") == "private":
                handle_telegram_private_message(msg)
            else:
                handle_telegram_reply_comment(data)
    except Exception as e:
        logger.error(f"Telegram webhook callback xatoligi: {e}")
    return {"ok": True}

@app.get("/api/token-check")
def token_check_route():
    from services.instagram import get_access_token
    from config import settings
    tok = get_access_token()
    return {
        "token_len": len(tok) if tok else 0,
        "token_prefix": tok[:15] if tok else "",
        "token_suffix": tok[-10:] if tok else "",
        "is_default": tok == settings.PAGE_ACCESS_TOKEN
    }

@app.get("/api/sync-backup")
def sync_backup_route():
    from database import init_db, get_all_clients
    init_db()
    return {"ok": True, "total": len(get_all_clients())}

@app.get("/api/sync-instagram")
def sync_instagram_route():
    from services.instagram import sync_leads_from_instagram_inbox
    from database import get_all_clients
    res = sync_leads_from_instagram_inbox(limit=50)
    return {"ok": True, "result": res, "total": len(get_all_clients())}

@app.post("/admin/sync-instagram")
def sync_instagram_admin_action(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    from services.instagram import sync_leads_from_instagram_inbox
    sync_leads_from_instagram_inbox(limit=50)
    return RedirectResponse(
        url="/admin?notice=Instagram+Direct+yozishmalaridan+barcha+lidlar+muvaffaqiyatli+yangilandi!#leads",
        status_code=status.HTTP_303_SEE_OTHER
    )

@app.get("/api/trigger-followup")
async def trigger_followup_route():
    result = await run_followup_and_unresponsive_check()
    return {"ok": True, **result}

@app.get("/api/enrich-leads")
def enrich_leads_api():
    """Barcha lidlarni kurs va video manbasi bo'yicha boyitish"""
    try:
        from services.instagram import enrich_all_leads_campaign_and_source
        updated = enrich_all_leads_campaign_and_source()
        return {"ok": True, "updated": updated, "message": f"{updated} ta lid muvaffaqiyatli boyitildi"}
    except Exception as e:
        logger.error(f"Lidlarni boyitishda xatolik: {e}")
        return {"ok": False, "error": str(e)}

@app.get("/api/clients")
def list_clients():
    """Yig'ilgan barcha mijozlar bazasini JSON ko'rinishida ko'rish"""
    return {"clients": get_all_clients()}

@app.get("/api/operators")
def list_operators():
    """Barcha mutaxassislar ro'yxatini olish"""
    return {"operators": get_all_operators()}

@app.get("/api/settings")
def api_get_settings():
    """Barcha CRM sozlamalarini olish (sinxronizatsiya uchun)"""
    from database import get_all_settings
    s = get_all_settings()
    s.pop("gemini_api_key", None)
    return {"settings": s}

@app.get("/api/campaigns")
def api_get_campaigns():
    """Barcha aksiyalar (Reels/Post) ro'yxatini olish"""
    from database import get_all_campaigns
    return {"campaigns": get_all_campaigns()}

@app.get("/api/clients/excel")
@app.get("/api/clients/xlsx")
def export_clients_excel(request: Request):
    """Yig'ilgan mijozlar bazasini Microsoft Excel (.xlsx) formatida to'liq formatlangan holda yuklab olish"""
    clients = get_all_clients()
    curr_user = get_current_user(request)
    if curr_user and curr_user.get("role") == "operator" and curr_user.get("username") not in ["admin", "jasurraxmanov", "shirin"]:
        from database import get_operator_by_id, get_lead_direction_key
        op_info = get_operator_by_id(curr_user.get("id"))
        allowed_dir_str = (op_info.get("allowed_directions") or "all").strip() if op_info else "all"
        allowed_keys = set([k.strip() for k in allowed_dir_str.split(",") if k.strip()]) if allowed_dir_str != "all" and allowed_dir_str else set()

        my_display = (curr_user.get("display_name") or "").strip().lower()
        my_user = (curr_user.get("username") or "").strip().lower()

        filtered = []
        for cl in clients:
            if not allowed_keys:
                filtered.append(cl)
                continue

            extra_ctx = f"{cl.get('group_name', '')} {cl.get('ai_summary', '')} {cl.get('last_message', '')}"
            c_dir = get_lead_direction_key(cl.get("campaign", ""), extra_ctx)
            if c_dir in allowed_keys:
                filtered.append(cl)
                continue

            mgr = (cl.get("manager_name") or "").strip().lower()
            is_unassigned = (not mgr or mgr in ["—", "none", "null", "⚪ biriktirilmagan (yangi)", "biriktirilmagan", "yangi"])
            is_assigned_to_me = bool(not is_unassigned and (mgr == my_display or mgr == my_user or my_display in mgr or mgr in my_display))
            if is_assigned_to_me:
                filtered.append(cl)
                continue
        clients = filtered
    
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Lidlar Ro'yxati"
        ws.views.sheetView[0].showGridLines = True

        NAVY_HEADER = "1E1B4B"
        WHITE = "FFFFFF"
        ZEBRA_ROW = "F8FAFC"
        BORDER_COLOR = "CBD5E1"

        STATUS_STYLES = {
            "yangi": {"fill": "F3E8FF", "font_color": "6B21A8", "label": "⚪ Yangi"},
            "boshlangich": {"fill": "F3E8FF", "font_color": "6B21A8", "label": "⚪ Yangi"},
            "boglandi": {"fill": "DCFCE7", "font_color": "166534", "label": "🟢 Muvaffaqiyatli"},
            "bog'landi": {"fill": "DCFCE7", "font_color": "166534", "label": "🟢 Muvaffaqiyatli"},
            "jarayonda": {"fill": "DCFCE7", "font_color": "166534", "label": "🟢 Muvaffaqiyatli"},
            "oylanyapti": {"fill": "DBEAFE", "font_color": "1E40AF", "label": "💭 O'ylayapti"},
            "o'ylayapti": {"fill": "DBEAFE", "font_color": "1E40AF", "label": "💭 O'ylayapti"},
            "zahira": {"fill": "E0E7FF", "font_color": "3730A3", "label": "📦 Zahira (Keyingi oqim)"},
            "zaxira": {"fill": "E0E7FF", "font_color": "3730A3", "label": "📦 Zahira (Keyingi oqim)"},
            "rad": {"fill": "FEE2E2", "font_color": "991B1B", "label": "🔴 Rad / Ko'tarmadi"}
        }

        COURSE_STYLES = {
            "front_office": {"fill": "FEF3C7", "font_color": "92400E", "label": "💻 Front Office (Onlayn)"},
            "hotel": {"fill": "EEF2FF", "font_color": "3730A3", "label": "🏨 Hotel Operations and Innovation"},
            "gid_qayta": {"fill": "ECFDF5", "font_color": "065F46", "label": "🌍 Gidlik (Qayta tayyorlash)"},
            "gid_malaka": {"fill": "F0FDFA", "font_color": "115E59", "label": "🗺 Gidlik (Malaka oshirish)"},
            "turagent": {"fill": "F0F9FF", "font_color": "0369A1", "label": "✈️ Turagentlik kursi"},
            "turoperator": {"fill": "EFF6FF", "font_color": "1D4ED8", "label": "✈️ Turoperatorlik kursi"},
            "onlayn": {"fill": "FFFBEB", "font_color": "92400E", "label": "💻 Onlayn platforma"},
            "narx": {"fill": "FEF3C7", "font_color": "78350F", "label": "💰 Kurslar narxi"},
            "dastur": {"fill": "FAF5FF", "font_color": "6B21A8", "label": "📄 O'quv dasturi"},
            "konsultatsiya": {"fill": "EFF6FF", "font_color": "1E40AF", "label": "💬 Batafsil konsultatsiya"},
            "umumiy": {"fill": "F1F5F9", "font_color": "334155", "label": "💬 Boshqa"}
        }

        headers = [
            "№", "Sana va Vaqt", "Mijoz Ismi", "Telefon Raqami",
            "Yo'nalish / Kurs", "Manba", "Holati", "Instagram Profili",
            "Obuna", "Oxirgi So'rov / Xabar", "💡 AI Ehtiyoj Tahlili",
            "Mutaxassis Izohi", "Mas'ul Xodim"
        ]
        ws.append(headers)

        thin_border = Border(
            left=Side(style="thin", color=BORDER_COLOR),
            right=Side(style="thin", color=BORDER_COLOR),
            top=Side(style="thin", color=BORDER_COLOR),
            bottom=Side(style="thin", color=BORDER_COLOR)
        )

        header_fill = PatternFill(start_color=NAVY_HEADER, end_color=NAVY_HEADER, fill_type="solid")
        header_font = Font(name="Segoe UI", size=11, bold=True, color=WHITE)

        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = thin_border

        ws.row_dimensions[1].height = 32

        for r_idx, c in enumerate(clients, start=2):
            uname = (c.get("username") or "").strip()
            phone = (c.get("phone_number") or "").strip()
            status_raw = str(c.get("lead_status") or "yangi").strip().lower()
            st_info = STATUS_STYLES.get(status_raw, {"fill": "F3E8FF", "font_color": "6B21A8", "label": "⚪ Yangi"})

            is_fol_str = "⭐ Obunachi" if c.get("is_follower") else "Obuna emas"
            created_at = (c.get("created_at") or "")[:16].replace("T", " ")

            campaign = c.get("campaign", "Umumiy")
            c_low = campaign.lower()
            if "front" in c_low or "housekeeping" in c_low or "tourism-edu" in c_low:
                course_info = COURSE_STYLES["front_office"]
            elif "hotel" in c_low or "operations" in c_low:
                course_info = COURSE_STYLES["hotel"]
            elif "malaka" in c_low:
                course_info = COURSE_STYLES["gid_malaka"]
            elif "gid" in c_low or "ekskurs" in c_low:
                course_info = COURSE_STYLES["gid_qayta"]
            elif "turagent" in c_low:
                course_info = COURSE_STYLES["turagent"]
            elif "turoperator" in c_low:
                course_info = COURSE_STYLES["turoperator"]
            elif "onlayn" in c_low or "online" in c_low:
                course_info = COURSE_STYLES["onlayn"]
            elif "narx" in c_low:
                course_info = COURSE_STYLES["narx"]
            elif "dastur" in c_low:
                course_info = COURSE_STYLES["dastur"]
            elif "konsultatsiya" in c_low or "batafsil" in c_low:
                course_info = COURSE_STYLES["konsultatsiya"]
            else:
                course_info = COURSE_STYLES["umumiy"]

            source = c.get("source", "Direct")
            source_label = "💬 Direct"
            source_url = None
            s_low = str(source).lower()
            if "reel" in s_low or "instagram.com" in s_low or "video" in s_low:
                if "dbm6ein" in s_low:
                    source_label = "🎬 Front Office Reels ↗"
                elif "dezbpoz" in s_low or "derpzsn" in s_low:
                    source_label = "🎬 Hotel Ops Reels ↗"
                elif "dbdpnkl" in s_low:
                    source_label = "🎬 Gidlik Reels ↗"
                elif "dcqteak" in s_low:
                    source_label = "🎬 Turagent Reels ↗"
                elif "dbxj3f" in s_low:
                    source_label = "🎬 Turoperator Reels ↗"
                else:
                    source_label = "🎬 Reels Video ↗"
                import re
                m = re.search(r"https?://[^\s]+", source)
                if m:
                    source_url = m.group(0)

            row_data = [
                c.get("id") or (r_idx - 1),
                created_at if created_at else "—",
                c.get("full_name") or "Kiritilmagan",
                phone if phone else "—",
                course_info["label"],
                source_label,
                st_info["label"],
                f"@{uname}" if uname else "—",
                is_fol_str,
                c.get("last_message") or "—",
                c.get("ai_summary") or "—",
                c.get("manager_comment") or "—",
                c.get("manager_name") or "—"
            ]
            ws.append(row_data)

            row_fill_color = ZEBRA_ROW if r_idx % 2 == 1 else WHITE
            default_fill = PatternFill(start_color=row_fill_color, end_color=row_fill_color, fill_type="solid")
            ws.row_dimensions[r_idx].height = 24

            for c_idx in range(1, len(row_data) + 1):
                cell = ws.cell(row=r_idx, column=c_idx)
                cell.border = thin_border
                cell.fill = default_fill
                cell.font = Font(name="Segoe UI", size=10)

                if c_idx in [1, 2, 4, 7, 9]:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif c_idx in [10, 11, 12]:
                    cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

                # Telefon raqami: qalin shrift va text formati
                if c_idx == 4 and phone:
                    cell.number_format = "@"
                    cell.font = Font(name="Segoe UI", size=10, bold=True, color="0F172A")

                # Kurs ustuni rangli nishoni
                if c_idx == 5:
                    cell.fill = PatternFill(start_color=course_info["fill"], end_color=course_info["fill"], fill_type="solid")
                    cell.font = Font(name="Segoe UI", size=10, bold=True, color=course_info["font_color"])

                # Manba havolasi (Reels bo'lsa)
                if c_idx == 6 and source_url:
                    cell.hyperlink = source_url
                    cell.font = Font(name="Segoe UI", size=10, color="BE185D", underline="single")
                    cell.alignment = Alignment(horizontal="center", vertical="center")

                # Holat (Status) rangi
                if c_idx == 7:
                    cell.fill = PatternFill(start_color=st_info["fill"], end_color=st_info["fill"], fill_type="solid")
                    cell.font = Font(name="Segoe UI", size=10, bold=True, color=st_info["font_color"])

                # Instagram username bosiladigan havola
                if c_idx == 8 and uname:
                    cell.hyperlink = f"https://instagram.com/{uname}"
                    cell.font = Font(name="Segoe UI", size=10, color="0284C7", underline="single")

        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

        col_widths = {
            "A": 7,   # №
            "B": 18,  # Sana va Vaqt
            "C": 22,  # Mijoz Ismi
            "D": 18,  # Telefon Raqami
            "E": 30,  # Yo'nalish / Kurs
            "F": 20,  # Manba
            "G": 18,  # Holati
            "H": 22,  # Instagram Profili
            "I": 15,  # Obuna
            "J": 38,  # Oxirgi So'rov / Xabar
            "K": 45,  # 💡 AI Ehtiyoj Tahlili
            "L": 30,  # Mutaxassis Izohi
            "M": 18   # Mas'ul Xodim
        }
        for col_letter, width in col_widths.items():
            ws.column_dimensions[col_letter].width = width

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)

        filename = f"XTA_Instagram_Lidlar_{time.strftime('%Y%m%d_%H%M')}.xlsx"
        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )
    except Exception as e:
        logger.error(f"Excel yaratishda xatolik: {e}, CSV ga o'tilmoqda")
        return export_clients_csv(request)

@app.get("/api/clients/csv")
def export_clients_csv(request: Request = None):
    """Yig'ilgan mijozlar bazasini Excel / CSV formatida (UTF-8 BOM bilan) yuklab olish"""
    clients = get_all_clients()
    if request:
        curr_user = get_current_user(request)
        if curr_user and curr_user.get("role") == "operator" and curr_user.get("username") not in ["admin", "jasurraxmanov", "shirin"]:
            from database import get_operator_by_id, get_lead_direction_key
            op_info = get_operator_by_id(curr_user.get("id"))
            allowed_dir_str = (op_info.get("allowed_directions") or "all").strip() if op_info else "all"
            allowed_keys = set([k.strip() for k in allowed_dir_str.split(",") if k.strip()]) if allowed_dir_str != "all" and allowed_dir_str else set()

            my_display = (curr_user.get("display_name") or "").strip().lower()
            my_user = (curr_user.get("username") or "").strip().lower()

            filtered = []
            for cl in clients:
                if not allowed_keys:
                    filtered.append(cl)
                    continue

                extra_ctx = f"{cl.get('group_name', '')} {cl.get('ai_summary', '')} {cl.get('last_message', '')}"
                c_dir = get_lead_direction_key(cl.get("campaign", ""), extra_ctx)
                if c_dir in allowed_keys:
                    filtered.append(cl)
                    continue

                mgr = (cl.get("manager_name") or "").strip().lower()
                is_unassigned = (not mgr or mgr in ["—", "none", "null", "⚪ biriktirilmagan (yangi)", "biriktirilmagan", "yangi"])
                is_assigned_to_me = bool(not is_unassigned and (mgr == my_display or mgr == my_user or my_display in mgr or mgr in my_display))
                if is_assigned_to_me:
                    filtered.append(cl)
                    continue
            clients = filtered
    
    output = io.StringIO()
    # Excel uchun UTF-8 BOM qo'shish (harflar va belgilar buzilmasligi uchun)
    output.write('\ufeff')
    writer = csv.writer(output, delimiter=';')
    
    # Sarlavhalar
    writer.writerow([
        "ID", "Instagram Username", "Mijoz Ismi", "Telefon raqami", 
        "Yo'nalish / Kurs", "Manba", "Holati", "Obuna Holati", 
        "💡 AI Ehtiyoj Tahlili", "Oxirgi xabar / So'rov", "Mas'ul xodim", 
        "Mutaxassis Izohi", "Yaratilgan vaqti", "Instagram ID", "Instagram Profil Havolasi"
    ])
    
    status_map = {
        "yangi": "⚪ Yangi",
        "jarayonda": "🟡 Jarayonda",
        "boglandi": "🟢 Muvaffaqiyatli",
        "oylanyapti": "💭 O'ylayapti",
        "zahira": "📦 Zahira (Keyingi oqim)",
        "rad": "🔴 Rad / Ko'tarmadi"
    }

    for c in clients:
        uname = c.get("username") or ""
        phone = c.get("phone_number") or ""
        # Excelda telefon raqami eksponentsial songa aylanib ketmasligi uchun formatlash
        phone_formatted = f'="{phone}"' if phone else "—"
        ig_url = f"https://instagram.com/{uname}" if uname else ""
        is_fol_str = "⭐ Obunachi" if c.get("is_follower") else "Obuna emas"
        status_str = status_map.get(c.get("lead_status", "yangi"), c.get("lead_status", "yangi"))
        created_at = (c.get("created_at") or "")[:16].replace("T", " ")

        writer.writerow([
            c.get("id"),
            f"@{uname}" if uname else "—",
            c.get("full_name") or "Kiritilmagan",
            phone_formatted,
            c.get("campaign", "Umumiy"),
            c.get("source", "Direct"),
            status_str,
            is_fol_str,
            (c.get("ai_summary") or "").replace("\n", " "),
            (c.get("last_message") or "").replace("\n", " "),
            c.get("manager_name", ""),
            (c.get("manager_comment") or "").replace("\n", " "),
            created_at,
            c.get("instagram_id"),
            ig_url
        ])
    
    output.seek(0)
    filename = f"instagram_lidlar_{time.strftime('%Y%m%d_%H%M')}.csv"
    return StreamingResponse(
        iter([output.getvalue().encode('utf-8-sig')]),
        media_type="text/csv; charset=utf-8-sig",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )
