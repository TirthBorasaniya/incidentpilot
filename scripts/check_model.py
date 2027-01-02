"""Ask a served model simple questions the way the agent asks, and fail with what is wrong."""

import argparse
import sys

import groq
from dotenv import load_dotenv

from incidentpilot.common.settings import get_settings
from incidentpilot.eval.clients import new_client
from incidentpilot.eval.model_check import model_problem

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", help="model id, for example openai/gpt-oss-20b")
    args = parser.parse_args()
    try:
        problem = model_problem(new_client(get_settings()), args.model)
    except (groq.APIError, RuntimeError) as error:
        problem = f"no answer: {error}"
    if problem:
        sys.exit(f"{args.model}: {problem}")
    print(f"{args.model} reasons and answers correctly")
