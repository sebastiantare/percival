"""Language helpers shared by pipeline stages: accent/case folding
(folding.py) and reading Spanish numbers (spanish_numbers.py). Pure
functions over text, no domain knowledge -- the extraction grounding
validator and the note number check both build on them without importing
each other's internals."""
