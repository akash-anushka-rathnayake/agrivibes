"""One farmer per browser.

The backend keeps each farmer's saved field under their user id. With one fixed demo id, every
visitor shared one farmer: a field named on one laptop was "already known" on every other. So each
browser makes its own id once and keeps it in localStorage (gr.BrowserState). A real app would take
the id from a login instead.
"""

import re
from uuid import uuid4

import settings
from contracts import page

# What this page itself makes. Anything else found in the browser's storage is replaced.
FARMER_ID = re.compile(r"farmer-[0-9a-f]{12}")


def new_farmer_id() -> str:
    return f"farmer-{uuid4().hex[:12]}"


def farmer_id_for(saved: str | None) -> str:
    """This browser's farmer id: the one it saved earlier, or a new one."""
    return saved if saved and FARMER_ID.fullmatch(saved) else new_farmer_id()


def on_load(saved: str | None):
    """When the page opens: keeps (or makes) this browser's farmer id and shows it in the sidebar.

    Only the Lesson 2 backend takes a user id from the page. The full-stack backend knows its farmer
    from its own settings, so the sidebar keeps showing that one.
    """
    farmer_id = farmer_id_for(saved)
    shown = farmer_id if settings.BACKEND_MODE == "lesson2" else settings.FARMER_ID
    return farmer_id, page.farmer(settings.FARMER_NAME, shown)
