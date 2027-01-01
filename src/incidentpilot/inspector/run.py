"""A recorded agent run as the inspector sees it, whatever agent produced it."""

from dataclasses import dataclass

# ============= Kinds of step =============

# what the text of a step can show about a statement
OBSERVED = "observed"  # a result that reports the state of the system in this run
REFERENCE = "reference"  # a text that holds in general: a runbook, a policy
QUESTION = "question"  # what the agent was asked: the alert, the user's messages
ERROR = "error"  # a call that failed or was rejected
EMPTY = "empty"  # a call that returned nothing
DONE = "done"  # a confirmation without content
SAID = "said"  # the agent's own words, never a source


# ============= Run =============


@dataclass(frozen=True)
class Step:
    """
    One step of a run.

    `number` is the position in the recording. `name` is the tool or the speaker, `arguments`
    the call as text. `cost_text` is what the recording says the step used. `cited_as` is the
    name by which the agent's statements cite the step, for example "ev-3".
    """

    number: int
    kind: str
    name: str
    text: str
    arguments: str = ""
    cost_text: str = ""
    cited_as: str = ""


@dataclass(frozen=True)
class Run:
    """
    A run and what is known about it.

    `origin` names the source and its license, `url` the original, `outcome` what is known about
    the result, and `notes` what the recording lacks. `question_name` and `reference_name` are the
    words for the question and the reference text on the page, for example "alert" and "runbook".
    Runs in a row with the same `group` stand under that name in the navigation.
    """

    run_id: str
    title: str
    origin: str
    steps: tuple[Step, ...]
    outcome: str = ""
    notes: tuple[str, ...] = ()
    question_name: str = "question"
    reference_name: str = "reference text"
    url: str = ""
    group: str = ""
