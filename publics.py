# ID каналов-источников (число из @getidsbot) или @username после подписки.
# Рекомендации: см. SOURCES_RECOMMENDED.md
# Аккаунт user-сессии должен быть подписан на канал.

SOURCE_CHANNEL_IDS = [
    1132449125,
    2764811880,
    1365921811,
    1139279533,
    1367274389,
    1401233757,
    1478180526,
    1563091531,
    1612229506,
    2285160337,
    '@FabrizioRomanoTG',
    '@RM4ArabOfficial',
    '@Footbal_Transfers',
]


def channel_id_variants(channel_id: int | str) -> set[int | str]:
    """Все формы id, которыми Telegram может оперировать."""
    if isinstance(channel_id, str):
        value = channel_id.strip()
        if value.startswith('@'):
            return {value}
        channel_id = int(value)

    variants: set[int | str] = {channel_id}

    if channel_id > 0:
        variants.add(int(f'-100{channel_id}'))
    elif str(channel_id).startswith('-100'):
        variants.add(int(str(channel_id)[4:]))

    return variants


def bare_channel_id(channel_id: int) -> int | None:
    if channel_id > 0:
        return channel_id
    text = str(channel_id)
    if text.startswith('-100'):
        return int(text[4:])
    return None


async def resolve_source_channels(client, raw_ids: list[int | str]) -> list:
    """
    Находит каналы: сначала среди ваших диалогов (подписки),
    затем через get_entity и ссылку t.me/c/ID/1.
    """
    dialog_index: dict[int | str, object] = {}

    async for dialog in client.iter_dialogs():
        if dialog.is_user:
            continue
        entity = dialog.entity
        keys = {dialog.id, getattr(entity, 'id', None)}
        bare = bare_channel_id(dialog.id)
        if bare is not None:
            keys.add(bare)
        for key in keys:
            if key is not None:
                dialog_index[key] = entity

    resolved = []
    missing = []

    for raw_id in raw_ids:
        entity = None
        variants = channel_id_variants(raw_id)

        for variant in variants:
            if variant in dialog_index:
                entity = dialog_index[variant]
                break

        if entity is None:
            for variant in variants:
                try:
                    entity = await client.get_entity(variant)
                    break
                except (ValueError, TypeError):
                    continue

        if entity is None:
            bare = bare_channel_id(
                raw_id if isinstance(raw_id, int) else int(str(raw_id).lstrip('@'))
            )
            if bare is not None:
                try:
                    entity = await client.get_entity(f'https://t.me/c/{bare}/1')
                except Exception:
                    pass

        if entity is None:
            missing.append(raw_id)
        else:
            resolved.append(entity)

    if missing:
        raise RuntimeError(
            'Не удалось найти каналы (подпишитесь на них этим аккаунтом '
            f'и перезапустите): {missing}'
        )

    return resolved
