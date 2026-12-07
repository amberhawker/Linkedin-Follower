from contextvars import ContextVar


sink = ContextVar("run_debug_sink", default=None)


def debug(message, *args):
    if publish := sink.get():
        publish(message % args if args else message)
