import os

# Tests never call the Anthropic API or the network.
os.environ["JOBENGINE_SCORER"] = "heuristic"
