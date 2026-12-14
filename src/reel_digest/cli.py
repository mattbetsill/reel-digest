"""Command-line entry point: `reel-digest <command>`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import Config, ConfigError, setup_logging


def _cmd_ingest(args: argparse.Namespace, config: Config) -> int:
    from .ingest import IngestError, ingest
    from .media import MediaError

    config.validate("ingest")
    try:
        job = ingest(args.source, config, hint=args.hint or "", keep_media=args.keep_media)
    except (IngestError, MediaError) as exc:
        print(f"error: {config.redact(str(exc))}", file=sys.stderr)
        return 1
    print(f"job folder: {job.dir}")
    print(json.dumps(job.meta, indent=2, ensure_ascii=False))
    return 0


def _cmd_config(args: argparse.Namespace, config: Config) -> int:
    for key, value in config.describe().items():
        print(f"{key:28} {value}")
    features = args.check or []
    if features:
        config.validate(*features)
        print(f"\nOK for: {', '.join(features)}")
    return 0


def _cmd_file(args: argparse.Namespace, config: Config) -> int:
    from .file import UsageLimited, file_job
    from .ingest import IngestError, cleanup_job, ingest, load_job
    from .media import MediaError
    from .repo import RepoError

    source = Path(args.source).expanduser()
    is_job = (source / "meta.json").is_file()
    config.validate("claude") if is_job else config.validate("claude", "ingest")
    try:
        if is_job:
            job = load_job(source)
            if args.hint is not None:
                (job.dir / "hint.txt").write_text(args.hint.strip() + "\n", encoding="utf-8")
        else:
            known = None if args.hint else _already_filed(args.source, config)
            if known:
                print(f"Already filed: {known}")
                return 0
            job = ingest(args.source, config, hint=args.hint or "")
        result = file_job(job, config)
    except (IngestError, MediaError, RepoError) as exc:
        print(f"error: {config.redact(str(exc))}", file=sys.stderr)
        return 1
    except UsageLimited as exc:
        print(f"error: {exc}; try again later", file=sys.stderr)
        return 3
    if not is_job and not args.keep_job:
        cleanup_job(job)

    if result.duplicate:
        print(f"Already filed: {result.note_path}")
        return 0
    print(result.summary)
    print(
        f"{result.category} -> {result.note_path}"
        + (" (new category)" if result.new_category else "")
    )
    for action in result.actions[: config.reply_max_actions]:
        print(f"- {action}")
    if result.ideas:
        print(f"Fits your ideas: {', '.join(result.ideas)}")
    if result.refusals:
        print(f"\n{len(result.refusals)} tool call(s) refused:")
        for refusal in result.refusals:
            print(f"  {refusal}")
    print(f"\ncontext repo: {config.context_dir}  commit: {result.commit}")
    return 0


def _cmd_bot(args: argparse.Namespace, config: Config) -> int:
    from .bot import run_bot, run_setup_bot

    if args.setup:
        config.validate("telegram-setup")
        run_setup_bot(config)
        return 0
    config.validate("telegram", "claude", "ingest")
    run_bot(config)
    return 0


def _cmd_ask(args: argparse.Namespace, config: Config) -> int:
    from .ask import Asker
    from .file import UsageLimited

    config.validate("claude")
    try:
        print(Asker(config).answer(0, " ".join(args.question)))
    except UsageLimited as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    return 0


def _cmd_idea(args: argparse.Namespace, config: Config) -> int:
    from .file import UsageLimited
    from .idea_agent import NEW, IdeaQuestion, save_idea
    from .ideas import Part

    config.validate("claude")
    target = NEW if args.new else args.to
    try:
        result = save_idea([Part("text", " ".join(args.text))], target, config)
    except IdeaQuestion as q:
        print(f"{q} Re-run with --to {' | --to '.join(q.candidates)} or --new.")
        return 4
    except UsageLimited as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    if result.unsorted_reason:
        print(f"couldn't file it ({result.unsorted_reason}); kept in {result.path}")
        return 1
    print(f"{'new idea' if result.new_idea else 'updated'}: {result.path}")
    print(result.summary)
    if result.related:
        print(f"related reels: {result.related}")
    return 0


def _already_filed(source: str, config: Config) -> str | None:
    """Note path for a reel link that's already filed, so we skip the download entirely."""
    from .links import find_reel_links
    from .repo import ContextRepo

    links = find_reel_links(source)
    if not links or not (config.context_dir / ".git").exists():
        return None
    repo = ContextRepo.from_config(config)
    note = repo.find_note(links[0].shortcode)
    if note is None or note.parent == repo.path / "inbox":
        return None
    return note.relative_to(repo.path).as_posix()


def _cmd_init(args: argparse.Namespace, config: Config) -> int:
    from .repo import ContextRepo

    repo = ContextRepo.from_config(config)
    created = repo.bootstrap()
    repo.check_categories_file()
    print(f"context repo {'created' if created else 'already set up'}: {repo.path}")
    print(f"Edit {repo.path / 'profile.md'} to describe your projects and interests.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reel-digest", description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="env file to read (default: ./.env; real env vars win)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ingest", help="download a reel (or read a video file) into a job folder")
    p.add_argument("source", help="Instagram reel URL or path to a video file")
    p.add_argument("--hint", help="what this reel is for, e.g. 'book rec'")
    p.add_argument(
        "--keep-media",
        action="store_true",
        help="keep the downloaded video and audio in the job folder (debugging)",
    )
    p.set_defaults(func=_cmd_ingest)

    p = sub.add_parser("file", help="ingest (if needed) and file a reel into the context repo")
    p.add_argument("source", help="reel URL, video file, or an existing job folder")
    p.add_argument("--hint", help="what this reel is for, e.g. 'book rec'")
    p.add_argument(
        "--keep-job",
        action="store_true",
        help="keep the job folder after filing (debugging)",
    )
    p.set_defaults(func=_cmd_file)

    p = sub.add_parser("bot", help="run the Telegram bot (foreground)")
    p.add_argument(
        "--setup", action="store_true", help="only answer /whoami, to find IDs for the allowlist"
    )
    p.set_defaults(func=_cmd_bot)

    p = sub.add_parser("ask", help="ask a question about your notes")
    p.add_argument("question", nargs="+")
    p.set_defaults(func=_cmd_ask)

    p = sub.add_parser("idea", help="add to a project idea (or start one) in your notes")
    p.add_argument("text", nargs="+")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--to", metavar="SLUG", help="the existing idea this is about")
    which.add_argument("--new", action="store_true", help="this is a new idea")
    p.set_defaults(func=_cmd_idea)

    p = sub.add_parser("init", help="create the context repo (also done on first filing)")
    p.set_defaults(func=_cmd_init)

    p = sub.add_parser("config", help="show the effective config (secrets shown as set/unset)")
    p.add_argument(
        "--check",
        nargs="*",
        choices=["ingest", "claude", "telegram"],
        help="validate what these features need",
    )
    p.set_defaults(func=_cmd_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = Config.load(args.env_file)
    setup_logging(config, level=10 if args.verbose else 20)
    try:
        return args.func(args, config)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
