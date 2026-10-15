"""Root pytest configuration shared by every test directory."""

# local secrets files are never test inputs, and some sandboxes deny even a stat on them
collect_ignore = [".env"]
