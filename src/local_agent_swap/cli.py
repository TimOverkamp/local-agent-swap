import argparse
import logging
import sys

import uvicorn
import yaml

from .config import load_config
from .proxy import create_app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="local-agent-swap",
        description="On-demand OpenAI-compatible proxy for local inference servers.",
    )
    parser.add_argument("--config", help="YAML config (default: $LOCAL_AGENT_SWAP_CONFIG "
                                         "or ./config.yaml)")
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = load_config(args.config)
    except (OSError, ValueError, yaml.YAMLError) as e:  # pydantic errors are ValueErrors
        sys.exit(f"local-agent-swap: invalid config: {e}")
    uvicorn.run(create_app(config), host=config.server.host, port=config.server.port,
                log_level=args.log_level.lower())


if __name__ == "__main__":
    main()
