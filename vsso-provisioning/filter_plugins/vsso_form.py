"""Pass form answers from one controller job on to a workflow that asks the same questions."""

from __future__ import absolute_import, division, print_function

__metaclass__ = type


def form_answers(form, values, **added):
    """Return the answers to the questions on a form, with each one typed the way the controller expects.

    A job can receive the answer No as false, or a name made of digits as a number, and the controller would then refuse it.
    """
    answers = {}
    for question in form["spec"]:
        value = added.get(question["variable"], values.get(question["variable"]))
        if value is None:
            continue
        if isinstance(value, bool) and question["type"] == "multiplechoice":
            value = "Yes" if value else "No"
        answers[question["variable"]] = int(value) if question["type"] == "integer" and str(value).strip() else str(value)
    return answers


class FilterModule(object):
    def filters(self):
        return {"vsso_form_answers": form_answers}
