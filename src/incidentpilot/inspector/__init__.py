"""The run inspector: shows where each statement of an agent's answer comes from.

It reads a recorded run, looks up the words of every statement in the earlier steps and writes
one HTML page on which a click on a statement opens the evidence. It uses the standard library
only and nothing from the rest of the package, so it also works for runs of other agents."""
