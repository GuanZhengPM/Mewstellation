#!/usr/bin/env python3
"""Install the bundled Mewstellation skill locally, without network access."""
import argparse
import ctypes
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

NAME = "mewstellation"
SOURCE = Path(__file__).absolute().parents[1] / "skills" / NAME
SCRIPTS = """
analysis archive_trending backtest check collector discover evaluate feedback
fusion incremental graph_scan outside peers semantic shortlist trending
""".split()


def local_path(path):
    path = path.expanduser().absolute()
    if ".." in path.parts:
        raise ValueError("Choose a direct path without '..'")
    # macOS aliases its system temporary folders under /private.
    if sys.platform == "darwin" and path.parts[1:2] in (("tmp",), ("var",)):
        path = Path("/private", *path.parts[1:])
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError(f"Refusing a symlink at {part}")
    return path


def files(folder):
    """Validate the tree before reading any file or moving a previous install."""
    if not folder.is_dir():
        raise ValueError(f"Expected a directory at {folder}")
    result = set()
    for path in folder.rglob("*"):
        if path.is_symlink() or not (
            path.is_dir() or (path.is_file() and path.stat().st_nlink == 1)
        ):
            raise ValueError(f"Refusing a link or special file at {path}")
        if path.is_file() and "__pycache__" not in path.relative_to(folder).parts:
            result.add(path.relative_to(folder))
    return result


def bundle(source):
    # Ship only known modules, documentation and explicitly configured icons.
    available = files(source)
    metadata = Path("agents/openai.yaml")
    required = {Path("SKILL.md"), metadata, Path("references/evaluation.md")}
    required.update(Path("scripts") / f"{module}.py" for module in SCRIPTS)
    guide = (source / "SKILL.md").read_text(encoding="utf-8")
    required.update(Path(ref) for ref in re.findall(r"references/[\w.-]+\.md\b", guide))
    config = (source / metadata).read_text(encoding="utf-8")
    for icon in re.findall(r"^\s*icon_(?:small|large):[ \t]*(.*)$", config, re.M):
        name = icon.strip().strip("'\"")
        if not re.fullmatch(r"(?:\./)?assets/[A-Za-z0-9_-]+\.(?:svg|png)", name):
            raise ValueError("Expected a local icon in assets/")
        required.add(Path(name))
    missing = required - available
    if missing:
        raise ValueError(f"Incomplete skill, missing {min(missing)}")
    return {name: (source / name).read_bytes() for name in required}


def exchange(stage, target):
    # POSIX rename cannot replace a nonempty directory. A single swap commits
    # both changes: the new skill goes live and the old one becomes the backup.
    libc = ctypes.CDLL(None, use_errno=True)
    a, b = os.fsencode(stage), os.fsencode(target)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        code = libc.renamex_np(a, b, 2)  # RENAME_SWAP
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        code = libc.renameat2(-100, a, -100, b, 2)  # AT_FDCWD, RENAME_EXCHANGE
    else:
        raise ValueError("Atomic upgrade unavailable. Move the old skill aside first.")
    if code:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def install(root, upgrade=False):
    source = local_path(SOURCE)
    root = local_path(root)
    target = local_path(root / NAME)
    if (
        root == root.parent
        or source == target
        or source in target.parents
        or target in source.parents
    ):
        raise ValueError("Choose a skills directory outside the bundled skill")
    data = bundle(source)
    replacing = target.exists()
    if replacing:
        existing = files(target)
        if existing == data.keys() and all(
            (target / p).read_bytes() == data[p] for p in existing
        ):
            return f"Already installed at {target}"
        if not upgrade:
            raise ValueError(
                f"Different files at {target}. Use --upgrade to keep a backup and replace."
            )
    root.mkdir(parents=True, exist_ok=True)
    parent = root
    if replacing:
        parent = local_path(root.parent / ".mewstellation-backups")
        if parent == root:
            raise ValueError(
                "The backups directory cannot serve as the skills directory"
            )
        parent.mkdir(mode=0o700, exist_ok=True)
    stage = Path(
        tempfile.mkdtemp(dir=parent, prefix=(NAME if replacing else "." + NAME) + "-")
    )
    try:
        for name, content in data.items():
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        if replacing:
            exchange(stage, target)
        else:
            stage.rename(target)
    except Exception:
        shutil.rmtree(stage)
        raise
    return (
        f"Upgraded {target}\nBackup at {stage}"
        if replacing
        else f"Installed at {target}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    parser.add_argument(
        "--skills-dir",
        type=Path,
        default=home / "skills",
        help="Parent directory for the skill",
    )
    parser.add_argument(
        "--upgrade",
        action="store_true",
        help="Swap the installed copy into a sibling .mewstellation-backups directory",
    )
    args = parser.parse_args()
    try:
        print(install(args.skills_dir, args.upgrade))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
