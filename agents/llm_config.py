"""
agents/llm_config.py: shared LLM client settings.

GROQ_MAX_RETRIES: the Groq SDK retries 429 (rate limit) and transient 5xx
errors with exponential backoff, honouring Retry-After. The default is 2,
which is not enough on the free tier when the 8-incident eval runs back to
back; a rate-limited call then fails the whole incident.
"""
from __future__ import annotations

import os

GROQ_MAX_RETRIES = int(os.getenv("GROQ_MAX_RETRIES", "6"))
