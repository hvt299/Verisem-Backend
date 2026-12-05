FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# SEC-14: Render's proxy connects from a private address. With only 127.0.0.1 trusted, every
# user got the proxy's IP, so per-IP rate limits were shared by everyone. Private ranges are
# trusted (not "*": with "*" uvicorn takes the left-most X-Forwarded-For entry, which the
# client can forge; with networks it takes the right-most untrusted one, added by Render).
ENV FORWARDED_ALLOW_IPS="127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]