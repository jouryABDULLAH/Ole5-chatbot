"""Diagnostic replay: local model/tool traces and application logs, with ticket APIs stubbed."""

import json
import argparse
import logging
from pathlib import Path
from unittest.mock import patch

from langchain_core.callbacks import BaseCallbackHandler

import operator_replay as replay
from ole5_chat import llm


class LocalTrace(BaseCallbackHandler):
    def __init__(self, path):
        self.path = path
        self.case = None
        self.run = None

    def emit(self, event, **data):
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(case=self.case, run=self.run, event=event, **data),
                                    ensure_ascii=False, default=str) + "\n")

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
        self.emit("model_start", id=str(run_id), messages=[[m.model_dump() for m in batch] for batch in messages],
                  invocation=kwargs.get("invocation_params"))

    def on_llm_end(self, response, *, run_id, **kwargs):
        self.emit("model_end", id=str(run_id), generations=[
            [g.message.model_dump() for g in batch] for batch in response.generations])

    def on_llm_error(self, error, *, run_id, **kwargs):
        self.emit("model_error", id=str(run_id), error=str(error))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", default="operator-diagnostic")
    parser.add_argument("--case", action="append", help="Case to replay; repeat for multiple cases")
    args = parser.parse_args()
    directory = Path("docs/nov-23")
    trace = LocalTrace(directory / f"{args.prefix}-trace.jsonl")
    trace.path.write_text("", encoding="utf-8")
    logging.basicConfig(filename=directory / f"{args.prefix}.log", filemode="w",
                        encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True)
    # Application logs plus model callbacks; do not log HTTP headers or credentials.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    client = llm.tool_client

    def traced_client(temperature):
        model = client(temperature)
        model.callbacks = [trace]
        return model

    selected = {"accept_offer", "accept_after_other_answer", "already_supplied_detail",
                "answered_explicit_offer", "decline_and_request_new"}
    if args.case:
        selected = set(args.case)
    results = []
    with patch.object(llm, "tool_client", traced_client):
        for run in range(1, 4):
            for name, state, expected, *tickets in replay.cases():
                if name not in selected:
                    continue
                trace.case, trace.run = name, run
                logging.info("CASE %s RUN %s", name, run)
                result = replay.run_case(name, state, expected, *tickets)
                result["run"] = run
                results.append(result)
                trace.emit("case_result", result=result)
                (directory / f"{args.prefix}-results.json").write_text(
                    json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(json.dumps({k: v for k, v in result.items() if k not in {"operations", "reply", "draft", "active_issue"}}), flush=True)
    print(f"Passed {sum(r['pass'] for r in results)}/{len(results)}", flush=True)


if __name__ == "__main__":
    main()
