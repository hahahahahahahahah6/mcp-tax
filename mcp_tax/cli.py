"""mcp-tax command line interface."""

import argparse
import json
import math
import os
import sys

from . import __version__
from . import attribution
from . import client
from . import config as config_mod
from . import ledger
from . import runner
from . import unified

WINDOW_TOKENS = 200_000  # Claude Code's default context window


def _spec_args(spec):
    args = spec.get("args")
    if isinstance(args, list):
        return [str(arg) for arg in args]
    if isinstance(args, str):
        return [args]
    return [] if args is None else [str(args)]


def _spec_cmdline(spec):
    command = spec.get("command")
    if not isinstance(command, str) or not command:
        command = spec.get("url") or spec.get("type") or "?"
    return " ".join([str(command)] + _spec_args(spec))


def cmd_list(args):
    servers = config_mod.load_servers()
    disabled = config_mod.load_disabled()
    if args.json:
        out = {
            name: {
                "command": spec.get("command") if isinstance(spec.get("command"), str) else None,
                "args": _spec_args(spec),
                "type": spec.get("type"),
                "url": spec.get("url"),
                "source": spec.get("_source"),
                "disabled": name in disabled,
            }
            for name, spec in servers.items()
        }
        print(json.dumps(out, indent=2))
        return 0
    if not servers:
        print("no MCP servers found in %s or ./.mcp.json"
              % config_mod.claude_json_path())
        return 0
    for name in sorted(servers):
        spec = servers[name]
        flag = "  [off]" if name in disabled else ""
        print("%s%s\n    %s" % (name, flag, _spec_cmdline(spec)))
    n_off = sum(1 for n in servers if n in disabled)
    print("%d server(s), %d disabled" % (len(servers), n_off))
    return 0


def _fmt_row(cols, widths):
    return "  ".join(str(c).rjust(w) if i else str(c).ljust(w)
                     for i, (c, w) in enumerate(zip(cols, widths)))


