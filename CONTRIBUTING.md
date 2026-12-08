# Contributing

Keep changes focused. Describe what changed, how you checked it, and whether the result was verified on Windows, with a live service, or only with test data.

With the project dependencies installed, run:

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
node --test tests/*.mjs
```

Node is only needed for the JavaScript tests. Use a short, authorized clip for a manual check. Keep real API keys, downloaded clips and account data out of fixtures. Don't publish test clips to a real channel.
