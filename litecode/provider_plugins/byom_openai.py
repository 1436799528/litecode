"""BYOM plugin: generic OpenAI-compatible endpoint (bring your own model).

Registered as provider ``openai``. Point it anywhere via env:
    OPENAI_API_KEY=...  OPENAI_BASE_URL=https://your-gateway/v1  OPENAI_MODEL=...
Works with OpenAI, Azure OpenAI gateways, Together/Groq-style relays,
llama.cpp servers, LM Studio, Ollama's OpenAI shim — anything that
speaks POST /chat/completions. (Ollama/LM Studio also have keyless
built-in presets; this plugin is the generic template to copy.)
"""


def register_providers():
    return {
        "openai": {
            "model": "gpt-4o-mini",
            "model_env": "OPENAI_MODEL",
            "default_model": "gpt-4o-mini",
            "base_url": "https://api.openai.com/v1",
            "base_url_env": "OPENAI_BASE_URL",
            "default_base_url": "https://api.openai.com/v1",
            "api_key_env": "OPENAI_API_KEY",
            "protocol": "openai",
        }
    }
