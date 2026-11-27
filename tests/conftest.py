import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Never touch the developer's trading.db: every test process gets its own throwaway database file.
os.environ["SQUAWK_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="squawk-tests-"), "test.db")

# Keep tests hermetic: never talk to a real key/config.
os.environ.pop("SQUAWK_API_KEY", None)
os.environ.pop("SQUAWK_DISABLED_SOURCES", None)
for _name in ("DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(_name, None)
