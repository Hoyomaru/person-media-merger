"""Test helpers for stage 1c: a PeopleEnv with a target folder for the new structure and a built 1b world."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from pmm.config import PeopleSettings, Settings
from pmm.people.build import build
from tests.people_fixtures import PeopleEnv

NOW = "2026-11-15T10:00:00"


class StructureEnv(PeopleEnv):
    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path)
        target = tmp_path / "新しい構成"
        target.mkdir()
        s = self.settings
        self.settings = Settings(roots=s.roots, data_dir=s.data_dir, media=s.media, scan=s.scan, analysis=s.analysis,
                                 folder=s.folder, faces=s.faces, dup=s.dup, framegrab=s.framegrab, move=s.move,
                                 snapshot=s.snapshot, web=s.web,
                                 people=replace(PeopleSettings(), target_dir=str(target)))
        self.target = target

    def build(self) -> dict:
        return build(self.conn, self.settings, self.face_store, use_gpu=False, note=lambda s: None, now=lambda: NOW)

    def world(self) -> None:
        """A (person) and B (person) are seed 1, C (person) seed 2, D (genre) a mix, E (person) seed 3 alone."""
        self.folder("person", "A", [1] * 6 + [None])
        self.folder("person", "B", [1] * 4)
        self.folder("person", "C", [2] * 5)
        self.folder("genre", "D", [1, 2, 3, 4])
        self.folder("person", "E", [3] * 3)
        self.build()


def pre_unplaced(conn, settings) -> list[int]:
    """Pre files that are in no lump (empty right after a full assemble)."""
    from pmm.lumps.assemble import pre_files

    placed = {r[0] for r in conn.execute("SELECT file_id FROM lump_files")}
    return [fid for fid, _ in pre_files(conn, settings) if fid not in placed]
