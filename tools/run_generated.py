"""Extract the first ```python fenced block from a Gemini answer file and run it."""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys

src = pathlib.Path(sys.argv[1])
text = src.read_text(encoding="utf-8")
m = re.search(r"```python\r?\n(.*?)```", text, re.S)
if not m:
    raise SystemExit("no ```python block found")
code = m.group(1)
out = src.with_suffix(".py")
out.write_text(code, encoding="utf-8")
print(f"EXTRACTED {len(code)} chars -> {out}")
proc = subprocess.run([sys.executable, str(out)], capture_output=True, text=True)
print("STDOUT:", proc.stdout.strip())
print("STDERR:", proc.stderr.strip()[-800:])
print("EXIT:", proc.returncode)
raise SystemExit(proc.returncode)
