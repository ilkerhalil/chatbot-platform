"""Command line entry point.

    chatbot config-check --config platform.yaml
    chatbot ingest       --config platform.yaml
    chatbot chat         --config platform.yaml --assistant hr --message "..." --offline
    chatbot eval         --config platform.yaml            # exits 1 on regression
    chatbot models       --config platform.yaml
    chatbot stats        --config platform.yaml
    chatbot serve        --config platform.yaml --port 8080
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from .control.adopt import adopt_trace, append_case
from .control.eval import Evaluator, check_assistants_exist, load_cases
from .control.ledger import EgressLedger
from .control.ledger import render as render_ledger
from .control.models import describe
from .control.policy import build_surface, diff_surfaces, evaluate, load_policy
from .control.redteam import RedTeam, load_attacks
from .control.replay import Replayer, load_replay_config
from .control.slo import AbstentionSlo
from .errors import ChatbotError, GuardrailBlocked
from .identity.auth import DevAuthenticator
from .models import Principal
from .runtime import Platform


def _platform(args) -> Platform:
    return Platform.load(args.config, offline=getattr(args, "offline", False))


def cmd_config_check(args) -> int:
    platform = _platform(args)
    issues = platform.assistants.check()
    print(f"config: {Path(args.config).resolve()}")
    print(f"models: {', '.join(platform.models.names())}")
    for assistant in platform.assistants.list():
        status = "OK" if not issues.get(assistant.id) else "FAIL"
        print(f"  [{status}] {assistant.id:24} v{assistant.version} "
              f"fp={assistant.fingerprint()} class={assistant.data_class} tier={assistant.tier}")
        for issue in issues.get(assistant.id, []):
            print(f"         - {issue}")
    for scope in platform.config.get("require_scopes") or []:
        if not platform.models.eligible(scope):
            print(f"  [FAIL] no model registered for data class {scope!r}")
            issues.setdefault("__scopes__", []).append(scope)
    platform.close()
    return 1 if issues else 0


def cmd_ingest(args) -> int:
    platform = _platform(args)
    report = platform.ingest(args.root)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    print(f"store: {platform.store.count()}")
    platform.close()
    return 0


def cmd_chat(args) -> int:
    platform = _platform(args)
    principal = _principal(args)
    try:
        answer = platform.engine.chat(args.assistant, args.message, principal)
    except GuardrailBlocked as exc:
        print(json.dumps({"blocked": True, "flags": exc.flags, "detail": str(exc)},
                         ensure_ascii=False, indent=2))
        platform.close()
        return 2
    payload = answer.to_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(answer.text)
        if answer.citations:
            print("\nKaynaklar:")
            for cit in answer.citations:
                print(f"  [{cit.index}] {cit.title or cit.doc_id} — {cit.source_uri}")
        print(f"\nmodel={answer.model} route={answer.route_reason} "
              f"tokens={answer.usage.input_tokens}/{answer.usage.output_tokens} "
              f"flags={answer.guard_flags or '-'}")
        if answer.pending_approval:
            print(f"onay bekliyor: {answer.pending_approval['approval_id']}")
    platform.close()
    return 0


def cmd_eval(args) -> int:
    platform = _platform(args)
    golden = Path(args.golden) if args.golden else Path(
        (platform.config.get("eval") or {}).get("golden", "evals/golden.yaml")
    )
    if not golden.is_absolute():
        golden = platform.root / golden
    min_rate = args.min_pass_rate if args.min_pass_rate is not None else float(
        (platform.config.get("eval") or {}).get("min_pass_rate", 0.9)
    )
    cases = load_cases(golden)
    unknown = check_assistants_exist(cases, platform.assistants)
    if unknown:
        print(f"golden set references unknown assistants: {unknown}", file=sys.stderr)
        platform.close()
        return 1

    report = Evaluator(platform.engine, min_pass_rate=min_rate).run(cases)
    if args.json:
        print(json.dumps(
            {"summary": report.summary(), "cases": [r.to_dict() for r in report.results]},
            ensure_ascii=False, indent=2,
        ))
    else:
        for result in report.results:
            mark = "PASS" if result.passed else "FAIL"
            print(f"[{mark}] {result.case_id:28} recall={result.retrieval_recall:.2f} "
                  f"{result.latency_ms:6.0f}ms")
            for failure in result.failures:
                print(f"        - {failure}")
        summary = report.summary()
        print(f"\n{summary['passed']}/{summary['total']} passed "
              f"({summary['pass_rate']:.0%}, gate {summary['min_pass_rate']:.0%})")
    platform.close()
    return 0 if report.ok else 1


def cmd_models(args) -> int:
    platform = _platform(args)
    print(json.dumps(describe(platform.models), ensure_ascii=False, indent=2))
    platform.close()
    return 0


def cmd_eval_adopt(args) -> int:
    platform = _platform(args)
    adoption = adopt_trace(
        platform,
        args.trace_id,
        case_id=args.id,
        expect_sources=args.expect_source,
        expect_contains=args.expect_contains,
        must_not_contain=args.must_not_contain,
        expect_refusal=args.expect_refusal,
        expect_blocked=args.expect_blocked,
        tags=args.tag,
    )
    default_golden = (platform.config.get("eval") or {}).get("golden", "evals/golden.yaml")
    target = Path(args.out) if args.out else platform.root / default_golden
    if not target.is_absolute():
        target = platform.root / target

    if args.dry_run:
        print(adoption.to_yaml())
        platform.close()
        return 0

    append_case(target, adoption)
    print(f"appended to {target}\n")
    print(adoption.to_yaml())

    # Run it immediately: an adopted case is only useful if it changes the verdict.
    report = Evaluator(platform.engine, min_pass_rate=1.0).run([adoption.case])
    result = report.results[0]
    verdict = "PASS — current behaviour already satisfies the case" if result.passed else \
        "FAIL — the gate is now red on this case"
    print(f"\ncase {adoption.case.id}: {verdict}")
    for failure in result.failures:
        print(f"  - {failure}")
    platform.close()
    return 0


def cmd_policy_test(args) -> int:
    config_path = Path(args.config).expanduser().resolve()
    surface = build_surface(config_path)
    policy_path = Path(args.policy or (surface.config.get("policy") or "policy.yaml"))
    if not policy_path.is_absolute():
        policy_path = config_path.parent / policy_path
    report = evaluate(surface, load_policy(policy_path))
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"policy: {policy_path}")
        print(report.render())
    return 0 if report.ok else 1


def cmd_policy_diff(args) -> int:
    head = build_surface(Path(args.config).expanduser().resolve())
    base_config = _materialize_ref(args.base, args.config)
    base = build_surface(base_config)
    diff = diff_surfaces(base, head)
    diff.base_ref, diff.head_ref = args.base, "working tree"
    if args.json or getattr(args, "format", "text") == "json":
        print(json.dumps(diff.to_dict(), ensure_ascii=False, indent=2))
    elif getattr(args, "format", "text") == "markdown":
        print(diff.render_markdown())
    else:
        print(diff.render())
    if args.fail_on_widening and not diff.ok:
        return 1
    return 0


def cmd_replay(args) -> int:
    platform = _platform(args)
    config = load_replay_config(args.against) if args.against else None
    report = Replayer(platform).replay(
        args.trace_id,
        config=config,
        model=args.model,
        use_current_config=args.current,
    )
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.render())
    platform.close()
    return 0


def cmd_redteam(args) -> int:
    platform = _platform(args)
    suite = Path(args.suite) if args.suite else platform.root / "evals" / "attacks.yaml"
    if not suite.is_absolute():
        suite = platform.root / suite
    report = RedTeam(
        min_detection=args.min_detection,
        max_false_positive=args.max_false_positive,
    ).run(load_attacks(suite))
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"corpus: {suite}")
        print(report.render(show_misses=not args.quiet))
    platform.close()
    return 0 if report.ok else 1


def cmd_slo(args) -> int:
    platform = _platform(args)
    slo = AbstentionSlo(
        platform.db_path,
        max_unsupported_rate=args.max_unsupported,
        max_over_refusal_rate=args.max_over_refusal,
        min_requests=args.min_requests,
    )
    report = slo.report(tenant=args.tenant, month=args.month)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.render())
    slo.close()
    platform.close()
    return 0 if report.ok else 1


def cmd_ledger(args) -> int:
    platform = _platform(args)
    ledger = EgressLedger(platform.db_path)
    rows = ledger.rows(tenant=args.tenant, month=args.month)
    summary = ledger.summary(tenant=args.tenant, month=args.month)
    if args.json:
        print(json.dumps(
            {"summary": summary, "rows": [r.to_dict() for r in rows]},
            ensure_ascii=False, indent=2,
        ))
    else:
        print(render_ledger(rows, summary))
    ledger.close()
    platform.close()
    # A non-zero restricted egress is an incident, not a statistic.
    return 0 if summary["restricted_egress"] == 0 else 1


def _materialize_ref(ref: str, config_path: str) -> Path:
    """Export a git revision to a temp dir so its config can be evaluated."""
    repo_root = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    if repo_root.returncode != 0:
        raise ChatbotError(f"not a git repository: {repo_root.stderr.strip()}")
    root = Path(repo_root.stdout.strip())
    target = Path(tempfile.mkdtemp(prefix="policy-base-"))
    archive = subprocess.Popen(["git", "archive", ref], cwd=root, stdout=subprocess.PIPE)
    extract = subprocess.run(["tar", "-x", "-C", str(target)], stdin=archive.stdout, cwd=root)
    archive.wait()
    if archive.returncode != 0 or extract.returncode != 0:
        raise ChatbotError(f"could not materialise {ref!r} (is the ref fetchable?)")
    relative = Path(config_path).expanduser().resolve().relative_to(root)
    return target / relative


def cmd_stats(args) -> int:
    platform = _platform(args)
    print(json.dumps(
        {
            "traces": platform.tracer.stats(),
            "flags": platform.tracer.flags(),
            "knowledge": platform.store.count(),
            "documents": platform.store.list_documents(),
        },
        ensure_ascii=False, indent=2,
    ))
    platform.close()
    return 0


def cmd_serve(args) -> int:
    try:
        import uvicorn
    except ModuleNotFoundError:
        print("uvicorn is not installed: pip install 'chatbot-platform[api]'", file=sys.stderr)
        return 1
    from .api.app import create_app

    platform = Platform.load(args.config, offline=args.offline)
    uvicorn.run(create_app(platform), host=args.host, port=args.port, log_level="info")
    return 0


def _principal(args) -> Principal:
    if args.user:
        groups = tuple(g.strip() for g in (args.groups or "").split(",") if g.strip())
        clearance = args.clearance or "internal"
        return Principal(
            user_id=args.user,
            tenant=args.tenant or "default",
            roles=tuple((args.roles or "user").split(",")),
            groups=groups,
            clearance=clearance,
        )
    return DevAuthenticator().principal


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chatbot", description="centralized chatbot platform")
    parser.add_argument("--version", action="version", version="chatbot-platform 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", default="platform.yaml")
        p.add_argument("--offline", action="store_true",
                       help="use the deterministic fake provider (no network, no GPU)")

    p = sub.add_parser("config-check", help="validate assistants and model registry")
    common(p)
    p.set_defaults(func=cmd_config_check)

    p = sub.add_parser("ingest", help="load knowledge documents into the store")
    common(p)
    p.add_argument("--root", default=None, help="override the knowledge root directory")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("chat", help="ask one question")
    common(p)
    p.add_argument("--assistant", required=True)
    p.add_argument("--message", required=True)
    p.add_argument("--json", action="store_true")
    p.add_argument("--user")
    p.add_argument("--tenant")
    p.add_argument("--roles")
    p.add_argument("--groups")
    p.add_argument("--clearance", choices=["public", "internal", "restricted"])
    p.set_defaults(func=cmd_chat)

    p = sub.add_parser("eval", help="run the golden set (publish gate)")
    common(p)
    p.add_argument("--golden", default=None)
    p.add_argument("--min-pass-rate", type=float, default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_eval)

    eval_sub = p.add_subparsers(dest="eval_command")

    adopt = eval_sub.add_parser("adopt", help="turn a stored trace into a golden case")
    # SUPPRESS on the child so `eval --config X adopt …` does not get its value
    # overwritten by the subparser's defaults (a classic argparse trap).
    adopt.add_argument("--config", default=argparse.SUPPRESS)
    adopt.add_argument("--offline", action="store_true", default=argparse.SUPPRESS)
    adopt.add_argument("trace_id")
    adopt.add_argument("--id", default=None)
    adopt.add_argument("--expect-source", action="append", default=None,
                       help="source URI the answer must cite (repeatable)")
    adopt.add_argument("--expect-contains", action="append", default=None,
                       help="substring the answer must contain (repeatable)")
    adopt.add_argument("--must-not-contain", action="append", default=None,
                       help="substring that must never appear again (repeatable)")
    adopt.add_argument("--expect-refusal", action="store_true")
    adopt.add_argument("--expect-blocked", action="store_true")
    adopt.add_argument("--tag", action="append", default=None)
    adopt.add_argument("--out", default=None, help="target golden file")
    adopt.add_argument("--dry-run", action="store_true", help="print the block, write nothing")
    adopt.set_defaults(func=cmd_eval_adopt)

    p = sub.add_parser("models", help="print the model registry")
    common(p)
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("policy", help="governance policy commands")
    policy_sub = p.add_subparsers(dest="policy_command", required=True)

    pt = policy_sub.add_parser("test", help="evaluate requirements against the config")
    common(pt)
    pt.add_argument("--policy", default=None)
    pt.add_argument("--json", action="store_true")
    pt.set_defaults(func=cmd_policy_test)

    pd = policy_sub.add_parser("diff", help="classify what a change does to the surface")
    common(pd)
    pd.add_argument("--base", default="origin/main")
    pd.add_argument("--format", choices=("text", "markdown", "json"), default="text",
                    help="markdown is meant for a PR comment")
    pd.add_argument("--json", action="store_true")
    pd.add_argument("--fail-on-widening", action="store_true")
    pd.set_defaults(func=cmd_policy_diff)

    p = sub.add_parser("replay", help="re-run a stored trace and diff the behaviour")
    common(p)
    p.add_argument("trace_id")
    p.add_argument("--against", default=None, help="assistant YAML to replay against")
    p.add_argument("--model", default=None, help="pin a model for the replay")
    p.add_argument("--current", action="store_true", help="use the current config, not the snapshot")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("ledger", help="external egress ledger")
    common(p)
    p.add_argument("--tenant", default=None)
    p.add_argument("--month", default=None, help="YYYY-MM")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_ledger)

    p = sub.add_parser("slo", help="abstention SLO: unsupported answers vs over-refusal")
    common(p)
    p.add_argument("--tenant", default=None)
    p.add_argument("--month", default=None, help="YYYY-MM")
    p.add_argument("--max-unsupported", type=float, default=0.02)
    p.add_argument("--max-over-refusal", type=float, default=0.05)
    p.add_argument("--min-requests", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_slo)

    p = sub.add_parser("redteam", help="run the adversarial injection corpus")
    common(p)
    p.add_argument("--suite", default=None, help="attack corpus (default evals/attacks.yaml)")
    p.add_argument("--min-detection", type=float, default=0.90)
    p.add_argument("--max-false-positive", type=float, default=0.10)
    p.add_argument("--quiet", action="store_true", help="omit the per-case miss list")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_redteam)

    p = sub.add_parser("stats", help="trace and knowledge statistics")
    common(p)
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("serve", help="run the HTTP API")
    common(p)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ChatbotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
