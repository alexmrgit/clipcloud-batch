import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(__file__))
# keep saved keys and the recent list of the tests away from the real config folder
os.environ["CLIPCLOUD_BATCH_CONFIG"] = tempfile.mkdtemp(prefix="clipcloud-batch-test-")
for name in ("CLIPCLOUD_API_KEY", "API_MARKET_KEY", "APIFY_TOKEN", "CLIPCLOUD_SOFT_ID", "CLIPCLOUD_BASE_URL"):
    os.environ.pop(name, None)
