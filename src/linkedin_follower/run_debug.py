from contextvars import ContextVar


sink = ContextVar("run_debug_sink", default=None)
progress_sink = ContextVar("run_progress_sink", default=None)


def debug(message, *args):
    if publish := sink.get():
        publish(message % args if args else message)


def progress_log(message, *args):
    if publish := progress_sink.get():
        publish(message % args if args else message)