def cmd_audit(args):
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("error: --timeout must be finite and > 0", file=sys.stderr)
        return 2
    if args.days <= 0:
        print("error: --days must be > 0", file=sys.stderr)
        return 2
    turns = args.turns
    if turns < 1:
        print("error: --turns must be >= 1", file=sys.stderr)
        return 2
    cache_hit_rate = args.cache_hit_rate
    if not 0.0 <= cache_hit_rate <= 1.0:
        print("error: --cache-hit-rate must be in [0, 1]", file=sys.stderr)
        return 2

    if args.all:
        return cmd_audit_all(args)
    servers = config_mod.load_servers()
    disabled = config_mod.load_disabled()
    if not servers:
        print("no MCP servers found in %s or ./.mcp.json"
              % config_mod.claude_json_path())
        return 0

    rows = []
    for name in sorted(servers):
        spec = servers[name]
        try:
            res = client.audit_server(name, spec, timeout=args.timeout)
            rows.append({"name": name, "ok": True,
                         "disabled": name in disabled, **res})
        except client.AuditError as exc:
            rows.append({"name": name, "ok": False, "error": str(exc),
                         "disabled": name in disabled})
        except Exception as exc:  # never let one server kill the audit
            rows.append({"name": name, "ok": False,
                         "error": "unexpected: %s" % exc,
                         "disabled": name in disabled})

    # Per-turn re-entry ledger: schemas are re-billed into the window on
    # every turn, so the session cost is per-turn preamble x turns — not
    # the old once-per-session number (which undercounted by turns).
    rep = ledger.build_ledger(rows, turns, cache_hit_rate)
    by_name = {line["name"]: line for line in rep["servers"]}
    for r in rows:
        if r["ok"] and r["name"] in by_name:
            r.update(by_name[r["name"]])
    totals = rep["totals"]

    if args.json:
        print(json.dumps({
            "turns": turns,
            "cache_hit_rate": cache_hit_rate,
            "window_tokens": WINDOW_TOKENS,
            "rows": rows,
            "totals": totals,
        }, indent=2))
        return 0 if all(r["ok"] for r in rows) else 1

    name_w = max([len(r["name"]) for r in rows] + [6])
    head = ["server", "tools", "wire bytes", "preamble/turn",
            "window toks (%d turns)" % turns]
    widths = [name_w, 7, 10, 13, 20]
    print(_fmt_row(head, widths))
    print(_fmt_row(["-" * name_w, "-" * 7, "-" * 10, "-" * 13, "-" * 20],
                   widths))
    for r in rows:
        mark = " [off]" if r["disabled"] else ""
        if r["ok"]:
            print(_fmt_row(
                [r["name"] + mark, r["tool_count"],
                 "{:,}".format(r["wire_bytes"]),
                 "{:,}".format(r["preamble_tokens_per_turn"]),
                 "{:,}".format(r["cumulative_window_tokens"])],
                widths))
        else:
            print("%s%s  FAILED: %s" % (r["name"].ljust(name_w), mark, r["error"]))

    print(_fmt_row(["-" * name_w, "-" * 7, "-" * 10, "-" * 13, "-" * 20],
                   widths))
    print(_fmt_row(
        ["TOTAL", totals["tool_count"],
         "{:,}".format(totals["wire_bytes"]),
         "{:,}".format(totals["preamble_tokens_per_turn"]),
         "{:,}".format(totals["cumulative_window_tokens"])],
        widths))
    print("~%.1f%% of a %dk context window re-entered EVERY turn "
          "(schemas are re-injected per API call)" % (
              100.0 * totals["preamble_tokens_per_turn"] / WINDOW_TOKENS,
              WINDOW_TOKENS // 1000))
    print("wire bytes are a one-time-per-session transport cost, not "
          "context tax; est. tokens = schema chars / 4")
    if cache_hit_rate > 0:
        print("prompt cache (%.0f%% hit): billable ~%s tokens vs %s window "
              "tokens — caching cuts price, never window occupancy"
              % (100.0 * cache_hit_rate,
                 "{:,}".format(totals["billable_tokens"]),
                 "{:,}".format(totals["cacheable_tokens"])))
    failed = [r for r in rows if not r["ok"]]
    if failed:
        print("warning: %d server(s) failed to audit: %s"
              % (len(failed), ", ".join(r["name"] for r in failed)))
        return 1
    return 0


def cmd_audit_all(args):
    """Unified audit: rules + memory + skills + MCP calls, one table."""
    rep = unified.unified_audit(cwd=os.getcwd(), days=args.days)
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0
    print(_fmt_row(["source", "count", "est. tokens", "share"],
                   [10, 7, 11, 6]))
    print(_fmt_row(["-" * 10, "-" * 7, "-" * 11, "-" * 6],
                   [10, 7, 11, 6]))
    for r in rep["rows"]:
        print(_fmt_row([r["source"], r["count"],
                        "{:,}".format(r["tokens"]),
                        "%.1f%%" % r["share"]],
                       [10, 7, 11, 6]))
    print(_fmt_row(["-" * 10, "-" * 7, "-" * 11, "-" * 6],
                   [10, 7, 11, 6]))
    print(_fmt_row(["TOTAL", "", "{:,}".format(rep["total_tokens"]), "100%"],
                   [10, 7, 11, 6]))
    print("tokens = chars / 4 everywhere; mcp calls cover the last %d day(s)"
          % args.days)
    return 0


def cmd_who_called(args):
    if not args.server.strip() or args.days <= 0 or args.limit <= 0:
        print("error: --server must be non-empty and --days and --limit must be > 0", file=sys.stderr)
        return 2
    calls = attribution.who_called(server=args.server,
                                   projects=args.projects_dir,
                                   days=args.days, limit=args.limit)
    if args.json:
        print(json.dumps(calls, indent=2))
        return 0
    if not calls:
        print("no MCP calls for server '%s' in the last %d day(s)"
              % (args.server, args.days))
        return 0
    print(_fmt_row(["time", "project", "agent", "tool", "purpose"],
                   [16, 18, 12, 22, 40]))
    print(_fmt_row(["-" * 16, "-" * 18, "-" * 12, "-" * 22, "-" * 40],
                   [16, 18, 12, 22, 40]))
    for c in calls:
        ts = (c["timestamp"] or "")[:16].replace("T", " ")
        proj = os.path.basename(c["project"].rstrip("/")) or c["project"]
        print(_fmt_row([ts, proj[:18], c["agent"][:12],
                        (c["server"] + "__" + c["tool"])[:22],
                        c["purpose"][:40]],
                       [16, 18, 12, 22, 40]))
    print("%d call(s); attribution is heuristic, see README" % len(calls))
    return 0


def cmd_gate(args):
    if args.max_tokens < 0 or (args.max_calls is not None and args.max_calls < 0) or args.days <= 0:
        print("error: --max-tokens and --max-calls must be non-negative; --days must be > 0", file=sys.stderr)
        return 2
    report, failures = unified.check_gate(args.max_tokens, args.max_calls,
                                          cwd=os.getcwd(), days=args.days)
    if args.json:
        print(json.dumps({"report": report, "failures": failures,
                          "passed": not failures}, indent=2))
    else:
        for r in report["rows"]:
            print("%-10s %6d  %8s tokens  %5.1f%%"
                  % (r["source"], r["count"], "{:,}".format(r["tokens"]),
                     r["share"]))
        print("total: {:,} tokens, {:,} mcp calls (last {} day(s))"
              .format(report["total_tokens"], report["total_calls"],
                      args.days))
        if failures:
            print("GATE FAIL: %s" % "; ".join(failures))
        else:
            print("GATE PASS")
    return 1 if failures else 0


def _toggle(args, enable):
    servers = config_mod.load_servers()
    name = args.name
    if name not in servers:
        print("error: unknown server '%s'" % name, file=sys.stderr)
        if servers:
            print("known servers: %s" % ", ".join(sorted(servers)),
                  file=sys.stderr)
        return 1
    disabled = config_mod.load_disabled()
    if enable:
        disabled.discard(name)
        verb = "enabled"
    else:
        disabled.add(name)
        verb = "disabled"
    try:
        config_mod.save_disabled(disabled)
    except OSError as exc:
        print("error: could not save disabled servers: %s" % exc, file=sys.stderr)
        return 1
    print("%s %s (affects `mcp-tax run`)" % (name, verb))
    return 0


def cmd_run(args):
    servers = config_mod.load_servers()
    disabled = config_mod.load_disabled()
    try:
        path, argv = runner.prepare(servers, disabled, args.claude_args)
    except OSError as exc:
        print("error: could not prepare config: %s" % exc, file=sys.stderr)
        return 1
    n_off = sum(1 for n in servers if n in disabled)
    print("mcp-tax: %d server(s), %d disabled -> %s"
          % (len(servers), n_off, path))
    if runner.exec_claude(argv) is None:
        print("mcp-tax: 'claude' not found on PATH; not launching.", file=sys.stderr)
        print("filtered config is at: %s" % path, file=sys.stderr)
        print("would run: %s" % runner.format_command(argv), file=sys.stderr)
        return 1
    return 0  # unreachable on success (exec replaces the process)


def build_parser():
    p = argparse.ArgumentParser(
        prog="mcp-tax",
        description="Audit the context tax of your MCP servers; "
                    "toggle them off per session.")
    p.add_argument("--version", action="version", version="mcp-tax " + __version__)

    sub = p.add_subparsers(dest="command", required=True)

    pl = sub.add_parser("list", help="list configured MCP servers")
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(func=cmd_list)

    pa = sub.add_parser("audit",
                        help="measure each server's tool-schema context cost")
    pa.add_argument("--json", action="store_true")
    pa.add_argument("--timeout", type=float, default=client.DEFAULT_TIMEOUT,
                    help="per-server timeout in seconds (default %(default)s)")
    pa.add_argument("--turns", type=int, default=10,
                    help="API calls (turns) in the session: schemas re-enter "
                         "the window every turn (default %(default)s)")
    pa.add_argument("--cache-hit-rate", type=float, default=0.0,
                    help="fraction of preamble tokens served from prompt "
                         "cache, 0..1 (affects price only, never window "
                         "occupancy; default %(default)s)")
    pa.add_argument("--all", action="store_true",
                    help="audit all four always-on context sources "
                         "(rules, memory, skills, MCP calls)")
    pa.add_argument("--days", type=int, default=30,
                    help="transcript lookback for mcp calls (default %(default)s)")
    pa.set_defaults(func=cmd_audit)

    poff = sub.add_parser("off", help="disable a server for `mcp-tax run`")
    poff.add_argument("name")
    poff.set_defaults(func=lambda a: _toggle(a, enable=False))

    pon = sub.add_parser("on", help="re-enable a server for `mcp-tax run`")
    pon.add_argument("name")
    pon.set_defaults(func=lambda a: _toggle(a, enable=True))

    pw = sub.add_parser(
        "who-called",
        help="attribute MCP calls to agent/project from local transcripts")
    pw.add_argument("--server", required=True,
                    help="only show calls to this MCP server")
    pw.add_argument("--days", type=int, default=30,
                    help="how far back to look (default %(default)s)")
    pw.add_argument("--limit", type=int, default=50,
                    help="max calls to show (default %(default)s)")
    pw.add_argument("--projects-dir", default=None,
                    help="transcript dir (default ~/.claude/projects)")
    pw.add_argument("--json", action="store_true")
    pw.set_defaults(func=cmd_who_called)

    pg = sub.add_parser(
        "gate", help="CI gate: exit 1 if the context budget is exceeded")
    pg.add_argument("--max-tokens", type=int, required=True,
                    help="fail if total audited tokens exceed this")
    pg.add_argument("--max-calls", type=int, default=None,
                    help="fail if MCP calls exceed this")
    pg.add_argument("--days", type=int, default=30,
                    help="transcript lookback for mcp calls (default %(default)s)")
    pg.add_argument("--json", action="store_true")
    pg.set_defaults(func=cmd_gate)

    pr = sub.add_parser(
        "run", help="launch claude with disabled servers removed "
                    "(usage: mcp-tax run -- [claude args...])")
    pr.add_argument("claude_args", nargs=argparse.REMAINDER,
                    help="arguments forwarded to claude")
    pr.set_defaults(func=cmd_run)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    # argparse REMAINDER keeps a leading "--"; drop it.
    if getattr(args, "claude_args", None) and args.claude_args[:1] == ["--"]:
        args.claude_args = args.claude_args[1:]
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
