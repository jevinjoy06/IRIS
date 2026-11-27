"""Entry point: python -m voice [--token-stdin] [--hub-url ws://...]

``--token-stdin`` (R4-03c): the IRIS app paired this PC and hands voice its own grant as ONE JSON line on stdin. It is
stored in voice's per-user credential file; nothing secret is ever in argv, the environment or the log.
"""
import sys

from voice import hub_auth
from voice.config import load_config


def _arg(flag: str, argv=None):
    argv = sys.argv if argv is None else argv
    return argv[argv.index(flag) + 1] if flag in argv[:-1] else None


def main(argv=None) -> None:
    argv = sys.argv if argv is None else argv
    hub_url = _arg("--hub-url", argv)
    if "--token-stdin" in argv:
        try:
            hub_auth.adopt_from_stdin(hub_url or "ws://localhost:7865/ws")
        except Exception as exc:  # noqa: BLE001 - say what is wrong in plain words, no traceback, no secret
            print(f"Voice sign-in problem: {exc}")
            raise SystemExit(1) from None
    try:
        cfg = load_config()
    except FileNotFoundError:
        if "--token-stdin" not in argv:
            raise
        cfg = {"hub_url": hub_url or "ws://localhost:7865/ws"}   # app-supervised: the app owns the settings
        cfg["hub_urls"] = [cfg["hub_url"]]
    if hub_url:
        cfg["hub_url"] = hub_url
    auth = hub_auth.resolve(cfg)
    auth.announce()
    auth.apply(cfg)
    from voice.pipeline import Pipeline
    Pipeline(cfg).run()


if __name__ == "__main__":
    main()
