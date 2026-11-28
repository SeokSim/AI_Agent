import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Agent.Position_Analyst.slack_runtime import main


if __name__ == "__main__":
    raise SystemExit(main())
