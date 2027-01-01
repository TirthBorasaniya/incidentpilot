# Sources and licenses of the example runs

All runs are under the MIT License. People, orders and addresses in the two shop runs are invented
by the benchmarks.

## incidentpilot_retraining.json and incidentpilot_feature_freshness.json

Source: this repository. The first IncidentPilot agent stored both runs on 4 August 2026. The
incidents were staged: a script reported the failure to the monitoring.
Changed: exported from the database without the columns for the recommended action, the runbook
titles and the status, which the page does not use.
License: MIT License, Copyright (c) 2026 Tirth Borasaniya. The text is in the file LICENSE.

## The ten incidents, compose-dev-F1-00.json to compose-dev-F5-01.json

compose-dev-F1-00.json, compose-dev-F2-00.json, compose-dev-F3-00.json, compose-dev-F4-00.json,
compose-dev-F5-00.json, compose-dev-F6-00.json, compose-dev-F7-00.json, compose-dev-F8-01.json,
compose-dev-F1-01.json and compose-dev-F5-01.json

Source: this repository. `make record` recorded them on 1 January 2027 at commit 8c58367. The
faults were injected into the sandbox, and the agent's text is from openai/gpt-oss-20b through
Groq. These are all ten incidents of the recording, in its order.
Changed: the result line of the four wrong diagnoses says in addition what went wrong, and that of
compose-dev-F1-01.json that its match rests on the wrong reason. The source line names the license.
License: MIT License, Copyright (c) 2026 Tirth Borasaniya. The text is in the file LICENSE.

## tau_bench_retail_2.json

Source: https://github.com/microsoft/AgentRx, commit 7a18c79, file
data/tau_retail/tau_dataset_failed.json, task 2. The shop and its rules come from
https://github.com/sierra-research/tau-bench.
Changed: only the messages of this task, and the ids of the tool calls are numbered.
License: MIT License of AgentRx and of tau-bench, both below.

## tau2_bench_retail_47.json

Source: https://github.com/sierra-research/tau2-bench, commit 9daa383, folder
data/tau2/results/final, file
gpt-4.1-mini-2025-04-14_retail_base_gpt-4.1-2025-04-14_4trials.json, task 47, trial 1.
Changed: only the rules and the messages of this run, without the raw provider replies and other
fields that the page does not use, and the ids of the tool calls are numbered.
License: MIT License of tau2-bench, below.

## AgentRx

    MIT License

    Copyright (c) Microsoft Corporation.

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE

## tau-bench

    MIT License

    Copyright (c) 2024 Sierra

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.

## tau2-bench

    MIT License

    Copyright (c) 2025 Sierra Research

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.
