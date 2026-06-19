"""Backend test suite for the agentic-assistant-upgrade.

All tests are deterministic and run without a live llama.cpp/Ollama server
(Requirement 20): the model transport is stubbed via the ``stub_llm`` fixture
and the database is an isolated in-memory SQLite instance seeded by the real
``app.seed`` routine.
"""
