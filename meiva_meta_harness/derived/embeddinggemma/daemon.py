# meiva:link meiva_harness/docs/memory_indexer/embeddinggemma.md

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Sequence
from typing import Final

import uvicorn

from base.api_contracts.embeddinggemma import DRAIN_S
from meiva.support.credentials import read_credentials_file
from meiva_meta_harness.derived.embeddinggemma.app import create_app
from meiva_meta_harness.derived.embeddinggemma.config import API_KEY_ENV, ServerConfig, parse_args
from meiva_meta_harness.derived.embeddinggemma.engine import EngineOpener, open_litert_engine

_LOG_FORMAT: Final = "%(asctime)s %(levelname)s [embeddinggemma] %(message)s"


def load_api_key(config: ServerConfig, *, uid: int) -> str | None:
    if config.credentials_file is None:
        return None
    return read_credentials_file(config.credentials_file, uid=uid).get(API_KEY_ENV)


def serve(config: ServerConfig, *, open_engine: EngineOpener, api_key: str | None) -> None:
    app = create_app(config, open_engine=open_engine, api_key=api_key)
    uvicorn.run(
        app,
        host=config.bind_host,
        port=config.port,
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=DRAIN_S,
    )


def main(argv: Sequence[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT)
    config = parse_args(sys.argv[1:] if argv is None else argv)
    serve(
        config,
        open_engine=open_litert_engine,
        api_key=load_api_key(config, uid=os.geteuid()),
    )


if __name__ == "__main__":
    main()
