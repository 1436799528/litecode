"""EXAMPLE provider plugin — copy me (rename without the leading _).

Two ways to register a provider:

1) Config-style (any OpenAI- or Anthropic-compatible HTTP endpoint):

    def register_providers():
        return {
            "mygateway": {
                "model": "some-model",
                "base_url": "https://gateway.example.com/v1",
                "api_key_env": "MYGATEWAY_API_KEY",
                "protocol": "openai",          # or "anthropic"
                # "extra_headers": {"X-Tenant": "lab"},
                # "requires_key": False,       # keyless local server
            }
        }

2) Callable-style (fully custom transport — local SDK, subprocess…):

    class MyProvider:
        name = "myprovider"
        def chat(self, messages, tools=None):
            ...  # return {"content": "...", "tool_calls": []}
            # tool_calls entries use the OpenAI shape:
            # {"id": "...", "type": "function",
            #  "function": {"name": "...", "arguments": "{...json...}"}}

    def register_providers():
        return [MyProvider()]
"""


def register_providers():
    return {
        "example": {
            "model": "example-model",
            "base_url": "https://example.invalid/v1",
            "api_key_env": "EXAMPLE_API_KEY",
            "protocol": "openai",
        }
    }
