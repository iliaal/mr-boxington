"""Time a shared library edit and verify both consumers in two Git worktrees."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile

from real_world import Runner, git, git_environment, hits, restored_files, worktree


def library(value: int) -> str:
    return f"pub fn value() -> u32 {{ {value} }}\n"


def workspace(root: Path) -> None:
    git("init", root)
    (root / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = ["shared", "left", "right"]\n'
    )
    for name, factor in (("shared", 0), ("left", 2), ("right", 3)):
        package = root / name
        (package / "src").mkdir(parents=True)
        manifest = f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n'
        if factor:
            manifest += '[dependencies]\nshared = { path = "../shared" }\n'
            (package / "src/main.rs").write_text(
                f'fn main() {{ println!("{{}}", shared::value() * {factor}); }}\n'
            )
        else:
            (package / "src/lib.rs").write_text(library(10))
        (package / "Cargo.toml").write_text(manifest)
    subprocess.run(
        ["git", "add", "Cargo.toml", "shared", "left", "right"],
        cwd=root,
        env=git_environment(),
        check=True,
    )
    git("commit", "-m", "Initial workspace", cwd=root)


def verify(checkout: Path, value: int) -> None:
    for name, factor in (("left", 2), ("right", 3)):
        suffix = ".exe" if os.name == "nt" else ""
        binary = checkout / "target/debug" / (name + suffix)
        actual = subprocess.check_output([binary], cwd=checkout, text=True).strip()
        if actual != str(value * factor):
            raise RuntimeError(
                f"{binary} printed {actual!r}, expected {value * factor}"
            )


def trial(root: Path, mbx: Path | None) -> None:
    seed, other = root / "seed", root / "other"
    workspace(seed)
    worktree(seed, "HEAD", other)
    runner = Runner(root, root / "cargo-home", mbx)
    tool = "mbx" if mbx else "cargo"
    for stage, checkout, value in (
        ("seed", seed, 10),
        ("fresh", other, 10),
        ("noop", other, 10),
        ("edit1", other, 11),
        ("edit2", other, 12),
        ("revert", other, 10),
        ("original", seed, 10),
    ):
        if stage in ("edit1", "edit2", "revert"):
            (other / "shared/src/lib.rs").write_text(library(value))
        try:
            result = runner.run(
                tool=tool,
                cell=stage,
                subject={"args": ["build", "--workspace", "--offline"]},
                checkout=checkout,
                target=checkout / "target",
                store=root / "store",
                local=True,
                fresh_target=False,
                default_target=True,
            )
        except RuntimeError:
            print((root / f"{stage}.log").read_text())
            raise
        if checkout != seed:
            verify(checkout, value)
        verify(seed, 10)
        if result.get("wrapped"):
            raise RuntimeError("unexpected mbx wrapper in Cargo baseline")
        if mbx and stage == "fresh" and not restored_files(result):
            raise RuntimeError(f"no outputs restored in fresh worktree: {result}")
        elapsed = round(result["wall_duration_ns"] / 1e6, 2)
        stats = result.get("stats", {})
        cold = stats.get("private_state_cold_compilations", "-")
        reused = stats.get("private_state_existing_compilations", "-")
        print(tool, stage, elapsed, hits(result), restored_files(result), cold, reused)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mbx", type=Path, help="mbx executable to compare with Cargo")
    parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be positive")
    for name in list(os.environ):
        if name.startswith(("MBX_", "CARGO_BUILD_", "GIT_CONFIG_")):
            os.environ.pop(name)
    os.environ.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Benchmark",
        GIT_AUTHOR_EMAIL="benchmark@example.invalid",
        GIT_COMMITTER_NAME="Benchmark",
        GIT_COMMITTER_EMAIL="benchmark@example.invalid",
    )
    tools = [None, args.mbx.resolve()] if args.mbx else [None]
    print("tool stage wall_ms hits restored_files private_cold private_reused")
    for _ in range(args.trials):
        for tool in tools:
            with tempfile.TemporaryDirectory() as scratch:
                root = Path(scratch)
                os.environ["XDG_CONFIG_HOME"] = str(root / "config")
                trial(root, tool)
        tools.reverse()


if __name__ == "__main__":
    main()
