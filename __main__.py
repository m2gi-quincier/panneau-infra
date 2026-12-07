"""Pulumi entry point: selects the program to run based on the stack name."""

import pulumi

if pulumi.get_stack() == "panneau":
    import panneau_stack  # noqa: F401
else:
    # Original sample resources (bucket + Docker VM) for the dev stack.
    import dev_stack  # noqa: F401
