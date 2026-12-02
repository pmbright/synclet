"""Consistent boundaries for actions sharing the cron log."""
from functools import wraps
import inspect
import logging
import sys
import time

LOG = logging.getLogger('synclet.action')


def logged_action(name, boolean_result=False, preview=False):
    def decorate(function):
        signature = inspect.signature(function)

        @wraps(function)
        def run(*args, **kwargs):
            logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
            arguments = signature.bind_partial(*args, **kwargs).arguments
            mode = 'DRY RUN' if preview and not arguments.get('apply', False) else 'LIVE'
            started = time.monotonic()
            outcome = 'failed'
            # Invoice code also prints to stdout. Flush it before each boundary
            # so redirected stdout/stderr cannot put those lines outside the banners.
            sys.stdout.flush()
            LOG.info('--- Starting %s; mode=%s ---', name, mode)
            try:
                result = function(*args, **kwargs)
                success = result is True if boolean_result else result == 0
                outcome = 'completed' if success else 'completed with errors'
                return result
            except KeyboardInterrupt:
                outcome = 'interrupted'
                raise
            finally:
                sys.stdout.flush()
                LOG.info('--- Finished %s; mode=%s; result=%s; duration=%.1fs ---',
                         name, mode, outcome, time.monotonic() - started)

        return run
    return decorate
