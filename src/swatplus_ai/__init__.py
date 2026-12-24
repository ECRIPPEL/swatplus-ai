"""SWAT+ai: the AI assistant of SWAT+ Studio (the LLM harness).

The connection to the LLM providers (Anthropic, OpenAI, ChatGPT), their
credentials, and the request the assistant sends. It never imports
SWAT+ Studio: the host hands it what it needs (the project's context, the
tools it may call, where to keep its files) and may listen to its events
(:mod:`swatplus_ai.events`).
"""
