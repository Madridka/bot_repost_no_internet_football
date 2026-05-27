from telethon import TelegramClient, events, Button
from telethon.errors import RPCError
from telethon.network import (
    ConnectionTcpMTProxyIntermediate,
    ConnectionTcpMTProxyRandomizedIntermediate,
)
from datetime import datetime as DT
from collections import defaultdict
import asyncio
import os
from urllib.parse import parse_qs, urlparse
from dotenv import load_dotenv

from neuro_rewrite import rewrite
from publics import SOURCE_CHANNEL_IDS, resolve_source_channels
from rss_feeds import rss_worker

load_dotenv()


def env(name: str) -> str | None:
    value = os.getenv(name)
    if not value:
        return None
    return value.strip().strip("'\"")


channel_b = '@za6715_65asjjvzyyq77_5'  # Паблик-прокладка (только текст)
channel_f = '@test_mops_e'  # основной паблик
# Подпись внизу поста в основном паблике (если пусто — подтянется title канала)
channel_f_title = env('CHANNEL_F_TITLE') or env('channel_f_title')

api_id = env('api_id')
api_hash = env('api_hash')
bot_token = env('bot_token') or env('token_bot')

SOURCE_SUFFIX = '\n\n— '
RECONNECT_DELAY = int(env('TG_RECONNECT_SECONDS') or '30')
RSS_REWRITE_BACKOFF_SECONDS = int(env('RSS_REWRITE_BACKOFF_SECONDS') or '300')

user_client: TelegramClient | None = None
bot_client: TelegramClient | None = None
bot_ready = False
rss_rewrite_backoff_until = 0.0

media_groups = defaultdict(list)
processing_tasks = {}

BUFFER_BUTTONS = [
    [Button.inline('✅ В основной паблик', b'publish')],
    [Button.inline('❌ Пропустить', b'skip')],
]


def log(msg: str):
    print(f'[{DT.now().strftime("%d.%m %H:%M:%S")}] {msg}')


def parse_mtproxy_tg_url(raw: str) -> tuple[str, int, str]:
    parsed = urlparse(raw)
    params = parse_qs(parsed.query)
    host = (params.get('server') or [None])[0]
    port = int((params.get('port') or ['443'])[0])
    secret_hex = (params.get('secret') or [None])[0]
    if not host or not secret_hex:
        raise ValueError(f'В MTProxy-ссылке нет server/secret: {raw}')
    secret_hex = str(secret_hex).strip().lower()
    if secret_hex.startswith('0x'):
        secret_hex = secret_hex[2:]
    return host, port, secret_hex


def _mtproxy_connection_class(secret_hex: str):
    mode = (env('MTPROXY_MODE') or 'auto').lower()
    if mode == 'intermediate':
        return ConnectionTcpMTProxyIntermediate
    if mode in ('randomized', 'random'):
        return ConnectionTcpMTProxyRandomizedIntermediate
    # auto: ee/dd — randomized; иначе пробуем randomized (типично для tg://)
    if secret_hex.startswith(('ee', 'dd')):
        return ConnectionTcpMTProxyRandomizedIntermediate
    return ConnectionTcpMTProxyRandomizedIntermediate


def build_proxy_settings() -> tuple[dict, str | None]:
    raw = env('proxy') or env('PROXY') or env('mtproxy')
    if not raw:
        return {}, None

    if raw.startswith('tg://'):
        host, port, secret = parse_mtproxy_tg_url(raw)
        conn_cls = _mtproxy_connection_class(secret)
        return {
            'connection': conn_cls,
            'proxy': (host, port, secret),
        }, f'MTProxy {host}:{port} ({conn_cls.__name__})'

    parsed = urlparse(raw)
    if parsed.scheme in ('socks5', 'socks4', 'http'):
        host = parsed.hostname
        port = parsed.port or 1080
        if not host:
            raise ValueError(f'Некорректный proxy в .env: {raw}')
        if parsed.username:
            proxy = (parsed.scheme, host, port, True, parsed.username, parsed.password or '')
        else:
            proxy = (parsed.scheme, host, port)
        return {'proxy': proxy}, f'{parsed.scheme}://{host}:{port}'

    raise ValueError(
        'proxy: socks5://host:port или tg://proxy?server=...&port=...&secret=...'
    )


def build_client_kwargs() -> dict:
    proxy_kw, _ = build_proxy_settings()
    return dict(
        api_id=int(api_id) if api_id else None,
        api_hash=api_hash,
        connection_retries=15,
        retry_delay=3,
        timeout=60,
        auto_reconnect=True,
        request_retries=5,
        system_version='5.15.10-CUSTOM',
        **proxy_kw,
    )


def create_clients():
    global user_client, bot_client
    kw = build_client_kwargs()
    user_client = TelegramClient('session', **kw)
    bot_client = TelegramClient('bot_session', **kw)


