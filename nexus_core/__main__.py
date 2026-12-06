"""Command line: build a model, solve a build, or serve the user interface.

    python -m nexus_core build MODEL.nxm [--solve]
    python -m nexus_core fetch MODEL.nxm [--refresh] [--source NAME ...]
    python -m nexus_core solve BUILD_DIR [--scenario NAME ...]
    python -m nexus_core serve [--port 8087] [--workspace DIRECTORY]
    python -m nexus_core convert WORKBOOK.xlsx [-o MODEL.nxm]     a workbook of the old NIS to a model
    python -m nexus_core coverage DIRECTORY OUT_DIRECTORY        the same for all, built and solved
    python -m nexus_core cases DIRECTORY WORKSPACE [OLD_RUNS]    workbooks to case studies, with results kept
"""
import argparse
import os
import sys


def main():
    parser = argparse.ArgumentParser(prog="nexus_core", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    b = commands.add_parser("build", help="parse a model and write its store")
    b.add_argument("model")
    b.add_argument("--solve", action="store_true", help="solve all scenarios after the build")
    f = commands.add_parser("fetch", help="fetch the data its sources ask from outside, and pin it")
    f.add_argument("model")
    f.add_argument("--refresh", action="store_true", help="ask again also for what is already pinned")
    f.add_argument("--source", action="append", help="only this source (repeatable)")
    s = commands.add_parser("solve", help="solve a build (same as python -m nexus_core.solve)")
    s.add_argument("rest", nargs=argparse.REMAINDER)
    v = commands.add_parser("serve", help="start the service for the user interface")
    v.add_argument("--port", type=int, default=8087)
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--workspace")
    for name in ("convert", "coverage", "cases"):
        c = commands.add_parser(name, help="workbooks of the old NIS to models")
        c.add_argument("rest", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command in ("convert", "coverage", "cases"):
        from .workbook import main as workbook_main
        return workbook_main(([] if args.command == "convert" else [args.command]) + args.rest)

    if args.command == "build":
        from . import store
        from .build import build
        from .solve import main as solve_main
        result = build(args.model)
        for issue in result["issues"]:
            print(f"{issue['severity']:8} {issue['file']}:{issue['line']}: {issue['message']}")
        if result["build_id"] is None:
            return 1
        directory = store.build_dir(result["build_id"])
        print(f"build {result['build_id']} in {directory}")
        print(" ".join(f"{k}={n}" for k, n in result["meta"]["counts"].items()))
        return solve_main([str(directory)]) if args.solve else 0
    if args.command == "fetch":
        from .gather import fetch
        report = fetch(args.model, refresh=args.refresh, only=args.source)
        for row in report:
            print(f"{row['status']:8} {row['name']}: {row['request']}"
                  + (f"  {row['rows']} rows, snapshot {row['snapshot']}" if row["snapshot"] else "")
                  + (f"  ({row['message']})" if row["message"] else ""))
        return 1 if any(row["status"] == "failed" for row in report) else 0
    if args.command == "solve":
        from .solve import main as solve_main
        return solve_main(args.rest)
    if args.workspace:
        os.environ["NIS_WORKSPACE"] = args.workspace
    import uvicorn
    uvicorn.run("nexus_core.api:app", host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
