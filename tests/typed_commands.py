"""What a user does in the chat: read the preview, then type the code it shows."""
import re


def with_code(send, line):
    """Send *line* for the preview, then again with ``confirm`` and the code from the preview."""
    shown = re.search(r"confirm ([A-Z]{6})\b", send(line))
    return send(f"{line} confirm {shown[1] if shown else 'NONE'}")