async def disconnect_clients():
    global bot_ready
    bot_ready = False
    for client, name in ((bot_client, 'bot'), (user_client, 'user')):
        if client is None:
            continue
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception as exc:
            log(f'Отключение {name}: {exc}')


def get_post_text(message) -> str:
    return (message.text or message.message or '').strip()


def format_buffer_message(rewrite_text: str, channel_name: str) -> str:
    return f'{rewrite_text}{SOURCE_SUFFIX}{channel_name}'


def extract_rewrite_text(buffer_text: str) -> str:
    if SOURCE_SUFFIX in buffer_text:
        return buffer_text.split(SOURCE_SUFFIX, 1)[0].strip()
    return buffer_text.strip()


def telegram_sender_available() -> bool:
    sender = bot_client if bot_ready else user_client
    return sender is not None and sender.is_connected()


def is_rate_limit_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return 'status 429' in text or 'rate limit' in text or 'rate_limited' in text


async def send_to_buffer(rewrite_text: str, channel_name: str):
    sender = bot_client if bot_ready else user_client
    if sender is None or not sender.is_connected():
        raise ConnectionError('Telegram не подключён — пост будет обработан после рестарта')
    message = format_buffer_message(rewrite_text, channel_name)
    kwargs = dict(link_preview=False)
    if bot_ready:
        kwargs['buttons'] = BUFFER_BUTTONS
    await sender.send_message(channel_b, message, **kwargs)
    hint = ' (кнопки)' if bot_ready else ' — ответьте /: на пост для публикации в основной'
    log(f'Текст в прокладке: {channel_name}{hint}')


def format_main_post(text: str) -> str:
    """Текст новости + название основного паблика внизу."""
    footer = channel_f_title or channel_f
    return f'{text.rstrip()}\n\n{footer}'


async def resolve_main_channel_title():
    global channel_f_title
    if channel_f_title or user_client is None:
        return
    entity = await user_client.get_entity(channel_f)
    channel_f_title = entity.title
    log(f'Подпись в основном паблике: {channel_f_title}')


async def publish_to_main(text: str, *, use_bot: bool = False):
    client = bot_client if use_bot and bot_ready else user_client
    if client is None or not client.is_connected():
        raise ConnectionError('Telegram не подключён')
    await client.send_message(channel_f, format_main_post(text), link_preview=False)
    log('Пост опубликован в основной паблик.')


async def handle_new_post(event):
    text = get_post_text(event.message)
    channel_name = event.chat.title or str(event.chat_id)
    log(f'Пост в «{channel_name}»: {len(text)} симв., out={event.message.out}')

    grouped_id = event.message.grouped_id
    if grouped_id:
        media_groups[grouped_id].append(event.message)
        if grouped_id in processing_tasks:
            processing_tasks[grouped_id].cancel()
        processing_tasks[grouped_id] = asyncio.create_task(
            process_media_group(grouped_id, channel_name)
        )
        return

    if not text:
        log(f'Пропуск — нет текста (только медиа/репост без подписи): {channel_name}')
        return

    try:
        rewrite_text = await rewrite(message_text=text)
        await send_to_buffer(rewrite_text, channel_name)
    except Exception as exc:
        log(f'Ошибка обработки: {exc}')


async def process_media_group(grouped_id, channel_name):
    await asyncio.sleep(2)

    group = sorted(media_groups[grouped_id], key=lambda msg: msg.id)
    text = get_post_text(group[0])

    if not text:
        log(f'Пропуск медиа-группы без текста: {channel_name}')
    else:
        try:
            rewrite_text = await rewrite(message_text=text)
            await send_to_buffer(rewrite_text, channel_name)
        except Exception as exc:
            log(f'Ошибка обработки группы: {exc}')

    del media_groups[grouped_id]
    del processing_tasks[grouped_id]


async def handle_publish_command(event):
    if bot_ready:
        return
    reply = await event.get_reply_message()
    if not reply:
        await event.reply('❌ Ответьте командой /: на сообщение с новостью.')
        return
    text = extract_rewrite_text(get_post_text(reply))
    if not text:
        await event.reply('❌ Нет текста для публикации.')
        return
    await publish_to_main(text)
    await event.reply('✅ Опубликовано в основной паблик.')


async def handle_buffer_choice(event):
    msg = await event.get_message()
    rewrite_text = extract_rewrite_text(get_post_text(msg))

    if event.data == b'publish':
        if not rewrite_text:
            await event.answer('❌ Нет текста для публикации.', alert=True)
            return
        await publish_to_main(rewrite_text, use_bot=True)
        await event.edit(get_post_text(msg), buttons=None)
        await event.answer('✅ Опубликовано в основной паблик.')
        log('Пост опубликован в основной паблик (кнопка).')
    else:
        await event.edit(f'{get_post_text(msg)}\n\n⏭ Пропущено', buttons=None)
        await event.answer('Пост пропущен.')


