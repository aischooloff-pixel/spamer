"""
TG Sender Core — library version.
Вызывается FastAPI; логи через async callback; поддерживает отмену.
Adaptive cooldowns + burst mode для максимальной скорости.
"""
import asyncio, io, json, os, random, re, logging
from datetime import date
from pathlib import Path
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.chatlists import CheckChatlistInviteRequest
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest, ReadHistoryRequest, GetHistoryRequest,
)
from telethon.tl.types import (
    DialogFilter, Channel, Chat,
    MessageMediaWebPage, MessageMediaDocument, MessageMediaPhoto,
    DocumentAttributeSticker, DocumentAttributeVideo,
    DocumentAttributeFilename,
)
from telethon.errors import (
    FloodWaitError, PeerFloodError, UserPrivacyRestrictedError,
    ChatWriteForbiddenError, ChannelPrivateError,
    InviteHashExpiredError, InviteHashInvalidError,
    ChatSendMediaForbiddenError, SlowModeWaitError,
)
from telethon.errors.rpcerrorlist import RPCError

# ── Invisible chars for text uniquification ───────────────────────────────
_INVISIBLE = ["\u200b", "\u200c", "\u200d", "\u2060"]

# ── Adaptive Cooldown ─────────────────────────────────────────────────────
class AdaptiveCooldown:
    """
    Автоматически снижает задержку при успехах и повышает при ошибках.
    - На каждые 5 успехов подряд: -15% от базы (мин 50%)
    - На каждую ошибку: +100% штраф (макс 300%)
    - Burst mode: первые burst_size сообщений идут с burst_delay
    """
    def __init__(self, pool: list, burst_size: int = 3, burst_delay: int = 12):
        self.pool       = pool
        self.burst_size = burst_size
        self.burst_delay = burst_delay
        self.streak     = 0
        self.penalty    = 1.0
        self.burst_count = 0

    def next(self) -> float:
        # Burst: первые burst_size в серии идут быстро
        if self.burst_size > 0 and self.burst_count < self.burst_size:
            self.burst_count += 1
            delay = self.burst_delay * random.uniform(0.8, 1.2)
            return max(5, delay)
        # После burst — сброс burst счётчика, обычный cooldown
        self.burst_count = 0
        base    = random.choice(self.pool)
        factor  = max(0.50, 1.0 - (self.streak // 5) * 0.15)
        jitter  = random.uniform(0.75, 1.25)
        return max(8, int(base * factor * self.penalty * jitter))

    def on_success(self):
        self.streak += 1
        self.penalty = max(0.8, self.penalty * 0.9)

    def on_error(self):
        self.streak = 0
        self.burst_count = 0
        self.penalty = min(3.0, self.penalty * 2.0)

    def on_flood(self, seconds: int):
        self.streak = 0
        self.burst_count = 0
        self.penalty = min(3.0, self.penalty * 1.5)

# ── Helpers ───────────────────────────────────────────────────────────────
def _peer_display(e) -> str:
    if hasattr(e, "title") and e.title: return e.title
    if hasattr(e, "username") and e.username: return f"@{e.username}"
    parts = [getattr(e, "first_name", "") or "", getattr(e, "last_name", "") or ""]
    return " ".join(p for p in parts if p) or str(getattr(e, "id", e))

def _uniquify(raw: str) -> str:
    return (raw + random.choice(_INVISIBLE)) if raw else raw

def _typing_duration(text: str) -> float:
    if not text: return random.uniform(1.5, 3.0)
    cps = random.uniform(3.5, 6.5)
    return min(12.0, len(text) / cps + random.uniform(0.5, 2.5))

def _extract_slug(v: str):
    m = re.search(r"t\.me/addlist/([A-Za-z0-9_-]+)", v)
    return m.group(1) if m else None

def _parse_post_link(link: str):
    link = link.rstrip("/")
    m = re.search(r"t\.me/c/(\d+)/(\d+)", link)
    if m: return int(f"-100{m.group(1)}"), int(m.group(2))
    m = re.search(r"t\.me/([^/]+)/(\d+)", link)
    if m: return m.group(1), int(m.group(2))
    raise ValueError(f"Cannot parse post link: {link}")

def _is_photo(msg): return isinstance(getattr(msg, "media", None), MessageMediaPhoto)
def _is_media_forbidden(e): return any(k in str(e).upper() for k in (
    "CHAT_SEND_MEDIA_FORBIDDEN","CHAT_SEND_DOCS_FORBIDDEN",
    "CHAT_SEND_PHOTOS_FORBIDDEN","CHAT_SEND_VIDEOS_FORBIDDEN"))

def _get_mime(msg):
    m = getattr(msg, "media", None)
    if isinstance(m, MessageMediaDocument):
        d = getattr(m, "document", None)
        if d: return getattr(d, "mime_type", "application/octet-stream")
    return "application/octet-stream"

def _get_filename(msg):
    m = getattr(msg, "media", None)
    if isinstance(m, MessageMediaDocument):
        d = getattr(m, "document", None)
        if d:
            for a in getattr(d, "attributes", []):
                if isinstance(a, DocumentAttributeFilename): return a.file_name
    return "file"

# ── Auth flow ─────────────────────────────────────────────────────────────
_pending_auth: dict = {}   # aid -> {client, phone_code_hash, phone}

async def start_auth(aid: str, api_id: int, api_hash: str, phone: str, proxy=None) -> str:
    """Отправляет код подтверждения. Сохраняет клиент по aid."""
    client = TelegramClient(StringSession(), api_id, api_hash, proxy=proxy)
    await client.connect()
    result = await client.send_code_request(phone)
    # Если уже был pending — дисконнектим старый
    old = _pending_auth.get(aid)
    if old:
        try: await old["client"].disconnect()
        except Exception: pass
    _pending_auth[aid] = {
        "client": client,
        "phone_code_hash": result.phone_code_hash,
        "phone": phone,
    }
    return result.phone_code_hash

async def verify_code(aid: str, code: str, password: str = None) -> str:
    """Подтверждает код по aid. Возвращает session_string."""
    data = _pending_auth.get(aid)
    if not data:
        raise RuntimeError("No pending auth — request a new code first")
    client: TelegramClient = data["client"]
    phone = data["phone"]
    phone_code_hash = data["phone_code_hash"]
    try:
        await client.sign_in(phone, code, phone_code_hash=phone_code_hash)
    except Exception as e:
        err = str(e)
        if "SESSION_PASSWORD_NEEDED" in err or "two-steps" in err.lower():
            if not password:
                raise RuntimeError("2FA_REQUIRED")
            await client.sign_in(password=password)
        elif "PHONE_CODE_INVALID" in err:
            raise RuntimeError("Wrong code, try again")
        elif "PHONE_CODE_EXPIRED" in err:
            _pending_auth.pop(aid, None)
            raise RuntimeError("Code expired — request a new one")
        else:
            raise RuntimeError(err)
    session_str = client.session.save()
    await client.disconnect()
    _pending_auth.pop(aid, None)
    return session_str

# ── Folder resolvers ──────────────────────────────────────────────────────
async def _resolve_shared(client, slug, log):
    await log("info", f"[addlist] slug={slug!r}")
    try:
        result = await client(CheckChatlistInviteRequest(slug=slug))
    except (InviteHashExpiredError, InviteHashInvalidError) as e:
        await log("warning", f"Folder link invalid/expired: {e}")
        return []
    except Exception as e:
        await log("warning", f"Folder error: {e}")
        return []
    chats = list(result.chats)
    seen  = {c.id for c in chats}
    for peer in (getattr(result, "already_peers", []) or []):
        try:
            ent = await client.get_entity(peer)
            if ent.id not in seen:
                chats.append(ent); seen.add(ent.id)
        except Exception: pass
    await log("info", f"  -> {len(chats)} chats from shared folder")
    return chats

async def _resolve_local(client, folder_name, log):
    await log("info", f"[local folder] {folder_name!r}")
    try:
        resp = await client(GetDialogFiltersRequest())
    except Exception as e:
        await log("error", f"Cannot get filters: {e}")
        return []
    filters = getattr(resp, "filters", resp)
    matched, available = None, []
    for f in filters:
        if not isinstance(f, DialogFilter): continue
        raw = getattr(f, "title", "")
        t   = raw.text if hasattr(raw, "text") else str(raw)
        available.append(t)
        if t.lower() == folder_name.lower(): matched = f
    if not matched:
        await log("error", f"Folder {folder_name!r} not found. Available: {available}")
        return []
    chats = []
    for peer in getattr(matched, "include_peers", []):
        try: chats.append(await client.get_entity(peer))
        except Exception: pass
    await log("info", f"  -> {len(chats)} chats from local folder")
    return chats

async def _collect_chats(client, folders, log):
    all_chats, seen = [], set()
    for entry in folders:
        slug  = _extract_slug(entry)
        batch = await (_resolve_shared(client, slug, log) if slug else _resolve_local(client, entry, log))
        added = 0
        for c in batch:
            cid = getattr(c, "id", None)
            if cid and cid not in seen:
                seen.add(cid); all_chats.append(c); added += 1
        await log("info", f"  +{added} unique / total {len(all_chats)}")
    return all_chats

# ── Preflight ─────────────────────────────────────────────────────────────
FILTER_OK, FILTER_SKIP, FILTER_BANNED = "ok", "skip", "banned"
_slowmode: dict = {}

async def _preflight(client, entity):
    try:
        if isinstance(entity, Channel):
            full = await client.get_entity(entity)
            if getattr(full, "scam", False) or getattr(full, "fake", False):
                return FILTER_BANNED, "scam/fake"
            if getattr(full, "restricted", False):
                for r in (getattr(full, "restriction_reason", []) or []):
                    txt = (getattr(r, "reason","") + " " + getattr(r, "text","")).lower()
                    if not any(k in txt for k in ("age","location","country","geo")):
                        return FILTER_BANNED, "TG restricted"
            if getattr(full, "broadcast", False):
                from telethon.tl.functions.channels import GetParticipantRequest
                from telethon.tl.types import ChannelParticipantCreator, ChannelParticipantAdmin
                try:
                    me = await client.get_me()
                    p  = await client(GetParticipantRequest(channel=entity, participant=me))
                    if not isinstance(p.participant, (ChannelParticipantCreator, ChannelParticipantAdmin)):
                        return FILTER_SKIP, "not admin in channel"
                except Exception: return FILTER_SKIP, "not admin in channel"
            dbr = getattr(full, "default_banned_rights", None)
            if dbr and getattr(dbr, "send_messages", False):
                return FILTER_SKIP, "send_messages banned"
            sm = getattr(full, "slowmode_seconds", 0) or 0
            if sm > 0: _slowmode[entity.id] = sm
        elif isinstance(entity, Chat):
            if getattr(entity, "left", False) or getattr(entity, "kicked", False) or getattr(entity, "deactivated", False):
                return FILTER_BANNED, "left/kicked/deactivated"
            dbr = getattr(entity, "default_banned_rights", None)
            if dbr and getattr(dbr, "send_messages", False):
                return FILTER_SKIP, "send_messages banned"
        return FILTER_OK, ""
    except Exception as e:
        return FILTER_SKIP, str(e)

# ── Send ──────────────────────────────────────────────────────────────────
async def _mark_read(client, entity):
    try: await client(ReadHistoryRequest(peer=entity, max_id=0))
    except Exception: pass

async def _do_send(client, target, source_msg, media_bytes, unique_text):
    entities = source_msg.entities or []
    media    = source_msg.media
    if isinstance(media, MessageMediaWebPage):
        await client.send_message(target, message=unique_text,
                                  formatting_entities=entities, link_preview=True)
        return "text_preview"
    has_media = (media_bytes is not None) or (bool(media) and not isinstance(media, MessageMediaWebPage))
    if has_media:
        try:
            is_sticker = is_video = False
            if isinstance(media, MessageMediaDocument):
                doc = getattr(media, "document", None)
                if doc:
                    attrs = getattr(doc, "attributes", [])
                    is_sticker = any(isinstance(a, DocumentAttributeSticker) for a in attrs)
                    is_video   = any(isinstance(a, DocumentAttributeVideo)   for a in attrs)
            cap, cap_e = ("", []) if is_sticker else (unique_text, entities)
            if media_bytes is not None:
                buf = io.BytesIO(media_bytes)
                buf.name = "photo.jpg" if _is_photo(source_msg) else _get_filename(source_msg)
                await client.send_file(target, file=buf, caption=cap,
                                       formatting_entities=cap_e, force_document=False,
                                       mime_type=_get_mime(source_msg),
                                       supports_streaming=is_video)
            else:
                await client.send_file(target, file=media, caption=cap,
                                       formatting_entities=cap_e, force_document=False,
                                       supports_streaming=is_video)
            return "media"
        except (ChatSendMediaForbiddenError, RPCError) as e:
            if isinstance(e, ChatSendMediaForbiddenError) or _is_media_forbidden(e):
                if unique_text.strip():
                    await client.send_message(target, message=unique_text,
                                              formatting_entities=entities)
                    return "text_fallback"
                return "skipped"
            raise
    await client.send_message(target, message=unique_text,
                              formatting_entities=entities, link_preview=True)
    return "text"

# ── Distraction ───────────────────────────────────────────────────────────
async def _distract(client, dialogs):
    if not dialogs or random.random() > 0.25: return
    ent = random.choice(dialogs)
    try:
        await client(GetHistoryRequest(peer=ent, limit=random.randint(3,10),
                                       offset_date=None, offset_id=0,
                                       max_id=0, min_id=0, add_offset=0, hash=0))
        await asyncio.sleep(random.uniform(0.8, 2.5))
    except Exception: pass

# ── Main campaign runner ──────────────────────────────────────────────────
async def run_campaign(config: dict, log_cb, stop_event: asyncio.Event) -> dict:
    """
    config keys: api_id, api_hash, session_string, post_link, folders,
                 cooldowns, max_errors, daily_limit, warmup,
                 burst_size, burst_delay, proxy_str
    log_cb: async (level, message)
    """
    async def log(level, msg): await log_cb(level, msg)

    api_id   = int(config["api_id"])
    api_hash = config["api_hash"]
    sess_str = config["session_string"]
    folders  = [f.strip() for f in config.get("folders","").split(",") if f.strip()]
    pool     = [int(x) for x in str(config.get("cooldowns","20,30,45")).split(",")
                if x.strip().isdigit()] or [30]
    max_errors  = int(config.get("max_errors", 5))
    daily_limit = int(config.get("daily_limit", 0))
    burst_size  = int(config.get("burst_size", 3))
    burst_delay = int(config.get("burst_delay", 12))
    post_link   = config["post_link"]

    device_profiles = [
        {"device_model":"iPhone 14 Pro","system_version":"iOS 17.2","app_version":"10.3.2","lang_code":"ru","system_lang_code":"ru-RU"},
        {"device_model":"Samsung Galaxy S23","system_version":"Android 14","app_version":"10.3.1","lang_code":"ru","system_lang_code":"ru-RU"},
        {"device_model":"Xiaomi 13","system_version":"Android 13","app_version":"10.2.7","lang_code":"ru","system_lang_code":"ru-RU"},
    ]
    dev = random.choice(device_profiles)

    proxy = None
    proxy_str = config.get("proxy_str","").strip()
    if proxy_str:
        try:
            import socks
            m = re.match(r"(socks5|socks4|http)://(?:([^:@]+):([^@]+)@)?([^:]+):(\d+)", proxy_str, re.I)
            if m:
                proxy = {"proxy_type": {"socks5":socks.SOCKS5,"socks4":socks.SOCKS4,"http":socks.HTTP}[m.group(1).lower()],
                         "addr":m.group(4),"port":int(m.group(5)),
                         "username":m.group(2),"password":m.group(3),"rdns":True}
        except Exception as e:
            await log("warning", f"Proxy parse error: {e}")

    stats = {"success":0,"failed":0,"total":0,"skipped":0}
    cd    = AdaptiveCooldown(pool, burst_size, burst_delay)

    client = TelegramClient(StringSession(sess_str), api_id, api_hash,
                            device_model=dev["device_model"],
                            system_version=dev["system_version"],
                            app_version=dev["app_version"],
                            lang_code=dev["lang_code"],
                            system_lang_code=dev["system_lang_code"],
                            proxy=proxy)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            await log("error", "Session not authorized. Re-authenticate.")
            return stats
        me = await client.get_me()
        await log("info", f"Logged in: {me.first_name} (@{me.username})")

        # Warmup
        if config.get("warmup", True):
            await log("info", "Warmup: reading recent chats...")
            try:
                dialogs = await client.get_dialogs(limit=20)
                for d in random.sample(dialogs, min(4, len(dialogs))):
                    try:
                        await client(GetHistoryRequest(peer=d.entity, limit=random.randint(3,10),
                                                       offset_date=None, offset_id=0,
                                                       max_id=0, min_id=0, add_offset=0, hash=0))
                        await asyncio.sleep(random.uniform(1.5, 4.0))
                    except Exception: pass
            except Exception as e:
                await log("warning", f"Warmup error: {e}")

        # Collect chats
        await log("info", "Collecting chats from folders...")
        chats = await _collect_chats(client, folders, log)
        if not chats:
            await log("error", "No chats found. Check FOLDERS config.")
            return stats
        random.shuffle(chats)

        # Preflight
        await log("info", f"Pre-flight filtering {len(chats)} chats...")
        ok_chats = []
        pf_stats = {FILTER_OK:0, FILTER_SKIP:0, FILTER_BANNED:0}
        for i, chat in enumerate(chats):
            if stop_event.is_set(): break
            result, reason = await _preflight(client, chat)
            pf_stats[result] = pf_stats.get(result, 0) + 1
            name = _peer_display(chat)
            sm = _slowmode.get(getattr(chat,"id",None), 0)
            sm_s = f" [slowmode {sm}s]" if sm else ""
            if result == FILTER_OK:
                ok_chats.append(chat)
                await log("info", f"  OK  {name}{sm_s}")
            elif result == FILTER_BANNED:
                await log("warning", f"  TG BANNED  {name} ({reason})")
            else:
                await log("warning", f"  SKIP  {name} ({reason})")
            await asyncio.sleep(random.uniform(0.2, 0.5))
        await log("info", f"Preflight done: PASS={pf_stats[FILTER_OK]} SKIP={pf_stats[FILTER_SKIP]} BANNED={pf_stats[FILTER_BANNED]}")

        if not ok_chats:
            await log("error", "No chats passed preflight.")
            return stats

        stats["total"] = len(ok_chats)

        # Load source post
        await log("info", f"Fetching post: {post_link}")
        ch_ref, msg_id = _parse_post_link(post_link)
        src_ent = await client.get_entity(ch_ref)
        source_msg = await client.get_messages(src_ent, ids=msg_id)
        if not source_msg:
            await log("error", "Post not found — check POST_LINK")
            return stats
        await log("info", f"Post loaded: {len(source_msg.message or '')} chars, media={'yes' if source_msg.media else 'no'}")

        # Download media
        media_bytes = None
        if source_msg.media and not isinstance(source_msg.media, MessageMediaWebPage):
            try:
                buf = io.BytesIO()
                await client.download_media(source_msg, file=buf)
                buf.seek(0); media_bytes = buf.read()
                await log("info", f"Media downloaded: {len(media_bytes):,} bytes")
            except Exception as e:
                await log("warning", f"Media download failed: {e}")

        # Distraction dialogs
        try: distract_dialogs = [d.entity for d in await client.get_dialogs(limit=30)]
        except Exception: distract_dialogs = []

        consecutive_errors = 0
        daily_count = 0

        await log("info", f"Starting broadcast to {len(ok_chats)} chats...")

        for idx, chat in enumerate(ok_chats):
            if stop_event.is_set():
                await log("info", "Stopped by user.")
                break
            if daily_limit > 0 and daily_count >= daily_limit:
                await log("warning", f"Daily limit {daily_limit} reached.")
                break

            name = _peer_display(chat)
            chat_id = getattr(chat, "id", None)

            await log("info", f"[{idx+1}/{len(ok_chats)}] -> {name}")
            await _distract(client, distract_dialogs)

            # Slow mode wait
            sm = _slowmode.get(chat_id, 0)
            if sm > 0:
                wait = sm + random.randint(3, 8)
                await log("info", f"  [slowmode] waiting {wait}s...")
                await asyncio.sleep(wait)
            else:
                await asyncio.sleep(random.uniform(0.8, 2.5))

            await _mark_read(client, chat)
            await asyncio.sleep(random.uniform(0.3, 0.8))

            unique = _uniquify(source_msg.message or "")
            t_dur  = _typing_duration(source_msg.message or "")

            try:
                # Typing waves
                rem = t_dur
                while rem > 0:
                    chunk = min(rem, random.uniform(4.0, 8.0))
                    async with client.action(chat, "typing"):
                        await asyncio.sleep(chunk)
                    rem -= chunk
                    if rem > 0: await asyncio.sleep(random.uniform(0.2, 0.6))

                result = await _do_send(client, chat, source_msg, media_bytes, unique)

                if result == "skipped":
                    await log("warning", f"  SKIP [{name}] — no content to send")
                    stats["skipped"] += 1
                    consecutive_errors = 0
                else:
                    await log("success", f"  OK [{result}] -> {name}")
                    stats["success"] += 1
                    daily_count += 1
                    consecutive_errors = 0
                    cd.on_success()

            except PeerFloodError:
                await log("error", f"  PeerFloodError — pause 15 min...")
                cd.on_flood(900)
                stats["failed"] += 1
                consecutive_errors += 1
                await asyncio.sleep(900)

            except SlowModeWaitError as e:
                wait = e.seconds + random.randint(3, 8)
                await log("warning", f"  SlowMode {e.seconds}s — waiting {wait}s...")
                if chat_id: _slowmode[chat_id] = e.seconds
                cd.on_flood(e.seconds)
                await asyncio.sleep(wait)
                try:
                    unique2 = _uniquify(source_msg.message or "")
                    await _do_send(client, chat, source_msg, media_bytes, unique2)
                    await log("success", f"  OK (retry) -> {name}")
                    stats["success"] += 1; daily_count += 1; consecutive_errors = 0
                    cd.on_success()
                except Exception as e2:
                    await log("error", f"  Retry failed: {e2}")
                    stats["failed"] += 1; consecutive_errors += 1; cd.on_error()

            except FloodWaitError as e:
                wait = e.seconds + random.randint(5, 15)
                await log("warning", f"  FloodWait {e.seconds}s — waiting {wait}s...")
                cd.on_flood(e.seconds)
                await asyncio.sleep(wait)
                try:
                    unique2 = _uniquify(source_msg.message or "")
                    await _do_send(client, chat, source_msg, media_bytes, unique2)
                    await log("success", f"  OK (retry) -> {name}")
                    stats["success"] += 1; daily_count += 1; consecutive_errors = 0
                    cd.on_success()
                except Exception as e2:
                    await log("error", f"  Retry failed: {e2}")
                    stats["failed"] += 1; consecutive_errors += 1; cd.on_error()

            except (UserPrivacyRestrictedError, ChatWriteForbiddenError, ChannelPrivateError) as e:
                await log("warning", f"  SKIP [{name}]: {type(e).__name__}")
                stats["skipped"] += 1; consecutive_errors = 0

            except Exception as e:
                await log("error", f"  ERROR [{name}]: {e}")
                stats["failed"] += 1; consecutive_errors += 1; cd.on_error()

            if consecutive_errors >= max_errors:
                await log("error", f"  {consecutive_errors} errors in a row — autostop. Check @SpamBot!")
                break

            if idx < len(ok_chats) - 1 and not stop_event.is_set():
                delay = cd.next()
                if random.random() < 0.08:
                    delay = random.randint(90, 240)
                    await log("info", f"  [break] {delay}s...")
                else:
                    await log("info", f"  [cooldown] {delay:.0f}s...")
                await asyncio.sleep(delay)

        await log("info", f"Done. OK:{stats['success']} FAIL:{stats['failed']} SKIP:{stats['skipped']} TOTAL:{stats['total']}")
    finally:
        try: await client.disconnect()
        except Exception: pass

    return stats
