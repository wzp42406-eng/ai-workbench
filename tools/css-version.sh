#!/usr/bin/env bash
# Add content hashes to each local stylesheet, including prospect styles.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 - <<'PYTHON'
from pathlib import Path
import hashlib,re
p=Path('index.html');s=p.read_text()
def version(m):
    name=m.group(1);f=Path(name)
    if not f.is_file(): return m.group(0)
    digest=hashlib.sha256(f.read_bytes()).hexdigest()[:8]
    return f'href="{name}?v={digest}"'
s=re.sub(r'href="([^"?:]+\.css)(?:\?v=[0-9a-f]+)?"',version,s)
p.write_text(s)
PYTHON
