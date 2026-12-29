"""Write the fuzzer's first inputs, the texts of the test suite, one file each (#196).

    python fuzz/seeds.py <directory>
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "tests"))

from invariants import suite_texts  # noqa: E402

if __name__ == "__main__":
    target = Path(sys.argv[1])
    target.mkdir(parents=True, exist_ok=True)
    texts = suite_texts()
    for text in texts:
        data = text.encode("utf-8", "surrogatepass")
        (target / hashlib.sha256(data).hexdigest()[:16]).write_bytes(data)
    print(f"{len(texts)} seeds")
