"""The inkling platform: agents that read an app's events and explain what they find."""

import os

# Pydantic AI prints a banner on each run and checks online for a newer version once a day. The banner
# would get in the way of the printed steps, and the check is a network call nobody asked for. Either
# can be turned back on by setting the variable to 0 or an empty string.
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")