def register_handlers(source_entities, *, with_bot: bool):
    user_client.add_event_handler(
        handle_new_post,
        events.NewMessage(chats=source_entities),
    )
    user_client.add_event_handler(
        handle_publish_command,
        events.NewMessage(chats=channel_b, pattern=r'^/:$'),
    )
    if with_bot:
        bot_client.add_event_handler(
            handle_buffer_choice,
            events.CallbackQuery(pattern=b'publish|skip'),
        )


async def run_telegram_session():
    """Одна сессия Telegram; при падении — исключение наверх для рестарта."""
    global bot_ready

    if not api_id or not api_hash:
        raise RuntimeError('В .env нужны api_id и api_hash (my.telegram.org).')

    create_clients()

    log('Подключение user-сессии...')
    await user_client.start()
    log('User-сессия подключена.')
    await resolve_main_channel_title()

    if not SOURCE_CHANNEL_IDS:
        raise RuntimeError('Добавьте ID каналов в SOURCE_CHANNEL_IDS (publics.py).')

    source_entities = await resolve_source_channels(user_client, SOURCE_CHANNEL_IDS)
    for entity in source_entities:
        log(f'Слушаю: {entity.title} (id={entity.id})')

    if bot_token:
        try:
            log('Подключение бота...')
            await bot_client.start(bot_token=bot_token)
            bot_ready = True
            log('Бот подключён — в прокладке будут инлайн-кнопки.')
        except Exception as exc:
            log(f'Бот не подключился ({exc}). Используйте /: в ответ на пост в прокладке.')
    else:
        log('Нет bot_token/token_bot — только команда /: в прокладке.')

    register_handlers(source_entities, with_bot=bot_ready)

    _, proxy_label = build_proxy_settings()
    if proxy_label:
        log(f'Прокси: {proxy_label}')
    else:
        log('Прокси не задан.')

    log('Готов. Жду новые посты...')

    tasks = [user_client.run_until_disconnected()]
    if bot_ready:
        tasks.append(bot_client.run_until_disconnected())
    await asyncio.gather(*tasks)


async def handle_rss_item(text: str, source_label: str) -> bool:
    global rss_rewrite_backoff_until

    if not telegram_sender_available():
        log('RSS/WEB: Telegram недоступен, обработка отложена до восстановления подключения')
        return False

    now = asyncio.get_running_loop().time()
    if now < rss_rewrite_backoff_until:
        wait_sec = int(rss_rewrite_backoff_until - now)
        log(f'RSS/WEB: Mistral rate limit, пауза ещё {wait_sec}с')
        return False

    try:
        rewrite_text = await rewrite(message_text=text)
        await send_to_buffer(rewrite_text, source_label)
        return True
    except ConnectionError as exc:
        log(f'RSS/WEB: Telegram недоступен, обработка отложена: {exc}')
        return False
    except Exception as exc:
        if is_rate_limit_error(exc):
            rss_rewrite_backoff_until = (
                asyncio.get_running_loop().time() + RSS_REWRITE_BACKOFF_SECONDS
            )
            log(
                f'RSS/WEB: Mistral rate limit 429, пауза {RSS_REWRITE_BACKOFF_SECONDS}с: {exc}'
            )
            return False
        log(f'RSS/WEB: ошибка обработки: {exc}')
        return False


async def main():
    rss_off = (env('RSS_DISABLE') or '').lower() in ('1', 'true', 'yes', 'on')
    rss_task = None
    if not rss_off:
        rss_task = asyncio.create_task(
            rss_worker(on_new_item=handle_rss_item, log=log),
            name='rss_web_poller',
        )
        log('RSS/WEB-опрос запущен (отключить: RSS_DISABLE=1).')
    else:
        log('RSS/WEB отключён.')

    while True:
        try:
            await run_telegram_session()
            log(f'Telegram отключился. Повтор через {RECONNECT_DELAY}с...')
        except asyncio.CancelledError:
            raise
        except (RPCError, ConnectionError, OSError) as exc:
            err = str(exc)
            log(f'Telegram: сбой ({exc!r}). Повтор через {RECONNECT_DELAY}с')
            if 'MTPROTO_CLUSTER_INVALID' in err:
                log(
                    'MTProxy: перезапустите прокси в Telegram/VPN или попробуйте '
                    'proxy=socks5://127.0.0.1:ПОРТ и MTPROXY_MODE=intermediate в .env'
                )
        except Exception as exc:
            log(f'Telegram: неожиданная ошибка ({exc!r}). Повтор через {RECONNECT_DELAY}с')
        finally:
            await disconnect_clients()

        await asyncio.sleep(RECONNECT_DELAY)


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log('Остановка по Ctrl+C.')
