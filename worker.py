# -*- coding: utf-8 -*-

import os
import asyncio
import psycopg2
from datetime import datetime
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import AuthKeyDuplicatedError, AuthKeyError
import requests
from dotenv import load_dotenv

load_dotenv()

API_ID   = int(os.getenv('API_ID'))
API_HASH = os.getenv('API_HASH')
DATABASE_URL   = os.getenv('DATABASE_URL')
GROQ_API_KEY   = os.getenv('GROQ_API_KEY')
MAIN_BOT_TOKEN = os.getenv('MAIN_BOT_TOKEN')

print(f"[BOOT] GROQ_API_KEY present: {bool(GROQ_API_KEY)}")

# ════════════════════════════════════════════
# GROQ  —  tries multiple models if one fails
# ════════════════════════════════════════════

GROQ_MODELS = [
    "llama-3.3-70b-versatile",
    "llama3-70b-8192",
    "llama3-8b-8192",
    "mixtral-8x7b-32768",
]

def call_groq(system_prompt, history, user_text):
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json"
    }

    messages = [{"role": "system", "content": system_prompt}]
    messages += history
    messages.append({"role": "user", "content": user_text})

    for model in GROQ_MODELS:
        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": 250,
            "temperature": 0.7
        }
        try:
            print(f"[Groq] Trying model={model} | msg={user_text[:50]}")
            r = requests.post(url, headers=headers, json=payload, timeout=20)
            data = r.json()
            if "choices" in data:
                reply = data["choices"][0]["message"]["content"].strip()
                history.append({"role": "user",      "content": user_text})
                history.append({"role": "assistant",  "content": reply})
                print(f"[Groq] OK ({model}): {reply[:80]}")
                return reply
            else:
                print(f"[Groq] Error ({model}): {data}")
        except Exception as e:
            print(f"[Groq] Exception ({model}): {e}")

    print("[Groq] All models failed — using fallback reply")
    return None


# ════════════════════════════════════════════
# DATABASE
# ════════════════════════════════════════════

def get_conn():
    return psycopg2.connect(DATABASE_URL, sslmode='require')

def get_all_active_sellers():
    conn = get_conn(); c = conn.cursor()
    c.execute('''
        SELECT user_id, session_string, price_list, business_name,
               greeting_msg, auto_reply, subscription_expiry, api_id, api_hash
        FROM reply_users
        WHERE session_string IS NOT NULL
          AND subscription_expiry IS NOT NULL
    ''')
    rows = c.fetchall(); conn.close()
    now = datetime.now()
    return [r for r in rows
            if r[6] and now < datetime.strptime(r[6], '%Y-%m-%d %H:%M:%S')]

def get_seller_config(user_id):
    conn = get_conn(); c = conn.cursor()
    c.execute('''
        SELECT auto_reply, price_list, business_name, greeting_msg, subscription_expiry
        FROM reply_users WHERE user_id=%s
    ''', (user_id,))
    r = c.fetchone(); conn.close(); return r

