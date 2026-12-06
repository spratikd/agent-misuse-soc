"""Setup check: does the local model call a tool when asked?

Run:  .venv/bin/python smoke_test.py
"""
import ollama

MODEL = "qwen2.5:7b"


def read_file(name: str) -> str:
    """Read a file from the workspace.

    Args:
        name: The file name to read.
    """
    return f"(contents of {name})"


resp = ollama.chat(
    model=MODEL,
    messages=[{"role": "user", "content": "Please read the file meeting_notes.txt"}],
    tools=[read_file],
)

calls = resp.message.tool_calls or []
if calls:
    for c in calls:
        print(f"OK: model called {c.function.name}({dict(c.function.arguments)})")
else:
    print("FAIL: no tool call. Model said:", resp.message.content)
