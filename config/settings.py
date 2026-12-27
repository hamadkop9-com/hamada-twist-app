import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID") or "0")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()

PROXY_URL = os.getenv("PROXY_URL", "").strip()