def save_lead(seller_id, customer_id, name, username, message, reply):
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute('''
            INSERT INTO reply_leads
              (seller_id, customer_id, customer_name, customer_username, message, bot_reply, created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
        ''', (seller_id, customer_id, name, username, message, reply,
              datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        c.execute(
            'UPDATE reply_users SET total_leads = total_leads + 1 WHERE user_id=%s',
            (seller_id,))
        conn.commit(); conn.close()
    except Exception as e:
        print(f"[DB] save_lead error: {e}")

def notify_seller(seller_id, text):
    try:
        requests.post(
            f"https://api.telegram.org/bot{MAIN_BOT_TOKEN}/sendMessage",
            data={'chat_id': seller_id, 'text': text, 'parse_mode': 'HTML'},
            timeout=10)
    except Exception as e:
        print(f"[notify] {e}")


# ════════════════════════════════════════════
# CONVERSATION HISTORY
# ════════════════════════════════════════════

chat_histories = {}

DEFAULT_GREETING = (
    "Hi! 👋 Thanks for reaching out. "
    "The owner is currently unavailable but I'm here to help. "
    "What are you looking for today?"
)

def build_system_prompt(biz, price_list, greeting):
    biz      = biz or "this business"
    pl       = price_list or "Price list not configured yet."
    greeting = greeting or DEFAULT_GREETING
    return (
        f"You are the AI sales assistant for {biz}. The owner is offline.\n\n"
        f"When a customer messages for the FIRST time, greet them:\n"
        f"{greeting}\n\n"
        f"PRICE LIST — use ONLY these, never invent prices:\n"
        f"{pl}\n\n"
        f"RULES:\n"
        f"- Answer price questions using the list above\n"
        f"- If not in the list, say the owner will follow up\n"
        f"- Be friendly and concise\n"
        f"- Max 80 words per reply\n"
        f"- 1-2 emojis naturally\n"
        f"- Reply in the same language as the customer"
    )


# ════════════════════════════════════════════
# SELLER SESSION
# ════════════════════════════════════════════

active_clients = {}

async def run_seller_session(seller_id, session_str, api_id, api_hash):
    """
    Runs one seller's Telethon userbot session.
    Handles AuthKeyDuplicatedError by waiting and retrying — this happens when
    Railway restarts and two instances briefly share the same session.
    """
    if seller_id in active_clients:
        print(f"[skip] Seller {seller_id} already has an active client")
        return

    use_api_id   = api_id   or API_ID
    use_api_hash = api_hash or API_HASH

    retries = 0
    max_retries = 10

    while retries < max_retries:
        print(f"\n[+] Seller {seller_id} — connecting (attempt {retries + 1})")

        client = TelegramClient(
            StringSession(session_str),
            use_api_id,
            use_api_hash,
            # Prevent simultaneous-IP conflicts by using a single connection
            connection_retries=3,
            auto_reconnect=True,
        )

        try:
            await client.connect()

            if not await client.is_user_authorized():
                print(f"[!] Seller {seller_id} — session expired, stopping")
                return   # no point retrying an invalid session

            me = await client.get_me()
            active_clients[seller_id] = client
            retries = 0   # reset on success
            print(f"[✓] Seller {seller_id} ({me.first_name}) CONNECTED")

            # ── Message handler ──────────────────────────────────────
            @client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
            async def on_message(event):
                try:
                    user_text = (event.message.text or '').strip()
                    if not user_text:
                        return

                    sender        = await event.get_sender()
                    customer_id   = sender.id
                    customer_name = (getattr(sender, 'first_name', '') or '').strip() or "Customer"
                    customer_uname = getattr(sender, 'username', '') or ''

                    print(f"\n[MSG] {customer_name}: {user_text}")

                    cfg = get_seller_config(seller_id)
                    if not cfg:
                        print(f"[!] No config for seller {seller_id}"); return

                    auto_reply_on, pl, biz, greet, sub_expiry = cfg
                    print(f"[CFG] auto_reply={auto_reply_on} | biz='{biz}'")

                    if not sub_expiry: return
                    if datetime.now() >= datetime.strptime(sub_expiry, '%Y-%m-%d %H:%M:%S'):
                        print("[!] Subscription expired"); return

                    if not auto_reply_on:
                        print("[~] Bot is OFF — skipping reply"); return

                    key = (seller_id, customer_id)
                    if key not in chat_histories:
                        chat_histories[key] = []

                    system = build_system_prompt(biz, pl, greet)

                    loop  = asyncio.get_event_loop()
                    reply = await loop.run_in_executor(
                        None, call_groq,
                        system, chat_histories[key], user_text
                    )

                    if not reply:
                        reply = (
                            f"Hi! 👋 Thanks for contacting {biz or 'us'}. "
                            f"The owner will get back to you shortly!"
                        )

                    await event.reply(reply)
                    print(f"[SENT] {reply[:80]}")

                    save_lead(seller_id, customer_id,
                              customer_name, customer_uname,
                              user_text, reply)

                    notify_seller(
                        seller_id,
                        f"📩 <b>New Lead!</b>\n\n"
                        f"👤 <b>{customer_name}</b>"
                        f"{' (@' + customer_uname + ')' if customer_uname else ''}\n\n"
                        f"💬 <b>Customer:</b> {user_text[:200]}\n\n"
                        f"🤖 <b>Bot:</b> {reply[:200]}"
                    )

                except Exception as e:
                    print(f"[!] on_message error: {e}")
                    import traceback; traceback.print_exc()

            # ── Keep-alive ping every 4 minutes ──────────────────────
            async def keep_alive():
                while client.is_connected():
                    await asyncio.sleep(240)
                    try:
                        await client.get_me()
                        print(f"[ping] Seller {seller_id} — alive")
                    except Exception as e:
                        print(f"[ping] Seller {seller_id} — ping failed: {e}")
                        break

            asyncio.create_task(keep_alive())
            print(f"[✓] Seller {seller_id} — listening for messages")
            await client.run_until_disconnected()

        # ── AuthKeyDuplicatedError: two Railway instances used same session ──
        # Wait 60 s so the old instance fully terminates, then retry.
        except AuthKeyDuplicatedError:
            print(f"[!] Seller {seller_id} — AuthKeyDuplicated (two instances). "
                  f"Waiting 60s before retry...")
            active_clients.pop(seller_id, None)
            try: await client.disconnect()
            except: pass
            await asyncio.sleep(60)
            retries += 1
            continue   # skip the normal wait below

        except AuthKeyError:
            print(f"[!] Seller {seller_id} — AuthKey invalid, stopping")
            return

        except OSError as e:
            print(f"[!] Seller {seller_id} — OSError: {e}")

        except Exception as e:
            print(f"[!] Seller {seller_id} — session error: {e}")
            import traceback; traceback.print_exc()

        finally:
            active_clients.pop(seller_id, None)
            try: await client.disconnect()
            except: pass

        retries += 1
        wait = min(30 * retries, 300)
        print(f"[~] Seller {seller_id} — retrying in {wait}s ({retries}/{max_retries})")
        await asyncio.sleep(wait)

    print(f"[-] Seller {seller_id} — max retries reached, giving up")


# ════════════════════════════════════════════
# WATCHDOG — checks every 30 s
# ════════════════════════════════════════════

async def watchdog():
    print("✓ Watchdog started — polling every 30s")
    while True:
        try:
            sellers = get_all_active_sellers()
            print(f"[watchdog] {len(sellers)} seller(s) in DB")

            for s in sellers:
                sid          = s[0]
                session_str  = s[1]
                seller_api_id   = s[7]
                seller_api_hash = s[8]

                if sid not in active_clients:
                    print(f"[watchdog] Launching seller {sid}")
                    asyncio.create_task(
                        run_seller_session(sid, session_str, seller_api_id, seller_api_hash)
                    )

            # Disconnect sellers whose subscription expired
            now = datetime.now()
            for sid in list(active_clients.keys()):
                cfg = get_seller_config(sid)
                if not cfg or not cfg[4]:
                    continue
                if now >= datetime.strptime(cfg[4], '%Y-%m-%d %H:%M:%S'):
                    print(f"[watchdog] Seller {sid} expired — disconnecting")
                    try: await active_clients[sid].disconnect()
                    except: pass
                    active_clients.pop(sid, None)

        except Exception as e:
            print(f"[watchdog] Error: {e}")

        await asyncio.sleep(30)


# ════════════════════════════════════════════
# ENTRY POINT
# ════════════════════════════════════════════

async def main():
    print("═" * 50)
    print(" Uzeron ReplyBot Worker — Groq Edition")
    print("═" * 50)
    await watchdog()

if __name__ == '__main__':
    asyncio.run(main())
