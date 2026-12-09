import os


# Turn off a2a-sdk's deprecated built-in tracing; it is read on first import.
os.environ.setdefault('OTEL_INSTRUMENTATION_A2A_SDK_ENABLED', 'false')
