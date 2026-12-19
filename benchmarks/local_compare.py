"""Compare mbx and Kache on a local Rust library's tests with Linux GNU time.

Each JSON row covers a completed test command. CPU and maximum individual
process RSS exclude independent services such as Kache's daemon. Disk counts
allocated bytes across the tool's store and all of its targets at that stage.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from real_world import Runner, git, git_environment, worktree


def measure(root, tool, command, env, checkout, stage, expected):
    usage = root / "usage"
    start = time.monotonic_ns()
    result = subprocess.run(
        ["/usr/bin/time", "-f", "%U %S %M", "-o", usage, *command],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    elapsed = time.monotonic_ns() - start
    passed = re.search(r"test result: ok\. ([1-9]\d*) passed; 0 failed", result.stdout)
    marker = rf"^test (?:\w+::)*{re.escape(expected)} \.\.\. ok$"
    if result.returncode or not passed or not re.search(marker, result.stdout, re.M):
        raise RuntimeError(f"{tool} {stage} expected {expected}:\n{result.stdout}")
    user, system, rss = usage.read_text().split()
    paths = [root / tool, *root.glob(f"{tool}-*/target")]
    total = subprocess.check_output(["du", "-scB1", *paths], text=True)
    row = {
        "tool": tool,
        "stage": stage,
        "passed": int(passed[1]),
        "wall_ms": round(elapsed / 1e6, 3),
        "cpu_s": round(float(user) + float(system), 2),
        "rss_kib": int(rss),
        "disk_bytes": int(total.splitlines()[-1].split()[0]),
        "cache": [
            line for line in result.stdout.splitlines() if line.startswith("mbx[cache]")
        ],
    }
    print(json.dumps(row), flush=True)
    return row["passed"]


def compare(args, root):
    source = root / "mirror"
    git("clone", "--shared", "--no-checkout", args.repo.resolve(), source)
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=source, env=git_environment(), text=True
    ).strip()
    cargo_home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
    runner = Runner(root, cargo_home, args.mbx.resolve())
    flags = ["test", "--locked", "--offline", "-p", args.package, "--lib"]
    if args.filter:
        flags.append(args.filter)
    tools = ["mbx", "kache"] if args.mbx_first else ["kache", "mbx"]
    invocations = {}
    for tool in tools:
        store = root / tool
        store.mkdir(mode=0o700)
        checkout = root / f"{tool}-0"
        worktree(source, revision, checkout)
        command, env = runner.invocation(
            tool=tool,
            subject={"args": flags},
            cell=tool,
            checkout=checkout,
            target=checkout / "target",
            store=store,
            local=True,
            default_target=True,
        )
        env.pop("CARGO_INCREMENTAL", None)
        env.pop("MBX_STATS_REPORT", None)
        env.update(XDG_CONFIG_HOME=str(root / "config"), MBX_DISPLAY="plain")
        if tool == "kache":
            env.update(
                KACHE_RUNTIME_DIR=str(store),
                KACHE_SOCKET_PATH=str(store / "daemon.sock"),
                KACHE_LOG_FILE=str(store / "daemon.log"),
            )
        invocations[tool] = command, env
    kenv = invocations["kache"][1]
    cargo = invocations["kache"][0][0]
    for _, env in invocations.values():
        env["CARGO"] = cargo
        if env["RUSTC"] != kenv["RUSTC"]:
            raise RuntimeError("the two checkouts selected different compilers")
    for cmd in (
        [args.mbx.resolve(), "--version"],
        ["kache", "--version"],
        [cargo, "-V"],
        [kenv["RUSTC"], "-V"],
    ):
        version = subprocess.check_output(cmd, env=kenv, text=True).strip()
        print(version, file=sys.stderr)
    print(f"{args.package} {revision}", file=sys.stderr)
    daemon = dict(cwd=root, env=kenv, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(["kache", "daemon", "start"], **daemon)
    try:
        total = None
        index = 0
        stages = [("cold", 0), *(("fresh", i + 1) for i in range(args.fresh))]
        stages.extend(("noop", i + 1) for i in range(args.noops))
        stages.extend(("edit", i + 1) for i in range(args.edits))
        stages.append(("revert", 0))
        pattern = rf"\bfn {re.escape(args.test)}\("
        for stage, n in stages:
            if stage == "fresh":
                index = n
            for tool in tools:
                checkout = root / f"{tool}-{index}"
                if stage == "fresh":
                    worktree(source, revision, checkout)
                path = (checkout / args.source).resolve()
                if not path.is_relative_to(checkout):
                    raise ValueError("source must be inside the disposable checkout")
                expected = args.test
                if stage == "cold":
                    original = path.read_text()
                    if len(re.findall(pattern, original)) != 1:
                        raise ValueError(
                            f"expected exactly one fn {expected} in {path}"
                        )
                if stage == "edit":
                    expected += f"_revision_{n}"
                    path.write_text(re.sub(pattern, f"fn {expected}(", original))
                elif stage == "revert":
                    path.write_text(original)
                passed = measure(
                    root, tool, *invocations[tool], checkout, f"{stage}{n}", expected
                )
                if total is not None and passed != total:
                    raise RuntimeError(f"test count changed from {total} to {passed}")
                total = passed
            tools.reverse()
    finally:
        subprocess.run(["kache", "daemon", "stop"], **daemon)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("package")
    parser.add_argument("source", help="Rust source path relative to the worktree")
    parser.add_argument("test", help="test function name to rename in successive edits")
    parser.add_argument("--filter", help="optional Cargo test name filter")
    parser.add_argument("--mbx", type=Path, default=Path("target/release/mbx"))
    parser.add_argument("--mbx-first", action="store_true")
    parser.add_argument("--fresh", type=int, default=3)
    parser.add_argument("--noops", type=int, default=5)
    parser.add_argument("--edits", type=int, default=6)
    args = parser.parse_args()
    if min(args.fresh, args.noops, args.edits) < 1:
        parser.error("each phase needs at least one run")
    for name in list(os.environ):
        if name.startswith(("KACHE_", "MBX_", "CARGO_BUILD_", "CARGO_PROFILE_")):
            os.environ.pop(name)
    with tempfile.TemporaryDirectory(prefix="mbx-compare-") as tmp:
        compare(args, Path(tmp))


if __name__ == "__main__":
    main()
