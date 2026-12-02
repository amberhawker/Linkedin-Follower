# run.py
import sys
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit("LinkedIn Follower requires Python 3.11 or newer.")

# Add src/ to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from linkedin_follower import main

if __name__ == "__main__":
    sys.exit(main())