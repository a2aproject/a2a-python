"""Internal sentinels shared by the SDK's plugin call sites."""

from __future__ import annotations


class StreamEnd:
    """Marker for a stream with no more events.

    Used instead of ``None`` because a plugin wrapper can return ``None``,
    which would otherwise look like the end of the stream.
    """


STREAM_END = StreamEnd()
