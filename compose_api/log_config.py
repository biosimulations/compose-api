import logging
import os
import sys

import httpx


class QueryFreeURLs(logging.Filter):
    """Keeps the query out of the URLs a record carries: httpx logs every request it makes, each hop of a redirect
    included, and the last hop of an artifact download is a blob URL whose query is a signature."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(a.copy_with(query=None) if isinstance(a, httpx.URL) else a for a in record.args)
        return True


QUERY_FREE_URLS = QueryFreeURLs()


def setup_logging(logger: logging.Logger) -> None:
    # Create a root logger
    log_level = os.getenv("LOGGER_LEVEL", logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    # Create a console handler
    console_handler = logging.StreamHandler(stream=sys.stdout)
    console_handler.setLevel(logging.INFO)

    # Create a formatter
    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    # Add the formatter to the console handler
    console_handler.setFormatter(formatter)

    # Add the console handler to the root logger and uvicorn logger
    root_logger.addHandler(console_handler)
    logger.addHandler(console_handler)

    logging.getLogger("httpx").addFilter(QUERY_FREE_URLS)
    # httpcore, below httpx, logs every response's headers at DEBUG, a redirect's Location (the signed blob URL) among
    # them, and the filter above cannot reach a header's bytes: it stays at WARNING whatever LOGGER_LEVEL is
    logging.getLogger("httpcore").setLevel(logging.WARNING)
