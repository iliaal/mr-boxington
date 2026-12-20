"""Compare mbx and Kache on a local Rust library's tests with Linux GNU time.

Each JSON row covers a completed test command or a simultaneous batch.
Batch rows sum CPU and tests passed, and report the largest process RSS
and elapsed time for the entire batch. CPU and maximum individual
process RSS exclude independent services. daemon_cpu_s measures Kache daemon
CPU during the command, and daemon_rss_kib samples its resident memory after
the command. Both are null when unavailable. Disk counts
allocated bytes across the tool's store and all of its targets at that stage.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from real_world import Runner, git, git_environment, worktree


def daemon_usage(env):
    state = Path(env["KACHE_RUNTIME_DIR"]) / "daemon.state.json"
    try:
        pid = int(json.loads(state.read_text())["pid"])
        process = Path("/proc") / str(pid)
        wrapper = Path(env["RUSTC_WRAPPER"]).resolve()
        if (process / "exe").resolve() in (wrapper, wrapper.with_name("kache-engine")):
            # Fields after comm begin at 3. Match starttime (22) across samples
            # before differencing utime and stime (14 and 15).
            fields = (process / "stat").read_text().rsplit(")", 1)[1].split()
            ticks = int(fields[11]) + int(fields[12])
            for line in (process / "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return (pid, fields[19]), ticks, int(line.split()[1])
    except (OSError, KeyError, TypeError, ValueError, IndexError):
        return None
    return None


def allocated_bytes(paths):
    # A running daemon can rename its temporary state file during a scan.
    # Discard partial totals and require one complete traversal.
    for attempt in range(3):
        scan = subprocess.run(
            ["du", "-scB1", *paths],
            env=dict(os.environ, LC_ALL="C"),
            capture_output=True,
            text=True,
        )
        if not scan.returncode:
            return int(scan.stdout.splitlines()[-1].split()[0])
        if attempt == 2 or "No such file or directory" not in scan.stderr:
            raise RuntimeError(scan.stderr.strip())


def measure(root, tool, command, env, stage, jobs):
    def usage(checkout):
        return root / f"{checkout.name}.usage"

    def invoke(job):
        checkout, _ = job
        return subprocess.run(
            ["/usr/bin/time", "-f", "%U %S %M", "-o", usage(checkout), *command],
            cwd=checkout,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    before = daemon_usage(env) if tool == "kache" else None
    start = time.monotonic_ns()
    if len(jobs) == 1:
        results = [invoke(jobs[0])]
    else:
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            results = list(pool.map(invoke, jobs))
    elapsed = time.monotonic_ns() - start
    after = daemon_usage(env) if tool == "kache" else None
    daemon_cpu = None
    if before and after and before[0] == after[0]:
        daemon_cpu = (after[1] - before[1]) / os.sysconf("SC_CLK_TCK")
    counts = set()
    cpu, peak = 0.0, 0
    for (checkout, expected), result in zip(jobs, results, strict=True):
        if (
            tool == "mbx"
            and stage.startswith("fresh")
            and not re.search(r"^mbx\[cache\]", result.stdout, re.M)
        ):
            raise RuntimeError(f"no mbx cache summary for {checkout}:\n{result.stdout}")
        passed = re.search(
            r"test result: ok\. ([1-9]\d*) passed; 0 failed", result.stdout
        )
        marker = rf"^test (?:\w+::)*{re.escape(expected)} \.\.\. ok$"
        if (
            result.returncode
            or not passed
            or not re.search(marker, result.stdout, re.M)
        ):
            raise RuntimeError(f"{tool} {stage} expected {expected}:\n{result.stdout}")
        counts.add(int(passed[1]))
        user, system, rss = usage(checkout).read_text().split()
        cpu += float(user) + float(system)
        peak = max(peak, int(rss))
    if len(counts) != 1:
        raise RuntimeError(f"test counts differed across worktrees: {counts}")
    count = counts.pop()
    paths = [root / tool, *root.glob(f"{tool}-*/target")]
    row = {
        "tool": tool,
        "mbx_store_hardlink": env.get("MBX_STORE_HARDLINK") == "1",
        "mbx_baseline_primary_only": env.get("MBX_BASELINE_PRIMARY_ONLY") == "1",
        "stage": stage,
        "worktrees": len(jobs),
        "passed": count * len(jobs),
        "wall_ms": round(elapsed / 1e6, 3),
        "cpu_s": round(cpu, 2),
        "rss_kib": peak,
        "daemon_cpu_s": daemon_cpu,
        "daemon_rss_kib": after[2] if after else None,
        "disk_bytes": allocated_bytes(paths),
        "cache": [
            line
            for result in results
            for line in result.stdout.splitlines()
            if line.startswith("mbx[cache]")
        ],
    }
    print(json.dumps(row), flush=True)
    return count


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
        if tool == "mbx":
            env["MBX_STORE_HARDLINK"] = "1" if args.store_hardlink else "0"
            if args.baseline_primary_only:
                env["MBX_BASELINE_PRIMARY_ONLY"] = "1"
        if tool == "kache":
            env.update(
                KACHE_RUNTIME_DIR=str(store),
                KACHE_SOCKET_PATH=str(store / "daemon.sock"),
                KACHE_LOG_FILE=str(store / "daemon.log"),
            )
        invocations[tool] = command, env
    kenv = invocations["kache"][1]
    cargo = invocations["kache"][0][0]
    for tool, (command, env) in invocations.items():
        env["CARGO"] = cargo
        if env["RUSTC"] != kenv["RUSTC"]:
            raise RuntimeError("the two checkouts selected different compilers")
        if args.cargo_script:
            # The repository script owns Git provenance and compiler guards.
            # Let its PATH lookup select the tool while mbx sees the real Cargo.
            bindir = root / f"bin-{tool}"
            bindir.mkdir()
            (bindir / "cargo").symlink_to(command[0])
            env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
            if tool == "mbx":
                env["RUSTC_WRAPPER"] = ""
            command[0] = f"./{args.cargo_script}"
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
        if args.checksum_edit:
            stages.extend([("checksum_edit", 1), ("checksum_revert", 0)])
        if args.parallel:
            stages.extend([("parallel_edit", 1), ("parallel_revert", 0)])
        pattern = rf"\bfn {re.escape(args.test)}\("
        original = None
        for stage, n in stages:
            if stage == "fresh":
                index = n
            indices = (
                range(args.fresh + 1) if stage.startswith("parallel_") else [index]
            )
            for tool in tools:
                jobs = []
                for i in indices:
                    checkout = root / f"{tool}-{i}"
                    if stage == "fresh":
                        worktree(source, revision, checkout)
                    path = (checkout / args.source).resolve()
                    if not path.is_relative_to(checkout):
                        raise ValueError(
                            "source must be inside the disposable checkout"
                        )
                    expected = args.test
                    if original is None:
                        original = path.read_bytes()
                        if len(re.findall(pattern, original.decode())) != 1:
                            raise ValueError(
                                f"expected exactly one fn {expected} in {path}"
                            )
                    if stage in ("cold", "fresh") and path.read_bytes() != original:
                        raise RuntimeError(f"source differs across checkouts: {path}")
                    if stage == "edit":
                        expected += f"_revision_{n}"
                    elif stage == "parallel_edit":
                        expected += f"_worktree_{i}"
                    elif stage == "checksum_edit":
                        expected = ("x" if expected[0] != "x" else "y") + expected[1:]
                        if re.search(
                            rf"\bfn {re.escape(expected)}\(", original.decode()
                        ):
                            raise ValueError(f"test name already used: {expected}")
                    before = path.stat() if stage.startswith("checksum_") else None
                    if stage.endswith("edit"):
                        updated = re.sub(pattern, f"fn {expected}(", original.decode())
                        path.write_bytes(updated.encode())
                    elif stage.endswith("revert"):
                        path.write_bytes(original)
                    if before is not None:
                        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                        after = path.stat()
                        if (before.st_size, before.st_mtime_ns) != (
                            after.st_size,
                            after.st_mtime_ns,
                        ):
                            raise RuntimeError(f"size or mtime changed: {path}")
                    jobs.append((checkout, expected))
                passed = measure(root, tool, *invocations[tool], f"{stage}{n}", jobs)
                if stage.endswith("revert"):
                    for checkout, _ in jobs:
                        if (checkout / args.source).read_bytes() != original:
                            raise RuntimeError(f"revert failed in {checkout}")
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
    parser.add_argument(
        "--cargo-script",
        type=Path,
        help="worktree-relative executable that runs cargo from PATH with the supplied arguments",
    )
    parser.add_argument("--mbx", type=Path, default=Path("target/release/mbx"))
    parser.add_argument("--mbx-first", action="store_true")
    parser.add_argument(
        "--parallel",
        action="store_true",
        help="also test distinct simultaneous edits and reverts in all worktrees",
    )
    parser.add_argument(
        "--store-hardlink",
        action="store_true",
        help="enable MBX_STORE_HARDLINK in the disposable mbx worktrees",
    )
    parser.add_argument(
        "--baseline-primary-only",
        action="store_true",
        help="keep first-build incremental state only for the selected package",
    )
    parser.add_argument(
        "--checksum-edit",
        action="store_true",
        help="test same-size edits and reverts with unchanged mtime (requires Cargo checksum freshness)",
    )
    parser.add_argument("--fresh", type=int, default=3)
    parser.add_argument("--noops", type=int, default=5)
    parser.add_argument("--edits", type=int, default=6)
    args = parser.parse_args()
    if args.cargo_script and (
        args.cargo_script.is_absolute() or ".." in args.cargo_script.parts
    ):
        parser.error("--cargo-script must be relative to the worktree")
    if min(args.fresh, args.noops, args.edits) < 1:
        parser.error("each phase needs at least one run")
    for name in list(os.environ):
        if name.startswith(("KACHE_", "MBX_", "CARGO_BUILD_", "CARGO_PROFILE_")):
            os.environ.pop(name)
    with tempfile.TemporaryDirectory(prefix="mbx-compare-") as tmp:
        compare(args, Path(tmp))


if __name__ == "__main__":
    main()
