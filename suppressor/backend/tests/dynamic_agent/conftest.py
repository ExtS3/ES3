import os
import sys

# suppressor/ 를 import 루트로 추가 (embedding.scenario.* import)
SUPPRESSOR_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if SUPPRESSOR_DIR not in sys.path:
    sys.path.insert(0, SUPPRESSOR_DIR)
