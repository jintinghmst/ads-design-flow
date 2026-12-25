"""Splitting a run into what people read and what only the machine needs.

An iteration folder holds both: a report somebody has to act on, and several hundred
megabytes of netlists, datasets, intermediate .npz and solver logs. Handing over the whole
thing makes the reader find the four files that matter; handing over only the report loses
the evidence. So the files for people go in one folder with plain names, and everything
else goes in one called "machine", which is a statement about who it is for rather than a
judgement about whether it matters.

Nothing is deleted and nothing is moved: the split COPIES, so the original iteration
folder stays exactly as the run left it and can be re-read or re-run afterwards.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

# (destination name, where to find it). The destination names are the point: a reader
# should not have to know what buck_verification.pdf is.
PEOPLE: list[tuple[str, str]] = [
    ("Verification report.pdf", "reports/buck_verification.pdf"),
    ("Parts list.csv", "reports/bom.csv"),
    ("Where each value came from.csv", "reports/sources.csv"),
    ("What changed since last time.md", "reports/changes.md"),
    ("Simulation schematic.pdf", "reports/schematic.pdf"),
]


@dataclass
class Split:
    people: Path
    machine: Path
    copied: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    machine_files: int = 0

    @property
    def everything_people_need(self) -> bool:
        """Deliberately not called "success": a split that ran is not a split that is
        complete, and the thing worth knowing is whether anything a reader needs is
        absent."""
        return not self.missing


def split(iteration_dir: Path, out_dir: Path, workspace: Path | None = None) -> Split:
    """Copy ``iteration_dir`` into ``out_dir`` as a people folder and a machine folder."""
    iteration_dir, out_dir = Path(iteration_dir), Path(out_dir)
    people, machine = out_dir / "for people", out_dir / "machine"
    people.mkdir(parents=True, exist_ok=True)
    machine.mkdir(parents=True, exist_ok=True)
    res = Split(people=people, machine=machine)

    taken: set[Path] = set()
    for nice, rel in PEOPLE:
        src = iteration_dir / rel
        if src.is_file():
            shutil.copy2(src, people / nice)
            res.copied.append(nice)
            taken.add(src.resolve())
        else:
            res.missing.append(nice)

    if workspace and Path(workspace).is_dir():
        dest = people / "ADS workspace"
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(workspace, dest)
        res.copied.append("ADS workspace")
    elif workspace:
        res.missing.append("ADS workspace")

    for src in sorted(p for p in iteration_dir.rglob("*") if p.is_file()):
        if src.resolve() in taken:
            continue
        rel = src.relative_to(iteration_dir)
        dest = machine / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        res.machine_files += 1
    return res
