# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **A diagram of how the assistant answers** (`docs/images/assistant_flow.png`, in the README): the question from SWAT+ Studio, the context sources, the prompt builder, the agent harness with its read-only tools, the provider adapter and the citation check.
- **SWAT+ai as a package of its own.** The AI assistant of SWAT+ Studio moved out of the Studio's code into this repository: the providers and their credentials (`swatplus_ai.llm`), the search of the SWAT+ I/O documentation (`swatplus_ai.retrieval`), the instructions and requests (`swatplus_ai.prompts`), the read-only tools (`swatplus_ai.tools`) and the conversation (`swatplus_ai.chat`). It never imports its host: the host gives it the findings (`swatplus_ai.findings`), a context for each question (`swatplus_ai.chat.ChatContext`) and the folders it uses, and may listen to its events (`swatplus_ai.events`).
