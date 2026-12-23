# Echo sample

Interactive CLI where a LangGraph client (`A2ARemoteAgentNode`) talks over HTTP
to a LangGraph echo agent wrapped in `to_a2a`. Each reply includes a turn count
to show `contextId` persistence across turns, and English profanity gets a polite
refusal instead of being echoed. No LLM key required.

Run from `integrations/langchain`:

```bash
# Server and client together (default):
uv run --group sample-echo python -m samples.echo.main

# Or in two terminals:
uv run --group sample-echo python -m samples.echo.main serve
uv run --group sample-echo python -m samples.echo.main chat --url http://127.0.0.1:8000
```

Type `/quit`, `/exit`, or press `Ctrl-D` to stop.
