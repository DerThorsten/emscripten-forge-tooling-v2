"""emforge: tooling for emscripten-forge.

The Python API is the functions below (`emforge.api`); the `emforge` command
only parses its arguments, calls them and prints what they return.
"""


class Error(Exception):
    """Something emforge cannot do; the message names the next command to run."""


from .api import (  # noqa: E402  (Error has to exist first)
    automerge,
    build,
    bump,
    copy_packages,
    delete,
    dependents,
    licenses,
    lint,
    list_packages,
    migrate,
    order,
    pin,
    port_add,
    port_status,
    port_update,
    prune,
    prune_channel,
    report,
    rerun,
    sizes,
    status,
    upload,
    verify,
    waiting,
    wake,
)
