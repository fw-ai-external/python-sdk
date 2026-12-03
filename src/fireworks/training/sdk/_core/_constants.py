import httpx

RAW_RESPONSE_HEADER = "X-Stainless-Raw-Response"
OVERRIDE_CAST_TO_HEADER = "____stainless_override_cast_to"

# default timeout is 1 minute
DEFAULT_TIMEOUT = httpx.Timeout(timeout=60, connect=5.0)
DEFAULT_MAX_RETRIES = 10
DEFAULT_CONNECTION_LIMITS = httpx.Limits(max_connections=1000, max_keepalive_connections=20)

INITIAL_RETRY_DELAY = 0.5
MAX_RETRY_DELAY = 10.0

# Sent on every trainer call, v1 calls included: this SDK speaks the training API v2. The gateway's v1 translator
# passes such calls through untranslated, so a v2-only trainer's 426 reaches this SDK and it returns to v2.
ACCEPT_TRAINING_API_HEADER = "X-Fireworks-Accept-Training-Api"
ACCEPT_TRAINING_API_VALUE = "v2"
