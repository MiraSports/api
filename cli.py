from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Callable

from .providers import ProviderError, scrape_aynaott, scrape_itcnbd, scrape_jagobd, scrape_sm_iptv
from .storage import (
    MERGED_PROVIDERS,
    CatalogueSafetyError,
    build_merged_catalogue,
    previous_jagobd_channel_count,
    save_provider_json,
)


PROVIDERS: dict[str, Callable[..., dict]] = {
    "aynaott": scrape_aynaott,
    "jagobd": scrape_jagobd,
    "itcnbd": scrape_itcnbd,
    "sm_iptv": scrape_sm_iptv,
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stream-control", description="Collect provider channel catalogues to JSON.")
    commands = parser.add_subparsers(dest="command", required=True)
    scrape = commands.add_parser("scrape", help="Scrape one provider or all configured providers.")
    scrape.add_argument("--provider", choices=["all", *PROVIDERS], default="all")
    scrape.add_argument("--output", type=Path, default=Path("data"))
    scrape.add_argument("--max-pages", type=int, default=100)
    web = commands.add_parser("web", help="Start the local browser dashboard.")
    web.add_argument("--host", default=os.environ.get("STREAM_CONTROL_HOST", "127.0.0.1"))
    web.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", os.environ.get("STREAM_CONTROL_PORT", "5173"))),
    )
    web.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("STREAM_CONTROL_DATA_DIR", "data")),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "web":
        if not 1 <= args.port <= 65535:
            print("--port must be between 1 and 65535.", file=sys.stderr)
            return 2
        os.environ["STREAM_CONTROL_HOST"] = args.host
        os.environ["STREAM_CONTROL_PORT"] = str(args.port)
        os.environ["STREAM_CONTROL_DATA_DIR"] = str(args.data_dir.resolve())
        import uvicorn

        uvicorn.run(
            "stream_control.web:app",
            host=args.host,
            port=args.port,
            workers=1,
            reload=False,
            access_log=False,
            proxy_headers=True,
            forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        )
        return 0

    if not 1 <= args.max_pages <= 1000:
        print("--max-pages must be between 1 and 1000.", file=sys.stderr)
        return 2

    names = list(PROVIDERS) if args.provider == "all" else [args.provider]
    failed = False
    for name in names:
        collector = PROVIDERS[name]
        try:
            result = collector(max_pages=args.max_pages) if name in {"aynaott", "jagobd"} else collector()
            preserved_count = (
                previous_jagobd_channel_count(args.output, result["channel_count"])
                if name == "jagobd"
                else None
            )
            if preserved_count is not None:
                failed = True
                print(
                    f"jagobd: kept the existing {preserved_count}-channel catalogue; "
                    f"the new scrape returned only {result['channel_count']} channels.",
                    file=sys.stderr,
                )
                continue
            path = save_provider_json(args.output, name, result)
            print(f"{name}: saved {result['channel_count']} channels to {path} (complete={result['complete']})")
            if name in MERGED_PROVIDERS:
                merged_path = build_merged_catalogue(args.output)
                print(f"merged: updated {merged_path}")
            if not result["complete"]:
                failed = True
                print(f"{name}: {result['failure_count']} channel(s) could not be collected.", file=sys.stderr)
        except ProviderError as error:
            failed = True
            print(f"{name}: scrape failed: {error}", file=sys.stderr)
        except OSError as error:
            failed = True
            print(f"{name}: could not save output: {error}", file=sys.stderr)
        except CatalogueSafetyError as error:
            failed = True
            print(f"{name}: {error}", file=sys.stderr)
    return 1 if failed else 0
