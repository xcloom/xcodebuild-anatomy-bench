#!/usr/bin/env python3
"""Decode Xcode 27+ llvm-cas compilation cache keys using Apple's own llvm-cas tool.

Inspects which literal worktree/DerivedData paths remain baked into compiler command lines
and -file-compilation-dir (explaining why plain COMPILATION_CACHE_ENABLE_CACHING=YES partially
misses on project sources across git worktrees without explicit prefix mappings).
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path


def find_xcode_cas_tools() -> tuple[str, str]:
    dev_dir = Path(subprocess.check_output(["xcode-select", "-p"], text=True).strip())
    llvm_cas = dev_dir / "Toolchains" / "XcodeDefault.xctoolchain" / "usr" / "bin" / "llvm-cas"
    plugin = dev_dir / "usr" / "lib" / "libToolchainCASPlugin.dylib"
    if not llvm_cas.is_file():
        raise FileNotFoundError(f"llvm-cas not found at {llvm_cas}")
    if not plugin.is_file():
        raise FileNotFoundError(f"libToolchainCASPlugin.dylib not found at {plugin}")
    return str(llvm_cas), str(plugin)


def main() -> None:
    ap = argparse.ArgumentParser(description="Inspect Xcode llvm-cas cache key strings")
    ap.add_argument("--cas-path", required=True, help="Path to CompilationCache.noindex directory")
    ap.add_argument("--cas-id", required=True, help="CAS object ID (llvmcas://...) from xcodebuild remarks")
    args = ap.parse_args()

    llvm_cas, plugin = find_xcode_cas_tools()
    cmd = [
        llvm_cas,
        f"--cas={args.cas_path}",
        f"--fcas-plugin-path={plugin}",
        "--cat-node-data",
        args.cas_id,
    ]
    out = subprocess.check_output(cmd, stderr=subprocess.STDOUT)
    text = out.decode("utf-8", errors="replace")
    print(text)
    for m in re.findall(r"(?:-file-compilation-dir|-load-plugin-executable|-I|-F)\s+\S+", text):
        print("  PATH_ARG:", m, file=sys.stderr)


if __name__ == "__main__":
    main()
