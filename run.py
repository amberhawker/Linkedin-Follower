# run.py
import sys
from pathlib import Path

# Add src/ to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from linkedin_follower import main

if __name__ == "__main__":
    main()