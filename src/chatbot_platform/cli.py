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
import sys
from pathlib import Path

from .control.eval import Evaluator, check_assistants_exist, load_cases
from .control.models import describe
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

    p = sub.add_parser("models", help="print the model registry")
    common(p)
    p.set_defaults(func=cmd_models)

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
