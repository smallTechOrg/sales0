"""SMA-133: every enquiry added by hand needs its LinkedIn post link. A distinct, valid post link per text for tests."""

from __future__ import annotations

import hashlib


def post_link_for(text: str) -> str:
    return f"https://www.linkedin.com/posts/test-post-{hashlib.sha1(text.encode()).hexdigest()[:16]}/"
