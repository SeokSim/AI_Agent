"""Stable public project and agenda numbers. Storage keys stay internal."""

from contextlib import closing
from datetime import timedelta, timezone
from pathlib import Path
import re
import sqlite3


KST = timezone(timedelta(hours=9))
AGENDA_KINDS = {"공통 기준": "DF", "프로젝트 검토": "RV", "운영 점검": "OP"}


class DisplayNumbers:
    def __init__(self, path):
        self.path = Path(path)

    @classmethod
    def for_workspace(cls, root):
        return cls(Path(root) / "Agent" / "Common" / ".runtime" / "display-numbers.sqlite3")

    def projects(self):
        if not self.path.is_file():
            return {}
        with closing(sqlite3.connect(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='display_numbers'").fetchone():
                return {}
            return dict(db.execute("SELECT source, number FROM display_numbers WHERE kind='PJ'"))

    def assign(self, kind, source, registered_at):
        if kind not in {"PJ", *AGENDA_KINDS.values()} or not source or registered_at.tzinfo is None:
            raise ValueError("분류와 원본 식별자, 시간대가 있는 등록 시각이 필요합니다.")
        day = registered_at.astimezone(KST).strftime("%Y%m%d")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS display_numbers (
                source TEXT PRIMARY KEY, kind TEXT NOT NULL, day TEXT NOT NULL,
                seq INTEGER NOT NULL, number TEXT NOT NULL UNIQUE, UNIQUE(kind,day,seq))""")
            found = db.execute("SELECT number,kind FROM display_numbers WHERE source=? OR number=?",
                               (source, source)).fetchone()
            if found:
                if (found[1] == "PJ") != (kind == "PJ"):
                    raise ValueError("프로젝트와 안건의 원본 연결을 확인해 주세요.")
                return found[0]
            existing = re.fullmatch(r"PJ-(\d{8})-(\d{2,})", source)
            if kind == "PJ" and existing:
                day, seq = existing[1], int(existing[2])
                if not seq or source != f"PJ-{day}-{seq:02d}":
                    raise ValueError("공식 PJ 번호의 순번을 확인해 주세요.")
            else:
                seq, = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM display_numbers WHERE kind=? AND day=?",
                                  (kind, day)).fetchone()
            number = f"{kind}-{day}-{seq:02d}"
            db.execute("INSERT INTO display_numbers VALUES(?,?,?,?,?)", (source, kind, day, seq, number))
            return number
