FROM python:3.11-slim

# рабочая директория внутри контейнера
WORKDIR /app

# копируем файлы проекта
COPY requirements.txt .
COPY repost.py .

# ставим зависимости
RUN pip install --no-cache-dir -r requirements.txt

# запускаем бота
CMD ["python", "repost.py"]