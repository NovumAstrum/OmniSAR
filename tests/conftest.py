"""
Pytest fixture: put src/ on sys.path so test modules can `import config`,
`from preprocess import ...`, `from change_detect import ...` exactly the
way the pipeline scripts themselves do (they assume being run from src/).
"""
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
