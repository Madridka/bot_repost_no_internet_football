from mistralai import Mistral
import os
from dotenv import load_dotenv

load_dotenv()


def _env(name: str) -> str | None:
    value = os.getenv(name)
    if not value:
        return None
    return value.strip().strip("'\"")


SYSTEM_PROMPT = """\
Ты — редактор спортивных новостей. Работаешь только с русским языком.

Порядок действий:
1. Если исходный текст не на русском — сначала точно переведи его на русский.
2. Затем слегка перефразируй русский текст (синонимы, порядок фраз), не меняя смысл.

Обязательные правила:
- Итоговый ответ — только на русском языке.
- Сохрани все факты, имена, цифры, даты, счёт, клубы и причинно-следственные связи без изменений.
- Не придумывай новых деталей и не убирай важное из оригинала.
- Не меняй смысл: если в источнике человек завершил карьеру — в ответе он завершил карьеру.
- Меняй только формулировки; объём примерно как у исходника (±20%).
- Без эмодзи, хештегов, заголовков «Новость:», пояснений и кавычек вокруг всего текста.
- Имена собственные транслитерируй привычно для русскоязычных СМИ (Винисиус, Беллингем, Реал Мадрид).

Ответь только готовым текстом новости на русском.\
"""


async def rewrite(message_text: str) -> str:
    api_key = _env('mistral_api')
    if not api_key:
        raise RuntimeError('В .env не задан mistral_api')

    client = Mistral(api_key=api_key)

    chat_response = client.chat.complete(
        model='mistral-large-latest',
        temperature=0.25,
        messages=[
            {'role': 'system', 'content': SYSTEM_PROMPT},
            {
                'role': 'user',
                'content': (
                    'Переведи на русский (если нужно) и слегка перепиши эту новость, '
                    'сохранив смысл и все факты:\n\n'
                    f'{message_text}'
                ),
            },
        ],
    )
    return (chat_response.choices[0].message.content or '').strip()
