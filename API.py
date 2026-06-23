from __future__ import annotations

import argparse
import logging

from dotenv import load_dotenv

from hospitable_etl.config import Settings
from hospitable_etl.pipeline import HospitableETLPipeline
from hospitable_etl.utils import configure_logging


LOGGER = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Hospitable customer service analytics ETL.")
    parser.add_argument("--no-write", action="store_true", help="Run the ETL without writing output files.")
    args = parser.parse_args()

    load_dotenv()
    settings = Settings.from_env()
    configure_logging(settings.log_level)

    pipeline = HospitableETLPipeline.from_settings(settings)
    pairs, analytics = pipeline.run()

    if not args.no_write:
        pipeline.write_outputs(pairs, analytics)

    LOGGER.info("Overall analytics: %s", analytics.overall)
    print("Overall analytics")
    for key, value in analytics.overall.items():
        print(f"{key}: {value}")


if __name__ == "__main__":
    main()
