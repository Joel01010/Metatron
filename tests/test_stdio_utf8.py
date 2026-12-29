import json
import os
import subprocess
import sys
from pathlib import Path


def test_backend_pipe_is_utf8_even_on_a_cp1252_locale(tmp_path):
    # The Tauri host reads UTF-8. A frozen backend inherits the ANSI code page,
    # so one window title with a dash or zero-width space used to kill the pipe.
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "METATRON_DATA_DIR": str(tmp_path),
           "METATRON_SPEECH_CMD": "", "LOCALAPPDATA": str(tmp_path)}
    text = "caf\u00e9 \u2013"
    # ASCII-escaped on the way in, so the reply carries real non-ASCII the backend had to
    # encode itself (echoing raw bytes round-trips through cp1252 and hides the bug).
    request = json.dumps({"id": 1, "cmd": text}) + "\n"
    done = subprocess.run([sys.executable, "-m", "metatron.main"], input=request.encode("utf-8"),
                          capture_output=True, cwd=Path(__file__).parents[1], env=env, timeout=60)
    assert text in done.stdout.decode("utf-8")
