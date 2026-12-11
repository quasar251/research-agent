"""Manual smoke check -- NOT collected by pytest.

Run by hand once ``.env`` holds real credentials (it calls live providers and
will bill the account)::

    uv run python tests/manual/llm_smoke.py

Kept out of the offline suite on purpose; ``backend/smoke_test.py`` covers the
HTTP adaptor end-to-end with mocks or a local server.
"""

from backend.config.config import Config
from backend.utils.llm import create_chat_completion
import asyncio
from dotenv import load_dotenv
load_dotenv()

async def main():
    cfg = Config()

    try:
        report = await create_chat_completion(
            model=cfg.smart_llm_model,
            messages = [{"role": "user", "content": "sup?"}],
            temperature=0.35,
            llm_provider=cfg.smart_llm_provider,
            stream=True,
            max_tokens=cfg.smart_token_limit,
            llm_kwargs=cfg.llm_kwargs
        )
    except Exception as e:
        print(f"Error in calling LLM: {e}")

# Run the async function
asyncio.run(main())