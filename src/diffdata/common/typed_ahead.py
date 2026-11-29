"""Drop what was typed before a question shows, so it can't answer it. `diffdata export` (#128)
and `diffdata admin optouts` (#167, must-refuse 9) both use this."""

import sys

try:
    import termios  # macOS and Linux
except ImportError:  # Windows
    termios = None


def drop_typed_ahead() -> None:
    """Drop anything typed or pasted before a question shows, so it can't answer it."""
    if termios is not None:
        try:
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
        except (OSError, ValueError, termios.error):
            pass
    elif sys.platform == "win32":
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
