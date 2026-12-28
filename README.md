# SWAT+ai

**Version 0.1.0 (alpha)**

SWAT+ai is the AI assistant of [SWAT+ Studio](https://github.com/ECRIPPEL/swatplus-studio), the environment for the analysis and calibration of SWAT+ models. It is an LLM harness: it connects to the provider the user chooses, sends a question with the project's context and passages of the SWAT+ input/output documentation, lets the model look up a little more through read-only tools, and checks the citations of the answer.

> **Alpha version.** It is developed together with SWAT+ Studio, which is its host.

## How it works

![How SWAT+ai answers a question asked in SWAT+ Studio](docs/images/assistant_flow.png)

## What it holds

- **Providers** (`swatplus_ai.llm`): Anthropic and OpenAI with an API key, or a ChatGPT Plus or Pro account through OpenAI's sign-in; API keys are kept in the system's credential store, the ChatGPT session encrypted for the user.
- **Documentation** (`swatplus_ai.retrieval`): the SWAT+ I/O documentation, downloaded once and searched with BM25.
- **Instructions and requests** (`swatplus_ai.prompts`): the system prompts and how a question, its context and the documentation passages are put together; the answer's `[doc:<id>]` citations are checked against what the model was shown.
- **Tools** (`swatplus_ai.tools`): read-only lookups of the documentation, of the findings and of the host's guide to its screens.
- **Conversation** (`swatplus_ai.chat`): the history, the transcript and the tool calls of each answer.

## Working with a host

SWAT+ai never reads a SWAT+ project itself. The host gives it what it needs:

- the findings of its checks, with the fields `swatplus_ai.findings.FindingLike` declares;
- a `swatplus_ai.chat.ChatContext`: the project's status, settings, record and summary, the app's screens and their guide, read again for each question;
- the folders for the documentation cache and the transcripts.

The host may listen to the assistant's events (`swatplus_ai.events`), such as its LLM calls, to record them. The assistant's own files are kept in `%LOCALAPPDATA%\SWATplus-ai` (the home folder elsewhere), never in a project.

## Installation (development)

```bash
uv sync --extra dev
uv run pytest
```

## License

MIT. See [LICENSE](LICENSE).
