---
name: rlm
description: Use for selectively analyzing a very long user-provided text with bounded artifact queries and foreground recursive delegation.
compatibility: Knuth runtime with rlm_capture, rlm_query, and delegate tools.
allowed-tools: rlm_capture rlm_query delegate
---

# RLM

Use the current Run as the controller. Do not create a separate runtime or copy the full long
text into another model call.

1. Call `rlm_capture` once. It captures the latest real user message into a run-scoped text
   artifact and returns its `artifact_id`, digest, and size.
2. Explore that artifact with `rlm_query`:
   - use `mode="search"` for literal anchors;
   - use `mode="slice"` for a bounded byte range around a relevant location;
   - keep every query and returned excerpt small.
3. When `delegate` is available, call it only with a focused question plus the bounded excerpt
   needed by that child. Never put the whole artifact into the delegate prompt. If `delegate` is
   not available, analyze the bounded excerpts in the current Run.
4. Use multiple focused child calls only when the task truly decomposes. Children are bounded,
   foreground Runs; do not assume background execution or later join APIs.
5. Synthesize the final answer in the parent Run and preserve uncertainty when the queried
   evidence is incomplete.

`rlm_query` can read only artifacts created by `rlm_capture` in the current Run. If the source is
a workspace file rather than the latest user message, use the normal `grep` and `read_file` tools
instead.
